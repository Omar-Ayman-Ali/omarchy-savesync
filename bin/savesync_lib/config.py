"""Configuration, XDG paths, atomic JSON persistence, process locking, and logging."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import errno
import fcntl
import json
import logging
import logging.handlers
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from . import EXIT_IO_ERROR, EXIT_LOCK_BUSY, EXIT_USAGE, SCHEMA_VERSION, SaveSyncError


DEFAULT_CONFIG: dict[str, Any] = {
    "schemaVersion": SCHEMA_VERSION,
    "windows": {
        "osMount": "/mnt/win-os",
        "osUuid": "",
        "userName": "",
        "extraMounts": [],
    },
    "omarchy": {
        "steamRoot": str(Path.home() / ".local/share/Steam"),
        "heroicConfigRoot": str(Path.home() / ".config/heroic"),
        "prefixesRoot": str(Path.home() / "Games/prefixes"),
        "applicationsDir": str(Path.home() / ".local/share/applications"),
    },
    "automation": {
        "syncOnLogin": True,
        "syncOnGameExit": True,
        "syncOnShutdown": True,
        "postExitSettleSeconds": 3,
        "rebootWindowsCmd": "",
    },
    "artwork": {
        "steamGridDbApiKey": "",
    },
    "gameOverrides": {},
    "manualGames": [],
}

MAX_CONFIG_BYTES = 1024 * 1024  # 1 MiB cap for config.json


@dataclass(frozen=True)
class RuntimePaths:
    config_file: Path
    state_dir: Path
    cache_dir: Path
    plugin_dir: Path
    runtime_dir: Path

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def ui_snapshot_file(self) -> Path:
        return self.state_dir / "ui-snapshot.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "sync.lock"

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / "backups"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "savesync.log"

    @property
    def ludusavi_cache_dir(self) -> Path:
        return self.cache_dir / "ludusavi"

    @property
    def covers_cache_dir(self) -> Path:
        return self.cache_dir / "covers"

    @property
    def icons_cache_dir(self) -> Path:
        return self.cache_dir / "icons"

    @property
    def data_dir(self) -> Path:
        return self.plugin_dir / "data"

    @property
    def watcher_socket(self) -> Path:
        return self.runtime_dir / "savesync" / "watcher.sock"


def resolve_paths(
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    plugin_dir: str | Path | None = None,
    runtime_dir: str | Path | None = None,
) -> RuntimePaths:
    home = Path.home()
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (home / ".local/state"))
    xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or (home / ".cache"))
    resolved_state_dir = Path(state_dir) if state_dir else (xdg_state / "savesync")
    raw_runtime = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    xdg_runtime = Path(raw_runtime) if raw_runtime else (resolved_state_dir / "run")

    default_plugin_dir = Path(__file__).resolve().parents[2]
    return RuntimePaths(
        config_file=Path(config_path) if config_path else (xdg_config / "savesync" / "config.json"),
        state_dir=resolved_state_dir,
        cache_dir=Path(cache_dir) if cache_dir else (xdg_cache / "savesync"),
        plugin_dir=Path(plugin_dir) if plugin_dir else default_plugin_dir,
        runtime_dir=Path(runtime_dir) if runtime_dir else xdg_runtime,
    )


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp_micros() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def safe_game_slug(game_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", game_id).strip("._-")
    return cleaned or "game"


def read_file_bounded(
    path: Path,
    max_bytes: int,
    *,
    tighten_mode: int | None = None,
    require_owner: bool = False,
) -> bytes:
    """Open once with O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC, verify S_ISREG, and read at most max_bytes."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "non_regular_file",
                f"Refusing to read non-regular file: {path}",
            )
        if require_owner and st.st_uid != os.geteuid():
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "untrusted_file_owner",
                f"Refusing to read file not owned by current user: {path}",
            )
        if tighten_mode is not None and st.st_uid == os.geteuid() and (st.st_mode & 0o077):
            with contextlib.suppress(OSError):
                os.fchmod(fd, tighten_mode)
        if st.st_size > max_bytes:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "file_too_large",
                f"File {path} exceeds {max_bytes} byte safety limit.",
            )
        with contextlib.suppress(OSError):
            os.set_blocking(fd, True)
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise SaveSyncError(
                    EXIT_IO_ERROR,
                    "file_too_large",
                    f"File {path} exceeded {max_bytes} byte safety limit while reading.",
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def fsync_dir_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        # Tolerate EINVAL only when a filesystem doesn't support directory fsync.
        if exc.errno != errno.EINVAL:
            raise


def fsync_directory(path: Path) -> None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(path), flags)
    try:
        fsync_dir_fd(fd)
    finally:
        os.close(fd)


