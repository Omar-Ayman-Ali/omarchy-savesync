"""Ludusavi manifest ETag updater, YAML -> SQLite index compiler, and dual-OS path resolver."""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from . import EXIT_IO_ERROR, SaveSyncError
from .config import RuntimePaths, read_file_bounded, write_bytes_atomic

LUDUSAVI_MANIFEST_URL = (
    "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml"
)
MAX_MANIFEST_BYTES = 50 * 1024 * 1024  # 50 MiB hard cap
MAX_ETAG_BYTES = 4096
MAX_ALIAS_DEPTH = 5

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _safe_urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    return opener.open(req, timeout=timeout)


def normalize_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


@dataclass
class ManifestEntry:
    canonical_name: str
    steam_id: int | None
    gog_id: int | None
    cloud: dict[str, bool]
    files: dict[str, dict[str, Any]]
    registry: dict[str, dict[str, Any]]
    launch: dict[str, list[dict[str, Any]]]


@dataclass
class ResolvedRootCandidate:
    root_id: str
    windows_path: Path
    omarchy_path: Path
    is_file: bool = False
    source: str = "ludusavi"
    template: str = ""
    blocked_code: str = ""
    blocked_reason: str = ""


class ManifestIndex:
    """Fast SQLite-backed lookup over Ludusavi's manifest.yaml (with offline seed fallback)."""

    def __init__(self, paths: RuntimePaths) -> None:
        self.paths = paths
        self.cache_dir = paths.ludusavi_cache_dir
        self.yaml_path = self.cache_dir / "manifest.yaml"
        self.etag_path = self.cache_dir / "manifest.etag"
        self.sqlite_path = self.cache_dir / "index.sqlite"
        self.seed_path = paths.data_dir / "seed_manifest.yaml"

    def refresh_from_network(self, timeout: int = 30) -> dict[str, Any]:
        """Download latest manifest.yaml using ETag caching (no redirects, no ambient proxies) and rebuild SQLite."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        headers = {"User-Agent": "SaveSync/1.0 (Omarchy)"}
        try:
            etag = read_file_bounded(self.etag_path, MAX_ETAG_BYTES).decode("utf-8", errors="ignore").strip()
            if etag and "\r" not in etag and "\n" not in etag:
                headers["If-None-Match"] = etag
        except (OSError, SaveSyncError):
            pass

        req = urllib.request.Request(LUDUSAVI_MANIFEST_URL, headers=headers, method="GET")
        deadline = time.monotonic() + max(5.0, float(timeout) * 2.0)
        try:
            with _safe_urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 304:
                    self.ensure_index()
                    return {"updated": False, "status": 304}
                chunks: list[bytes] = []
                total = 0
                while True:
                    if time.monotonic() > deadline:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "manifest_fetch_timeout",
                            "Ludusavi manifest download exceeded overall transfer deadline.",
                        )
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_MANIFEST_BYTES:
                        raise SaveSyncError(
                            EXIT_IO_ERROR,
                            "manifest_too_large",
                            f"Ludusavi manifest exceeded {MAX_MANIFEST_BYTES} byte limit.",
                        )
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
                new_etag = resp.headers.get("ETag", "").strip()
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                self.ensure_index()
                return {"updated": False, "status": 304}
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "manifest_fetch_failed",
                f"HTTP {exc.code} fetching Ludusavi manifest.",
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "manifest_fetch_failed",
                f"Network error fetching Ludusavi manifest: {exc}",
            ) from exc

        # Validate YAML before replacing cached copy atomically (O_CREAT|O_EXCL|O_NOFOLLOW)
        parsed = self._parse_yaml_bytes(raw_bytes)
        write_bytes_atomic(self.yaml_path, raw_bytes, mode=0o600)

        if new_etag and "\r" not in new_etag and "\n" not in new_etag and len(new_etag) <= 512:
            write_bytes_atomic(self.etag_path, (new_etag + "\n").encode("utf-8"), mode=0o600)

        self.compile_dict_to_sqlite(parsed, source_mtime=self.yaml_path.stat().st_mtime_ns)
        return {"updated": True, "status": 200, "games": len(parsed)}

    def _parse_yaml_bytes(self, raw_bytes: bytes) -> dict[str, Any]:
        parsed = yaml.load(raw_bytes, Loader=_YAML_LOADER)
        if not isinstance(parsed, dict):
            raise SaveSyncError(
                EXIT_IO_ERROR,
                "manifest_invalid",
                "Ludusavi manifest root is not a YAML mapping.",
            )
        return parsed

    def ensure_index(self) -> Path:
        """Ensure index.sqlite exists and is up to date with manifest.yaml or seed_manifest.yaml."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        source_yaml = self.yaml_path if self.yaml_path.exists() else self.seed_path
        if not source_yaml.exists():
            # Empty index fallback if even seed is missing
            if not self.sqlite_path.exists():
                self.compile_dict_to_sqlite({}, source_mtime=0)
            return self.sqlite_path

        src_mtime = source_yaml.stat().st_mtime_ns
        src_marker = f"{source_yaml.resolve()}:{src_mtime}"
        if self.sqlite_path.exists():
            try:
                with contextlib.closing(sqlite3.connect(str(self.sqlite_path))) as conn:
                    row = conn.execute("SELECT value FROM meta WHERE key = 'source_marker'").fetchone()
                    if row and (row[0] == src_marker or str(row[0]).startswith("dict:")):
                        return self.sqlite_path
            except sqlite3.Error:
                pass

        parsed = self._parse_yaml_bytes(read_file_bounded(source_yaml, MAX_MANIFEST_BYTES))
        self.compile_dict_to_sqlite(parsed, source_mtime=src_mtime, source_marker=src_marker)
        return self.sqlite_path

    def compile_dict_to_sqlite(
        self,
        data: dict[str, Any],
        *,
        source_mtime: int = 0,
        source_marker: str | None = None,
    ) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_db = self.cache_dir / f".index.sqlite.tmp.{os.getpid()}.{secrets.token_hex(4)}"
        marker = source_marker or f"dict:{source_mtime}"
        try:
            conn = sqlite3.connect(str(tmp_db))
            try:
                conn.executescript(
                    """
                    PRAGMA journal_mode = OFF;
                    PRAGMA synchronous = OFF;
                    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                    CREATE TABLE games (
                        canonical_name TEXT PRIMARY KEY,
                        steam_id INTEGER,
                        gog_id INTEGER,
                        alias_target TEXT,
                        cloud_json TEXT,
                        files_json TEXT,
                        registry_json TEXT,
                        launch_json TEXT
                    );
                    CREATE TABLE steam_lookup (steam_id INTEGER, canonical_name TEXT);
                    CREATE TABLE gog_lookup (gog_id INTEGER, canonical_name TEXT);
                    CREATE TABLE install_dir_lookup (norm_dir TEXT, canonical_name TEXT);
                    CREATE TABLE title_lookup (norm_title TEXT, canonical_name TEXT);
                    CREATE INDEX idx_steam ON steam_lookup(steam_id);
                    CREATE INDEX idx_gog ON gog_lookup(gog_id);
                    CREATE INDEX idx_install_dir ON install_dir_lookup(norm_dir);
                    CREATE INDEX idx_title ON title_lookup(norm_title);
                    """
                )
                game_rows = []
                steam_rows = []
                gog_rows = []
                dir_rows = []
                title_rows = []

                for name, entry in data.items():
                    if not isinstance(name, str) or not isinstance(entry, dict):
                        continue
                    steam_obj = entry.get("steam")
                    steam_id = (
                        int(steam_obj["id"])
                        if isinstance(steam_obj, dict) and isinstance(steam_obj.get("id"), int)
                        else None
                    )
                    gog_obj = entry.get("gog")
                    gog_id = (
                        int(gog_obj["id"])
                        if isinstance(gog_obj, dict) and isinstance(gog_obj.get("id"), int)
                        else None
                    )
                    alias_target = entry.get("alias") if isinstance(entry.get("alias"), str) else None
                    cloud = entry.get("cloud") if isinstance(entry.get("cloud"), dict) else {}
                    files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
                    registry = entry.get("registry") if isinstance(entry.get("registry"), dict) else {}
                    launch = entry.get("launch") if isinstance(entry.get("launch"), dict) else {}

                    game_rows.append(
                        (
                            name,
                            steam_id,
                            gog_id,
                            alias_target,
                            json.dumps(cloud),
                            json.dumps(files),
                            json.dumps(registry),
                            json.dumps(launch),
                        )
                    )
                    if steam_id is not None:
                        steam_rows.append((steam_id, name))
                    id_obj = entry.get("id")
                    if isinstance(id_obj, dict):
                        for extra_id in id_obj.get("steamExtra") or []:
                            if isinstance(extra_id, int):
                                steam_rows.append((extra_id, name))
                    if gog_id is not None:
                        gog_rows.append((gog_id, name))
                    install_dirs = entry.get("installDir")
                    if isinstance(install_dirs, dict):
                        for dir_name in install_dirs:
                            if isinstance(dir_name, str) and dir_name.strip():
                                dir_rows.append((normalize_name(dir_name), name))
                    norm = normalize_name(name)
                    if norm:
                        title_rows.append((norm, name))

                conn.executemany(
                    "INSERT OR REPLACE INTO games VALUES (?, ?, ?, ?, ?, ?, ?, ?)", game_rows
                )
                conn.executemany("INSERT INTO steam_lookup VALUES (?, ?)", steam_rows)
                conn.executemany("INSERT INTO gog_lookup VALUES (?, ?)", gog_rows)
                conn.executemany("INSERT INTO install_dir_lookup VALUES (?, ?)", dir_rows)
                conn.executemany("INSERT INTO title_lookup VALUES (?, ?)", title_rows)
                conn.execute("INSERT INTO meta VALUES ('source_marker', ?)", (marker,))
                conn.commit()
            finally:
                conn.close()
            os.replace(str(tmp_db), str(self.sqlite_path))
        finally:
            with contextlib.suppress(OSError):
                tmp_db.unlink()

    def lookup(
        self,
        *,
        steam_id: int | None = None,
        gog_id: int | None = None,
        install_dir_name: str | None = None,
        title: str | None = None,
    ) -> ManifestEntry | None:
        db_path = self.ensure_index()
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            canonical: str | None = None
            if steam_id is not None:
                row = conn.execute(
                    "SELECT canonical_name FROM steam_lookup WHERE steam_id = ? LIMIT 1",
                    (int(steam_id),),
                ).fetchone()
                if row:
                    canonical = row[0]

            if canonical is None and gog_id is not None:
                row = conn.execute(
                    "SELECT canonical_name FROM gog_lookup WHERE gog_id = ? LIMIT 1",
                    (int(gog_id),),
                ).fetchone()
                if row:
                    canonical = row[0]

            if canonical is None and install_dir_name:
                row = conn.execute(
                    "SELECT canonical_name FROM install_dir_lookup WHERE norm_dir = ? LIMIT 1",
                    (normalize_name(install_dir_name),),
                ).fetchone()
                if row:
                    canonical = row[0]

            if canonical is None and title:
                row = conn.execute(
                    "SELECT canonical_name FROM title_lookup WHERE norm_title = ? LIMIT 1",
                    (normalize_name(title),),
                ).fetchone()
                if row:
                    canonical = row[0]

            if canonical is None:
                return None

            return self._load_with_alias(conn, canonical)

    def _load_with_alias(self, conn: sqlite3.Connection, canonical_name: str) -> ManifestEntry | None:
        visited: set[str] = set()
        current = canonical_name
        for _ in range(MAX_ALIAS_DEPTH + 1):
            if current in visited:
                return None
            visited.add(current)
            row = conn.execute(
                "SELECT canonical_name, steam_id, gog_id, alias_target, cloud_json, files_json, registry_json, launch_json "
                "FROM games WHERE canonical_name = ?",
                (current,),
            ).fetchone()
            if not row:
                return None
            if row[3]:
                current = row[3]
                continue
            return ManifestEntry(
                canonical_name=row[0],
                steam_id=row[1],
                gog_id=row[2],
                cloud=json.loads(row[4] or "{}"),
                files=json.loads(row[5] or "{}"),
                registry=json.loads(row[6] or "{}"),
                launch=json.loads(row[7] or "{}"),
            )
        return None


