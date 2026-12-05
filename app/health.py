import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STARTED = time.time()


class _Health(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: bytes, ctype: str = "text/plain", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ------------------------------------------------------------------ /d/ --
    # GitHub rewrites spaces in release asset names to dots. This endpoint
    # streams the same asset bytes but sends the pretty, spaced filename, so a
    # GitHub download stays one complete file with the name the user chose.
    _DL = re.compile(r"^/d/([^/]+)/([^/]+)/(\d+)/([^/]+)$")

    def _download(self, match) -> bool:
        owner, repo, asset_id, quoted = match.groups()
        filename = urllib.parse.unquote(quoted)
        token = os.getenv("GITHUB_TOKEN", "").strip() or os.getenv("GITHUB_PAT", "").strip()
        api = f"https://api.github.com/repos/{owner}/{repo}/releases/assets/{asset_id}"
        req = urllib.request.Request(api, headers={
            "Accept": "application/octet-stream",
            "User-Agent": "anime-bot",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        })
        # GitHub redirects asset downloads to a signed CDN URL. Follow it and
        # forward the browser's Range header so seeking and resuming still work.
        range_header = self.headers.get("Range")
        if range_header:
            req.add_header("Range", range_header)
        try:
            upstream = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as exc:
            body = b"not found" if exc.code == 404 else f"upstream error {exc.code}".encode()
            self._send(exc.code, body)
            return True
        except Exception:
            self._send(502, b"upstream unavailable")
            return True

        with upstream:
            status = getattr(upstream, "status", 200)
            headers = upstream.headers
            length = headers.get("Content-Length")
            ctype = headers.get("Content-Type") or "application/octet-stream"
            self.send_response(200 if status == 200 else 206)
            self.send_header("Content-Type", ctype)
            if length:
                self.send_header("Content-Length", length)
            if headers.get("Content-Range"):
                self.send_header("Content-Range", headers["Content-Range"])
            self.send_header("Accept-Ranges", "bytes")
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" + urllib.parse.quote(filename, safe=""))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            if self.command == "HEAD":
                return True
            try:
                while True:
                    chunk = upstream.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        return True

    def do_GET(self):
        dl = self._DL.match(urllib.parse.urlsplit(self.path).path)
        if dl:
            self._download(dl)
            return
        if self.path.startswith("/healthz"):
            info = {"status": "ok", "uptime_seconds": int(time.time() - STARTED),
                    "commit": os.getenv("RENDER_GIT_COMMIT", "")[:7],
                    "x265": os.getenv("X265", "1") != "0"}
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
            query = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                     .get("q") or [""])[0].strip()
            if query:
                info["search"] = _probe_search(query)
            bench = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                     .get("bench") or [""])[0].strip()
            if bench.isdigit():
                try:
                    from . import encoder
                    info["bench"] = encoder.bench_transfer(int(bench))
                except Exception as exc:
                    info["bench"] = {"error": str(exc)[:200]}
            probe = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                     .get("probe") or [""])[0].strip()
            if probe:
                # Fetch one real video segment from here. This is the single fact
                # that decides whether a download can work: does the CDN answer
                # this host, or is it a Cloudflare wall aimed at our address?
                try:
                    from . import downloader
                    info["probe"] = downloader.probe_stream()
                    info["probe"]["cdn_cooldown_s"] = downloader.cdn_cooldown_left()
                    info["probe"]["cdn_cooldowns"] = downloader.cdn_cooldowns()
                    info["probe"]["impersonate"] = downloader.has_impersonate()
                except Exception as exc:
                    info["probe"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            body = json.dumps(info).encode()
            self._send(200, body, "application/json")
            return
        self._send(200, b"ok")

    def do_HEAD(self):
        dl = self._DL.match(urllib.parse.urlsplit(self.path).path)
        if dl:
            self._download(dl)
            return
        self._send(200, b"")

    def log_message(self, *a):
        pass


def _probe_search(query: str) -> dict:
    """Report what this machine can actually see for a search term.

    Free hosts sometimes block a datacenter's address without blocking the CDN,
    and that looks like "search is broken" from the chat. This shows the truth.
    """
    out = {"query": query, "mirrors": [], "mkissa": {}}
    try:
        from .sources import anikoto
        for host in anikoto._hosts():
            row = {"host": host}
            try:
                html = anikoto._search_page(host, query)
                row["status_len"] = len(html)
                row["site_markers"] = anikoto.looks_like_site(html)
                results = anikoto._parse_results(html, exclude=query)
                row["items"] = len(results)
                row["first"] = results[0]["title"][:60] if results else ""
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
            out["mirrors"].append(row)
    except Exception as exc:
        out["anikoto_error"] = str(exc)[:150]
    try:
        from .sources import mkissa
        out["mkissa"]["blocked"] = mkissa.blocked()
        try:
            results = mkissa.search(query)
            out["mkissa"]["items"] = len(results)
            out["mkissa"]["first"] = results[0]["title"][:60] if results else ""
        except Exception as exc:
            out["mkissa"]["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    except Exception as exc:
        out["mkissa"]["error"] = str(exc)[:150]
    return out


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
    # Threaded: a long /d/ download must never block /healthz or another download.
    srv = ThreadingHTTPServer(("0.0.0.0", port), _Health)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # Render and similar free hosts stop an idle service. Pinging our own public URL
    # keeps it warm; the GitHub keepalive workflow is the external safety net.
    public = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL")
    if public:
        threading.Thread(target=_self_ping, args=(public,), daemon=True).start()
