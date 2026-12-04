import asyncio
import contextvars
import hashlib
import json
import logging
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urljoin

import httpx

from .config import DOWNLOAD_DIR, PROXY, QUALITIES, UA, X265, X265_CRF, X265_PRESET
from .sources import anikoto_native, mkissa
from . import encoder

log = logging.getLogger("anime-bot")
_sem = None


class SubtitleError(RuntimeError):
    """The episode has no full-dialogue English subtitle; retrying cannot fix it."""


class Canceled(RuntimeError):
    """The user pressed /cancel; stop every retry for this job at once."""


class CdnBlocked(RuntimeError):
    """The source CDN's anti-bot layer is refusing this server's address.

    This is different from a normal network error: retrying quickly makes it
    worse, so the job stops and explains the situation instead of hammering.
    """


# Cloudflare (and similar WAFs) answer with a tiny HTML page instead of the
# segment. Those bodies are the fingerprint we use to stop before the flood of
# retries gets the whole datacenter address banned.
_BLOCK_MARKERS = (b"you have been blocked", b"attention required", b"cloudflare",
                  b"just a moment", b"enable cookies", b"verify you are human")

# Once the CDN refuses us, keep every new job away from it for a while. A single
# segment probe may lift the cooldown early, so a recovered CDN is usable at once.
_cooldown = {"until": 0.0, "reason": ""}


def cdn_cooldown_left() -> int:
    return max(0, int(_cooldown["until"] - time.time()))


def mark_blocked(seconds: int = 1200, reason: str = "") -> None:
    _cooldown["until"] = max(_cooldown["until"], time.time() + seconds)
    if reason:
        _cooldown["reason"] = reason


def clear_blocked() -> None:
    _cooldown["until"] = 0.0
    _cooldown["reason"] = ""


def looks_blocked(status: int, body: bytes, ctype: str = "") -> bool:
    """True when the reply is an anti-bot wall rather than the real segment."""
    if status not in (403, 429, 503):
        return False
    low = (body or b"")[:40000].lower()
    if any(marker in low for marker in _BLOCK_MARKERS):
        return True
    # A bare 403 made of HTML is almost always the WAF's block page too.
    return status == 403 and "text/html" in (ctype or "").lower()


# A job is identified by its database id. The context variable lets helper
# functions deep in the call stack (ffmpeg wrappers, segment loop) see which job
# they belong to, so /cancel can reach them without changing every signature.
_job_ctx = contextvars.ContextVar("download_job_id", default=0)
_canceled: set[int] = set()


def current_job() -> int:
    return int(_job_ctx.get() or 0)


def bind_job(job_id):
    """Stamp the current task with its job id so deep helpers can see /cancel."""
    return _job_ctx.set(int(job_id or 0))


def unbind_job(token) -> None:
    try:
        _job_ctx.reset(token)
    except Exception:
        pass


def request_cancel(job_id) -> None:
    _canceled.add(int(job_id or 0))


def is_canceled(job_id=None) -> bool:
    jid = int(job_id) if job_id else current_job()
    return bool(jid) and jid in _canceled


def clear_cancel(job_id) -> None:
    _canceled.discard(int(job_id or 0))


def _check_cancel() -> None:
    if is_canceled():
        raise Canceled("cancelled by user")


def semaphore():
    global _sem
    if _sem is None:
        from .config import MAX_CONCURRENT_DOWNLOADS
        _sem = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
    return _sem


def safe_name(s: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:120] or "anime")


def season_of(title: str) -> int:
    """Season number from a title such as 'Blue Box Season 2' or '2nd Season'."""
    t = title or ""
    m = (re.search(r"\bseason\s*(\d+)", t, re.I)
         or re.search(r"\b(\d+)(?:st|nd|rd|th)\s+season", t, re.I))
    try:
        return int(m.group(1)) if m else 1
    except Exception:
        return 1


def episode_name(title: str, episode: int, audio: str = "", quality: str = "",
                 season: int = None, codec: str = "") -> str:
    """'Blue Box S01E13 [dub] [720p x265]' — the naming the user asked for."""
    s = season if season else season_of(title)
    base_title = re.sub(
        r"\s*[\(\[]?\s*(?:season\s*\d+|\d+(?:st|nd|rd|th)\s+season)\s*[\)\]]?\s*$",
        "", title or "", flags=re.I).strip() or title
    base = f"{safe_name(base_title)} S{s:02d}E{int(episode):02d}"
    if audio:
        base += f" [{audio}]"
    if quality:
        label = QUALITIES.get(str(quality), str(quality))
        base += f" [{label}{' ' + codec if codec else ''}]"
    return base


async def _report(fn, text):
    if not fn:
        return
    try:
        r = fn(text)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        pass


async def _run(cmd, timeout=60 * 60 * 3):
    """Run ffmpeg/yt-dlp and keep only the last few lines of its output.

    The output is read with ``communicate`` instead of line iteration: ffmpeg
    and yt-dlp rewrite progress with bare ``\\r`` and no newline, and the
    asyncio line reader raises ``LimitOverrunError`` once such a "line" grows
    past 64 KB (which killed otherwise complete downloads).
    """
    _check_cancel()
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    comm = asyncio.ensure_future(proc.communicate())
    deadline = time.monotonic() + timeout
    try:
        while True:
            done, _ = await asyncio.wait({comm}, timeout=2.0)
            if comm in done:
                out, _ = comm.result()
                break
            if is_canceled():
                proc.kill()
                await proc.wait()
                raise Canceled("cancelled by user")
            if time.monotonic() > deadline:
                proc.kill()
                await proc.wait()
                raise RuntimeError("download timed out")
    except (Canceled, RuntimeError):
        raise
    except asyncio.CancelledError:
        # The task was cancelled (bot shutting down or /cancel): stop the child.
        proc.kill()
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    text = (out or b"").decode("utf-8", "ignore").replace("\r", "\n")
    tail = [line.strip() for line in text.splitlines() if line.strip()]
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg/yt-dlp failed: {' | '.join(tail)[-300:]}")
    return "\n".join(tail[-5:])


def _headers(referer: str) -> list[str]:
    return [
        "--user-agent", UA,
        "--add-header", f"Referer:{referer}",
        "--add-header", "Origin:https://megaplay.buzz",
        "--add-header", "Accept-Language:en-US,en;q=0.9",
    ]


def _attr(text: str, name: str) -> str:
    m = re.search(rf'{name}="([^"]*)"', text) or re.search(rf"{name}=([^,]*)", text)
    return m.group(1).strip() if m else ""


