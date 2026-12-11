"""Kleiner HTTP-Server, der den Stream im lokalen Netz bereitstellt."""
import logging
import os
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("screenshare.http")

DLNA_FEATURES = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"


class StreamServer:
    PORTS = (8765, 8766, 8767, 0)

    def __init__(self):
        self.streamer = None
        self.httpd = None
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    pass

            def log_message(self, fmt, *args):
                log.debug("%s - %s", self.client_address[0], fmt % args)

            def _common(self, ctype, length=None):
                self.send_header("Content-Type", ctype)
                self.send_header("Access-Control-Allow-Origin", "*")  # Pflicht für Google Cast + HLS
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Cache-Control", "no-cache, no-store")
                if length is not None:
                    self.send_header("Content-Length", str(length))

            def do_OPTIONS(self):  # noqa: N802
                self.send_response(204)
                self._common("text/plain", 0)
                self.end_headers()

            def do_HEAD(self):  # noqa: N802
                self.do_GET(head=True)

            def do_GET(self, head=False):  # noqa: N802
                st = server.streamer
                path = self.path.split("?", 1)[0]
                if st is None:
                    self.send_error(503, "Keine aktive Freigabe")
                    return
                if path == "/live.ts" and st.mode == "ts":
                    self._stream_live(st, head, "video/mpeg")
                    return
                if path == "/live.mp4" and st.mode == "fmp4":
                    self._stream_live(st, head, "video/mp4")
                    return
                name = os.path.basename(path)
                if st.mode == "hls" and (name == "live.m3u8" or (name.startswith("seg") and name.endswith(".ts"))):
                    f = os.path.join(st.workdir, name)
                    try:
                        with open(f, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self._common("application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t",
                                 len(data))
                    self.end_headers()
                    if not head:
                        self.wfile.write(data)
                    return
                self.send_error(404)

            def _stream_live(self, st, head, ctype):
                self.send_response(200)
                self._common(ctype)
                self.send_header("Connection", "close")
                self.send_header("transferMode.dlna.org", "Streaming")
                self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
                self.end_headers()
                self.close_connection = True
                if head:
                    return
                q = st.subscribe()
                log.info("Stream-Client verbunden: %s", self.client_address[0])
                try:
                    while True:
                        try:
                            chunk = q.get(timeout=10)
                        except queue.Empty:
                            continue
                        if chunk is None:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    st.unsubscribe(q)
                    log.info("Stream-Client getrennt: %s", self.client_address[0])

        for port in self.PORTS:
            try:
                self.httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
                break
            except OSError:
                continue
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        log.info("HTTP-Server läuft auf Port %d", self.port)

    def shutdown(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
