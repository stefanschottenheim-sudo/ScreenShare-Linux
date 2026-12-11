"""Miracast über das Netzwerk (MS-MICE) – Sender-Seite, ohne WiFi Direct.

Ablauf (nach MS-MICE und Wi-Fi Display, Vorbild: GNOME Network Displays):
  1. Wir öffnen einen RTSP-Server (TCP 7236) und schicken dem Empfänger auf TCP 7250 „SOURCE_READY“.
  2. Der Empfänger verbindet sich mit unserem RTSP-Server. Dann folgt der WFD-Dialog:
       M1 OPTIONS (wir) · M2 OPTIONS (Empfänger) · M3 GET_PARAMETER (wir: Fähigkeiten abfragen)
       M4 SET_PARAMETER (wir: Format festlegen) · M5 Trigger SETUP (wir)
       M6 SETUP (Empfänger, nennt seinen RTP-Port) · M7 PLAY (Empfänger)
  3. Danach senden wir MPEG-TS über RTP/UDP an den Empfänger und halten die Sitzung mit
     GET_PARAMETER alle 25 s am Leben.
"""
import logging
import random
import re
import socket
import threading
import time

log = logging.getLogger("screenshare.mice")

RTSP_PORT = 7236
MICE_PORT = 7250
SOURCE_ID = b"LinuxScreenShare"  # genau 16 Byte

# CEA-Auflösungen (Bitnummer -> (Breite, Höhe, fps)), nur die für uns sinnvollen
CEA = {7: (1920, 1080, 30), 5: (1280, 720, 30), 0: (640, 480, 60)}

M3_QUERY = ["wfd_client_rtp_ports", "wfd_audio_codecs", "wfd_video_formats",
            "wfd_display_edid", "wfd_idr_request_capability", "microsoft_cursor"]


class MiceError(Exception):
    pass


def source_ready_message(friendly_name):
    name = ("\ufeff" + friendly_name[:60]).encode("utf-16-le")
    body = bytes([0x01, 0x01])                                     # Version 1, SOURCE_READY
    body += bytes([0x00]) + len(name).to_bytes(2, "big") + name    # Friendly Name
    body += bytes([0x02, 0x00, 0x02]) + RTSP_PORT.to_bytes(2, "big")
    body += bytes([0x03, 0x00, 0x10]) + SOURCE_ID
    return (len(body) + 2).to_bytes(2, "big") + body


def stop_projection_message(friendly_name):
    name = ("\ufeff" + friendly_name[:60]).encode("utf-16-le")
    body = bytes([0x01, 0x02])                                     # Version 1, STOP_PROJECTION
    body += bytes([0x00]) + len(name).to_bytes(2, "big") + name
    body += bytes([0x03, 0x00, 0x10]) + SOURCE_ID
    return (len(body) + 2).to_bytes(2, "big") + body


def parse_params(body):
    out = {}
    for line in body.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def choose_video(formats, max_height=1080):
    """Wählt aus „wfd_video_formats“ des Empfängers eine H.264-CBP-Auflösung.
    Rückgabe: (Beschreibung für M4, Breite, Höhe)"""
    level = 0x04  # H.264 Level 4 reicht für 1080p30
    cea_mask = (1 << 7) | (1 << 5) | 1
    if formats and formats != "none":
        parts = formats.split()
        # Aufbau: native preferred | profile level cea vesa hh latency minslice sliceenc frc maxh maxv [, ...]
        codecs = " ".join(parts[2:]).split(",")
        best = None
        for c in codecs:
            f = c.split()
            if len(f) < 4:
                continue
            try:
                prof, lev, cea = int(f[0], 16), int(f[1], 16), int(f[2], 16)
            except ValueError:
                continue
            if prof & 0x01:  # Constrained Baseline wird unterstützt
                best = (lev, cea)
                break
        if best:
            level = max(1, best[0])
            # höchstes Level-Bit, das der Empfänger meldet
            level = 1 << (level.bit_length() - 1)
            cea_mask = best[1]
    for bit, (w, h, _fps) in sorted(CEA.items(), key=lambda kv: -kv[1][1]):
        if h <= max_height and cea_mask & (1 << bit):
            desc = f"00 00 01 {level:02X} {1 << bit:08X} 00000000 00000000 00 0000 0000 00 none none"
            return desc, w, h
    return "00 00 01 01 00000001 00000000 00000000 00 0000 0000 00 none none", 640, 480