def classify_registry_saves(entry: ManifestEntry | None) -> str:
    """Return 'none', 'config_only_ignored', or 'unsupported' (SYNC_SPEC.md §2.3)."""
    if entry is None or not entry.registry:
        return "none"

    has_reg_save = False
    for meta in entry.registry.values():
        meta = meta if isinstance(meta, dict) else {}
        tags = meta.get("tags") or []
        if not tags or "save" in tags:
            has_reg_save = True
            break

    if has_reg_save:
        return "unsupported"

    # All registry entries are strictly config-only; check if file saves exist.
    if select_windows_save_templates(entry):
        return "config_only_ignored"
    return "unsupported"


def _when_allows_windows(when_list: Any) -> bool:
    if not when_list:
        return True
    if not isinstance(when_list, list):
        return True
    for clause in when_list:
        if not isinstance(clause, dict):
            continue
        os_val = clause.get("os")
        if os_val is None or os_val == "windows":
            return True
    return False


def select_windows_save_templates(entry: ManifestEntry | None) -> list[str]:
    """Select Windows/Proton save file templates, filtering out config-only & Linux-native paths."""
    if entry is None:
        return []
    selected: list[str] = []
    for template, meta in entry.files.items():
        if not isinstance(template, str):
            continue
        if template.startswith("./") or template.startswith("../"):
            continue
        if "<xdgData>" in template or "<xdgConfig>" in template:
            continue
        meta = meta if isinstance(meta, dict) else {}
        tags = meta.get("tags") or []
        if tags and "save" not in tags:
            continue
        if not _when_allows_windows(meta.get("when")):
            continue
        selected.append(template)
    return selected


