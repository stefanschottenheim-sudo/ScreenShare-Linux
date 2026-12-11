"""Bildschirmaufnahme und H.264/AAC-Kodierung mit GStreamer.

Zwei Ausgabeformen:
  * "hls": HTTP Live Streaming (kurze .ts-Segmente + Playlist) für Google Cast und AirPlay
  * "ts":  ein durchgehender MPEG-TS-Strom für DLNA-Fernseher
  * "fmp4": ein durchgehender fragmentierter MP4-Strom (geringere Verzögerung bei Google Cast)
"""
import logging
import os
import queue
import shutil
import tempfile
import threading

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

log = logging.getLogger("screenshare.streamer")
Gst.init(None)


def has(element):
    return Gst.ElementFactory.find(element) is not None


def missing_elements(need_audio=True, wayland=False):
    need = ["videoconvert", "videoscale", "videorate", "h264parse", "mpegtsmux", "hlssink2"]
    need.append("pipewiresrc" if wayland else "ximagesrc")
    if not (has("x264enc") or has("openh264enc")):
        need.append("x264enc")
    if need_audio:
        need += ["pulsesrc", "aacparse"]
    return [e for e in need if not has(e)]


def fit(w, h, max_w, max_h):
    scale = min(max_w / w, max_h / h, 1.0)
    return max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)


def pick_encoder(hw, kbps, fps):
    gop = fps  # ein Keyframe pro Sekunde -> 1-s-Segmente
    if hw:
        if has("vah264enc"):
            return f"vah264enc bitrate={kbps} key-int-max={gop} b-frames=0 rate-control=cbr"
        if has("vaapih264enc"):
            return f"vaapih264enc bitrate={kbps} keyframe-period={gop} max-bframes=0 rate-control=cbr"
    if has("x264enc"):
        return (f"x264enc tune=zerolatency speed-preset=ultrafast bitrate={kbps} key-int-max={gop} "
                f"bframes=0 byte-stream=true ! video/x-h264,profile=main")
    return f"openh264enc bitrate={kbps * 1000} gop-size={gop} complexity=low"


def pick_aac():
    for name, opts in (("avenc_aac", "bitrate=160000"), ("fdkaacenc", "bitrate=160000"),
                       ("voaacenc", "bitrate=160000"), ("faac", "")):
        if has(name):
            return f"{name} {opts}".strip()
    return None


