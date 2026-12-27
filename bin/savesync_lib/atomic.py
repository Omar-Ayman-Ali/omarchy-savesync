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
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import EXIT_CONFLICT, EXIT_IO_ERROR, EXIT_RUNNING, SaveSyncError
from .config import fsync_dir_fd
from .mounts import ALLOWED_PROFILE_ALIAS_NAMES

TEMP_PREFIX = ".savesync.tmp."
_TEMP_PID_RE = re.compile(r"^\.savesync\.tmp\.(\d+)\.")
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
    """Atomically publish `tmp_name` at `leaf_name` only if `leaf_name` does not exist."""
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
        if link_exc.errno == errno.EEXIST or link_exc.errno not in _UNSUPPORTED_RENAMEAT2_ERRNOS:
            raise
        try:
            os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            return
        raise OSError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst_display)) from link_exc
    os.unlink(tmp_name, dir_fd=parent_fd)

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


def _scan_dirfd_for_stale_temps(
    dir_fd: int,
    *,
    suffix: str | None = None,
    collect_subdirs: bool = False,
) -> tuple[int, list[str]]:
    """Unlink dead-PID `.savesync.tmp.*` regular files inside `dir_fd` without following symlinks."""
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
        if not is_temp_file(fname):
            continue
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
    return removed, subdirs


def cleanup_stale_temps(root_path: Path, *, is_file: bool = False) -> int:
    """Remove leftover `.savesync.tmp.<pid>.*` regular files left behind by crashed/dead processes."""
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
        removed_here, subdirs = _scan_dirfd_for_stale_temps(root_fd, collect_subdirs=True)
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


def _verify_live_target_matches_snapshot(
    parent_fd: int,
    leaf_name: str,
    *,
    expected_sha256: str | None = None,
    expected_stat: tuple[int, int, int, int, int] | None = None,
    display_path: Path | str | None = None,
) -> tuple[int, int, int, int, int]:
    """Open target via parent_fd with O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC and verify stat + SHA-256."""
    label = display_path if display_path is not None else leaf_name
    try:
        fd = os.open(leaf_name, _FILE_RO_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError as exc:
        raise SaveSyncError(
            EXIT_CONFLICT,
            "destination_changed_during_sync",
            f"Destination file disappeared after backup: {label}",
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "symlink_in_save_path",
                f"Refusing symlink destination entry: {label}",
            ) from exc
        if exc.errno == errno.EISDIR:
            raise SaveSyncError(
                EXIT_CONFLICT,
                "destination_changed_during_sync",
                f"Destination file was replaced by a directory after backup: {label}",
            ) from exc
        raise

    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SaveSyncError(
                EXIT_CONFLICT,
                "destination_changed_during_sync",
                f"Destination file was replaced by a non-regular entry after backup: {label}",
            )
        actual_sig = _stat_sig(st)
        if expected_stat is not None and actual_sig != expected_stat:
            raise SaveSyncError(
                EXIT_CONFLICT,
                "destination_changed_during_sync",
                f"Destination file changed after backup: {label}",
            )
        if expected_sha256 is not None:
            digest = hashlib.sha256()
            with contextlib.suppress(OSError):
                os.set_blocking(handle.fileno(), True)
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            if digest.hexdigest() != expected_sha256:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
                    f"Destination file content changed after backup: {label}",
                )
        return actual_sig


