#!/usr/bin/env bash
# Entfernt „Bildschirm teilen“ (ScreenShare). Systempakete (GStreamer usw.) bleiben installiert.
set -uo pipefail
D="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN="$HOME/.local/bin/screenshare"

rm -rf "$D/screenshare" "$BIN" "$D/applications/screenshare.desktop" "$D/icons/hicolor/scalable/apps/screenshare.svg"
rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/screenshare"

# GNOME-Tastenkürzel entfernen
schema=org.gnome.settings-daemon.plugins.media-keys
path=/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/screenshare/
if list="$(gsettings get $schema custom-keybindings 2>/dev/null)" && [[ "$list" == *"$path"* ]]; then
  new="$(echo "$list" | sed "s|, '$path'||; s|'$path', ||; s|'$path'||")"
  [[ "$new" == "[]" ]] && new="@as []"
  gsettings set $schema custom-keybindings "$new"
  gsettings reset-recursively "$schema.custom-keybinding:$path" 2>/dev/null || true
fi

# Cinnamon-Tastenkürzel entfernen
if list="$(gsettings get org.cinnamon.desktop.keybindings custom-list 2>/dev/null)"; then
  for name in $(echo "$list" | grep -o "'[^']*'" | tr -d "'"); do
    p="org.cinnamon.desktop.keybindings.custom-keybinding:/org/cinnamon/desktop/keybindings/custom-keybindings/$name/"
    if [[ "$(gsettings get "$p" command 2>/dev/null)" == "'$BIN'" ]]; then
      new="$(echo "$list" | sed "s|, '$name'||; s|'$name', ||; s|'$name'||")"
      [[ "$new" == "[]" ]] && new="@as []"
      gsettings set org.cinnamon.desktop.keybindings custom-list "$new"
      gsettings reset-recursively "$p" 2>/dev/null || true
    fi
  done
fi
echo "ScreenShare wurde entfernt."