def write_bytes_atomic(path: Path, encoded: bytes, mode: int = 0o600) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(6)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{nonce}"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(tmp_path), flags, mode)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
        fsync_directory(path.parent)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def write_json_atomic(path: Path, payload: Any, mode: int = 0o600) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_atomic(path, encoded, mode=mode)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def load_config(paths: RuntimePaths) -> dict[str, Any]:
    try:
        raw_bytes = read_file_bounded(
            paths.config_file,
            MAX_CONFIG_BYTES,
            tighten_mode=0o600,
            require_owner=True,
        )
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT_CONFIG)
    except SaveSyncError:
        raise
    except OSError as exc:
        raise SaveSyncError(
            EXIT_USAGE,
            "invalid_config",
            f"Failed to open configuration file {paths.config_file}: {exc}",
        ) from exc
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise SaveSyncError(
            EXIT_USAGE,
            "invalid_config",
            f"Failed to parse configuration file {paths.config_file}: {exc}",
        ) from exc
    if not isinstance(raw, dict):
        raise SaveSyncError(
            EXIT_USAGE,
            "invalid_config",
            f"Configuration file {paths.config_file} must contain a JSON object.",
        )
    merged = _deep_merge(DEFAULT_CONFIG, raw)
    # Keep user overrides and manualGames exact without merging unexpected defaults.
    if isinstance(raw.get("gameOverrides"), dict):
        merged["gameOverrides"] = copy.deepcopy(raw["gameOverrides"])
    if isinstance(raw.get("manualGames"), list):
        merged["manualGames"] = copy.deepcopy(raw["manualGames"])
    return merged


def save_config(paths: RuntimePaths, cfg: dict[str, Any]) -> None:
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(paths.config_file.parent, 0o700)
    write_json_atomic(paths.config_file, cfg, mode=0o600)


@contextlib.contextmanager
def acquire_sync_lock(paths: RuntimePaths, wait_seconds: float = 0.0) -> Iterator[None]:
    """Acquire exclusive advisory flock on sync.lock without following symlinks."""
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(paths.state_dir, 0o700)
    lock_flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(paths.lock_file), lock_flags, 0o600)
    except OSError as exc:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "lock_open_failed",
            f"Refusing to open lock file {paths.lock_file}: {exc}",
        ) from exc
    deadline = time.monotonic() + max(0.0, wait_seconds)
    acquired = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "lock_invalid",
                f"Lock file {paths.lock_file} is not an owner regular file.",
            )
        if st.st_mode & 0o077:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SaveSyncError(
                        EXIT_LOCK_BUSY,
                        "lock_busy",
                        "Another SaveSync operation is currently in progress.",
                    )
                time.sleep(0.05)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        yield
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def get_logger(paths: RuntimePaths) -> logging.Logger:
    logger_name = f"savesync.{paths.state_dir}"
    logger = logging.getLogger(logger_name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            str(paths.log_file),
            maxBytes=1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    except OSError as exc:
        raise SaveSyncError(
            EXIT_IO_ERROR,
            "log_init_failed",
            f"Unable to initialize log file {paths.log_file}: {exc}",
        ) from exc
    return logger
