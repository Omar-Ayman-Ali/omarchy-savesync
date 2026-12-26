"""Safe detached game launching (argv lists only, never shell=True) + watcher notification."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from . import EXIT_RUNNING, EXIT_UNSUPPORTED, SaveSyncError
from .config import RuntimePaths
from .discovery import DiscoveredGame
from .running import is_game_running


def build_launch_argv(game: DiscoveredGame) -> list[str]:
    """Construct an explicit argv list for launching `game` on Omarchy."""
    if not game.installed_on_omarchy:
        raise SaveSyncError(
            EXIT_UNSUPPORTED,
            "windows_only",
            f"{game.title} is installed on Windows only and cannot be launched on Omarchy.",
        )

    launch = game.launch or {}
    kind = str(launch.get("kind") or "none")

    if kind == "steam":
        appid = launch.get("appId") or game.steam_app_id
        if not appid:
            raise SaveSyncError(EXIT_UNSUPPORTED, "launch_unconfigured", f"Missing Steam AppID for {game.title}.")
        steam_bin = shutil.which("steam") or "/usr/bin/steam"
        return [steam_bin, f"steam://rungameid/{int(appid)}"]

    if kind == "heroic":
        app_name = str(launch.get("appName") or game.epic_app_name or "")
        runner = str(launch.get("runner") or "")
        if not app_name:
            raise SaveSyncError(EXIT_UNSUPPORTED, "launch_unconfigured", f"Missing Heroic appName for {game.title}.")
        heroic_bin = shutil.which("heroic") or "/usr/bin/heroic"
        url = (
            f"heroic://launch?appName={app_name}&runner={runner}"
            if runner
            else f"heroic://launch?appName={app_name}"
        )
        return [heroic_bin, "--no-gui", url]

    if kind == "desktop":
        # Prefer direct parsed argv list (verified safe shlex split of Exec=) when executable exists,
        # falling back to gtk-launch <desktopId>.
        argv = launch.get("argv")
        if isinstance(argv, list) and argv and all(isinstance(x, str) for x in argv):
            if Path(argv[0]).exists() or shutil.which(argv[0]):
                return list(argv)
        desktop_id = str(launch.get("desktopId") or "")
        gtk_launch = shutil.which("gtk-launch")
        if desktop_id and gtk_launch:
            return [gtk_launch, desktop_id]
        raise SaveSyncError(
            EXIT_UNSUPPORTED,
            "launcher_missing",
            f"Launcher executable for {game.title} was not found.",
        )

    if kind == "argv":
        argv = launch.get("argv")
        if isinstance(argv, list) and argv and all(isinstance(x, str) for x in argv):
            return list(argv)

    raise SaveSyncError(
        EXIT_UNSUPPORTED,
        "launch_unconfigured",
        f"No Omarchy launch command is configured for {game.title}.",
    )


def notify_watcher_launch(paths: RuntimePaths, game_id: str, pid: int) -> bool:
    """Send a best-effort non-blocking UNIX datagram to savesync-watcher."""
    sock_path = paths.watcher_socket
    if not sock_path.exists():
        return False
    payload = json.dumps({"event": "launched", "gameId": game_id, "pid": pid}).encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.2)
            sock.sendto(payload, str(sock_path))
        return True
    except OSError:
        return False


def launch_game(
    game: DiscoveredGame,
    paths: RuntimePaths,
    *,
    dry_run: bool = False,
    proc_root: Path = Path("/proc"),
) -> dict[str, Any]:
    """Validate and launch `game` detached with shell=False."""
    if is_game_running(game, proc_root=proc_root):
        raise SaveSyncError(
            EXIT_RUNNING,
            "game_running",
            f"{game.title} is already running.",
        )

    argv = build_launch_argv(game)
    if dry_run:
        return {
            "gameId": game.game_id,
            "title": game.title,
            "launched": False,
            "dryRun": True,
            "argv": argv,
        }

    proc = subprocess.Popen(
        argv,
        shell=False,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    notified = notify_watcher_launch(paths, game.game_id, proc.pid)
    return {
        "gameId": game.game_id,
        "title": game.title,
        "launched": True,
        "pid": proc.pid,
        "argv": argv,
        "watcherNotified": notified,
    }
