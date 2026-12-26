# SaveSync (`arslan.savesync`)

Omarchy shell plugin for dual-boot game save synchronization between **Omarchy** (Proton / Wine) and **Windows**, with a fullscreen console-style library overlay, bar widget, and zero-polling backend.

- **Toggle overlay:** `omarchy-shell shell toggle arslan.savesync '{}'` (or left-click the bar icon)
- **Initial setup:** `~/.config/omarchy/plugins/arslan.savesync/bin/savesync setup --write`
- **CLI:** `~/.config/omarchy/plugins/arslan.savesync/bin/savesync --help`
- **Safe preview:** `savesync sync --auto --dry-run`
- **Logs:** `~/.local/state/savesync/logs/savesync.log`
- **Backups (last 10 / game):** `~/.local/state/savesync/backups/<game_slug>/<backup_id>/`

## Safety Guarantees

- SHA-256 baseline comparison (never guesses by dual-boot timestamps).
- Verified pre-write backup + atomic copy + `fsync` + rollback before overwriting anything.
- Blocks writes when Windows is unmounted, read-only, dirty, BitLocker-locked, hibernated (`hiberfil.sys` active image), or missing/ambiguous user profile, when the game is running, or when symlinks / case collisions are detected.
- Never propagates deletions automatically; Steam Cloud games are opt-in; registry saves and native Linux builds are skipped in v1.

## Network Endpoints

No network access happens while idle or during `status`/`sync`/`resolve`/`restore`. Explicit HTTPS-only endpoints (redirects and ambient proxies disabled):
- `https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml` (`scan --refresh-manifest` / UI Refresh; no credentials)
- `https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/<appid>/...` (`scan --fetch-covers` / UI Refresh; no credentials)
- `https://www.steamgriddb.com/api/v2/...` (`scan --fetch-covers` only if `artwork.steamGridDbApiKey` is configured in `0600` `~/.config/savesync/config.json`; sends Bearer key only to `www.steamgriddb.com`)

## Keyboard Shortcuts

`←↑↓→` move · `Enter` play · `S` sync · `Shift+S` sync all · `R` restore backup · `A` add game manually · `F5` rescan/covers · `/` search · `Tab` filter · `Esc` close.

## Recovery & Removing

- **Restore in UI:** Focus a game and press `R` (or click its backup pill).
- **Restore via CLI:** `savesync restore --list -- <game_id>`, then `savesync restore --backup <backup_id> --target omarchy -- <game_id>`.
- **Manual recovery:** Each snapshot under `~/.local/state/savesync/backups/<game_slug>/<backup_id>/` contains `backup-meta.json` (with `originalPath` and SHA-256 hashes) and `files/<root_id>/...`.
- **Removing:** Run `omarchy plugin remove arslan.savesync` (and if optional systemd units were installed, disable/remove `~/.config/systemd/user/savesync-{login,watcher}.service` or run `./scripts/uninstall.sh`). All game saves, backups (`~/.local/state/savesync/`), config (`~/.config/savesync/`), and caches (`~/.cache/savesync/`) survive removal untouched.

License: [MIT](LICENSE).
