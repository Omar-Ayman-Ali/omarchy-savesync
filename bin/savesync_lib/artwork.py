"""Cover art & game icon discovery: manual override -> local Steam/game files -> PE .exe icons -> public Steam CDN -> SteamGridDB -> generated."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import RuntimePaths, read_file_bounded, safe_game_slug, write_bytes_atomic
from .discovery import DiscoveredGame
from .manifest import resolve_case_insensitive_path

MAX_COVER_BYTES = 5 * 1024 * 1024  # 5 MiB cap for downloaded images
MAX_API_JSON_BYTES = 512 * 1024  # 512 KiB cap for SteamGridDB JSON responses
MAX_LOCAL_COVER_BYTES = 15 * 1024 * 1024
MAX_PE_RSRC_BYTES = 32 * 1024 * 1024
MAX_PE_ICON_BYTES = 4 * 1024 * 1024
MAX_HEROIC_META_BYTES = 8 * 1024 * 1024

STEAM_CDN_BASE = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps"
STEAM_CDN_CANDIDATES = (
    "library_600x900_2x.jpg",
    "library_600x900.jpg",
    "library_capsule.jpg",
    "header.jpg",
)
STEAMGRIDDB_API_BASE = "https://www.steamgriddb.com/api/v2"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _safe_urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    return opener.open(req, timeout=timeout)


def _host_matches_allowed(url: str, allowed_suffix: str, *, exact: bool = False) -> bool:
    """Require HTTPS, zero userinfo, and exact or leading-dot hostname boundary match."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    suffix = allowed_suffix.lower().lstrip(".")
    if not host or not suffix:
        return False
    if exact:
        return host == suffix
    return host == suffix or host.endswith("." + suffix)

IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"RIFF", ".webp"),
)

_SKIP_EXE_SUBSTRINGS = (
    "unins",
    "uninstall",
    "crash",
    "report",
    "dxsetup",
    "vcredist",
    "redist",
    "dotNet",
    "dotnet",
    "setup",
    "helper",
    "updater",
    "webhelper",
)


def _detect_image_ext(data: bytes) -> str | None:
    for magic, ext in IMAGE_MAGIC:
        if data.startswith(magic):
            if ext == ".webp" and (len(data) < 12 or data[8:12] != b"WEBP"):
                return None
            return ext
    return None


def _valid_local_image(path: Path) -> bool:
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                return False
            if st.st_size <= 16 or st.st_size > MAX_LOCAL_COVER_BYTES:
                return False
            with contextlib.suppress(OSError):
                os.set_blocking(handle.fileno(), True)
            head = handle.read(16)
        return _detect_image_ext(head) is not None
    except OSError:
        return False


def _write_cache_atomic(target_dir: Path, slug: str, ext: str, payload: bytes) -> Path | None:
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(target_dir, 0o700)
        dst = target_dir / f"{slug}{ext}"
        write_bytes_atomic(dst, payload, mode=0o600)
        return dst
    except OSError:
        return None


