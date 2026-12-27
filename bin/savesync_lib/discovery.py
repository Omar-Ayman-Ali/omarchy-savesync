"""Multi-source game discovery (Steam, Heroic, Epic/GOG, win-game-run, Manual) and save root pairing."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import RuntimePaths, safe_game_slug
from .manifest import (
    ManifestEntry,
    ManifestIndex,
    ResolvedRootCandidate,
    build_placeholder_map,
    classify_registry_saves,
    normalize_name,
    resolve_case_insensitive_path,
    resolve_template_pair,
    select_windows_save_templates,
)
from .mounts import are_paths_overlapping, is_shared_storage

# Non-game Steam runtime / tool AppIDs and title prefixes to exclude
NON_GAME_STEAM_APPIDS = frozenset({228980, 1493710, 4183110, 1391110, 1628350, 1070560, 1826330})
NON_GAME_TITLE_PREFIXES = (
    "proton ",
    "proton-",
    "steam linux runtime",
    "steamworks common redistributables",
)


@dataclass
class SaveRootSpec:
    root_id: str
    windows_path: Path
    omarchy_path: Path
    windows_confinement: Path
    omarchy_confinement: Path
    is_file: bool = False
    shared_storage: bool = False
    source: str = "ludusavi"
    blocked_code: str = ""
    blocked_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rootId": self.root_id,
            "windowsPath": str(self.windows_path),
            "omarchyPath": str(self.omarchy_path),
            "isFile": self.is_file,
            "sharedStorage": self.shared_storage,
            "source": self.source,
        }


@dataclass
class DiscoveredGame:
    game_id: str
    title: str
    steam_app_id: int | None = None
    gog_id: int | None = None
    epic_app_name: str = ""
    sources: dict[str, str] = field(default_factory=dict)
    installed_on_omarchy: bool = False
    installed_on_windows: bool = False
    prefix_path: Path | None = None
    prefix_ready: bool = False
    shared_prefix: bool = False
    windows_install_dir: Path | None = None
    omarchy_install_dir: Path | None = None
    windows_store_root: Path | None = None
    omarchy_store_root: Path | None = None
    launch: dict[str, Any] = field(default_factory=dict)
    exe_names: list[str] = field(default_factory=list)
    cloud_detected: bool = False
    cloud_provider: str = ""
    native_linux: bool = False
    registry_saves: str = "none"
    roots: list[SaveRootSpec] = field(default_factory=list)
    cover_override: str = ""
    discovery_block_code: str = ""
    discovery_block_reason: str = ""


def parse_vdf(text: str) -> dict[str, Any]:
    """Parse Valve KeyValues / VDF / ACF files safely without external libraries."""
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch in ("{", "}"):
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                else:
                    buf.append(text[i])
                    i += 1
            i += 1  # closing quote
            tokens.append("".join(buf))
            continue
        # Unquoted token
        start = i
        while i < n and not text[i].isspace() and text[i] not in ("{", "}", '"'):
            i += 1
        tokens.append(text[start:i])

    pos = 0
    max_depth = 32

    def _parse_block(depth: int = 0) -> dict[str, Any]:
        nonlocal pos
        obj: dict[str, Any] = {}
        if depth > max_depth:
            return obj
        while pos < len(tokens):
            tok = tokens[pos]
            if tok == "}":
                pos += 1
                break
            if tok == "{":
                pos += 1
                _parse_block(depth + 1)
                continue
            key = tok
            pos += 1
            if pos >= len(tokens):
                break
            nxt = tokens[pos]
            if nxt == "}":
                # Malformed key without value before closing brace; do not consume '}' as value
                pos += 1
                break
            if nxt == "{":
                pos += 1
                obj[key] = _parse_block(depth + 1)
            else:
                obj[key] = nxt
                pos += 1
        return obj

    return _parse_block(0)


def _is_non_game_steam(appid: int, name: str) -> bool:
    if appid in NON_GAME_STEAM_APPIDS:
        return True
    low = name.strip().casefold()
    return any(low.startswith(pref) for pref in NON_GAME_TITLE_PREFIXES)


def _sanitize_prefix_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return cleaned or "default"


def _map_windows_dir_path(
    win_path: str,
    win_mount: Path,
    extra_mounts: list[Path],
) -> Path | None:
    """Map any Windows directory path (e.g. D:\\Games\\Foo) to its Linux mount path without requiring steamapps/."""
    norm = win_path.replace("\\", "/").strip()
    m = re.match(r"^([A-Za-z]):/(.*)$", norm)
    if not m:
        return None
    drive_letter = m.group(1).upper()
    rel = m.group(2).strip("/")

    if drive_letter == "C":
        candidate = resolve_case_insensitive_path(win_mount / rel, anchor=win_mount)
        if candidate.is_dir():
            return candidate

    for mount in extra_mounts:
        if not mount.is_dir():
            continue
        cand = resolve_case_insensitive_path(mount / rel, anchor=mount)
        if cand.is_dir():
            return cand
    return None


def _map_windows_library_path(
    win_lib_path: str,
    content_id: str,
    win_mount: Path,
    extra_mounts: list[Path],
) -> Path | None:
    """Map a Windows Steam library path (e.g. D:\\SteamLibrary) to its Linux mount path."""
    norm = win_lib_path.replace("\\", "/").strip()
    m = re.match(r"^([A-Za-z]):/(.*)$", norm)
    if not m:
        return None
    drive_letter = m.group(1).upper()
    rel = m.group(2).strip("/")

    if drive_letter == "C":
        candidate = resolve_case_insensitive_path(win_mount / rel, anchor=win_mount)
        if candidate.is_dir():
            return candidate

    # Match by Steam libraryfolder.vdf contentid across extra mounts (deterministic even if drive letters shift)
    if content_id:
        for mount in extra_mounts:
            if not mount.is_dir():
                continue
            cand = resolve_case_insensitive_path(mount / rel, anchor=mount)
            lf = cand / "libraryfolder.vdf"
            if lf.is_file():
                try:
                    parsed = parse_vdf(lf.read_text(encoding="utf-8", errors="replace"))
                    lf_inner = parsed.get("libraryfolder", parsed)
                    if isinstance(lf_inner, dict) and str(lf_inner.get("contentid", "")) == content_id:
                        return cand
                except OSError:
                    pass

    # Fallback: direct relative match on extra mounts
    for mount in extra_mounts:
        if not mount.is_dir():
            continue
        cand = resolve_case_insensitive_path(mount / rel, anchor=mount)
        if (cand / "steamapps").is_dir():
            return cand
    return None


def _scan_steam_library(steamapps_dir: Path) -> list[dict[str, Any]]:
    apps: list[dict[str, Any]] = []
    if not steamapps_dir.is_dir():
        return apps
    for acf in sorted(steamapps_dir.glob("appmanifest_*.acf")):
        try:
            parsed = parse_vdf(acf.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        state = parsed.get("AppState")
        if not isinstance(state, dict):
            continue
        try:
            appid = int(str(state.get("appid", "")).strip())
        except ValueError:
            continue
        name = str(state.get("name") or f"Steam App {appid}").strip()
        if _is_non_game_steam(appid, name):
            continue
        installdir = str(state.get("installdir") or "").strip()
        state_flags = int(str(state.get("StateFlags") or "0")) if str(state.get("StateFlags") or "0").isdigit() else 0
        apps.append(
            {
                "appid": appid,
                "name": name,
                "installdir": installdir,
                "install_path": (steamapps_dir / "common" / installdir) if installdir else None,
                "steamapps_dir": steamapps_dir,
                "state_flags": state_flags,
            }
        )
    return apps


def _load_steam_compat_mapping(steam_root: Path) -> set[int]:
    """Return set of Steam AppIDs with an explicit Proton CompatToolMapping in config.vdf."""
    mapped: set[int] = set()
    cfg_vdf = steam_root / "config" / "config.vdf"
    if not cfg_vdf.is_file():
        return mapped
    try:
        parsed = parse_vdf(cfg_vdf.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return mapped
    cur: Any = parsed
    for key in ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping"):
        if isinstance(cur, dict):
            # Case-insensitive lookup
            found = None
            for k, v in cur.items():
                if k.casefold() == key.casefold():
                    found = v
                    break
            cur = found
        else:
            cur = None
            break
    if isinstance(cur, dict):
        for app_key, val in cur.items():
            if app_key.isdigit() and isinstance(val, dict) and val.get("name"):
                mapped.add(int(app_key))
    return mapped


def _detect_local_steam_cloud_apps(steam_root: Path) -> set[int]:
    """Detect Steam AppIDs with local Steam Cloud metadata (remotecache.vdf or localconfig cloud)."""
    cloud_apps: set[int] = set()
    userdata = steam_root / "userdata"
    if not userdata.is_dir():
        return cloud_apps
    for user_dir in userdata.iterdir():
        if not user_dir.is_dir() or not user_dir.name.isdigit():
            continue
        for child in user_dir.iterdir():
            if child.is_dir() and child.name.isdigit() and (child / "remotecache.vdf").is_file():
                cloud_apps.add(int(child.name))
        lc = user_dir / "config" / "localconfig.vdf"
        if lc.is_file():
            try:
                parsed = parse_vdf(lc.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            # Traverse UserLocalConfigStore -> Software -> Valve -> Steam -> apps
            cur: Any = parsed
            for key in ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps"):
                if isinstance(cur, dict):
                    cur = next((v for k, v in cur.items() if k.casefold() == key.casefold()), None)
                else:
                    cur = None
                    break
            if isinstance(cur, dict):
                for app_key, app_val in cur.items():
                    if app_key.isdigit() and isinstance(app_val, dict):
                        cloud_node = app_val.get("cloud") or app_val.get("Cloud")
                        if isinstance(cloud_node, dict) and cloud_node:
                            cloud_apps.add(int(app_key))
    return cloud_apps


def _discover_steam_games(
    cfg: dict[str, Any],
    win_mount: Path,
    extra_mounts: list[Path],
) -> dict[str, DiscoveredGame]:
    games: dict[str, DiscoveredGame] = {}
    steam_root = Path(cfg["omarchy"]["steamRoot"])
    compat_mapped = _load_steam_compat_mapping(steam_root)
    local_cloud_apps = _detect_local_steam_cloud_apps(steam_root)

    # 1. Omarchy Steam libraries
    linux_libs: list[Path] = []
    if (steam_root / "steamapps").is_dir():
        linux_libs.append(steam_root)
    lf_vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    if lf_vdf.is_file():
        try:
            parsed = parse_vdf(lf_vdf.read_text(encoding="utf-8", errors="replace"))
            root_block = parsed.get("libraryfolders", parsed)
            if isinstance(root_block, dict):
                for entry in root_block.values():
                    if isinstance(entry, dict) and entry.get("path"):
                        p = Path(str(entry["path"]))
                        if p not in linux_libs and (p / "steamapps").is_dir():
                            linux_libs.append(p)
        except OSError:
            pass

    for lib in linux_libs:
        for app in _scan_steam_library(lib / "steamapps"):
            appid = app["appid"]
            gid = f"steam:{appid}"
            compat_pfx = lib / "steamapps" / "compatdata" / str(appid) / "pfx"
            if not compat_pfx.exists():
                compat_pfx = steam_root / "steamapps" / "compatdata" / str(appid) / "pfx"
            prefix_ready = (compat_pfx / "drive_c").is_dir()
            has_compat_hint = prefix_ready or (appid in compat_mapped)
            g = DiscoveredGame(
                game_id=gid,
                title=app["name"],
                steam_app_id=appid,
                sources={"omarchy": "steam"},
                installed_on_omarchy=True,
                prefix_path=compat_pfx,
                prefix_ready=prefix_ready,
                omarchy_install_dir=app["install_path"],
                omarchy_store_root=steam_root,
                launch={
                    "kind": "steam",
                    "appId": appid,
                    "displayLauncher": "Steam (Proton)",
                },
                cloud_detected=appid in local_cloud_apps,
                cloud_provider="steam" if appid in local_cloud_apps else "",
            )
            # Mark temporary hint for native check after manifest lookup
            g.sources["_has_compat_hint"] = "1" if has_compat_hint else "0"
            games[gid] = g

    # 2. Windows Steam libraries
    win_steam_root = resolve_case_insensitive_path(
        win_mount / "Program Files (x86)" / "Steam", anchor=win_mount
    )
    win_libs: list[Path] = []
    if (win_steam_root / "steamapps").is_dir():
        win_libs.append(win_steam_root)
    win_lf = win_steam_root / "steamapps" / "libraryfolders.vdf"
    if win_lf.is_file():
        try:
            parsed = parse_vdf(win_lf.read_text(encoding="utf-8", errors="replace"))
            root_block = parsed.get("libraryfolders", parsed)
            if isinstance(root_block, dict):
                for entry in root_block.values():
                    if not isinstance(entry, dict) or not entry.get("path"):
                        continue
                    mapped = _map_windows_library_path(
                        str(entry["path"]),
                        str(entry.get("contentid") or ""),
                        win_mount,
                        extra_mounts,
                    )
                    if mapped is not None and mapped not in win_libs:
                        win_libs.append(mapped)
        except OSError:
            pass
    else:
        # Even if C: isn't mounted, check SteamLibrary on already-mounted extra Windows drives
        for mount in extra_mounts:
            sl = resolve_case_insensitive_path(mount / "SteamLibrary", anchor=mount)
            if (sl / "steamapps").is_dir() and sl not in win_libs:
                win_libs.append(sl)

    for lib in win_libs:
        for app in _scan_steam_library(lib / "steamapps"):
            appid = app["appid"]
            gid = f"steam:{appid}"
            if gid in games:
                g = games[gid]
                g.installed_on_windows = True
                g.sources["windows"] = "steam"
                g.windows_install_dir = app["install_path"]
                g.windows_store_root = win_steam_root if win_steam_root.is_dir() else lib
            else:
                games[gid] = DiscoveredGame(
                    game_id=gid,
                    title=app["name"],
                    steam_app_id=appid,
                    sources={"windows": "steam"},
                    installed_on_windows=True,
                    windows_install_dir=app["install_path"],
                    windows_store_root=win_steam_root if win_steam_root.is_dir() else lib,
                    launch={"kind": "none", "displayLauncher": "Windows Steam"},
                )
    return games


def _discover_heroic_games(cfg: dict[str, Any]) -> dict[str, DiscoveredGame]:
    games: dict[str, DiscoveredGame] = {}
    heroic_root = Path(cfg["omarchy"]["heroicConfigRoot"])
    if not heroic_root.is_dir():
        return games

    default_prefix = Path.home() / "Games" / "Heroic" / "Prefixes" / "shared"
    main_cfg = heroic_root / "config.json"
    if main_cfg.is_file():
        try:
            hc = json.loads(main_cfg.read_text(encoding="utf-8"))
            wp = hc.get("defaultSettings", {}).get("winePrefix")
            if isinstance(wp, str) and wp.strip():
                default_prefix = Path(wp)
        except (OSError, json.JSONDecodeError):
            pass

    def _load_game_prefix(app_name: str) -> tuple[Path, bool]:
        gc_path = heroic_root / "GamesConfig" / f"{app_name}.json"
        if gc_path.is_file():
            try:
                gc = json.loads(gc_path.read_text(encoding="utf-8"))
                inner = gc.get(app_name, gc)
                if isinstance(inner, dict) and isinstance(inner.get("winePrefix"), str) and inner["winePrefix"].strip():
                    p = Path(inner["winePrefix"])
                    return p, p.name.casefold() == "shared"
            except (OSError, json.JSONDecodeError):
                pass
        return default_prefix, default_prefix.name.casefold() == "shared"

    # 1. Legendary (Epic)
    leg_file = heroic_root / "legendaryConfig" / "legendary" / "installed.json"
    if leg_file.is_file():
        try:
            leg_data = json.loads(leg_file.read_text(encoding="utf-8"))
            if isinstance(leg_data, dict):
                for app_name, item in leg_data.items():
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or app_name)
                    install_path = Path(item["install_path"]) if item.get("install_path") else None
                    pfx, is_shared_pfx = _load_game_prefix(app_name)
                    drive_c_root = (pfx / "pfx") if (pfx / "pfx" / "drive_c").is_dir() else pfx
                    platform = str(item.get("platform") or "Windows").casefold()
                    gid = f"heroic:legendary:{app_name}"
                    games[gid] = DiscoveredGame(
                        game_id=gid,
                        title=title,
                        epic_app_name=app_name,
                        sources={"omarchy": "heroic-legendary"},
                        installed_on_omarchy=True,
                        prefix_path=drive_c_root,
                        prefix_ready=(drive_c_root / "drive_c").is_dir(),
                        shared_prefix=is_shared_pfx,
                        omarchy_install_dir=install_path,
                        native_linux=(platform == "linux"),
                        launch={
                            "kind": "heroic",
                            "appName": app_name,
                            "runner": "legendary",
                            "displayLauncher": "Heroic (Epic)",
                        },
                    )
        except (OSError, json.JSONDecodeError):
            pass

    # 2. GOG
    gog_titles: dict[str, str] = {}
    gog_cache_file = heroic_root / "store_cache" / "gog_library.json"
    if gog_cache_file.is_file():
        try:
            gog_cache = json.loads(gog_cache_file.read_text(encoding="utf-8"))
            cache_games = gog_cache.get("games", []) if isinstance(gog_cache, dict) else []
            for entry in cache_games:
                if isinstance(entry, dict) and entry.get("app_name") and entry.get("title"):
                    gog_titles[str(entry["app_name"])] = str(entry["title"])
        except (OSError, json.JSONDecodeError):
            pass

    gog_file = heroic_root / "gog_store" / "installed.json"
    if gog_file.is_file():
        try:
            gog_data = json.loads(gog_file.read_text(encoding="utf-8"))
            items = gog_data.get("installed", []) if isinstance(gog_data, dict) else []
            for item in items:
                if not isinstance(item, dict) or not item.get("appName"):
                    continue
                app_name = str(item["appName"])
                title = str(item.get("title") or gog_titles.get(app_name) or app_name)
                install_path = Path(item["install_path"]) if item.get("install_path") else None
                pfx, is_shared_pfx = _load_game_prefix(app_name)
                drive_c_root = (pfx / "pfx") if (pfx / "pfx" / "drive_c").is_dir() else pfx
                platform = str(item.get("platform") or "windows").casefold()
                gid = f"heroic:gog:{app_name}"
                games[gid] = DiscoveredGame(
                    game_id=gid,
                    title=title,
                    gog_id=int(app_name) if app_name.isdigit() else None,
                    sources={"omarchy": "heroic-gog"},
                    installed_on_omarchy=True,
                    prefix_path=drive_c_root,
                    prefix_ready=(drive_c_root / "drive_c").is_dir(),
                    shared_prefix=is_shared_pfx,
                    omarchy_install_dir=install_path,
                    native_linux=(platform == "linux"),
                    launch={
                        "kind": "heroic",
                        "appName": app_name,
                        "runner": "gog",
                        "displayLauncher": "Heroic (GOG)",
                    },
                )
        except (OSError, json.JSONDecodeError):
            pass

    # 3. Sideload
    side_file = heroic_root / "sideload_apps" / "library.json"
    if side_file.is_file():
        try:
            side_data = json.loads(side_file.read_text(encoding="utf-8"))
            items = side_data.get("games", []) if isinstance(side_data, dict) else []
            for item in items:
                if not isinstance(item, dict) or not item.get("app_name"):
                    continue
                app_name = str(item["app_name"])
                title = str(item.get("title") or app_name)
                install_obj = item.get("install") if isinstance(item.get("install"), dict) else {}
                exe = str(install_obj.get("executable") or "")
                install_path = Path(exe).parent if exe else None
                pfx, is_shared_pfx = _load_game_prefix(app_name)
                drive_c_root = (pfx / "pfx") if (pfx / "pfx" / "drive_c").is_dir() else pfx
                platform = str(install_obj.get("platform") or "windows").casefold()
                gid = f"heroic:sideload:{app_name}"
                games[gid] = DiscoveredGame(
                    game_id=gid,
                    title=title,
                    sources={"omarchy": "heroic-sideload"},
                    installed_on_omarchy=True,
                    prefix_path=drive_c_root,
                    prefix_ready=(drive_c_root / "drive_c").is_dir(),
                    shared_prefix=is_shared_pfx,
                    omarchy_install_dir=install_path,
                    exe_names=[Path(exe).name] if exe else [],
                    native_linux=(platform == "linux"),
                    launch={
                        "kind": "heroic",
                        "appName": app_name,
                        "runner": "sideload",
                        "displayLauncher": "Heroic (Sideload)",
                    },
                )
        except (OSError, json.JSONDecodeError):
            pass

    return games


def _discover_windows_epic_gog(
    win_mount: Path,
    extra_mounts: list[Path],
    existing_games: dict[str, DiscoveredGame],
) -> None:
    """Scan Windows Epic manifests and GOG installs, merging into Heroic entries when matching."""
    by_epic = {g.epic_app_name.casefold(): g for g in existing_games.values() if g.epic_app_name}
    by_gog = {g.gog_id: g for g in existing_games.values() if g.gog_id is not None}
    by_title = {normalize_name(g.title): g for g in existing_games.values()}

    # Epic Manifests (*.item)
    manifests_dir = resolve_case_insensitive_path(
        win_mount / "ProgramData" / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests",
        anchor=win_mount,
    )
    if manifests_dir.is_dir():
        for item_file in sorted(manifests_dir.glob("*.item")):
            try:
                data = json.loads(item_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict) or data.get("bIsIncompleteInstall"):
                continue
            app_name = str(data.get("AppName") or "").strip()
            title = str(data.get("DisplayName") or app_name).strip()
            if not app_name:
                continue
            win_loc_str = str(data.get("InstallLocation") or "")
            win_loc = _map_windows_dir_path(win_loc_str, win_mount, extra_mounts)
            match = by_epic.get(app_name.casefold()) or by_title.get(normalize_name(title))
            if match:
                match.installed_on_windows = True
                match.sources["windows"] = "epic"
                match.windows_install_dir = win_loc
            else:
                gid = f"epic:{app_name}"
                g = DiscoveredGame(
                    game_id=gid,
                    title=title,
                    epic_app_name=app_name,
                    sources={"windows": "epic"},
                    installed_on_windows=True,
                    windows_install_dir=win_loc,
                    launch={"kind": "none", "displayLauncher": "Windows Epic"},
                )
                existing_games[gid] = g
                by_epic[app_name.casefold()] = g
                by_title[normalize_name(title)] = g

    # Fallback scan for <mount>/epicgames/* folders not covered by .item manifests
    for base in [win_mount, *extra_mounts]:
        epic_dir = resolve_case_insensitive_path(base / "epicgames", anchor=base)
        if not epic_dir.is_dir():
            continue
        try:
            sub_entries = sorted(epic_dir.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for game_dir in sub_entries:
            if not game_dir.is_dir() or game_dir.is_symlink():
                continue
            title = game_dir.name.strip()
            if not title:
                continue
            norm_t = normalize_name(title)
            match = by_title.get(norm_t)
            if match:
                if not match.installed_on_windows:
                    match.installed_on_windows = True
                    match.sources["windows"] = "epic"
                if match.windows_install_dir is None:
                    match.windows_install_dir = game_dir
            else:
                slug = safe_game_slug(title)
                gid = f"epic:{slug}"
                g = DiscoveredGame(
                    game_id=gid,
                    title=title,
                    epic_app_name=slug,
                    sources={"windows": "epic"},
                    installed_on_windows=True,
                    windows_install_dir=game_dir,
                    launch={"kind": "none", "displayLauncher": "Windows Epic"},
                )
                existing_games[gid] = g
                by_epic[slug.casefold()] = g
                by_title[norm_t] = g

    # GOG Games/*/goggame-*.info AND Program Files (x86)/GOG Galaxy/Games/*/goggame-*.info across C: and extra mounts
    for base in [win_mount, *extra_mounts]:
        gog_roots = [
            resolve_case_insensitive_path(base / "GOG Games", anchor=base),
            resolve_case_insensitive_path(base / "Program Files (x86)" / "GOG Galaxy" / "Games", anchor=base),
        ]
        seen_gog_roots: set[str] = set()
        for gog_root in gog_roots:
            key = os.path.normpath(str(gog_root)).casefold()
            if key in seen_gog_roots or not gog_root.is_dir():
                continue
            seen_gog_roots.add(key)
            for info_file in sorted(gog_root.glob("*/goggame-*.info")):
                try:
                    data = json.loads(info_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                raw_gid = str(data.get("gameId") or "").strip()
                gog_int = int(raw_gid) if raw_gid.isdigit() else None
                title = str(data.get("name") or info_file.parent.name).strip()
                match = (by_gog.get(gog_int) if gog_int is not None else None) or by_title.get(
                    normalize_name(title)
                )
                if match:
                    match.installed_on_windows = True
                    match.sources["windows"] = "gog"
                    match.windows_install_dir = info_file.parent
                else:
                    gid = f"gog:{raw_gid or safe_game_slug(title)}"
                    g = DiscoveredGame(
                        game_id=gid,
                        title=title,
                        gog_id=gog_int,
                        sources={"windows": "gog"},
                        installed_on_windows=True,
                        windows_install_dir=info_file.parent,
                        launch={"kind": "none", "displayLauncher": "Windows GOG"},
                    )
                    existing_games[gid] = g
                    if gog_int is not None:
                        by_gog[gog_int] = g
                    by_title[normalize_name(title)] = g


def _parse_win_game_run_args(argv: list[str]) -> tuple[str | None, int | None, Path | None]:
    """Parse `win-game-run [--prefix NAME] [--gameid umu-APPID] ... <exe_path>` arguments."""
    prefix_name: str | None = None
    steam_appid: int | None = None
    exe_path: Path | None = None

    i = 1
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--prefix" and i + 1 < n:
            prefix_name = argv[i + 1]
            i += 2
        elif tok == "--gameid" and i + 1 < n:
            gid_val = argv[i + 1]
            m = re.match(r"^umu-(\d+)$", gid_val)
            if m:
                steam_appid = int(m.group(1))
            i += 2
        elif tok in ("--dll", "--proton") and i + 1 < n:
            i += 2
        elif tok in ("--mangohud", "--no-prime", "--no-gamemode"):
            i += 1
        elif tok == "--":
            if i + 1 < n:
                exe_path = Path(argv[i + 1])
            break
        elif tok.startswith("-"):
            i += 1
        else:
            exe_path = Path(tok)
            break

    if not prefix_name and exe_path is not None:
        prefix_name = _sanitize_prefix_name(exe_path.parent.name)
    return prefix_name, steam_appid, exe_path


def _parse_wrapper_script(script_path: Path) -> tuple[str | None, int | None, Path | None, list[str]]:
    """Inspect a user wrapper script (e.g. ~/.local/bin/win-game-bo2) calling win-game-run."""
    if not script_path.is_file():
        return None, None, None, []
    try:
        text = script_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, None, []
    if "win-game-run" not in text:
        return None, None, None, []

    prefix_m = re.search(r"--prefix\s+([A-Za-z0-9._-]+)", text)
    gameid_m = re.search(r"--gameid\s+umu-(\d+)", text)
    gdir_m = re.search(r'^GAME_DIR="([^"]+)"', text, flags=re.MULTILINE)
    exes = re.findall(r'exe="([^"]+\.exe)"', text, flags=re.IGNORECASE)

    prefix_name = prefix_m.group(1) if prefix_m else None
    steam_appid = int(gameid_m.group(1)) if gameid_m else None
    game_dir = Path(gdir_m.group(1)) if gdir_m else None
    return prefix_name, steam_appid, game_dir, exes


def _discover_win_game_run_desktops(cfg: dict[str, Any]) -> dict[str, DiscoveredGame]:
    """Scan ~/.local/share/applications/win-game-*.desktop for standalone Proton games."""
    apps_dir = Path(cfg["omarchy"]["applicationsDir"])
    prefixes_root = Path(cfg["omarchy"]["prefixesRoot"])
    grouped: dict[str, DiscoveredGame] = {}
    if not apps_dir.is_dir():
        return grouped

    for desktop_file in sorted(apps_dir.glob("win-game-*.desktop")):
        try:
            text = desktop_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Parse only the primary [Desktop Entry] section
        in_main = False
        name = ""
        exec_line = ""
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                in_main = line == "[Desktop Entry]"
                continue
            if not in_main:
                continue
            if line.startswith("Name=") and not name:
                name = line.split("=", 1)[1].strip()
            elif line.startswith("Exec=") and not exec_line:
                exec_line = line.split("=", 1)[1].strip()

        if not exec_line:
            continue
        try:
            argv = shlex.split(exec_line)
        except ValueError:
            continue
        if not argv:
            continue

        cmd_base = Path(argv[0]).name
        prefix_name: str | None = None
        steam_appid: int | None = None
        install_dir: Path | None = None
        exe_names: list[str] = []

        if cmd_base == "win-game-run":
            prefix_name, steam_appid, exe_path = _parse_win_game_run_args(argv)
            if exe_path is not None:
                install_dir = exe_path.parent
                exe_names.append(exe_path.name)
        elif cmd_base.startswith("win-game-"):
            prefix_name, steam_appid, install_dir, exe_names = _parse_wrapper_script(Path(argv[0]))
        else:
            # Non-Proton launcher (e.g. win-game-minecraft.desktop running xdg-terminal-exec)
            continue

        if not prefix_name:
            continue

        gid = f"wingame:{prefix_name}"
        pfx_path = prefixes_root / prefix_name
        prefix_ready = (pfx_path / "drive_c").is_dir()
        exe_or_dir_exists = bool(
            (install_dir and install_dir.is_dir())
            and (
                not exe_names
                or any((install_dir / exe).is_file() for exe in exe_names)
            )
        )
        # Skip stale .desktop launchers whose game folder/exe no longer exists and have no Proton prefix
        if not exe_or_dir_exists and not prefix_ready:
            continue

        # Strip mode suffixes like "(Campaign)" when grouping multi-mode launchers (e.g. CoD BO2)
        clean_title = re.sub(r"\s*\((Campaign|Multiplayer Offline|Zombies)\)\s*$", "", name).strip()
        is_primary_mode = desktop_file.stem.endswith("-sp") or clean_title == name

        if gid in grouped:
            g = grouped[gid]
            for exe in exe_names:
                if exe not in g.exe_names:
                    g.exe_names.append(exe)
            if is_primary_mode:
                g.launch["desktopId"] = desktop_file.name
                g.launch["argv"] = argv
            continue

        grouped[gid] = DiscoveredGame(
            game_id=gid,
            title=clean_title or prefix_name,
            steam_app_id=steam_appid,
            sources={
                "omarchy": "win-game-run",
                "windows": "standalone_dir" if (install_dir and install_dir.exists()) else "unknown",
            },
            installed_on_omarchy=True,
            installed_on_windows=bool(install_dir and install_dir.exists()),
            prefix_path=pfx_path,
            prefix_ready=prefix_ready,
            windows_install_dir=install_dir,
            omarchy_install_dir=install_dir,
            exe_names=exe_names,
            launch={
                "kind": "desktop",
                "desktopId": desktop_file.name,
                "argv": argv,
                "displayLauncher": "Proton (win-game-run)",
            },
        )
    return grouped


def compute_stable_root_id(windows_path: Path, omarchy_path: Path) -> str:
    """Derive a deterministic root_id from normalized path pair (never shifts when other roots appear)."""
    nw = os.path.normpath(str(windows_path)).casefold()
    nl = os.path.normpath(str(omarchy_path)).casefold()
    digest = hashlib.sha256(f"{nw}\0{nl}".encode("utf-8")).hexdigest()[:12]
    return f"root_{digest}"


def _infer_prefix_from_save_path(omarchy_save_path: Path) -> Path | None:
    cur = Path(os.path.normpath(str(omarchy_save_path)))
    for ancestor in (cur, *cur.parents):
        if ancestor.name.casefold() == "drive_c" and ancestor.parent != ancestor:
            return ancestor.parent
    return None


def _discover_manual_games(cfg: dict[str, Any]) -> dict[str, DiscoveredGame]:
    games: dict[str, DiscoveredGame] = {}
    prefixes_root = Path(cfg["omarchy"]["prefixesRoot"])
    for entry in cfg.get("manualGames") or []:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        win_p = str(entry.get("windowsSavePath") or "").strip()
        lin_p = str(entry.get("omarchySavePath") or "").strip()
        if not title or not win_p or not lin_p:
            continue
        raw_id = str(entry.get("id") or f"manual:{safe_game_slug(title)}")
        gid = raw_id if raw_id.startswith("manual:") else f"manual:{safe_game_slug(raw_id)}"
        launch_argv = entry.get("launchArgv")
        launch: dict[str, Any]
        exe_names: list[str] = []
        inferred_prefix: Path | None = None
        if isinstance(launch_argv, list) and launch_argv and all(isinstance(x, str) for x in launch_argv):
            argv_list = list(launch_argv)
            launch = {"kind": "argv", "argv": argv_list, "displayLauncher": "Manual"}
            cmd0 = Path(argv_list[0]).name
            if cmd0 == "win-game-run":
                pfx_name, _, exe_p = _parse_win_game_run_args(argv_list)
                if pfx_name:
                    inferred_prefix = prefixes_root / pfx_name
                if exe_p is not None:
                    exe_names.append(exe_p.name)
            elif cmd0 not in ("true", "false", "sh", "bash", "env", "python", "python3"):
                exe_names.append(cmd0)
            for tok in argv_list[1:]:
                if tok.lower().endswith(".exe"):
                    bn = os.path.basename(tok.replace("\\", "/"))
                    if bn and bn not in exe_names:
                        exe_names.append(bn)
        else:
            launch = {"kind": "none", "displayLauncher": "Manual"}

        w_path = Path(win_p)
        l_path = Path(lin_p)
        if inferred_prefix is None:
            inferred_prefix = _infer_prefix_from_save_path(l_path)
        win_mount = Path(cfg["windows"]["osMount"])
        extra_mounts = [Path(m) for m in cfg["windows"].get("extraMounts") or []]
        w_conf = _confinement_for_path(w_path, win_mount, extra_mounts)
        if l_path.parent.exists():
            l_conf = l_path.parent
        else:
            # Find deepest existing non-root ancestor so ensure_safe_parent_dirs can safely create intermediate dirs
            cand_conf = l_path.parent
            while not cand_conf.exists() and cand_conf != cand_conf.parent:
                cand_conf = cand_conf.parent
            l_conf = cand_conf if str(cand_conf) != "/" else l_path.parent
        shared = is_shared_storage(w_path, l_path)
        overlapping = are_paths_overlapping(w_path, l_path)

        games[gid] = DiscoveredGame(
            game_id=gid,
            title=title,
            sources={"windows": "manual", "omarchy": "manual"},
            installed_on_omarchy=True,
            installed_on_windows=True,
            prefix_path=inferred_prefix,
            prefix_ready=True,
            launch=launch,
            exe_names=exe_names,
            cover_override=str(entry.get("coverPath") or ""),
            discovery_block_code="overlapping_save_paths" if overlapping else "",
            discovery_block_reason=(
                f"Windows save path ({w_path}) and Omarchy save path ({l_path}) are nested inside one another."
                if overlapping
                else ""
            ),
            roots=[
                SaveRootSpec(
                    root_id="manual_0",
                    windows_path=w_path,
                    omarchy_path=l_path,
                    windows_confinement=w_conf,
                    omarchy_confinement=l_conf,
                    is_file=(w_path.is_file() or l_path.is_file()),
                    shared_storage=shared,
                    source="manual",
                )
            ],
        )
    return games


def _is_under(path: Path, root: Path) -> bool:
    norm_p = Path(os.path.normpath(str(path)))
    norm_r = Path(os.path.normpath(str(root)))
    try:
        norm_p.relative_to(norm_r)
        return True
    except ValueError:
        return False


def _load_emulator_rules(paths: RuntimePaths) -> list[dict[str, Any]]:
    emu_file = paths.data_dir / "emulator_paths.json"
    if not emu_file.is_file():
        return []
    try:
        data = json.loads(emu_file.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _parse_cpy_ini(install_dir: Path) -> dict[str, str]:
    cpy_path = resolve_case_insensitive_path(install_dir / "CPY.ini", anchor=install_dir)
    if not cpy_path.is_file():
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(str(cpy_path), encoding="utf-8-sig")
    except (OSError, configparser.Error):
        return {}
    if not parser.has_section("Settings"):
        return {}
    return {k.casefold(): v.strip() for k, v in parser.items("Settings")}


def _probe_emulator_templates(
    game: DiscoveredGame,
    emu_rules: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return list of (rule_id, template) for detected emulators/wrappers on standalone games."""
    found: list[tuple[str, str]] = []
    install_dir = game.windows_install_dir or game.omarchy_install_dir
    game_folder_name = install_dir.name if install_dir is not None else game.title
    appid_str = str(game.steam_app_id) if game.steam_app_id is not None else ""

    cpy_meta = _parse_cpy_ini(install_dir) if (install_dir and install_dir.is_dir()) else {}

    for rule in emu_rules:
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id") or "emu")
        markers = rule.get("markerFiles") or []
        marker_hit = False
        if install_dir and install_dir.is_dir() and markers:
            for marker in markers:
                if resolve_case_insensitive_path(install_dir / marker, anchor=install_dir).exists():
                    marker_hit = True
                    break
        # Allow probing when either a marker file exists OR rule allows passive probing by appid/folder
        if markers and not marker_hit and not rule.get("probeWithoutMarker", False):
            continue

        for raw_tpl in rule.get("templates") or []:
            tpl = str(raw_tpl)
            if "<appid>" in tpl:
                if not appid_str:
                    continue
                tpl = tpl.replace("<appid>", appid_str)
            if "<gameFolder>" in tpl:
                tpl = tpl.replace("<gameFolder>", game_folder_name)
            if "<cpyPlayer>" in tpl:
                player = cpy_meta.get("playername") or "Player"
                tpl = tpl.replace("<cpyPlayer>", player)
            found.append((rule_id, tpl))
    return found


