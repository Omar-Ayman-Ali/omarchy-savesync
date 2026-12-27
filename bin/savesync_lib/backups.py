"""Verified pre-write backup snapshots, 10-backup retention pruning, and backup integrity verification."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from pathlib import Path
from typing import Any

from . import EXIT_IO_ERROR, EXIT_RUNNING, SCHEMA_VERSION, SaveSyncError
from .config import (
    fsync_directory,
    read_file_bounded,
    safe_game_slug,
    utc_now_iso,
    utc_stamp_micros,
    write_json_atomic,
)
from .mounts import validate_windows_filenames

DEFAULT_KEEP_BACKUPS = 10
MAX_BACKUP_META_BYTES = 4 * 1024 * 1024
_SAFE_ROOT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _sha256_file(path: Path) -> str:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(path), flags)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "corrupt_backup",
                f"Expected regular file while hashing {path}.",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(handle.fileno(), True)
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_and_verify_backup_file(
    src: Path,
    dst: Path,
) -> tuple[str, int, tuple[int, int, int, int, int]]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    open_ro_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        src_fd = os.open(str(src), open_ro_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing to back up symlink: {src}",
            ) from exc
        raise

    try:
        st_before = os.fstat(src_fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "non_regular_source",
                f"Refusing to back up non-regular file: {src}",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(src_fd, True)
    except Exception:
        with contextlib.suppress(OSError):
            os.close(src_fd)
        raise

    out_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    out_fd = os.open(str(dst), out_flags, 0o600)
    src_hasher = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(src_fd, "rb") as fin:
            src_fd = -1
            with os.fdopen(out_fd, "wb") as fout:
                out_fd = -1
                while True:
                    chunk = fin.read(1024 * 1024)
                    if not chunk:
                        break
                    src_hasher.update(chunk)
                    fout.write(chunk)
                    size += len(chunk)
                fout.flush()
                os.fsync(fout.fileno())
            st_fd_after = os.fstat(fin.fileno())
    finally:
        if src_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(src_fd)
        if out_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(out_fd)

    try:
        st_path_after = os.lstat(str(src))
    except OSError as exc:
        raise SaveSyncError(
            EXIT_RUNNING,
            "destination_mutated_during_backup",
            f"Destination save file disappeared during pre-write backup: {src}",
        ) from exc

    before_sig = (
        st_before.st_dev,
        st_before.st_ino,
        st_before.st_size,
        st_before.st_mtime_ns,
        st_before.st_ctime_ns,
    )
    fd_sig = (
        st_fd_after.st_dev,
        st_fd_after.st_ino,
        st_fd_after.st_size,
        st_fd_after.st_mtime_ns,
        st_fd_after.st_ctime_ns,
    )
    path_sig = (
        st_path_after.st_dev,
        st_path_after.st_ino,
        st_path_after.st_size,
        st_path_after.st_mtime_ns,
        st_path_after.st_ctime_ns,
    )
    if before_sig != fd_sig or before_sig != path_sig:
        raise SaveSyncError(
            EXIT_RUNNING,
            "destination_mutated_during_backup",
            f"Destination save file changed during pre-write backup (game may be running): {src}",
        )

    src_hex = src_hasher.hexdigest()
    dst_hex = _sha256_file(dst)
    if dst_hex != src_hex:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "backup_verify_failed",
            f"Backup hash verification failed for {src} -> {dst}.",
        )
    return src_hex, size, before_sig


def _collect_root_files(root_path: Path, is_file: bool) -> list[tuple[str, Path]]:
    """Collect (rel_path, abs_path) regular files without following symlinks."""
    try:
        root_st = os.lstat(str(root_path))
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(root_st.st_mode):
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "symlink_in_save_path",
            f"Refusing to back up symlink save root: {root_path}",
        )
    if is_file:
        if stat.S_ISREG(root_st.st_mode):
            return [(root_path.name, root_path)]
        return []
    found: list[tuple[str, Path]] = []
    for cur_dir, dirs, files in os.walk(str(root_path), followlinks=False):
        dirs.sort()
        files.sort()
        cur_p = Path(cur_dir)
        for fname in files:
            if fname.startswith(".savesync.tmp.") or fname.startswith(".savesync.displaced."):
                continue
            full = cur_p / fname
            st = os.lstat(str(full))
            if stat.S_ISLNK(st.st_mode):
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "symlink_in_save_path",
                    f"Refusing to back up symlink inside save folder: {full}",
                )
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = full.relative_to(root_path).as_posix()
            found.append((rel, full))
    return found


def _next_backup_seq(game_dir: Path) -> int:
    """Compute a strictly monotonic sequence number across backups in game_dir (immune to NTP step-backs)."""
    if not game_dir.is_dir():
        return 1
    max_seq = 0
    count = 0
    try:
        children = list(game_dir.iterdir())
    except OSError:
        return 1
    for child in children:
        if not child.is_dir() or child.is_symlink():
            continue
        count += 1
        meta_path = child / "backup-meta.json"
        if meta_path.is_file():
            try:
                raw = json.loads(read_file_bounded(meta_path, MAX_BACKUP_META_BYTES).decode("utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("seq"), int):
                    max_seq = max(max_seq, int(raw["seq"]))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError, SaveSyncError):
                pass
    return max(max_seq, count) + 1


def _backup_sort_key(meta: dict[str, Any], fallback_id: str = "") -> tuple[int, str, str]:
    seq_raw = meta.get("seq")
    seq = int(seq_raw) if isinstance(seq_raw, int) else 0
    return (seq, str(meta.get("createdAt", "")), str(meta.get("backupId") or fallback_id))


def backups_have_identical_files(meta_a: dict[str, Any], meta_b: dict[str, Any]) -> bool:
    """Return True if two backup-meta dicts archive the exact same targetSide, roots, relative paths, and hashes."""
    if meta_a.get("gameId") != meta_b.get("gameId"):
        return False
    if meta_a.get("targetSide") != meta_b.get("targetSide"):
        return False
    roots_a = meta_a.get("roots")
    roots_b = meta_b.get("roots")
    if not isinstance(roots_a, dict) or not isinstance(roots_b, dict):
        return False
    if set(roots_a.keys()) != set(roots_b.keys()):
        return False
    for rid, r_a in roots_a.items():
        r_b = roots_b.get(rid)
        if not isinstance(r_a, dict) or not isinstance(r_b, dict):
            return False
        if r_a.get("files") != r_b.get("files"):
            return False
    return True


def create_verified_backup(
    backups_root: Path,
    *,
    game_id: str,
    target_side: str,
    trigger: str,
    roots: list[tuple[str, Path, bool]],
) -> dict[str, Any]:
    """Snapshot all existing destination files for a game, fsync, verify SHA-256, and commit backup-meta.json.

    `roots` is a list of `(root_id, destination_path, is_file)`.
    On any error (e.g. ENOSPC), deletes ONLY the newly created incomplete backup directory and raises SaveSyncError.
    """
    game_dir = backups_root / safe_game_slug(game_id)
    created_backup_dir = False
    backup_dir: Path | None = None

    try:
        game_dir.mkdir(parents=True, exist_ok=True)
        seq = _next_backup_seq(game_dir)
        base_id = f"{utc_stamp_micros()}_{seq:06d}_{target_side}_{trigger}"
        backup_id = base_id
        cand_dir = game_dir / backup_id
        if cand_dir.exists() or cand_dir.is_symlink():
            backup_id = f"{base_id}_{secrets.token_hex(3)}"
            cand_dir = game_dir / backup_id

        cand_dir.mkdir(parents=False, exist_ok=False)
        backup_dir = cand_dir
        created_backup_dir = True
        files_dir = backup_dir / "files"
        files_dir.mkdir(parents=False, exist_ok=False)

        roots_meta: dict[str, Any] = {}
        live_stats: dict[str, dict[str, tuple[int, int, int, int, int]]] = {}
        total_files = 0
        total_bytes = 0

        for root_id, dst_path, is_file in roots:
            if not _SAFE_ROOT_ID_RE.match(root_id) or root_id in (".", ".."):
                raise SaveSyncError(EXIT_IO_ERROR, "invalid_root_id", f"Unsafe backup root id: {root_id!r}")
            file_entries: dict[str, dict[str, Any]] = {}
            root_live_stats: dict[str, tuple[int, int, int, int, int]] = {}
            collected = _collect_root_files(dst_path, is_file)
            for rel_path, abs_src in collected:
                out_path = files_dir / root_id / rel_path
                sha, fbytes, stat_sig = _copy_and_verify_backup_file(abs_src, out_path)
                file_entries[rel_path] = {"sha256": sha, "bytes": fbytes}
                root_live_stats[rel_path] = stat_sig
                total_files += 1
                total_bytes += fbytes
            roots_meta[root_id] = {
                "originalPath": str(dst_path),
                "isFile": is_file,
                "files": file_entries,
            }
            live_stats[root_id] = root_live_stats

        meta = {
            "schemaVersion": SCHEMA_VERSION,
            "complete": True,
            "seq": seq,
            "backupId": backup_id,
            "gameId": game_id,
            "createdAt": utc_now_iso(),
            "targetSide": target_side,
            "trigger": trigger,
            "emptyBeforeSync": total_files == 0,
            "totalFiles": total_files,
            "totalBytes": total_bytes,
            "roots": roots_meta,
        }
        write_json_atomic(backup_dir / "backup-meta.json", meta, mode=0o600)
        fsync_directory(backup_dir)
        fsync_directory(game_dir)
        return {
            "backupId": backup_id,
            "backupPath": str(backup_dir),
            "meta": meta,
            "liveStats": live_stats,
        }
    except Exception as exc:
        if created_backup_dir and backup_dir is not None:
            with contextlib.suppress(OSError):
                shutil.rmtree(str(backup_dir), ignore_errors=True)
        if isinstance(exc, SaveSyncError):
            raise
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "backup_failed",
            f"Failed to create pre-write backup for {game_id}: {exc}",
        ) from exc


def list_backups(backups_root: Path, game_id: str) -> list[dict[str, Any]]:
    """Return all completed backups belonging to `game_id`, sorted newest first."""
    game_dir = backups_root / safe_game_slug(game_id)
    if not game_dir.is_dir() or game_dir.is_symlink():
        return []
    found: list[dict[str, Any]] = []
    for child in game_dir.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        meta_path = child / "backup-meta.json"
        if not meta_path.is_file() or meta_path.is_symlink():
            continue
        try:
            meta = json.loads(read_file_bounded(meta_path, MAX_BACKUP_META_BYTES).decode("utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, SaveSyncError):
            continue
        if not isinstance(meta, dict) or meta.get("complete") is not True:
            continue
        if meta.get("gameId") not in (None, game_id):
            continue
        entry = dict(meta)
        entry["backupPath"] = str(child)
        found.append(entry)
    found.sort(key=lambda m: _backup_sort_key(m), reverse=True)
    return found


def verify_backup_integrity(backup_dir: Path, *, expected_game_id: str | None = None) -> dict[str, Any]:
    """Verify backup-meta.json confinement, filenames, sizes, and SHA-256 of every archived file before restore."""
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "corrupt_backup",
            f"Backup directory missing or symlinked: {backup_dir}.",
        )
    meta_path = backup_dir / "backup-meta.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "corrupt_backup",
            f"Backup metadata missing in {backup_dir}.",
        )
    try:
        meta = json.loads(read_file_bounded(meta_path, MAX_BACKUP_META_BYTES).decode("utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, SaveSyncError) as exc:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "corrupt_backup",
            f"Backup metadata unreadable in {backup_dir}: {exc}",
        ) from exc
    if not isinstance(meta, dict) or meta.get("complete") is not True:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "corrupt_backup",
            f"Backup {backup_dir.name} is incomplete.",
        )
    if expected_game_id is not None and meta.get("gameId") != expected_game_id:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "corrupt_backup",
            f"Backup {backup_dir.name} belongs to {meta.get('gameId')!r}, not {expected_game_id!r}.",
        )

    files_root = backup_dir / "files"
    if files_root.exists() and files_root.is_symlink():
        raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Symlinked files root in {backup_dir}.")
    files_root_real = Path(os.path.realpath(str(files_root)))

    roots_meta = meta.get("roots")
    if not isinstance(roots_meta, dict):
        raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Malformed roots in {backup_dir}.")

    for root_id, root_info in roots_meta.items():
        if not isinstance(root_id, str) or not _SAFE_ROOT_ID_RE.match(root_id) or root_id in (".", ".."):
            raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Invalid rootId {root_id!r} in {backup_dir}.")
        files_map = root_info.get("files") if isinstance(root_info, dict) else None
        if not isinstance(files_map, dict):
            raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Malformed files map in {backup_dir}.")

        rel_keys = [str(k) for k in files_map.keys()]
        if not all(isinstance(k, str) for k in files_map.keys()):
            raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Non-string file key in {backup_dir}.")
        ok_fn, _, msg_fn = validate_windows_filenames(rel_keys)
        if not ok_fn:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "corrupt_backup",
                f"Unsafe relative filename in backup {backup_dir.name}: {msg_fn}",
            )

        root_dir = files_root / root_id
        if root_dir.exists() and root_dir.is_symlink():
            raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Symlinked root folder in {backup_dir.name}.")

        for rel_path, fmeta in files_map.items():
            if not isinstance(fmeta, dict):
                raise SaveSyncError(EXIT_IO_ERROR, "corrupt_backup", f"Malformed entry for {rel_path} in {backup_dir.name}.")
            # Walk components with lstat so intermediate symlinks inside backup files/ are rejected
            cur = root_dir
            for part in rel_path.split("/"):
                cur = cur / part
                try:
                    st = os.lstat(str(cur))
                except OSError as exc:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "corrupt_backup",
                        f"Archived file missing in backup {backup_dir.name}: {rel_path}",
                    ) from exc
                if stat.S_ISLNK(st.st_mode):
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "corrupt_backup",
                        f"Symlink detected in backup {backup_dir.name}: {rel_path}",
                    )
            archived = cur
            try:
                Path(os.path.realpath(str(archived))).relative_to(files_root_real)
            except ValueError as exc:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "corrupt_backup",
                    f"Backup entry escapes archive root in {backup_dir.name}: {rel_path}",
                ) from exc

            st_arch = os.lstat(str(archived))
            if not stat.S_ISREG(st_arch.st_mode):
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "corrupt_backup",
                    f"Archived entry is not a regular file in {backup_dir.name}: {rel_path}",
                )
            expected_bytes = fmeta.get("bytes")
            if isinstance(expected_bytes, int) and st_arch.st_size != expected_bytes:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "corrupt_backup",
                    f"Backup size mismatch for {rel_path} in {backup_dir.name} "
                    f"(expected {expected_bytes}, got {st_arch.st_size}).",
                )
            actual = _sha256_file(archived)
            expected = str(fmeta.get("sha256") or "")
            if actual != expected:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "corrupt_backup",
                    f"Backup checksum mismatch for {rel_path} in {backup_dir.name} "
                    f"(expected {expected[:12]}, got {actual[:12]}).",
                )
    return meta


def prune_backups(
    backups_root: Path,
    game_id: str,
    *,
    keep: int = DEFAULT_KEEP_BACKUPS,
    pinned_id: str | None = None,
) -> int:
    """Delete incomplete backup folders and prune completed backups older than the newest `keep`."""
    game_dir = backups_root / safe_game_slug(game_id)
    if not game_dir.is_dir() or game_dir.is_symlink():
        return 0

    completed: list[tuple[tuple[int, str, str], str, Path]] = []
    removed = 0
    for child in list(game_dir.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        meta_path = child / "backup-meta.json"
        meta: dict[str, Any] | None = None
        if meta_path.is_file() and not meta_path.is_symlink():
            try:
                raw = json.loads(read_file_bounded(meta_path, MAX_BACKUP_META_BYTES).decode("utf-8"))
                if isinstance(raw, dict) and raw.get("complete") is True:
                    meta = raw
            except (OSError, json.JSONDecodeError, UnicodeDecodeError, SaveSyncError):
                meta = None
        if meta is None:
            shutil.rmtree(str(child), ignore_errors=True)
            removed += 1
        elif meta.get("gameId") not in (None, game_id):
            # Never touch or prune another game's backup if slugs ever collided
            continue
        else:
            bid = str(meta.get("backupId", child.name))
            completed.append((_backup_sort_key(meta, bid), bid, child))

    completed.sort(key=lambda t: t[0], reverse=True)
    kept_count = 0
    for _, bid, bpath in completed:
        if pinned_id and bid == pinned_id:
            continue
        if kept_count < keep:
            kept_count += 1
            continue
        shutil.rmtree(str(bpath), ignore_errors=True)
        removed += 1

    with contextlib.suppress(OSError):
        fsync_directory(game_dir)
    return removed