def _ico_blob_to_png(blob: bytes, *, width: int = 0, height: int = 0, bpp: int = 32) -> bytes | None:
    """Convert a single PE RT_ICON resource blob (PNG or Windows DIB) into validated PNG bytes."""
    if blob.startswith(b"\x89PNG\r\n\x1a\n") and len(blob) >= 24:
        return blob
    if len(blob) < 40:
        return None
    hdr_sz, dib_w, dib_h2, planes, dib_bpp = struct.unpack_from("<IiiHH", blob, 0)
    if hdr_sz != 40 or dib_w <= 0 or abs(dib_h2) < 2:
        return None
    w = width or dib_w
    h = height or (abs(dib_h2) // 2)
    eff_bpp = bpp or dib_bpp or 32
    w_byte = 0 if w >= 256 else max(1, w)
    h_byte = 0 if h >= 256 else max(1, h)
    # Build standard 22-byte single-entry .ico container
    ico_header = struct.pack(
        "<HHHBBBBHHII",
        0,  # reserved
        1,  # type = ICO
        1,  # count = 1
        w_byte,
        h_byte,
        0,  # color count
        0,  # reserved
        planes or 1,
        eff_bpp,
        len(blob),
        22,  # data offset
    )
    ico_bytes = ico_header + blob

    # 1. Preferred: Pillow (already installed on system Python, zero subprocess)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(ico_bytes)) as img:
            rgba = img.convert("RGBA")
            buf = io.BytesIO()
            rgba.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            if png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                return png_bytes
    except Exception:
        pass

    # 2. Fallback: pinned ImageMagick `/usr/bin/magick` with strict resource limits and bounded output
    magick_bin = "/usr/bin/magick" if os.access("/usr/bin/magick", os.X_OK) else shutil.which("magick")
    if magick_bin:
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                [
                    magick_bin,
                    "-limit",
                    "memory",
                    "128MiB",
                    "-limit",
                    "map",
                    "256MiB",
                    "-limit",
                    "disk",
                    "256MiB",
                    "-limit",
                    "time",
                    "5",
                    "ico:-",
                    "png:-",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                close_fds=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(ico_bytes)
                proc.stdin.close()
            except OSError:
                pass
            chunks: list[bytes] = []
            total = 0
            deadline = time.monotonic() + 6.0
            while total <= MAX_PE_ICON_BYTES:
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.wait(timeout=2)
                    return None
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_PE_ICON_BYTES:
                    proc.kill()
                    proc.wait(timeout=2)
                    return None
                chunks.append(chunk)
            proc.wait(timeout=5)
            out = b"".join(chunks)
            if proc.returncode == 0 and out.startswith(b"\x89PNG\r\n\x1a\n"):
                return out
        except (OSError, subprocess.SubprocessError):
            if proc is not None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    proc.wait(timeout=2)
        finally:
            if proc is not None:
                if proc.stdin is not None:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()
                if proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()

    return None


def extract_pe_icon_png(exe_path: Path) -> bytes | None:
    """Safely extract the highest-resolution primary application icon from a Windows PE .exe as PNG bytes.

    Pure read-only PE32/PE32+ `.rsrc` parser (O_NOFOLLOW, never executes the binary, bounded reads).
    """
    try:
        st = os.lstat(str(exe_path))
        if not stat.S_ISREG(st.st_mode) or st.st_size < 128:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(exe_path), flags)
    except OSError:
        return None

    try:
        with os.fdopen(fd, "rb") as f:
            dos = f.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe_off = struct.unpack_from("<I", dos, 60)[0]
            if pe_off < 64 or pe_off + 24 > st.st_size:
                return None
            f.seek(pe_off)
            pe_hdr = f.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                return None
            _, num_sec, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", pe_hdr, 4)
            if num_sec == 0 or num_sec > 128 or opt_size < 96 or opt_size > 4096:
                return None
            opt = f.read(opt_size)
            if len(opt) < opt_size:
                return None
            magic = struct.unpack_from("<H", opt, 0)[0]
            dd_off = 96 if magic == 0x10B else (112 if magic == 0x20B else None)
            if dd_off is None or dd_off + 24 > len(opt):
                return None
            rsrc_rva, rsrc_size = struct.unpack_from("<II", opt, dd_off + 2 * 8)
            if not rsrc_rva or not rsrc_size:
                return None

            secs: list[tuple[int, int, int, int]] = []
            for _ in range(num_sec):
                sh = f.read(40)
                if len(sh) < 40:
                    return None
                vsize, vaddr, rsize, roff = struct.unpack_from("<IIII", sh, 8)
                secs.append((vaddr, max(vsize, rsize), roff, rsize))

            def _rva_to_off(rva: int, length: int) -> int | None:
                for vaddr, span, roff, rsize in secs:
                    if vaddr <= rva < vaddr + span:
                        delta = rva - vaddr
                        if delta < rsize and roff + delta + length <= st.st_size:
                            return roff + delta
                return None

            rsrc_off = _rva_to_off(rsrc_rva, 16)
            if rsrc_off is None:
                return None
            read_len = min(rsrc_size, MAX_PE_RSRC_BYTES, st.st_size - rsrc_off)
            f.seek(rsrc_off)
            rsrc = f.read(read_len)

            def _read_dir(off: int) -> list[tuple[int, int]]:
                if off < 0 or off + 16 > len(rsrc):
                    return []
                _, _, _, _, n_named, n_id = struct.unpack_from("<IIHHHH", rsrc, off)
                total = min(n_named + n_id, 512)
                entries: list[tuple[int, int]] = []
                pos = off + 16
                for _ in range(total):
                    if pos + 8 > len(rsrc):
                        break
                    name_or_id, data_or_sub = struct.unpack_from("<II", rsrc, pos)
                    pos += 8
                    entries.append((name_or_id, data_or_sub))
                return entries

            def _read_leaf(entry_off: int) -> bytes | None:
                if entry_off < 0 or entry_off + 16 > len(rsrc):
                    return None
                data_rva, size, _, _ = struct.unpack_from("<IIII", rsrc, entry_off)
                if size == 0 or size > MAX_PE_ICON_BYTES:
                    return None
                file_off = _rva_to_off(data_rva, size)
                if file_off is None:
                    return None
                f.seek(file_off)
                blob = f.read(size)
                return blob if len(blob) == size else None

            rt_icons: dict[int, bytes] = {}
            rt_groups: list[tuple[int, bytes]] = []

            for type_id, sub in _read_dir(0):
                if type_id not in (3, 14) or not (sub & 0x80000000):
                    continue
                for res_id, sub2 in _read_dir(sub & 0x7FFFFFFF):
                    if not (sub2 & 0x80000000):
                        continue
                    for _, leaf in _read_dir(sub2 & 0x7FFFFFFF):
                        if leaf & 0x80000000:
                            continue
                        blob = _read_leaf(leaf)
                        if not blob:
                            continue
                        if type_id == 3:
                            rt_icons[res_id] = blob
                        elif type_id == 14:
                            rt_groups.append((res_id, blob))
                        break

            if not rt_icons:
                return None

            # Prefer the primary RT_GROUP_ICON (lowest numeric ID, or first entry)
            candidates: list[tuple[tuple[int, int, int], bytes, int, int, int]] = []
            if rt_groups:
                rt_groups.sort(key=lambda item: (1 if (item[0] & 0x80000000) else 0, item[0]))
                _, grp_blob = rt_groups[0]
                if len(grp_blob) >= 6:
                    _, gtype, gcount = struct.unpack_from("<HHH", grp_blob, 0)
                    if gtype == 1:
                        for i in range(min(gcount, 64)):
                            off = 6 + i * 14
                            if off + 14 > len(grp_blob):
                                break
                            b_w, b_h, _, _, _, g_bpp, _, icon_id = struct.unpack_from("<BBBBHHIH", grp_blob, off)
                            blob = rt_icons.get(icon_id)
                            if not blob:
                                continue
                            w = 256 if b_w == 0 else b_w
                            h = 256 if b_h == 0 else b_h
                            is_png = 1 if blob.startswith(b"\x89PNG\r\n\x1a\n") else 0
                            if is_png and len(blob) >= 24:
                                pw, ph = struct.unpack_from(">II", blob, 16)
                                if 1 <= pw <= 1024 and 1 <= ph <= 1024:
                                    w, h = pw, ph
                            candidates.append(((w * h, g_bpp or 32, is_png), blob, w, h, g_bpp or 32))

            if not candidates:
                for blob in rt_icons.values():
                    if blob.startswith(b"\x89PNG\r\n\x1a\n") and len(blob) >= 24:
                        w, h = struct.unpack_from(">II", blob, 16)
                        if 1 <= w <= 1024 and 1 <= h <= 1024:
                            candidates.append(((w * h, 32, 1), blob, w, h, 32))
                    elif len(blob) >= 40:
                        hdr_sz, w, h2, _, bpp = struct.unpack_from("<IiiHH", blob, 0)
                        if hdr_sz == 40 and 1 <= w <= 1024 and 2 <= abs(h2) <= 2048:
                            h = abs(h2) // 2
                            candidates.append(((w * h, bpp, 0), blob, w, h, bpp))

            candidates.sort(key=lambda c: c[0], reverse=True)
            for _, blob, w, h, bpp in candidates:
                png = _ico_blob_to_png(blob, width=w, height=h, bpp=bpp)
                if png is not None:
                    return png
            return None
    except (OSError, struct.error):
        return None


def _candidate_game_executables(game: DiscoveredGame) -> list[Path]:
    """Return ordered list of existing Windows `.exe` files belonging to `game`."""
    found: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = os.path.normpath(str(p))
        if key in seen:
            return
        try:
            st = os.lstat(key)
            if stat.S_ISREG(st.st_mode):
                seen.add(key)
                found.append(p)
        except OSError:
            pass

    # 1. Explicit launch argv executable (e.g. win-game-run / manual)
    argv = (game.launch or {}).get("argv")
    if isinstance(argv, list):
        for tok in argv:
            if isinstance(tok, str) and tok.lower().endswith(".exe"):
                _add(Path(tok))

    # 2. Known exe_names inside install dirs
    install_dirs = [d for d in (game.windows_install_dir, game.omarchy_install_dir) if d is not None]
    for idir in install_dirs:
        if not idir.is_dir():
            continue
        for exe_name in game.exe_names:
            _add(idir / exe_name)
        # Check 1 level deep for exe_names (e.g. GTAIV/PlayGTAIV.exe)
        try:
            with os.scandir(str(idir)) as it:
                for entry in sorted(it, key=lambda e: e.name.casefold()):
                    if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".exe"):
                        low = entry.name.lower()
                        if not any(bad in low for bad in _SKIP_EXE_SUBSTRINGS):
                            _add(Path(entry.path))
        except OSError:
            pass

    return found


