#!/usr/bin/env bash
set -euo pipefail

# SaveSync uninstaller for Omarchy.
# Removes ONLY the installed plugin folder and SaveSync's two systemd user units.
# Strictly leaves EVERY game save, backup, state.json, log file, cache, and config.json untouched.

PLUGIN_ID="arslan.savesync"
XDG_CFG="${XDG_CONFIG_HOME:-$HOME/.config}"
XDG_STATE="${XDG_STATE_HOME:-$HOME/.local/state}"
XDG_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}"

PLUGIN_DIR="$XDG_CFG/omarchy/plugins/$PLUGIN_ID"
SYSTEMD_USER_DIR="$XDG_CFG/systemd/user"
TOUCH_SHELL=1

usage() {
  cat <<'USAGE'
Usage: ./scripts/uninstall.sh [options]

Removes the SaveSync shell plugin and systemd user units.
Leaves all game saves, backups, state, logs, caches, and config.json untouched.

Options:
  --no-shell   Skip systemctl --user, omarchy, and omarchy-shell commands
  -h, --help   Show this help message
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-shell) TOUCH_SHELL=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "uninstall.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

if [[ $TOUCH_SHELL -eq 1 ]] && command -v systemctl >/dev/null 2>&1; then
  systemctl --user disable --now savesync-watcher.service >/dev/null 2>&1 || true
  systemctl --user disable savesync-login.service >/dev/null 2>&1 || true
fi

for unit in savesync-login.service savesync-watcher.service; do
  unit_path="$SYSTEMD_USER_DIR/$unit"
  if [[ -e "$unit_path" || -L "$unit_path" ]]; then
    rm -f -- "$unit_path"
    echo "Removed $unit_path"
  fi
done

if [[ $TOUCH_SHELL -eq 1 ]] && command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

if [[ $TOUCH_SHELL -eq 1 ]] && command -v omarchy >/dev/null 2>&1; then
  omarchy plugin disable "$PLUGIN_ID" >/dev/null 2>&1 || true
fi

# Safely remove only the verified plugin directory (never follow a symlink or delete an unmanaged dir).
if [[ -L "$PLUGIN_DIR" ]]; then
  unlink -- "$PLUGIN_DIR"
  echo "Removed plugin symlink $PLUGIN_DIR"
elif [[ -d "$PLUGIN_DIR" ]]; then
  if [[ -f "$PLUGIN_DIR/manifest.json" && ! -L "$PLUGIN_DIR/manifest.json" ]] \
      && grep -Fq "\"id\": \"${PLUGIN_ID}\"" "$PLUGIN_DIR/manifest.json"; then
    rm -rf -- "$PLUGIN_DIR"
    echo "Removed plugin directory $PLUGIN_DIR"
  else
    echo "uninstall.sh: refusing to remove $PLUGIN_DIR (missing expected manifest.json for $PLUGIN_ID)" >&2
    exit 1
  fi
fi

if [[ $TOUCH_SHELL -eq 1 ]] && command -v omarchy-shell >/dev/null 2>&1; then
  omarchy-shell shell rescanPlugins >/dev/null 2>&1 || true
fi

cat <<PRESERVED

SaveSync uninstalled. No game saves were modified or deleted.

Preserved user data (untouched):
  Backups:  $XDG_STATE/savesync/backups/
  State:    $XDG_STATE/savesync/state.json
  Logs:     $XDG_STATE/savesync/logs/savesync.log
  Config:   $XDG_CFG/savesync/config.json
  Cache:    $XDG_CACHE/savesync/

To remove SaveSync's own config/state/cache manually later (backups will be lost!):
  rm -rf "$XDG_CFG/savesync" "$XDG_STATE/savesync" "$XDG_CACHE/savesync"
PRESERVED
