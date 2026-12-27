"""Atomic file copy (temp -> fsync -> SHA-256 disk verify -> os.replace) and rollback journal."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import os
import re
import secrets
import stat
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import EXIT_CONFLICT, EXIT_IO_ERROR, EXIT_RUNNING, EXIT_UNSUPPORTED, SaveSyncError
from .config import fsync_dir_fd
from .mounts import ALLOWED_PROFILE_ALIAS_NAMES

TEMP_PREFIX = ".savesync.tmp."
_TEMP_PID_RE = re.compile(r"^\.savesync\.tmp\.(\d+)\.")
DISPLACED_PREFIX = ".savesync.displaced."
_DISPLACED_PID_RE = re.compile(r"^\.savesync\.displaced\.(\d+)\.([0-9a-f]{16,32})\.(.+)\Z", re.DOTALL)
_DISPLACED_TRUNCATED_MARKER = "~."
_NAME_MAX_BYTES = 255
_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_RO_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_MAX_ALIAS_HOPS = 8
_MAX_CLEANUP_DEPTH = 64
_RENAME_NOREPLACE = 1
_UNSUPPORTED_RENAMEAT2_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "ENOSYS", None),
        getattr(errno, "EINVAL", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
    )
    if e is not None
)
_UNSUPPORTED_LINK_ERRNOS = _UNSUPPORTED_RENAMEAT2_ERRNOS | frozenset(
    e for e in (getattr(errno, "EPERM", None),) if e is not None
)


def _load_renameat2() -> Any:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            return None
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        return fn
    except (OSError, AttributeError):
        return None


_RENAMEAT2_FN = _load_renameat2()


def _renameat2_noreplace(parent_fd: int, src_name: str, dst_name: str) -> None:
    if _RENAMEAT2_FN is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    src_b = os.fsencode(src_name)
    dst_b = os.fsencode(dst_name)
    ctypes.set_errno(0)
    rc = _RENAMEAT2_FN(parent_fd, src_b, parent_fd, dst_b, _RENAME_NOREPLACE)
    if rc != 0:
        err = ctypes.get_errno()
        if err == 0:
            err = errno.EIO
        raise OSError(err, os.strerror(err), dst_name)


def _replace_noreplace(
    parent_fd: int,
    tmp_name: str,
    leaf_name: str,
    dst_display: Path | str,
) -> None:
    """Atomically publish `tmp_name` at `leaf_name` only if `leaf_name` does not exist.

    Fails closed with `atomic_create_unsupported` if neither `renameat2(RENAME_NOREPLACE)`
    nor `linkat` is supported by the destination filesystem (never falls back to stat+replace).
    """
    try:
        _renameat2_noreplace(parent_fd, tmp_name, leaf_name)
        return
    except OSError as exc:
        if exc.errno == errno.EEXIST or exc.errno not in _UNSUPPORTED_RENAMEAT2_ERRNOS:
            raise

    # Filesystem or kernel lacks renameat2(RENAME_NOREPLACE): fall back to atomic linkat + unlinkat.
    try:
        os.link(
            tmp_name,
            leaf_name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
            follow_symlinks=False,
        )
    except OSError as link_exc:
        if link_exc.errno == errno.EEXIST:
            raise
        if link_exc.errno in _UNSUPPORTED_LINK_ERRNOS:
            raise SaveSyncError(
                EXIT_UNSUPPORTED,
                "atomic_create_unsupported",
                f"Destination filesystem does not support atomic no-replace file creation for {dst_display} "
                f"(renameat2(RENAME_NOREPLACE) and linkat are unsupported).",
            ) from link_exc
        raise
    # `leaf_name` is published at this point. A leftover private hard link is harmless, so failing
    # to remove it must not make the caller believe the publish did not happen.
    with contextlib.suppress(OSError):
        os.unlink(tmp_name, dir_fd=parent_fd)


def _displace_noreplace(
    parent_fd: int,
    leaf_name: str,
    displaced_name: str,
    dst_display: Path | str,
) -> None:
    """Atomically rename a live shared `leaf_name` to private `displaced_name` without overwriting.

    NEVER falls back to `linkat` + `unlinkat`: unlinking a live shared `leaf_name` after `linkat`
    could delete a concurrent game save renamed onto `leaf_name` in between.
    """
    try:
        _renameat2_noreplace(parent_fd, leaf_name, displaced_name)
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_RENAMEAT2_ERRNOS:
            raise SaveSyncError(
                EXIT_UNSUPPORTED,
                "atomic_create_unsupported",
                f"Destination filesystem does not support atomic renameat2(RENAME_NOREPLACE) "
                f"needed to safely guard {dst_display}.",
            ) from exc
        raise


def probe_noreplace_support(
    root_path: Path,
    confinement_root: Path | None = None,
    *,
    save_root: Path | None = None,
    is_file: bool = False,
    require_renameat2: bool = True,
) -> None:
    """Verify the destination filesystem supports atomic no-replace operations before any mutation."""
    start_dir = root_path.parent if is_file else root_path
    conf_real = (
        Path(os.path.realpath(str(confinement_root)))
        if confinement_root is not None
        else None
    )

    cand = start_dir
    while True:
        with PinnedTargetDir(
            cand / ".savesync-noreplace-probe",
            confinement_root,
            save_root=save_root,
            create_dirs=False,
        ) as pinned:
            if pinned.parent_fd is not None:
                nonce = secrets.token_hex(8)
                probe_src = f"{TEMP_PREFIX}{os.getpid()}.{nonce}.probe_src"
                probe_dst = f"{TEMP_PREFIX}{os.getpid()}.{nonce}.probe_dst"
                probe_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                pfd = os.open(probe_src, probe_flags, 0o600, dir_fd=pinned.parent_fd)
                os.close(pfd)
                try:
                    if require_renameat2:
                        _displace_noreplace(
                            pinned.parent_fd,
                            probe_src,
                            probe_dst,
                            root_path,
                        )
                    else:
                        _replace_noreplace(
                            pinned.parent_fd,
                            probe_src,
                            probe_dst,
                            root_path,
                        )
                    return
                finally:
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.unlink(probe_src, dir_fd=pinned.parent_fd)
                    with contextlib.suppress(FileNotFoundError, OSError):
                        os.unlink(probe_dst, dir_fd=pinned.parent_fd)

        if confinement_root is not None:
            if cand == confinement_root or (conf_real is not None and cand == conf_real):
                break
        parent = cand.parent
        if parent == cand:
            break
        if confinement_root is not None:
            inside = False
            for base in (confinement_root, conf_real):
                if base is None:
                    continue
                try:
                    parent.relative_to(base)
                    inside = True
                    break
                except ValueError:
                    continue
            if not inside:
                break
        cand = parent

FaultHook = Callable[[str, Path], None]


def is_temp_file(name: str) -> bool:
    return name.startswith(TEMP_PREFIX)


def is_displaced_file(name: str) -> bool:
    return name.startswith(DISPLACED_PREFIX)


def is_internal_file(name: str) -> bool:
    return is_temp_file(name) or is_displaced_file(name)


def _truncate_filename_bytes(name: str, max_bytes: int) -> str:
    """Truncate `name` so its filesystem-encoded byte length does not exceed `max_bytes`."""
    if max_bytes <= 0:
        return "save"
    raw = os.fsencode(name)
    if len(raw) <= max_bytes:
        return name
    # Trim cleanly on a UTF-8 character boundary when possible.
    trimmed = raw[:max_bytes]
    while trimmed:
        try:
            decoded = trimmed.decode("utf-8")
            if decoded not in ("", ".", ".."):
                return decoded
        except UnicodeDecodeError:
            pass
        trimmed = trimmed[:-1]
    return "save"


def _make_temp_name(leaf_name: str) -> str:
    prefix = f"{TEMP_PREFIX}{os.getpid()}.{secrets.token_hex(4)}."
    budget = _NAME_MAX_BYTES - len(os.fsencode(prefix))
    short_leaf = _truncate_filename_bytes(leaf_name, budget)
    return f"{prefix}{short_leaf}"


def _make_displaced_name(leaf_name: str) -> str:
    pid = os.getpid()
    for nonce_bytes in (16, 8):
        nonce = secrets.token_hex(nonce_bytes)
        prefix = f"{DISPLACED_PREFIX}{pid}.{nonce}."
        cand = f"{prefix}{leaf_name}"
        if len(os.fsencode(cand)) <= _NAME_MAX_BYTES:
            return cand
    nonce = secrets.token_hex(8)
    prefix = f"{DISPLACED_PREFIX}{pid}.{nonce}.{_DISPLACED_TRUNCATED_MARKER}"
    budget = _NAME_MAX_BYTES - len(os.fsencode(prefix))
    short_leaf = _truncate_filename_bytes(leaf_name, budget)
    return f"{prefix}{short_leaf}"


def _publish_conflict_sidecar(
    parent_fd: int,
    displaced_name: str,
    leaf_name: str,
    display_path: Path | str,
) -> str:
    """Move an isolated displaced file to a visible `*.savesync-conflict-<ts>` sidecar using no-replace."""
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for attempt in range(8):
        suffix = "" if attempt == 0 else f"-{secrets.token_hex(4)}"
        tail = f".savesync-conflict-{ts}{suffix}"
        budget = _NAME_MAX_BYTES - len(os.fsencode(tail))
        base = _truncate_filename_bytes(leaf_name, budget)
        sidecar_name = f"{base}{tail}"
        try:
            _replace_noreplace(parent_fd, displaced_name, sidecar_name, display_path)
            fsync_dir_fd(parent_fd)
            return sidecar_name
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                continue
            raise
    raise SaveSyncError(
        EXIT_IO_ERROR,
        "conflict_sidecar_failed",
        f"Unable to allocate conflict sidecar name for {display_path}.",
    )


def _restore_displaced_or_sidecar(
    parent_fd: int,
    displaced_name: str,
    leaf_name: str,
    display_path: Path | str,
) -> str | None:
    """Move a displaced file back to `leaf_name` with no-replace, or keep it as a visible sidecar on EEXIST."""
    try:
        _replace_noreplace(parent_fd, displaced_name, leaf_name, display_path)
        fsync_dir_fd(parent_fd)
        return None
    except OSError as exc:
        if exc.errno != errno.EEXIST:
            raise
    return _publish_conflict_sidecar(parent_fd, displaced_name, leaf_name, display_path)


def _displace_and_verify(
    parent_fd: int,
    leaf_name: str,
    *,
    expected_sha256: str | None = None,
    expected_stat: tuple[int, int, int, int, int] | None = None,
    display_path: Path | str,
    conflict_code: str = "destination_changed_during_sync",
    fault_hook: FaultHook | None = None,
) -> tuple[str, tuple[int, int, int, int, int]]:
    """Atomically displace `leaf_name` to a private name and verify it matches the expected receipt/snapshot.

    Returns `(displaced_name, verified_stat)` while the file remains isolated under `parent_fd`;
    pass both to `_discard_displaced` once the file is no longer needed.
    If verification fails, restores `displaced_name` back to `leaf_name` (or a visible conflict sidecar
    if `leaf_name` was recreated concurrently) and raises `SaveSyncError(EXIT_CONFLICT, conflict_code, ...)`.
    """
    try:
        pre_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise SaveSyncError(
            EXIT_CONFLICT,
            conflict_code,
            f"Destination file disappeared before verification: {display_path}",
        ) from exc
    if stat.S_ISLNK(pre_st.st_mode):
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "symlink_in_save_path",
            f"Refusing symlink destination entry: {display_path}",
        )
    if not stat.S_ISREG(pre_st.st_mode):
        raise SaveSyncError(
            EXIT_CONFLICT,
            conflict_code,
            f"Destination file was replaced by a non-regular entry: {display_path}",
        )
    if expected_stat is not None and _stat_sig(pre_st) != expected_stat:
        raise SaveSyncError(
            EXIT_CONFLICT,
            conflict_code,
            f"Destination file changed concurrently: {display_path}",
        )

    displaced_name = _make_displaced_name(leaf_name)
    try:
        _displace_noreplace(parent_fd, leaf_name, displaced_name, display_path)
    except FileNotFoundError as exc:
        raise SaveSyncError(
            EXIT_CONFLICT,
            conflict_code,
            f"Destination file disappeared before displace: {display_path}",
        ) from exc

    keep_displaced = False
    try:
        if fault_hook:
            fault_hook("after_displace", Path(display_path))

        try:
            fd = os.open(displaced_name, _FILE_RO_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "symlink_in_save_path",
                    f"Refusing symlink displaced entry: {display_path}",
                ) from exc
            raise

        mismatch_reason: str | None = None
        try:
            verified_sig = _stat_sig(os.fstat(fd))
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                mismatch_reason = "displaced entry is not a regular file"
            elif expected_stat is not None and (
                verified_sig[:4] != expected_stat[:4] or verified_sig[4] < expected_stat[4]
            ):
                mismatch_reason = "file metadata changed concurrently"
            if mismatch_reason is None and expected_sha256 is not None:
                digest = hashlib.sha256()
                with contextlib.suppress(OSError):
                    os.set_blocking(fd, True)
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                if digest.hexdigest() != expected_sha256:
                    mismatch_reason = "file content changed concurrently"
                elif _stat_sig(os.fstat(fd)) != verified_sig:
                    # A process that already had the file open wrote to it behind the hash.
                    mismatch_reason = "file was written while being verified"
        finally:
            os.close(fd)

        if mismatch_reason is not None:
            sidecar = _restore_displaced_or_sidecar(
                parent_fd,
                displaced_name,
                leaf_name,
                display_path,
            )
            keep_displaced = True  # already moved back or to sidecar
            details: dict[str, Any] = {}
            if sidecar is not None:
                details["sidecar"] = str(Path(display_path).parent / sidecar)
            raise SaveSyncError(
                EXIT_CONFLICT,
                conflict_code,
                f"Destination file changed concurrently ({mismatch_reason}): {display_path}",
                details=details,
            )

        keep_displaced = True
        return displaced_name, verified_sig
    finally:
        if not keep_displaced:
            with contextlib.suppress(OSError, SaveSyncError):
                _restore_displaced_or_sidecar(
                    parent_fd,
                    displaced_name,
                    leaf_name,
                    display_path,
                )


def _discard_displaced(
    parent_fd: int,
    displaced_name: str,
    verified_sig: tuple[int, int, int, int, int],
    leaf_name: str,
    *,
    display_path: Path | str,
    conflict_code: str,
) -> None:
    """Unlink a displaced file, unless it was written after `_displace_and_verify` approved it.

    Renaming does not detach a process that already has the file open, so its late writes land in the
    displaced inode. Those are moved back (or kept as a sidecar) and reported instead of being unlinked.
    """
    st = os.stat(displaced_name, dir_fd=parent_fd, follow_symlinks=False)
    if _stat_sig(st) == verified_sig:
        os.unlink(displaced_name, dir_fd=parent_fd)
        return
    sidecar = _restore_displaced_or_sidecar(parent_fd, displaced_name, leaf_name, display_path)
    raise SaveSyncError(
        EXIT_CONFLICT,
        conflict_code,
        f"Destination file was written through an open handle while being replaced: {display_path}",
        details={"sidecar": str(Path(display_path).parent / sidecar)} if sidecar else {},
    )


@dataclass(frozen=True)
class WriteReceipt:
    """Identity and content receipt of a file published by `atomic_copy_file`."""

    sha256: str
    size: int
    stat_sig: tuple[int, int, int, int, int]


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


def _boot_time_ns() -> int:
    return time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _displaced_owner_is_alive(pid: int, st: os.stat_result) -> bool:
    """After a crash and reboot the PID may belong to an unrelated process, so also check the boot time."""
    return st.st_ctime_ns >= _boot_time_ns() and _pid_is_alive(pid)


def _scan_dirfd_for_stale_temps(
    dir_fd: int,
    *,
    suffix: str | None = None,
    collect_subdirs: bool = False,
    logger: Any = None,
) -> tuple[int, list[str]]:
    """Unlink dead-PID `.savesync.tmp.*` regular files and recover dead-PID `.savesync.displaced.*` files inside `dir_fd`."""
    removed = 0
    subdirs: list[str] = []
    try:
        with os.scandir(dir_fd) as it:
            names = [entry.name for entry in it]
    except OSError:
        return 0, []

    for fname in names:
        try:
            st = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if collect_subdirs and stat.S_ISDIR(st.st_mode):
            subdirs.append(fname)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if is_temp_file(fname):
            if suffix is not None and not fname.endswith(suffix):
                continue
            m = _TEMP_PID_RE.match(fname)
            if not m or _pid_is_alive(int(m.group(1))):
                continue
            try:
                os.unlink(fname, dir_fd=dir_fd)
                removed += 1
            except OSError:
                pass
            continue
        if is_displaced_file(fname):
            if suffix is not None and not fname.endswith(suffix):
                continue
            dm = _DISPLACED_PID_RE.match(fname)
            if not dm or _displaced_owner_is_alive(int(dm.group(1)), st):
                continue
            orig_leaf = dm.group(3)
            was_truncated = orig_leaf.startswith(_DISPLACED_TRUNCATED_MARKER)
            if was_truncated:
                orig_leaf = orig_leaf[len(_DISPLACED_TRUNCATED_MARKER) :]
            if (
                orig_leaf in ("", ".", "..")
                or "/" in orig_leaf
                or "\x00" in orig_leaf
            ):
                continue
            # Never unlink a displaced file: restore it to orig_leaf with no-replace, or keep as conflict sidecar.
            try:
                if was_truncated:
                    sidecar = _publish_conflict_sidecar(dir_fd, fname, orig_leaf, orig_leaf)
                else:
                    sidecar = _restore_displaced_or_sidecar(dir_fd, fname, orig_leaf, orig_leaf)
                if logger is not None:
                    if sidecar is None:
                        logger.warning("DISPLACED_RECOVERED file=%s from=%s", orig_leaf, fname)
                    else:
                        logger.warning("DISPLACED_CONFLICT sidecar=%s from=%s", sidecar, fname)
            except (OSError, SaveSyncError):
                pass
    return removed, subdirs


def cleanup_stale_temps(root_path: Path, *, is_file: bool = False, logger: Any = None) -> int:
    """Remove leftover dead-PID `.savesync.tmp.*` files and recover dead-PID `.savesync.displaced.*` files."""
    if is_file:
        try:
            parent_fd = os.open(str(root_path.parent), _DIR_OPEN_FLAGS)
        except OSError:
            return 0
        try:
            removed, _ = _scan_dirfd_for_stale_temps(
                parent_fd,
                suffix=f".{root_path.name}",
                collect_subdirs=False,
                logger=logger,
            )
            return removed
        finally:
            with contextlib.suppress(OSError):
                os.close(parent_fd)

    try:
        root_fd = os.open(str(root_path), _DIR_OPEN_FLAGS)
    except OSError:
        return 0

    removed_total = 0
    stack: list[tuple[int, list[str]]] = []
    try:
        removed_here, subdirs = _scan_dirfd_for_stale_temps(
            root_fd, collect_subdirs=True, logger=logger
        )
        removed_total += removed_here
        stack.append((root_fd, subdirs))
        root_fd = -1
        while stack:
            cur_fd, pending_subdirs = stack[-1]
            if not pending_subdirs:
                stack.pop()
                with contextlib.suppress(OSError):
                    os.close(cur_fd)
                continue
            sub_name = pending_subdirs.pop()
            if len(stack) >= _MAX_CLEANUP_DEPTH:
                continue
            try:
                child_fd = os.open(sub_name, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError:
                continue
            try:
                removed_child, child_subdirs = _scan_dirfd_for_stale_temps(
                    child_fd,
                    collect_subdirs=True,
                    logger=logger,
                )
                removed_total += removed_child
                stack.append((child_fd, child_subdirs))
                child_fd = -1
            finally:
                if child_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(child_fd)
        return removed_total
    finally:
        if root_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(root_fd)
        while stack:
            leftover_fd, _ = stack.pop()
            with contextlib.suppress(OSError):
                os.close(leftover_fd)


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


def _sha256_at_dirfd(
    parent_fd: int,
    name: str,
    *,
    expected_dev_ino: tuple[int, int] | None = None,
    display_path: Path | str | None = None,
) -> str:
    label = display_path if display_path is not None else name
    try:
        fd = os.open(name, _FILE_RO_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing to hash symlink: {label}",
            ) from exc
        raise
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "non_regular_source",
                f"Refusing to hash non-regular file: {label}",
            )
        if expected_dev_ino is not None and (st.st_dev, st.st_ino) != expected_dev_ino:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "verify_after_write_failed",
                f"Temp file identity changed before verification: {label}",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(handle.fileno(), True)
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _stat_sig(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _is_symlink_at(parent_fd: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        )
    except OSError:
        return False


def _is_symlink_path(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(str(path)).st_mode)
    except OSError:
        return False


class PinnedTargetDir:
    """Context manager pinning a target's parent directory via O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC."""

    def __init__(
        self,
        target_path: Path,
        confinement_root: Path | None = None,
        *,
        save_root: Path | None = None,
        create_dirs: bool = False,
        keep_chain: bool = False,
    ) -> None:
        self.target_path = target_path
        self.confinement_root = confinement_root
        self.save_root = save_root
        self.create_dirs = create_dirs
        self.keep_chain = keep_chain
        self.leaf_name = target_path.name
        self.parent_fd: int | None = None
        self.created_dirs: list[Path] = []
        self._chain: list[tuple[str, int]] = []
        self._conf_real: Path | None = None
        self.save_root_stack_idx: int | None = None

    def close(self) -> None:
        if self._chain:
            self.parent_fd = None
            while self._chain:
                _, fd = self._chain.pop()
                with contextlib.suppress(OSError):
                    os.close(fd)
        elif self.parent_fd is not None:
            fd = self.parent_fd
            self.parent_fd = None
            with contextlib.suppress(OSError):
                os.close(fd)

    def prune_empty_parents(self, *, fault_hook: FaultHook | None = None) -> None:
        """Remove empty parent directories strictly below `save_root` using pinned ancestor fds."""
        if self.save_root_stack_idx is None:
            return
        while len(self._chain) - 1 > self.save_root_stack_idx:
            child_name, child_fd = self._chain.pop()
            parent_fd = self._chain[-1][1]
            self.parent_fd = parent_fd
            with contextlib.suppress(OSError):
                os.close(child_fd)
            if fault_hook:
                if self._conf_real is not None:
                    dir_display = self._conf_real.joinpath(
                        *(name for name, _ in self._chain[1:]), child_name
                    )
                else:
                    dir_display = self.target_path.parent
                fault_hook("before_rmdir", dir_display)
            try:
                os.rmdir(child_name, dir_fd=parent_fd)
            except OSError:
                break
            fsync_dir_fd(parent_fd)

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _open_unconfined_parent(self) -> "PinnedTargetDir":
        parent = self.target_path.parent
        if self.create_dirs:
            parent.mkdir(parents=True, exist_ok=True)
        try:
            self.parent_fd = os.open(str(parent), _DIR_OPEN_FLAGS)
        except FileNotFoundError:
            if self.create_dirs:
                raise
            self.parent_fd = None
        except OSError as exc:
            if exc.errno == errno.ELOOP or (
                exc.errno == errno.ENOTDIR and _is_symlink_path(parent)
            ):
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "symlink_in_save_path",
                    f"Refusing to traverse symlink directory while accessing {self.target_path}: {parent}",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "not_a_directory",
                    f"Expected directory at {parent} while preparing {self.target_path}.",
                ) from exc
            raise
        return self

    def __enter__(self) -> "PinnedTargetDir":
        if (
            self.leaf_name in ("", ".", "..")
            or "/" in self.leaf_name
            or "\x00" in self.leaf_name
        ):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "invalid_path",
                f"Refusing invalid target filename {self.leaf_name!r} in {self.target_path}.",
            )
        if self.confinement_root is None:
            return self._open_unconfined_parent()

        confinement_root = self.confinement_root
        conf_real = Path(os.path.realpath(str(confinement_root)))
        try:
            rel = self.target_path.parent.relative_to(confinement_root)
            base_cur = confinement_root
        except ValueError:
            try:
                rel = self.target_path.parent.relative_to(conf_real)
                base_cur = conf_real
            except ValueError as exc:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "path_outside_confinement",
                    f"Target path {self.target_path} escapes allowed root {confinement_root}.",
                ) from exc

        for part in rel.parts:
            if part in ("", ".", "..") or "\x00" in part:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "invalid_path",
                    f"Refusing path traversal component {part!r} in {self.target_path}.",
                )

        save_depth: int | None = None
        if self.save_root is not None:
            for cand_base in (base_cur, confinement_root, conf_real):
                try:
                    s_rel = self.save_root.relative_to(cand_base)
                    if not any(p in ("", ".", "..") for p in s_rel.parts):
                        save_depth = len(s_rel.parts)
                        break
                except ValueError:
                    continue

        try:
            conf_fd = os.open(str(conf_real), _DIR_OPEN_FLAGS)
        except FileNotFoundError:
            if self.create_dirs:
                raise
            self.parent_fd = None
            return self
        except OSError as exc:
            if exc.errno == errno.ELOOP or (
                exc.errno == errno.ENOTDIR and _is_symlink_path(conf_real)
            ):
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "symlink_in_save_path",
                    f"Refusing to traverse symlink confinement root: {conf_real}",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "not_a_directory",
                    f"Confinement root is not a directory: {conf_real}",
                ) from exc
            raise

        dir_stack: list[tuple[str, int]] = [("", conf_fd)]
        self._conf_real = conf_real
        if save_depth == 0:
            self.save_root_stack_idx = 0
        pending: deque[tuple[str, bool, bool, bool]] = deque()
        for idx, part in enumerate(rel.parts):
            at_or_below_save_root = save_depth is None or (idx + 1) >= save_depth
            allow_alias = (not at_or_below_save_root) and (
                part.casefold() in ALLOWED_PROFILE_ALIAS_NAMES
            )
            is_save_root_boundary = save_depth is not None and (idx + 1) == save_depth
            pending.append((part, allow_alias, False, is_save_root_boundary))

        hops = 0
        try:
            while pending:
                part, allow_alias, from_alias, is_save_root_boundary = pending.popleft()
                if part in ("", "."):
                    continue
                if part == "..":
                    if len(dir_stack) <= 1:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "symlink_in_save_path",
                            f"Refusing alias symlink escaping confinement root while accessing {self.target_path}.",
                        )
                    _, popped_fd = dir_stack.pop()
                    with contextlib.suppress(OSError):
                        os.close(popped_fd)
                    continue

                cur_fd = dir_stack[-1][1]
                cur_display = conf_real.joinpath(*(name for name, _ in dir_stack[1:]), part)
                try:
                    next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                    dir_stack.append((part, next_fd))
                    if is_save_root_boundary:
                        self.save_root_stack_idx = len(dir_stack) - 1
                    continue
                except FileNotFoundError:
                    if from_alias:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "symlink_in_save_path",
                            f"Refusing dangling alias symlink target while accessing {self.target_path}: {cur_display}",
                        )
                    if not self.create_dirs:
                        self.parent_fd = None
                        return self
                    try:
                        os.mkdir(part, 0o755, dir_fd=cur_fd)
                        self.created_dirs.append(cur_display)
                    except FileExistsError:
                        pass
                    try:
                        next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                    except OSError as mk_exc:
                        if mk_exc.errno == errno.ELOOP or (
                            mk_exc.errno == errno.ENOTDIR and _is_symlink_at(cur_fd, part)
                        ):
                            raise SaveSyncError(
                                EXIT_IO_ERROR,
                                "symlink_in_save_path",
                                f"Refusing to traverse symlink directory while accessing {self.target_path}: {cur_display}",
                            ) from mk_exc
                        if mk_exc.errno == errno.ENOTDIR:
                            raise SaveSyncError(
                                EXIT_IO_ERROR,
                                "not_a_directory",
                                f"Expected directory at {cur_display} while preparing {self.target_path}.",
                            ) from mk_exc
                        raise
                    dir_stack.append((part, next_fd))
                    if is_save_root_boundary:
                        self.save_root_stack_idx = len(dir_stack) - 1
                    continue
                except OSError as exc:
                    if exc.errno == errno.ENOTDIR and not _is_symlink_at(cur_fd, part):
                        if from_alias:
                            raise SaveSyncError(
                                EXIT_IO_ERROR,
                                "symlink_in_save_path",
                                f"Refusing non-directory alias symlink target while accessing {self.target_path}: {cur_display}",
                            ) from exc
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "not_a_directory",
                            f"Expected directory at {cur_display} while preparing {self.target_path}.",
                        ) from exc
                    if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                        raise

                if not allow_alias:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "symlink_in_save_path",
                        f"Refusing to traverse symlink directory while accessing {self.target_path}: {cur_display}",
                    )
                hops += 1
                if hops > _MAX_ALIAS_HOPS:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "symlink_in_save_path",
                        f"Refusing excessive or looping profile alias symlink while accessing {self.target_path}: {cur_display}",
                    )
                try:
                    link_target = os.readlink(part, dir_fd=cur_fd)
                except OSError as r_exc:
                    if r_exc.errno == errno.EINVAL:
                        pending.appendleft((part, allow_alias, from_alias, is_save_root_boundary))
                        continue
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "symlink_in_save_path",
                        f"Refusing unreadable profile alias symlink while accessing {self.target_path}: {cur_display}",
                    ) from r_exc
                if not link_target or "\x00" in link_target:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "symlink_in_save_path",
                        f"Refusing invalid profile alias symlink while accessing {self.target_path}: {cur_display}",
                    )

                if os.path.isabs(link_target):
                    raw_target = Path(link_target)
                    rel_target: Path | None = None
                    for cand_conf in (conf_real, confinement_root):
                        try:
                            rel_target = raw_target.relative_to(cand_conf)
                            break
                        except ValueError:
                            continue
                    if rel_target is None:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "symlink_in_save_path",
                            f"Refusing profile alias symlink escaping confinement root: {cur_display} -> {link_target}",
                        )
                    while len(dir_stack) > 1:
                        _, popped_fd = dir_stack.pop()
                        with contextlib.suppress(OSError):
                            os.close(popped_fd)
                    expanded_parts = [p for p in rel_target.parts if p not in ("", ".")]
                else:
                    expanded_parts = [p for p in link_target.split("/") if p not in ("", ".")]

                for ep in reversed(expanded_parts):
                    if ep == "..":
                        pending.appendleft((ep, False, True, False))
                    else:
                        pending.appendleft(
                            (ep, ep.casefold() in ALLOWED_PROFILE_ALIAS_NAMES, True, False)
                        )

            if self.keep_chain:
                self._chain = list(dir_stack)
                dir_stack.clear()
                self.parent_fd = self._chain[-1][1]
            else:
                _, final_fd = dir_stack.pop()
                self.parent_fd = final_fd
            return self
        finally:
            while dir_stack:
                _, leftover_fd = dir_stack.pop()
                with contextlib.suppress(OSError):
                    os.close(leftover_fd)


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
    with PinnedTargetDir(
        target_path,
        confinement_root,
        save_root=save_root,
        create_dirs=create_dirs,
    ) as pinned:
        return list(pinned.created_dirs)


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
    expected_dst_sha256: str | None = None,
    expected_dst_stat: tuple[int, int, int, int, int] | None = None,
    dst_must_not_exist: bool = False,
    conflict_code: str = "destination_changed_during_sync",
    confinement_root: Path | None = None,
    save_root: Path | None = None,
    fault_hook: FaultHook | None = None,
    on_published: Callable[[WriteReceipt], None] | None = None,
) -> tuple[str, int]:
    """Copy `src` to `dst` atomically with dir_fd pinning, O_NOFOLLOW, source stability check, fsync, and disk SHA-256 verify.

    `on_published` runs as soon as `dst` holds the new file and before any later step that can fail,
    so a caller can journal the write even when this function goes on to raise.
    """
    check_existing_dst = expected_dst_sha256 is not None or expected_dst_stat is not None
    with PinnedTargetDir(
        dst,
        confinement_root,
        save_root=save_root,
        create_dirs=True,
    ) as pinned:
        parent_fd = pinned.parent_fd
        if parent_fd is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(dst.parent))
        leaf_name = pinned.leaf_name

        # Refuse writing through an existing destination symlink or non-empty directory
        try:
            dst_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            dst_st = None
        if dst_st is None:
            if check_existing_dst:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file disappeared after backup: {dst}",
                )
        else:
            if stat.S_ISLNK(dst_st.st_mode):
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "symlink_in_save_path",
                    f"Refusing to overwrite destination symlink: {dst}",
                )
            if stat.S_ISDIR(dst_st.st_mode):
                if check_existing_dst:
                    raise SaveSyncError(
                        EXIT_CONFLICT,
                        conflict_code,
                        f"Destination file was replaced by a directory after backup: {dst}",
                    )
                if not dst_must_not_exist:
                    try:
                        os.rmdir(leaf_name, dir_fd=parent_fd)
                    except OSError as exc:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "destination_is_directory",
                            f"Cannot overwrite non-empty directory with save file at {dst}: {exc}",
                        ) from exc
            elif not stat.S_ISREG(dst_st.st_mode):
                if check_existing_dst or dst_must_not_exist:
                    raise SaveSyncError(
                        EXIT_CONFLICT,
                        conflict_code,
                        f"Destination file was replaced by a non-regular entry after backup: {dst}",
                    )
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "invalid_save_entry",
                    f"Refusing to overwrite special destination entry: {dst}",
                )
            elif dst_must_not_exist:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file appeared after backup: {dst}",
                )
            elif expected_dst_stat is not None and _stat_sig(dst_st) != expected_dst_stat:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file changed after backup: {dst}",
                )

        try:
            src_fd = os.open(str(src), _FILE_RO_FLAGS)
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

        tmp_name = _make_temp_name(leaf_name)
        tmp_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(tmp_name, tmp_flags, 0o644, dir_fd=parent_fd)
        except Exception:
            with contextlib.suppress(OSError):
                os.close(src_fd)
            raise
        tmp_unlink_needed = True
        try:
            stream_hasher = hashlib.sha256()
            total_bytes = 0
            with os.fdopen(src_fd, "rb") as fin:
                src_fd = -1
                with os.fdopen(fd, "wb") as fout:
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
                    tmp_st = os.fstat(fout.fileno())
                    tmp_dev_ino = (tmp_st.st_dev, tmp_st.st_ino)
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

            # Post-write disk verification (re-open temp file via parent_fd with O_NOFOLLOW and check dev/ino)
            disk_hex = _sha256_at_dirfd(
                parent_fd,
                tmp_name,
                expected_dev_ino=tmp_dev_ino,
                display_path=dst,
            )
            if disk_hex != stream_hex:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "verify_after_write_failed",
                    f"Destination disk SHA-256 verification failed for {dst} "
                    f"(wrote {stream_hex[:12]}, read back {disk_hex[:12]}).",
                )

            if fault_hook:
                fault_hook("before_replace", dst)

            def _published() -> None:
                nonlocal tmp_unlink_needed
                tmp_unlink_needed = False
                written_sig = _stat_sig(tmp_st)
                with contextlib.suppress(OSError):
                    pub_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
                    if (pub_st.st_dev, pub_st.st_ino) == tmp_dev_ino:
                        written_sig = _stat_sig(pub_st)
                if on_published is not None:
                    on_published(WriteReceipt(sha256=disk_hex, size=total_bytes, stat_sig=written_sig))

            if dst_must_not_exist:
                for attempt in range(2):
                    try:
                        _replace_noreplace(parent_fd, tmp_name, leaf_name, dst)
                        break
                    except OSError as r_exc:
                        if r_exc.errno != errno.EEXIST:
                            raise
                        try:
                            exist_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            raise SaveSyncError(
                                EXIT_CONFLICT,
                                conflict_code,
                                f"Destination file changed concurrently before replace: {dst}",
                            ) from r_exc
                        if stat.S_ISLNK(exist_st.st_mode):
                            raise SaveSyncError(
                                EXIT_IO_ERROR,
                                "symlink_in_save_path",
                                f"Refusing to overwrite destination symlink: {dst}",
                            ) from r_exc
                        if stat.S_ISDIR(exist_st.st_mode) and attempt == 0:
                            try:
                                os.rmdir(leaf_name, dir_fd=parent_fd)
                            except OSError as rm_exc:
                                raise SaveSyncError(
                                    EXIT_CONFLICT,
                                    conflict_code,
                                    f"Destination directory is not empty or changed before replace: {dst}",
                                ) from rm_exc
                            continue
                        raise SaveSyncError(
                            EXIT_CONFLICT,
                            conflict_code,
                            f"Destination file appeared after backup: {dst}",
                        ) from r_exc
                _published()
            elif check_existing_dst:
                displaced_name, displaced_sig = _displace_and_verify(
                    parent_fd,
                    leaf_name,
                    expected_sha256=expected_dst_sha256,
                    expected_stat=expected_dst_stat,
                    display_path=dst,
                    conflict_code=conflict_code,
                    fault_hook=fault_hook,
                )
                try:
                    _replace_noreplace(parent_fd, tmp_name, leaf_name, dst)
                except OSError as r_exc:
                    if r_exc.errno == errno.EEXIST:
                        # A concurrent writer recreated `leaf_name` after we displaced our verified inode.
                        # Never overwrite `leaf_name`; discard only our verified displaced inode.
                        with contextlib.suppress(OSError):
                            _discard_displaced(
                                parent_fd,
                                displaced_name,
                                displaced_sig,
                                leaf_name,
                                display_path=dst,
                                conflict_code=conflict_code,
                            )
                        raise SaveSyncError(
                            EXIT_CONFLICT,
                            conflict_code,
                            f"Destination file recreated concurrently during replace: {dst}",
                        ) from r_exc
                    with contextlib.suppress(OSError, SaveSyncError):
                        _restore_displaced_or_sidecar(parent_fd, displaced_name, leaf_name, dst)
                    raise
                except Exception:
                    with contextlib.suppress(OSError, SaveSyncError):
                        _restore_displaced_or_sidecar(parent_fd, displaced_name, leaf_name, dst)
                    raise
                _published()
                _discard_displaced(
                    parent_fd,
                    displaced_name,
                    displaced_sig,
                    leaf_name,
                    display_path=dst,
                    conflict_code=conflict_code,
                )
            else:
                os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                _published()
            fsync_dir_fd(parent_fd)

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
            if tmp_unlink_needed:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
            raise


