"""GTK-Oberfläche: Gerät auswählen, verbinden, Freigabe beenden – ähnlich Win+K unter Windows."""
import argparse
import logging
import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, __version__  # noqa: E402
from .discovery import PROTOCOL_RANK, Discovery  # noqa: E402
from .targets import CastFallback, TargetError, make_target  # noqa: E402
from .util import (QUALITY, default_audio_monitor, load_settings, local_ip_for, save_settings,  # noqa: E402
                   session_type)

log = logging.getLogger("screenshare")

ICONS = {
    "cast": "video-display-symbolic",
    "airplay": "video-display-symbolic",
    "dlna": "video-display-symbolic",
    "mice": "network-wireless-symbolic",
    "miracast": "network-wireless-symbolic",
}


AUTO_ORDER = ["airplay", "mice", "cast", "dlna", "miracast"]
CONN_TYPES = [("auto", "Automatisch (beste Verbindung)"), ("airplay", "AirPlay"), ("mice", "Miracast"),
              ("cast", "Google Cast"), ("dlna", "DLNA")]
SHORT = {"airplay": "AirPlay", "mice": "Miracast", "cast": "Google Cast", "dlna": "DLNA", "miracast": "Miracast"}


def clean_name(name):
    for suffix in (" (2)", " (3)", " (4)"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


class DeviceRow(Gtk.ListBoxRow):
    """Ein Empfänger (eine IP-Adresse) mit allen Wegen, über die er erreichbar ist."""

    def __init__(self, group, device):
        super().__init__()
        self.group = group
        self.devices = {}
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin=10)
        box.pack_start(Gtk.Image.new_from_icon_name("video-display-symbolic", Gtk.IconSize.DND), False, False, 0)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.title = Gtk.Label(xalign=0, ellipsize=3)
        self.sub = Gtk.Label(xalign=0, ellipsize=3)
        self.sub.get_style_context().add_class("dim-label")
        texts.pack_start(self.title, False, False, 0)
        texts.pack_start(self.sub, False, False, 0)
        box.pack_start(texts, True, True, 0)
        self.state = Gtk.Label()
        box.pack_end(self.state, False, False, 0)
        self.add(box)
        self.add_device(device)

    def add_device(self, device):
        self.devices[device.protocol] = device
        self.refresh()

    def remove_key(self, key):
        for proto, dev in list(self.devices.items()):
            if dev.key == key:
                del self.devices[proto]
        self.refresh()

    def candidates(self, preferred="auto"):
        order = list(AUTO_ORDER)
        if preferred in self.devices:
            order.remove(preferred)
            order.insert(0, preferred)
        return [self.devices[p] for p in order if p in self.devices]

    @property
    def device(self):
        c = self.candidates()
        return c[0] if c else None

    @property
    def label(self):
        for p in ("cast", "airplay", "mice", "dlna", "miracast"):
            if p in self.devices:
                return clean_name(self.devices[p].label)
        return "?"

    def refresh(self):
        if not self.devices:
            return
        self.title.set_markup(f"<b>{GLib.markup_escape_text(self.label)}</b>")
        protos = [SHORT[p] for p in AUTO_ORDER if p in self.devices]
        host = self.device.host
        self.sub.set_text(" · ".join(protos) + (f"  ·  {host}" if host else ""))

    def set_active(self, text):
        self.state.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>" if text else "")


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Bildschirm teilen")
        self.app = app
        self.set_default_size(460, 560)
        self.set_icon_name("screenshare")
        self.connect("delete-event", self._on_delete)
        self.connect("key-press-event", self._on_key)

        hb = Gtk.HeaderBar(show_close_button=True, title="Bildschirm teilen",
                           subtitle="AirPlay · Miracast · Google Cast · DLNA")
        self.set_titlebar(hb)
        refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        refresh.set_tooltip_text("Erneut nach Geräten suchen")
        refresh.connect("clicked", lambda *_: app.refresh_devices())
        hb.pack_start(refresh)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.add(outer)

        head = Gtk.Box(spacing=8)
        self.spinner = Gtk.Spinner()
        self.spinner.start()
        head.pack_start(Gtk.Label(label="Geräte im Netzwerk", xalign=0), False, False, 0)
        head.pack_end(self.spinner, False, False, 0)
        outer.pack_start(head, False, False, 0)

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.set_activate_on_single_click(False)
        self.listbox.set_sort_func(self._sort)
        self.listbox.connect("row-activated", lambda _lb, row: app.connect_row(row))
        self.listbox.set_placeholder(Gtk.Label(label="Suche läuft …"))
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.add(self.listbox)
        frame = Gtk.Frame()
        frame.add(sw)
        outer.pack_start(frame, True, True, 0)

        # Optionen
        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        r = 0
        s = app.settings
        if session_type() != "wayland":
            grid.attach(Gtk.Label(label="Bildschirm:", xalign=0), 0, r, 1, 1)
            self.monitor_combo = Gtk.ComboBoxText(hexpand=True)
            for i, (name, _geo) in enumerate(app.monitors()):
                self.monitor_combo.append(str(i), name)
            self.monitor_combo.set_active_id(str(s.get("monitor", 0)))
            if self.monitor_combo.get_active() < 0:
                self.monitor_combo.set_active(0)
            grid.attach(self.monitor_combo, 1, r, 1, 1)
            r += 1
        else:
            self.monitor_combo = None
        grid.attach(Gtk.Label(label="Verbindung:", xalign=0), 0, r, 1, 1)
        self.conn_combo = Gtk.ComboBoxText(hexpand=True)
        for key, text in CONN_TYPES:
            self.conn_combo.append(key, text)
        self.conn_combo.set_active_id(s.get("conn_type", "auto"))
        if self.conn_combo.get_active() < 0:
            self.conn_combo.set_active(0)
        grid.attach(self.conn_combo, 1, r, 1, 1)
        r += 1
        grid.attach(Gtk.Label(label="Qualität:", xalign=0), 0, r, 1, 1)
        self.quality_combo = Gtk.ComboBoxText(hexpand=True)
        for key, q in QUALITY.items():
            self.quality_combo.append(key, q[0])
        self.quality_combo.set_active_id(s.get("quality", "balanced"))
        grid.attach(self.quality_combo, 1, r, 1, 1)
        r += 1
        self.audio_check = Gtk.CheckButton(label="Ton mitsenden")
        self.audio_check.set_active(s.get("audio", True))
        grid.attach(self.audio_check, 0, r, 2, 1)
        outer.pack_start(grid, False, False, 0)

        # Status + Buttons
        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.status.set_text("Gerät doppelt anklicken oder auswählen und „Verbinden“ drücken.")
        outer.pack_start(self.status, False, False, 0)

        btns = Gtk.Box(spacing=8)
        self.stop_btn = Gtk.Button(label="Freigabe beenden")
        self.stop_btn.get_style_context().add_class("destructive-action")
        self.stop_btn.connect("clicked", lambda *_: app.stop_sharing())
        self.stop_btn.set_sensitive(False)
        self.connect_btn = Gtk.Button(label="Verbinden")
        self.connect_btn.get_style_context().add_class("suggested-action")
        self.connect_btn.connect("clicked", self._on_connect_clicked)
        btns.pack_end(self.connect_btn, False, False, 0)
        btns.pack_end(self.stop_btn, False, False, 0)
        outer.pack_start(btns, False, False, 0)

        self.rows = {}
        self.key_to_group = {}

    # ---------------------------------------------------------------
    @staticmethod
    def _sort(a, b):
        ka, kb = a.label.lower(), b.label.lower()
        return (ka > kb) - (ka < kb)

    def add_device(self, dev):
        group = dev.host or dev.key
        self.key_to_group[dev.key] = group
        row = self.rows.get(group)
        if row:
            row.add_device(dev)
            self.listbox.invalidate_sort()
        else:
            row = DeviceRow(group, dev)
            self.rows[group] = row
            self.listbox.add(row)
            row.show_all()
            if self.app.settings.get("last_device") == group:
                self.listbox.select_row(row)
        return False

    def remove_device(self, key):
        group = self.key_to_group.pop(key, None)
        row = self.rows.get(group)
        if not row:
            return False
        row.remove_key(key)
        if not row.devices and not self.app.is_sharing_with(group):
            self.listbox.remove(self.rows.pop(group))
        return False

    def clear_devices(self):
        for group in list(self.rows):
            if not self.app.is_sharing_with(group):
                self.listbox.remove(self.rows.pop(group))

    def _on_connect_clicked(self, *_):
        row = self.listbox.get_selected_row()
        if not row:
            self.set_status("Bitte zuerst ein Gerät auswählen.")
            return
        self.app.connect_row(row)

    def set_status(self, text, busy=False):
        self.status.set_text(text)
        if busy:
            self.spinner.start()
        return False

    def set_sharing(self, group, text):
        for k, row in self.rows.items():
            row.set_active(text if k == group else "")
        self.stop_btn.set_sensitive(group is not None)

    def options(self):
        return {
            "monitor": int(self.monitor_combo.get_active_id() or 0) if self.monitor_combo else 0,
            "quality": self.quality_combo.get_active_id() or "balanced",
            "audio": self.audio_check.get_active(),
            "conn_type": self.conn_combo.get_active_id() or "auto",
        }

    def _on_delete(self, *_):
        if self.app.sharing:
            self.hide()
            self.app.notify("Die Freigabe läuft weiter",
                            "Fenster wieder öffnen (z. B. mit Super+K), um sie zu beenden.")
            return True
        return False

    def _on_key(self, _w, ev):
        if ev.keyval == Gdk.KEY_Escape and not self.app.sharing:
            self.close()
            return True
        return False


class ScreenShareApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.settings = load_settings()
        self.win = None
        self.discovery = None
        self.server = None
        self.streamer = None
        self.target = None
        self.portal = None
        self.sharing = None   # Gerät, mit dem gerade geteilt wird
        self._session = 0     # erhöht sich bei jedem Verbinden/Beenden, um veraltete Callbacks zu ignorieren
        self._audio_retry = False
        self._group = None
        self._candidates = []
        self._failures = []
        self._is_connected = False

    # ---------------------------------------------------------------- lifecycle
    def do_startup(self):
        Gtk.Application.do_startup(self)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self):
        if not self.win:
            self.win = MainWindow(self)
            self.win.show_all()
            self.discovery = Discovery(
                on_add=lambda d: GLib.idle_add(self.win.add_device, d),
                on_remove=lambda k: GLib.idle_add(self.win.remove_device, k))
            self.discovery.start()
            GLib.timeout_add_seconds(8, self._search_settled)
        self.win.present()

    def do_shutdown(self):
        self.stop_sharing(quiet=True)
        if self.discovery:
            self.discovery.stop()
        if self.server:
            self.server.shutdown()
        Gtk.Application.do_shutdown(self)

    def _search_settled(self):
        self.win.spinner.stop()
        if not self.win.rows and not self.sharing:
            self.win.set_status("Noch keine Empfänger gefunden. Sind Empfänger und PC im selben Netz? "
                                "Gast- und Firmen-WLANs blockieren die Gerätesuche oft.")
        return False

    def refresh_devices(self):
        self.win.clear_devices()
        self.win.spinner.start()
        self.discovery.refresh()
        GLib.timeout_add_seconds(8, self._search_settled)

    def notify(self, title, body):
        n = Gio.Notification.new(title)
        n.set_body(body)
        self.send_notification("screenshare", n)

    def is_sharing_with(self, group):
        return self.sharing is not None and self._group == group

    # ---------------------------------------------------------------- monitors (X11)
    @staticmethod
    def monitors():
        disp = Gdk.Display.get_default()
        result = []
        n = disp.get_n_monitors()
        for i in range(n):
            m = disp.get_monitor(i)
            g = m.get_geometry()
            sf = m.get_scale_factor()
            geo = (g.x * sf, g.y * sf, g.width * sf, g.height * sf)
            name = m.get_model() or f"Bildschirm {i + 1}"
            prim = " (Hauptbildschirm)" if m.is_primary() else ""
            result.append((f"{name}{prim} – {geo[2]}×{geo[3]}", geo))
        if n > 1:
            # ganzer Desktop über alle Monitore
            scr = disp.get_default_screen()
            root = scr.get_root_window()
            w, h = root.get_width() * root.get_scale_factor(), root.get_height() * root.get_scale_factor()
            result.append((f"Alle Bildschirme – {w}×{h}", (0, 0, w, h)))
        return result

    # ---------------------------------------------------------------- connect
    def connect_row(self, row):
        if self.sharing:
            self.stop_sharing(quiet=True)
        conn = self.win.options()["conn_type"]
        cands = row.candidates(conn)
        if conn != "auto":
            # fest gewählte Verbindungsart: kein Ausweichen auf andere Wege
            cands = [d for d in cands if d.protocol == conn]
            if not cands:
                self.win.set_status(f"„{row.label}“ bietet {SHORT.get(conn, conn)} nicht an. "
                                    "Andere Verbindungsart wählen oder „Automatisch“.")
                return
        if not cands:
            return
        self._group = row.group
        self._candidates = cands[1:]
        self._failures = []
        self.connect_device(cands[0])

    def connect_device(self, device):
        if self.sharing:
            self.stop_sharing(quiet=True, keep_plan=True)
        opts = self.win.options()
        self.settings.update(opts)
        self.settings["last_device"] = self._group
        save_settings(self.settings)
        self._is_connected = False

        session_box = {}
        target = make_target(
            device,
            on_play=lambda host, port, w, h, audio: self._wfd_play_blocking(session_box, host, port, w, h, audio),
            on_idr=lambda: self.streamer and self.streamer.request_keyframe(),
            cast_hls=device.key in self.settings.get("cast_hls", []),
            audio=opts["audio"],
            quality=QUALITY["smooth"] if opts["quality"] == "smooth" else None,
            ask_pin=self._ask_pin_blocking,
            on_ended=lambda msg: GLib.idle_add(
                lambda: session_box.get("s") == self._session and self._error(msg)))
        if target.mode is None:  # Miracast -> GNOME Network Displays
            try:
                target.start()
                self.win.set_status("GNOME Network Displays wurde geöffnet. Dort den Fernseher/Beamer auswählen. "
                                    "Wird nichts gefunden, unterstützt der WLAN-Adapter evtl. kein WiFi Direct "
                                    "(siehe README, Abschnitt Miracast).")
            except TargetError as e:
                self._error(str(e))
            return

        self._session += 1
        session = self._session
        self.target = target
        self.sharing = device
        self._audio_retry = False
        self.win.set_sharing(self._group, "verbinde …")
        self.win.set_status(f"Verbinde per {SHORT.get(device.protocol, '')} mit {clean_name(device.label)} …",
                            busy=True)
        session_box["s"] = session

        if target.mode == "external":  # AirPlay-Spiegeln: doubletake nimmt selbst auf
            if session_type() == "wayland":
                self.win.set_status("Verbinde per AirPlay … Bitte ggf. im Systemdialog den Bildschirm auswählen.",
                                    busy=True)
            self._run_target(session, None)
            return

        if session_type() == "wayland":
            from .portal import ScreenCastPortal
            self.portal = ScreenCastPortal(restore_token=self.settings.get("restore_token"))
            self.win.set_status("Bitte im Systemdialog den Bildschirm auswählen, der geteilt werden soll …")
            self.portal.start(lambda res, err: self._on_portal(session, res, err))
        else:
            mons = self.monitors()
            idx = min(opts["monitor"], len(mons) - 1)
            x, y, w, h = mons[idx][1]
            self._start_stream(session, {"type": "x11", "x": x, "y": y, "w": w, "h": h})

    def _on_portal(self, session, res, err):
        if session != self._session:
            return
        if err:
            self._error(err)
            return
        if res.get("restore_token"):
            self.settings["restore_token"] = res["restore_token"]
            save_settings(self.settings)
        self._start_stream(session, {"type": "pipewire", "fd": res["fd"], "node": res["node"],
                                     "size": res["size"]})

    def _start_stream(self, session, source, with_audio=None):
        from .httpserver import StreamServer
        from .streamer import Streamer, missing_elements

        opts = self.win.options()
        if self.target.mode == "wfd":  # Miracast: Aufnahme startet erst, wenn der Empfänger PLAY sagt
            self._source = source
            self._run_target(session, None)
            return
        if with_audio is None:
            with_audio = opts["audio"]
        audio_dev = default_audio_monitor() if with_audio else None
        missing = missing_elements(need_audio=bool(audio_dev), wayland=source["type"] == "pipewire")
        if missing:
            self._error("Es fehlen GStreamer-Bausteine: " + ", ".join(missing) +
                        ".\nBitte install.sh erneut ausführen.")
            return
        if not self.server:
            self.server = StreamServer()
        self.streamer = Streamer(self.target.mode, source, QUALITY[opts["quality"]], audio_device=audio_dev,
                                 hw_encoder=self.settings.get("hw_encoder", False),
                                 on_error=lambda msg, src: self._on_stream_error(session, source, msg, src))
        self.server.streamer = self.streamer
        try:
            self.streamer.start(with_audio=bool(audio_dev))
        except Exception as e:  # noqa: BLE001
            self._error(f"Aufnahme konnte nicht starten: {e}")
            return
        self._source = source
        if self.target.mode == "hls":
            self.win.set_status("Stream wird vorbereitet …", busy=True)
            started = time.monotonic()

            def wait_segments():
                if session != self._session or not self.streamer:
                    return False
                if self.streamer.segment_count() >= 2:
                    self._send_to_device(session)
                    return False
                if time.monotonic() - started > 20:
                    self._error("Der Stream startet nicht (keine Videodaten). Siehe Terminal-Ausgabe mit --debug.")
                    return False
                return True

            GLib.timeout_add(250, wait_segments)
        elif self.target.mode == "fmp4":
            started = time.monotonic()

            def wait_fragment():
                if session != self._session or not self.streamer:
                    return False
                if self.streamer._seen_moof or time.monotonic() - started > 5:
                    self._send_to_device(session)
                    return False
                return True

            GLib.timeout_add(100, wait_fragment)
        else:
            self._send_to_device(session)

    def _on_stream_error(self, session, source, msg, src):
        if session != self._session:
            return
        if src.startswith("pulsesrc") and not self._audio_retry:
            # Ton macht Probleme -> ohne Ton neu starten, statt ganz abzubrechen
            self._audio_retry = True
            log.warning("Tonaufnahme fehlgeschlagen (%s), starte ohne Ton neu", msg)
            if self.streamer:
                self.streamer.stop()
            self._start_stream(session, source, with_audio=False)
            return
        self._error(f"Aufnahmefehler: {msg}")

    def _send_to_device(self, session):
        dev = self.sharing
        url = f"http://{local_ip_for(dev.host)}:{self.server.port}{self.target.stream_path}"
        log.info("Stream-URL: %s", url)
        self.win.set_status(f"Sende an {dev.label} …", busy=True)
        self._run_target(session, url)

    def _run_target(self, session, url):
        dev = self.sharing
        target = self.target

        def worker():
            try:
                target.start(url)
            except CastFallback:
                GLib.idle_add(lambda: session == self._session and self._cast_fallback(session))
                return
            except Exception as e:  # noqa: BLE001
                log.exception("Verbinden fehlgeschlagen")
                msg = str(e) or type(e).__name__
                GLib.idle_add(lambda: session == self._session and self._error(msg))
                return
            GLib.idle_add(lambda: session == self._session and self._connected(dev))

        threading.Thread(target=worker, daemon=True).start()

    def _cast_fallback(self, session):
        """Schneller MP4-Strom wird nicht abgespielt -> auf HLS umstellen und merken."""
        dev = self.sharing
        log.info("%s spielt den MP4-Livestream nicht ab, wechsle zu HLS", dev.label)
        lst = self.settings.setdefault("cast_hls", [])
        if dev.key not in lst:
            lst.append(dev.key)
            save_settings(self.settings)
        self.win.set_status("Dieses Gerät braucht den kompatiblen Modus (HLS), starte neu …", busy=True)
        if self.streamer:
            self.streamer.stop()
            self.streamer = None
        self.target.set_hls(True)
        source = dict(self._source)
        if source["type"] == "pipewire" and self.portal:
            source["fd"] = self.portal.open_remote()
        self._start_stream(session, source)
        return False

    def _wfd_play_blocking(self, session_box, host, port, width, height, audio):
        """Vom Miracast-Thread aufgerufen, sobald der Empfänger PLAY schickt."""
        from .streamer import Streamer
        done = threading.Event()
        box = {}

        def start():
            try:
                if session_box.get("s") != self._session:
                    raise RuntimeError("abgebrochen")
                opts = self.win.options()
                audio_dev = default_audio_monitor() if (audio and opts["audio"]) else None
                q = QUALITY["high" if height >= 1080 else "balanced"]
                self.streamer = Streamer("wfd", self._source, q, audio_device=audio_dev,
                                         hw_encoder=self.settings.get("hw_encoder", False),
                                         on_error=lambda msg, src: self._error(f"Aufnahmefehler: {msg}"),
                                         wfd={"host": host, "port": port, "width": width, "height": height})
                self.streamer.start(with_audio=bool(audio_dev))
            except Exception as e:  # noqa: BLE001
                box["err"] = e
            done.set()
            return False

        GLib.idle_add(start)
        done.wait(15)
        if "err" in box:
            raise box["err"]

    def _ask_pin_blocking(self, is_pin):
        """Wird aus dem Hintergrund-Thread aufgerufen; zeigt einen Dialog und wartet auf die Eingabe."""
        done = threading.Event()
        box = {}

        def show():
            dlg = Gtk.Dialog(title="AirPlay-Kopplung", transient_for=self.win, modal=True)
            dlg.add_buttons("Abbrechen", Gtk.ResponseType.CANCEL, "Koppeln", Gtk.ResponseType.OK)
            dlg.set_default_response(Gtk.ResponseType.OK)
            area = dlg.get_content_area()
            area.set_spacing(8)
            area.set_border_width(12)
            text = ("Bitte den Code eingeben, der jetzt auf dem Empfänger angezeigt wird:" if is_pin else
                    "Der Empfänger verlangt einen Code bzw. ein Passwort. Bei AirServer steht er auf dem "
                    "Bildschirm des Empfängers oder in dessen Einstellungen:")
            lbl = Gtk.Label(label=text, wrap=True, xalign=0, max_width_chars=45)
            entry = Gtk.Entry(activates_default=True)
            area.add(lbl)
            area.add(entry)
            dlg.show_all()
            self.win.present()
            resp = dlg.run()
            box["v"] = entry.get_text() if resp == Gtk.ResponseType.OK else None
            dlg.destroy()
            done.set()
            return False

        GLib.idle_add(show)
        done.wait()
        return box.get("v")

    def _connected(self, dev):
        self._is_connected = True
        self._candidates = []
        self.win.spinner.stop()
        self.win.set_sharing(self._group, f"● {SHORT.get(dev.protocol, '')}")
        hint = ""
        if dev.protocol == "cast":
            hint = (" (kompatibler Modus: Bild läuft einige Sekunden verzögert)" if self.target.use_hls
                    else " (Verzögerung ca. 1–2 Sekunden)")
        elif dev.protocol == "dlna":
            hint = " (Verzögerung je nach Fernseher einige Sekunden)"
        name = clean_name(dev.label)
        self.win.set_status(f"Dein Bildschirm wird per {SHORT.get(dev.protocol, '')} auf „{name}“ gezeigt.{hint}")
        self.notify("Bildschirm wird geteilt", f"Ziel: {name}")
        return False

    def _error(self, text):
        dev = self.sharing
        if dev and not self._is_connected:
            self._failures.append(f"{SHORT.get(dev.protocol, dev.protocol)}: {text}")
            if self._candidates:
                nxt = self._candidates.pop(0)
                log.info("%s fehlgeschlagen (%s), versuche %s", dev.protocol, text, nxt.protocol)
                self.stop_sharing(quiet=True, keep_plan=True)
                self.win.set_status(f"{SHORT.get(dev.protocol)} ging nicht, versuche {SHORT.get(nxt.protocol)} …",
                                    busy=True)
                GLib.idle_add(lambda: self.connect_device(nxt) and False)
                return False
            if len(self._failures) > 1:
                text = "Keine Verbindungsart hat funktioniert:\n\n" + "\n\n".join(self._failures)
        self.stop_sharing(quiet=True)
        self.win.spinner.stop()
        self.win.set_status("⚠ " + text + f"\n\nAusführliches Protokoll: {LOG_FILE.replace(os.path.expanduser('~'), '~')}")
        self.win.present()
        return False

    def stop_sharing(self, quiet=False, keep_plan=False):
        self._session += 1
        if not keep_plan:
            self._candidates = []
        target, streamer, portal = self.target, self.streamer, self.portal
        self.target = self.streamer = self.portal = None
        if self.server:
            self.server.streamer = None
        if target:
            threading.Thread(target=target.stop, daemon=True).start()
        if streamer:
            streamer.stop()
        if portal:
            portal.close()
        was = self.sharing
        self.sharing = None
        if self.win:
            self.win.set_sharing(None, "")
            if not quiet and was:
                self.win.set_status(f"Freigabe an „{clean_name(was.label)}“ beendet.")