def detect_prefix_user(prefix_drive_c: Path) -> str:
    """Detect active Wine/Proton Windows user name inside a prefix's drive_c/users."""
    users_dir = prefix_drive_c / "users"
    if (users_dir / "steamuser").is_dir():
        return "steamuser"
    current_user = os.environ.get("USER") or ""
    if current_user and (users_dir / current_user).is_dir():
        return current_user
    if users_dir.is_dir():
        for entry in sorted(users_dir.iterdir()):
            if entry.is_dir() and entry.name.casefold() not in ("public", "default", "all users"):
                return entry.name
    return "steamuser"


def build_placeholder_map(
    *,
    side: str,
    win_mount: Path,
    win_user: str,
    prefix_drive_c: Path | None,
    install_dir: Path | None,
    store_root: Path | None,
    game_dir_name: str,
    store_game_id: str,
) -> dict[str, str]:
    """Build Ludusavi placeholder map for 'windows' or 'omarchy' side (SYNC_SPEC.md §2.4)."""
    if side == "windows":
        home_dir = win_mount / "Users" / win_user
        public_dir = win_mount / "Users" / "Public"
        prog_data = win_mount / "ProgramData"
        win_dir = win_mount / "Windows"
        os_user = win_user
    else:
        assert prefix_drive_c is not None
        os_user = detect_prefix_user(prefix_drive_c)
        home_dir = prefix_drive_c / "users" / os_user
        public_dir = prefix_drive_c / "users" / "Public"
        prog_data = prefix_drive_c / "ProgramData"
        win_dir = prefix_drive_c / "windows"

    mapping = {
        "<home>": str(home_dir),
        "<osUserName>": os_user,
        "<winAppData>": str(home_dir / "AppData" / "Roaming"),
        "<winLocalAppData>": str(home_dir / "AppData" / "Local"),
        "<winLocalAppDataLow>": str(home_dir / "AppData" / "LocalLow"),
        "<winDocuments>": str(home_dir / "Documents"),
        "<winPublic>": str(public_dir),
        "<winProgramData>": str(prog_data),
        "<winDir>": str(win_dir),
        "<game>": game_dir_name,
        "<storeGameId>": store_game_id,
    }
    if install_dir is not None:
        mapping["<base>"] = str(install_dir)
    if store_root is not None:
        mapping["<root>"] = str(store_root)
    return mapping