def atomic_delete_file(
    target_path: Path,
    *,
    expected_sha256: str | None = None,
    expected_stat: tuple[int, int, int, int, int] | None = None,
    conflict_code: str = "destination_changed_during_sync",
    allow_missing: bool = False,
    confinement_root: Path | None = None,
    save_root: Path | None = None,
    prune_empty_parents: bool = False,
    prune_if_missing: bool = False,
    fault_hook: FaultHook | None = None,
    on_deleted: Callable[[], None] | None = None,
) -> bool:
    """Delete a regular file under a dir_fd-pinned parent, optionally pruning empty dirs inside save_root.

    `on_deleted` runs as soon as the file is gone and before any later step that can fail, so a caller
    can journal the delete even when this function goes on to raise.
    """
    check_existing = expected_sha256 is not None or expected_stat is not None
    eff_conf = confinement_root
    if eff_conf is None and save_root is not None:
        try:
            target_path.parent.relative_to(save_root)
            eff_conf = save_root
        except ValueError:
            eff_conf = None

    with PinnedTargetDir(
        target_path,
        eff_conf,
        save_root=save_root,
        create_dirs=False,
        keep_chain=prune_empty_parents,
    ) as pinned:
        parent_fd = pinned.parent_fd
        if parent_fd is None:
            if check_existing and not allow_missing:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file disappeared after backup: {target_path}",
                )
            return False
        leaf_name = pinned.leaf_name
        try:
            del_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if check_existing and not allow_missing:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file disappeared after backup: {target_path}",
                )
            if prune_empty_parents and prune_if_missing:
                pinned.prune_empty_parents(fault_hook=fault_hook)
            return False
        if stat.S_ISLNK(del_st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing to delete symlink inside save folder: {target_path}",
            )
        if not stat.S_ISREG(del_st.st_mode):
            if check_existing:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file was replaced by a non-regular entry after backup: {target_path}",
                )
            return False
        if fault_hook:
            fault_hook("before_delete", target_path)
        if check_existing:
            displaced_name, displaced_sig = _displace_and_verify(
                parent_fd,
                leaf_name,
                expected_sha256=expected_sha256,
                expected_stat=expected_stat,
                display_path=target_path,
                conflict_code=conflict_code,
                fault_hook=fault_hook,
            )
            _discard_displaced(
                parent_fd,
                displaced_name,
                displaced_sig,
                leaf_name,
                display_path=target_path,
                conflict_code=conflict_code,
            )
            # If a concurrent writer recreated leaf_name after we displaced ours, do not prune
            # and signal rollback/sync conflict so callers preserve it.
            try:
                os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    conflict_code,
                    f"Destination file recreated concurrently during delete: {target_path}",
                )
            except FileNotFoundError:
                pass
        else:
            os.unlink(leaf_name, dir_fd=parent_fd)
        if on_deleted is not None:
            on_deleted()
        fsync_dir_fd(parent_fd)
        if prune_empty_parents:
            pinned.prune_empty_parents(fault_hook=fault_hook)
        return True