def _find_cached_icon(paths: RuntimePaths, game_id: str) -> Path | None:
    slug = safe_game_slug(game_id)
    for ext in (".png", ".jpg", ".webp"):
        cand = paths.icons_cache_dir / f"{slug}{ext}"
        if _valid_local_image(cand):
            return cand
    return None


def _find_steam_local_icon(appid: int, steam_roots: list[Path]) -> Path | None:
    app_str = str(appid)
    for sroot in steam_roots:
        lc = sroot / "appcache" / "librarycache" / app_str
        if not lc.is_dir():
            continue
        for fname in ("icon.jpg", "icon.png", "logo.png"):
            direct = lc / fname
            if _valid_local_image(direct):
                return direct
            try:
                for sub in sorted(lc.iterdir()):
                    if sub.is_dir() and not sub.is_symlink():
                        nested = sub / fname
                        if _valid_local_image(nested):
                            return nested
            except OSError:
                pass
    return None


def resolve_game_icon(
    game: DiscoveredGame,
    cfg: dict[str, Any],
    paths: RuntimePaths,
    *,
    extract_icons: bool = True,
) -> dict[str, str]:
    """Return {'kind': 'file'|'none', 'path': '...'} for a game's square application icon."""
    # 1. Explicit per-game override in config.json
    overrides = cfg.get("gameOverrides", {}).get(game.game_id) or {}
    icon_override = str(overrides.get("iconPath") or "").strip()
    if icon_override:
        p = Path(icon_override)
        if _valid_local_image(p):
            return {"kind": "file", "path": str(p)}

    # 2. Cached extracted icon
    cached = _find_cached_icon(paths, game.game_id)
    if cached is not None:
        return {"kind": "file", "path": str(cached)}

    # 3. Extract embedded icon directly from the game's Windows .exe PE resources (offline!)
    if extract_icons:
        slug = safe_game_slug(game.game_id)
        for exe_path in _candidate_game_executables(game):
            png_bytes = extract_pe_icon_png(exe_path)
            if png_bytes is not None:
                written = _write_cache_atomic(paths.icons_cache_dir, slug, ".png", png_bytes)
                if written is not None:
                    return {"kind": "file", "path": str(written)}

    # 4. Local Steam icon cache if present
    if game.steam_app_id is not None:
        win_mount = Path(cfg["windows"]["osMount"])
        steam_roots = [Path(cfg["omarchy"]["steamRoot"])]
        win_steam = resolve_case_insensitive_path(win_mount / "Program Files (x86)" / "Steam", anchor=win_mount)
        if win_steam.is_dir():
            steam_roots.append(win_steam)
        hit = _find_steam_local_icon(game.steam_app_id, steam_roots)
        if hit is not None:
            return {"kind": "file", "path": str(hit)}

    return {"kind": "none", "path": ""}