def choose_audio(codecs):
    if codecs and "AAC" in codecs:
        return "AAC 00000001 00", True
    return "LPCM 00000002 00", False


class MiceSession:
    """Eine Miracast-Sitzung zu einem Empfänger. Läuft in eigenen Threads.

    on_play(host, rtp_port, width, height, with_audio) wird bei PLAY aufgerufen und muss die
    Aufnahme starten. on_idr() fordert ein Schlüsselbild an. on_ended(msg) meldet ein Ende.
    """

    def __init__(self, host, friendly_name, on_play, on_idr=None, on_ended=None, max_height=1080):
        self.host = host
        self.name = friendly_name
        self.on_play = on_play
        self.on_idr = on_idr
        self.on_ended = on_ended
        self.max_height = max_height
        self.server = None
        self.mice = None
        self.conn = None
        self.cseq = 0
        self.session_id = "%08d" % random.randint(1, 99999999)
        self.playing = threading.Event()
        self.error = None
        self._stop = threading.Event()
        self._wlock = threading.Lock()
        self._pending = {}  # CSeq -> Name der eigenen Anfrage
        self._got_any = False
        self._early_close = threading.Event()
        self.mice_msg = None

    # ------------------------------------------------------------------ öffentlich
    def start(self, timeout=15):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.server.bind(("0.0.0.0", RTSP_PORT))
        except OSError as e:
            raise MiceError(f"Port {RTSP_PORT} ist belegt (läuft noch eine andere Miracast-App?): {e}") from e
        self.server.listen(4)
        self._send_source_ready()
        deadline = time.monotonic() + timeout
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.mice_msg:
                self.close()
                raise MiceError(self.mice_msg or (
                    "Der Empfänger hat die Miracast-Verbindung immer wieder sofort geschlossen."
                    if attempts else
                    "Der Empfänger hat sich nicht zurückgemeldet. Wahrscheinlich blockiert eine Firewall "
                    f"auf diesem PC den Port {RTSP_PORT}/TCP, oder der Empfänger erwartet eine PIN."))
            self.server.settimeout(min(remaining, 1.0))
            try:
                conn, addr = self.server.accept()
            except socket.timeout:
                continue
            attempts += 1
            log.info("RTSP-Verbindung %d von %s", attempts, addr[0])
            if self._handshake(conn, deadline):
                break
            log.info("Empfänger hat die RTSP-Verbindung sofort wieder geschlossen, warte auf neuen Versuch")
            if attempts in (2, 4):
                self._send_source_ready()  # manche Empfänger brauchen einen neuen Anstoß
        threading.Thread(target=self._keepalive, daemon=True).start()

    def _send_source_ready(self):
        if self.mice:
            try:
                self.mice.close()
            except OSError:
                pass
        try:
            self.mice = socket.create_connection((self.host, MICE_PORT), timeout=8)
        except OSError as e:
            self.close()
            raise MiceError(f"Der Empfänger nimmt keine Miracast-Verbindung an ({self.host}:{MICE_PORT}): {e}") from e
        self.mice.sendall(source_ready_message(self.name))
        log.info("SOURCE_READY an %s gesendet, warte auf RTSP-Verbindung", self.host)
        threading.Thread(target=self._mice_reader, args=(self.mice,), daemon=True).start()

    def _mice_reader(self, sock):
        """Liest, was der Empfänger auf dem MICE-Kanal schickt (z. B. PIN-Abfrage)."""
        names = {1: "SOURCE_READY", 2: "STOP_PROJECTION", 3: "SECURITY_HANDSHAKE", 4: "SESSION_REQUEST",
                 5: "PIN_CHALLENGE", 6: "PIN_RESPONSE"}
        try:
            sock.settimeout(None)
            while not self._stop.is_set():
                data = sock.recv(4096)
                if not data:
                    log.info("MICE-Kanal vom Empfänger geschlossen")
                    return
                cmd = data[3] if len(data) > 3 else -1
                log.info("MICE-Nachricht vom Empfänger: %s (%d Byte): %s", names.get(cmd, cmd), len(data),
                         data[:64].hex(" "))
                if cmd in (3, 5):
                    self.mice_msg = ("Der Empfänger verlangt für Miracast eine PIN bzw. eine gesicherte Verbindung. "
                                     "Das unterstützt die App noch nicht. Bei AirServer lässt sich die PIN-Abfrage "
                                     "für Miracast in den Einstellungen abschalten.")
                elif cmd == 2:
                    self.mice_msg = "Der Empfänger hat die Miracast-Projektion abgelehnt (STOP_PROJECTION)."
        except OSError:
            return

    def _handshake(self, conn, deadline):
        """WFD-Dialog auf einer Verbindung. False, wenn der Empfänger sofort wieder auflegt."""
        self.conn = conn
        self.conn.settimeout(None)
        self.local_ip = conn.getsockname()[0]
        self.cseq = 0
        self._pending = {}
        self._got_any = False
        self._early_close = threading.Event()
        self.error = None
        self.playing.clear()
        threading.Thread(target=self._loop, args=(conn,), daemon=True).start()
        try:
            self._send_request("OPTIONS", "*", {"Require": "org.wfa.wfd1.0"}, tag="M1")
        except OSError:
            self._early_close.set()
        while time.monotonic() < deadline:
            if self.playing.wait(0.1):
                if self.error:
                    self.close()
                    raise MiceError(self.error)
                return True
            if self._early_close.is_set():
                try:
                    conn.close()
                except OSError:
                    pass
                self.conn = None
                return False
            if self.mice_msg:
                return False
        self.close()
        raise MiceError(self.error or "Der Empfänger hat die Wiedergabe nicht gestartet (Zeitüberschreitung).")

    def stop(self):
        if self.conn and self.playing.is_set():
            try:
                self._send_request("SET_PARAMETER", "rtsp://localhost/wfd1.0", {"Content-Type": "text/parameters"},
                                   "wfd_trigger_method: TEARDOWN\r\n", tag="M5-teardown")
                time.sleep(0.5)
            except OSError:
                pass
        if self.mice:
            try:
                self.mice.sendall(stop_projection_message(self.name))
            except OSError:
                pass
        self.close()

    def close(self):
        self._stop.set()
        for s in (self.conn, self.mice, self.server):
            if s:
                try:
                    s.close()
                except OSError:
                    pass
        self.conn = self.mice = self.server = None

    # ------------------------------------------------------------------ RTSP
    def _write(self, data):
        with self._wlock:
            if self.conn:
                self.conn.sendall(data.encode("utf-8"))
        log.info(">> %s", data.replace("\r\n", " | "))

    def _send_request(self, method, uri, headers=None, body="", tag=None):
        self.cseq += 1
        h = {"CSeq": str(self.cseq)}
        h.update(headers or {})
        if body:
            h["Content-Length"] = str(len(body.encode("utf-8")))
        self._pending[str(self.cseq)] = tag or method
        msg = f"{method} {uri} RTSP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n" + body
        self._write(msg)

    def _reply(self, cseq, headers=None, code="200 OK"):
        h = {"CSeq": cseq}
        h.update(headers or {})
        self._write(f"RTSP/1.0 {code}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n")

    def _read_message(self, buf):
        while b"\r\n\r\n" not in buf:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise ConnectionError("Verbindung geschlossen")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        lines = head.decode("utf-8", "replace").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        n = int(headers.get("content-length", "0") or 0)
        while len(rest) < n:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise ConnectionError("Verbindung geschlossen")
            rest += chunk
        body, rest = rest[:n].decode("utf-8", "replace"), rest[n:]
        self._got_any = True
        log.info("<< %s | %s", " | ".join(lines), body.replace("\r\n", " | "))
        return lines[0], headers, body, rest

    def _loop(self, conn):
        buf = b""
        try:
            while not self._stop.is_set() and self.conn is conn:
                first, headers, body, buf = self._read_message(buf)
                if first.startswith("RTSP/"):
                    self._on_response(first, headers, body)
                else:
                    self._on_request(first, headers, body)
        except (OSError, ConnectionError, ValueError) as e:
            if self._stop.is_set() or self.conn is not conn:
                return
            log.info("Miracast-Verbindung beendet: %s", e)
            if not self._got_any:
                self._early_close.set()
                return
            self._fail("Der Empfänger hat die Miracast-Verbindung beendet.")

    def _fail(self, msg):
        if not self.playing.is_set():
            self.error = msg
            self.playing.set()
        elif self.on_ended and not self._stop.is_set():
            self._stop.set()
            self.on_ended(msg)

    def _on_response(self, first, headers, body):
        tag = self._pending.pop(headers.get("cseq", ""), "")
        code = first.split()[1] if len(first.split()) > 1 else "?"
        if code != "200":
            if tag.startswith("keepalive"):
                return
            self._fail(f"Der Empfänger lehnt einen Schritt ab ({tag}: {first}).")
            return
        if tag == "M3":
            params = parse_params(body)
            self.video_desc, self.width, self.height = choose_video(params.get("wfd_video_formats", ""),
                                                                    self.max_height)
            self.audio_desc, self.with_audio = choose_audio(params.get("wfd_audio_codecs", ""))
            m = re.search(r"RTP/AVP/UDP;unicast (\d+) (\d+)", params.get("wfd_client_rtp_ports", ""))
            self.rtp_port = int(m.group(1)) if m and int(m.group(1)) else 1028
            self.rtcp_port = int(m.group(2)) if m and int(m.group(2)) else self.rtp_port + 1
            log.info("Empfänger kann: video=%s audio=%s -> %dx%d, Ton=%s, RTP-Port %d",
                     params.get("wfd_video_formats"), params.get("wfd_audio_codecs"),
                     self.width, self.height, self.with_audio, self.rtp_port)
            body = (f"wfd_video_formats: {self.video_desc}\r\n"
                    f"wfd_audio_codecs: {self.audio_desc}\r\n"
                    f"wfd_presentation_URL: rtsp://{self.local_ip}/wfd1.0/streamid=0 none\r\n"
                    f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {self.rtp_port} {self.rtcp_port} mode=play\r\n")
            self._send_request("SET_PARAMETER", "rtsp://localhost/wfd1.0", {"Content-Type": "text/parameters"},
                               body, tag="M4")
        elif tag == "M4":
            self._send_request("SET_PARAMETER", "rtsp://localhost/wfd1.0", {"Content-Type": "text/parameters"},
                               "wfd_trigger_method: SETUP\r\n", tag="M5")

    def _on_request(self, first, headers, body):
        method = first.split()[0]
        cseq = headers.get("cseq", "0")
        if method == "OPTIONS":  # M2
            self._reply(cseq, {"Public": "org.wfa.wfd1.0, SETUP, TEARDOWN, PLAY, PAUSE, GET_PARAMETER, "
                                         "SET_PARAMETER"})
            self._send_request("GET_PARAMETER", "rtsp://localhost/wfd1.0", {"Content-Type": "text/parameters"},
                               "\r\n".join(M3_QUERY) + "\r\n", tag="M3")
        elif method == "SETUP":  # M6
            transport = headers.get("transport", "")
            m = re.search(r"client_port=(\d+)", transport)
            if m:
                self.rtp_port = int(m.group(1))
            base = transport.split(";server_port")[0] or f"RTP/AVP/UDP;unicast;client_port={self.rtp_port}"
            self._reply(cseq, {
                "Session": f"{self.session_id};timeout=30",
                "Transport": f"{base};server_port=50000-50001",
            })
        elif method == "PLAY":  # M7
            self._reply(cseq, {"Session": self.session_id, "Range": "npt=now-"})
            try:
                self.on_play(self.host, self.rtp_port, self.width, self.height, self.with_audio)
            except Exception as e:  # noqa: BLE001
                self._fail(f"Aufnahme konnte nicht starten: {e}")
                return
            self.playing.set()
        elif method == "SET_PARAMETER":
            self._reply(cseq)
            if "wfd_idr_request" in body and self.on_idr:
                self.on_idr()
        elif method == "TEARDOWN":
            self._reply(cseq)
            self._fail("Der Empfänger hat die Übertragung beendet.")
        else:  # GET_PARAMETER (Keepalive) u. a.
            self._reply(cseq)

    def _keepalive(self):
        while not self._stop.wait(25):
            try:
                self._send_request("GET_PARAMETER", "rtsp://localhost/wfd1.0", {"Session": self.session_id},
                                   tag="keepalive")
            except OSError:
                break
