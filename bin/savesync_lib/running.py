"""Unprivileged /proc scanner detecting running games and dedicated-prefix wineservers."""

from __future__ import annotations

import os
from pathlib import Path

from .discovery import DiscoveredGame


def _read_proc_environ(proc_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        raw = (proc_dir / "environ").read_bytes()
    except OSError:
        return env
    for item in raw.split(b"\x00"):
        if b"=" not in item:
            continue
        k, v = item.split(b"=", 1)
        try:
            env[k.decode("utf-8", errors="ignore")] = v.decode("utf-8", errors="ignore")
        except Exception:
            continue
    return env


def _read_proc_cmdline(proc_dir: Path) -> list[str]:
    try:
        raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]


def _read_proc_exe(proc_dir: Path) -> str:
    try:
        return os.readlink(str(proc_dir / "exe"))
    except OSError:
        return ""


def _read_proc_cwd(proc_dir: Path) -> str:
    try:
        return os.readlink(str(proc_dir / "cwd"))
    except OSError:
        return ""


def _proc_has_open_fd_under(proc_dir: Path, watched_paths: list[str], max_fds: int = 256) -> bool:
    """Return True if process holds any open file descriptor equal to or inside `watched_paths`."""
    if not watched_paths:
        return False
    fd_dir = proc_dir / "fd"
    try:
        it = os.scandir(str(fd_dir))
    except OSError:
        return False
    checked = 0
    with it:
        for entry in it:
            checked += 1
            if checked > max_fds:
                break
            try:
                target = os.readlink(entry.path)
            except OSError:
                continue
            if not target.startswith("/") or target.startswith(("/dev/", "/proc/", "/sys/")):
                continue
            # Strip kernel " (deleted)" suffix if present
            if target.endswith(" (deleted)"):
                target = target[: -len(" (deleted)")]
            norm = _norm_path_for_match(target)
            if not norm:
                continue
            for wp in watched_paths:
                if norm == wp or norm.startswith(wp + "/"):
                    return True
    return False


def _is_savesync_self_cmd(cmdline: list[str]) -> bool:
    for tok in cmdline[:3]:
        base = os.path.basename(tok.replace("\\", "/"))
        if base == "savesync":
            return True
    return False


def _norm_path_for_match(raw: str) -> str:
    cleaned = raw.replace("\\", "/").rstrip("/")
    if not cleaned:
        return ""
    try:
        return os.path.realpath(cleaned)
    except OSError:
        return cleaned


