#!/usr/bin/env bash
# Installiert „Bildschirm teilen“ (ScreenShare) für den aktuellen Benutzer.
# Getestet für Ubuntu 22.04/24.04 und Linux Mint 21/22.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}/screenshare"
BIN="$HOME/.local/bin"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ICONS="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps"
PORTS="8765:8767"

ask() {  # ask "Frage" default(j/n)
  local def="$2" a
  if [[ "${ASSUME_YES:-}" == 1 ]]; then [[ "$def" == j ]]; return; fi
  read -r -p "$1 [$( [[ $def == j ]] && echo J/n || echo j/N )] " a || true
  a="${a:-$def}"
  [[ "$a" =~ ^[jJyY] ]]
}

echo "==> Systempakete installieren (sudo-Passwort wird abgefragt)"
PKGS=(python3 python3-gi python3-venv python3-pip gir1.2-gtk-3.0
      gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0
      gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good
      gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
      gstreamer1.0-x gstreamer1.0-pulseaudio gstreamer1.0-pipewire
      pulseaudio-utils xdg-desktop-portal curl)
sudo apt-get update
sudo apt-get install -y "${PKGS[@]}"
# Hardware-Kodierung ist optional
sudo apt-get install -y gstreamer1.0-vaapi >/dev/null 2>&1 || true
# AAC-ELD-Ton für AirPlay-Empfänger, die ihn verlangen (optional, Paket liegt in multiverse)
sudo apt-get install -y libfdk-aac2 >/dev/null 2>&1 || true

echo "==> Programm nach $PREFIX kopieren"
mkdir -p "$PREFIX" "$BIN" "$APPS" "$ICONS"
rm -rf "$PREFIX/app"
mkdir -p "$PREFIX/app"
cp -r "$SRC/screenshare" "$PREFIX/app/"
find "$PREFIX/app" -name '__pycache__' -prune -exec rm -rf {} +

echo "==> Python-Umgebung mit pychromecast und zeroconf einrichten"
PY=""
for c in /usr/bin/python3 /usr/bin/python3.13 /usr/bin/python3.12 /usr/bin/python3.11 /usr/bin/python3.10; do
  if [[ -x "$c" ]] && "$c" -c "import gi" >/dev/null 2>&1; then PY="$c"; break; fi
done
[[ -n "$PY" ]] || { echo "FEHLER: Kein Python mit PyGObject (python3-gi) gefunden."; exit 1; }
if [[ ! -x "$PREFIX/venv/bin/python" ]] || ! "$PREFIX/venv/bin/python" -c "import gi" >/dev/null 2>&1; then
  rm -rf "$PREFIX/venv"
  "$PY" -m venv --system-site-packages "$PREFIX/venv"
fi
"$PREFIX/venv/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv/bin/pip" install --quiet --upgrade "pychromecast>=13" "zeroconf>=0.120"

echo "==> AirPlay-Sender „doubletake“ herunterladen (github.com/omarroth/doubletake, LGPL-3.0)"
install_doubletake() {
  local arch tag tmp base file
  case "$(uname -m)" in
    x86_64|amd64) arch=x86_64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) echo "   Architektur $(uname -m) wird von doubletake nicht angeboten."; return 1 ;;
  esac
  tag="$(curl -fsL https://api.github.com/repos/omarroth/doubletake/releases/latest \
         | python3 -c 'import sys,json; print(json.load(sys.stdin)["tag_name"])' 2>/dev/null)" || true
  tag="${tag:-$DOUBLETAKE_FALLBACK}"
  tmp="$(mktemp -d)"
  base="${DOUBLETAKE_BASE:-https://github.com/omarroth/doubletake/releases/download/$tag}"
  file="doubletake-$tag-linux-$arch.tar.gz"
  if ! curl -fsSL -o "$tmp/$file" "$base/$file" || ! curl -fsSL -o "$tmp/SHA256SUMS" "$base/SHA256SUMS"; then
    echo "   Download von $base/$file fehlgeschlagen."; rm -rf "$tmp"; return 1
  fi
  if ! (cd "$tmp" && sha256sum --ignore-missing -c SHA256SUMS >/dev/null); then
    echo "   Prüfsumme stimmt nicht, doubletake wird nicht installiert."; rm -rf "$tmp"; return 1
  fi
  mkdir -p "$tmp/x" "$PREFIX/bin"
  tar -xzf "$tmp/$file" -C "$tmp/x"
  install -m 755 "$tmp/x/usr/bin/doubletake" "$PREFIX/bin/doubletake"
  rm -rf "$tmp"
  # AirPlay-2-Zeitsync braucht die Ports 319/320 (sonst nur Notlösung über NTP)
  sudo setcap cap_net_bind_service=+ep "$PREFIX/bin/doubletake" 2>/dev/null || true
  echo "   doubletake $tag installiert."
}
DOUBLETAKE_FALLBACK=v0.7.0
install_doubletake || echo "   AirPlay-Spiegeln ist ohne doubletake nicht verfügbar. install.sh später erneut ausführen."