def _assert_live_stat_unchanged(
    parent_fd: int,
    leaf_name: str,
    expected_sig: tuple[int, int, int, int, int],
    display_path: Path | str,
) -> None:
    try:
        cur_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise SaveSyncError(
            EXIT_CONFLICT,
            "destination_changed_during_sync",
            f"Destination file disappeared before mutation: {display_path}",
        ) from exc
    if stat.S_ISLNK(cur_st.st_mode):
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "symlink_in_save_path",
            f"Destination file was replaced by a symlink before mutation: {display_path}",
        )
    if not stat.S_ISREG(cur_st.st_mode):
        raise SaveSyncError(
            EXIT_CONFLICT,
            "destination_changed_during_sync",
            f"Destination file was replaced by a non-regular entry before mutation: {display_path}",
        )
    if _stat_sig(cur_st) != expected_sig:
        raise SaveSyncError(
            EXIT_CONFLICT,
            "destination_changed_during_sync",
            f"Destination file changed immediately before mutation: {display_path}",
        )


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
    confinement_root: Path | None = None,
    save_root: Path | None = None,
    fault_hook: FaultHook | None = None,
) -> tuple[str, int]:
    """Copy `src` to `dst` atomically with dir_fd pinning, O_NOFOLLOW, source stability check, fsync, and disk SHA-256 verify."""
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
                    "destination_changed_during_sync",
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
                        "destination_changed_during_sync",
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
                        "destination_changed_during_sync",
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
                    "destination_changed_during_sync",
                    f"Destination file appeared after backup: {dst}",
                )
            elif expected_dst_stat is not None and _stat_sig(dst_st) != expected_dst_stat:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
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

        nonce = secrets.token_hex(4)
        tmp_name = f"{TEMP_PREFIX}{os.getpid()}.{nonce}.{leaf_name}"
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
                                "destination_changed_during_sync",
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
                                    "destination_changed_during_sync",
                                    f"Destination directory is not empty or changed before replace: {dst}",
                                ) from rm_exc
                            continue
                        raise SaveSyncError(
                            EXIT_CONFLICT,
                            "destination_changed_during_sync",
                            f"Destination file appeared after backup: {dst}",
                        ) from r_exc
            else:
                if check_existing_dst:
                    verified_dst_sig = _verify_live_target_matches_snapshot(
                        parent_fd,
                        leaf_name,
                        expected_sha256=expected_dst_sha256,
                        expected_stat=expected_dst_stat,
                        display_path=dst,
                    )
                    _assert_live_stat_unchanged(parent_fd, leaf_name, verified_dst_sig, dst)

                os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            tmp_unlink_needed = False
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
    confinement_root: Path | None = None,
    save_root: Path | None = None,
    prune_empty_parents: bool = False,
    prune_if_missing: bool = False,
    fault_hook: FaultHook | None = None,
) -> bool:
    """Delete a regular file under a dir_fd-pinned parent, optionally pruning empty dirs inside save_root."""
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
            if check_existing:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
                    f"Destination file disappeared after backup: {target_path}",
                )
            return False
        leaf_name = pinned.leaf_name
        try:
            del_st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if check_existing:
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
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
                    "destination_changed_during_sync",
                    f"Destination file was replaced by a non-regular entry after backup: {target_path}",
                )
            return False
        if fault_hook:
            fault_hook("before_delete", target_path)
        if check_existing:
            verified_sig = _verify_live_target_matches_snapshot(
                parent_fd,
                leaf_name,
                expected_sha256=expected_sha256,
                expected_stat=expected_stat,
                display_path=target_path,
            )
            _assert_live_stat_unchanged(parent_fd, leaf_name, verified_sig, target_path)
        os.unlink(leaf_name, dir_fd=parent_fd)
        fsync_dir_fd(parent_fd)
        if prune_empty_parents:
            pinned.prune_empty_parents(fault_hook=fault_hook)
        return True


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
    touched_dir_scopes: dict[Path, tuple[Path | None, Path | None]] = field(default_factory=dict)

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
                    atomic_delete_file(
                        entry.dst,
                        confinement_root=entry.confinement_root,
                        save_root=entry.save_root,
                        prune_empty_parents=True,
                        prune_if_missing=True,
                    )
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
            if entry.backup_src is None:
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
            if entry.backup_src is not None:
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
                    if stat.S_ISDIR(st.st_mode) and dst in restored_dirs:
                        continue
                    errors.append(f"{dst}: newly created entry still present after rollback")
            except SaveSyncError as exc:
                if exc.error_code == "not_a_directory" and any(
                    p in verified_restored_files for p in dst.parents
                ):
                    continue
                errors.append(f"{dst}: {exc}")
            except Exception as exc:
                errors.append(f"{dst}: {exc}")
        return (len(errors) == 0, errors)
