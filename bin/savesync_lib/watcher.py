"""Zero-polling event-driven game-exit and pre-shutdown sync daemon (inotify + pidfd_open + logind)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import RuntimePaths, get_logger, load_config
from .discovery import DiscoveredGame, discover_all_games
from .engine import SyncEngine
from .manifest import ManifestIndex
from .mounts import resolve_effective_windows_config
from .running import find_running_pids

# Linux inotify constants (x86_64 / generic Linux)
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE_SELF = 0x00000400
IN_ISDIR = 0x40000000

_INOTIFY_HEADER_FMT = "iIII"
_INOTIFY_HEADER_SIZE = struct.calcsize(_INOTIFY_HEADER_FMT)
_MAX_SUBDIR_WATCHES_PER_ROOT = 128


class InotifyWatcher:
    """Minimal stdlib-only Linux inotify wrapper via ctypes (zero third-party dependencies)."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int

        fd = self._libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        self.fd = fd
        self.wd_to_tag: dict[int, tuple[str, Path]] = {}

    def add_watch(self, path: Path, tag: str, mask: int = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE) -> int | None:
        try:
            st = os.lstat(str(path))
            if not stat.S_ISDIR(st.st_mode):
                return None
        except OSError:
            return None
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(str(path)), mask)
        if wd < 0:
            return None
        self.wd_to_tag[wd] = (tag, path)
        return wd

    def add_watch_recursive(
        self,
        root_dir: Path,
        tag: str,
        mask: int = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE,
        max_dirs: int = _MAX_SUBDIR_WATCHES_PER_ROOT,
    ) -> int:
        """Add inotify watches for root_dir and existing nested subdirectories (never following symlinks)."""
        added = 0
        if self.add_watch(root_dir, tag, mask) is None:
            return 0
        added += 1
        for cur_dir, dirs, _ in os.walk(str(root_dir), followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(cur_dir) / d).is_symlink())
            for d in dirs:
                if added >= max_dirs:
                    return added
                if self.add_watch(Path(cur_dir) / d, tag, mask) is not None:
                    added += 1
        return added

    def clear_watches(self) -> None:
        for wd in list(self.wd_to_tag):
            self._libc.inotify_rm_watch(self.fd, wd)
        self.wd_to_tag.clear()

    def read_events(self) -> list[tuple[str, Path, int, str]]:
        events: list[tuple[str, Path, int, str]] = []
        while True:
            try:
                buf = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EINTR):
                    break
                raise
            if not buf:
                break
            offset = 0
            while offset + _INOTIFY_HEADER_SIZE <= len(buf):
                wd, mask, _cookie, name_len = struct.unpack_from(_INOTIFY_HEADER_FMT, buf, offset)
                offset += _INOTIFY_HEADER_SIZE
                raw_name = buf[offset : offset + name_len].rstrip(b"\x00")
                offset += name_len
                name = os.fsdecode(raw_name) if raw_name else ""
                if wd in self.wd_to_tag:
                    tag, path = self.wd_to_tag[wd]
                    events.append((tag, path, mask, name))
        return events

    def close(self) -> None:
        if self.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = -1


