# SaveSync

**Play on Omarchy, reboot into Windows, and carry on from the same save.**

![Sync all updates two games, then a save conflict is resolved by choosing which side to keep](demo.gif)

<sub>The real interface with made-up games and a simulated sync.</sub>

SaveSync is an [Omarchy](https://omarchy.org) plugin for dual-boot PCs. It keeps game saves in step between Omarchy (Proton / Wine) and Windows by reading and writing your Windows drive directly, so **there is nothing to install on Windows**.

[Install](#install) · [Features](#features) · [Shortcuts](#shortcuts) · [Safety](#how-your-saves-stay-safe) · [Backups](#restore-a-backup) · [Remove](#remove)

## Features

- **One library:** your games in a fullscreen grid, showing which ones need a sync.
- **Sync in either direction:** one game or all of them. SaveSync compares file contents to see which side changed.
- **You settle conflicts:** if a save changed on both systems, you compare them and choose which to keep.
- **Backups first:** saves are backed up before they are replaced, and the last 10 backups per game are kept.
- **Automatic sync (optional):** at login, after a game closes and before shutdown.
- **Launch games:** start a game from the same screen.

## Install

You need Omarchy, `python-yaml`, and your Windows drive mounted read-write.

1. Add the plugin:

   ```bash
   omarchy plugin add https://github.com/Omar-Ayman-Ali/omarchy-savesync.git --enable
   ```

2. Detect your Windows drive and user, and save the settings:

   ```bash
   ~/.config/omarchy/plugins/arslan.savesync/bin/savesync setup --write
   ```

   This also prints a suggested `/etc/fstab` line for mounting the drive. SaveSync never edits that file itself.

3. Preview a sync without writing anything:

   ```bash
   ~/.config/omarchy/plugins/arslan.savesync/bin/savesync sync --auto --dry-run
   ```

4. Click the SaveSync icon in the bar to open your library. To use a keyboard shortcut instead, bind this command:

   ```bash
   omarchy-shell shell toggle arslan.savesync '{}'
   ```

### Turn on automatic sync

This installs two `systemd` user services, one for login and one for game exit and shutdown. The sync before shutdown is best effort.

```bash
git clone https://github.com/Omar-Ayman-Ali/omarchy-savesync.git
cd omarchy-savesync
./scripts/install.sh
```

| Flag | Effect |
| --- | --- |
| `--no-enable` | Copies the services without turning them on |
| `--skip-units` | Installs only the plugin |
| `--no-shell` | Skips the `systemctl` and `omarchy` commands |

<details>
<summary>Optional dependencies</summary>

| Tool | Used for |
| --- | --- |
| `python-pillow` or `imagemagick` | Reading icons from Windows `.exe` files |
| `lsblk` (`util-linux`) | Detecting Windows partitions |
| `systemd-inhibit` and `gdbus` (`glib2`) | Automatic sync |
| `omarchy-notification-send` | Alerts for conflicts and errors in the background |
| `steam`, `heroic` or `gtk-launch` | Launching games |
| `~/.local/bin/reboot-to-windows` | Your own script for restarting into Windows. If it exists, **Sync & Restart into Windows** appears, and it cancels the restart if a sync can't finish safely. |

</details>

## Shortcuts

| Key | Action |
| --- | --- |
| `←` `↑` `↓` `→` | Move through the library |
| `Enter` | Play |
| `S` / `Shift+S` | Sync this game / sync all |
| `R` | Restore a backup |
| `A` | Add a game by hand |
| `Delete` twice | Remove a game you added by hand |
| `C` | Turn off syncing for a Steam Cloud game you opted in |
| `/` | Search |
| `F` / `Shift+F` | Next / previous filter |
| `F5` | Rescan games and covers |
| `Esc` | Close |

## How your saves stay safe

- **It doesn't trust clocks.** Dual-boot clocks can be hours apart, so SaveSync compares SHA-256 hashes with the last sync instead of timestamps.
- **It checks each write.** Files are backed up, copied and verified, and rolled back if something fails.
- **It stops when the drive isn't safe.** Nothing is written if Windows is hibernated, BitLocker-locked, unmounted, read-only or marked dirty.
- **It waits for running games.** A game that is open is not synced.
- **It never deletes on its own.** Deleting a save on one system doesn't delete it on the other until you choose.
- **It leaves system files alone.** `/etc/fstab` and your Hyprland config are never edited.

### What it doesn't sync

- Steam Cloud games, unless you opt in for that game
- Saves stored in the Windows registry
- Native Linux versions of games

## Restore a backup

Select a game and press `R`. From a terminal, add `~/.config/omarchy/plugins/arslan.savesync/bin` to your `PATH` or use the full path:

```bash
savesync restore --list -- <game_id>
savesync restore --backup <backup_id> --target omarchy -- <game_id>
```

You can also copy the files back yourself. Each backup folder has a `files/` folder and a `backup-meta.json` that records the original path.

| What | Where |
| --- | --- |
| Backups | `~/.local/state/savesync/backups/` |
| Log | `~/.local/state/savesync/logs/savesync.log` |
| Settings | `~/.config/savesync/config.json` |

Run `savesync --help` for the other commands.

## Network use

Syncing and restoring work offline. SaveSync only goes online when you refresh the library, over HTTPS:

| Host | What for |
| --- | --- |
| `raw.githubusercontent.com` | The [Ludusavi](https://github.com/mtkennerly/ludusavi-manifest) list of save locations |
| `shared.fastly.steamstatic.com` | Steam cover art |
| `www.steamgriddb.com` | More cover art, only if you add your own API key as `artwork.steamGridDbApiKey` in the settings file |

## Remove

```bash
omarchy plugin remove arslan.savesync
```

If you turned on automatic sync, run `./scripts/uninstall.sh` from your clone instead. It removes the services and the plugin.

Either way, your saves, backups and settings are kept.

<details>
<summary>Remove the services without a clone</summary>

```bash
systemctl --user disable --now savesync-watcher.service savesync-login.service
rm -f ~/.config/systemd/user/savesync-login.service ~/.config/systemd/user/savesync-watcher.service
systemctl --user daemon-reload
```

</details>

## Feedback

Found a bug or missing something? [Open an issue](https://github.com/Omar-Ayman-Ali/omarchy-savesync/issues).

## License

[MIT](LICENSE)
