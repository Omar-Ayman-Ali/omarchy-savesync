"""SaveSync command-line interface and JSON envelope emitter."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import EXIT_IO_ERROR, EXIT_OK, EXIT_UNSUPPORTED, EXIT_USAGE, SCHEMA_VERSION, SaveSyncError, __version__
from .config import load_config, resolve_paths, safe_game_slug, save_config
from .discovery import discover_all_games
from .engine import SyncEngine
from .launcher import launch_game
from .manifest import ManifestIndex
from .mounts import (
    NTFS_FS_TYPES,
    are_paths_overlapping,
    detect_windows_profiles,
    parse_mountinfo,
    query_lsblk_devices,
    resolve_effective_windows_config,
)
from .watcher import WatchDaemon


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return
    cmd = payload.get("command", "")
    if not payload.get("ok", True):
        sys.stderr.write(f"savesync [{payload.get('errorCode', 'error')}]: {payload.get('message', '')}\n")
        return
    if cmd in ("scan", "status"):
        drive = payload.get("drive", {})
        sys.stdout.write(f"Windows drive: {drive.get('state')} ({drive.get('reasonText')})\n")
        for g in payload.get("games", []):
            sys.stdout.write(f"  - {g['id']}: {g['title']} [{g['statusLabel']}]\n")
    elif cmd == "sync":
        mode = "DRY-RUN " if payload.get("dryRun") else ""
        for r in payload.get("results", []):
            sys.stdout.write(
                f"  - {mode}{r['gameId']}: {r['outcome']} ({r.get('direction', 'none')}, {len(r.get('operations', []))} ops)\n"
            )
    elif cmd == "setup":
        sys.stdout.write(f"Windows OS mount: {payload.get('osMount')}\n")
        sys.stdout.write(f"Windows OS UUID:  {payload.get('osUuid') or '(not detected)'}\n")
        sys.stdout.write(f"Windows profile:  {payload.get('userName') or '(not selected)'}\n")
        profiles = payload.get("detectedProfiles") or []
        if profiles:
            sys.stdout.write(f"Detected profiles: {', '.join(profiles)}\n")
        extra = payload.get("extraMounts") or []
        if extra:
            sys.stdout.write(f"Extra NTFS mounts: {', '.join(extra)}\n")
        if payload.get("fstabSnippet"):
            sys.stdout.write("\nSuggested /etc/fstab entry (no force, no remove_hiberfile):\n")
            sys.stdout.write(payload["fstabSnippet"] + "\n")
        if payload.get("written"):
            sys.stdout.write(f"\nWrote 0600 configuration to {payload.get('configPath')}\n")
        else:
            sys.stdout.write("\nRe-run with `savesync setup --write` to save config.json.\n")
    else:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="savesync",
        description="Omarchy + Windows dual-boot game save sync CLI",
    )
    parser.add_argument("--version", action="version", version=f"savesync {__version__}")
    parser.add_argument("--config", help="Override config.json path")
    parser.add_argument("--state-dir", help="Override state directory")
    parser.add_argument("--cache-dir", help="Override cache directory")
    parser.add_argument("--allow-test-fs", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")

    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Discover games and refresh UI snapshot")
    p_scan.add_argument("--refresh-manifest", action="store_true", help="Check GitHub for Ludusavi manifest updates")
    p_scan.add_argument("--fetch-covers", action="store_true", help="Fetch missing covers via SteamGridDB if API key is set")
    p_scan.add_argument("--json", dest="sub_json", action="store_true")

    p_status = sub.add_parser("status", help="Inspect drive health and live 3-way hash sync status")
    p_status.add_argument("game_id", nargs="?", help="Optional single game id")
    p_status.add_argument("--json", dest="sub_json", action="store_true")

    p_sync = sub.add_parser("sync", help="Sync one game or all eligible games")
    p_sync.add_argument("game_id", nargs="?", help="Optional single game id")
    p_sync.add_argument("--dry-run", action="store_true", help="Plan operations without writing anything")
    p_sync.add_argument("--auto", action="store_true", help="Background mode: skip conflicts/cloud/running games cleanly")
    p_sync.add_argument("--trigger", choices=("manual", "login", "game-exit", "shutdown"), default="manual")
    p_sync.add_argument("--timeout", type=float, default=None, help="Soft time budget in seconds (for shutdown)")
    p_sync.add_argument("--json", dest="sub_json", action="store_true")

    p_resolve = sub.add_parser("resolve", help="Resolve a save conflict or pending deletion")
    p_resolve.add_argument("game_id", help="Game id to resolve")
    p_resolve.add_argument("--choose", required=True, choices=("windows", "omarchy"))
    p_resolve.add_argument("--dry-run", action="store_true")
    p_resolve.add_argument("--json", dest="sub_json", action="store_true")

    p_restore = sub.add_parser("restore", help="List or restore a verified backup for a game")
    p_restore.add_argument("game_id", help="Game id to restore")
    p_restore.add_argument("--backup", dest="backup_id", default=None, help="Backup ID (defaults to newest)")
    p_restore.add_argument("--target", choices=("omarchy", "windows", "both"), default="omarchy")
    p_restore.add_argument("--list", dest="list_only", action="store_true", help="List available backups")
    p_restore.add_argument("--dry-run", action="store_true")
    p_restore.add_argument("--json", dest="sub_json", action="store_true")

    p_play = sub.add_parser("play", help="Launch a game on Omarchy and notify the watcher")
    p_play.add_argument("game_id", help="Game id to launch")
    p_play.add_argument("--dry-run", action="store_true")
    p_play.add_argument("--json", dest="sub_json", action="store_true")

    p_cfg_game = sub.add_parser("config-game", help="Toggle per-game cloud sync override, auto-sync, or artwork")
    p_cfg_game.add_argument("game_id", help="Game id")
    p_cfg_game.add_argument("--cloud-sync", choices=("on", "off"), default=None)
    p_cfg_game.add_argument("--auto-sync", choices=("on", "off"), default=None)
    p_cfg_game.add_argument("--cover", default=None, help="Override cover image file path (empty to clear)")
    p_cfg_game.add_argument("--icon", default=None, help="Override icon image file path (empty to clear)")
    p_cfg_game.add_argument("--json", dest="sub_json", action="store_true")

    p_manual = sub.add_parser("manual", help="Manage manually added games")
    man_sub = p_manual.add_subparsers(dest="manual_action", required=True)
    p_m_add = man_sub.add_parser("add", help="Add a manual game with both save folders")
    p_m_add.add_argument("--title", required=True)
    p_m_add.add_argument("--win-path", required=True)
    p_m_add.add_argument("--linux-path", required=True)
    p_m_add.add_argument("--id", dest="manual_id", default=None)
    p_m_add.add_argument("--launch-argv", default=None, help="Optional JSON array of launch arguments")
    p_m_add.add_argument("--cover", default="", help="Optional cover image file path")
    p_m_add.add_argument("--json", dest="sub_json", action="store_true")

    p_m_rm = man_sub.add_parser("remove", help="Remove a manual game entry (leaves saves untouched)")
    p_m_rm.add_argument("game_id")
    p_m_rm.add_argument("--json", dest="sub_json", action="store_true")

    p_setup = sub.add_parser("setup", help="Inspect Windows NTFS drives/profiles, print fstab snippet, optionally write config.json")
    p_setup.add_argument("--write", action="store_true", help="Write detected/specified settings to 0600 config.json")
    p_setup.add_argument("--win-mount", dest="win_mount", default=None, help="Override Windows OS mount point")
    p_setup.add_argument("--win-user", dest="win_user", default=None, help="Override Windows user profile name")
    p_setup.add_argument("--win-uuid", dest="win_uuid", default=None, help="Override Windows OS partition UUID")
    p_setup.add_argument("--json", dest="sub_json", action="store_true")

    sub.add_parser("watch-daemon", help="Run zero-polling game-exit & pre-shutdown watcher daemon")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    as_json = bool(getattr(args, "json", False) or getattr(args, "sub_json", False))
    paths = resolve_paths(
        config_path=args.config,
        state_dir=args.state_dir,
        cache_dir=args.cache_dir,
    )

    try:
        if args.command == "watch-daemon":
            daemon = WatchDaemon(paths, allow_test_fs=bool(args.allow_test_fs))
            return daemon.run()

        cfg = load_config(paths)
        engine = SyncEngine(cfg, paths, allow_test_fs=bool(args.allow_test_fs))

        if args.command == "scan":
            payload = engine.scan(
                refresh_manifest=bool(args.refresh_manifest),
                fetch_covers=bool(args.fetch_covers),
            )
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "status":
            payload = engine.status(game_id=args.game_id)
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "sync":
            payload = engine.sync(
                game_id=args.game_id,
                dry_run=bool(args.dry_run),
                auto=bool(args.auto),
                trigger=str(args.trigger),
                timeout_sec=args.timeout,
            )
            _emit(payload, as_json)
            return EXIT_OK if payload.get("ok") else EXIT_IO_ERROR

        if args.command == "setup":
            probe_cfg = dict(cfg)
            probe_win = dict(cfg.get("windows") or {})
            if args.win_mount is not None:
                probe_win["osMount"] = str(args.win_mount)
            if args.win_uuid is not None:
                probe_win["osUuid"] = str(args.win_uuid)
            if args.win_user is not None:
                probe_win["userName"] = str(args.win_user)
            probe_cfg["windows"] = probe_win
            eff = resolve_effective_windows_config(probe_cfg, allow_test_fs=bool(args.allow_test_fs))
            eff_win = eff["windows"]
            os_mount = str(eff_win.get("osMount") or "/mnt/win-os")
            mount_path = Path(os_mount)
            detected_profiles = detect_windows_profiles(mount_path) if mount_path.is_dir() else []
            user_name = str(eff_win.get("userName") or "")
            if not user_name and len(detected_profiles) == 1:
                user_name = detected_profiles[0]
            os_uuid = str(eff_win.get("osUuid") or "")
            ntfs_devices = [
                {
                    "path": str(d.get("path") or f"/dev/{d.get('name', '')}"),
                    "uuid": str(d.get("uuid") or ""),
                    "label": str(d.get("label") or ""),
                    "fstype": str(d.get("fstype") or ""),
                    "mountpoint": str(d.get("mountpoint") or ""),
                }
                for d in query_lsblk_devices()
                if str(d.get("fstype") or "").casefold() in ("ntfs", "ntfs3", "bitlocker")
            ]
            if not os_uuid:
                # Match mountpoint or Windows OS label if mounted or visible in lsblk
                for d in ntfs_devices:
                    if d["mountpoint"] == os_mount and d["uuid"]:
                        os_uuid = d["uuid"]
                        break
            extra_mounts = list(eff_win.get("extraMounts") or [])
            if not extra_mounts and not args.allow_test_fs:
                norm_os = os.path.normpath(os_mount)
                extra_mounts = [
                    os.path.normpath(e.mount_point)
                    for e in parse_mountinfo()
                    if e.fs_type in NTFS_FS_TYPES and os.path.normpath(e.mount_point) != norm_os
                ]

            uid_val = os.getuid()
            gid_val = os.getgid()
            uuid_tok = os_uuid or "<YOUR-WINDOWS-UUID>"
            fstab_snippet = (
                f"# Windows OS (C: user profile saves for SaveSync; auto-unmounts after 60s idle)\n"
                f"UUID={uuid_tok}  {os_mount}  ntfs3  "
                f"rw,nosuid,nodev,relatime,uid={uid_val},gid={gid_val},iocharset=utf8,nofail,"
                f"x-systemd.automount,x-systemd.device-timeout=5s,x-systemd.idle-timeout=60s  0 0"
            )

            written = False
            if args.write:
                cfg.setdefault("windows", {})
                cfg["windows"]["osMount"] = os_mount
                cfg["windows"]["osUuid"] = os_uuid
                cfg["windows"]["userName"] = user_name
                cfg["windows"]["extraMounts"] = extra_mounts
                save_config(paths, cfg)
                written = True

            payload = {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "setup",
                "osMount": os_mount,
                "osUuid": os_uuid,
                "userName": user_name,
                "detectedProfiles": detected_profiles,
                "extraMounts": extra_mounts,
                "ntfsDevices": ntfs_devices,
                "fstabSnippet": fstab_snippet,
                "configPath": str(paths.config_file),
                "written": written,
            }
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "resolve":
            payload = engine.resolve(
                game_id=args.game_id,
                choose=args.choose,
                dry_run=bool(args.dry_run),
            )
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "restore":
            payload = engine.restore(
                game_id=args.game_id,
                backup_id=args.backup_id,
                target=args.target,
                list_only=bool(args.list_only),
                dry_run=bool(args.dry_run),
            )
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "play":
            eff_cfg = resolve_effective_windows_config(cfg, allow_test_fs=bool(args.allow_test_fs))
            games = discover_all_games(eff_cfg, paths, ManifestIndex(paths))
            target_game = next((g for g in games if g.game_id == args.game_id), None)
            if target_game is None:
                raise SaveSyncError(EXIT_UNSUPPORTED, "game_not_found", f"Unknown game id: {args.game_id}")
            result = launch_game(target_game, paths, dry_run=bool(args.dry_run))
            payload = {"schemaVersion": SCHEMA_VERSION, "ok": True, "command": "play", **result}
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "config-game":
            overrides = cfg.setdefault("gameOverrides", {}).setdefault(args.game_id, {})
            if args.cloud_sync is not None:
                overrides["cloudSyncEnabled"] = args.cloud_sync == "on"
            if args.auto_sync is not None:
                overrides["autoSync"] = args.auto_sync == "on"
            if args.cover is not None:
                if args.cover.strip():
                    overrides["coverPath"] = args.cover.strip()
                else:
                    overrides.pop("coverPath", None)
            if args.icon is not None:
                if args.icon.strip():
                    overrides["iconPath"] = args.icon.strip()
                else:
                    overrides.pop("iconPath", None)
            save_config(paths, cfg)
            status_payload = SyncEngine(cfg, paths, allow_test_fs=bool(args.allow_test_fs)).status()
            payload = {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "config-game",
                "gameId": args.game_id,
                "overrides": overrides,
                "summary": status_payload["summary"],
            }
            _emit(payload, as_json)
            return EXIT_OK

        if args.command == "manual":
            manuals = cfg.setdefault("manualGames", [])
            if args.manual_action == "add":
                raw_win = str(args.win_path).strip()
                raw_lin = str(args.linux_path).strip()
                win_p = Path(raw_win)
                lin_p = Path(raw_lin)
                if not win_p.is_absolute() or not lin_p.is_absolute():
                    raise SaveSyncError(
                        EXIT_USAGE,
                        "invalid_manual_path",
                        "Both --win-path and --linux-path must be absolute paths.",
                    )
                if ".." in win_p.parts or ".." in lin_p.parts:
                    raise SaveSyncError(
                        EXIT_USAGE,
                        "invalid_manual_path",
                        "Save paths cannot contain '..' traversal segments.",
                    )
                if str(win_p) == "/" or str(lin_p) == "/":
                    raise SaveSyncError(
                        EXIT_USAGE,
                        "invalid_manual_path",
                        "Save paths cannot point to filesystem root '/'.",
                    )
                if are_paths_overlapping(win_p, lin_p):
                    raise SaveSyncError(
                        EXIT_USAGE,
                        "overlapping_save_paths",
                        "Windows and Omarchy save paths cannot be nested inside one another.",
                    )
                gid = args.manual_id or f"manual:{safe_game_slug(args.title)}"
                if not gid.startswith("manual:"):
                    gid = f"manual:{safe_game_slug(gid)}"
                launch_argv: list[str] = []
                if args.launch_argv:
                    try:
                        parsed_argv = json.loads(args.launch_argv)
                    except json.JSONDecodeError as exc:
                        raise SaveSyncError(EXIT_USAGE, "invalid_launch_argv", f"--launch-argv must be valid JSON array: {exc}") from exc
                    if not isinstance(parsed_argv, list) or not all(isinstance(x, str) for x in parsed_argv):
                        raise SaveSyncError(EXIT_USAGE, "invalid_launch_argv", "--launch-argv must be a JSON array of strings.")
                    launch_argv = parsed_argv
                entry = {
                    "id": gid,
                    "title": args.title,
                    "windowsSavePath": str(win_p),
                    "omarchySavePath": str(lin_p),
                    "launchArgv": launch_argv,
                    "coverPath": args.cover,
                }
                manuals[:] = [m for m in manuals if m.get("id") != gid]
                manuals.append(entry)
                save_config(paths, cfg)
                SyncEngine(cfg, paths, allow_test_fs=bool(args.allow_test_fs)).status()
                payload = {"schemaVersion": SCHEMA_VERSION, "ok": True, "command": "manual", "action": "add", "game": entry}
                _emit(payload, as_json)
                return EXIT_OK

            if args.manual_action == "remove":
                before = len(manuals)
                manuals[:] = [m for m in manuals if m.get("id") != args.game_id]
                if len(manuals) == before:
                    raise SaveSyncError(EXIT_UNSUPPORTED, "game_not_found", f"Manual game not found: {args.game_id}")
                save_config(paths, cfg)
                SyncEngine(cfg, paths, allow_test_fs=bool(args.allow_test_fs)).status()
                payload = {"schemaVersion": SCHEMA_VERSION, "ok": True, "command": "manual", "action": "remove", "gameId": args.game_id}
                _emit(payload, as_json)
                return EXIT_OK

        raise SaveSyncError(EXIT_USAGE, "unknown_command", f"Unsupported command: {args.command}")

    except SaveSyncError as exc:
        err_payload = {
            "schemaVersion": SCHEMA_VERSION,
            "ok": False,
            "command": getattr(args, "command", ""),
            "exitCode": exc.exit_code,
            "errorCode": exc.error_code,
            "message": exc.message,
        }
        if exc.details:
            err_payload["details"] = exc.details
        _emit(err_payload, as_json)
        return exc.exit_code
