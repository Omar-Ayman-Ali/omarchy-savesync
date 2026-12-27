"""Core 3-way hash sync engine, conflict resolution, backup restoration, and snapshot emitter."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import errno
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    EXIT_CONFLICT,
    EXIT_DRIVE_BLOCKED,
    EXIT_IO_ERROR,
    EXIT_RUNNING,
    EXIT_UNSUPPORTED,
    SCHEMA_VERSION,
    SaveSyncError,
)
from .artwork import resolve_cover_art, resolve_game_icon
from .atomic import (
    FaultHook,
    RollbackJournal,
    WriteReceipt,
    atomic_copy_file,
    atomic_delete_file,
    cleanup_stale_temps,
    is_internal_file,
    probe_noreplace_support,
    sha256_file,
)
from .backups import (
    DEFAULT_KEEP_BACKUPS,
    backups_have_identical_files,
    create_verified_backup,
    list_backups,
    prune_backups,
    verify_backup_integrity,
)
from .config import (
    RuntimePaths,
    acquire_sync_lock,
    get_logger,
    read_file_bounded,
    safe_game_slug,
    utc_now_iso,
    utc_stamp_micros,
    write_json_atomic,
)
from .discovery import DiscoveredGame, SaveRootSpec, discover_all_games
from .manifest import ManifestIndex, resolve_case_insensitive_path
from .mounts import (
    DriveStatus,
    are_paths_overlapping,
    check_save_root_safety,
    check_secondary_windows_mount,
    check_windows_drive,
    resolve_effective_windows_config,
    validate_windows_filenames,
)
from .running import is_game_running

MAX_STATE_BYTES = 16 * 1024 * 1024  # 16 MiB cap for state.json
_NOTIF_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+")


def _sanitize_notification_text(raw: str, max_len: int = 180) -> str:
    cleaned = _NOTIF_CONTROL_RE.sub(" ", str(raw or ""))
    cleaned = cleaned.replace("<", "(").replace(">", ")").replace("&", "+")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 1)] + "…"
    return cleaned


def _send_auto_notification(summary: str, body: str) -> bool:
    """Send a best-effort plain-text notification via pinned /usr/bin/omarchy-notification-send."""
    notif_bin = "/usr/bin/omarchy-notification-send"
    if not os.access(notif_bin, os.X_OK):
        notif_bin = shutil.which("omarchy-notification-send") or ""
    if not notif_bin:
        return False
    safe_summary = _sanitize_notification_text(summary, 80)
    safe_body = _sanitize_notification_text(body, 200)
    try:
        proc = subprocess.run(
            [notif_bin, "--", safe_summary, safe_body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
            shell=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _has_reboot_to_windows(cfg: dict[str, Any]) -> bool:
    custom = str((cfg.get("automation") or {}).get("rebootWindowsCmd") or "").strip()
    cand = Path(custom) if custom else (Path.home() / ".local" / "bin" / "reboot-to-windows")
    try:
        return cand.is_file() and os.access(str(cand), os.X_OK)
    except OSError:
        return False


@dataclass
class FileMeta:
    rel_path: str
    abs_path: Path
    sha256: str
    size: int
    mtime_iso: str
    mtime_ns: int


@dataclass
class FileDiff:
    root_id: str
    rel_path: str
    case_code: str  # C1..C15
    classification: str
    baseline: str | None
    windows: FileMeta | None
    omarchy: FileMeta | None


@dataclass
class GameEvaluation:
    game: DiscoveredGame
    status: str
    status_label: str
    sync_direction: str  # "none" | "windows_to_omarchy" | "omarchy_to_windows"
    can_sync: bool
    sync_disabled_reason: str
    can_play: bool
    play_disabled_reason: str
    running: bool
    cloud_override_enabled: bool
    auto_sync_enabled: bool
    diffs: list[FileDiff] = field(default_factory=list)
    baseline_needs_commit: bool = False
    conflict: dict[str, Any] | None = None
    windows_files_by_root: dict[str, dict[str, FileMeta]] = field(default_factory=dict)
    omarchy_files_by_root: dict[str, dict[str, FileMeta]] = field(default_factory=dict)
    cover: dict[str, str] = field(default_factory=lambda: {"kind": "generated", "path": ""})
    icon: dict[str, str] = field(default_factory=lambda: {"kind": "none", "path": ""})
    backup_count: int = 0
    last_synced_at: str | None = None
    block_error_code: str = ""


def _iso_from_mtime_ns(mtime_ns: int) -> str:
    return dt.datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def load_state(paths: RuntimePaths, *, quarantine_corrupt: bool = True) -> tuple[dict[str, Any], bool]:
    """Load state.json safely; quarantine corrupt files rather than guessing (Failure Mode F12)."""
    default_state: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "updatedAt": None,
        "lastAutoSyncAt": None,
        "lastAutoSyncResult": None,
        "games": {},
    }
    if not paths.state_file.exists():
        return default_state, False
    try:
        raw_bytes = read_file_bounded(paths.state_file, MAX_STATE_BYTES)
        raw = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("games"), dict):
            raise ValueError("Invalid state.json structure")
        merged = copy.deepcopy(default_state)
        merged.update(raw)
        return merged, False
    except Exception:
        if quarantine_corrupt:
            quarantine = paths.state_dir / f"state.json.corrupt.{utc_stamp_micros()}"
            with contextlib.suppress(OSError):
                os.replace(str(paths.state_file), str(quarantine))
        return default_state, True


def save_state(paths: RuntimePaths, state: dict[str, Any]) -> None:
    state["schemaVersion"] = SCHEMA_VERSION
    state["updatedAt"] = utc_now_iso()
    write_json_atomic(paths.state_file, state, mode=0o600)


def _scan_side_files(root_path: Path, is_file: bool, *, clean_temps: bool = False) -> dict[str, FileMeta]:
    """Hash all regular files under root_path (excluding .savesync.tmp.*), never following symlinks."""
    if clean_temps:
        cleanup_stale_temps(root_path, is_file=is_file)
    try:
        root_st = os.lstat(str(root_path))
    except FileNotFoundError:
        return {}
    if stat.S_ISLNK(root_st.st_mode):
        return {}
    out: dict[str, FileMeta] = {}
    if is_file:
        if stat.S_ISREG(root_st.st_mode):
            rel = root_path.name
            out[rel] = FileMeta(
                rel_path=rel,
                abs_path=root_path,
                sha256=sha256_file(root_path),
                size=root_st.st_size,
                mtime_iso=_iso_from_mtime_ns(root_st.st_mtime_ns),
                mtime_ns=root_st.st_mtime_ns,
            )
        return out

    for cur_dir, dirs, files in os.walk(str(root_path), followlinks=False):
        dirs.sort()
        files.sort()
        cur_p = Path(cur_dir)
        for fname in files:
            if is_internal_file(fname):
                continue
            full = cur_p / fname
            st = os.lstat(str(full))
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = full.relative_to(root_path).as_posix()
            out[rel] = FileMeta(
                rel_path=rel,
                abs_path=full,
                sha256=sha256_file(full),
                size=st.st_size,
                mtime_iso=_iso_from_mtime_ns(st.st_mtime_ns),
                mtime_ns=st.st_mtime_ns,
            )
    return out


def classify_file_3way(
    baseline: str | None,
    win_hash: str | None,
    lin_hash: str | None,
) -> tuple[str, str]:
    """Exact 15-case 3-way hash truth table (SYNC_SPEC.md §5.2)."""
    if baseline is not None:
        if win_hash is not None and lin_hash is not None:
            if win_hash == baseline and lin_hash == baseline:
                return ("C1", "unchanged")
            if win_hash != baseline and lin_hash == baseline:
                return ("C2", "win_modified")
            if win_hash == baseline and lin_hash != baseline:
                return ("C3", "linux_modified")
            if win_hash == lin_hash:
                return ("C4", "converged")
            return ("C5", "conflict_both_modified")
        if win_hash is None and lin_hash is not None:
            if lin_hash == baseline:
                return ("C10", "win_deleted_only")
            return ("C12", "conflict_win_deleted_linux_modified")
        if win_hash is not None and lin_hash is None:
            if win_hash == baseline:
                return ("C11", "linux_deleted_only")
            return ("C13", "conflict_linux_deleted_win_modified")
        return ("C14", "both_deleted")

    # baseline is None
    if win_hash is not None and lin_hash is None:
        return ("C6", "win_added")
    if win_hash is None and lin_hash is not None:
        return ("C7", "linux_added")
    if win_hash is not None and lin_hash is not None:
        if win_hash == lin_hash:
            return ("C8", "initial_identical")
        return ("C9", "conflict_initial_divergent")
    return ("C15", "absent")


def _build_conflict_payload(
    kind: str,
    reason_text: str,
    diffs: list[FileDiff],
    win_files_by_root: dict[str, dict[str, FileMeta]],
    lin_files_by_root: dict[str, dict[str, FileMeta]],
) -> dict[str, Any]:
    def _side_summary(side: str, files_by_root: dict[str, dict[str, FileMeta]]) -> dict[str, Any]:
        all_files = [fm for fmap in files_by_root.values() for fm in fmap.values()]
        total_bytes = sum(f.size for f in all_files)
        latest_mtime = max((f.mtime_iso for f in all_files), default=None)
        changed: list[dict[str, Any]] = []
        for d in diffs:
            if d.case_code in ("C1", "C4", "C8", "C14", "C15"):
                continue
            fm = d.windows if side == "windows" else d.omarchy
            if fm is None:
                changed.append(
                    {
                        "rootId": d.root_id,
                        "relPath": d.rel_path,
                        "state": "deleted",
                        "bytes": 0,
                        "mtime": None,
                        "sha256": None,
                    }
                )
            else:
                changed.append(
                    {
                        "rootId": d.root_id,
                        "relPath": d.rel_path,
                        "state": d.classification,
                        "bytes": fm.size,
                        "mtime": fm.mtime_iso,
                        "sha256": fm.sha256,
                    }
                )
        return {
            "fileCount": len(all_files),
            "totalBytes": total_bytes,
            "latestMtime": latest_mtime,
            "changedFiles": changed,
        }

    return {
        "kind": kind,
        "reasonText": reason_text,
        "windows": _side_summary("windows", win_files_by_root),
        "omarchy": _side_summary("omarchy", lin_files_by_root),
    }


def _path_is_under(path: Path, root: Path) -> bool:
    norm_p = Path(os.path.normpath(str(path)))
    norm_r = Path(os.path.normpath(str(root)))
    try:
        norm_p.relative_to(norm_r)
        return True
    except ValueError:
        return False


def _check_game_windows_mounts(
    active_roots: list[SaveRootSpec],
    cfg: dict[str, Any],
    drive: DriveStatus,
    *,
    allow_test_fs: bool = False,
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    statvfs_fn: Any = None,
) -> tuple[bool, bool, str, str]:
    """Verify readability & writability of every Windows mount touched by `active_roots`.

    Returns `(readable, writable, block_code, block_reason)`.
    """
    win_os_mount = Path(cfg["windows"]["osMount"])
    extra_mounts = [Path(m) for m in cfg["windows"].get("extraMounts") or []]

    touches_win_os = any(_path_is_under(r.windows_path, win_os_mount) for r in active_roots)
    touched_extras: list[Path] = []
    for r in active_roots:
        if _path_is_under(r.windows_path, win_os_mount):
            continue
        for em in extra_mounts:
            if _path_is_under(r.windows_path, em) and em not in touched_extras:
                touched_extras.append(em)

    # Windows Fast Startup / hibernation freezes NTFS metadata across all internal Windows volumes.
    if (touches_win_os or touched_extras) and drive.state == "windows_hibernated":
        return (False, False, drive.reason_code, drive.reason_text)

    all_writable = True
    ro_code = ""
    ro_text = ""

    if touches_win_os:
        if drive.state in (
            "unmounted",
            "volume_dirty",
            "bitlocker_locked",
            "windows_hibernated",
            "profile_missing",
            "profile_ambiguous",
        ):
            return (False, False, drive.reason_code, drive.reason_text)
        if not drive.writable:
            all_writable = False
            ro_code = drive.reason_code
            ro_text = drive.reason_text

    for em in touched_extras:
        avail, writable, code, text = check_secondary_windows_mount(
            em,
            allow_test_fs=allow_test_fs,
            mountinfo_path=mountinfo_path,
            statvfs_fn=statvfs_fn,
        )
        if not avail:
            return (False, False, code, text)
        if not writable and all_writable:
            all_writable = False
            ro_code = code
            ro_text = text

    return (True, all_writable, ro_code, ro_text)


def _find_root_baseline_files(roots_state: dict[str, Any], root: SaveRootSpec) -> dict[str, Any]:
    """Match baseline files for `root` by root_id with path-pair verification (plus legacy save_0 fallback)."""
    norm_w = os.path.normpath(str(root.windows_path)).casefold()
    norm_l = os.path.normpath(str(root.omarchy_path)).casefold()

    direct = roots_state.get(root.root_id)
    if isinstance(direct, dict):
        dw = str(direct.get("windowsPath") or "")
        dl = str(direct.get("omarchyPath") or "")
        if (not dw and not dl) or (
            os.path.normpath(dw).casefold() == norm_w and os.path.normpath(dl).casefold() == norm_l
        ):
            files = direct.get("files")
            return files if isinstance(files, dict) else {}

    for entry in roots_state.values():
        if not isinstance(entry, dict):
            continue
        dw = str(entry.get("windowsPath") or "")
        dl = str(entry.get("omarchyPath") or "")
        if dw and dl and os.path.normpath(dw).casefold() == norm_w and os.path.normpath(dl).casefold() == norm_l:
            files = entry.get("files")
            return files if isinstance(files, dict) else {}
    return {}


def evaluate_game(
    game: DiscoveredGame,
    cfg: dict[str, Any],
    paths: RuntimePaths,
    state: dict[str, Any],
    drive: DriveStatus,
    *,
    proc_root: Path = Path("/proc"),
    fetch_covers: bool = False,
    allow_test_fs: bool = False,
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    statvfs_fn: Any = None,
    read_only_mode: bool = False,
) -> GameEvaluation:
    """Evaluate live sync status, conflict details, and PLAY/SYNC availability for a single game."""
    overrides = cfg.get("gameOverrides", {}).get(game.game_id) or {}
    cloud_override = bool(overrides.get("cloudSyncEnabled", False))
    auto_sync_enabled = bool(overrides.get("autoSync", True))
    running = is_game_running(game, proc_root=proc_root)
    icon = resolve_game_icon(game, cfg, paths, extract_icons=not read_only_mode)
    cover = resolve_cover_art(
        game,
        cfg,
        paths,
        fetch_remote=(fetch_covers and not read_only_mode),
        icon_info=icon,
    )
    backups = list_backups(paths.backups_dir, game.game_id)
    game_state = state.get("games", {}).get(game.game_id) or {}
    last_synced_at = game_state.get("lastSyncedAt")

    # PLAY availability
    if not game.installed_on_omarchy or game.launch.get("kind") == "none":
        can_play = False
        play_reason = "Windows only" if not game.installed_on_omarchy else "No Omarchy launcher"
    elif running:
        can_play = False
        play_reason = "Game is running"
    else:
        can_play = True
        play_reason = ""

    def _simple(
        status: str,
        label: str,
        can_sync: bool = False,
        sync_reason: str = "",
        block_code: str = "",
    ) -> GameEvaluation:
        return GameEvaluation(
            game=game,
            status=status,
            status_label=label,
            sync_direction="none",
            can_sync=can_sync,
            sync_disabled_reason=sync_reason,
            can_play=can_play,
            play_disabled_reason=play_reason,
            running=running,
            cloud_override_enabled=cloud_override,
            auto_sync_enabled=auto_sync_enabled,
            cover=cover,
            icon=icon,
            backup_count=len(backups),
            last_synced_at=last_synced_at,
            block_error_code=block_code,
        )

    # Order of gating checks
    if game.native_linux:
        return _simple("unsupported_native", "Native Linux (skipped)", False, "Proton only; native build skipped", "native_linux")

    if game.registry_saves == "unsupported":
        return _simple(
            "unsupported_registry",
            "Registry save (v1 unsupported)",
            False,
            "Registry-based saves are unsupported in v1.",
            "unsupported_registry",
        )

    if not game.installed_on_omarchy and game.game_id != "" and not game.game_id.startswith("manual:"):
        return _simple("windows_only", "Windows only", False, "Not installed on Omarchy", "windows_only")

    if not game.prefix_ready and not game.game_id.startswith("manual:"):
        return _simple("needs_first_run", "Run once first", False, "Run once first to create the Proton prefix", "needs_first_run")

    if game.cloud_detected and not cloud_override:
        return _simple(
            "cloud_managed",
            "Steam Cloud",
            False,
            "Managed by Steam Cloud. Enable sync override for this game to sync locally.",
            "cloud_managed",
        )

    if running:
        return _simple("running", "Running", False, "Cannot sync while the game is running.", "game_running")

    if game.discovery_block_code:
        return _simple("blocked", "Save path blocked", False, game.discovery_block_reason, game.discovery_block_code)

    if not game.roots:
        return _simple("blocked", "Save folder unknown", False, "No save path matched in Ludusavi manifest or overrides.", "no_save_paths")

    active_roots = [r for r in game.roots if not r.shared_storage]
    if not active_roots:
        return _simple(
            "shared_storage",
            "Shared folder",
            False,
            "Both OSes already read and write the same shared save folder.",
            "shared_storage",
        )

    # Check overlapping paths before touching disk
    for r in active_roots:
        if are_paths_overlapping(r.windows_path, r.omarchy_path):
            return _simple(
                "blocked",
                "Overlapping paths",
                False,
                f"Windows save path ({r.windows_path}) and Omarchy save path ({r.omarchy_path}) are nested inside one another.",
                "overlapping_save_paths",
            )

    # Check Windows OS mount and any secondary Windows NTFS mounts BEFORE scanning Windows files
    win_readable, win_writable, win_block_code, win_block_text = _check_game_windows_mounts(
        active_roots,
        cfg,
        drive,
        allow_test_fs=allow_test_fs,
        mountinfo_path=mountinfo_path,
        statvfs_fn=statvfs_fn,
    )
    if not win_readable:
        if win_block_code == "windows_hibernated":
            label = "Windows hibernated"
        elif win_block_code == "profile_missing":
            label = "Windows profile missing"
        elif win_block_code == "profile_ambiguous":
            label = "Multiple Windows profiles"
        else:
            label = "Windows drive unavailable"
        return _simple("blocked", label, False, win_block_text, win_block_code)

    # Path confinement & symlink safety checks on every active root (Windows + Omarchy)
    for r in active_roots:
        ok_w, code_w, msg_w = check_save_root_safety(
            r.windows_path, r.windows_confinement, is_file_target=r.is_file
        )
        if not ok_w:
            return _simple("blocked", "Symlink in save folder" if "symlink" in code_w else "Blocked", False, msg_w, code_w)

        ok_l, code_l, msg_l = check_save_root_safety(
            r.omarchy_path, r.omarchy_confinement, is_file_target=r.is_file
        )
        if not ok_l:
            return _simple("blocked", "Symlink in save folder" if "symlink" in code_l else "Blocked", False, msg_l, code_l)

    # Scan and hash files on both sides (read-only during evaluate_game; temp cleanup runs under sync.lock)
    win_files_by_root: dict[str, dict[str, FileMeta]] = {}
    lin_files_by_root: dict[str, dict[str, FileMeta]] = {}
    all_diffs: list[FileDiff] = []
    roots_state = game_state.get("roots") if isinstance(game_state.get("roots"), dict) else {}

    for r in active_roots:
        w_map = _scan_side_files(
            r.windows_path,
            r.is_file,
            clean_temps=(not read_only_mode and win_writable),
        )
        l_map = _scan_side_files(
            r.omarchy_path,
            r.is_file,
            clean_temps=(not read_only_mode),
        )

        # Validate filenames on BOTH sides for Win32 legality & case collisions so {k.casefold(): k} never drops a file
        ok_fn_l, code_fn_l, msg_fn_l = validate_windows_filenames(list(l_map.keys()))
        if not ok_fn_l:
            return _simple(
                "blocked",
                "Filename collision" if code_fn_l == "case_collision" else "Invalid filename",
                False,
                msg_fn_l,
                code_fn_l,
            )
        ok_fn_w, code_fn_w, msg_fn_w = validate_windows_filenames(list(w_map.keys()))
        if not ok_fn_w:
            return _simple(
                "blocked",
                "Filename collision" if code_fn_w == "case_collision" else "Invalid filename",
                False,
                msg_fn_w,
                code_fn_w,
            )

        win_files_by_root[r.root_id] = w_map
        lin_files_by_root[r.root_id] = l_map

        root_baseline = _find_root_baseline_files(roots_state, r)

        # Match case-insensitively across OSes when exact keys differ only in case
        w_by_cf = {k.casefold(): k for k in w_map}
        l_by_cf = {k.casefold(): k for k in l_map}
        b_by_cf = {k.casefold(): k for k in root_baseline}

        all_cf_keys = sorted(set(w_by_cf) | set(l_by_cf) | set(b_by_cf))
        for cf in all_cf_keys:
            w_key = w_by_cf.get(cf)
            l_key = l_by_cf.get(cf)
            b_key = b_by_cf.get(cf)
            canonical_rel = w_key or l_key or b_key or cf

            w_meta = w_map.get(w_key) if w_key else None
            l_meta = l_map.get(l_key) if l_key else None
            b_entry = root_baseline.get(b_key) if b_key else None
            b_hash = str(b_entry.get("sha256")) if isinstance(b_entry, dict) and b_entry.get("sha256") else None

            case_code, classification = classify_file_3way(
                b_hash,
                w_meta.sha256 if w_meta else None,
                l_meta.sha256 if l_meta else None,
            )
            all_diffs.append(
                FileDiff(
                    root_id=r.root_id,
                    rel_path=canonical_rel,
                    case_code=case_code,
                    classification=classification,
                    baseline=b_hash,
                    windows=w_meta,
                    omarchy=l_meta,
                )
            )

    codes = {d.case_code for d in all_diffs}
    has_hard_conflict = bool(codes & {"C5", "C9", "C12", "C13"})
    has_win_push = bool(codes & {"C2", "C6"})
    has_lin_push = bool(codes & {"C3", "C7"})
    has_deletion = bool(codes & {"C10", "C11"})
    has_baseline_only = bool(codes & {"C4", "C8", "C14"})

    def _finish(
        status: str,
        label: str,
        direction: str,
        can_sync: bool,
        sync_reason: str = "",
        conflict_payload: dict[str, Any] | None = None,
        block_code: str = "",
    ) -> GameEvaluation:
        return GameEvaluation(
            game=game,
            status=status,
            status_label=label,
            sync_direction=direction,
            can_sync=can_sync,
            sync_disabled_reason=sync_reason,
            can_play=can_play,
            play_disabled_reason=play_reason,
            running=running,
            cloud_override_enabled=cloud_override,
            auto_sync_enabled=auto_sync_enabled,
            diffs=all_diffs,
            baseline_needs_commit=has_baseline_only,
            conflict=conflict_payload,
            windows_files_by_root=win_files_by_root,
            omarchy_files_by_root=lin_files_by_root,
            cover=cover,
            icon=icon,
            backup_count=len(backups),
            last_synced_at=last_synced_at,
            block_error_code=block_code,
        )

    # Whole-game aggregation (SYNC_SPEC.md §5.3)
    if has_hard_conflict:
        all_never_synced = all(d.baseline is None for d in all_diffs if d.case_code != "C15")
        kind = "initial_divergent" if all_never_synced else "both_modified"
        reason = (
            "Save files exist on both Windows and Omarchy with different contents and have never been synced. "
            "Dual-boot clocks can differ; compare dates and sizes and choose which version to keep."
            if all_never_synced
            else "Save files changed on both Windows and Omarchy since the last sync. "
            "Compare dates and sizes and choose which version to keep."
        )
        return _finish(
            "conflict",
            "Conflict",
            "none",
            True,
            "",
            _build_conflict_payload(kind, reason, all_diffs, win_files_by_root, lin_files_by_root),
            "conflict",
        )

    if has_win_push and has_lin_push:
        reason = (
            "Different save files changed on Windows and Omarchy since the last sync. "
            "Choose one complete side to avoid creating a mixed, corrupted save set."
        )
        return _finish(
            "conflict",
            "Conflict",
            "none",
            True,
            "",
            _build_conflict_payload("divergent_save_set", reason, all_diffs, win_files_by_root, lin_files_by_root),
            "conflict",
        )

    if has_deletion:
        if has_win_push or has_lin_push:
            reason = (
                "A save file was deleted on one OS while another file was modified. "
                "Deletions are never propagated automatically; choose which complete side to keep."
            )
            return _finish(
                "conflict",
                "Conflict",
                "none",
                True,
                "",
                _build_conflict_payload("deletion_and_edit", reason, all_diffs, win_files_by_root, lin_files_by_root),
                "conflict",
            )
        reason = (
            "One or more previously synced save files were deleted on one OS. "
            "SaveSync never propagates deletions automatically; choose whether to restore the file(s) or match the deletion."
        )
        return _finish(
            "deletion_pending",
            "File deleted",
            "none",
            True,
            "",
            _build_conflict_payload("deletion_pending", reason, all_diffs, win_files_by_root, lin_files_by_root),
            "deletion_pending",
        )

    if has_win_push:
        return _finish("windows_newer", "Windows changed", "windows_to_omarchy", True)

    if has_lin_push:
        if not win_writable:
            return _finish(
                "blocked",
                "Windows read-only" if win_block_code == "windows_read_only" else "Windows blocked",
                "omarchy_to_windows",
                False,
                win_block_text,
                None,
                win_block_code,
            )
        return _finish("omarchy_newer", "Omarchy changed", "omarchy_to_windows", True)

    return _finish("synced", "Synced", "none", False)


def evaluation_to_card_dict(ev: GameEvaluation) -> dict[str, Any]:
    g = ev.game
    w_all = [f for m in ev.windows_files_by_root.values() for f in m.values()]
    l_all = [f for m in ev.omarchy_files_by_root.values() for f in m.values()]
    changed_count = sum(1 for d in ev.diffs if d.case_code not in ("C1", "C4", "C8", "C14", "C15"))

    return {
        "id": g.game_id,
        "title": g.title,
        "steamAppId": g.steam_app_id,
        "sources": {k: v for k, v in g.sources.items() if not k.startswith("_")},
        "installedOnOmarchy": g.installed_on_omarchy,
        "installedOnWindows": g.installed_on_windows,
        "prefixReady": g.prefix_ready,
        "running": ev.running,
        "cloud": {
            "detected": g.cloud_detected,
            "provider": g.cloud_provider,
            "syncOverrideEnabled": ev.cloud_override_enabled,
        },
        "autoSync": ev.auto_sync_enabled,
        "registrySaves": g.registry_saves,
        "cover": ev.cover,
        "icon": ev.icon,
        "status": ev.status,
        "statusLabel": ev.status_label,
        "syncDirection": ev.sync_direction,
        "canSync": ev.can_sync,
        "syncDisabledReason": ev.sync_disabled_reason,
        "canPlay": ev.can_play,
        "playDisabledReason": ev.play_disabled_reason,
        "launch": {k: v for k, v in g.launch.items() if k != "argv"},
        "roots": [r.to_dict() for r in g.roots],
        "stats": {
            "changedFilesCount": changed_count,
            "totalFilesWindows": len(w_all),
            "totalFilesOmarchy": len(l_all),
            "windowsTotalBytes": sum(f.size for f in w_all),
            "omarchyTotalBytes": sum(f.size for f in l_all),
            "windowsLatestMtime": max((f.mtime_iso for f in w_all), default=None),
            "omarchyLatestMtime": max((f.mtime_iso for f in l_all), default=None),
            "lastSyncedAt": ev.last_synced_at,
            "backupCount": ev.backup_count,
        },
        "conflict": ev.conflict,
    }


def build_snapshot_payload(
    *,
    command: str,
    drive: DriveStatus,
    evaluations: list[GameEvaluation],
    state: dict[str, Any],
    cfg: dict[str, Any] | None = None,
    sync_in_progress: bool = False,
) -> dict[str, Any]:
    cards = [evaluation_to_card_dict(ev) for ev in evaluations]
    needs_sync = sum(1 for ev in evaluations if ev.status in ("windows_newer", "omarchy_newer"))
    conflicts = sum(1 for ev in evaluations if ev.status in ("conflict", "deletion_pending"))
    synced = sum(1 for ev in evaluations if ev.status == "synced")
    blocked_or_other = len(evaluations) - needs_sync - conflicts - synced

    return {
        "schemaVersion": SCHEMA_VERSION,
        "ok": True,
        "command": command,
        "generatedAt": utc_now_iso(),
        "syncInProgress": sync_in_progress,
        "capabilities": {
            "rebootToWindows": _has_reboot_to_windows(cfg or {}),
        },
        "drive": drive.to_dict(),
        "summary": {
            "totalGames": len(evaluations),
            "needsSyncCount": needs_sync,
            "conflictCount": conflicts,
            "syncedCount": synced,
            "blockedOrUnsupportedCount": blocked_or_other,
            "lastAutoSyncAt": state.get("lastAutoSyncAt"),
            "lastAutoSyncResult": state.get("lastAutoSyncResult"),
        },
        "games": cards,
    }


def write_ui_snapshot(paths: RuntimePaths, payload: dict[str, Any]) -> None:
    write_json_atomic(paths.ui_snapshot_file, payload, mode=0o600)


def _resolve_copy_dst_path(
    root: SaveRootSpec,
    dst_side: str,
    src_rel_path: str,
    existing_dst_meta: FileMeta | None,
    *,
    force_is_file: bool = False,
) -> Path:
    """Compute exact destination path, preserving existing destination casing on case-sensitive Linux FS."""
    base = root.windows_path if dst_side == "windows" else root.omarchy_path
    if root.is_file or force_is_file:
        return base
    if existing_dst_meta is not None:
        return existing_dst_meta.abs_path
    return resolve_case_insensitive_path(base / src_rel_path, anchor=base)


def _plan_copy_operations(ev: GameEvaluation) -> list[dict[str, Any]]:
    """Build deterministic list of file copies for an unambiguous single-direction evaluation."""
    if ev.sync_direction not in ("windows_to_omarchy", "omarchy_to_windows"):
        return []
    roots_by_id = {r.root_id: r for r in ev.game.roots if not r.shared_storage}
    ops: list[dict[str, Any]] = []
    for d in ev.diffs:
        root = roots_by_id.get(d.root_id)
        if root is None:
            continue
        if ev.sync_direction == "windows_to_omarchy" and d.case_code in ("C2", "C6"):
            assert d.windows is not None
            dst = _resolve_copy_dst_path(root, "omarchy", d.windows.rel_path, d.omarchy)
            dst_rel = d.omarchy.rel_path if d.omarchy is not None else dst.relative_to(root.omarchy_path).as_posix() if not root.is_file else dst.name
            ops.append(
                {
                    "action": "copy",
                    "rootId": d.root_id,
                    "relPath": dst_rel,
                    "src": str(d.windows.abs_path),
                    "dst": str(dst),
                    "confinement": str(root.omarchy_confinement),
                    "saveRoot": str(root.omarchy_path),
                    "bytes": d.windows.size,
                    "srcSha256": d.windows.sha256,
                    "dstBeforeSha256": d.omarchy.sha256 if d.omarchy else None,
                    "dstBeforeRelPath": d.omarchy.rel_path if d.omarchy else None,
                }
            )
        elif ev.sync_direction == "omarchy_to_windows" and d.case_code in ("C3", "C7"):
            assert d.omarchy is not None
            dst = _resolve_copy_dst_path(root, "windows", d.omarchy.rel_path, d.windows)
            dst_rel = d.windows.rel_path if d.windows is not None else dst.relative_to(root.windows_path).as_posix() if not root.is_file else dst.name
            ops.append(
                {
                    "action": "copy",
                    "rootId": d.root_id,
                    "relPath": dst_rel,
                    "src": str(d.omarchy.abs_path),
                    "dst": str(dst),
                    "confinement": str(root.windows_confinement),
                    "saveRoot": str(root.windows_path),
                    "bytes": d.omarchy.size,
                    "srcSha256": d.omarchy.sha256,
                    "dstBeforeSha256": d.windows.sha256 if d.windows else None,
                    "dstBeforeRelPath": d.windows.rel_path if d.windows else None,
                }
            )
    return ops


def _update_game_baseline_from_files(
    state: dict[str, Any],
    game: DiscoveredGame,
    direction: str,
    files_by_root: dict[str, dict[str, FileMeta]],
) -> None:
    roots_record: dict[str, Any] = {}
    for r in game.roots:
        if r.shared_storage:
            continue
        fmap = files_by_root.get(r.root_id) or {}
        roots_record[r.root_id] = {
            "windowsPath": str(r.windows_path),
            "omarchyPath": str(r.omarchy_path),
            "isFile": r.is_file,
            "files": {
                rel: {"sha256": fm.sha256, "bytes": fm.size}
                for rel, fm in sorted(fmap.items())
            },
        }
    state.setdefault("games", {})[game.game_id] = {
        "lastSyncedAt": utc_now_iso(),
        "lastDirection": direction,
        "roots": roots_record,
    }


class _SignalDeferrer:
    """Defer SIGINT/SIGTERM during active multi-file replace so rollback can complete cleanly."""

    def __init__(self) -> None:
        self.received_signal: int | None = None
        self._old_int: Any = None
        self._old_term: Any = None

    def _handler(self, signum: int, _frame: Any) -> None:
        self.received_signal = signum

    def __enter__(self) -> "_SignalDeferrer":
        try:
            self._old_int = signal.signal(signal.SIGINT, self._handler)
            self._old_term = signal.signal(signal.SIGTERM, self._handler)
        except ValueError:
            # Non-main thread (e.g. unit tests)
            self._old_int = None
            self._old_term = None
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._old_int is not None:
            signal.signal(signal.SIGINT, self._old_int)
        if self._old_term is not None:
            signal.signal(signal.SIGTERM, self._old_term)


def _verify_backup_matches_expected_dst(
    backup_meta: dict[str, Any],
    expected_dst_files_by_root: dict[str, dict[str, FileMeta]],
    active_roots: list[SaveRootSpec],
) -> tuple[bool, str]:
    """Ensure destination files did not change between planning and pre-write backup (TOCTOU guard)."""
    roots_meta = backup_meta.get("roots")
    if not isinstance(roots_meta, dict):
        return (False, "Backup metadata missing roots map.")
    for r in active_roots:
        actual_files = (roots_meta.get(r.root_id) or {}).get("files") or {}
        expected_map = expected_dst_files_by_root.get(r.root_id) or {}
        if set(actual_files.keys()) != set(expected_map.keys()):
            return (
                False,
                f"Destination file set changed before write in {r.root_id} "
                f"(planned {sorted(expected_map.keys())}, found {sorted(actual_files.keys())}).",
            )
        for rel, emeta in expected_map.items():
            actual_entry = actual_files.get(rel) or {}
            actual_bytes = actual_entry.get("bytes")
            if (
                str(actual_entry.get("sha256") or "") != emeta.sha256
                or type(actual_bytes) is not int
                or actual_bytes != emeta.size
            ):
                return (
                    False,
                    f"Destination file {rel} modified before write (planned {emeta.sha256[:12]}/{emeta.size}B, "
                    f"found {str(actual_entry.get('sha256') or '')[:12]}/{actual_bytes}B).",
                )
    return (True, "")


def _verify_live_matches_backup_meta(
    active_roots: list[SaveRootSpec],
    dst_side: str,
    backup_meta: dict[str, Any],
    *,
    is_file_overrides: dict[str, bool] | None = None,
) -> bool:
    """Verify live destination files match `backup_meta` byte-for-byte after rollback."""
    roots_meta = backup_meta.get("roots")
    if not isinstance(roots_meta, dict):
        return False
    for r in active_roots:
        dst_root = r.windows_path if dst_side == "windows" else r.omarchy_path
        is_file = (is_file_overrides or {}).get(r.root_id, r.is_file)
        try:
            live_map = _scan_side_files(dst_root, is_file, clean_temps=False)
        except Exception:
            return False
        expected_files = (roots_meta.get(r.root_id) or {}).get("files") or {}
        if set(live_map.keys()) != set(expected_files.keys()):
            return False
        for rel, fm in live_map.items():
            if fm.sha256 != str((expected_files.get(rel) or {}).get("sha256") or ""):
                return False
    return True


def _match_backup_root_meta(
    roots_meta: dict[str, Any],
    root: SaveRootSpec,
) -> tuple[str | None, dict[str, Any] | None]:
    """Match an active SaveRootSpec to its archived root entry by root_id + originalPath verification."""
    norm_w = os.path.normpath(str(root.windows_path)).casefold()
    norm_l = os.path.normpath(str(root.omarchy_path)).casefold()

    direct = roots_meta.get(root.root_id)
    if isinstance(direct, dict):
        orig = str(direct.get("originalPath") or "")
        if not orig or os.path.normpath(orig).casefold() in (norm_w, norm_l):
            return (root.root_id, direct)

    for arch_rid, rmeta in roots_meta.items():
        if not isinstance(rmeta, dict):
            continue
        orig = str(rmeta.get("originalPath") or "")
        if orig and os.path.normpath(orig).casefold() in (norm_w, norm_l):
            return (arch_rid, rmeta)
    return (None, None)


def _execute_mirror_transaction(
    *,
    game: DiscoveredGame,
    paths: RuntimePaths,
    state: dict[str, Any],
    src_side: str,
    dst_side: str,
    trigger: str,
    copy_ops: list[dict[str, Any]],
    delete_ops: list[dict[str, Any]],
    new_baseline_files: dict[str, dict[str, FileMeta]] | None,
    expected_dst_files_by_root: dict[str, dict[str, FileMeta]] | None = None,
    is_file_overrides: dict[str, bool] | None = None,
    commit_state: bool = True,
    keep_backups: int = DEFAULT_KEEP_BACKUPS,
    pinned_backup_id: str | None = None,
    fault_hook: FaultHook | None = None,
    proc_root: Path = Path("/proc"),
    logger: Any = None,
) -> dict[str, Any]:
    """Run verified pre-write backup -> optional deletes -> atomic copies -> dir fsync -> state commit -> prune."""
    active_roots = [r for r in game.roots if not r.shared_storage]

    # Re-check running game right before touching disk
    if is_game_running(game, proc_root=proc_root):
        raise SaveSyncError(EXIT_RUNNING, "game_running", f"{game.title} started before sync could write.")

    # Clean stale dead-PID temp files and recover dead-PID displaced files under sync.lock before backup/write
    for r in active_roots:
        dst_root = r.windows_path if dst_side == "windows" else r.omarchy_path
        eff_is_file = (is_file_overrides or {}).get(r.root_id, r.is_file)
        cleanup_stale_temps(dst_root, is_file=eff_is_file, logger=logger)

    # Zero-mutation shortcut: never burn a backup slot when 0 files are copied or deleted
    if not copy_ops and not delete_ops:
        if commit_state:
            if new_baseline_files is not None:
                direction = f"{src_side}_to_{dst_side}"
                _update_game_baseline_from_files(state, game, direction, new_baseline_files)
            else:
                state.get("games", {}).pop(game.game_id, None)
            save_state(paths, state)
        return {
            "backupId": None,
            "backupPath": "",
            "meta": None,
            "interruptedSignal": None,
            "journal": RollbackJournal(),
        }

    # Verify destination filesystem(s) support atomic renameat2(RENAME_NOREPLACE) BEFORE creating any backup or mutating disk
    for r in active_roots:
        dst_root = r.windows_path if dst_side == "windows" else r.omarchy_path
        conf_root = r.windows_confinement if dst_side == "windows" else r.omarchy_confinement
        eff_is_file = (is_file_overrides or {}).get(r.root_id, r.is_file)
        try:
            probe_noreplace_support(
                dst_root,
                conf_root,
                save_root=dst_root,
                is_file=eff_is_file,
                require_renameat2=True,
            )
        except OSError as exc:
            if exc.errno == errno.EROFS:
                raise SaveSyncError(
                    EXIT_DRIVE_BLOCKED if dst_side == "windows" else EXIT_IO_ERROR,
                    "windows_read_only" if dst_side == "windows" else "destination_read_only",
                    f"Destination filesystem is read-only: {dst_root}",
                ) from exc
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "destination_probe_failed",
                f"Cannot probe destination filesystem at {dst_root}: {exc}",
            ) from exc

    backup_roots = [
        (
            r.root_id,
            r.windows_path if dst_side == "windows" else r.omarchy_path,
            (is_file_overrides or {}).get(r.root_id, r.is_file),
        )
        for r in active_roots
    ]

    prior_same_side_backup = next(
        (b for b in list_backups(paths.backups_dir, game.game_id) if b.get("targetSide") == dst_side),
        None,
    )

    # Step 1: Hard-gated verified pre-write backup of destination
    backup_info = create_verified_backup(
        paths.backups_dir,
        game_id=game.game_id,
        target_side=dst_side,
        trigger=trigger,
        roots=backup_roots,
    )

    # Destination TOCTOU check: verify destination did not mutate between planning and backup
    if expected_dst_files_by_root is not None:
        dst_unchanged, mismatch_msg = _verify_backup_matches_expected_dst(
            backup_info["meta"],
            expected_dst_files_by_root,
            active_roots,
        )
        if not dst_unchanged:
            with contextlib.suppress(OSError):
                shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
            raise SaveSyncError(
                EXIT_CONFLICT,
                "destination_changed_during_sync",
                f"Destination files changed while starting sync ({mismatch_msg}); aborting safely.",
            )

    # Unconditional op-vs-backup cross-check (guards callers even if expected_dst_files_by_root is omitted)
    backup_roots_meta = (backup_info.get("meta") or {}).get("roots")
    live_stats_by_root = backup_info.get("liveStats") or {}
    if not isinstance(backup_roots_meta, dict):
        with contextlib.suppress(OSError):
            shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
        raise SaveSyncError(
            EXIT_CONFLICT,
            "destination_changed_during_sync",
            "Backup metadata missing roots map; aborting safely.",
        )

    for del_op in delete_ops:
        rid = del_op["rootId"]
        rel = del_op["relPath"]
        del_sha = str(del_op.get("sha256") or "")
        b_files = (backup_roots_meta.get(rid) or {}).get("files") or {}
        b_entry = b_files.get(rel)
        if (
            not del_sha
            or not isinstance(b_entry, dict)
            or str(b_entry.get("sha256") or "") != del_sha
        ):
            with contextlib.suppress(OSError):
                shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
            raise SaveSyncError(
                EXIT_CONFLICT,
                "destination_changed_during_sync",
                f"Destination file {rel} in {rid} no longer matches pre-write backup; aborting safely.",
            )

    for op in copy_ops:
        rid = op["rootId"]
        b_rel = op.get("dstBeforeRelPath")
        b_sha = op.get("dstBeforeSha256")
        b_files = (backup_roots_meta.get(rid) or {}).get("files") or {}
        if b_sha is None:
            b_cf = {k.casefold() for k in b_files}
            if (b_rel is not None and b_rel in b_files) or op["relPath"].casefold() in b_cf:
                with contextlib.suppress(OSError):
                    shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
                    f"Destination file {op['relPath']} appeared before write in {rid}; aborting safely.",
                )
        else:
            b_sha_str = str(b_sha)
            rel_key = b_rel or op["relPath"]
            b_entry = b_files.get(rel_key)
            if (
                not b_sha_str
                or not isinstance(b_entry, dict)
                or str(b_entry.get("sha256") or "") != b_sha_str
            ):
                with contextlib.suppress(OSError):
                    shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
                raise SaveSyncError(
                    EXIT_CONFLICT,
                    "destination_changed_during_sync",
                    f"Destination file {rel_key} in {rid} no longer matches pre-write backup; aborting safely.",
                )

    backup_files_root = Path(backup_info["backupPath"]) / "files"
    journal = RollbackJournal()
    deferred_signal: int | None = None

    with _SignalDeferrer() as sig:
        try:
            # Step 2: Execute explicit deletions FIRST (ONLY during user-approved resolve/restore, never auto-sync)
            # Running deletes before copies allows clean file <-> directory replacements while journaling every unlink.
            for del_op in delete_ops:
                if sig.received_signal is not None:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "interrupted",
                        f"Sync interrupted by signal {sig.received_signal}; rolling back.",
                    )
                dst_path = Path(del_op["dst"])
                conf_path = Path(del_op["confinement"]) if del_op.get("confinement") else None
                save_root_path = Path(del_op["saveRoot"]) if del_op.get("saveRoot") else None
                backup_src = backup_files_root / del_op["rootId"] / del_op["relPath"]
                del_expected_sha = (
                    str(
                        ((backup_roots_meta.get(del_op["rootId"]) or {}).get("files") or {})
                        .get(del_op["relPath"], {})
                        .get("sha256")
                        or del_op.get("sha256")
                        or ""
                    )
                    or None
                )
                del_expected_stat = (live_stats_by_root.get(del_op["rootId"]) or {}).get(
                    del_op["relPath"]
                )

                def _journal_delete() -> None:
                    journal.record(
                        dst_path,
                        backup_src,
                        del_op.get("sha256"),
                        confinement_root=conf_path,
                        save_root=save_root_path,
                        kind="deleted",
                    )

                deleted = atomic_delete_file(
                    dst_path,
                    expected_sha256=del_expected_sha,
                    expected_stat=del_expected_stat,
                    confinement_root=conf_path,
                    save_root=save_root_path,
                    prune_empty_parents=True,
                    fault_hook=fault_hook,
                    on_deleted=_journal_delete,
                )
                if deleted and fault_hook:
                    fault_hook("after_delete", dst_path)

            # Step 3: Atomic copy every planned file
            for op in copy_ops:
                if sig.received_signal is not None:
                    raise SaveSyncError(
                        EXIT_IO_ERROR,
                        "interrupted",
                        f"Sync interrupted by signal {sig.received_signal}; rolling back.",
                    )
                dst_path = Path(op["dst"])
                src_path = Path(op["src"])
                conf_path = Path(op["confinement"])
                save_root_path = Path(op["saveRoot"]) if op.get("saveRoot") else None
                b_rel = op.get("dstBeforeRelPath")
                b_sha = op.get("dstBeforeSha256")
                backup_src = (backup_files_root / op["rootId"] / b_rel) if b_rel else None
                expected_dst_stat = (
                    (live_stats_by_root.get(op["rootId"]) or {}).get(b_rel or op["relPath"])
                    if b_sha is not None
                    else None
                )

                def _journal_write(receipt: WriteReceipt) -> None:
                    journal.record(
                        dst_path,
                        backup_src,
                        b_sha,
                        confinement_root=conf_path,
                        save_root=save_root_path,
                        kind="created" if b_sha is None else "overwritten",
                        written_sha256=receipt.sha256,
                        written_stat=receipt.stat_sig,
                    )

                atomic_copy_file(
                    src_path,
                    dst_path,
                    expected_sha256=op["srcSha256"],
                    expected_dst_sha256=b_sha,
                    expected_dst_stat=expected_dst_stat,
                    dst_must_not_exist=(b_sha is None),
                    confinement_root=conf_path,
                    save_root=save_root_path,
                    fault_hook=fault_hook,
                    on_published=_journal_write,
                )

            # Step 4: Fsync all modified destination directories
            journal.fsync_all_dirs()
            deferred_signal = sig.received_signal

        except Exception as exc:
            rb_ok, rb_errors = journal.rollback(fault_hook=fault_hook)
            has_rb_conflicts = bool(journal.preserved_live_edits)
            if rb_ok:
                vr_ok, vr_errors = journal.verify_restored()
                if not vr_ok:
                    rb_ok = False
                    rb_errors.extend(vr_errors)

            if isinstance(exc, OSError) and exc.errno == errno.EROFS:
                err_code = "windows_read_only" if dst_side == "windows" else "destination_read_only"
                exit_code = EXIT_DRIVE_BLOCKED if dst_side == "windows" else EXIT_IO_ERROR
            elif isinstance(exc, SaveSyncError):
                err_code = exc.error_code
                exit_code = exc.exit_code
            else:
                err_code = "sync_io_error"
                exit_code = EXIT_IO_ERROR

            effective_backup_id = backup_info["backupId"]
            effective_backup_path = backup_info["backupPath"]
            # If rollback cleanly restored the exact state already captured in the immediately preceding backup,
            # remove the duplicate attempt snapshot so repeated failed retries never evict real historical backups.
            # Never dedup if destination drifted externally after backup or rollback preserved live edits.
            if (
                rb_ok
                and not has_rb_conflicts
                and err_code != "destination_changed_during_sync"
                and prior_same_side_backup is not None
                and Path(str(prior_same_side_backup.get("backupPath") or "")).is_dir()
                and backups_have_identical_files(prior_same_side_backup, backup_info["meta"])
                and _verify_live_matches_backup_meta(
                    active_roots,
                    dst_side,
                    backup_info["meta"],
                    is_file_overrides=is_file_overrides,
                )
            ):
                with contextlib.suppress(OSError):
                    shutil.rmtree(str(backup_info["backupPath"]), ignore_errors=True)
                effective_backup_id = str(prior_same_side_backup["backupId"])
                effective_backup_path = str(prior_same_side_backup["backupPath"])

            msg = str(exc)
            details: dict[str, Any] = {
                "backupId": effective_backup_id,
                "backupPath": effective_backup_path,
                "rolledBack": rb_ok and not has_rb_conflicts,
            }
            if has_rb_conflicts:
                details["preservedLiveEdits"] = list(journal.preserved_live_edits)
            sidecars = list(journal.conflict_sidecars)
            forward_sidecar = str((getattr(exc, "details", None) or {}).get("sidecar") or "")
            if forward_sidecar and forward_sidecar not in sidecars:
                sidecars.append(forward_sidecar)
            if sidecars:
                details["conflictSidecars"] = sidecars

            if not rb_ok:
                err_code = "rollback_failed"
                msg = (
                    f"Sync failed ({exc}) and rollback encountered errors ({'; '.join(rb_errors)}). "
                    f"Pre-write backup is intact at {effective_backup_path}."
                )
            elif has_rb_conflicts:
                exit_code = EXIT_CONFLICT
                err_code = "rollback_conflict"
                msg = (
                    f"Sync failed ({exc}) and rollback preserved concurrent live save edit(s) "
                    f"({', '.join(journal.preserved_live_edits)}). "
                    f"Pre-write backup is intact at {effective_backup_path}."
                )
            raise SaveSyncError(
                exit_code,
                err_code,
                msg,
                details=details,
            ) from exc

    # Step 5: Commit state.json atomically (unless caller coordinates a multi-side commit)
    if commit_state:
        if new_baseline_files is not None:
            direction = f"{src_side}_to_{dst_side}"
            _update_game_baseline_from_files(state, game, direction, new_baseline_files)
        else:
            state.get("games", {}).pop(game.game_id, None)
        save_state(paths, state)

        # Step 6: Prune backups beyond last 10 ONLY after state commit succeeded
        prune_backups(paths.backups_dir, game.game_id, keep=keep_backups, pinned_id=pinned_backup_id)

    backup_info["interruptedSignal"] = deferred_signal
    backup_info["journal"] = journal
    return backup_info


class SyncEngine:
    """High-level facade orchestrating scan, status, sync, resolve, and restore."""

    def __init__(
        self,
        cfg: dict[str, Any],
        paths: RuntimePaths,
        *,
        allow_test_fs: bool = False,
        proc_root: Path = Path("/proc"),
        mountinfo_path: str | Path = "/proc/self/mountinfo",
        lsblk_fn: Any = None,
        statvfs_fn: Any = None,
        fault_hook: FaultHook | None = None,
    ) -> None:
        self.cfg = cfg
        self.paths = paths
        self.allow_test_fs = allow_test_fs
        self.proc_root = proc_root
        self.mountinfo_path = mountinfo_path
        self.lsblk_fn = lsblk_fn
        self.statvfs_fn = statvfs_fn
        self.fault_hook = fault_hook
        self.manifest_index = ManifestIndex(paths)
        self._logger: Any = None

    @property
    def logger(self) -> Any:
        if self._logger is None:
            self._logger = get_logger(self.paths)
        return self._logger

    def _effective_cfg(self) -> dict[str, Any]:
        return resolve_effective_windows_config(
            self.cfg,
            allow_test_fs=self.allow_test_fs,
            mountinfo_path=self.mountinfo_path,
            lsblk_fn=self.lsblk_fn,
        )

    def _check_drive(self) -> DriveStatus:
        return check_windows_drive(
            self.cfg,
            allow_test_fs=self.allow_test_fs,
            mountinfo_path=self.mountinfo_path,
            lsblk_fn=self.lsblk_fn,
            statvfs_fn=self.statvfs_fn,
        )

    def _discover_and_evaluate(
        self,
        state: dict[str, Any],
        drive: DriveStatus,
        *,
        game_id: str | None = None,
        fetch_covers: bool = False,
        read_only_mode: bool = False,
    ) -> list[GameEvaluation]:
        eff_cfg = self._effective_cfg()
        if drive.user_name:
            eff_cfg["windows"]["userName"] = drive.user_name
        known_games = state.get("games") if isinstance(state.get("games"), dict) else None
        games = discover_all_games(
            eff_cfg,
            self.paths,
            self.manifest_index,
            known_state_games=known_games,
        )
        if game_id is not None:
            games = [g for g in games if g.game_id == game_id]
            if not games:
                raise SaveSyncError(EXIT_UNSUPPORTED, "game_not_found", f"Unknown game id: {game_id}")
        return [
            evaluate_game(
                g,
                eff_cfg,
                self.paths,
                state,
                drive,
                proc_root=self.proc_root,
                fetch_covers=fetch_covers,
                allow_test_fs=self.allow_test_fs,
                mountinfo_path=self.mountinfo_path,
                statvfs_fn=self.statvfs_fn,
                read_only_mode=read_only_mode,
            )
            for g in games
        ]

    def scan(
        self,
        *,
        refresh_manifest: bool = False,
        fetch_covers: bool = False,
        write_snapshot: bool = True,
    ) -> dict[str, Any]:
        manifest_info: dict[str, Any] | None = None
        if refresh_manifest:
            try:
                manifest_info = self.manifest_index.refresh_from_network()
            except SaveSyncError as exc:
                self.manifest_index.ensure_index()
                manifest_info = {"updated": False, "error": exc.message}
        state, state_quarantined = load_state(self.paths)
        drive = self._check_drive()
        evals = self._discover_and_evaluate(state, drive, fetch_covers=fetch_covers)
        payload = build_snapshot_payload(
            command="scan",
            drive=drive,
            evaluations=evals,
            state=state,
            cfg=self.cfg,
        )
        if manifest_info is not None:
            payload["manifestUpdate"] = manifest_info
        if state_quarantined:
            payload["stateQuarantined"] = True
        if write_snapshot:
            write_ui_snapshot(self.paths, payload)
        return payload

    def status(
        self,
        *,
        game_id: str | None = None,
        write_snapshot: bool = True,
    ) -> dict[str, Any]:
        state, state_quarantined = load_state(self.paths)
        drive = self._check_drive()
        evals = self._discover_and_evaluate(state, drive, game_id=game_id)
        payload = build_snapshot_payload(
            command="status",
            drive=drive,
            evaluations=evals,
            state=state,
            cfg=self.cfg,
        )
        if state_quarantined:
            payload["stateQuarantined"] = True
        if write_snapshot and game_id is None:
            write_ui_snapshot(self.paths, payload)
        return payload

    def sync(
        self,
        *,
        game_id: str | None = None,
        dry_run: bool = False,
        auto: bool = False,
        trigger: str = "manual",
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        auto_cfg = self.cfg.get("automation") or {}
        if auto and trigger == "login" and not auto_cfg.get("syncOnLogin", True):
            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "sync",
                "dryRun": dry_run,
                "auto": True,
                "trigger": trigger,
                "skipped": True,
                "reason": "automation_disabled",
                "results": [],
            }
        if auto and trigger == "shutdown" and not auto_cfg.get("syncOnShutdown", True):
            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "sync",
                "dryRun": dry_run,
                "auto": True,
                "trigger": trigger,
                "skipped": True,
                "reason": "automation_disabled",
                "results": [],
            }

        wait_lock = 5.0 if trigger in ("game-exit", "shutdown") else 0.0
        lock_ctx = (
            contextlib.nullcontext()
            if dry_run
            else acquire_sync_lock(self.paths, wait_seconds=wait_lock)
        )
        start_time = time.monotonic()

        with lock_ctx:
            state, state_quarantined = load_state(self.paths, quarantine_corrupt=not dry_run)
            if state_quarantined and not dry_run:
                self.logger.warning("STATE_QUARANTINED corrupt state.json moved aside; baselines reset safely")
            drive = self._check_drive()
            evals = self._discover_and_evaluate(state, drive, game_id=game_id, read_only_mode=dry_run)

            results: list[dict[str, Any]] = []
            had_error = False
            stop_after_current = False

            for ev in evals:
                g = ev.game
                if stop_after_current:
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "skipped_interrupted",
                            "direction": "none",
                            "operations": [],
                        }
                    )
                    continue
                if timeout_sec is not None and (time.monotonic() - start_time) > max(0.0, timeout_sec - 2.0):
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "skipped_timeout_budget",
                            "direction": "none",
                            "operations": [],
                        }
                    )
                    continue

                if auto and not ev.auto_sync_enabled:
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "skipped_auto_disabled",
                            "direction": "none",
                            "operations": [],
                        }
                    )
                    continue

                # Explicit single-game error exit codes
                if ev.status in ("conflict", "deletion_pending"):
                    if game_id is not None and not auto:
                        raise SaveSyncError(
                            EXIT_CONFLICT,
                            ev.status,
                            ev.conflict["reasonText"] if ev.conflict else "Conflict requires user choice.",
                            details={"conflict": ev.conflict},
                        )
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": f"skipped_{ev.status}",
                            "direction": "none",
                            "conflict": ev.conflict,
                            "operations": [],
                        }
                    )
                    continue

                if ev.status == "running":
                    if game_id is not None and not auto:
                        raise SaveSyncError(EXIT_RUNNING, "game_running", ev.sync_disabled_reason)
                    results.append(
                        {"gameId": g.game_id, "title": g.title, "outcome": "skipped_running", "direction": "none", "operations": []}
                    )
                    continue

                if ev.status == "blocked":
                    if game_id is not None and not auto:
                        code = ev.block_error_code or "blocked"
                        ec = (
                            EXIT_DRIVE_BLOCKED
                            if code
                            in (
                                "windows_hibernated",
                                "volume_dirty_or_unmountable",
                                "bitlocker_locked",
                                "unmounted",
                                "unmounted_same_device",
                                "windows_read_only",
                                "profile_missing",
                                "profile_ambiguous",
                            )
                            else EXIT_UNSUPPORTED
                        )
                        raise SaveSyncError(ec, code, ev.sync_disabled_reason)
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "skipped_blocked",
                            "reasonCode": ev.block_error_code,
                            "reasonText": ev.sync_disabled_reason,
                            "direction": "none",
                            "operations": [],
                        }
                    )
                    continue

                if ev.status in (
                    "cloud_managed",
                    "needs_first_run",
                    "windows_only",
                    "shared_storage",
                    "unsupported_registry",
                    "unsupported_native",
                ):
                    if game_id is not None and not auto:
                        raise SaveSyncError(EXIT_UNSUPPORTED, ev.status, ev.sync_disabled_reason)
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": f"skipped_{ev.status}",
                            "direction": "none",
                            "operations": [],
                        }
                    )
                    continue

                # Synced: check if baseline-only convergence needs commit (C4/C8/C14)
                if ev.status == "synced":
                    if ev.baseline_needs_commit and not dry_run:
                        _update_game_baseline_from_files(state, g, "converged", ev.omarchy_files_by_root)
                        save_state(self.paths, state)
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "baseline_updated" if (ev.baseline_needs_commit and not dry_run) else "up_to_date",
                            "direction": "none",
                            "operations": [],
                            "skippedUnchangedCount": len(ev.diffs),
                        }
                    )
                    continue

                # Unambiguous single-direction copy (windows_newer or omarchy_newer)
                ops = _plan_copy_operations(ev)
                skipped_unchanged = sum(1 for d in ev.diffs if d.case_code in ("C1", "C4", "C8"))
                dst_side = "omarchy" if ev.sync_direction == "windows_to_omarchy" else "windows"
                src_side = "windows" if dst_side == "omarchy" else "omarchy"

                if dry_run:
                    planned_backup = str(
                        self.paths.backups_dir / safe_game_slug(g.game_id) / f"<planned>_{dst_side}_{trigger}"
                    )
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "would_sync",
                            "direction": ev.sync_direction,
                            "backupId": None,
                            "backupPath": planned_backup,
                            "operations": [
                                {
                                    k: v
                                    for k, v in op.items()
                                    if k not in ("confinement", "saveRoot", "dstBeforeRelPath")
                                }
                                for op in ops
                            ],
                            "skippedUnchangedCount": skipped_unchanged,
                        }
                    )
                    continue

                # Execute real transactional sync
                new_baseline = (
                    ev.windows_files_by_root if src_side == "windows" else ev.omarchy_files_by_root
                )
                expected_dst = (
                    ev.omarchy_files_by_root if dst_side == "omarchy" else ev.windows_files_by_root
                )
                try:
                    binfo = _execute_mirror_transaction(
                        game=g,
                        paths=self.paths,
                        state=state,
                        src_side=src_side,
                        dst_side=dst_side,
                        trigger=trigger,
                        copy_ops=ops,
                        delete_ops=[],
                        new_baseline_files=new_baseline,
                        expected_dst_files_by_root=expected_dst,
                        fault_hook=self.fault_hook,
                        proc_root=self.proc_root,
                        logger=self.logger,
                    )
                    if binfo.get("interruptedSignal") is not None:
                        stop_after_current = True
                    self.logger.info(
                        "SYNC_OK trigger=%s game=%s direction=%s files=%d backup=%s",
                        trigger,
                        g.game_id,
                        ev.sync_direction,
                        len(ops),
                        binfo["backupId"],
                    )
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "synced",
                            "direction": ev.sync_direction,
                            "backupId": binfo["backupId"],
                            "backupPath": binfo["backupPath"],
                            "operations": [
                                {
                                    k: v
                                    for k, v in op.items()
                                    if k not in ("confinement", "saveRoot", "dstBeforeRelPath")
                                }
                                for op in ops
                            ],
                            "skippedUnchangedCount": skipped_unchanged,
                        }
                    )
                except SaveSyncError as exc:
                    had_error = True
                    self.logger.error(
                        "SYNC_FAIL trigger=%s game=%s code=%s msg=%s",
                        trigger,
                        g.game_id,
                        exc.error_code,
                        exc.message,
                    )
                    if game_id is not None and not auto:
                        raise
                    results.append(
                        {
                            "gameId": g.game_id,
                            "title": g.title,
                            "outcome": "error",
                            "errorCode": exc.error_code,
                            "message": exc.message,
                            "details": exc.details,
                            "operations": [],
                        }
                    )

            if not dry_run:
                if auto:
                    state["lastAutoSyncAt"] = utc_now_iso()
                    state["lastAutoSyncResult"] = "error" if had_error else "ok"
                    save_state(self.paths, state)
                    conflict_titles = [
                        str(r.get("title") or r.get("gameId") or "")
                        for r in results
                        if r.get("outcome") in ("skipped_conflict", "skipped_deletion_pending")
                    ]
                    error_titles = [
                        str(r.get("title") or r.get("gameId") or "")
                        for r in results
                        if r.get("outcome") == "error"
                    ]
                    if error_titles:
                        _send_auto_notification(
                            "SaveSync: sync error",
                            f"Sync failed for {', '.join(error_titles[:3])}. Open SaveSync to inspect.",
                        )
                    elif conflict_titles:
                        _send_auto_notification(
                            "SaveSync: save conflict",
                            f"Action needed for {', '.join(conflict_titles[:3])}. Open SaveSync to choose which version to keep.",
                        )
                    elif drive.state in (
                        "windows_hibernated",
                        "volume_dirty",
                        "bitlocker_locked",
                        "profile_missing",
                        "profile_ambiguous",
                    ):
                        _send_auto_notification(
                            "SaveSync: Windows drive blocked",
                            drive.reason_text,
                        )
                # Refresh UI snapshot with post-sync state
                fresh_evals = self._discover_and_evaluate(state, drive)
                write_ui_snapshot(
                    self.paths,
                    build_snapshot_payload(
                        command="sync",
                        drive=drive,
                        evaluations=fresh_evals,
                        state=state,
                        cfg=self.cfg,
                    ),
                )

            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": not had_error,
                "command": "sync",
                "dryRun": dry_run,
                "auto": auto,
                "trigger": trigger,
                "results": results,
            }

    def resolve(
        self,
        *,
        game_id: str,
        choose: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Resolve a conflict or deletion_pending state by mirroring `choose` ('windows'|'omarchy')."""
        if choose not in ("windows", "omarchy"):
            raise SaveSyncError(EXIT_UNSUPPORTED, "invalid_choice", f"--choose must be 'windows' or 'omarchy', got {choose!r}")

        src_side = choose
        dst_side = "omarchy" if choose == "windows" else "windows"
        lock_ctx = contextlib.nullcontext() if dry_run else acquire_sync_lock(self.paths)

        with lock_ctx:
            state, _ = load_state(self.paths, quarantine_corrupt=not dry_run)
            drive = self._check_drive()
            ev = self._discover_and_evaluate(state, drive, game_id=game_id, read_only_mode=dry_run)[0]
            g = ev.game

            if ev.running:
                raise SaveSyncError(EXIT_RUNNING, "game_running", f"Cannot resolve while {g.title} is running.")
            if ev.status not in ("conflict", "deletion_pending", "windows_newer", "omarchy_newer"):
                raise SaveSyncError(
                    EXIT_UNSUPPORTED,
                    "not_in_conflict",
                    f"{g.title} is currently '{ev.status}' and cannot be resolved.",
                )

            active_roots = [r for r in g.roots if not r.shared_storage]
            win_readable, win_writable, win_code, win_text = _check_game_windows_mounts(
                active_roots,
                self._effective_cfg(),
                drive,
                allow_test_fs=self.allow_test_fs,
                mountinfo_path=self.mountinfo_path,
                statvfs_fn=self.statvfs_fn,
            )
            if not win_readable:
                raise SaveSyncError(EXIT_DRIVE_BLOCKED, win_code, win_text)
            if dst_side == "windows" and not win_writable:
                raise SaveSyncError(EXIT_DRIVE_BLOCKED, win_code, win_text)

            src_files_by_root = ev.windows_files_by_root if src_side == "windows" else ev.omarchy_files_by_root
            dst_files_by_root = ev.omarchy_files_by_root if dst_side == "omarchy" else ev.windows_files_by_root

            copy_ops: list[dict[str, Any]] = []
            delete_ops: list[dict[str, Any]] = []

            for r in active_roots:
                s_map = src_files_by_root.get(r.root_id) or {}
                d_map = dst_files_by_root.get(r.root_id) or {}
                d_by_cf = {k.casefold(): k for k in d_map}
                s_by_cf = {k.casefold(): k for k in s_map}
                conf = r.windows_confinement if dst_side == "windows" else r.omarchy_confinement
                dst_root_path = r.windows_path if dst_side == "windows" else r.omarchy_path

                for rel, s_meta in sorted(s_map.items()):
                    d_key = d_by_cf.get(rel.casefold())
                    d_meta = d_map.get(d_key) if d_key else None
                    if d_meta is not None and d_meta.sha256 == s_meta.sha256:
                        continue
                    dst_p = _resolve_copy_dst_path(r, dst_side, rel, d_meta)
                    dst_rel = d_meta.rel_path if d_meta is not None else dst_p.relative_to(dst_root_path).as_posix() if not r.is_file else dst_p.name
                    copy_ops.append(
                        {
                            "action": "copy",
                            "rootId": r.root_id,
                            "relPath": dst_rel,
                            "src": str(s_meta.abs_path),
                            "dst": str(dst_p),
                            "confinement": str(conf),
                            "saveRoot": str(dst_root_path),
                            "bytes": s_meta.size,
                            "srcSha256": s_meta.sha256,
                            "dstBeforeSha256": d_meta.sha256 if d_meta else None,
                            "dstBeforeRelPath": d_meta.rel_path if d_meta else None,
                        }
                    )

                for d_rel, d_meta in sorted(d_map.items()):
                    if d_rel.casefold() not in s_by_cf:
                        delete_ops.append(
                            {
                                "action": "delete_after_backup",
                                "rootId": r.root_id,
                                "relPath": d_rel,
                                "dst": str(d_meta.abs_path),
                                "confinement": str(conf),
                                "saveRoot": str(dst_root_path),
                                "sha256": d_meta.sha256,
                            }
                        )

            if dry_run:
                return {
                    "schemaVersion": SCHEMA_VERSION,
                    "ok": True,
                    "command": "resolve",
                    "dryRun": True,
                    "gameId": g.game_id,
                    "choose": choose,
                    "operations": [
                        {
                            k: v
                            for k, v in op.items()
                            if k not in ("confinement", "saveRoot", "dstBeforeRelPath")
                        }
                        for op in copy_ops
                    ]
                    + [
                        {k: v for k, v in dop.items() if k not in ("confinement", "saveRoot")}
                        for dop in delete_ops
                    ],
                }

            binfo = _execute_mirror_transaction(
                game=g,
                paths=self.paths,
                state=state,
                src_side=src_side,
                dst_side=dst_side,
                trigger=f"conflict-lose-{dst_side}",
                copy_ops=copy_ops,
                delete_ops=delete_ops,
                new_baseline_files=src_files_by_root,
                expected_dst_files_by_root=dst_files_by_root,
                fault_hook=self.fault_hook,
                proc_root=self.proc_root,
                logger=self.logger,
            )
            self.logger.info(
                "RESOLVE_OK game=%s choose=%s copied=%d removed=%d backup=%s",
                g.game_id,
                choose,
                len(copy_ops),
                len(delete_ops),
                binfo["backupId"],
            )
            fresh_evals = self._discover_and_evaluate(state, drive)
            write_ui_snapshot(
                self.paths,
                build_snapshot_payload(
                    command="resolve",
                    drive=drive,
                    evaluations=fresh_evals,
                    state=state,
                    cfg=self.cfg,
                ),
            )
            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "resolve",
                "dryRun": False,
                "gameId": g.game_id,
                "choose": choose,
                "backupId": binfo["backupId"],
                "backupPath": binfo["backupPath"],
                "copiedCount": len(copy_ops),
                "removedCount": len(delete_ops),
            }

    def restore(
        self,
        *,
        game_id: str,
        backup_id: str | None = None,
        target: str = "omarchy",
        list_only: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """List backups or restore a verified backup after backing up live target(s) first."""
        backups = list_backups(self.paths.backups_dir, game_id)
        if list_only:
            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "restore",
                "gameId": game_id,
                "backups": backups,
            }

        if target not in ("omarchy", "windows", "both"):
            raise SaveSyncError(EXIT_UNSUPPORTED, "invalid_target", f"--target must be omarchy|windows|both, got {target!r}")
        if not backups:
            raise SaveSyncError(EXIT_UNSUPPORTED, "no_backups", f"No verified backups exist for {game_id}.")

        chosen_meta = (
            next((b for b in backups if b.get("backupId") == backup_id), None)
            if backup_id
            else backups[0]
        )
        if chosen_meta is None:
            raise SaveSyncError(EXIT_UNSUPPORTED, "backup_not_found", f"Backup {backup_id!r} not found for {game_id}.")

        backup_dir = Path(chosen_meta["backupPath"])
        # Verify backup integrity, path confinement, and game ownership BEFORE touching any live folder
        verified_meta = verify_backup_integrity(backup_dir, expected_game_id=game_id)
        backup_files_root = backup_dir / "files"

        lock_ctx = contextlib.nullcontext() if dry_run else acquire_sync_lock(self.paths)
        with lock_ctx:
            state, _ = load_state(self.paths, quarantine_corrupt=not dry_run)
            drive = self._check_drive()
            ev = self._discover_and_evaluate(state, drive, game_id=game_id, read_only_mode=dry_run)[0]
            g = ev.game

            if ev.running:
                raise SaveSyncError(EXIT_RUNNING, "game_running", f"Cannot restore while {g.title} is running.")
            if g.native_linux:
                raise SaveSyncError(EXIT_UNSUPPORTED, "unsupported_native", "Native Linux builds are unsupported.")
            if g.registry_saves == "unsupported":
                raise SaveSyncError(EXIT_UNSUPPORTED, "unsupported_registry", "Registry-based saves are unsupported.")
            if g.discovery_block_code:
                raise SaveSyncError(EXIT_UNSUPPORTED, g.discovery_block_code, g.discovery_block_reason)

            sides = ["omarchy", "windows"] if target == "both" else [target]
            if "omarchy" in sides and not g.game_id.startswith("manual:"):
                if not g.installed_on_omarchy:
                    raise SaveSyncError(EXIT_UNSUPPORTED, "windows_only", f"{g.title} is not installed on Omarchy.")
                if not g.prefix_ready:
                    raise SaveSyncError(EXIT_UNSUPPORTED, "needs_first_run", "Run once first to create the Proton prefix.")

            active_roots = [r for r in g.roots if not r.shared_storage]
            if not active_roots:
                raise SaveSyncError(EXIT_UNSUPPORTED, "no_save_paths", f"No active non-shared save paths for {g.title}.")

            for r in active_roots:
                if are_paths_overlapping(r.windows_path, r.omarchy_path):
                    raise SaveSyncError(
                        EXIT_UNSUPPORTED,
                        "overlapping_save_paths",
                        "Windows and Omarchy save paths are nested inside one another.",
                    )

            win_readable, win_writable, win_code, win_text = _check_game_windows_mounts(
                active_roots,
                self._effective_cfg(),
                drive,
                allow_test_fs=self.allow_test_fs,
                mountinfo_path=self.mountinfo_path,
                statvfs_fn=self.statvfs_fn,
            )
            if "windows" in sides:
                if not win_readable or not win_writable:
                    raise SaveSyncError(EXIT_DRIVE_BLOCKED, win_code, win_text)

            roots_meta = verified_meta.get("roots") or {}
            # Allow legacy single-root backup -> single-root game matching when originalPath belonged to the opposite OS
            single_root_fallback: tuple[str, dict[str, Any]] | None = None
            if len(active_roots) == 1 and len(roots_meta) == 1:
                only_rid, only_rmeta = next(iter(roots_meta.items()))
                if isinstance(only_rmeta, dict):
                    single_root_fallback = (only_rid, only_rmeta)

            restored_files_by_root: dict[str, dict[str, FileMeta]] = {}
            is_file_overrides: dict[str, bool] = {}
            for r in active_roots:
                arch_rid, rmeta = _match_backup_root_meta(roots_meta, r)
                if rmeta is None and single_root_fallback is not None:
                    arch_rid, rmeta = single_root_fallback
                eff_is_file = r.is_file or bool(rmeta and rmeta.get("isFile"))
                is_file_overrides[r.root_id] = eff_is_file
                fmap: dict[str, FileMeta] = {}
                if arch_rid is not None and isinstance(rmeta, dict):
                    for rel, fentry in sorted((rmeta.get("files") or {}).items()):
                        archived = backup_files_root / arch_rid / rel
                        st = archived.stat()
                        fmap[rel] = FileMeta(
                            rel_path=rel,
                            abs_path=archived,
                            sha256=str(fentry["sha256"]),
                            size=int(fentry["bytes"]),
                            mtime_iso=_iso_from_mtime_ns(st.st_mtime_ns),
                            mtime_ns=st.st_mtime_ns,
                        )
                restored_files_by_root[r.root_id] = fmap

            # Explicitly validate confinement/no-symlinks and scan live files on EVERY target side
            # (never rely on ev.*_files_by_root which may be empty if Windows drive was unmounted!).
            live_by_side: dict[str, dict[str, dict[str, FileMeta]]] = {}
            for side in sides:
                side_files: dict[str, dict[str, FileMeta]] = {}
                for r in active_roots:
                    eff_is_file = is_file_overrides[r.root_id]
                    root_p = r.windows_path if side == "windows" else r.omarchy_path
                    conf_p = r.windows_confinement if side == "windows" else r.omarchy_confinement
                    ok_s, code_s, msg_s = check_save_root_safety(root_p, conf_p, is_file_target=eff_is_file)
                    if not ok_s:
                        raise SaveSyncError(EXIT_UNSUPPORTED, code_s, msg_s)
                    s_map = _scan_side_files(root_p, eff_is_file, clean_temps=False)
                    ok_fn, code_fn, msg_fn = validate_windows_filenames(list(s_map.keys()))
                    if not ok_fn:
                        raise SaveSyncError(EXIT_UNSUPPORTED, code_fn, msg_fn)
                    side_files[r.root_id] = s_map
                live_by_side[side] = side_files

            # Also inspect the unrestored side when doing a single-side restore so baseline state is accurate
            other_side_readable = False
            other_side_files: dict[str, dict[str, FileMeta]] = {}
            if target != "both":
                other_side = "windows" if target == "omarchy" else "omarchy"
                can_read_other = win_readable if other_side == "windows" else True
                if can_read_other:
                    other_ok = True
                    for r in active_roots:
                        eff_is_file = is_file_overrides[r.root_id]
                        orp = r.windows_path if other_side == "windows" else r.omarchy_path
                        ocf = r.windows_confinement if other_side == "windows" else r.omarchy_confinement
                        ok_o, _, _ = check_save_root_safety(orp, ocf, is_file_target=eff_is_file)
                        if not ok_o:
                            other_ok = False
                            break
                        o_map = _scan_side_files(orp, eff_is_file, clean_temps=False)
                        ok_ofn, _, _ = validate_windows_filenames(list(o_map.keys()))
                        if not ok_ofn:
                            other_ok = False
                            break
                        other_side_files[r.root_id] = o_map
                    other_side_readable = other_ok

            all_side_plans: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
            for side in sides:
                live_map = live_by_side[side]
                c_ops: list[dict[str, Any]] = []
                d_ops: list[dict[str, Any]] = []
                for r in active_roots:
                    eff_is_file = is_file_overrides[r.root_id]
                    arch_map = restored_files_by_root.get(r.root_id) or {}
                    l_map = live_map.get(r.root_id) or {}
                    l_by_cf = {k.casefold(): k for k in l_map}
                    a_by_cf = {k.casefold(): k for k in arch_map}
                    conf = r.windows_confinement if side == "windows" else r.omarchy_confinement
                    dst_root_path = r.windows_path if side == "windows" else r.omarchy_path
                    for rel, a_meta in sorted(arch_map.items()):
                        l_key = l_by_cf.get(rel.casefold())
                        l_meta = l_map.get(l_key) if l_key else None
                        if l_meta is not None and l_meta.sha256 == a_meta.sha256:
                            continue
                        dst_p = _resolve_copy_dst_path(
                            r, side, rel, l_meta, force_is_file=eff_is_file
                        )
                        dst_rel = (
                            l_meta.rel_path
                            if l_meta is not None
                            else (dst_p.name if eff_is_file else dst_p.relative_to(dst_root_path).as_posix())
                        )
                        c_ops.append(
                            {
                                "action": "restore_copy",
                                "rootId": r.root_id,
                                "relPath": dst_rel,
                                "src": str(a_meta.abs_path),
                                "dst": str(dst_p),
                                "confinement": str(conf),
                                "saveRoot": str(dst_root_path),
                                "bytes": a_meta.size,
                                "srcSha256": a_meta.sha256,
                                "dstBeforeSha256": l_meta.sha256 if l_meta else None,
                                "dstBeforeRelPath": l_meta.rel_path if l_meta else None,
                            }
                        )
                    for l_rel, l_meta in sorted(l_map.items()):
                        if l_rel.casefold() not in a_by_cf:
                            d_ops.append(
                                {
                                    "action": "restore_delete_after_backup",
                                    "rootId": r.root_id,
                                    "relPath": l_rel,
                                    "dst": str(l_meta.abs_path),
                                    "confinement": str(conf),
                                    "saveRoot": str(dst_root_path),
                                    "sha256": l_meta.sha256,
                                }
                            )
                all_side_plans[side] = (c_ops, d_ops)

            if dry_run:
                return {
                    "schemaVersion": SCHEMA_VERSION,
                    "ok": True,
                    "command": "restore",
                    "dryRun": True,
                    "gameId": g.game_id,
                    "backupId": verified_meta["backupId"],
                    "target": target,
                    "plans": {
                        side: [
                            {
                                k: v
                                for k, v in op.items()
                                if k not in ("confinement", "saveRoot", "dstBeforeRelPath")
                            }
                            for op in c_ops
                        ]
                        + [
                            {k: v for k, v in dop.items() if k not in ("confinement", "saveRoot")}
                            for dop in d_ops
                        ]
                        for side, (c_ops, d_ops) in all_side_plans.items()
                    },
                }

            # Pre-probe all target sides that have mutations before touching side 1
            for side in sides:
                c_ops, d_ops = all_side_plans[side]
                if not c_ops and not d_ops:
                    continue
                for r in active_roots:
                    dst_root = r.windows_path if side == "windows" else r.omarchy_path
                    conf_root = r.windows_confinement if side == "windows" else r.omarchy_confinement
                    eff_is_file = is_file_overrides[r.root_id]
                    try:
                        probe_noreplace_support(
                            dst_root,
                            conf_root,
                            save_root=dst_root,
                            is_file=eff_is_file,
                            require_renameat2=True,
                        )
                    except OSError as exc:
                        if exc.errno == errno.EROFS:
                            raise SaveSyncError(
                                EXIT_DRIVE_BLOCKED if side == "windows" else EXIT_IO_ERROR,
                                "windows_read_only" if side == "windows" else "destination_read_only",
                                f"Destination filesystem is read-only: {dst_root}",
                            ) from exc
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "destination_probe_failed",
                            f"Cannot probe destination filesystem at {dst_root}: {exc}",
                        ) from exc

            pre_restore_backups: dict[str, str] = {}
            pre_restore_paths: dict[str, Path] = {}
            side_journals: dict[str, RollbackJournal] = {}
            completed_sides: list[str] = []
            try:
                for side in sides:
                    c_ops, d_ops = all_side_plans[side]
                    binfo = _execute_mirror_transaction(
                        game=g,
                        paths=self.paths,
                        state=state,
                        src_side="backup",
                        dst_side=side,
                        trigger="pre-restore",
                        copy_ops=c_ops,
                        delete_ops=d_ops,
                        new_baseline_files=None,
                        expected_dst_files_by_root=live_by_side[side],
                        is_file_overrides=is_file_overrides,
                        commit_state=False,
                        pinned_backup_id=verified_meta["backupId"],
                        fault_hook=self.fault_hook,
                        proc_root=self.proc_root,
                        logger=self.logger,
                    )
                    if binfo.get("backupId"):
                        pre_restore_backups[side] = str(binfo["backupId"])
                        pre_restore_paths[side] = Path(str(binfo["backupPath"]))
                    if isinstance(binfo.get("journal"), RollbackJournal):
                        side_journals[side] = binfo["journal"]
                    completed_sides.append(side)
            except Exception as exc:
                # If --target both failed on the second side ("windows"), roll back the first side ("omarchy")
                # using side 1's own written receipts (never a fresh rescan, never swallowing errors).
                if target == "both" and "omarchy" in completed_sides and "omarchy" in side_journals:
                    om_journal = side_journals["omarchy"]
                    rb_ok, rb_errors = om_journal.rollback(fault_hook=self.fault_hook)
                    has_rb_conflicts = bool(om_journal.preserved_live_edits)
                    if rb_ok:
                        vr_ok, vr_errors = om_journal.verify_restored()
                        if not vr_ok:
                            rb_ok = False
                            rb_errors.extend(vr_errors)
                    om_backup_id = pre_restore_backups.get("omarchy", "")
                    om_backup_path = str(pre_restore_paths.get("omarchy", ""))
                    if not rb_ok:
                        rb_details: dict[str, Any] = {
                            "backupId": om_backup_id,
                            "backupPath": om_backup_path,
                            "rolledBack": False,
                        }
                        if has_rb_conflicts:
                            rb_details["preservedLiveEdits"] = list(om_journal.preserved_live_edits)
                        if om_journal.conflict_sidecars:
                            rb_details["conflictSidecars"] = list(om_journal.conflict_sidecars)
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "rollback_failed",
                            (
                                f"Restore failed on Windows ({exc}) and Omarchy rollback encountered errors "
                                f"({'; '.join(rb_errors)}). Pre-restore backup is intact at {om_backup_path}."
                            ),
                            details=rb_details,
                        ) from exc
                    if has_rb_conflicts:
                        merged_edits = list(om_journal.preserved_live_edits)
                        merged_sidecars = list(om_journal.conflict_sidecars)
                        if isinstance(exc, SaveSyncError) and isinstance(exc.details, dict):
                            for p in exc.details.get("preservedLiveEdits") or []:
                                if p not in merged_edits:
                                    merged_edits.append(p)
                            for s in exc.details.get("conflictSidecars") or []:
                                if s not in merged_sidecars:
                                    merged_sidecars.append(s)
                        rb_details = {
                            "backupId": om_backup_id,
                            "backupPath": om_backup_path,
                            "rolledBack": False,
                            "preservedLiveEdits": merged_edits,
                        }
                        if merged_sidecars:
                            rb_details["conflictSidecars"] = merged_sidecars
                        if isinstance(exc, SaveSyncError) and exc.details:
                            rb_details["windowsDetails"] = dict(exc.details)
                        raise SaveSyncError(
                            EXIT_CONFLICT,
                            "rollback_conflict",
                            (
                                f"Restore failed on Windows ({exc}) and Omarchy rollback preserved concurrent "
                                f"live save edit(s) ({', '.join(merged_edits)}). "
                                f"Pre-restore backup is intact at {om_backup_path}."
                            ),
                            details=rb_details,
                        ) from exc
                raise

            # Commit state.json ONLY after all target sides succeeded:
            # - target == "both": both OSes now hold restored_files_by_root -> synced!
            # - single-side with readable other side: baseline = other_side_files (even when empty {})
            #   so restored side is treated as intentional change (or synced if identical to other side).
            # - single-side with unreadable/unmounted other side: clear baseline so mounting later never silently overwrites!
            for r in active_roots:
                r.is_file = is_file_overrides[r.root_id]
            if target == "both":
                _update_game_baseline_from_files(state, g, "restore_both", restored_files_by_root)
            elif other_side_readable:
                _update_game_baseline_from_files(state, g, f"restore_{target}", other_side_files)
            else:
                state.get("games", {}).pop(g.game_id, None)
            save_state(self.paths, state)
            prune_backups(
                self.paths.backups_dir,
                g.game_id,
                keep=DEFAULT_KEEP_BACKUPS,
                pinned_id=verified_meta["backupId"],
            )

            self.logger.info(
                "RESTORE_OK game=%s backup=%s target=%s preRestoreBackups=%s",
                g.game_id,
                verified_meta["backupId"],
                target,
                pre_restore_backups,
            )
            fresh_evals = self._discover_and_evaluate(state, drive)
            write_ui_snapshot(
                self.paths,
                build_snapshot_payload(
                    command="restore",
                    drive=drive,
                    evaluations=fresh_evals,
                    state=state,
                    cfg=self.cfg,
                ),
            )
            return {
                "schemaVersion": SCHEMA_VERSION,
                "ok": True,
                "command": "restore",
                "dryRun": False,
                "gameId": g.game_id,
                "restoredBackupId": verified_meta["backupId"],
                "target": target,
                "preRestoreBackups": pre_restore_backups,
            }