LOG_FILE = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "screenshare",
                        "screenshare.log")


def setup_logging(debug):
    """Konsole: INFO (oder DEBUG mit --debug). Datei: immer alles, für die Fehlersuche."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(name)s: %(message)s", "%H:%M:%S")
    con = logging.StreamHandler()
    con.setLevel(logging.DEBUG if debug else logging.INFO)
    con.setFormatter(fmt)
    root.addHandler(con)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=1, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        root.addHandler(fh)
        logging.getLogger("screenshare").info("===== ScreenShare %s gestartet, Sitzung: %s =====", __version__,
                                              session_type())
    except OSError:
        pass
    for noisy in ("zeroconf", "pychromecast", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.INFO)


def main(argv=None):
    p = argparse.ArgumentParser(prog="screenshare", description="Bildschirm kabellos teilen")
    p.add_argument("--debug", action="store_true", help="ausführliche Ausgabe im Terminal")
    p.add_argument("--list", action="store_true", help="nur Geräte suchen und auflisten (ohne Fenster)")
    p.add_argument("--version", action="version", version=f"ScreenShare {__version__}")
    args = p.parse_args(argv)
    setup_logging(args.debug)
    if args.list:
        return list_devices()
    app = ScreenShareApp()
    return app.run([sys.argv[0]])


def mirror_bit(features):
    """Bit 7 der AirPlay-Features = Bildschirmspiegeln."""
    try:
        low = features.split(",")[0]
        return "ja" if int(low, 16) & (1 << 7) else "NEIN"
    except ValueError:
        return "unbekannt"


def list_devices(seconds=8):
    found = {}
    d = Discovery(on_add=lambda dev: found.__setitem__(dev.key, dev), on_remove=lambda k: None)
    d.start()
    print(f"Suche {seconds} Sekunden nach Empfängern …")
    time.sleep(seconds)
    d.stop()
    if not found:
        print("Keine Geräte gefunden.")
    for dev in sorted(found.values(), key=lambda x: (PROTOCOL_RANK.get(x.protocol, 9), x.name)):
        print(f"  {dev.name:35s} {dev.subtitle}")
        if dev.protocol == "airplay":
            feats = dev.extra.get("features", "")
            print(f"      features={feats}  Bildschirmspiegeln angeboten: {mirror_bit(feats)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
