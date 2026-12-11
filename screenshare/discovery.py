"""Geräteerkennung: mDNS/Zeroconf (Google Cast, AirPlay, Miracast-MICE) und SSDP (DLNA)."""
import logging
import socket
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urljoin

from zeroconf import ServiceBrowser, ServiceStateChange, Zeroconf

log = logging.getLogger("screenshare.discovery")

CAST = "cast"
AIRPLAY = "airplay"
DLNA = "dlna"
MICE = "mice"
MIRACAST = "miracast"

PROTOCOL_LABEL = {
    CAST: "Google Cast",
    AIRPLAY: "AirPlay",
    DLNA: "DLNA / Smart-TV",
    MICE: "Miracast (Netzwerk)",
    MIRACAST: "Miracast (WiFi Direct)",
}

# Reihenfolge in der Liste: je kleiner, desto weiter oben
PROTOCOL_RANK = {CAST: 0, MICE: 1, AIRPLAY: 2, DLNA: 3, MIRACAST: 4}


@dataclass
class Device:
    key: str
    protocol: str
    name: str
    host: str = ""
    port: int = 0
    model: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def label(self):
        return self.name

    @property
    def subtitle(self):
        parts = [PROTOCOL_LABEL.get(self.protocol, self.protocol)]
        if self.model:
            parts.append(self.model)
        if self.host:
            parts.append(self.host)
        return " · ".join(parts)


def supports_mirroring(features):
    """AirPlay-Feature-Bit 7 = Bildschirmspiegeln."""
    try:
        return bool(int(features.split(",")[0], 16) & (1 << 7))
    except (ValueError, AttributeError):
        return True  # unbekannt -> lieber anzeigen


def _txt(info, key):
    v = info.properties.get(key.encode()) if info.properties else None
    if v is None:
        return ""
    try:
        return v.decode("utf-8", "replace")
    except AttributeError:
        return str(v)