@dataclass
class ReplacedEntry:
    dst: Path
    backup_src: Path | None  # None means file did not exist before sync (kind == "created")
    backup_sha256: str | None = None
    confinement_root: Path | None = None
    save_root: Path | None = None
    kind: str | None = None  # "overwritten" | "created" | "deleted"
    written_sha256: str | None = None
    written_stat: tuple[int, int, int, int, int] | None = None


@dataclass
class RollbackJournal:
    """Tracks every replaced/added/deleted file in a multi-file sync so mid-sync failure rolls back cleanly."""

    entries: list[ReplacedEntry] = field(default_factory=list)
    touched_dirs: set[Path] = field(default_factory=set)
    touched_dir_scopes: dict[Path, tuple[Path | None, Path | None]] = field(default_factory=dict)
    preserved_live_edits: list[str] = field(default_factory=list)
    conflict_sidecars: list[str] = field(default_factory=list)

    def record(
        self,
        dst: Path,
        backup_src: Path | None,
        backup_sha256: str | None = None,
        *,
        confinement_root: Path | None = None,
        save_root: Path | None = None,
        kind: str | None = None,
        written_sha256: str | None = None,
        written_stat: tuple[int, int, int, int, int] | None = None,
    ) -> None:
        eff_kind = kind or ("created" if backup_src is None else "overwritten")
        self.entries.append(
            ReplacedEntry(
                dst=dst,
                backup_src=backup_src,
                backup_sha256=backup_sha256,
                confinement_root=confinement_root,
                save_root=save_root,
                kind=eff_kind,
                written_sha256=written_sha256,
                written_stat=written_stat,
            )
        )
        parent = dst.parent
        self.touched_dirs.add(parent)
        existing = self.touched_dir_scopes.get(parent)
        if existing is None or (existing[0] is None and confinement_root is not None):
            self.touched_dir_scopes[parent] = (confinement_root, save_root)

    def fsync_all_dirs(self) -> None:
        for d in sorted(self.touched_dirs):
            conf_root, save_root = self.touched_dir_scopes.get(d, (None, None))
            try:
                with PinnedTargetDir(
                    d / ".savesync-fsync-probe",
                    conf_root,
                    save_root=save_root,
                    create_dirs=False,
                ) as pinned:
                    if pinned.parent_fd is not None:
                        fsync_dir_fd(pinned.parent_fd)
            except SaveSyncError as exc:
                if exc.error_code in (
                    "symlink_in_save_path",
                    "not_a_directory",
                    "path_outside_confinement",
                ):
                    continue
                raise

    def rollback(self, *, fault_hook: FaultHook | None = None) -> tuple[bool, list[str]]:
        """Restore every previously replaced/deleted file from backup and unlink newly created files,
        only after proving each live target still holds this transaction's own write.
        """
        errors: list[str] = []
        self.preserved_live_edits = []
        self.conflict_sidecars = []

        rb_hook: FaultHook | None = None
        if fault_hook is not None:
            def _rb_hook(stage: str, p: Path) -> None:
                if stage in ("after_displace", "before_rmdir"):
                    fault_hook(stage, p)
            rb_hook = _rb_hook

        def _record_conflict(dst: Path, exc: SaveSyncError) -> None:
            dst_s = str(dst)
            if dst_s not in self.preserved_live_edits:
                self.preserved_live_edits.append(dst_s)
            sidecar = str((exc.details or {}).get("sidecar") or "")
            if sidecar and sidecar not in self.conflict_sidecars:
                self.conflict_sidecars.append(sidecar)

        for entry in reversed(self.entries):
            try:
                if fault_hook is not None:
                    fault_hook("before_rollback_entry", entry.dst)
                eff_kind = entry.kind or ("created" if entry.backup_src is None else "overwritten")
                if eff_kind == "deleted":
                    if entry.backup_src is None:
                        errors.append(f"{entry.dst}: missing backup source for deleted entry")
                        continue
                    atomic_copy_file(
                        entry.backup_src,
                        entry.dst,
                        expected_sha256=entry.backup_sha256,
                        dst_must_not_exist=True,
                        conflict_code="rollback_conflict",
                        confinement_root=entry.confinement_root,
                        save_root=entry.save_root,
                        fault_hook=rb_hook,
                    )
                elif eff_kind == "overwritten":
                    if entry.backup_src is None:
                        errors.append(f"{entry.dst}: missing backup source for overwritten entry")
                        continue
                    if entry.written_sha256 is None and entry.written_stat is None:
                        errors.append(f"{entry.dst}: missing written receipt for overwritten rollback")
                        continue
                    atomic_copy_file(
                        entry.backup_src,
                        entry.dst,
                        expected_sha256=entry.backup_sha256,
                        expected_dst_sha256=entry.written_sha256,
                        expected_dst_stat=entry.written_stat,
                        conflict_code="rollback_conflict",
                        confinement_root=entry.confinement_root,
                        save_root=entry.save_root,
                        fault_hook=rb_hook,
                    )
                else:
                    # Newly added file: verify ownership via displace-and-verify before unlinking
                    if entry.written_sha256 is None and entry.written_stat is None:
                        errors.append(f"{entry.dst}: missing written receipt for created rollback")
                        continue
                    atomic_delete_file(
                        entry.dst,
                        expected_sha256=entry.written_sha256,
                        expected_stat=entry.written_stat,
                        conflict_code="rollback_conflict",
                        allow_missing=True,
                        confinement_root=entry.confinement_root,
                        save_root=entry.save_root,
                        prune_empty_parents=True,
                        prune_if_missing=True,
                        fault_hook=rb_hook,
                    )
            except SaveSyncError as exc:
                if exc.error_code in ("rollback_conflict", "destination_changed_during_sync"):
                    _record_conflict(entry.dst, exc)
                elif exc.error_code == "not_a_directory" and any(
                    str(p) in self.preserved_live_edits for p in entry.dst.parents
                ):
                    _record_conflict(entry.dst, exc)
                else:
                    errors.append(f"{entry.dst}: {exc}")
            except Exception as exc:
                errors.append(f"{entry.dst}: {exc}")
        for d in sorted(self.touched_dirs):
            conf_root, save_root = self.touched_dir_scopes.get(d, (None, None))
            with contextlib.suppress(OSError, SaveSyncError):
                with PinnedTargetDir(
                    d / ".savesync-fsync-probe",
                    conf_root,
                    save_root=save_root,
                    create_dirs=False,
                ) as pinned:
                    if pinned.parent_fd is not None:
                        fsync_dir_fd(pinned.parent_fd)
        return (len(errors) == 0, errors)

    def verify_restored(self) -> tuple[bool, list[str]]:
        """Verify every journaled entry matches its pre-transaction state without touching unrelated live edits."""
        errors: list[str] = []
        preserved = {Path(p) for p in self.preserved_live_edits}
        preserved_dirs = {parent for p in preserved for parent in p.parents}
        expected_by_dst: dict[Path, ReplacedEntry] = {}
        for entry in self.entries:
            expected_by_dst.setdefault(entry.dst, entry)
        restored_dirs = {
            parent
            for entry in expected_by_dst.values()
            if entry.backup_src is not None
            for parent in entry.dst.parents
        }

        def _effective_conf(dst: Path, entry: ReplacedEntry) -> Path | None:
            if entry.confinement_root is not None:
                return entry.confinement_root
            if entry.save_root is not None:
                try:
                    dst.parent.relative_to(entry.save_root)
                    return entry.save_root
                except ValueError:
                    return None
            return None

        # Pass 1: verify all pre-existing entries that rollback had to restore from backup.
        verified_restored_files: set[Path] = set()
        for dst, entry in expected_by_dst.items():
            if entry.backup_src is None or dst in preserved:
                continue
            try:
                with PinnedTargetDir(
                    dst,
                    _effective_conf(dst, entry),
                    save_root=entry.save_root,
                    create_dirs=False,
                ) as pinned:
                    if pinned.parent_fd is None:
                        errors.append(f"{dst}: parent directory missing after rollback")
                        continue
                    expected_sha = entry.backup_sha256
                    if expected_sha is None:
                        expected_sha = sha256_file(entry.backup_src)
                    actual_sha = _sha256_at_dirfd(
                        pinned.parent_fd,
                        pinned.leaf_name,
                        display_path=dst,
                    )
                    if actual_sha != expected_sha:
                        errors.append(f"{dst}: post-rollback SHA-256 mismatch")
                    else:
                        verified_restored_files.add(dst)
            except Exception as exc:
                errors.append(f"{dst}: {exc}")

        # Pass 2: verify newly created entries are gone (or are now restored parent dirs / under a restored flat file).
        for dst, entry in expected_by_dst.items():
            if entry.backup_src is not None or dst in preserved:
                continue
            try:
                with PinnedTargetDir(
                    dst,
                    _effective_conf(dst, entry),
                    save_root=entry.save_root,
                    create_dirs=False,
                ) as pinned:
                    if pinned.parent_fd is None:
                        continue
                    try:
                        st = os.stat(
                            pinned.leaf_name,
                            dir_fd=pinned.parent_fd,
                            follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(st.st_mode) and (dst in restored_dirs or dst in preserved_dirs):
                        continue
                    errors.append(f"{dst}: newly created entry still present after rollback")
            except SaveSyncError as exc:
                if exc.error_code == "not_a_directory" and any(
                    p in verified_restored_files or p in preserved for p in dst.parents
                ):
                    continue
                errors.append(f"{dst}: {exc}")
            except Exception as exc:
                errors.append(f"{dst}: {exc}")
        return (len(errors) == 0, errors)