def _find_heroic_local_cover(game: DiscoveredGame, cfg: dict[str, Any]) -> Path | None:
    """Resolve local Heroic cached artwork from ~/.config/heroic/images-cache/."""
    heroic_root = Path(cfg.get("omarchy", {}).get("heroicConfigRoot") or "")
    images_cache = heroic_root / "images-cache"
    if not images_cache.is_dir():
        return None

    app_name = str((game.launch or {}).get("appName") or game.epic_app_name or (str(game.gog_id) if game.gog_id else ""))
    if not app_name:
        return None

    art_urls: list[str] = []

    def _collect_urls(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        for key in ("art_cover", "art_square", "art_logo", "art_background"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                art_urls.append(val.strip())

    # Check Heroic GOG store_cache, Legendary metadata, and Sideload library for art URLs
    meta_files = [
        heroic_root / "store_cache" / "gog_library.json",
        heroic_root / "store_cache" / "legendary_library.json",
        heroic_root / "sideload_apps" / "library.json",
        heroic_root / "legendaryConfig" / "legendary" / "metadata" / f"{app_name}.json",
    ]
    for mf in meta_files:
        if not mf.is_file():
            continue
        try:
            data = json.loads(read_file_bounded(mf, MAX_HEROIC_META_BYTES).decode("utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, Exception):
            continue
        if isinstance(data, dict):
            if isinstance(data.get("games"), list):
                for item in data["games"]:
                    if isinstance(item, dict) and str(item.get("app_name") or item.get("appName") or "") == app_name:
                        _collect_urls(item)
            elif isinstance(data.get("library"), list):
                for item in data["library"]:
                    if isinstance(item, dict) and str(item.get("app_name") or item.get("appName") or "") == app_name:
                        _collect_urls(item)
            elif isinstance(data.get("metadata"), dict):
                # Legendary metadata JSON embeds keyImages list
                for ki in data["metadata"].get("keyImages") or []:
                    if isinstance(ki, dict) and isinstance(ki.get("url"), str):
                        art_urls.append(ki["url"].strip())
            else:
                _collect_urls(data)

    for url in art_urls:
        # Local file path directly stored in art_cover
        if url.startswith("/") and _valid_local_image(Path(url)):
            return Path(url)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        for cand in (
            images_cache / digest,
            images_cache / f"{digest}.jpg",
            images_cache / f"{digest}.png",
            images_cache / f"{digest}.webp",
        ):
            if _valid_local_image(cand):
                return cand

    # Fallback: direct filename match by app_name inside images-cache
    for ext in ("", ".jpg", ".png", ".webp"):
        cand = images_cache / f"{app_name}{ext}"
        if _valid_local_image(cand):
            return cand

    return None


def _find_steam_local_cover(appid: int, steam_roots: list[Path]) -> Path | None:
    app_str = str(appid)
    # 1. Custom vertical user grids: userdata/<uid>/config/grid/<appid>p.{png,jpg,webp}
    for sroot in steam_roots:
        ud = sroot / "userdata"
        if ud.is_dir():
            for user_dir in sorted(ud.iterdir()):
                grid = user_dir / "config" / "grid"
                if not grid.is_dir():
                    continue
                for ext in (".png", ".jpg", ".jpeg", ".webp"):
                    cand = grid / f"{app_str}p{ext}"
                    if _valid_local_image(cand):
                        return cand

    # 2. Modern SHA-1 subdir librarycache/<appid>/<sha1>/library_capsule.jpg + legacy library_600x900.jpg
    preferred_names = ("library_capsule.jpg", "library_600x900.jpg", "library_header.jpg", "header.jpg")
    for sroot in steam_roots:
        lc = sroot / "appcache" / "librarycache"
        if not lc.is_dir():
            continue
        app_dir = lc / app_str
        if app_dir.is_dir():
            for target_name in preferred_names:
                direct = app_dir / target_name
                if _valid_local_image(direct):
                    return direct
                # Check 1-level SHA-1 hash subdirectories (verified on Steam 2026 layout)
                for sub in sorted(app_dir.iterdir()):
                    if sub.is_dir() and not sub.is_symlink():
                        nested = sub / target_name
                        if _valid_local_image(nested):
                            return nested
        # Legacy flat naming: <appid>_library_600x900.jpg
        for suffix in ("_library_600x900.jpg", "_header.jpg"):
            flat = lc / f"{app_str}{suffix}"
            if _valid_local_image(flat):
                return flat

    return None


def _find_cached_cover(paths: RuntimePaths, game_id: str) -> Path | None:
    slug = safe_game_slug(game_id)
    for ext in (".jpg", ".png", ".webp"):
        cand = paths.covers_cache_dir / f"{slug}{ext}"
        if _valid_local_image(cand):
            return cand
    return None


def _download_bounded_image(url: str, allowed_host_suffix: str, timeout: int = 5) -> tuple[bytes, str] | None:
    if not _host_matches_allowed(url, allowed_host_suffix, exact=False):
        return None
    deadline = time.monotonic() + max(5.0, float(timeout) * 2.0)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SaveSync/1.0 (Omarchy)"}, method="GET")
        with _safe_urlopen(req, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    return None
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_COVER_BYTES:
                    return None
                chunks.append(chunk)
            img_bytes = b"".join(chunks)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    ext = _detect_image_ext(img_bytes)
    if ext is None:
        return None
    return img_bytes, ext


def _fetch_steam_cdn_cover(
    appid: int,
    paths: RuntimePaths,
    game_id: str,
    timeout: int = 5,
) -> Path | None:
    """Fetch official Steam library cover from public Steam CDN (zero API key required)."""
    app_int = int(appid)
    if app_int <= 0:
        return None
    slug = safe_game_slug(game_id)
    for filename in STEAM_CDN_CANDIDATES:
        url = f"{STEAM_CDN_BASE}/{app_int}/{filename}"
        got = _download_bounded_image(url, "steamstatic.com", timeout=timeout)
        if got is not None:
            img_bytes, ext = got
            written = _write_cache_atomic(paths.covers_cache_dir, slug, ext, img_bytes)
            if written is not None:
                return written
    return None


def _fetch_steamgriddb_cover(
    game: DiscoveredGame,
    paths: RuntimePaths,
    api_key: str,
    timeout: int = 5,
) -> Path | None:
    """Bounded HTTPS lookup on SteamGridDB v2 when the user configured an API key."""
    if not api_key:
        return None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "SaveSync/1.0 (Omarchy)",
        "Accept": "application/json",
    }

    def _api_get(url: str) -> dict[str, Any] | None:
        if not _host_matches_allowed(url, "www.steamgriddb.com", exact=True):
            return None
        if not url.startswith("https://www.steamgriddb.com/api/v2/"):
            return None
        if "\r" in api_key or "\n" in api_key:
            return None
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with _safe_urlopen(req, timeout=timeout) as resp:
                raw = resp.read(MAX_API_JSON_BYTES + 1)
            if len(raw) > MAX_API_JSON_BYTES:
                return None
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return None

    grids_resp: dict[str, Any] | None = None
    if game.steam_app_id is not None:
        grids_resp = _api_get(
            f"{STEAMGRIDDB_API_BASE}/grids/steam/{int(game.steam_app_id)}?dimensions=600x900&nsfw=false&humor=false"
        )
    if not grids_resp or not grids_resp.get("data"):
        encoded = urllib.parse.quote(game.title[:120], safe="")
        search = _api_get(f"{STEAMGRIDDB_API_BASE}/search/autocomplete/{encoded}")
        if search and isinstance(search.get("data"), list) and search["data"]:
            sgdb_id = search["data"][0].get("id")
            if isinstance(sgdb_id, int):
                grids_resp = _api_get(
                    f"{STEAMGRIDDB_API_BASE}/grids/game/{sgdb_id}?dimensions=600x900&nsfw=false&humor=false"
                )

    if not grids_resp or not isinstance(grids_resp.get("data"), list) or not grids_resp["data"]:
        return None

    img_url = str(grids_resp["data"][0].get("url") or "")
    got = _download_bounded_image(img_url, "steamgriddb.com", timeout=timeout)
    if got is None:
        return None
    img_bytes, ext = got
    return _write_cache_atomic(paths.covers_cache_dir, safe_game_slug(game.game_id), ext, img_bytes)


def resolve_cover_art(
    game: DiscoveredGame,
    cfg: dict[str, Any],
    paths: RuntimePaths,
    *,
    fetch_remote: bool = False,
    icon_info: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return {'kind': 'file'|'icon'|'generated', 'path': '...'}."""
    # 1. Explicit manual override (from manualGames or gameOverrides)
    overrides = cfg.get("gameOverrides", {}).get(game.game_id) or {}
    override_path = str(game.cover_override or overrides.get("coverPath") or "").strip()
    if override_path:
        p = Path(override_path)
        if _valid_local_image(p):
            return {"kind": "file", "path": str(p)}

    # 2. Local Steam library cache (Omarchy + Windows Steam root if available)
    if game.steam_app_id is not None:
        win_mount = Path(cfg["windows"]["osMount"])
        steam_roots = [Path(cfg["omarchy"]["steamRoot"])]
        win_steam = resolve_case_insensitive_path(win_mount / "Program Files (x86)" / "Steam", anchor=win_mount)
        if win_steam.is_dir():
            steam_roots.append(win_steam)
        hit = _find_steam_local_cover(game.steam_app_id, steam_roots)
        if hit is not None:
            return {"kind": "file", "path": str(hit)}

    # 2b. Local Heroic image cache (~/.config/heroic/images-cache/)
    if game.game_id.startswith("heroic:") or game.epic_app_name or game.gog_id is not None:
        heroic_hit = _find_heroic_local_cover(game, cfg)
        if heroic_hit is not None:
            return {"kind": "file", "path": str(heroic_hit)}

    # 3. Cached cover from prior Steam CDN or SteamGridDB fetch
    cached = _find_cached_cover(paths, game.game_id)
    if cached is not None:
        return {"kind": "file", "path": str(cached)}

    # 4. Remote cover fetch (Steam public CDN requires no API key; SteamGridDB optional)
    if fetch_remote:
        if game.steam_app_id is not None:
            cdn_hit = _fetch_steam_cdn_cover(game.steam_app_id, paths, game.game_id)
            if cdn_hit is not None:
                return {"kind": "file", "path": str(cdn_hit)}
        api_key = str(cfg.get("artwork", {}).get("steamGridDbApiKey") or "").strip()
        if api_key:
            fetched = _fetch_steamgriddb_cover(game, paths, api_key)
            if fetched is not None:
                return {"kind": "file", "path": str(fetched)}

    # 5. Embedded .exe / local game icon rendered inside styled poster card (no ugly stretching!)
    if icon_info and icon_info.get("kind") == "file" and icon_info.get("path"):
        return {"kind": "icon", "path": icon_info["path"]}

    # 6. Deterministic title tile rendered in QML
    return {"kind": "generated", "path": ""}
