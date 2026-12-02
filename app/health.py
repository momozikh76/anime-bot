import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

STARTED = time.time()


class _Health(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str = "text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/healthz"):
            info = {"status": "ok", "uptime_seconds": int(time.time() - STARTED)}
            try:
                from . import db
                info["active_jobs"] = db.active_jobs()
            except Exception:
                pass
            body = json.dumps(info).encode()
            self._send(200, body, "application/json")
            return
        if self.path.startswith("/diag"):
            info = {}
            try:
                from . import downloader
                info["ffmpeg"] = downloader.ffmpeg_version()
                info["hls_flags"] = downloader.hls_flags()
                info["free_gb"] = round(downloader.free_gb(), 1)
            except Exception as exc:
                info["error"] = str(exc)[:200]
            body = json.dumps(info).encode()
            self._send(200, body, "application/json")
            return
        self._send(200, b"ok")

    def do_HEAD(self):
        self._send(200, b"")

    def log_message(self, *a):
        pass


def _self_ping(url: str, every: int = 300):
    import urllib.request
    while True:
        time.sleep(every)
        try:
            urllib.request.urlopen(url, timeout=45).read()
        except Exception:
            pass


def start_health_server(port: int = None):
    port = port or int(os.getenv("PORT", "7860"))
    srv = HTTPServer(("0.0.0.0", port), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # Render and similar free hosts stop an idle service. Pinging our own public URL
    # keeps it warm; the GitHub keepalive workflow is the external safety net.
    public = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL")
    if public:
        threading.Thread(target=_self_ping, args=(public,), daemon=True).start()