def _extinf_total(text: str) -> float:
    return sum(float(x) for x in re.findall(r"#EXTINF:([0-9.]+)", text))


_HLS_FLAGS: list[str] | None = None


def ffmpeg_version() -> str:
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True,
                             text=True, timeout=30).stdout
        return out.splitlines()[0].split(" Copyright")[0]
    except Exception:
        return "missing"


def hls_flags() -> list[str]:
    """ffmpeg refuses HLS segments whose extension is not on its allow list.

    This CDN names every audio and video segment `seg-xxxxx.jpg` while serving
    MPEG-TS. The options that relax that check differ between ffmpeg releases,
    so ask the installed build which ones it knows and cache the answer.
    """
    global _HLS_FLAGS
    if _HLS_FLAGS is not None:
        return _HLS_FLAGS
    flags: list[str] = []
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-h", "demuxer=hls"],
                             capture_output=True, text=True, timeout=60)
        help_text = (out.stdout or "") + (out.stderr or "")
    except Exception:
        help_text = ""
    if "allowed_extensions" in help_text:
        flags += ["-allowed_extensions", "ALL"]
    if "allowed_segment_extensions" in help_text:
        flags += ["-allowed_segment_extensions", "ALL"]
    if "extension_picky" in help_text:
        flags += ["-extension_picky", "0"]
    if "seg_max_retry" in help_text:
        flags += ["-seg_max_retry", "3"]
    _HLS_FLAGS = flags
    return flags


def _playlist_text(url: str, referer: str) -> str:
    kw = {"timeout": 40, "follow_redirects": True,
          "headers": {"User-Agent": UA, "Referer": referer}}
    if PROXY:
        kw["proxy"] = PROXY
    with httpx.Client(**kw) as c:
        return c.get(url).text


def media_playlist(url: str, referer: str) -> dict:
    """Expand a media playlist into segment URLs, duration and fMP4 init map."""
    text = _playlist_text(url, referer)
    segs, init = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP"):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                init = urljoin(url, m.group(1))
            continue
        if line.startswith("#"):
            continue
        segs.append(urljoin(url, line))
    return {"segments": segs, "duration": _extinf_total(text), "init": init}


_cffi_tls = threading.local()


def has_impersonate() -> bool:
    """True when the Chrome-impersonation client is installed in this image."""
    try:
        import curl_cffi  # noqa: F401
        return True
    except Exception:
        return False


def _cffi_get(url: str, headers: dict, timeout: int = 60):
    """Fetch with Chrome's TLS/browser fingerprint via curl_cffi (if installed).

    Cloudflare often blocks plain httpx from a datacenter even when the headers
    are right, because the TLS handshake itself is not a browser. curl_cffi
    impersonates a real Chrome handshake, which usually passes those rules.
    """
    try:
        from curl_cffi import requests as creq
    except Exception:
        raise RuntimeError("curl_cffi is not installed")
    session = getattr(_cffi_tls, "session", None)
    if session is None:
        session = creq.Session(impersonate="chrome")
        _cffi_tls.session = session
    r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    return r.status_code, r.content, r.headers.get("content-type", "")