def resolve_case_insensitive_path(raw_path: Path, anchor: Path | None = None) -> Path:
    """Resolve existing path segments case-insensitively while preserving missing tail segments."""
    if raw_path.exists() or raw_path.is_symlink():
        return raw_path

    if anchor is not None:
        try:
            rel = raw_path.relative_to(anchor)
            cur = anchor
            parts = rel.parts
        except ValueError:
            cur = Path(raw_path.anchor or "/")
            parts = raw_path.parts[1:] if raw_path.is_absolute() else raw_path.parts
    else:
        cur = Path(raw_path.anchor or "/")
        parts = raw_path.parts[1:] if raw_path.is_absolute() else raw_path.parts

    for idx, seg in enumerate(parts):
        candidate = cur / seg
        if candidate.exists() or candidate.is_symlink():
            cur = candidate
            continue
        matched: Path | None = None
        if cur.is_dir():
            try:
                with os.scandir(str(cur)) as it:
                    for entry in it:
                        if entry.name.casefold() == seg.casefold():
                            matched = Path(entry.path)
                            break
            except OSError:
                matched = None
        if matched is not None:
            cur = matched
        else:
            for rest in parts[idx:]:
                cur = cur / rest
            break
    return cur


def _has_glob_meta(path_str: str) -> bool:
    return any(ch in path_str for ch in ("*", "?", "["))