def _path_has_any_content_or_symlink(path: Path) -> bool:
    """True if path is a symlink (including broken!), regular file, or non-empty dir."""
    if path.is_symlink():
        return True
    if path.is_file():
        return True
    if path.is_dir():
        try:
            for _, _, files in os.walk(str(path), followlinks=False):
                if any(
                    not (f.startswith(".savesync.tmp.") or f.startswith(".savesync.displaced."))
                    for f in files
                ):
                    return True
            # Also detect nested symlinks inside an otherwise empty dir
            for root_d, dirs, _ in os.walk(str(path), followlinks=False):
                for d in dirs:
                    if (Path(root_d) / d).is_symlink():
                        return True
        except OSError:
            return True
    return False


def _confinement_for_path(target: Path, default_root: Path, extra_mounts: list[Path]) -> Path:
    for root in [default_root, *extra_mounts]:
        if _is_under(target, root):
            return root
    return target.parent


def resolve_game_roots(
    game: DiscoveredGame,
    manifest_entry: ManifestEntry | None,
    cfg: dict[str, Any],
    paths: RuntimePaths,
    emu_rules: list[dict[str, Any]],
    *,
    tracked_roots_state: dict[str, Any] | None = None,
) -> None:
    """Resolve and attach SaveRootSpec entries for a non-manual discovered game."""
    if game.game_id.startswith("manual:"):
        return

    win_mount = Path(cfg["windows"]["osMount"])
    win_user = str(cfg["windows"]["userName"])
    extra_mounts = [Path(m) for m in cfg["windows"].get("extraMounts") or []]

    # Enrich executable names from Ludusavi launch metadata for running-process detection
    if manifest_entry and manifest_entry.launch:
        for launch_tpl in manifest_entry.launch:
            if isinstance(launch_tpl, str):
                bn = os.path.basename(launch_tpl.replace("\\", "/"))
                if bn.lower().endswith(".exe") and bn not in game.exe_names:
                    game.exe_names.append(bn)

    # Registry-save check
    game.registry_saves = classify_registry_saves(manifest_entry)

    # Steam Cloud check from manifest (combined with local userdata check already set)
    if manifest_entry and manifest_entry.cloud.get("steam") is True and game.sources.get("omarchy") == "steam":
        game.cloud_detected = True
        game.cloud_provider = "steam"

    # Native Linux check for Steam installs
    if game.sources.get("omarchy") == "steam" and not game.prefix_ready:
        has_compat_hint = game.sources.get("_has_compat_hint") == "1"
        if not has_compat_hint and manifest_entry and manifest_entry.launch:
            has_linux_launch = False
            has_win_launch = False
            linux_bins: list[str] = []
            win_bins: list[str] = []
            for launch_tpl, entries in manifest_entry.launch.items():
                tpl_str = str(launch_tpl).replace("\\", "/")
                rel_bin = tpl_str[len("<base>/"):] if tpl_str.startswith("<base>/") else ""
                for clause_wrap in entries or []:
                    for w in (clause_wrap.get("when") if isinstance(clause_wrap, dict) else []) or []:
                        if isinstance(w, dict):
                            if w.get("os") == "linux":
                                has_linux_launch = True
                                if rel_bin:
                                    linux_bins.append(rel_bin)
                            elif w.get("os") == "windows":
                                has_win_launch = True
                                if rel_bin:
                                    win_bins.append(rel_bin)
            if has_linux_launch and not has_win_launch:
                game.native_linux = True
            elif has_linux_launch and game.omarchy_install_dir and game.omarchy_install_dir.is_dir():
                # Dual-OS title: only classify as native Linux if a Linux native binary is actually installed
                # and no Windows launch binary is present (global Steam Play users lack per-app CompatToolMapping).
                linux_present = any((game.omarchy_install_dir / b).is_file() for b in linux_bins)
                win_present = any((game.omarchy_install_dir / b).is_file() for b in win_bins)
                if linux_present and not win_present:
                    game.native_linux = True

    game.sources.pop("_has_compat_hint", None)

    if game.native_linux or game.registry_saves == "unsupported":
        return
    if not game.installed_on_omarchy or not game.prefix_ready or game.prefix_path is None:
        return

    prefix_drive_c = game.prefix_path / "drive_c"
    install_name = (
        game.windows_install_dir.name
        if game.windows_install_dir is not None
        else (game.omarchy_install_dir.name if game.omarchy_install_dir is not None else game.title)
    )
    store_gid = str(game.steam_app_id or game.gog_id or game.epic_app_name or "")

    win_map = build_placeholder_map(
        side="windows",
        win_mount=win_mount,
        win_user=win_user,
        prefix_drive_c=None,
        install_dir=game.windows_install_dir,
        store_root=game.windows_store_root,
        game_dir_name=install_name,
        store_game_id=store_gid,
    )
    linux_map = build_placeholder_map(
        side="omarchy",
        win_mount=win_mount,
        win_user=win_user,
        prefix_drive_c=prefix_drive_c,
        install_dir=game.omarchy_install_dir,
        store_root=game.omarchy_store_root,
        game_dir_name=install_name,
        store_game_id=store_gid,
    )

    candidates: list[ResolvedRootCandidate] = []
    # 1. Ludusavi save templates
    for idx, tpl in enumerate(select_windows_save_templates(manifest_entry)):
        candidates.extend(
            resolve_template_pair(
                tpl,
                win_map,
                linux_map,
                win_mount,
                prefix_drive_c,
                root_prefix=f"ludusavi_{idx}",
                source="ludusavi",
            )
        )

    # 2. Emulator companion templates (for standalone / win-game-run games)
    if game.sources.get("omarchy") == "win-game-run":
        for idx, (rule_id, tpl) in enumerate(_probe_emulator_templates(game, emu_rules)):
            candidates.extend(
                resolve_template_pair(
                    tpl,
                    win_map,
                    linux_map,
                    win_mount,
                    prefix_drive_c,
                    root_prefix=f"emu_{rule_id}_{idx}",
                    source=f"emulator:{rule_id}",
                )
            )

    # Collect previously tracked roots from state.json that still have baseline files
    tracked_pairs: dict[tuple[str, str], dict[str, Any]] = {}
    if isinstance(tracked_roots_state, dict):
        for rinfo in tracked_roots_state.values():
            if not isinstance(rinfo, dict) or not (rinfo.get("files") or {}):
                continue
            wp_str = str(rinfo.get("windowsPath") or "")
            lp_str = str(rinfo.get("omarchyPath") or "")
            if wp_str and lp_str:
                pair_key = (
                    os.path.normpath(wp_str).casefold(),
                    os.path.normpath(lp_str).casefold(),
                )
                tracked_pairs[pair_key] = rinfo

    # Deduplicate identical (windows_path, omarchy_path) pairs (case-insensitively normalized)
    deduped: list[ResolvedRootCandidate] = []
    seen_pairs: set[tuple[str, str]] = set()
    for cand in candidates:
        key = (
            os.path.normpath(str(cand.windows_path)).casefold(),
            os.path.normpath(str(cand.omarchy_path)).casefold(),
        )
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        deduped.append(cand)

    # Reconstruct any previously-synced single-file/glob root whose file disappeared on BOTH OSes
    # so C14 (both_deleted) prunes state.json cleanly rather than leaving orphaned baseline entries.
    allowed_win_roots = [win_mount, *extra_mounts]
    allowed_lin_roots = [
        prefix_drive_c,
        *([game.omarchy_store_root] if game.omarchy_store_root else []),
        *extra_mounts,
    ]
    for pair_key, rinfo in sorted(tracked_pairs.items()):
        if pair_key in seen_pairs:
            continue
        wp = Path(str(rinfo["windowsPath"]))
        lp = Path(str(rinfo["omarchyPath"]))
        if not any(_is_under(wp, ar) for ar in allowed_win_roots):
            continue
        if not any(_is_under(lp, ar) for ar in allowed_lin_roots):
            continue
        files_dict = rinfo.get("files") or {}
        inferred_is_file = bool(rinfo.get("isFile")) or (
            len(files_dict) == 1 and next(iter(files_dict.keys())) == wp.name == lp.name
        )
        seen_pairs.add(pair_key)
        deduped.append(
            ResolvedRootCandidate(
                root_id="state_tracked",
                windows_path=wp,
                omarchy_path=lp,
                is_file=inferred_is_file,
                source="ludusavi",
            )
        )

    # Disambiguation: keep any root with files/symlinks OR a tracked state.json baseline (SYNC_SPEC.md §2.6).
    populated = [
        c
        for c in deduped
        if c.blocked_code
        or _path_has_any_content_or_symlink(c.windows_path)
        or _path_has_any_content_or_symlink(c.omarchy_path)
        or (
            os.path.normpath(str(c.windows_path)).casefold(),
            os.path.normpath(str(c.omarchy_path)).casefold(),
        )
        in tracked_pairs
    ]
    if populated:
        chosen = populated
    else:
        has_ludusavi = any(c.source == "ludusavi" for c in deduped)
        chosen = [
            c
            for c in deduped
            if not (has_ludusavi and c.source == "emulator:cpy")
        ]

    roots: list[SaveRootSpec] = []
    for cand in chosen:
        if cand.blocked_code:
            game.discovery_block_code = cand.blocked_code
            game.discovery_block_reason = cand.blocked_reason
            continue
        if are_paths_overlapping(cand.windows_path, cand.omarchy_path):
            game.discovery_block_code = "overlapping_save_paths"
            game.discovery_block_reason = (
                f"Windows save path ({cand.windows_path}) and Omarchy save path ({cand.omarchy_path}) "
                "are nested inside one another."
            )
            continue
        shared = is_shared_storage(cand.windows_path, cand.omarchy_path)
        w_conf = _confinement_for_path(cand.windows_path, win_mount, extra_mounts)
        l_conf = _confinement_for_path(
            cand.omarchy_path,
            prefix_drive_c,
            [game.omarchy_store_root] if game.omarchy_store_root else extra_mounts,
        )
        roots.append(
            SaveRootSpec(
                root_id=compute_stable_root_id(cand.windows_path, cand.omarchy_path),
                windows_path=cand.windows_path,
                omarchy_path=cand.omarchy_path,
                windows_confinement=w_conf,
                omarchy_confinement=l_conf,
                is_file=cand.is_file,
                shared_storage=shared,
                source=cand.source,
            )
        )
    game.roots = roots