async def _fetch_segments(segments: list[str], dest: Path, referer: str,
                          progress, label: str, workers: int = 3) -> int:
    """Download every segment, retrying each one and resuming earlier work.

    ffmpeg abandons an HLS input at the first stalled segment and the file then
    ends silently short. Fetching the segments ourselves lets a single bad
    connection cost one 4-second piece instead of the whole episode.

    Datacenter hosts are often behind an anti-bot wall. This used to fire the
    full matrix of attempts (hundreds of requests in seconds), which tripped
    Cloudflare and got the whole host banned. Now the first segment is probed
    once, Chrome impersonation is tried when it is refused, and a wall of
    refusals aborts the job instead of attacking the CDN.
    """
    dest.mkdir(parents=True, exist_ok=True)
    total = len(segments)
    if not total:
        return 0
    state = {"done": 0}
    missing: list[int] = []
    headers = {"User-Agent": UA, "Referer": referer, "Origin": "https://megaplay.buzz",
               "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    limits = httpx.Limits(max_connections=workers + 2, max_keepalive_connections=workers)
    timeout = httpx.Timeout(90.0, connect=30.0)
    kw = {"headers": headers, "timeout": timeout, "follow_redirects": True, "limits": limits}
    if PROXY:
        kw["proxies"] = PROXY

    async with httpx.AsyncClient(**kw) as client:
        async def first_http():
            r = await client.get(segments[0])
            return r.status_code, r.content, r.headers.get("content-type", "")

        try:
            status, body, ctype = await first_http()
        except Exception:
            status, body, ctype = 0, b"", ""
        use_cffi = False
        if status == 200 and len(body) > 500:
            clear_blocked()
        elif looks_blocked(status, body, ctype) or status in (0, 403, 429, 503):
            try:
                probe = await asyncio.to_thread(_cffi_get, segments[0], headers)
            except Exception:
                probe = None
            if probe and probe[0] == 200 and len(probe[1]) > 500:
                # Same address, browser handshake: the CDN lets this through.
                use_cffi = True
                clear_blocked()
            elif looks_blocked(status, body, ctype):
                mark_blocked(reason=f"{label}: HTTP {status}")
                raise CdnBlocked(
                    f"{label}: the source is blocking this server "
                    f"(HTTP {status}); it will be retried later")

        blocked = {"n": 0, "ok": 0}
        abort = asyncio.Event()
        # Small pool: a datacenter address that fires hundreds of requests in a
        # second is indistinguishable from an attack, and that is exactly what
        # got this server banned. Three at a time is still fast for 4s segments.
        pool = asyncio.Semaphore(workers)

        async def do_get(i: int):
            if use_cffi:
                return await asyncio.to_thread(_cffi_get, segments[i], headers)
            r = await client.get(segments[i])
            return r.status_code, r.content, r.headers.get("content-type", "")

        async def one(i: int) -> bool:
            _check_cancel()
            if abort.is_set():
                return False
            target = dest / f"{i:05d}.ts"
            if target.exists() and target.stat().st_size > 500:
                state["done"] += 1
                return True
            status, body, ctype = 0, b"", ""
            for attempt in range(1, 4):
                _check_cancel()
                if abort.is_set():
                    return False
                try:
                    async with pool:
                        status, body, ctype = await do_get(i)
                        if status == 200 and len(body) > 500:
                            tmp = target.with_suffix(".part")
                            tmp.write_bytes(body)
                            tmp.replace(target)
                            state["done"] += 1
                            blocked["ok"] += 1
                            if state["done"] % 20 == 0 or state["done"] == total:
                                await _report(progress, f"{label} {state['done']}/{total}")
                            return True
                        if looks_blocked(status, body, ctype):
                            blocked["n"] += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    status, body, ctype = 0, b"", ""
                if looks_blocked(status, body, ctype):
                    # The whole address is being refused: stop immediately
                    # rather than producing thousands of more requests.
                    if blocked["n"] >= 5 and blocked["ok"] == 0:
                        abort.set()
                        return False
                    await asyncio.sleep(2 + random.random() * 2)
                elif status in (429, 503):
                    await asyncio.sleep(min(30, 4 * attempt) + random.random() * 2)
                else:
                    await asyncio.sleep(min(20, 2 * attempt) + random.random())
            missing.append(i)
            return False

        await asyncio.gather(*(one(i) for i in range(total)))

    if abort.is_set() and blocked["ok"] == 0:
        mark_blocked(reason=f"{label}: anti-bot wall")
        raise CdnBlocked(
            f"{label}: the source blocked this server after "
            f"{blocked['n']} refused segments; it will be retried later")
    if missing:
        raise RuntimeError(f"{label}: {len(missing)} of {total} segments failed")
    return total


def _concat_segments(seg_dir: Path, count: int, out: Path) -> None:
    with open(out, "wb") as w:
        for i in range(count):
            part = seg_dir / f"{i:05d}.ts"
            if not part.exists():
                raise RuntimeError(f"missing segment {i}")
            with open(part, "rb") as r:
                shutil.copyfileobj(r, w, 1048576)


def seg_key(url: str) -> str:
    """Identify a stream source so segments from two servers never get mixed."""
    return hashlib.md5(url.rsplit("/", 1)[0].encode()).hexdigest()[:10]


def pick_streams(master_url: str, height: int, referer: str, audio: str) -> dict:
    """Pick the video variant and the right audio rendition from a master playlist.

    The CDN serves audio as a separate EXT-X-MEDIA group, so a video variant on
    its own has no sound. Returns absolute URLs plus the expected duration.
    """
    try:
        text = _playlist_text(master_url, referer)
    except Exception as exc:
        raise RuntimeError(f"could not read playlist: {exc}")

    if "#EXT-X-STREAM-INF" not in text:
        return {"video": master_url, "audio": None, "duration": _extinf_total(text)}

    lines = [l.strip() for l in text.splitlines()]
    best, best_score = master_url, 10 ** 9
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        nxt = next((l for l in lines[i + 1:] if l and not l.startswith("#")), None)
        if not res or not nxt:
            continue
        h = int(res.group(2))
        score = abs(h - height) if h <= height else (h - height) * 10
        if score < best_score:
            best, best_score = urljoin(master_url, nxt), score

    want = ("en",) if audio == "dub" else ("ja",)
    renditions = []
    for m in re.finditer(r"#EXT-X-MEDIA:([^\n]+)", text):
        attrs = m.group(1)
        if _attr(attrs, "TYPE").upper() != "AUDIO":
            continue
        uri = _attr(attrs, "URI")
        if not uri:
            continue
        renditions.append({
            "url": urljoin(master_url, uri),
            "lang": _attr(attrs, "LANGUAGE").lower(),
            "name": _attr(attrs, "NAME").lower(),
            "default": _attr(attrs, "DEFAULT").upper() == "YES",
        })

    audio_url = None
    if renditions:
        chosen = (next((r for r in renditions if r["lang"].startswith(want)), None)
                  or next((r for r in renditions if r["default"]), None)
                  or renditions[0])
        audio_url = chosen["url"]

    video_duration = 0.0
    try:
        video_duration = _extinf_total(_playlist_text(best, referer))
    except Exception:
        pass
    audio_duration = 0.0
    if audio_url:
        try:
            audio_duration = _extinf_total(_playlist_text(audio_url, referer))
        except Exception:
            pass
    # ffmpeg stops at the shorter of the two inputs, so that is the fair target.
    if video_duration and audio_duration:
        duration = min(video_duration, audio_duration)
    else:
        duration = video_duration or audio_duration
    return {"video": best, "audio": audio_url, "duration": duration,
            "video_duration": video_duration, "audio_duration": audio_duration}


def probe_duration(path: str) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=90).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def has_audio(path: str) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_name",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=90).stdout.strip()
        return bool(out)
    except Exception:
        return False


def describe(path: str) -> dict:
    """Read the facts a user cares about before opening the file."""
    info = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": "",
            "size": 0}
    try:
        info["size"] = Path(path).stat().st_size
    except Exception:
        pass
    try:
        raw = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=90).stdout
        data = json.loads(raw or "{}")
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
        for s in data.get("streams") or []:
            if s.get("codec_type") == "video" and not info["vcodec"]:
                info["vcodec"] = s.get("codec_name") or ""
                info["width"] = int(s.get("width") or 0)
                info["height"] = int(s.get("height") or 0)
            elif s.get("codec_type") == "audio" and not info["acodec"]:
                info["acodec"] = s.get("codec_name") or ""
    except Exception:
        pass
    return info


def make_thumb(path: str, at: float = 6.0) -> str | None:
    """Grab one frame so the file shows a preview in Telegram."""
    out = Path(path).with_suffix(".thumb.jpg")
    if out.exists() and out.stat().st_size > 0:
        return str(out)
    for stamp in (at, 1.0, 0.0):
        try:
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-ss", f"{stamp}", "-i", str(path), "-frames:v", "1",
                 "-vf", "scale=320:-2", str(out)],
                capture_output=True, timeout=120)
        except Exception:
            continue
        if out.exists() and out.stat().st_size > 0:
            return str(out)
    return None


def has_subtitle_stream(path: str) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=90).stdout.strip()
        return bool(out)
    except Exception:
        return False


def mux_subtitle(video: Path, sub: Path) -> bool:
    """Embed the English subtitle as a soft track inside the MP4.

    Only the subtitle is added; video and audio are copied, so quality and size
    stay exactly as downloaded. Players such as VLC can turn the track on/off.
    """
    tmp = video.with_name(video.stem + ".soft.mp4")
    _rm(tmp)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(video), "-i", str(sub),
           "-map", "0:v:0", "-map", "0:a:0?", "-map", "1:0",
           "-c", "copy", "-c:s", "mov_text",
           "-metadata:s:s:0", "language=eng",
           "-metadata:s:s:0", "title=English",
           "-disposition:s:0", "default",
           "-movflags", "+faststart", str(tmp)]
    try:
        _run_sync(cmd, timeout=1800)
    except Canceled:
        _rm(tmp)
        raise
    except Exception as exc:
        log.warning("subtitle mux failed: %s", exc)
        _rm(tmp)
        return False
    if not tmp.exists() or tmp.stat().st_size < video.stat().st_size * 0.8:
        _rm(tmp)
        return False
    try:
        video.unlink()
        tmp.rename(video)
    except Exception as exc:
        log.warning("subtitle mux rename failed: %s", exc)
        _rm(tmp)
        return False
    return True


