#!/usr/bin/env bash
set -euo pipefail

# SaveSync installer for Omarchy.
# Installs plugin/ with zero symlinks (staging + validating before replacing),
# copies systemd user units, and optionally enables them and the shell plugin.
# Never modifies /etc/fstab, ~/.config/hypr/, or any game save folder.

PLUGIN_ID="arslan.savesync"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
if [[ -f "$REPO_ROOT/manifest.json" ]]; then
  SRC_PLUGIN="$REPO_ROOT"
else
  SRC_PLUGIN="$REPO_ROOT/plugin"
fi
SRC_SYSTEMD="$REPO_ROOT/systemd"

XDG_CFG="${XDG_CONFIG_HOME:-$HOME/.config}"
PLUGINS_DIR="$XDG_CFG/omarchy/plugins"
DEST_PLUGIN="$PLUGINS_DIR/$PLUGIN_ID"
SYSTEMD_USER_DIR="$XDG_CFG/systemd/user"

ENABLE_UNITS=1
INSTALL_UNITS=1
TOUCH_SHELL=1

usage() {
  cat <<'USAGE'
Usage: ./scripts/install.sh [options]

Options:
  --no-enable    Copy systemd user units without enabling/starting them
  --skip-units   Install only the shell plugin (skip systemd user units)
  --no-shell     Skip omarchy plugin enable / bar placement / shell rescan
  -h, --help     Show this help message
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-enable) ENABLE_UNITS=0 ;;
    --skip-units) INSTALL_UNITS=0; ENABLE_UNITS=0 ;;
    --no-shell) TOUCH_SHELL=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

[[ -d "$SRC_PLUGIN" ]] || { echo "install.sh: missing plugin directory: $SRC_PLUGIN" >&2; exit 1; }
[[ -f "$SRC_PLUGIN/manifest.json" ]] || { echo "install.sh: missing manifest.json in $SRC_PLUGIN" >&2; exit 1; }

# Enforce the no-symlink invariant before copying anything.
if bad_link="$(find "$SRC_PLUGIN" -type l -print -quit)"; [[ -n "$bad_link" ]]; then
  echo "install.sh: refusing to install symlink inside plugin/: $bad_link" >&2
  exit 1
fi

mkdir -p "$PLUGINS_DIR"
STAGE_DIR="$(mktemp -d "$PLUGINS_DIR/.${PLUGIN_ID}.staging.XXXXXXXXXX")"
PREV_DIR=""
cleanup() {
  [[ -n "${STAGE_DIR:-}" ]] && rm -rf -- "$STAGE_DIR"
  if [[ -n "${PREV_DIR:-}" && -e "$PREV_DIR" && ! -e "$DEST_PLUGIN" ]]; then
    mv -T -- "$PREV_DIR" "$DEST_PLUGIN"
  fi
}
trap cleanup EXIT

cp -R --no-dereference "$SRC_PLUGIN"/. "$STAGE_DIR"/
rm -rf -- "$STAGE_DIR/test" "$STAGE_DIR/.git" "$STAGE_DIR/scripts" "$STAGE_DIR/systemd" "$STAGE_DIR/.gitignore"
find "$STAGE_DIR" -name '__pycache__' -exec rm -rf {} +
find "$STAGE_DIR" -name '*.py[cod]' -delete
chmod +x "$STAGE_DIR/bin/savesync"

# Verify zero symlinks survived the copy.
if bad_link="$(find "$STAGE_DIR" -type l -print -quit)"; [[ -n "$bad_link" ]]; then
  echo "install.sh: symlink found in staged plugin copy: $bad_link" >&2
  exit 1
fi

if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin validate "$STAGE_DIR"
else
  echo "install.sh: warning: 'omarchy' CLI not found; skipping omarchy plugin validate" >&2
fi

# Swap staged directory into place safely (never follow a symlinked DEST_PLUGIN).
if [[ -L "$DEST_PLUGIN" ]]; then
  unlink -- "$DEST_PLUGIN"
elif [[ -e "$DEST_PLUGIN" ]]; then
  PREV_DIR="$(mktemp -d "$PLUGINS_DIR/.${PLUGIN_ID}.prev.XXXXXXXXXX")"
  rmdir -- "$PREV_DIR"
  mv -T -- "$DEST_PLUGIN" "$PREV_DIR"
fi
mv -T -- "$STAGE_DIR" "$DEST_PLUGIN"
STAGE_DIR=""
if [[ -n "$PREV_DIR" ]]; then
  rm -rf -- "$PREV_DIR"
  PREV_DIR=""
fi
echo "Installed plugin to $DEST_PLUGIN"

if [[ $INSTALL_UNITS -eq 1 ]]; then
  [[ -d "$SRC_SYSTEMD" ]] || { echo "install.sh: missing systemd directory: $SRC_SYSTEMD" >&2; exit 1; }
  mkdir -p "$SYSTEMD_USER_DIR"
  for unit in savesync-login.service savesync-watcher.service; do
    [[ -f "$SRC_SYSTEMD/$unit" ]] || { echo "install.sh: missing unit file: $SRC_SYSTEMD/$unit" >&2; exit 1; }
    tmp_unit="$(mktemp "$SYSTEMD_USER_DIR/.${unit}.XXXXXXXXXX")"
    sed "s|%h/.config/omarchy/plugins/${PLUGIN_ID}|${DEST_PLUGIN}|g" "$SRC_SYSTEMD/$unit" > "$tmp_unit"
    chmod 644 "$tmp_unit"
    mv -f -T -- "$tmp_unit" "$SYSTEMD_USER_DIR/$unit"
  done
  echo "Installed systemd user units to $SYSTEMD_USER_DIR"

  if [[ $TOUCH_SHELL -eq 1 ]] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload
    if [[ $ENABLE_UNITS -eq 1 ]]; then
      systemctl --user enable savesync-login.service
      systemctl --user enable --now savesync-watcher.service
      echo "Enabled savesync-login.service and enabled/started savesync-watcher.service"
    else
      echo "Units copied (--no-enable). Enable later with:"
      echo "  systemctl --user enable savesync-login.service"
      echo "  systemctl --user enable --now savesync-watcher.service"
    fi
  fi
fi

if [[ $TOUCH_SHELL -eq 1 ]]; then
  if command -v omarchy-shell >/dev/null 2>&1; then
    omarchy-shell shell rescanPlugins >/dev/null 2>&1 || true
    omarchy-shell shell reloadPlugins >/dev/null 2>&1 || true
  fi
  if command -v omarchy >/dev/null 2>&1; then
    omarchy plugin enable "$PLUGIN_ID" >/dev/null 2>&1 || true
    omarchy bar put "$PLUGIN_ID" --section right >/dev/null 2>&1 || true
  fi
fi

cat <<'NEXT'

SaveSync installation complete.

Next optional manual steps (install.sh never edits system or Hyprland configs):
  1. Ensure Windows C: is mounted read-write (or add an /etc/fstab ntfs3 automount; see README.md).
  2. Optionally add the Hyprland blur layer rule for ^omarchy-savesync$ (see README.md).
  3. Test safely with zero writes:
       ~/.config/omarchy/plugins/arslan.savesync/bin/savesync sync --auto --dry-run
  4. Toggle the overlay:
       omarchy-shell shell toggle arslan.savesync '{}'
NEXT
