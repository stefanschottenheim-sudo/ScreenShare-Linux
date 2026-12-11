"""Ansteuerung der Empfänger: Google Cast, AirPlay, DLNA und Miracast (über GNOME Network Displays)."""
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape

from .discovery import AIRPLAY, CAST, DLNA, MICE, MIRACAST

log = logging.getLogger("screenshare.targets")

TITLE = "Linux-Bildschirm"


class TargetError(Exception):
    pass


class Target:
    mode = "hls"          # welches Stream-Format der Empfänger braucht
    stream_path = "/live.m3u8"

    def __init__(self, device):
        self.device = device

    def start(self, url):  # blockierend, läuft in einem Hintergrund-Thread
        raise NotImplementedError

    def stop(self):
        pass


# --------------------------------------------------------------------- Google Cast
class CastFallback(Exception):
    """Der Empfänger kann den schnellen MP4-Livestream nicht abspielen -> HLS verwenden."""


class CastTarget(Target):
    """Google Cast über den Standard-Mediaplayer des Empfängers.

    Zuerst ein durchgehender fragmentierter MP4-Strom (ca. 1–2 s Verzögerung). Spielt der Empfänger
    den nicht ab, nimmt die App automatisch HLS (stabiler, aber 4–8 s Verzögerung)."""

    def __init__(self, device, use_hls=False):
        super().__init__(device)
        self.cast = None
        self.set_hls(use_hls)

    def set_hls(self, use_hls):
        self.use_hls = use_hls
        self.mode = "hls" if use_hls else "fmp4"
        self.stream_path = "/live.m3u8" if use_hls else "/live.mp4"

    def _connect(self):
        try:
            import uuid as _uuid

            import pychromecast
            from pychromecast.models import CastInfo, HostServiceInfo
        except ImportError as e:
            raise TargetError("Das Python-Modul 'pychromecast' fehlt. Bitte install.sh erneut ausführen.") from e
        d = self.device
        try:
            uid = _uuid.UUID(d.extra.get("uuid"))
        except (TypeError, ValueError):
            uid = _uuid.uuid4()
        info = CastInfo({HostServiceInfo(d.host, d.port)}, uid, d.model or None, d.name, d.host, d.port,
                        None, None)
        try:
            self.cast = pychromecast.get_chromecast_from_cast_info(info, None, tries=2, timeout=10)
            self.cast.wait(timeout=15)
        except Exception as e:  # noqa: BLE001
            self.stop()
            raise TargetError(f"„{d.name}“ antwortet nicht (Google Cast, {d.host}:{d.port}). Sind beide Geräte "
                              "im selben Netz? Bei AirServer muss „Google Cast“ in den Einstellungen aktiv sein.") from e

    def start(self, url):
        if not self.cast:
            self._connect()
        mc = self.cast.media_controller
        ctype = "application/x-mpegURL" if self.use_hls else "video/mp4"
        mc.play_media(url, ctype, title=TITLE, stream_type="LIVE", autoplay=True)
        deadline = time.monotonic() + (25 if self.use_hls else 15)
        while time.monotonic() < deadline:
            time.sleep(0.5)
            st = mc.status
            state = getattr(st, "player_state", None)
            log.debug("Cast-Status: %s %s", state, getattr(st, "idle_reason", None))
            if state == "PLAYING":
                log.info("Cast-Wiedergabe läuft (%s) auf %s", "HLS" if self.use_hls else "MP4", self.device.name)
                return
            if state == "IDLE" and getattr(st, "idle_reason", None) in ("ERROR", "INTERRUPTED"):
                break
        if not self.use_hls:
            raise CastFallback()
        raise TargetError("Das Cast-Gerät hat die Wiedergabe nicht gestartet. Evtl. blockiert eine Firewall "
                          "auf diesem PC den Zugriff auf den Stream (Port 8765).")

    def stop(self):
        if self.cast:
            try:
                self.cast.quit_app()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.cast.disconnect(timeout=3)
            except Exception:  # noqa: BLE001
                pass
            self.cast = None


# --------------------------------------------------------------------- AirPlay
def doubletake_path():
    own = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
                       "screenshare", "bin", "doubletake")
    if os.access(own, os.X_OK):
        return own
    return shutil.which("doubletake")


AIRPLAY_HINTS = (
    ("466", "Der Empfänger lehnt das Spiegeln ab (FairPlay-Einrichtung, RTSP 466)."),
    ("connection refused", "Der Empfänger nimmt keine Verbindung an. Läuft AirServer und ist AirPlay aktiv?"),
    ("no route to host", "Der Empfänger ist nicht erreichbar. Sind beide Geräte im selben Netz?"),
    ("i/o timeout", "Der Empfänger antwortet nicht. Sind beide Geräte im selben Netz?"),
    ("authentication", "Der Code bzw. das Passwort wurde nicht akzeptiert."),
    ("pairing credential cannot be empty", "Es wurde kein Code eingegeben."),
    ("refusing to cast", "Der Empfänger meldet sich mit einer anderen Kennung als beim letzten Mal."),
)