class WatchDaemon:
    """Event-driven daemon: 0% CPU when idle; tracks game exit via pidfd_open & shutdown via logind."""

    def __init__(self, paths: RuntimePaths, *, allow_test_fs: bool = False) -> None:
        self.paths = paths
        self.allow_test_fs = allow_test_fs
        self.logger = get_logger(paths)
        self.selector = selectors.DefaultSelector()
        self.inotify = InotifyWatcher()
        self.running = True
        self.games_by_id: dict[str, DiscoveredGame] = {}
        # game_id -> {pid: pidfd}
        self.tracked_pidfds: dict[str, dict[int, int]] = {}
        # game_id -> monotonic deadline for post-exit settle sync
        self.pending_settle: dict[str, float] = {}
        self.sock: socket.socket | None = None
        self.inhibit_proc: subprocess.Popen[bytes] | None = None
        self.dbus_proc: subprocess.Popen[str] | None = None
        self._dbus_buf: str = ""

    def _setup_socket(self) -> None:
        sock_path = self.paths.watcher_socket
        parent = sock_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        parent_st = os.lstat(str(parent))
        if not stat.S_ISDIR(parent_st.st_mode) or parent_st.st_uid != os.geteuid():
            raise PermissionError(f"Refusing untrusted watcher socket directory: {parent}")
        if parent_st.st_mode & 0o077:
            os.chmod(parent, 0o700)
        try:
            sock_st = os.lstat(str(sock_path))
            if stat.S_ISSOCK(sock_st.st_mode) and sock_st.st_uid == os.geteuid():
                os.unlink(str(sock_path))
            else:
                raise PermissionError(f"Refusing non-socket entry at {sock_path}")
        except FileNotFoundError:
            pass

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        old_umask = os.umask(0o077)
        try:
            sock.bind(str(sock_path))
        finally:
            os.umask(old_umask)
        if hasattr(socket, "SO_PASSCRED"):
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        sock.setblocking(False)
        self.sock = sock
        self.selector.register(sock, selectors.EVENT_READ, data=("socket", None))

    def _setup_shutdown_inhibitor(self) -> None:
        """Hold a logind delay inhibitor (15s on Omarchy) and watch PrepareForShutdown(true)."""
        inhibit_bin = "/usr/bin/systemd-inhibit" if os.access("/usr/bin/systemd-inhibit", os.X_OK) else shutil.which("systemd-inhibit")
        gdbus_bin = "/usr/bin/gdbus" if os.access("/usr/bin/gdbus", os.X_OK) else shutil.which("gdbus")
        cat_bin = "/usr/bin/cat" if os.access("/usr/bin/cat", os.X_OK) else shutil.which("cat")
        if not (inhibit_bin and gdbus_bin and cat_bin):
            self.logger.warning("WATCH_INHIBIT_UNAVAILABLE missing systemd-inhibit or gdbus")
            return

        try:
            self.inhibit_proc = subprocess.Popen(
                [
                    inhibit_bin,
                    "--what=shutdown",
                    "--mode=delay",
                    "--who=SaveSync",
                    "--why=Syncing game saves before shutdown",
                    cat_bin,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                close_fds=True,
            )
            self.dbus_proc = subprocess.Popen(
                [
                    gdbus_bin,
                    "monitor",
                    "--system",
                    "--dest",
                    "org.freedesktop.login1",
                    "--object-path",
                    "/org/freedesktop/login1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                shell=False,
                close_fds=True,
            )
            if self.dbus_proc.stdout is not None:
                os.set_blocking(self.dbus_proc.stdout.fileno(), False)
                self.selector.register(
                    self.dbus_proc.stdout,
                    selectors.EVENT_READ,
                    data=("logind", None),
                )
        except OSError as exc:
            self.logger.warning("WATCH_INHIBIT_FAILED %s", exc)

    def _release_shutdown_inhibitor(self) -> None:
        if self.inhibit_proc is not None:
            if self.inhibit_proc.stdin is not None:
                with contextlib.suppress(OSError):
                    self.inhibit_proc.stdin.close()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.inhibit_proc.wait(timeout=1.0)
            self.inhibit_proc = None

    def _refresh_watches(self) -> None:
        cfg = resolve_effective_windows_config(load_config(self.paths), allow_test_fs=self.allow_test_fs)
        idx = ManifestIndex(self.paths)
        games = discover_all_games(cfg, self.paths, idx)
        self.games_by_id = {g.game_id: g for g in games}

        self.inotify.clear_watches()
        # Watch config & state dirs to reload when manual games, overrides, or snapshots change
        if self.paths.config_file.parent.is_dir():
            self.inotify.add_watch(self.paths.config_file.parent, "config")
        if self.paths.state_dir.is_dir():
            self.inotify.add_watch(self.paths.state_dir, "state")
        # Watch prefix/log roots for out-of-band game launches
        for raw_dir in (
            cfg["omarchy"].get("prefixesRoot"),
            str(Path(cfg["omarchy"]["steamRoot"]) / "steamapps" / "compatdata"),
            str(Path.home() / "Games" / "Heroic" / "Prefixes"),
            str(Path.home() / ".cache" / "win-game-run"),
        ):
            if raw_dir and Path(raw_dir).is_dir():
                self.inotify.add_watch(Path(raw_dir), "prefix_activity")
        # Recursively watch every tracked game's Omarchy save folder
        for g in games:
            for r in g.roots:
                if r.shared_storage:
                    continue
                target_dir = r.omarchy_path.parent if r.is_file else r.omarchy_path
                if target_dir.is_dir() and not target_dir.is_symlink():
                    self.inotify.add_watch_recursive(target_dir, f"game:{g.game_id}")
                elif target_dir.parent.is_dir() and not target_dir.parent.is_symlink():
                    self.inotify.add_watch(target_dir.parent, f"game:{g.game_id}")

    def _verify_pid_matches_game(self, game: DiscoveredGame, pid: int, running_pids: set[int]) -> bool:
        """Confirm socket-supplied PID is owned by our UID and belongs to `game` or its configured launcher."""
        if pid <= 0 or pid == os.getpid():
            return False
        if pid in running_pids:
            return True
        proc_dir = Path("/proc") / str(pid)
        try:
            st = proc_dir.stat()
            if st.st_uid != os.geteuid():
                return False
            raw_cmd = (proc_dir / "cmdline").read_bytes()
        except OSError:
            return False
        cmdline = [part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00") if part]
        if not cmdline:
            return False
        launch_argv = (game.launch or {}).get("argv")
        if isinstance(launch_argv, list) and launch_argv:
            expected_base = os.path.basename(str(launch_argv[0])).casefold()
            if expected_base and os.path.basename(cmdline[0]).casefold() == expected_base:
                return True
        launch_kind = str((game.launch or {}).get("kind") or "")
        if launch_kind in ("steam", "heroic") and os.path.basename(cmdline[0]).casefold() == launch_kind:
            return True
        return False

    def _attach_pids_for_game(self, game_id: str, extra_pid: int | None = None) -> bool:
        game = self.games_by_id.get(game_id)
        if game is None:
            return False
        pids = set(find_running_pids(game))
        if extra_pid and self._verify_pid_matches_game(game, extra_pid, pids):
            pids.add(extra_pid)
        if not pids:
            return False

        tracked = self.tracked_pidfds.setdefault(game_id, {})
        attached_any = False
        for pid in pids:
            if pid in tracked:
                attached_any = True
                continue
            try:
                pfd = os.pidfd_open(pid, os.PIDFD_NONBLOCK)
            except (OSError, AttributeError):
                continue
            tracked[pid] = pfd
            self.selector.register(pfd, selectors.EVENT_READ, data=("pidfd", (game_id, pid)))
            attached_any = True
        return attached_any

    def _schedule_settle(self, game_id: str) -> None:
        cfg = load_config(self.paths)
        settle = float(cfg.get("automation", {}).get("postExitSettleSeconds", 3))
        self.pending_settle[game_id] = time.monotonic() + max(0.5, settle)

    def _handle_game_activity(self, game_id: str, extra_pid: int | None = None) -> None:
        if self._attach_pids_for_game(game_id, extra_pid=extra_pid):
            # Cancel any premature settle timer while game is still alive
            self.pending_settle.pop(game_id, None)
            self.logger.info("WATCH_TRACKING game=%s pids=%s", game_id, sorted(self.tracked_pidfds.get(game_id, {})))
        else:
            # Game may have already exited right after writing save; schedule settle sync
            self._schedule_settle(game_id)

    def _handle_pidfd_ready(self, game_id: str, pid: int) -> None:
        tracked = self.tracked_pidfds.get(game_id)
        if not tracked or pid not in tracked:
            return
        pfd = tracked.pop(pid)
        with contextlib.suppress(KeyError, ValueError):
            self.selector.unregister(pfd)
        with contextlib.suppress(OSError):
            os.close(pfd)

        # Re-check if the game spawned child PIDs or wineserver still alive
        if not tracked:
            self.tracked_pidfds.pop(game_id, None)
            if not self._attach_pids_for_game(game_id):
                self._schedule_settle(game_id)

    def _run_game_exit_sync(self, game_id: str) -> None:
        cfg = load_config(self.paths)
        if not cfg.get("automation", {}).get("syncOnGameExit", True):
            return
        game = self.games_by_id.get(game_id)
        if game is None:
            return
        if find_running_pids(game):
            self._attach_pids_for_game(game_id)
            return
        self.logger.info("WATCH_SYNC_TRIGGER trigger=game-exit game=%s", game_id)
        try:
            engine = SyncEngine(cfg, self.paths, allow_test_fs=self.allow_test_fs)
            engine.sync(game_id=game_id, auto=True, trigger="game-exit")
        except Exception as exc:
            self.logger.error("WATCH_SYNC_ERROR game=%s err=%s", game_id, exc)

    def _handle_prepare_for_shutdown(self) -> None:
        self.logger.info("WATCH_SHUTDOWN_SIGNAL received PrepareForShutdown(true)")
        try:
            cfg = load_config(self.paths)
            if cfg.get("automation", {}).get("syncOnShutdown", True):
                engine = SyncEngine(cfg, self.paths, allow_test_fs=self.allow_test_fs)
                engine.sync(auto=True, trigger="shutdown", timeout_sec=8.0)
        except Exception as exc:
            self.logger.error("WATCH_SHUTDOWN_SYNC_ERROR %s", exc)
        finally:
            self._release_shutdown_inhibitor()
            self.running = False

    def run(self) -> int:
        def _stop(_signum: int, _frame: Any) -> None:
            self.running = False

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        self._setup_socket()
        self._refresh_watches()
        self.selector.register(self.inotify.fd, selectors.EVENT_READ, data=("inotify", None))
        self._setup_shutdown_inhibitor()
        self.logger.info("WATCH_STARTED games=%d", len(self.games_by_id))

        try:
            while self.running:
                timeout: float | None = None
                if self.pending_settle:
                    next_due = min(self.pending_settle.values())
                    timeout = max(0.0, next_due - time.monotonic())

                try:
                    ready = self.selector.select(timeout=timeout)
                except InterruptedError:
                    continue

                for key, _mask in ready:
                    kind, payload = key.data
                    if kind == "inotify":
                        for tag, ev_path, ev_mask, name in self.inotify.read_events():
                            if name.startswith(".savesync.tmp.") or name.startswith(".savesync.displaced."):
                                continue
                            if tag == "config":
                                self._refresh_watches()
                            elif tag == "state":
                                if name == "ui-snapshot.json":
                                    self._refresh_watches()
                            elif tag.startswith("game:"):
                                if (ev_mask & IN_CREATE) and (ev_mask & IN_ISDIR) and name:
                                    new_sub = ev_path / name
                                    if not new_sub.is_symlink():
                                        self.inotify.add_watch_recursive(new_sub, tag)
                                self._handle_game_activity(tag[5:])
                            elif tag == "prefix_activity":
                                for gid in list(self.games_by_id):
                                    if gid not in self.tracked_pidfds and find_running_pids(self.games_by_id[gid]):
                                        self._handle_game_activity(gid)
                    elif kind == "socket" and self.sock is not None:
                        try:
                            anc_size = socket.CMSG_SPACE(struct.calcsize("3i")) if hasattr(socket, "SCM_CREDENTIALS") else 0
                            raw, ancdata, _flags, _addr = self.sock.recvmsg(4096, anc_size)
                            if hasattr(socket, "SCM_CREDENTIALS"):
                                peer_uid: int | None = None
                                for cmsg_level, cmsg_type, cmsg_data in ancdata:
                                    if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_CREDENTIALS:
                                        _ppid, puid, _pgid = struct.unpack("3i", cmsg_data[: struct.calcsize("3i")])
                                        peer_uid = puid
                                        break
                                if peer_uid is not None and peer_uid != os.geteuid():
                                    self.logger.warning("WATCH_SOCKET_REJECTED uid=%s", peer_uid)
                                    continue
                            msg = json.loads(raw.decode("utf-8", errors="replace"))
                            if not isinstance(msg, dict):
                                continue
                            gid = str(msg.get("gameId") or "")
                            pid = int(msg.get("pid") or 0)
                            if gid and len(gid) <= 128:
                                if gid not in self.games_by_id:
                                    self._refresh_watches()
                                self._handle_game_activity(gid, extra_pid=pid or None)
                        except (OSError, ValueError, json.JSONDecodeError, struct.error):
                            pass
                    elif kind == "pidfd":
                        gid, pid = payload
                        self._handle_pidfd_ready(gid, pid)
                    elif kind == "logind" and self.dbus_proc and self.dbus_proc.stdout:
                        try:
                            chunk = self.dbus_proc.stdout.read()
                        except OSError:
                            chunk = ""
                        if chunk:
                            self._dbus_buf += chunk
                            if len(self._dbus_buf) > 65536:
                                self._dbus_buf = self._dbus_buf[-32768:]
                            lines = self._dbus_buf.split("\n")
                            self._dbus_buf = lines[-1]
                            if any("PrepareForShutdown" in ln and "(true,)" in ln for ln in lines[:-1]):
                                self._handle_prepare_for_shutdown()
                                break

                now = time.monotonic()
                due_games = [gid for gid, due in list(self.pending_settle.items()) if now >= due]
                for gid in due_games:
                    self.pending_settle.pop(gid, None)
                    self._run_game_exit_sync(gid)
        finally:
            self._release_shutdown_inhibitor()
            if self.dbus_proc is not None:
                with contextlib.suppress(OSError):
                    self.dbus_proc.terminate()
            for tracked in self.tracked_pidfds.values():
                for pfd in tracked.values():
                    with contextlib.suppress(OSError):
                        os.close(pfd)
            self.selector.close()
            self.inotify.close()
            if self.sock is not None:
                self.sock.close()
                with contextlib.suppress(OSError):
                    self.paths.watcher_socket.unlink()
            self.logger.info("WATCH_STOPPED")
        return 0