def _normalize_substituted_path(path_str: str) -> str:
    """Collapse internal '.' and safe '..' segments (e.g. <winAppData>/../LocalLow) without losing <storeUserId>."""
    leading_slash = path_str.startswith("/")
    norm_parts: list[str] = []
    for seg in path_str.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if (
                norm_parts
                and norm_parts[-1] not in ("..", "<storeUserId>")
                and not _has_glob_meta(norm_parts[-1])
            ):
                norm_parts.pop()
            elif not leading_slash:
                norm_parts.append(seg)
        else:
            norm_parts.append(seg)
    joined = "/".join(norm_parts)
    if leading_slash:
        return "/" + joined
    return joined or "."


def _substitute_placeholders(template: str, mapping: dict[str, str]) -> str | None:
    result = template.replace("\\", "/")
    for key, value in mapping.items():
        if key in result:
            result = result.replace(key, value)
    # If any unresolved placeholder other than <storeUserId> remains, skip template.
    remaining = [ph for ph in re.findall(r"<[A-Za-z]+>", result) if ph != "<storeUserId>"]
    if remaining:
        return None
    return _normalize_substituted_path(result)


def _scan_dir_glob_case_insensitive(parent: Path, pattern: str) -> dict[str, str]:
    """Match entries in `parent` against glob `pattern` case-insensitively without glob.glob injection."""
    hits: dict[str, str] = {}
    if not parent.is_dir() or parent.is_symlink():
        return hits
    pat_cf = pattern.casefold()
    try:
        with os.scandir(str(parent)) as it:
            for entry in it:
                if entry.name.startswith(".savesync.tmp.") or entry.name.startswith(".savesync.displaced."):
                    continue
                if fnmatch.fnmatchcase(entry.name.casefold(), pat_cf):
                    cf = entry.name.casefold()
                    # Keep deterministic lexical first if two case-colliding entries exist (caught later by safety check)
                    if cf not in hits or entry.name < hits[cf]:
                        hits[cf] = entry.name
    except OSError:
        pass
    return hits


