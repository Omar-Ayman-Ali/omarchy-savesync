"""Unprivileged Windows drive health checks, path confinement, symlink & Win32 guards."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Active Windows hibernation / Fast Startup signatures at offset 0 of hiberfil.sys
HIBER_ACTIVE_SIGNATURES = (b"HIBR", b"hibr", b"WAKE", b"RSTR")

# Non-user directories inside <win_os>/Users/ excluded from Windows profile auto-detection
SYSTEM_WIN_USER_DIRS = frozenset(
    {
        "public",
        "default",
        "default user",
        "all users",
        "defaultuser0",
    }
)

NTFS_FS_TYPES = frozenset({"ntfs3", "ntfs", "fuseblk"})
MAX_LSBLK_BYTES = 2 * 1024 * 1024

# Standard Wine/Proton and Windows profile alias symlinks permitted ONLY above a game's save root
ALLOWED_PROFILE_ALIAS_NAMES = frozenset(
    {
        "pfx",
        "my documents",
        "application data",
        "local settings",
        "all users",
        "default user",
        "my music",
        "my pictures",
        "my videos",
    }
)

WIN32_RESERVED_BASENAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

WIN32_FORBIDDEN_CHARS = set('<>:"|?*\\')


@dataclass
class MountEntry:
    mount_point: str
    fs_type: str
    mount_options: set[str]
    super_options: set[str]
    source: str

    @property
    def is_read_only(self) -> bool:
        return "ro" in self.mount_options or "ro" in self.super_options


@dataclass
class DriveStatus:
    uuid: str
    device: str
    mount_point: str
    state: str
    writable: bool
    reason_code: str
    reason_text: str
    user_profile_found: bool
    user_name: str = ""
    detected_profiles: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "device": self.device,
            "mountPoint": self.mount_point,
            "state": self.state,
            "writable": self.writable,
            "reasonCode": self.reason_code,
            "reasonText": self.reason_text,
            "userProfileFound": self.user_profile_found,
            "userName": self.user_name,
            "detectedProfiles": list(self.detected_profiles),
            "warnings": list(self.warnings),
        }


def _unescape_mountinfo_field(raw: str) -> str:
    """Decode octal escapes used by Linux /proc/self/mountinfo (e.g. \\040 -> space)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 3 < n and all(c in "01234567" for c in raw[i + 1 : i + 4]):
            out.append(chr(int(raw[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(raw[i])
            i += 1
    return "".join(out)


def parse_mountinfo(mountinfo_path: str | Path = "/proc/self/mountinfo") -> list[MountEntry]:
    entries: list[MountEntry] = []
    try:
        lines = Path(mountinfo_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return entries

    for line in lines:
        parts = line.split(" - ", 1)
        if len(parts) != 2:
            continue
        left = parts[0].split(" ")
        right = parts[1].split(" ")
        if len(left) < 6 or len(right) < 3:
            continue
        mount_point = _unescape_mountinfo_field(left[4])
        mount_opts = set(left[5].split(",")) if left[5] else set()
        fs_type = right[0]
        source = _unescape_mountinfo_field(right[1])
        super_opts = set(right[2].split(",")) if right[2] else set()
        entries.append(
            MountEntry(
                mount_point=mount_point,
                fs_type=fs_type,
                mount_options=mount_opts,
                super_options=super_opts,
                source=source,
            )
        )
    return entries


def find_mount_for_point(
    mount_point: str | Path,
    entries: list[MountEntry],
) -> tuple[MountEntry | None, bool]:
    """Return (real_fs_entry, has_autofs_stub) for an exact mount point."""
    target = os.path.normpath(str(mount_point))
    real_entry: MountEntry | None = None
    has_autofs = False
    for entry in entries:
        if os.path.normpath(entry.mount_point) != target:
            continue
        if entry.fs_type == "autofs":
            has_autofs = True
        else:
            real_entry = entry
    return real_entry, has_autofs


def query_lsblk_devices() -> list[dict[str, Any]]:
    """Run pinned /usr/bin/lsblk --json without shell interpolation with a bounded output cap."""
    lsblk_bin = "/usr/bin/lsblk" if os.access("/usr/bin/lsblk", os.X_OK) else shutil.which("lsblk")
    if not lsblk_bin:
        return []
    try:
        proc = subprocess.Popen(
            [lsblk_bin, "--json", "-o", "NAME,PATH,UUID,FSTYPE,LABEL,MOUNTPOINT,PARTTYPENAME"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            close_fds=True,
        )
    except OSError:
        return []

    raw_bytes = b""
    try:
        assert proc.stdout is not None
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_LSBLK_BYTES:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_LSBLK_BYTES:
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.wait(timeout=2)
                return []
            chunks.append(chunk)
        proc.wait(timeout=5)
        if proc.returncode != 0:
            return []
        raw_bytes = b"".join(chunks)
    except (OSError, subprocess.SubprocessError):
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=2)
        return []
    finally:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()

    if not raw_bytes.strip():
        return []
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    flat: list[dict[str, Any]] = []

    def _walk(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            flat.append(node)
            children = node.get("children")
            if isinstance(children, list):
                _walk(children)

    devices = data.get("blockdevices")
    if isinstance(devices, list):
        _walk(devices)
    return flat


def _find_child_ci(parent: Path, name: str) -> Path | None:
    """Case-insensitively locate a direct child directory/entry under parent without following symlinks."""
    try:
        with os.scandir(str(parent)) as it:
            for entry in it:
                if entry.name.casefold() == name.casefold():
                    return Path(entry.path)
    except OSError:
        return None
    return None


def _is_windows_os_root(mount_path: Path) -> bool:
    """Return True if mount_path contains both Windows/System32 and Users/ directories."""
    win_dir = _find_child_ci(mount_path, "Windows")
    users_dir = _find_child_ci(mount_path, "Users")
    if not (win_dir and users_dir):
        return False
    try:
        if not (win_dir.is_dir() and not win_dir.is_symlink()):
            return False
        if not (users_dir.is_dir() and not users_dir.is_symlink()):
            return False
    except OSError:
        return False
    sys32 = _find_child_ci(win_dir, "System32")
    return bool(sys32 and sys32.is_dir() and not sys32.is_symlink())


def detect_windows_profiles(mount_path: Path) -> list[str]:
    """Return sorted non-system Windows user profile directory names under <mount_path>/Users/."""
    users_dir = _find_child_ci(mount_path, "Users")
    if users_dir is None or users_dir.is_symlink() or not users_dir.is_dir():
        return []
    profiles: list[str] = []
    try:
        with os.scandir(str(users_dir)) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    continue
                if entry.name.casefold() in SYSTEM_WIN_USER_DIRS:
                    continue
                profiles.append(entry.name)
    except OSError:
        return []
    return sorted(profiles, key=str.casefold)


def _find_user_profile_dir(mount_path: Path, user_name: str) -> tuple[bool, str]:
    """Check if <mount_path>/Users/<user_name> exists as a real directory (case-insensitive)."""
    if not user_name:
        return (False, "")
    users_dir = _find_child_ci(mount_path, "Users")
    if users_dir is None or users_dir.is_symlink() or not users_dir.is_dir():
        return (False, "")
    match = _find_child_ci(users_dir, user_name)
    if match is None:
        return (False, "")
    try:
        st = os.lstat(str(match))
        if stat.S_ISDIR(st.st_mode):
            return (True, match.name)
    except OSError:
        pass
    return (False, "")


def resolve_effective_windows_config(
    cfg: dict[str, Any],
    *,
    allow_test_fs: bool = False,
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    lsblk_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Return an effective copy of cfg with auto-detected Windows osMount, osUuid, userName, and extraMounts.

    Never mutates the caller's dict or writes config.json.
    """
    win_cfg = dict(cfg.get("windows") or {})
    os_mount = str(win_cfg.get("osMount") or "/mnt/win-os")
    os_uuid = str(win_cfg.get("osUuid") or "")
    user_name = str(win_cfg.get("userName") or "")
    extra_mounts = [str(m) for m in (win_cfg.get("extraMounts") or []) if str(m).strip()]

    entries = [] if allow_test_fs else parse_mountinfo(mountinfo_path)
    ntfs_entries = [e for e in entries if e.fs_type in NTFS_FS_TYPES]

    # Auto-detect mounted Windows OS volume when osUuid is empty and configured osMount is not a mounted OS root
    if not allow_test_fs and not os_uuid:
        cfg_entry, cfg_autofs = find_mount_for_point(os_mount, entries)
        cfg_is_win_os = cfg_entry is not None and cfg_entry.fs_type in NTFS_FS_TYPES and _is_windows_os_root(Path(os_mount))
        if not cfg_is_win_os and not cfg_autofs:
            for e in ntfs_entries:
                if _is_windows_os_root(Path(e.mount_point)):
                    os_mount = e.mount_point
                    break

    # Populate osUuid from lsblk if empty and mount source matches a known block device
    if not allow_test_fs and not os_uuid:
        mount_entry, _ = find_mount_for_point(os_mount, entries)
        if mount_entry is not None and mount_entry.source:
            lsblk_provider = lsblk_fn or query_lsblk_devices
            for dev in lsblk_provider():
                dev_path = str(dev.get("path") or f"/dev/{dev.get('name', '')}")
                if dev_path == mount_entry.source and dev.get("uuid"):
                    os_uuid = str(dev["uuid"])
                    break

    # Auto-detect single Windows user profile when userName is empty
    mount_path = Path(os_mount)
    detected_profiles: list[str] = []
    if mount_path.is_dir():
        detected_profiles = detect_windows_profiles(mount_path)
        if not user_name and len(detected_profiles) == 1:
            user_name = detected_profiles[0]

    # Auto-detect extra mounted NTFS volumes when extraMounts is empty
    if not allow_test_fs and not extra_mounts:
        norm_os = os.path.normpath(os_mount)
        seen: set[str] = set()
        for e in ntfs_entries:
            mp = os.path.normpath(e.mount_point)
            if mp != norm_os and mp not in seen:
                seen.add(mp)
                extra_mounts.append(mp)

    effective = dict(cfg)
    effective["windows"] = {
        **win_cfg,
        "osMount": os_mount,
        "osUuid": os_uuid,
        "userName": user_name,
        "extraMounts": extra_mounts,
        "_detectedProfiles": detected_profiles,
    }
    return effective


def inspect_hiberfile(mount_point: Path) -> tuple[str, str]:
    """Check <mount_point>/hiberfil.sys case-insensitively using O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC.

    Returns (status, detail):
      - ("absent", "")
      - ("hibernated", reason_text)
      - ("dormant", warning_text)
    """
    hiber_path = _find_child_ci(mount_point, "hiberfil.sys")
    if hiber_path is None:
        # Distinguish unreadable mount_point from absent hiberfil.sys
        try:
            with os.scandir(str(mount_point)):
                pass
        except OSError as exc:
            return ("hibernated", f"Unable to inspect {mount_point} for hiberfil.sys: {exc}")
        return ("absent", "")

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(hiber_path), open_flags)
    except OSError as exc:
        return (
            "hibernated",
            f"hiberfil.sys is present at {hiber_path} and could not be verified ({exc}); refusing writes.",
        )

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ("hibernated", f"Unexpected non-regular hiberfil.sys at {hiber_path}.")
        with contextlib.suppress(OSError):
            os.set_blocking(fd, True)
        header = os.read(fd, 4096)
    except OSError as exc:
        return (
            "hibernated",
            f"hiberfil.sys is present at {hiber_path} and could not be verified ({exc}); refusing writes.",
        )
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)

    if len(header) >= 4 and header[:4] in HIBER_ACTIVE_SIGNATURES:
        sig = header[:4].decode("ascii", errors="replace")
        return (
            "hibernated",
            f"Windows Fast Startup / hibernation image detected ({hiber_path} header={sig!r}). "
            "Boot Windows and run 'powercfg /h off' in an Administrator terminal before syncing.",
        )
    if any(b != 0 for b in header[:64]):
        return (
            "hibernated",
            f"Non-zero hiberfil.sys header detected at {hiber_path}. "
            "Boot Windows and run 'powercfg /h off' before writing to the Windows drive.",
        )
    return (
        "dormant",
        "hiberfil.sys exists with a zeroed header (hibernation enabled in Windows, last shutdown was clean). "
        "Running 'powercfg /h off' in Windows is still recommended.",
    )


def _probe_ntfs_mount(
    os_mount: str,
    *,
    allow_test_fs: bool,
    mountinfo_path: str | Path,
    statvfs_fn: Callable[[str], Any] | None,
    label: str = "Windows partition",
) -> tuple[bool, bool, str, str, str, str, list[str]]:
    """Shared NTFS mount health probe used by check_windows_drive & check_secondary_windows_mount.

    Returns `(available, writable, state, reason_code, reason_text, detected_source, warnings)`.
    """
    mount_path = Path(os_mount)
    statvfs_provider = statvfs_fn or os.statvfs

    if not mount_path.exists():
        return (False, False, "unmounted", "unmounted", f"Windows mount point {os_mount} does not exist.", "", [])

    mount_entry: MountEntry | None = None
    detected_source = ""
    if not allow_test_fs:
        entries = parse_mountinfo(mountinfo_path)
        mount_entry, has_autofs = find_mount_for_point(os_mount, entries)
        if mount_entry is None and has_autofs:
            try:
                os.listdir(os_mount)
            except OSError as exc:
                if exc.errno in (errno.ENODEV, errno.EIO, errno.EINVAL, errno.ENXIO):
                    return (
                        False,
                        False,
                        "volume_dirty",
                        "volume_dirty_or_unmountable",
                        f"Windows NTFS volume at {os_mount} failed to mount ({exc.strerror}). "
                        "The NTFS volume is likely dirty (scheduled for chkdsk) or hibernated. "
                        "Boot Windows and run 'chkdsk C: /f' and 'powercfg /h off'.",
                        "",
                        [],
                    )
                return (
                    False,
                    False,
                    "unmounted",
                    "automount_failed",
                    f"Failed to access Windows automount at {os_mount}: {exc}",
                    "",
                    [],
                )
            entries = parse_mountinfo(mountinfo_path)
            mount_entry, _ = find_mount_for_point(os_mount, entries)

        if mount_entry is None:
            return (False, False, "unmounted", "unmounted", f"{label} is not mounted at {os_mount}.", "", [])

        # Ensure os_mount is a separate mounted device, never an unmounted dir on the Linux root FS
        try:
            st_mount = os.stat(os_mount)
            st_parent = os.stat(str(mount_path.parent))
            if st_mount.st_dev == st_parent.st_dev:
                return (
                    False,
                    False,
                    "unmounted",
                    "unmounted_same_device",
                    f"{os_mount} is on the root filesystem (not a mounted Windows partition).",
                    "",
                    [],
                )
        except OSError as exc:
            return (False, False, "unmounted", "stat_failed", f"Unable to stat {os_mount}: {exc}", "", [])

        detected_source = mount_entry.source
        if mount_entry.fs_type not in NTFS_FS_TYPES:
            return (
                False,
                False,
                "unmounted",
                "unexpected_fstype",
                f"{os_mount} has unexpected filesystem type {mount_entry.fs_type!r}.",
                detected_source,
                [],
            )

    hiber_state, hiber_msg = inspect_hiberfile(mount_path)
    if hiber_state == "hibernated":
        return (False, False, "windows_hibernated", "windows_hibernated", hiber_msg, detected_source, [])

    warnings: list[str] = [hiber_msg] if hiber_state == "dormant" else []

    is_ro = False
    if mount_entry is not None and mount_entry.is_read_only:
        is_ro = True
    else:
        try:
            vfs = statvfs_provider(os_mount)
            if bool(vfs.f_flag & getattr(os, "ST_RDONLY", 1)):
                is_ro = True
        except OSError:
            is_ro = True

    if not is_ro and not os.access(os_mount, os.W_OK):
        is_ro = True

    if is_ro:
        return (
            True,
            False,
            "read_only",
            "windows_read_only",
            f"Windows drive at {os_mount} is mounted read-only; writing to Windows is disabled.",
            detected_source,
            warnings,
        )

    return (True, True, "ready_rw", "ok", "Windows drive ready", detected_source, warnings)


def check_windows_drive(
    cfg: dict[str, Any],
    *,
    allow_test_fs: bool = False,
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    lsblk_fn: Callable[[], list[dict[str, Any]]] | None = None,
    statvfs_fn: Callable[[str], Any] | None = None,
) -> DriveStatus:
    """Run all non-root Windows OS volume safety checks and profile validation (SYNC_SPEC.md §3)."""
    eff_cfg = resolve_effective_windows_config(
        cfg,
        allow_test_fs=allow_test_fs,
        mountinfo_path=mountinfo_path,
        lsblk_fn=lsblk_fn,
    )
    win_cfg = eff_cfg.get("windows", {})
    os_mount = str(win_cfg.get("osMount") or "/mnt/win-os")
    os_uuid = str(win_cfg.get("osUuid") or "")
    configured_user = str((cfg.get("windows") or {}).get("userName") or "")
    win_user = str(win_cfg.get("userName") or "")
    mount_path = Path(os_mount)

    lsblk_provider = lsblk_fn or query_lsblk_devices
    detected_device = ""

    # Step 1: Block-device & BitLocker check
    if not allow_test_fs and os_uuid:
        for dev in lsblk_provider():
            if str(dev.get("uuid") or "").casefold() == os_uuid.casefold():
                detected_device = str(dev.get("path") or f"/dev/{dev.get('name', '')}")
                fstype = str(dev.get("fstype") or "")
                if fstype.casefold() == "bitlocker":
                    return DriveStatus(
                        uuid=os_uuid,
                        device=detected_device,
                        mount_point=os_mount,
                        state="bitlocker_locked",
                        writable=False,
                        reason_code="bitlocker_locked",
                        reason_text=(
                            f"Windows partition {detected_device} is locked with BitLocker. "
                            "SaveSync never stores recovery keys and will not write."
                        ),
                        user_profile_found=False,
                    )
                if fstype.casefold() == "crypto_luks" and not dev.get("children"):
                    return DriveStatus(
                        uuid=os_uuid,
                        device=detected_device,
                        mount_point=os_mount,
                        state="bitlocker_locked",
                        writable=False,
                        reason_code="volume_encrypted_locked",
                        reason_text=f"Windows partition {detected_device} is encrypted and locked.",
                        user_profile_found=False,
                    )
                break

    # Step 2-4: Shared NTFS mount, hibernation, and read-only probe
    avail, writable, state, reason_code, reason_text, probed_src, warnings = _probe_ntfs_mount(
        os_mount,
        allow_test_fs=allow_test_fs,
        mountinfo_path=mountinfo_path,
        statvfs_fn=statvfs_fn,
    )
    if not detected_device:
        detected_device = probed_src

    if not avail:
        return DriveStatus(
            uuid=os_uuid,
            device=detected_device,
            mount_point=os_mount,
            state=state,
            writable=False,
            reason_code=reason_code,
            reason_text=reason_text,
            user_profile_found=False,
            warnings=warnings,
        )

    # Step 5: Windows user profile safety gate — NEVER write if profile is missing or ambiguous!
    detected_profiles = detect_windows_profiles(mount_path)
    if configured_user:
        found, canonical_user = _find_user_profile_dir(mount_path, configured_user)
        if not found:
            return DriveStatus(
                uuid=os_uuid,
                device=detected_device,
                mount_point=os_mount,
                state="profile_missing",
                writable=False,
                reason_code="profile_missing",
                reason_text=(
                    f"Configured Windows profile '{configured_user}' was not found under {os_mount}/Users/. "
                    "Run 'savesync setup --write' to select an existing Windows user profile."
                ),
                user_profile_found=False,
                user_name=configured_user,
                detected_profiles=detected_profiles,
                warnings=warnings,
            )
        win_user = canonical_user
    else:
        if len(detected_profiles) == 0:
            return DriveStatus(
                uuid=os_uuid,
                device=detected_device,
                mount_point=os_mount,
                state="profile_missing",
                writable=False,
                reason_code="profile_missing",
                reason_text=(
                    f"No Windows user profile found under {os_mount}/Users/. "
                    "Verify the Windows OS mount or run 'savesync setup --write'."
                ),
                user_profile_found=False,
                detected_profiles=[],
                warnings=warnings,
            )
        if len(detected_profiles) > 1:
            return DriveStatus(
                uuid=os_uuid,
                device=detected_device,
                mount_point=os_mount,
                state="profile_ambiguous",
                writable=False,
                reason_code="profile_ambiguous",
                reason_text=(
                    f"Multiple Windows user profiles found under {os_mount}/Users/ ({', '.join(detected_profiles)}). "
                    "Run 'savesync setup --win-user <name> --write' to choose which profile to sync."
                ),
                user_profile_found=False,
                detected_profiles=detected_profiles,
                warnings=warnings,
            )
        win_user = detected_profiles[0]

    return DriveStatus(
        uuid=os_uuid,
        device=detected_device,
        mount_point=os_mount,
        state=state,
        writable=writable,
        reason_code=reason_code,
        reason_text=reason_text,
        user_profile_found=True,
        user_name=win_user,
        detected_profiles=detected_profiles,
        warnings=warnings,
    )


def check_secondary_windows_mount(
    mount_point: str | Path,
    *,
    allow_test_fs: bool = False,
    mountinfo_path: str | Path = "/proc/self/mountinfo",
    statvfs_fn: Callable[[str], Any] | None = None,
) -> tuple[bool, bool, str, str]:
    """Verify a secondary Windows NTFS mount (e.g. /mnt/win-games) is actually mounted and check writability.

    Returns (available, writable, reason_code, reason_text).
    Never permits writing into an unmounted mountpoint directory sitting on the Linux root filesystem.
    """
    avail, writable, _state, reason_code, reason_text, _src, _warnings = _probe_ntfs_mount(
        str(mount_point),
        allow_test_fs=allow_test_fs,
        mountinfo_path=mountinfo_path,
        statvfs_fn=statvfs_fn,
        label="Windows secondary partition",
    )
    return (avail, writable, reason_code, reason_text)


def _existing_ancestor_realpath(path: Path) -> Path:
    norm = Path(os.path.normpath(str(path)))
    parts: list[str] = []
    cur = norm
    while not cur.exists() and not cur.is_symlink():
        if cur == cur.parent:
            break
        parts.append(cur.name)
        cur = cur.parent
    resolved = Path(os.path.realpath(str(cur)))
    for part in reversed(parts):
        resolved = resolved / part
    return resolved


def is_shared_storage(windows_path: Path, omarchy_path: Path) -> bool:
    """Return True if windows_path and omarchy_path resolve to the exact same physical location."""
    if windows_path.exists() and omarchy_path.exists():
        try:
            st_w = os.stat(str(windows_path))
            st_l = os.stat(str(omarchy_path))
            if (st_w.st_dev, st_w.st_ino) == (st_l.st_dev, st_l.st_ino):
                return True
        except OSError:
            pass
    return _existing_ancestor_realpath(windows_path) == _existing_ancestor_realpath(omarchy_path)


def are_paths_overlapping(windows_path: Path, omarchy_path: Path) -> bool:
    """Return True if one save path is strictly nested inside the other (would cause recursive copy bomb)."""
    real_w = _existing_ancestor_realpath(windows_path)
    real_l = _existing_ancestor_realpath(omarchy_path)
    if real_w == real_l:
        return False
    try:
        real_w.relative_to(real_l)
        return True
    except ValueError:
        pass
    try:
        real_l.relative_to(real_w)
        return True
    except ValueError:
        return False


def check_save_root_safety(
    save_root: Path,
    confinement_root: Path,
    *,
    is_file_target: bool = False,
) -> tuple[bool, str, str]:
    """Verify path confinement and strict no-symlink rules (SYNC_SPEC.md §3.5).

    Returns (ok, error_code, error_message).
    """
    if str(save_root) in ("", "/"):
        return (False, "save_root_too_broad", f"Refusing broad root path: {save_root!r}")

    conf_real = Path(os.path.realpath(str(confinement_root)))
    try:
        rel_to_conf = save_root.relative_to(confinement_root)
    except ValueError:
        # Try against realpath of confinement_root as well
        try:
            rel_to_conf = save_root.relative_to(conf_real)
            confinement_root = conf_real
        except ValueError:
            return (
                False,
                "path_outside_confinement",
                f"Save path {save_root} escapes allowed root {confinement_root}.",
            )

    # Walk ancestor components strictly above save_root
    parts = rel_to_conf.parts
    if not parts:
        return (
            False,
            "save_root_too_broad",
            f"Save path {save_root} cannot equal confinement root {confinement_root}.",
        )
    cur = confinement_root
    for idx, part in enumerate(parts):
        if part in ("", ".", ".."):
            return (False, "invalid_path", f"Path traversal component {part!r} in {save_root}.")
        cur = cur / part
        is_final = idx == len(parts) - 1
        try:
            st = os.lstat(str(cur))
        except FileNotFoundError:
            # Non-existent component: safe as long as parent stays confined.
            break
        except OSError as exc:
            return (False, "lstat_failed", f"Unable to inspect {cur}: {exc}")

        if stat.S_ISLNK(st.st_mode):
            target = ""
            try:
                target = os.readlink(str(cur))
            except OSError:
                pass
            if is_final:
                return (
                    False,
                    "symlink_in_save_path",
                    f"Save path {cur} is a symlink (-> {target}). Remove or replace it before syncing.",
                )
            # Ancestor symlink strictly above save root: allow only standard Wine/Windows profile aliases
            # whose resolved realpath stays strictly inside conf_real.
            if part.casefold() not in ALLOWED_PROFILE_ALIAS_NAMES:
                return (
                    False,
                    "symlink_in_save_path",
                    f"Unexpected symlink {cur} (-> {target}) in save path hierarchy.",
                )
            resolved_ancestor = Path(os.path.realpath(str(cur)))
            try:
                resolved_ancestor.relative_to(conf_real)
            except ValueError:
                return (
                    False,
                    "symlink_escapes_root",
                    f"Symlink {cur} (-> {target}) escapes {conf_real}.",
                )

    # Now inspect inside save_root if it exists
    try:
        root_st = os.lstat(str(save_root))
    except FileNotFoundError:
        return (True, "ok", "")
    except OSError as exc:
        return (False, "lstat_failed", f"Unable to inspect {save_root}: {exc}")

    if stat.S_ISLNK(root_st.st_mode):
        target = os.readlink(str(save_root)) if save_root.is_symlink() else ""
        return (
            False,
            "symlink_in_save_path",
            f"Save path {save_root} is a symlink (-> {target}).",
        )

    if is_file_target:
        if not stat.S_ISREG(root_st.st_mode):
            return (
                False,
                "invalid_save_entry",
                f"Expected regular file at {save_root}, found non-regular entry.",
            )
        return (True, "ok", "")

    if not stat.S_ISDIR(root_st.st_mode):
        return (
            False,
            "invalid_save_entry",
            f"Expected directory at {save_root}, found non-directory entry.",
        )

    # Walk the entire directory tree without following symlinks
    stack = [save_root]
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(str(current_dir)) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        return (False, "lstat_failed", f"Unable to inspect {entry.path}: {exc}")
                    if stat.S_ISLNK(st.st_mode):
                        target = ""
                        try:
                            target = os.readlink(entry.path)
                        except OSError:
                            pass
                        return (
                            False,
                            "symlink_in_save_path",
                            f"Symlink detected inside save folder: {entry.path} (-> {target}).",
                        )
                    if entry.name.startswith(".savesync.tmp.") or entry.name.startswith(".savesync.displaced."):
                        if not stat.S_ISREG(st.st_mode):
                            return (
                                False,
                                "invalid_save_entry",
                                f"Unexpected non-regular internal entry inside save folder: {entry.path}.",
                            )
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif not stat.S_ISREG(st.st_mode):
                        return (
                            False,
                            "invalid_save_entry",
                            f"Special non-regular file inside save folder: {entry.path}.",
                        )
        except OSError as exc:
            return (False, "scan_failed", f"Unable to read directory {current_dir}: {exc}")

    return (True, "ok", "")


def validate_windows_filenames(rel_paths: list[str]) -> tuple[bool, str, str]:
    """Validate relative paths for Win32/NTFS legality and case-insensitive collisions."""
    seen_casefold: dict[str, str] = {}
    for rel in rel_paths:
        if not rel or rel.startswith("/") or "\x00" in rel:
            return (False, "invalid_windows_filename", f"Invalid relative path: {rel!r}")
        parts = rel.split("/")
        for seg in parts:
            if seg in ("", ".", ".."):
                return (False, "invalid_windows_filename", f"Illegal path segment {seg!r} in {rel!r}")
            if seg.endswith(" ") or seg.endswith("."):
                return (
                    False,
                    "invalid_windows_filename",
                    f"Windows forbids trailing space or dot in filename: {rel!r}",
                )
            if any(ord(ch) < 0x20 or ch in WIN32_FORBIDDEN_CHARS for ch in seg):
                return (
                    False,
                    "invalid_windows_filename",
                    f"Windows forbids character in filename: {rel!r}",
                )
            stem = seg.split(".", 1)[0].casefold()
            if stem in WIN32_RESERVED_BASENAMES:
                return (
                    False,
                    "invalid_windows_filename",
                    f"Windows reserved device filename {seg!r} in {rel!r}",
                )

        key = rel.casefold()
        if key in seen_casefold and seen_casefold[key] != rel:
            return (
                False,
                "case_collision",
                f"Case-insensitive filename collision for NTFS: {seen_casefold[key]!r} vs {rel!r}",
            )
        seen_casefold[key] = rel

    return (True, "ok", "")