cat > "$BIN/screenshare" <<EOF
#!/bin/sh
export PYTHONPATH="$PREFIX/app\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$PREFIX/venv/bin/python" -m screenshare "\$@"
EOF
chmod +x "$BIN/screenshare"

sed "s|^Exec=.*|Exec=$BIN/screenshare|" "$SRC/data/screenshare.desktop" > "$APPS/screenshare.desktop"
cp "$SRC/data/screenshare.svg" "$ICONS/screenshare.svg"
update-desktop-database "$APPS" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor" >/dev/null 2>&1 || true

# ------------------------------------------------------------------ Tastenkürzel
add_hotkey() {
  local desk="${XDG_CURRENT_DESKTOP:-}" cmd="$BIN/screenshare"
  if [[ "$desk" == *Cinnamon* || "$desk" == *X-Cinnamon* ]]; then
    local list n name
    list="$(gsettings get org.cinnamon.desktop.keybindings custom-list)"
    # schon vorhanden?
    for name in $(echo "$list" | grep -o "'[^']*'" | tr -d "'"); do
      if [[ "$(gsettings get org.cinnamon.desktop.keybindings.custom-keybinding:/org/cinnamon/desktop/keybindings/custom-keybindings/$name/ command 2>/dev/null)" == "'$cmd'" ]]; then
        echo "   Tastenkürzel ist bereits eingerichtet."; return
      fi
    done
    n=0; while [[ "$list" == *"'custom$n'"* ]]; do n=$((n+1)); done
    name="custom$n"
    local p="org.cinnamon.desktop.keybindings.custom-keybinding:/org/cinnamon/desktop/keybindings/custom-keybindings/$name/"
    gsettings set "$p" name "Bildschirm teilen"
    gsettings set "$p" command "$cmd"
    gsettings set "$p" binding "['<Super>k']"
    if [[ "$list" == "@as []" || "$list" == "[]" ]]; then list="['$name']"; else list="${list%]}, '$name']"; fi
    gsettings set org.cinnamon.desktop.keybindings custom-list "$list"
    echo "   Super+K eingerichtet (Cinnamon)."
  elif [[ "$desk" == *GNOME* || "$desk" == *Unity* || "$desk" == *ubuntu* ]]; then
    local schema=org.gnome.settings-daemon.plugins.media-keys
    local path=/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/screenshare/
    local list
    list="$(gsettings get $schema custom-keybindings)"
    if [[ "$list" != *"$path"* ]]; then
      if [[ "$list" == "@as []" || "$list" == "[]" ]]; then list="['$path']"; else list="${list%]}, '$path']"; fi
      gsettings set $schema custom-keybindings "$list"
    fi
    gsettings set $schema.custom-keybinding:$path name "Bildschirm teilen"
    gsettings set $schema.custom-keybinding:$path command "$cmd"
    gsettings set $schema.custom-keybinding:$path binding "<Super>k"
    echo "   Super+K eingerichtet (GNOME)."
  else
    echo "   Desktop „$desk“ nicht erkannt. Bitte in den Tastatur-Einstellungen ein eigenes"
    echo "   Tastenkürzel mit dem Befehl  $cmd  anlegen."
  fi
}
if ask "Tastenkürzel Super+K (wie Win+K unter Windows) einrichten?" j; then
  add_hotkey || echo "   Tastenkürzel konnte nicht gesetzt werden (bitte manuell anlegen)."
fi

# ------------------------------------------------------------------ Firewall
if command -v ufw >/dev/null && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "==> Firewall (ufw) ist aktiv: Port $PORTS/tcp für den Stream freigeben"
  sudo ufw allow "$PORTS/tcp" comment "ScreenShare" || true
  sudo ufw allow 5353/udp comment "mDNS (ScreenShare)" || true
  sudo ufw allow 60000:60010/udp comment "AirPlay (ScreenShare)" || true
  sudo ufw allow 7236/tcp comment "Miracast RTSP" || true
  sudo ufw allow 7250/tcp comment "Miracast MICE" || true
fi

echo
echo "Fertig! Start über das Menü („Bildschirm teilen“), per Tastenkürzel (falls eingerichtet) oder im Terminal: screenshare"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Hinweis: $BIN ist nicht im PATH – einmal ab- und wieder anmelden.";; esac