def _expand_store_user_ids(pattern: str, anchor: Path) -> dict[str, Path]:
    """Return mapping {user_id_str -> resolved_path} for a template containing <storeUserId>."""
    prefix, suffix = pattern.split("<storeUserId>", 1)
    parent = resolve_case_insensitive_path(Path(prefix.rstrip("/")), anchor=anchor)
    found: dict[str, Path] = {}
    if not parent.is_dir():
        return found
    tail = suffix.lstrip("/")
    try:
        with os.scandir(str(parent)) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                uid = entry.name
                if tail:
                    candidate = resolve_case_insensitive_path(Path(entry.path) / tail, anchor=anchor)
                    # Only treat a subfolder as a <storeUserId> when the expected tail (e.g. 'save') actually exists,
                    # filtering out unrelated sibling dirs such as PES 2019's 'WEPES/' folder.
                    if not (candidate.exists() or candidate.is_symlink()):
                        continue
                    found[uid] = candidate
                else:
                    found[uid] = Path(entry.path)
    except OSError:
        pass
    return found


def resolve_template_pair(
    template: str,
    win_map: dict[str, str],
    linux_map: dict[str, str],
    win_anchor: Path,
    linux_anchor: Path,
    *,
    root_prefix: str = "save",
    source: str = "ludusavi",
) -> list[ResolvedRootCandidate]:
    """Resolve one Ludusavi/emulator template on both Windows and Omarchy (SYNC_SPEC.md §2.4-2.5)."""
    w_raw = _substitute_placeholders(template, win_map)
    l_raw = _substitute_placeholders(template, linux_map)
    if w_raw is None or l_raw is None:
        return []

    # Case 1: Template contains <storeUserId>
    if "<storeUserId>" in w_raw:
        w_uids = _expand_store_user_ids(w_raw, win_anchor)
        l_uids = _expand_store_user_ids(l_raw, linux_anchor)

        w_set = set(w_uids.keys())
        l_set = set(l_uids.keys())
        results: list[ResolvedRootCandidate] = []

        # Exact ID intersection (deterministic 1:1)
        if w_set and w_set == l_set:
            for idx, uid in enumerate(sorted(w_set)):
                results.append(
                    ResolvedRootCandidate(
                        root_id=f"{root_prefix}_{uid}_{idx}",
                        windows_path=w_uids[uid],
                        omarchy_path=l_uids[uid],
                        source=source,
                        template=template,
                    )
                )
            return results

        # One side has a single ID and the other side has none -> mirror literal ID
        if len(w_set) == 1 and len(l_set) == 0:
            uid = next(iter(w_set))
            l_path = resolve_case_insensitive_path(
                Path(l_raw.replace("<storeUserId>", uid)), anchor=linux_anchor
            )
            return [
                ResolvedRootCandidate(
                    root_id=f"{root_prefix}_{uid}",
                    windows_path=w_uids[uid],
                    omarchy_path=l_path,
                    source=source,
                    template=template,
                )
            ]
        if len(l_set) == 1 and len(w_set) == 0:
            uid = next(iter(l_set))
            w_path = resolve_case_insensitive_path(
                Path(w_raw.replace("<storeUserId>", uid)), anchor=win_anchor
            )
            return [
                ResolvedRootCandidate(
                    root_id=f"{root_prefix}_{uid}",
                    windows_path=w_path,
                    omarchy_path=l_uids[uid],
                    source=source,
                    template=template,
                )
            ]

        # Neither side has any user ID directory yet
        if not w_set and not l_set:
            return []

        # Disjoint or multiple mismatched IDs -> never guess
        if len(w_set) == 1 and len(l_set) == 1 and w_set != l_set:
            w_id = next(iter(w_set))
            l_id = next(iter(l_set))
            return [
                ResolvedRootCandidate(
                    root_id=f"{root_prefix}_mismatch",
                    windows_path=w_uids[w_id],
                    omarchy_path=l_uids[l_id],
                    source=source,
                    template=template,
                    blocked_code="mismatched_store_user_id",
                    blocked_reason=(
                        f"Windows user ID ({w_id}) differs from Omarchy prefix user ID ({l_id}) "
                        f"for template {template}. Pair manually to avoid cross-account overwrite."
                    ),
                )
            ]

        return [
            ResolvedRootCandidate(
                root_id=f"{root_prefix}_ambiguous",
                windows_path=Path(w_raw),
                omarchy_path=Path(l_raw),
                source=source,
                template=template,
                blocked_code="ambiguous_store_user_id",
                blocked_reason=(
                    f"Multiple user IDs found (Windows={sorted(w_set)}, Omarchy={sorted(l_set)}) "
                    f"for template {template}."
                ),
            )
        ]

    # Case 2: Glob pattern in template itself (never triggered by '[GOG]' brackets inside <base>!)
    tpl_norm = template.replace("\\", "/")
    if _has_glob_meta(tpl_norm):
        tpl_parent, tpl_pat = os.path.split(tpl_norm)
        if _has_glob_meta(tpl_parent):
            # Wildcard in an intermediate directory segment -> treat like <storeUserId> if single '*'
            if tpl_parent.count("*") == 1 and "?" not in tpl_parent and "[" not in tpl_parent and not _has_glob_meta(tpl_pat):
                star_tpl = tpl_parent.replace("*", "<storeUserId>", 1) + ("/" + tpl_pat if tpl_pat else "")
                return resolve_template_pair(
                    star_tpl,
                    win_map,
                    linux_map,
                    win_anchor,
                    linux_anchor,
                    root_prefix=root_prefix,
                    source=source,
                )
            return []
        w_parent_str, w_pat = os.path.split(w_raw)
        l_parent_str, l_pat = os.path.split(l_raw)
        w_parent = resolve_case_insensitive_path(Path(w_parent_str), anchor=win_anchor)
        l_parent = resolve_case_insensitive_path(Path(l_parent_str), anchor=linux_anchor)
        w_hits = _scan_dir_glob_case_insensitive(w_parent, w_pat)
        l_hits = _scan_dir_glob_case_insensitive(l_parent, l_pat)
        candidates: list[ResolvedRootCandidate] = []
        for idx, cf in enumerate(sorted(set(w_hits) | set(l_hits))):
            w_name = w_hits.get(cf) or l_hits[cf]
            l_name = l_hits.get(cf) or w_hits[cf]
            wp = w_parent / w_name
            lp = l_parent / l_name
            is_file = (wp.exists() and wp.is_file()) or (lp.exists() and lp.is_file())
            candidates.append(
                ResolvedRootCandidate(
                    root_id=f"{root_prefix}_glob_{idx}",
                    windows_path=wp,
                    omarchy_path=lp,
                    is_file=is_file,
                    source=source,
                    template=template,
                )
            )
        return candidates

    # Case 3: Plain concrete directory or file path
    wp = resolve_case_insensitive_path(Path(w_raw), anchor=win_anchor)
    lp = resolve_case_insensitive_path(Path(l_raw), anchor=linux_anchor)
    is_file = (wp.exists() and wp.is_file()) or (lp.exists() and lp.is_file())
    # Also treat explicit extension suffix when neither exists yet (e.g. savegame.svg)
    if not wp.exists() and not lp.exists() and Path(w_raw).suffix.lower() in (
        ".sav",
        ".svg",
        ".foo",
        ".dat",
        ".bin",
        ".xml",
        ".json",
        ".cgp",
        ".chp",
        ".ini",
    ):
        is_file = True

    return [
        ResolvedRootCandidate(
            root_id=root_prefix,
            windows_path=wp,
            omarchy_path=lp,
            is_file=is_file,
            source=source,
            template=template,
        )
    ]