class Discovery:
    """Sucht im Hintergrund nach Empfängern und meldet sie über Callbacks.

    on_add(device) und on_remove(key) werden aus Hintergrund-Threads aufgerufen.
    """

    MDNS_TYPES = {
        "_googlecast._tcp.local.": CAST,
        "_airplay._tcp.local.": AIRPLAY,
        "_display._tcp.local.": MICE,
    }

    def __init__(self, on_add, on_remove):
        self.on_add = on_add
        self.on_remove = on_remove
        self.zc = None
        self.browsers = []
        self._stop = threading.Event()
        self._ssdp_thread = None
        self._dlna_seen = {}

    # ---------------------------------------------------------------- mDNS
    def start(self):
        self._stop.clear()
        try:
            self.zc = Zeroconf()
            for t in self.MDNS_TYPES:
                self.browsers.append(ServiceBrowser(self.zc, t, handlers=[self._on_mdns]))
        except OSError as e:
            log.warning("mDNS nicht verfügbar: %s", e)
        self._ssdp_thread = threading.Thread(target=self._ssdp_loop, daemon=True)
        self._ssdp_thread.start()

    def stop(self):
        self._stop.set()
        if self.zc:
            try:
                self.zc.close()
            except Exception:  # noqa: BLE001
                pass
            self.zc = None
        self.browsers = []

    def refresh(self):
        self.stop()
        self._dlna_seen.clear()
        self.start()

    def _on_mdns(self, zeroconf, service_type, name, state_change):
        proto = self.MDNS_TYPES.get(service_type)
        key = f"{proto}:{name}"
        if state_change is ServiceStateChange.Removed:
            self.on_remove(key)
            return
        if state_change not in (ServiceStateChange.Added, ServiceStateChange.Updated):
            return
        threading.Thread(target=self._resolve, args=(zeroconf, service_type, name, proto, key), daemon=True).start()

    def _resolve(self, zeroconf, service_type, name, proto, key):
        try:
            info = zeroconf.get_service_info(service_type, name, timeout=3000)
        except Exception as e:  # noqa: BLE001
            log.debug("Auflösen von %s fehlgeschlagen: %s", name, e)
            return
        if not info:
            return
        addrs = [a for a in info.parsed_addresses() if ":" not in a] or info.parsed_addresses()
        if not addrs:
            return
        short = name[: -len(service_type) - 1] if name.endswith(service_type) else name
        dev = Device(key=key, protocol=proto, name=short, host=addrs[0], port=info.port)
        if proto == CAST:
            dev.name = _txt(info, "fn") or short
            dev.model = _txt(info, "md")
            dev.extra["uuid"] = _txt(info, "id")
            dev.extra["service"] = name
        elif proto == AIRPLAY:
            dev.model = _txt(info, "model")
            dev.extra["features"] = _txt(info, "features")
            dev.extra["deviceid"] = _txt(info, "deviceid")
            if not supports_mirroring(dev.extra["features"]):
                # z. B. AirServers zweiter Eintrag „(2)“: nur Lautsprecher, kein Bild
                log.info("Überspringe %s: AirPlay nur für Ton", dev.name)
                return
        log.info("Gefunden: %s (%s) %s:%s", dev.name, proto, dev.host, dev.port)
        self.on_add(dev)

    # ---------------------------------------------------------------- SSDP
    def _ssdp_loop(self):
        while not self._stop.is_set():
            try:
                self._ssdp_search()
            except Exception as e:  # noqa: BLE001
                log.debug("SSDP-Suche fehlgeschlagen: %s", e)
            self._stop.wait(30)

    def _ssdp_search(self):
        msg = (
            "M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            'MAN: "ssdp:discover"\r\n'
            "MX: 2\r\n"
            "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
        ).encode()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(1.0)
        locations = set()
        try:
            for _ in range(2):
                sock.sendto(msg, ("239.255.255.250", 1900))
            end = time.time() + 4
            while time.time() < end and not self._stop.is_set():
                try:
                    data, _addr = sock.recvfrom(65507)
                except socket.timeout:
                    continue
                for line in data.decode("utf-8", "replace").split("\r\n"):
                    if line.lower().startswith("location:"):
                        locations.add(line.split(":", 1)[1].strip())
        finally:
            sock.close()
        for loc in locations:
            if loc in self._dlna_seen:
                continue
            dev = self._dlna_describe(loc)
            if dev:
                self._dlna_seen[loc] = dev
                self.on_add(dev)

    @staticmethod
    def _dlna_describe(location):
        try:
            with urllib.request.urlopen(location, timeout=4) as r:
                root = ET.fromstring(r.read())
        except Exception as e:  # noqa: BLE001
            log.debug("DLNA-Beschreibung %s nicht lesbar: %s", location, e)
            return None

        def strip(tag):
            return tag.split("}", 1)[-1]

        base = location
        for el in root.iter():
            if strip(el.tag) == "URLBase" and el.text:
                base = el.text.strip()
        name = model = ""
        control = None
        for dev_el in root.iter():
            if strip(dev_el.tag) != "device":
                continue
            for child in dev_el:
                t = strip(child.tag)
                if t == "friendlyName" and not name:
                    name = (child.text or "").strip()
                elif t == "modelName" and not model:
                    model = (child.text or "").strip()
        for svc in root.iter():
            if strip(svc.tag) != "service":
                continue
            fields = {strip(c.tag): (c.text or "").strip() for c in svc}
            if "AVTransport" in fields.get("serviceType", ""):
                control = (fields["serviceType"], urljoin(base, fields.get("controlURL", "")))
                break
        if not control:
            return None
        host = urllib.parse.urlparse(location).hostname or ""
        return Device(
            key=f"dlna:{location}",
            protocol=DLNA,
            name=name or host,
            host=host,
            model=model,
            extra={"service_type": control[0], "control_url": control[1]},
        )



def miracast_pseudo_device():
    """Klassisches Miracast über WiFi Direct wird an GNOME Network Displays übergeben."""
    return Device(key="miracast:gnd", protocol=MIRACAST, name="Miracast-Fernseher / -Beamer suchen …",
                  model="öffnet GNOME Network Displays")