class Streamer:
    def __init__(self, mode, source, quality, audio_device=None, hw_encoder=False, on_error=None, wfd=None):
        """
        mode:   "hls" oder "ts"
        source: {"type": "x11", "x":..,"y":..,"w":..,"h":..} oder
                {"type": "pipewire", "fd":.., "node":.., "size": (w,h)|None}
        quality: (label, max_w, max_h, fps, kbps)
        """
        self.mode = mode
        self.source = source
        self.quality = quality
        self.audio_device = audio_device
        self.hw = hw_encoder
        self.on_error = on_error
        self.wfd = wfd  # Miracast: {"host":..., "port":..., "width":..., "height":...}
        self.pipeline = None
        self.workdir = tempfile.mkdtemp(prefix="screenshare-")
        self._clients = {}      # Queue -> bereit (bei fmp4 erst ab dem nächsten Fragment)
        self._init = b""         # fmp4: Kopf (ftyp+moov), den jeder neue Client zuerst bekommt
        self._seen_moof = False
        self._lock = threading.Lock()

    # ----------------------------------------------------------- pipeline
    def _video_src(self):
        _label, max_w, max_h, fps, _kbps = self.quality
        s = self.source
        if self.wfd:
            # Miracast verlangt exakt die ausgehandelte Auflösung (Rest mit schwarzem Rand)
            w, h = self.wfd["width"], self.wfd["height"]
            fps = 30
            if s["type"] == "x11":
                src = (f"ximagesrc use-damage=false show-pointer=true startx={s['x']} starty={s['y']} "
                       f"endx={s['x'] + s['w'] - 1} endy={s['y'] + s['h'] - 1}")
            else:
                src = (f"pipewiresrc fd={s['fd']} path={s['node']} do-timestamp=true keepalive-time=1000 "
                       f"always-copy=true")
        elif s["type"] == "x11":
            w, h = fit(s["w"], s["h"], max_w, max_h)
            src = (f"ximagesrc use-damage=false show-pointer=true startx={s['x']} starty={s['y']} "
                   f"endx={s['x'] + s['w'] - 1} endy={s['y'] + s['h'] - 1}")
        else:
            sw, sh = s.get("size") or (1920, 1080)
            w, h = fit(sw, sh, max_w, max_h)
            src = f"pipewiresrc fd={s['fd']} path={s['node']} do-timestamp=true keepalive-time=1000 always-copy=true"
        return (f"{src} ! queue leaky=downstream max-size-buffers=3 ! videoconvert ! videorate ! "
                f"videoscale add-borders=true ! "
                f"video/x-raw,format=I420,width={w},height={h},pixel-aspect-ratio=1/1,framerate={fps}/1")

    def describe(self, with_audio=True):
        _label, _w, _h, fps, kbps = self.quality
        enc = pick_encoder(self.hw, kbps, fps)
        if self.mode == "hls":
            seg = os.path.join(self.workdir, "seg%05d.ts")
            pl = os.path.join(self.workdir, "live.m3u8")
            sink = (f"hlssink2 name=mux location={seg} playlist-location={pl} target-duration=1 "
                    f"playlist-length=3 max-files=10 send-keyframe-requests=true")
        elif self.mode == "wfd":
            sink = (f"mpegtsmux name=mux alignment=7 ! queue max-size-buffers=1 ! "
                    f"rtpmp2tpay ssrc=1 perfect-rtptime=false timestamp-offset=0 seqnum-offset=0 ! "
                    f"udpsink host={self.wfd['host']} port={self.wfd['port']} sync=false async=false")
            # WFD: nur H.264 Constrained Baseline, kein CABAC
            if has("x264enc") and not (self.hw and (has("vah264enc") or has("vaapih264enc"))):
                enc = (f"x264enc tune=zerolatency speed-preset=ultrafast bitrate={kbps} key-int-max=30 "
                       f"bframes=0 cabac=false dct8x8=false byte-stream=true ! "
                       f"video/x-h264,profile=constrained-baseline")
        elif self.mode == "fmp4":
            sink = ("mp4mux name=mux fragment-duration=1000 streamable=true faststart=false ! "
                    "appsink name=out emit-signals=true sync=false max-buffers=200 drop=false")
        else:
            sink = ("mpegtsmux name=mux alignment=7 ! appsink name=out emit-signals=true sync=false "
                    "max-buffers=200 drop=true")
        vpad, apad = {"hls": ("mux.video", "mux.audio"),
                      "wfd": ("mux.sink_4113", "mux.sink_4352")}.get(self.mode, ("mux.", "mux."))
        parts = [f"{sink}",
                 f"{self._video_src()} ! queue max-size-time=500000000 leaky=downstream ! {enc} ! "
                 f"h264parse config-interval=-1 ! queue ! {vpad}"]
        aac = pick_aac()
        if with_audio and self.audio_device and aac:
            parts.append(
                f"pulsesrc device={self.audio_device} do-timestamp=true ! queue leaky=downstream "
                f"max-size-time=500000000 ! audioconvert ! audioresample ! "
                f"audio/x-raw,rate=48000,channels=2 ! {aac} ! aacparse ! queue ! {apad}")
        return "  ".join(parts)

    def start(self, with_audio=True):
        desc = self.describe(with_audio)
        log.info("GStreamer-Pipeline: %s", desc)
        self.pipeline = Gst.parse_launch(desc)
        if self.mode in ("ts", "fmp4"):
            out = self.pipeline.get_by_name("out")
            out.connect("new-sample", self._on_sample)
            self._appsink = out
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        bus.connect("message::warning", lambda _b, m: log.warning("GStreamer: %s", m.parse_warning()[0].message))
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Die Aufnahme-Pipeline konnte nicht gestartet werden.")

    def _on_bus_error(self, _bus, msg):
        err, dbg = msg.parse_error()
        log.error("GStreamer-Fehler: %s (%s)", err.message, dbg)
        if self.on_error:
            self.on_error(err.message, msg.src.get_name() if msg.src else "")

    def stop(self):
        if self.pipeline:
            self.pipeline.send_event(Gst.Event.new_eos())
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        with self._lock:
            for q in self._clients:
                q.put(None)
            self._clients.clear()
        shutil.rmtree(self.workdir, ignore_errors=True)

    # ----------------------------------------------------------- HLS helpers
    def segment_count(self):
        try:
            with open(os.path.join(self.workdir, "live.m3u8"), encoding="utf-8") as f:
                return sum(1 for line in f if line.strip().endswith(".ts"))
        except OSError:
            return 0

    # ----------------------------------------------------------- TS broadcast
    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        data = bytes(info.data)
        buf.unmap(info)
        fragment_start = self.mode == "fmp4" and data[4:8] == b"moof"
        with self._lock:
            if self.mode == "fmp4" and not self._seen_moof:
                if fragment_start:
                    self._seen_moof = True
                else:
                    self._init += data
            for q, ready in list(self._clients.items()):
                if not ready:
                    if not fragment_start:
                        continue
                    self._clients[q] = True
                try:
                    q.put_nowait(data)
                except queue.Full:
                    # Client kommt nicht hinterher: neu am nächsten Fragment/Paket aufsetzen
                    while not q.empty():
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                    if self.mode == "fmp4":
                        q.put_nowait(self._init)
                        self._clients[q] = False
        return Gst.FlowReturn.OK

    def subscribe(self):
        q = queue.Queue(maxsize=600)
        with self._lock:
            if self.mode == "fmp4":
                if self._init:
                    q.put_nowait(self._init)
                self._clients[q] = False
            else:
                self._clients[q] = True
        self.request_keyframe()
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._clients.pop(q, None)

    def request_keyframe(self):
        if self.pipeline:
            ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
            GLib.idle_add(lambda: self.pipeline and self.pipeline.send_event(ev) and False)
