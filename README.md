# SaveSync (`arslan.savesync`)

Omarchy shell plugin for dual-boot game save synchronization between **Omarchy** (Proton / Wine) and **Windows**, with a fullscreen console-style library overlay, bar widget, and zero-polling backend.

Everything runs on the Omarchy side by reading and writing mounted Windows partitions directly — **no Windows app is required**.

![SaveSync preview](preview.png)

## Installation

### Via Omarchy CLI

```bash
omarchy plugin add https://github.com/Omar-Ayman-Ali/omarchy-savesync.git --enable
```

### Optional: With Background `systemd` User Units (Login, After-Game & Pre-Shutdown Sync)

```bash
git clone https://github.com/Omar-Ayman-Ali/omarchy-savesync.git
cd omarchy-savesync
./scripts/install.sh
```

Useful installer flags: `--no-enable` (copy unit files without enabling), `--skip-units` (plugin only), `--no-shell` (skip `systemctl` / `omarchy` commands).

`scripts/install.sh` **never** modifies `/etc/fstab`, `~/.config/hypr/`, or any game save folder. Windows `C:` read-write automount and Hyprland blur layer rules (`^omarchy-savesync$`) are strictly manual opt-in steps.

### Quick Start

- **Initial auto-detection / config:** `~/.config/omarchy/plugins/arslan.savesync/bin/savesync setup --write`
- **Toggle overlay:** `omarchy-shell shell toggle arslan.savesync '{}'` (or left-click the bar icon)
- **Safe zero-write preview:** `~/.config/omarchy/plugins/arslan.savesync/bin/savesync sync --auto --dry-run`
- **Sync & Restart into Windows:** Available in the overlay header and right-click bar popup only when `~/.local/bin/reboot-to-windows` exists; cancels reboot on any conflict, running game, blocked drive, or error.
- **CLI help:** `~/.config/omarchy/plugins/arslan.savesync/bin/savesync --help`
- **Logs:** `~/.local/state/savesync/logs/savesync.log`
- **Backups (last 10 / game):** `~/.local/state/savesync/backups/<game_slug>/<backup_id>/`

## External Dependencies

- **Required:** Omarchy (`omarchy-shell`, `omarchy`), system `/usr/bin/python3` with **`python-yaml`** (`PyYAML`). No `pip` packages or virtualenvs needed.
- **Optional:**
  - `python-pillow` or `imagemagick` (`magick`) for decoding Windows DIB `.exe` icons
  - `util-linux` (`lsblk`) for NTFS partition metadata / UUID auto-detection
  - `systemd` (`systemd-inhibit`) and `glib2` (`gdbus`) for login, game-exit, and best-effort pre-shutdown automation
  - `omarchy-notification-send` for plain-text background conflict/error alerts
  - `steam`, `heroic`, or `gtk-launch` for launching games via **PLAY**
  - `~/.local/bin/reboot-to-windows` for the optional **Sync & Restart into Windows** action (button automatically hides when absent)

## Safety Guarantees

- SHA-256 baseline comparison (never guesses by dual-boot timestamps).
- Verified pre-write backup + `dir_fd`-confined displace-and-verify atomic copy (requiring `renameat2(RENAME_NOREPLACE)` for live-file displacement and `renameat2(RENAME_NOREPLACE)` / `linkat` for new-file publish, failing closed when unsupported) + `fsync` + ownership-checked rollback before overwriting or deleting anything.
- Blocks writes when Windows is unmounted, read-only, dirty, BitLocker-locked, hibernated (`hiberfil.sys` active image), or missing/ambiguous user profile, when the game is running, or when symlinks / case collisions are detected.
- Never propagates deletions automatically; Steam Cloud games are opt-in; registry saves and native Linux builds are skipped in v1.
- Never edits `/etc/fstab` or `~/.config/hypr/` automatically.

## Network Endpoints

No network access happens while idle or during `status`/`sync`/`resolve`/`restore`. Explicit HTTPS-only endpoints (redirects and ambient proxies disabled):
- `https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml` (`scan --refresh-manifest` / UI Refresh; no credentials)
- `https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/<appid>/...` (`scan --fetch-covers` / UI Refresh; no credentials)
- `https://www.steamgriddb.com/api/v2/...` (`scan --fetch-covers` only if `artwork.steamGridDbApiKey` is configured in `0600` `~/.config/savesync/config.json`; sends Bearer key only to `www.steamgriddb.com`)

## Keyboard Shortcuts

`←↑↓→` move · `Enter` play · `S` sync · `Shift+S` sync all · `R` restore backup · `A` add game manually · `Delete` remove a manual entry (press twice) · `C` turn off a Steam Cloud override · `F5` rescan/covers · `/` search · `F` / `Shift+F` filter · `Tab` / `Shift+Tab` move between controls · `Esc` close.

## Recovery & Removal

### Backup Recovery
- **In UI:** Focus a game and press `R` (or click its backup pill).
- **Via CLI:** `savesync restore --list -- <game_id>`, then `savesync restore --backup <backup_id> --target omarchy -- <game_id>`.
- **Manual recovery:** Each snapshot under `~/.local/state/savesync/backups/<game_slug>/<backup_id>/` contains `backup-meta.json` (with `originalPath` and SHA-256 hashes) and `files/<root_id>/...`.

### Removal
- **Omarchy CLI:**
  ```bash
  omarchy plugin remove arslan.savesync
  ```
- **If optional `systemd` user units were installed:** run `./scripts/uninstall.sh` from a clone, or disable and remove:
  ```bash
  systemctl --user disable --now savesync-watcher.service savesync-login.service
  rm -f ~/.config/systemd/user/savesync-login.service ~/.config/systemd/user/savesync-watcher.service
  systemctl --user daemon-reload
  ```
- **Preserved data:** All game saves, backups (`~/.local/state/savesync/`), user config (`~/.config/savesync/`), and caches (`~/.cache/savesync/`) survive removal untouched.

## License

[MIT](LICENSE)
