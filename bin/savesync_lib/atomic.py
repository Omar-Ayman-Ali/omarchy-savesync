"""Atomic file copy (temp -> fsync -> SHA-256 disk verify -> os.replace) and rollback journal."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import EXIT_IO_ERROR, EXIT_RUNNING, SaveSyncError
from .config import fsync_directory
from .mounts import ALLOWED_PROFILE_ALIAS_NAMES

TEMP_PREFIX = ".savesync.tmp."
_TEMP_PID_RE = re.compile(r"^\.savesync\.tmp\.(\d+)\.")

FaultHook = Callable[[str, Path], None]


def is_temp_file(name: str) -> bool:
    return name.startswith(TEMP_PREFIX)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cleanup_stale_temps(root_path: Path, *, is_file: bool = False) -> int:
    """Remove leftover `.savesync.tmp.<pid>.*` regular files left behind by crashed/dead processes."""
    removed = 0
    if is_file:
        parent = root_path.parent
        if not parent.is_dir() or parent.is_symlink():
            return 0
        suffix = f".{root_path.name}"
        try:
            entries = list(os.scandir(str(parent)))
        except OSError:
            return 0
        for entry in entries:
            fname = entry.name
            if not (is_temp_file(fname) and fname.endswith(suffix)):
                continue
            m = _TEMP_PID_RE.match(fname)
            if not m or _pid_is_alive(int(m.group(1))):
                continue
            try:
                st = os.lstat(entry.path)
                if stat.S_ISREG(st.st_mode):
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                pass
        return removed

    if not root_path.is_dir() or root_path.is_symlink():
        return 0
    for cur_dir, _, files in os.walk(str(root_path), followlinks=False):
        for fname in files:
            if not is_temp_file(fname):
                continue
            m = _TEMP_PID_RE.match(fname)
            if not m or _pid_is_alive(int(m.group(1))):
                continue
            target = Path(cur_dir) / fname
            try:
                st = os.lstat(str(target))
                if stat.S_ISREG(st.st_mode):
                    target.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def sha256_file(path: Path) -> str:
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
                "non_regular_source",
                f"Refusing to hash non-regular file: {path}",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(handle.fileno(), True)
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_safe_target_ancestors(
    target_path: Path,
    confinement_root: Path,
    *,
    save_root: Path | None = None,
    create_dirs: bool = False,
) -> list[Path]:
    """Verify (and optionally create) parent directories under confinement_root without unsafe symlinks.

    Returns any newly created directory paths in creation order.
    """
    conf_real = Path(os.path.realpath(str(confinement_root)))
    try:
        rel = target_path.parent.relative_to(confinement_root)
        base_cur = confinement_root
    except ValueError:
        try:
            rel = target_path.parent.relative_to(conf_real)
            base_cur = conf_real
        except ValueError as exc:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "path_outside_confinement",
                f"Target path {target_path} escapes allowed root {confinement_root}.",
            ) from exc

    save_depth: int | None = None
    if save_root is not None:
        for cand_base in (base_cur, confinement_root, conf_real):
            try:
                s_rel = save_root.relative_to(cand_base)
                if not any(p in ("", ".", "..") for p in s_rel.parts):
                    save_depth = len(s_rel.parts)
                    break
            except ValueError:
                continue

    created: list[Path] = []
    cur = base_cur
    for idx, part in enumerate(rel.parts):
        if part in ("", ".", ".."):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "invalid_path",
                f"Refusing path traversal component {part!r} in {target_path}.",
            )
        cur = cur / part
        at_or_below_save_root = save_depth is None or (idx + 1) >= save_depth
        if cur.is_symlink():
            if not at_or_below_save_root and part.casefold() in ALLOWED_PROFILE_ALIAS_NAMES:
                resolved = Path(os.path.realpath(str(cur)))
                try:
                    resolved.relative_to(conf_real)
                    if resolved.is_dir():
                        continue
                except ValueError:
                    pass
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing to traverse symlink directory while accessing {target_path}: {cur}",
            )
        if not cur.exists():
            if create_dirs:
                cur.mkdir(mode=0o755)
                created.append(cur)
        elif not cur.is_dir():
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "not_a_directory",
                f"Expected directory at {cur} while preparing {target_path}.",
            )
    return created


def ensure_safe_parent_dirs(
    dst_file: Path,
    confinement_root: Path,
    *,
    save_root: Path | None = None,
) -> list[Path]:
    """Create missing parent directories under confinement_root, refusing symlinks."""
    return verify_safe_target_ancestors(
        dst_file,
        confinement_root,
        save_root=save_root,
        create_dirs=True,
    )


def atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    expected_sha256: str | None = None,
    confinement_root: Path | None = None,
    save_root: Path | None = None,
    fault_hook: FaultHook | None = None,
) -> tuple[str, int]:
    """Copy `src` to `dst` atomically with O_NOFOLLOW, source stability check, fsync, and disk SHA-256 verify."""
    if confinement_root is not None:
        ensure_safe_parent_dirs(dst, confinement_root, save_root=save_root)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)

    # Refuse writing through an existing destination symlink or non-empty directory
    try:
        dst_st = os.lstat(str(dst))
    except FileNotFoundError:
        dst_st = None
    if dst_st is not None:
        if stat.S_ISLNK(dst_st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing to overwrite destination symlink: {dst}",
            )
        if stat.S_ISDIR(dst_st.st_mode):
            try:
                os.rmdir(str(dst))
            except OSError as exc:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "destination_is_directory",
                    f"Cannot overwrite non-empty directory with save file at {dst}: {exc}",
                ) from exc
        elif not stat.S_ISREG(dst_st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "invalid_save_entry",
                f"Refusing to overwrite special destination entry: {dst}",
            )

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
                f"Refusing to read symlink source file: {src}",
            ) from exc
        raise

    try:
        st_before = os.fstat(src_fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "non_regular_source",
                f"Refusing to copy non-regular source file: {src}",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(src_fd, True)
    except Exception:
        with contextlib.suppress(OSError):
            os.close(src_fd)
        raise

    nonce = secrets.token_hex(4)
    tmp_path = dst.parent / f"{TEMP_PREFIX}{os.getpid()}.{nonce}.{dst.name}"
    tmp_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(tmp_path), tmp_flags, 0o644)
    try:
        stream_hasher = hashlib.sha256()
        total_bytes = 0
        with os.fdopen(src_fd, "rb") as fin, os.fdopen(fd, "wb") as fout:
            src_fd = -1
            fd = -1  # owned by fout now
            while True:
                chunk = fin.read(1024 * 1024)
                if not chunk:
                    break
                stream_hasher.update(chunk)
                fout.write(chunk)
                total_bytes += len(chunk)
            if fault_hook:
                fault_hook("after_tmp_write", dst)
            fout.flush()
            os.fsync(fout.fileno())
            st_fd_after = os.fstat(fin.fileno())

        # Re-stat source path and open fd to catch concurrent game writes or atomic renames (TOCTOU guard)
        try:
            st_path_after = os.lstat(str(src))
        except OSError as exc:
            raise SaveSyncError(
                EXIT_RUNNING,
                "source_mutated_during_copy",
                f"Source file disappeared while copying (game may have started): {src}",
            ) from exc

        before_sig = (st_before.st_dev, st_before.st_ino, st_before.st_size, st_before.st_mtime_ns)
        fd_after_sig = (st_fd_after.st_dev, st_fd_after.st_ino, st_fd_after.st_size, st_fd_after.st_mtime_ns)
        path_after_sig = (st_path_after.st_dev, st_path_after.st_ino, st_path_after.st_size, st_path_after.st_mtime_ns)
        if before_sig != fd_after_sig or before_sig != path_after_sig:
            raise SaveSyncError(
                EXIT_RUNNING,
                "source_mutated_during_copy",
                f"Source file changed while copying (game may have started): {src}",
            )

        stream_hex = stream_hasher.hexdigest()
        if expected_sha256 is not None and stream_hex != expected_sha256:
            raise SaveSyncError(
                EXIT_RUNNING,
                "source_hash_changed",
                f"Source file hash changed before replace: {src}",
            )

        # Post-write disk verification (re-read temp file from destination filesystem with O_NOFOLLOW)
        disk_hex = sha256_file(tmp_path)
        if disk_hex != stream_hex:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "verify_after_write_failed",
                f"Destination disk SHA-256 verification failed for {dst} "
                f"(wrote {stream_hex[:12]}, read back {disk_hex[:12]}).",
            )

        if fault_hook:
            fault_hook("before_replace", dst)

        os.replace(str(tmp_path), str(dst))

        if fault_hook:
            fault_hook("after_replace", dst)

        return disk_hex, total_bytes
    except Exception:
        if src_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(src_fd)
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@dataclass
class ReplacedEntry:
    dst: Path
    backup_src: Path | None  # None means file did not exist before sync (rollback = unlink)
    backup_sha256: str | None = None
    confinement_root: Path | None = None
    save_root: Path | None = None


@dataclass
class RollbackJournal:
    """Tracks every replaced/added/deleted file in a multi-file sync so mid-sync failure rolls back cleanly."""

    entries: list[ReplacedEntry] = field(default_factory=list)
    touched_dirs: set[Path] = field(default_factory=set)

    def record(
        self,
        dst: Path,
        backup_src: Path | None,
        backup_sha256: str | None = None,
        *,
        confinement_root: Path | None = None,
        save_root: Path | None = None,
    ) -> None:
        self.entries.append(
            ReplacedEntry(
                dst=dst,
                backup_src=backup_src,
                backup_sha256=backup_sha256,
                confinement_root=confinement_root,
                save_root=save_root,
            )
        )
        self.touched_dirs.add(dst.parent)

    def fsync_all_dirs(self) -> None:
        for d in sorted(self.touched_dirs):
            if d.is_dir() and not d.is_symlink():
                fsync_directory(d)

    def rollback(self) -> tuple[bool, list[str]]:
        """Restore every previously replaced/deleted file from backup and unlink newly created files."""
        errors: list[str] = []
        for entry in reversed(self.entries):
            try:
                if entry.backup_src is not None:
                    # Pre-existing file was overwritten or deleted: MUST restore from backup (never unlink!)
                    atomic_copy_file(
                        entry.backup_src,
                        entry.dst,
                        expected_sha256=entry.backup_sha256,
                        confinement_root=entry.confinement_root,
                        save_root=entry.save_root,
                    )
                else:
                    # Newly added file: unlink safely and prune empty newly-created subdirs inside save_root
                    try:
                        st = os.lstat(str(entry.dst))
                        if stat.S_ISREG(st.st_mode):
                            entry.dst.unlink()
                    except FileNotFoundError:
                        pass
                    if entry.save_root is not None:
                        cur = entry.dst.parent
                        while cur != entry.save_root and entry.save_root in cur.parents:
                            try:
                                if not cur.is_symlink():
                                    cur.rmdir()
                                cur = cur.parent
                            except OSError:
                                break
            except Exception as exc:
                errors.append(f"{entry.dst}: {exc}")
        for d in sorted(self.touched_dirs):
            if d.is_dir() and not d.is_symlink():
                with contextlib.suppress(OSError):
                    fsync_directory(d)
        return (len(errors) == 0, errors)