def _complete(path: Path, expected: float = 0.0, want_audio: bool = True) -> bool:
    if not path.exists() or path.stat().st_size < 2_000_000:
        return False
    duration = probe_duration(str(path))
    if duration is None or duration < 60:
        return False
    if expected and duration < expected - 5:
        return False
    if want_audio and not has_audio(str(path)):
        return False
    return True



def _is_direct_mp4(info: dict) -> bool:
    return bool(info.get("direct")) and ".m3u8" not in (info.get("url") or "")


def _run_sync(cmd, timeout: int = 60 * 60 * 3, check: bool = True) -> None:
    """Run a subprocess while polling for /cancel, and kill it when cancelled.

    The ffmpeg calls that do not stream output (mux, split) run in a worker
    thread; without this a cancel would only take effect after the whole mux.
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    try:
        while proc.poll() is None:
            if is_canceled():
                proc.kill()
                raise Canceled("cancelled by user")
            if time.monotonic() > deadline:
                proc.kill()
                raise RuntimeError("ffmpeg timed out")
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=30)
        except Exception:
            out, err = b"", b""
    if check and proc.returncode != 0:
        tail = (err or b"").decode("utf-8", "ignore").strip().splitlines()[-4:]
        raise RuntimeError(f"ffmpeg failed: {' | '.join(tail)[-300:]}")


async def _download_mp4(url: str, referer: str, final: Path, expected: float = 0.0,
                        progress=None) -> None:
    """Fetch a whole MP4 with ffmpeg, copying the streams (no re-encode)."""
    # A single probe catches a blocked address before ffmpeg retries for minutes.
    try:
        with httpx.Client(timeout=45, follow_redirects=True,
                          headers={"User-Agent": UA, "Referer": referer,
                                   "Range": "bytes=0-65535"}) as c:
            r = c.get(url)
        if looks_blocked(r.status_code, r.content,
                         r.headers.get("content-type", "")) or r.status_code in (403, 429):
            mark_blocked(reason=f"HTTP {r.status_code}")
            raise CdnBlocked(f"the source is blocking this server (HTTP {r.status_code})")
    except CdnBlocked:
        raise
    except Exception:
        pass
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-user_agent", UA,
           "-headers", f"Referer: {referer}\r\nOrigin: {referer.rstrip('/')}\r\n",
           "-reconnect", "1", "-reconnect_streamed", "1",
           "-reconnect_delay_max", "10",
           "-i", url, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
           "-movflags", "+faststart", str(final)]
    await _run(cmd)
    got = probe_duration(str(final)) or 0.0
    if expected and got < expected - 5:
        raise RuntimeError(f"download ends at {got:.0f}s of {expected:.0f}s")


async def _x265(source: Path, subtitle: Path | None, outdir: Path, anime_title: str,
                slug: str, episode: int, audio: str, quality: str,
                expected: float, progress=None, target_name: str = "",
                release_slot: bool = False) -> tuple[Path, bool]:
    """Turn the verified H.264 episode into an x265 one with soft subtitles."""
    if not target_name:
        target_name = (f"{episode_name(anime_title, episode, audio, quality,
                                     codec='x265')}.mp4")
    target = outdir / target_name
    tag = encoder.tag_for(slug, episode, audio, int(quality))
    # Encoding happens on GitHub, not here, so the download slot is handed back
    # while waiting; blocking another user for an hour would be pointless.
    sem = semaphore() if release_slot else None
    if sem is not None:
        sem.release()
    try:
        await _report(progress, "x265 preparing")
        try:
            encoded = await encoder.encode(
                source, subtitle, target.name, tag, int(quality), expected, progress,
                crf=X265_CRF.get(quality, 26), preset=X265_PRESET)
        except encoder.EncodeError:
            raise
        except Exception as exc:
            # A broken upload/dispatch must not send the job through three fresh
            # downloads; the verified source cannot fix a GitHub-side problem.
            raise encoder.EncodeError(f"x265 setup failed: {exc}")
        info = describe(str(encoded))
        if (info.get("vcodec") or "").lower() != "hevc":
            _rm(encoded)
            raise encoder.EncodeError(
                f"encoder returned {info.get('vcodec') or 'no video stream'}")
        if not _complete(encoded, expected, True):
            _rm(encoded)
            raise encoder.EncodeError("encoded file is incomplete or muted")
        if subtitle and subtitle.exists() and not has_subtitle_stream(str(encoded)):
            _rm(encoded)
            raise encoder.EncodeError("encoded file lost the subtitle")
        if encoded != target:
            _rm(target)
            try:
                shutil.move(str(encoded), str(target))
            except Exception as exc:
                _rm(encoded)
                raise encoder.EncodeError(f"could not store the encoded file: {exc}")
        _rm(source)
        return target, bool(subtitle and Path(subtitle).exists())
    finally:
        await asyncio.to_thread(encoder.drop_release, tag)
        if sem is not None:
            await sem.acquire()


def probe_stream(slug: str = "solo-leveling-ilh08", episode: int = 1,
                 audio: str = "sub") -> dict:
    """Resolve one stream and fetch a single segment, to prove this host can play.

    Used by /diag and at startup so a CDN that blocks this datacenter's address
    is visible immediately instead of after a user's failed download.
    """
    out = {"slug": slug, "episode": episode}
    try:
        info = anikoto_native.resolve(slug, episode, audio)
        out["server"] = info.get("server")
        streams = pick_streams(info["url"], 720, info["referer"], audio)
        vmeta = media_playlist(streams["video"], info["referer"])
        out["segments"] = len(vmeta["segments"])
        url = (vmeta["segments"] or [streams["video"]])[0]
        out["url"] = url[:120]
        headers = {"User-Agent": UA, "Referer": info["referer"],
                   "Origin": "https://megaplay.buzz"}
        with httpx.Client(timeout=45, follow_redirects=True, headers=headers) as c:
            r = c.get(url)
        out["status"] = r.status_code
        out["bytes"] = len(r.content)
        out["blocked"] = looks_blocked(r.status_code, r.content,
                                       r.headers.get("content-type", ""))
        if out["blocked"]:
            mark_blocked(reason="probe blocked")
            # Is it the address, or the handshake? One Chrome-fingerprint fetch
            # of the same URL tells us whether impersonation is the way out.
            try:
                s2, b2, c2 = _cffi_get(url, headers)
                out["impersonate"] = {"status": s2, "bytes": len(b2),
                                      "blocked": looks_blocked(s2, b2, c2)}
                if s2 == 200 and len(b2) > 500:
                    clear_blocked()
                    out["verdict"] = "blocked for plain HTTP, works with Chrome"
                else:
                    out["verdict"] = "blocked for both plain HTTP and Chrome"
            except Exception as exc:
                out["impersonate"] = {"error": str(exc)[:120]}
                out["verdict"] = "blocked for plain HTTP; curl_cffi unavailable"
        elif out.get("status") == 200:
            out["verdict"] = "fine"
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out


async def download(anime_title: str, slug: str, episode: int, audio: str, quality: str,
                   job_id: int, progress=None, codec: str = "x265") -> dict:
    if quality not in QUALITIES:
        quality = "720"
    audio = "dub" if audio == "dub" else "sub"
    codec = "x264" if str(codec).lower() == "x264" else "x265"
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    h = int(quality)
    # x265 re-encodes to HEVC (smaller, slower); x264 delivers the source as-is.
    use_x265 = codec == "x265" and bool(X265) and encoder.configured()
    final = outdir / f"{episode_name(anime_title, episode, audio, quality,
                                    codec='' if use_x265 else 'x264')}.mp4"

    await asyncio.to_thread(ensure_space)
    async with semaphore():
        last = None
        skip = None
        blocked = False
        if cdn_cooldown_left() > 0:
            # Every new job during a block just extends it. One probe decides
            # whether the shield has lifted; otherwise fail fast and honestly.
            await _report(progress, "checking whether the source accepts us again")
            probe = await asyncio.to_thread(probe_stream, slug, episode, audio)
            if probe.get("status") == 200 and not probe.get("blocked"):
                clear_blocked()
            else:
                left = max(60, cdn_cooldown_left())
                raise CdnBlocked(
                    f"the source is still refusing this server; "
                    f"about {left // 60} minute(s) left")
        for attempt in range(1, 4):
            _check_cancel()
            if attempt > 1:
                await _report(progress, f"retrying ({attempt}/3)")
                await asyncio.sleep(4 * attempt)
            try:
                await _report(progress, "resolving stream")
                info = await asyncio.to_thread(_resolve_info, anime_title, slug,
                                               episode, audio, skip)
                # If anything below fails, the next try moves to a different server.
                skip = info.get("server")
                expected = float(info.get("duration") or 0)
                if _is_direct_mp4(info):
                    await _report(progress, f"downloading from {info.get('server', 'cdn')} "
                                            f"(single file)")
                    await _download_mp4(info["url"], info["referer"], final, expected)
                    want_audio = True
                    if not _complete(final, expected, want_audio):
                        got = probe_duration(str(final))
                        raise RuntimeError(
                            f"incomplete download ({got or 0:.0f}s of "
                            f"{expected or 0:.0f}s)")
                else:
                    streams = await asyncio.to_thread(pick_streams, info["url"], h,
                                                      info["referer"], audio)
                    expected = float(streams.get("duration") or 0)
                    # A video job must always end up with sound: if the chosen variant has
                    # no audio rendition we retry instead of silently delivering a mute file.
                    want_audio = True
                    await _report(progress, f"downloading from {info.get('server', 'cdn')} "
                                            f"at {QUALITIES[quality]}")

                    seg_root = outdir / "segments"
                    vmeta = await asyncio.to_thread(media_playlist, streams["video"], info["referer"])
                    ameta = None
                    if streams.get("audio"):
                        ameta = await asyncio.to_thread(media_playlist, streams["audio"],
                                                        info["referer"])

                    hdr = (f"Referer: {info['referer']}\r\nOrigin: https://megaplay.buzz\r\n"
                           "Accept-Language: en-US,en;q=0.9\r\n")
                    src = ["-user_agent", UA, "-headers", hdr,
                           "-reconnect", "1", "-reconnect_streamed", "1",
                           "-reconnect_delay_max", "10", *hls_flags()]

                    if vmeta["init"] or (ameta and ameta["init"]) or not vmeta["segments"]:
                        # Fragmented or unusual playlist: let ffmpeg stream it directly.
                        # Probe one segment first so a blocked address is detected
                        # before ffmpeg hammers the CDN with reconnect retries.
                        probe_url = (vmeta["segments"] or (ameta or {}).get("segments")
                                     or [streams["video"]])[0]
                        pstatus, pbody, pctype = 0, b"", ""
                        try:
                            with httpx.Client(timeout=45, follow_redirects=True,
                                              headers={"User-Agent": UA,
                                                       "Referer": info["referer"],
                                                       "Origin": "https://megaplay.buzz"}) as pc:
                                pr = pc.get(probe_url)
                            pstatus, pbody, pctype = (pr.status_code, pr.content,
                                                      pr.headers.get("content-type", ""))
                        except Exception:
                            pass
                        if looks_blocked(pstatus, pbody, pctype) or pstatus in (0, 403, 429):
                            mark_blocked(reason=f"HTTP {pstatus}")
                            raise CdnBlocked(
                                f"the source is blocking this server (HTTP {pstatus}); "
                                f"it will be retried later")
                        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                               *src, "-i", streams["video"]]
                        if streams.get("audio"):
                            cmd += [*src, "-i", streams["audio"],
                                    "-map", "0:v:0", "-map", "1:a:0"]
                        else:
                            # No separate audio rendition: the variant carries its
                            # own audio, so keep it (0:a:0? is optional).
                            cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
                        cmd += ["-c", "copy", "-bsf:a", "aac_adtstoasc",
                                "-movflags", "+faststart", str(final)]
                    else:
                        vdir = seg_root / f"{seg_key(streams['video'])}_video"
                        count = await _fetch_segments(vmeta["segments"], vdir, info["referer"],
                                                      progress, "video")
                        vts = seg_root / "video.ts"
                        await asyncio.to_thread(_concat_segments, vdir, count, vts)
                        shutil.rmtree(vdir, ignore_errors=True)
                        vdur = probe_duration(str(vts)) or 0.0
                        if expected and vdur < expected - 5:
                            raise RuntimeError(f"video stream ends at {vdur:.0f}s "
                                               f"of {expected:.0f}s")

                        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(vts)]
                        if ameta and ameta["segments"]:
                            adir = seg_root / f"{seg_key(streams['audio'])}_audio"
                            acount = await _fetch_segments(ameta["segments"], adir,
                                                           info["referer"], progress, "audio")
                            ats = seg_root / "audio.ts"
                            await asyncio.to_thread(_concat_segments, adir, acount, ats)
                            shutil.rmtree(adir, ignore_errors=True)
                            adur = probe_duration(str(ats)) or 0.0
                            if expected and adur < expected - 5:
                                raise RuntimeError(f"audio stream ends at {adur:.0f}s "
                                                   f"of {expected:.0f}s")
                            cmd += ["-i", str(ats), "-map", "0:v:0", "-map", "1:a:0",
                                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                                    "-movflags", "+faststart", str(final)]
                        else:
                            # The variant carries its own audio; keep it when present.
                            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                                    "-movflags", "+faststart", str(final)]

                    try:
                        await _run(cmd)
                    except Exception as exc:
                        last = exc
                        log.warning("ffmpeg failed on attempt %s: %s", attempt, exc)
                        _rm(final)
                        continue

                if not _complete(final, expected, want_audio):
                    got = probe_duration(str(final))
                    audio_ok = has_audio(str(final))
                    raise RuntimeError(f"incomplete download "
                                       f"({got or 0:.0f}s of {expected or 0:.0f}s, "
                                       f"audio={'yes' if audio_ok else 'no'})")

                urls = (info.get("subtitle_tracks") or info.get("subtitles") or [])
                sub_path = await _subtitle(urls, final, expected)
                if (not sub_path and str(slug).startswith("mk:") and not urls):
                    await _report(progress, "fetching English subtitle")
                    extra = await asyncio.to_thread(_anikoto_subs, anime_title,
                                                    episode, audio)
                    sub_path = await _subtitle(extra["tracks"], final,
                                               extra["duration"] or expected)
                if not sub_path:
                    # _subtitle raises SubtitleError when it is sure the full
                    # dialogue does not exist; a plain None means the tracks could
                    # not be fetched at all, which a retry may fix.
                    if not urls:
                        raise SubtitleError(
                            "this episode has no English subtitle track")
                    raise RuntimeError("the English subtitle could not be fetched")
                soft = False
                shutil.rmtree(seg_root, ignore_errors=True)
                if use_x265:
                    final, soft = await _x265(final, sub_path, outdir, anime_title,
                                              slug, episode, audio, quality,
                                              expected, progress, release_slot=True)
                elif sub_path:
                    soft = await asyncio.to_thread(mux_subtitle, final, sub_path)
                await _report(progress, "downloaded")
                return {
                    "path": str(final),
                    "subs": str(sub_path) if sub_path else None,
                    "softsub": soft,
                    "size": final.stat().st_size,
                    "quality": QUALITIES[quality],
                    "audio": audio,
                    "codec": "x265" if use_x265 else "x264",
                }
            except Canceled:
                raise
            except CdnBlocked as exc:
                last = exc
                blocked = True
                log.warning("download attempt %s refused by the CDN: %s", attempt, exc)
                _rm(final)
                if attempt >= 2:
                    break
                await _report(progress, "source blocked us; trying another server")
                continue
            except encoder.EncodeError:
                shutil.rmtree(outdir / "segments", ignore_errors=True)
                raise
            except Exception as exc:
                last = exc
                log.warning("download attempt %s failed: %s", attempt, exc)
                _rm(final)

        if blocked:
            # Every extra attempt is another flood at an address that is already
            # refusing us, so stop and tell the user instead of hammering.
            raise last if isinstance(last, CdnBlocked) else CdnBlocked(str(last))

        if audio == "sub":
            try:
                await _report(progress, "trying a second downloader")
                finfo = await asyncio.to_thread(_resolve_info, anime_title, slug,
                                                episode, audio)
                fstreams = await asyncio.to_thread(pick_streams, finfo["url"], h,
                                                   finfo["referer"], audio)
                await _run([sys.executable, "-m", "yt_dlp", "-f",
                            f"bv*[height<={h}]+ba/b[height<={h}]",
                            "--merge-output-format", "mp4", "--concurrent-fragments", "2",
                            "--retries", "3", "--fragment-retries", "4",
                            "-o", str(final),
                            *_headers(finfo["referer"]), finfo["url"]])
                if _complete(final, float(fstreams.get("duration") or 0), True):
                    sub_path = await _subtitle(
                        finfo.get("subtitle_tracks") or finfo.get("subtitles") or [],
                        final, float(fstreams.get("duration") or 0))
                    soft = False
                    if use_x265:
                        final, soft = await _x265(
                            final, sub_path, outdir, anime_title, slug, episode,
                            audio, quality, float(fstreams.get("duration") or 0),
                            progress, release_slot=True)
                    elif sub_path:
                        soft = await asyncio.to_thread(mux_subtitle, final, sub_path)
                    await _report(progress, "downloaded")
                    return {
                        "path": str(final),
                        "subs": str(sub_path) if sub_path else None,
                        "softsub": soft,
                        "size": final.stat().st_size,
                        "quality": QUALITIES[quality],
                        "audio": audio,
                        "codec": "x265" if use_x265 else "x264",
                    }
            except encoder.EncodeError:
                raise
            except Exception as exc:
                last = exc
                _rm(final)
                if "403" in str(exc) or "forbidden" in str(exc).lower():
                    mark_blocked(reason="yt-dlp 403")
                    raise CdnBlocked(
                        f"the source blocked this server: {str(exc)[:150]}")

        raise RuntimeError(f"download failed after 3 tries: {last}")


def _anikoto_match(anime_title: str, episode: int, audio: str):
    """Find the same show/episode on Anikoto; used when another source cannot play."""
    from .sources import anikoto
    want = re.sub(r"[^a-z0-9]+", " ", (anime_title or "").lower()).strip()
    if not want:
        return None
    for query in (anime_title, re.sub(r"^the\s+", "", anime_title, flags=re.I)):
        try:
            results = anikoto.search(query)
        except Exception:
            continue
        for result in results[:8]:
            title = re.sub(r"[^a-z0-9]+", " ",
                           (result.get("title") or "").lower()).strip()
            if title != want and want not in title and title not in want:
                continue
            try:
                meta = anikoto.anime_meta(result["slug"])
                nums = [e["num"] for e in anikoto.episodes(meta["ani_id"])
                        if e.get(audio)]
                if episode not in nums:
                    continue
                return result["slug"]
            except Exception:
                continue
    return None


def _resolve_info(anime_title: str, slug: str, episode: int, audio: str,
                  skip: str | None = None) -> dict:
    """Resolve on MKissa, then fall back to Anikoto for the same episode."""
    if str(slug).startswith("mk:"):
        try:
            return mkissa.resolve(slug, episode, audio, skip)
        except Exception as exc:
            log.warning("mkissa resolve failed (%s); trying anikoto", exc)
        alt = _anikoto_match(anime_title, episode, audio)
        if not alt:
            raise RuntimeError(f"no playable source for episode {episode}")
        info = anikoto_native.resolve(alt, episode, audio, skip)
        info["fallback_slug"] = alt
        return info
    return anikoto_native.resolve(slug, episode, audio, skip)


def _anikoto_subs(anime_title: str, episode: int, audio: str) -> dict:
    """English subtitle tracks from Anikoto (MKissa ships none), plus duration."""
    from .sources import anikoto
    for query in (anime_title, re.sub(r"^the\s+", "", anime_title or "", flags=re.I)):
        try:
            results = anikoto.search(query)
        except Exception:
            continue
        want = re.sub(r"[^a-z0-9]+", " ",
                      (anime_title or "").lower()).strip()
        for result in results[:8]:
            title = re.sub(r"[^a-z0-9]+", " ",
                           (result.get("title") or "").lower()).strip()
            if want and title != want and want not in title and title not in want:
                continue
            try:
                meta = anikoto.anime_meta(result["slug"])
                nums = [e["num"] for e in anikoto.episodes(meta["ani_id"])
                        if e.get(audio)]
                if episode not in nums:
                    continue
                info = anikoto_native.resolve(result["slug"], episode, audio)
                tracks = info.get("subtitle_tracks") or []
                if not tracks and info.get("subtitles"):
                    tracks = info["subtitles"]
                if tracks:
                    return {"tracks": tracks,
                            "duration": float(info.get("duration") or 0)}
            except Exception:
                continue
    return {"tracks": [], "duration": 0.0}


async def download_subtitles(anime_title: str, slug: str, episode: int, audio: str,
                             job_id: int, progress=None) -> dict:
    """Fetch only the English subtitle of one episode, converted to SRT."""
    audio = "dub" if audio == "dub" else "sub"
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    target = outdir / f"{episode_name(anime_title, episode, audio)}.srt"

    async with semaphore():
        last = None
        for attempt in range(1, 4):
            _check_cancel()
            if attempt > 1:
                await _report(progress, f"retrying ({attempt}/3)")
                await asyncio.sleep(3 * attempt)
            try:
                await _report(progress, "fetching subtitles")
                duration = 0.0
                if str(slug).startswith("mk:"):
                    # MKissa does not ship subtitle tracks; use Anikoto's English
                    # subtitle for the same title/episode.
                    extra = await asyncio.to_thread(_anikoto_subs, anime_title,
                                                    episode, audio)
                    urls = extra["tracks"]
                    duration = extra["duration"]
                else:
                    info = await asyncio.to_thread(anikoto_native.resolve, slug, episode, audio)
                    duration = float(info.get("duration") or 0)
                    urls = info.get("subtitle_tracks") or info.get("subtitles") or []
                if not urls:
                    raise SubtitleError("this episode has no English subtitle track")
                path = await _subtitle(urls, target, duration)
                if not path or not path.exists() or path.stat().st_size < 200:
                    raise SubtitleError(
                        "this episode has no full-dialogue English subtitle "
                        "(only signs/songs or none)")
                await _report(progress, "subtitle ready")
                return {"path": str(path), "subs": None, "size": path.stat().st_size,
                        "quality": "srt", "audio": audio}
            except Canceled:
                raise
            except Exception as exc:
                last = exc
        raise RuntimeError(f"subtitle failed after 3 tries: {last}")


def _rm(path: Path):
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


_SIGNS_LABEL = ("sign", "song", "forced", "typeset", "op/ed")


def _subtitle_candidates(urls) -> list[tuple[str, str]]:
    items = []
    for u in urls or []:
        if isinstance(u, dict):
            url, label = u.get("url") or "", u.get("label") or ""
        else:
            url, label = str(u), ""
        if url:
            items.append((url, label))
    return items


def _subtitle_stats(text: str) -> tuple[int, int]:
    cues = text.count(" --> ")
    chars = sum(len(line.strip()) for line in text.splitlines()
                if line.strip() and "-->" not in line and not line.strip().isdigit())
    return cues, chars


async def _subtitle(urls, video: Path, duration: float = 0.0) -> Path | None:
    """Download every English track and keep the full-dialogue one.

    Providers often ship a "signs/songs" track next to the dialogue track, and
    the first URL is not always the right one. Tracks are scored by cue count,
    and a track that only covers on-screen text is refused instead of being
    delivered as if it were a complete translation.
    """
    candidates = _subtitle_candidates(urls)
    if not candidates:
        return None
    target = video.with_suffix(".srt")
    if not duration:
        duration = probe_duration(str(video)) or 0.0
    best = None  # (score, text, cues, label)
    best_signs = None
    valid = 0
    for url, label in candidates[:6]:
        _check_cancel()
        try:
            kw = {"timeout": 60, "follow_redirects": True,
                  "headers": {"Referer": "https://megaplay.buzz/", "User-Agent": UA}}
            if PROXY:
                kw["proxy"] = PROXY
            with httpx.Client(**kw) as c:
                text = c.get(url).text
            if not text:
                continue
            if text.strip().startswith("WEBVTT"):
                text = vtt_to_srt(text)
            if "-->" not in text:
                continue
            cues, chars = _subtitle_stats(text)
            if cues < 2:
                continue
            valid += 1
            low = label.lower()
            is_signs = any(k in low for k in _SIGNS_LABEL)
            score = cues * 3 + min(chars, 20000) / 50
            if is_signs:
                # A signs/songs track is never a substitute for the dialogue, so it
                # waits in reserve even when it happens to be longer.
                if best_signs is None or score > best_signs[0]:
                    best_signs = (score, text, cues, label)
            elif best is None or score > best[0]:
                best = (score, text, cues, label)
        except Exception:
            continue
    if best is None:
        if best_signs is not None:
            log.warning("only a signs/songs subtitle exists (%s cues, label=%r); "
                        "refusing to deliver it as dialogue",
                        best_signs[2], best_signs[3])
            raise SubtitleError(
                "only a signs/songs subtitle exists for this episode, not the "
                "full dialogue")
        # Every candidate failed to download (transient), or nothing usable was
        # found: the caller decides whether a retry makes sense.
        return None
    cues = best[2]
    # Full dialogue is far denser than a signs/songs track even in a quiet show:
    # roughly one line every few seconds, so one per 15 s is a safe floor.
    need = max(10, int(duration / 15)) if duration else 10
    if cues < need:
        log.warning("subtitle looks like signs only (%s cues, need %s, label=%r)",
                    cues, need, best[3])
        raise SubtitleError(
            "the only English subtitle for this episode looks like signs/songs, "
            "not the full dialogue")
    target.write_text(best[1], encoding="utf-8")
    log.info("subtitle: %s cues from %r", cues, best[3] or "unnamed track")
    return target


def vtt_to_srt(vtt: str) -> str:
    def ts(t: str) -> str:
        t = t.replace(".", ",")
        parts = t.split(":")
        if len(parts) == 2:
            t = "00:" + t
        elif len(parts) == 1:
            t = "00:00:" + t
        h, m, rest = t.split(":")
        return f"{int(h):02d}:{int(m):02d}:{rest}"
    out, idx = [], 1
    blocks = re.split(r"\n\s*\n", vtt.replace("\r", ""))
    for b in blocks:
        lines = [l for l in b.split("\n") if l.strip() and not l.strip().startswith("WEBVTT")]
        if not lines or "-->" not in b:
            continue
        times = next((l for l in lines if "-->" in l), None)
        if not times:
            continue
        a, _, c = times.partition("-->")
        body = [l for l in lines if l is not times and not l.strip().isdigit()]
        text = re.sub(r"<[^>]+>", "", "\n".join(body)).strip()
        if not text:
            continue
        out.append(f"{idx}\n{ts(a.strip())} --> {ts(c.strip())}\n{text}\n")
        idx += 1
    return "\n".join(out)


async def download_direct(url: str, title: str, job_id: int, quality: str = "720",
                          progress=None, codec: str = "x265") -> dict:
    codec = "x264" if str(codec).lower() == "x264" else "x265"
    use_x265 = codec == "x265" and bool(X265) and encoder.configured()
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    h = 480 if str(quality).startswith("480") else 720
    fmt = f"bv*[height<={h}]+ba/b[height<={h}]/b"
    final = outdir / f"{safe_name(title)} [{h}p{' x264' if not use_x265 else ''}].mp4"
    cmd = [sys.executable, "-m", "yt_dlp", "-f", fmt, "--merge-output-format", "mp4",
           "--concurrent-fragments", "3", "--retries", "4", "--fragment-retries", "6",
           "-o", str(final), "--user-agent", UA, url]
    await asyncio.to_thread(ensure_space)
    await _report(progress, "downloading")
    try:
        await _run(cmd)
    except Canceled:
        raise
    except Exception as exc:
        if "403" in str(exc) or "forbidden" in str(exc).lower():
            raise CdnBlocked(f"the source blocked this server: {str(exc)[:150]}")
        raise
    if not final.exists():
        matches = sorted(outdir.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
        if not matches:
            raise RuntimeError("no video produced")
        final = matches[0]
    if use_x265:
        try:
            final, _ = await _x265(
                final, None, outdir, title, "direct", 0, "", f"{h}",
                probe_duration(str(final)) or 0, progress,
                target_name=f"{safe_name(title)} [{h}p x265].mp4")
        except encoder.EncodeError as exc:
            raise RuntimeError(f"x265 encoding failed: {exc}")
    return {"path": str(final), "subs": None, "size": final.stat().st_size,
            "quality": f"{h}p", "audio": "unknown",
            "codec": "x265" if use_x265 else "x264"}


def split_for_telegram(path: str, max_mb: int = 48, max_parts: int = 40) -> list[str]:
    """Cut a file into parts ffmpeg can copy without re-encoding.

    ffmpeg only cuts on keyframes, so a part can come out noticeably bigger
    than its target slice. After splitting we measure every part and split
    again with more slices if any of them is over the Telegram limit.
    """
    src = Path(path)
    size_mb = src.stat().st_size / 1048576
    if size_mb <= max_mb:
        return [str(src)]
    total = probe_duration(str(src)) or 1440.0
    seg_dir = src.parent / f"parts_{src.stem}"
    target = max_mb * 0.7  # aim low: keyframe alignment adds size

    parts: list[Path] = []
    for _ in range(4):
        shutil.rmtree(seg_dir, ignore_errors=True)
        seg_dir.mkdir(exist_ok=True)
        n = max(1, min(max_parts, int(-(-size_mb // target))))
        pattern = str(seg_dir / f"{safe_name(src.stem)}_part%02d{src.suffix}")
        _run_sync(
            ["ffmpeg", "-y", "-i", str(src), "-c", "copy", "-map", "0",
             "-f", "segment", "-segment_time", f"{total / n:.3f}",
             "-reset_timestamps", "1", pattern],
            timeout=60 * 60, check=False,
        )
        parts = sorted(seg_dir.glob(f"*{src.suffix}"))
        if not parts:
            break
        biggest = max(p.stat().st_size for p in parts) / 1048576
        if biggest <= max_mb or n >= max_parts:
            break
        # Too big: more slices, and let the next pass aim under the limit.
        target = max(10.0, target * (max_mb / biggest) * 0.9)
    return [str(p) for p in parts]


def cleanup_job_dir(job_id) -> None:
    shutil.rmtree(Path(DOWNLOAD_DIR) / str(job_id), ignore_errors=True)


def free_gb() -> float:
    try:
        return shutil.disk_usage(DOWNLOAD_DIR).free / 1073741824
    except Exception:
        return 0.0


class DiskFullError(RuntimeError):
    """The server's temporary disk is too full to hold another episode."""


def ensure_space(need_mb: int = 500) -> None:
    """Clear stale job folders when the disk is tight, and stop early if it is full.

    Render's disk is small and shared by every job, so a crash that left a big
    folder behind could otherwise make the next download die with a raw
    'No space left on device'. Only folders untouched for an hour are removed,
    so the job that is running right now is never deleted.
    """
    try:
        need = int(need_mb) * 1048576
        if shutil.disk_usage(DOWNLOAD_DIR).free >= need:
            return
        for hours in (2, 1):
            sweep_old(hours)
            if shutil.disk_usage(DOWNLOAD_DIR).free >= need:
                return
    except Exception:
        return
    raise DiskFullError(
        "the server's temporary disk is full; wait for a running download to "
        "finish or delete old files")


def sweep_old(max_age_hours: int = 12) -> int:
    """Delete leftovers from jobs that died without cleaning up."""
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    root = Path(DOWNLOAD_DIR)
    for child in root.iterdir() if root.exists() else []:
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except Exception:
            continue
    return removed
