import json
import logging
import os
import socket
import subprocess

log = logging.getLogger("screenshare")

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "screenshare")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")

DEFAULTS = {
    "quality": "balanced",
    "audio": True,
    "monitor": 0,
    "hw_encoder": False,
    "restore_token": None,
    "last_device": None,
}

QUALITY = {
    # name: (Beschriftung, max. Breite, max. Höhe, fps, kbit/s)
    "smooth": ("Flüssig (720p, wenig Bandbreite)", 1280, 720, 30, 3000),
    "balanced": ("Ausgewogen (1080p)", 1920, 1080, 30, 6000),
    "high": ("Hohe Qualität (1080p, viel Bandbreite)", 1920, 1080, 30, 10000),
}


def load_settings():
    data = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data.update(json.load(f))
    except (OSError, ValueError):
        pass
    return data


def save_settings(data):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, SETTINGS_FILE)


def local_ip_for(host):
    """IP-Adresse dieses Rechners, über die `host` erreichbar ist."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def session_type():
    t = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if t:
        return t
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    return "x11"


def default_audio_monitor():
    """Name der 'Monitor'-Quelle des Standard-Ausgabegeräts (Systemton)."""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=3).stdout.strip()
        if not sink:
            # ältere pactl-Versionen kennen get-default-sink nicht
            info = subprocess.run(["pactl", "info"], capture_output=True, text=True, timeout=3).stdout
            for line in info.splitlines():
                if line.lower().startswith(("default sink:", "standard-ziel:")):
                    sink = line.split(":", 1)[1].strip()
        return sink + ".monitor" if sink else None
    except (OSError, subprocess.SubprocessError):
        return None


def which(cmd):
    for p in os.environ.get("PATH", "").split(os.pathsep):
        f = os.path.join(p, cmd)
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return None
