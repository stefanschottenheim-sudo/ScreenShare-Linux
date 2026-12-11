"""Bildschirmfreigabe unter Wayland über das xdg-desktop-portal (ScreenCast + PipeWire)."""
import logging
import random

from gi.repository import Gio, GLib

log = logging.getLogger("screenshare.portal")

BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"


class PortalError(Exception):
    pass


class ScreenCastPortal:
    """Asynchroner Ablauf: CreateSession -> SelectSources -> Start -> OpenPipeWireRemote.

    start(callback) ruft callback(result, error) im GLib-Hauptthread auf.
    result = {"fd": int, "node": int, "size": (w, h) | None, "restore_token": str | None}
    """

    def __init__(self, restore_token=None, allow_windows=True):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.session = None
        self.restore_token = restore_token
        self.allow_windows = allow_windows
        self._subs = []
        self._cb = None

    # ------------------------------------------------------------ helpers
    def _prop(self, name):
        try:
            res = self.bus.call_sync(BUS, PATH, "org.freedesktop.DBus.Properties", "Get",
                                     GLib.Variant("(ss)", (IFACE, name)), GLib.VariantType("(v)"),
                                     Gio.DBusCallFlags.NONE, 3000, None)
            return res.unpack()[0]
        except GLib.Error:
            return None

    def available(self):
        return self._prop("version") is not None

    def _token(self):
        return "screenshare%d" % random.randint(0, 2**31)

    def _request(self, method, params_builder, on_response):
        token = self._token()
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"

        def handler(_conn, _sender, _path, _iface, _signal, params):
            self.bus.signal_unsubscribe(sub_id)
            code, results = params.unpack()
            if code != 0:
                self._fail("Die Bildschirmfreigabe wurde abgebrochen." if code == 1 else
                           f"Portal-Fehler bei {method} (Code {code}).")
                return
            try:
                on_response(results)
            except Exception as e:  # noqa: BLE001
                log.exception("Portal-Antwort")
                self._fail(str(e))

        sub_id = self.bus.signal_subscribe(None, "org.freedesktop.portal.Request", "Response", req_path,
                                           None, Gio.DBusSignalFlags.NONE, handler)
        params = params_builder(token)

        def done(conn, res):
            try:
                conn.call_finish(res)
            except GLib.Error as e:
                self.bus.signal_unsubscribe(sub_id)
                self._fail(f"Portal-Aufruf {method} fehlgeschlagen: {e.message}")

        self.bus.call(BUS, PATH, IFACE, method, params, GLib.VariantType("(o)"),
                      Gio.DBusCallFlags.NONE, -1, None, done)

    def _fail(self, msg):
        cb, self._cb = self._cb, None
        self.close()
        if cb:
            cb(None, msg)

    # ------------------------------------------------------------ flow
    def start(self, callback):
        self._cb = callback
        if not self.available():
            self._fail("Das Bildschirm-Portal (xdg-desktop-portal) ist nicht verfügbar. "
                       "Bitte 'xdg-desktop-portal-gnome' bzw. '-gtk' installieren.")
            return
        self._request("CreateSession", lambda tok: GLib.Variant("(a{sv})", ({
            "handle_token": GLib.Variant("s", tok),
            "session_handle_token": GLib.Variant("s", self._token()),
        },)), self._on_session)

    def _on_session(self, results):
        self.session = results["session_handle"]
        version = self._prop("version") or 1
        types = self._prop("AvailableSourceTypes") or 1
        cursor_modes = self._prop("AvailableCursorModes") or 1

        def build(tok):
            opts = {
                "handle_token": GLib.Variant("s", tok),
                "types": GLib.Variant("u", (1 | 2) & types if self.allow_windows else 1),
                "multiple": GLib.Variant("b", False),
            }
            if cursor_modes & 2:  # Mauszeiger ins Bild einbetten
                opts["cursor_mode"] = GLib.Variant("u", 2)
            if version >= 4:
                opts["persist_mode"] = GLib.Variant("u", 2)  # Auswahl merken
                if self.restore_token:
                    opts["restore_token"] = GLib.Variant("s", self.restore_token)
            return GLib.Variant("(oa{sv})", (self.session, opts))

        self._request("SelectSources", build, self._on_selected)

    def _on_selected(self, _results):
        self._request("Start", lambda tok: GLib.Variant("(osa{sv})", (self.session, "", {
            "handle_token": GLib.Variant("s", tok)})), self._on_started)

    def _on_started(self, results):
        streams = results.get("streams") or []
        if not streams:
            raise PortalError("Es wurde kein Bildschirm ausgewählt.")
        node, props = streams[0]
        size = props.get("size")
        self.restore_token = results.get("restore_token", self.restore_token)
        fd = self.open_remote()
        cb, self._cb = self._cb, None
        if cb:
            cb({"fd": fd, "node": int(node), "size": tuple(size) if size else None,
                "restore_token": self.restore_token}, None)

    def open_remote(self):
        """Neuer PipeWire-Zugang für dieselbe Freigabe (z. B. nach einem Neustart der Aufnahme)."""
        res, fds = self.bus.call_with_unix_fd_list_sync(
            BUS, PATH, IFACE, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session, {})), GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE, -1, None, None)
        return fds.get(res.unpack()[0])

    def close(self):
        if self.session:
            try:
                self.bus.call_sync(BUS, self.session, "org.freedesktop.portal.Session", "Close",
                                   None, None, Gio.DBusCallFlags.NONE, 2000, None)
            except GLib.Error:
                pass
            self.session = None