def find_running_pids(
    game: DiscoveredGame,
    *,
    proc_root: Path = Path("/proc"),
    uid: int | None = None,
    ignore_pids: set[int] | None = None,
) -> list[int]:
    """Return PIDs belonging to `game` (game exe, Steam/umu launcher, or dedicated-prefix wineserver)."""
    target_uid = os.getuid() if uid is None else uid
    skip_pids = {os.getpid()} | (ignore_pids or set())

    prefix_real = (
        _norm_path_for_match(str(game.prefix_path))
        if (game.prefix_path is not None and not game.shared_prefix)
        else ""
    )
    compat_real = ""
    if prefix_real and Path(prefix_real).name == "pfx":
        compat_real = _norm_path_for_match(str(Path(prefix_real).parent))

    install_dirs: list[str] = []
    for d in (game.omarchy_install_dir, game.windows_install_dir):
        if d is not None:
            nd = _norm_path_for_match(str(d))
            if nd and nd not in install_dirs:
                install_dirs.append(nd)

    save_targets: list[str] = []
    for r in game.roots:
        if r.shared_storage:
            continue
        for sp in (r.omarchy_path, r.windows_path):
            ns = _norm_path_for_match(str(sp))
            if ns and ns not in save_targets:
                save_targets.append(ns)

    watched_fs_targets = list(dict.fromkeys([*install_dirs, *save_targets]))

    exe_names = {name.casefold() for name in game.exe_names if name}
    appid_str = str(game.steam_app_id) if game.steam_app_id is not None else ""
    umu_id = f"umu-{appid_str}" if appid_str else ""

    matched: list[int] = []
    if not proc_root.is_dir():
        return matched

    try:
        entries = list(os.scandir(str(proc_root)))
    except OSError:
        return matched

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in skip_pids:
            continue
        proc_dir = Path(entry.path)
        try:
            st = proc_dir.stat()
            if st.st_uid != target_uid:
                continue
        except OSError:
            continue

        cmdline = _read_proc_cmdline(proc_dir)
        # Never match the savesync CLI binary itself (check basename, not substring in temp paths!)
        if _is_savesync_self_cmd(cmdline):
            continue

        # 1. Environment variable match (catches wineserver, umu-run, proton, wine64-preloader, child exes)
        env = _read_proc_environ(proc_dir)
        if env:
            wine_pfx = _norm_path_for_match(env.get("WINEPREFIX", ""))
            if prefix_real and wine_pfx:
                if wine_pfx == prefix_real or (
                    compat_real and wine_pfx == compat_real
                ) or (
                    wine_pfx.endswith("/pfx") and _norm_path_for_match(str(Path(wine_pfx).parent)) == prefix_real
                ):
                    matched.append(pid)
                    continue

            compat_env = _norm_path_for_match(env.get("STEAM_COMPAT_DATA_PATH", ""))
            if compat_real and compat_env and compat_env == compat_real:
                matched.append(pid)
                continue

            if appid_str:
                if env.get("SteamAppId") == appid_str or env.get("SteamGameId") == appid_str:
                    matched.append(pid)
                    continue
                if env.get("GAMEID") == umu_id or env.get("UMU_ID") == umu_id:
                    matched.append(pid)
                    continue

        # 2. /proc/<pid>/exe or /proc/<pid>/cwd match inside install dir or save roots
        exe_path = _read_proc_exe(proc_dir)
        if exe_path:
            exe_norm = _norm_path_for_match(exe_path)
            if any(exe_norm == idir or exe_norm.startswith(idir + "/") for idir in install_dirs):
                matched.append(pid)
                continue

        cwd_path = _read_proc_cwd(proc_dir)
        if cwd_path:
            cwd_norm = _norm_path_for_match(cwd_path)
            if any(cwd_norm == wt or cwd_norm.startswith(wt + "/") for wt in watched_fs_targets):
                matched.append(pid)
                continue

        # 3. /proc/<pid>/cmdline match against install dir or known executable basename
        hit_cmd = False
        for tok in cmdline:
            tok_posix = tok.replace("\\", "/")
            # Strip Wine drive letter prefix (Z:/... or C:/...)
            if len(tok_posix) >= 2 and tok_posix[1] == ":" and tok_posix[0].isalpha():
                stripped = tok_posix[2:]
                if tok_posix[0].upper() == "Z":
                    tok_posix = stripped
            tok_norm = _norm_path_for_match(tok_posix) if tok_posix.startswith("/") else tok_posix
            if any(tok_norm.startswith(idir + "/") for idir in install_dirs):
                hit_cmd = True
                break
            if exe_names:
                base = os.path.basename(tok_posix).casefold()
                if base in exe_names:
                    hit_cmd = True
                    break
        if hit_cmd:
            matched.append(pid)
            continue

        # 4. /proc/<pid>/fd open-file guard (catches manual games or Wine processes holding open saves/assets)
        if _proc_has_open_fd_under(proc_dir, watched_fs_targets):
            matched.append(pid)

    return sorted(matched)


def is_game_running(
    game: DiscoveredGame,
    *,
    proc_root: Path = Path("/proc"),
    uid: int | None = None,
    ignore_pids: set[int] | None = None,
) -> bool:
    return bool(find_running_pids(game, proc_root=proc_root, uid=uid, ignore_pids=ignore_pids))