AUDIO_ONLY_MSG = (
    "Der Empfänger meldet über AirPlay nur Ton, aber kein Bildschirmspiegeln. doubletake schickt dann "
    "nur den Ton, deshalb hat die App abgebrochen. Bitte „screenshare --list“ ausführen und die Ausgabe "
    "schicken, damit sich prüfen lässt, was der AirServer meldet. Bis dahin: AirServer per Google Cast nutzen.")


class AirPlayTarget(Target):
    """Echtes AirPlay-Bildschirmspiegeln über „doubletake“ (eigenständiger Sender, LGPL-3.0).
    doubletake nimmt selbst den Bildschirm auf (X11 und Wayland) und kodiert ihn."""

    mode = "external"
    stream_path = None

    def __init__(self, device, audio=True, quality=None, ask_pin=None, on_ended=None):
        super().__init__(device)
        self.audio = audio
        self.quality = quality
        self.ask_pin = ask_pin
        self.on_ended = on_ended
        self.proc = None
        self.lines = []
        self._ready = threading.Event()
        self._stopping = False
        self.audio_only = False

    def _command(self, binary):
        d = self.device
        # feste UDP-Ports, damit install.sh sie in der Firewall freigeben kann
        cmd = [binary, "-target", d.host, "-port", str(d.port or 7000), "-port-range", "60000-60010"]
        if d.extra.get("deviceid"):
            cmd += ["-device-id", d.extra["deviceid"]]
        if not self.audio:
            cmd.append("-no-audio")
        cmd.append("-debug")  # landet in der Protokolldatei
        if self.quality:
            _label, w, h, fps, _kbps = self.quality
            cmd += ["-s", f"{w}x{h}", "-fps", str(fps)]
        return cmd

    def start(self, url=None):
        binary = doubletake_path()
        if not binary:
            raise TargetError("Für AirPlay-Spiegeln fehlt das Programm „doubletake“. Bitte install.sh erneut "
                              "ausführen (es lädt doubletake automatisch herunter).")
        cmd = self._command(binary)
        log.info("Starte: %s", " ".join(cmd))
        env = dict(os.environ, LANG="C", LC_ALL="C")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env=env, start_new_session=True)
        reader = threading.Thread(target=self._read, daemon=True)
        reader.start()
        deadline = time.monotonic() + 45
        while not self._ready.is_set():
            if self.proc.poll() is not None:
                reader.join(2)
                if self.audio_only:
                    raise TargetError(AUDIO_ONLY_MSG)
                raise TargetError(self._explain())
            if time.monotonic() > deadline and not self._waiting_for_pin:
                self.stop()
                raise TargetError("Der AirPlay-Empfänger hat nicht rechtzeitig geantwortet.\n" + self._tail())
            time.sleep(0.2)

    _waiting_for_pin = False

    def _read(self):
        fd = self.proc.stdout.fileno()
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._line(line.decode("utf-8", "replace").rstrip())
            # Eingabeaufforderung (ohne Zeilenende) für PIN oder Passwort
            text = buf.decode("utf-8", "replace")
            if text.startswith("Enter ") and text.rstrip().endswith(":"):
                buf = b""
                self._line(text)
                self._answer_pin(text)
        rc = self.proc.wait()
        log.info("doubletake beendet (Code %s)", rc)
        if self._ready.is_set() and not self._stopping and self.on_ended:
            self.on_ended((self._explain() if rc else "Der Empfänger hat die AirPlay-Verbindung beendet.")
                          + "\n\nLetzte Meldungen von doubletake:\n" + self._tail(5))

    def _line(self, line):
        if not line:
            return
        log.debug("[doubletake] %s", line)
        if "[" not in line[:30] or "error" in line.lower() or "fail" in line.lower():
            self.lines = (self.lines + [line])[-40:]
        low = line.lower()
        if "mirror session ready" in low or "screen capture started" in low:
            self._ready.set()
        elif "streaming audio to" in low and not self._ready.is_set():
            # doubletake hält den Empfänger für einen reinen Lautsprecher -> kein Bild
            self.audio_only = True
            threading.Thread(target=self.stop, daemon=True).start()

    def _answer_pin(self, prompt):
        self._waiting_for_pin = True
        is_pin = "PIN shown" in prompt
        answer = self.ask_pin(is_pin) if self.ask_pin else None
        self._waiting_for_pin = False
        try:
            if answer:
                self.proc.stdin.write((answer.strip() + "\n").encode())
                self.proc.stdin.flush()
            else:
                self.stop()
        except OSError:
            pass

    def _tail(self, n=4):
        return "\n".join(self.lines[-n:])

    def _explain(self):
        text = "\n".join(self.lines).lower()
        for needle, hint in AIRPLAY_HINTS:
            if needle in text:
                return f"{hint}\n\nLetzte Meldung: {self._tail(2)}"
        return "AirPlay-Verbindung fehlgeschlagen.\n" + self._tail()

    def stop(self):
        self._stopping = True
        p = self.proc
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGINT)
                p.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass


# --------------------------------------------------------------------- DLNA
class DlnaTarget(Target):
    mode = "ts"
    stream_path = "/live.ts"

    def _soap(self, action, body):
        st = self.device.extra["service_type"]
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{st}"><InstanceID>0</InstanceID>{body}</u:{action}>'
            "</s:Body></s:Envelope>"
        ).encode("utf-8")
        req = urllib.request.Request(self.device.extra["control_url"], data=envelope, method="POST", headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{st}#{action}"',
        })
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise TargetError(f"DLNA-Gerät lehnt {action} ab (HTTP {e.code}). {detail}") from e
        except OSError as e:
            raise TargetError(f"DLNA-Gerät nicht erreichbar: {e}") from e

    def start(self, url):
        proto = "http-get:*:video/mpeg:" + "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
        didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="0" parentID="-1" restricted="1"><dc:title>{TITLE}</dc:title>'
            "<upnp:class>object.item.videoItem</upnp:class>"
            f'<res protocolInfo="{proto}">{escape(url)}</res></item></DIDL-Lite>'
        )
        try:
            self._soap("Stop", "")
        except TargetError:
            pass
        self._soap("SetAVTransportURI",
                   f"<CurrentURI>{escape(url)}</CurrentURI><CurrentURIMetaData>{escape(didl)}</CurrentURIMetaData>")
        self._soap("Play", "<Speed>1</Speed>")
        log.info("DLNA-Wiedergabe gestartet auf %s", self.device.name)

    def stop(self):
        try:
            self._soap("Stop", "")
        except TargetError:
            pass


# --------------------------------------------------------------------- Miracast (Netzwerk)
class MiceTarget(Target):
    """Miracast über das vorhandene Netzwerk (MS-MICE). Braucht kein WiFi Direct und kein zweites Programm."""

    mode = "wfd"
    stream_path = None

    def __init__(self, device, on_play=None, on_idr=None, on_ended=None):
        super().__init__(device)
        self.on_play = on_play
        self.on_idr = on_idr
        self.on_ended = on_ended
        self.session = None

    def start(self, url=None):
        from .mice import MiceError, MiceSession
        self.session = MiceSession(self.device.host, socket.gethostname() or "Linux", on_play=self.on_play,
                                   on_idr=self.on_idr, on_ended=self.on_ended)
        try:
            self.session.start()
        except MiceError as e:
            raise TargetError(str(e)) from e

    def stop(self):
        if self.session:
            self.session.stop()
            self.session = None


# --------------------------------------------------------------------- Miracast (WiFi Direct)
def gnd_command():
    if shutil.which("gnome-network-displays"):
        return ["gnome-network-displays"]
    if shutil.which("flatpak"):
        r = subprocess.run(["flatpak", "info", "org.gnome.NetworkDisplays"], capture_output=True)
        if r.returncode == 0:
            return ["flatpak", "run", "org.gnome.NetworkDisplays"]
    return None


class GndTarget(Target):
    """Miracast (WiFi Direct und MICE) übernimmt GNOME Network Displays – der einzige gepflegte
    Miracast-Sender unter Linux. Wir starten ihn nur."""

    mode = None

    def start(self, url=None):
        cmd = gnd_command()
        if not cmd:
            raise TargetError("Für Miracast wird „GNOME Network Displays“ benötigt. Installieren mit:\n"
                              "flatpak install flathub org.gnome.NetworkDisplays")
        subprocess.Popen(cmd, start_new_session=True)


def make_target(device, **kw):
    if device.protocol == CAST:
        return CastTarget(device, use_hls=kw.get("cast_hls", False))
    if device.protocol == AIRPLAY:
        return AirPlayTarget(device, audio=kw.get("audio", True), quality=kw.get("quality"),
                             ask_pin=kw.get("ask_pin"), on_ended=kw.get("on_ended"))
    if device.protocol == MICE:
        return MiceTarget(device, on_play=kw.get("on_play"), on_idr=kw.get("on_idr"), on_ended=kw.get("on_ended"))
    return {DLNA: DlnaTarget, MIRACAST: GndTarget}[device.protocol](device)