def discover_all_games(
    cfg: dict[str, Any],
    paths: RuntimePaths,
    manifest_index: ManifestIndex,
    *,
    known_state_games: dict[str, Any] | None = None,
) -> list[DiscoveredGame]:
    """Run all source scanners, enrich with Ludusavi & emulator templates, and return sorted games."""
    win_mount = Path(cfg["windows"]["osMount"])
    extra_mounts = [Path(m) for m in cfg["windows"].get("extraMounts") or []]
    emu_rules = _load_emulator_rules(paths)

    all_games: dict[str, DiscoveredGame] = {}
    all_games.update(_discover_steam_games(cfg, win_mount, extra_mounts))
    all_games.update(_discover_heroic_games(cfg))
    _discover_windows_epic_gog(win_mount, extra_mounts, all_games)
    all_games.update(_discover_win_game_run_desktops(cfg))
    all_games.update(_discover_manual_games(cfg))

    result = sorted(all_games.values(), key=lambda g: (g.title.casefold(), g.game_id))
    for game in result:
        install_dir_name = (
            game.windows_install_dir.name
            if game.windows_install_dir is not None
            else (game.omarchy_install_dir.name if game.omarchy_install_dir is not None else None)
        )
        entry = manifest_index.lookup(
            steam_id=game.steam_app_id,
            gog_id=game.gog_id,
            install_dir_name=install_dir_name,
            title=game.title,
        )
        g_state = (known_state_games or {}).get(game.game_id)
        tracked_roots = g_state.get("roots") if isinstance(g_state, dict) else None
        resolve_game_roots(
            game,
            entry,
            cfg,
            paths,
            emu_rules,
            tracked_roots_state=tracked_roots,
        )
    return result
