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
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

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

# Once a CDN *host* refuses us, keep new work away from that host for a while.
# The cooldown is per host on purpose: the source rotates hosts per show/session
# (e.g. lencp.crystaldrift.website vs p4f9j.distantdaydreams.org), so a wall on
# one show's host must never lock every other anime out of a healthy one. That
# global lock is what made unrelated jobs fail instantly for ~19 minutes.
# A single successful segment clears the host early, so recovery is instant.
_COOLDOWN_SECONDS = 300
_cooldown = {"hosts": {}, "reason": ""}


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def cdn_cooldown_left(host: str | None = None) -> int:
    """Seconds left for `host`; with no host, the longest active cooldown."""
    now = time.time()
    if host:
        entry = _cooldown["hosts"].get(host.lower())
        return max(0, int(entry["until"] - now)) if entry else 0
    return max([0] + [int(e["until"] - now) for e in _cooldown["hosts"].values()])


def mark_blocked(seconds: int = _COOLDOWN_SECONDS, reason: str = "",
                 host: str | None = None) -> None:
    now = time.time()
    # Drop expired hosts so the map cannot grow forever as the CDN rotates.
    for old in [h for h, e in _cooldown["hosts"].items() if e["until"] <= now]:
        _cooldown["hosts"].pop(old, None)
    if host:
        key = host.lower()
        cur = _cooldown["hosts"].get(key) or {}
        until = max(cur.get("until", 0.0), now + seconds)
        _cooldown["hosts"][key] = {"until": until,
                                   "reason": reason or cur.get("reason", "")}
    if reason:
        _cooldown["reason"] = reason


def clear_blocked(host: str | None = None) -> None:
    if host:
        _cooldown["hosts"].pop(host.lower(), None)
        return
    _cooldown["hosts"].clear()
    _cooldown["reason"] = ""


def cdn_cooldowns() -> dict[str, int]:
    """Active per-host cooldowns, for /diag."""
    now = time.time()
    return {h: int(e["until"] - now) for h, e in _cooldown["hosts"].items()
            if e["until"] > now}


def looks_blocked(status: int, body: bytes, ctype: str = "") -> bool:
    """True when the reply is an anti-bot wall rather than the real segment."""
    if status not in (403, 429, 503):
        return False
    low = (body or b"")[:40000].lower()
    if any(marker in low for marker in _BLOCK_MARKERS):
        return True
    # A bare 403 made of HTML is almost always the WAF's block page too.
    return status == 403 and "text/html" in (ctype or "").lower()


def hard_wall(status: int, body: bytes, ctype: str = "") -> bool:
    """A refusal that names an anti-bot product, so it will not pass in seconds.

    A plain 403 or 429 with no challenge page is how the CDN says "slow down";
    treating that as a permanent wall is what locked the bot out of a source
    that was in fact still serving every segment a minute later.
    """
    if status not in (403, 429, 503):
        return False
    low = (body or b"")[:40000].lower()
    return any(marker in low for marker in _BLOCK_MARKERS)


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


async def _sleep(seconds: float) -> None:
    """Sleep that still reacts to /cancel within a fraction of a second."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        _check_cancel()
        left = end - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(1.0, left))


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
    except asyncio.CancelledError:
        raise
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
_cffi_lock = threading.Lock()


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

    curl_cffi sessions are not thread-safe, so this path is deliberately serial:
    it is only used when plain HTTP is being refused, where one careful request
    at a time is the point.
    """
    try:
        from curl_cffi import requests as creq
    except Exception:
        raise RuntimeError("curl_cffi is not installed")
    with _cffi_lock:
        session = getattr(_cffi_tls, "session", None)
        if session is None:
            session = creq.Session(impersonate="chrome")
            _cffi_tls.session = session
        r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    return r.status_code, r.content, r.headers.get("content-type", "")


# Requests per second the CDN is currently willing to serve, shared by every
# job on this process. Two episodes downloading at once must share one budget,
# otherwise each job's own pacing still adds up to a throttle for both.
#
# The rate starts deliberately low and only climbs after a healthy stretch of
# successful segments. Measured from Render's logs, each fast burst got about a
# hundred segments through in half a minute before the host began refusing, i.e.
# roughly 200 requests a minute. 2.0/s is comfortably under that and finishes a
# 344-segment episode in about three minutes; the cap keeps a speed-up from
# walking straight back into the limit. Two jobs share the one budget.
_pace = {"rps": 2.0, "floor": 0.5, "ceil": 2.2, "lock": asyncio.Lock(),
         "next": 0.0}


async def _rate_gate() -> None:
    """Space out segment requests across all jobs (shared token bucket)."""
    async with _pace["lock"]:
        now = time.monotonic()
        at = max(now, _pace["next"])
        _pace["next"] = at + 1.0 / _pace["rps"]
        delay = at - now
    if delay > 0:
        await _sleep(delay)


async def _fetch_segments(segments: list[str], dest: Path, referer: str,
                          progress, label: str, workers: int = 2) -> int:
    """Download every segment, paced so the CDN's rate limit is respected.

    ffmpeg abandons an HLS input at the first stalled segment and the file then
    ends silently short. Fetching the segments ourselves lets a single bad
    connection cost one 4-second piece instead of the whole episode.

    The CDN does not ban this server (a single segment always answers 200); it
    throttles the request *rate*. Measured from the logs, each pass used to gain
    about a hundred segments before the limit kicked in, and three fast retries
    then gave up with the episode still incomplete. So this is not "retry three
    times": it keeps making passes, slowing down whenever refusals appear and
    speeding up again when the server is happy, until the count is complete.
    """
    dest.mkdir(parents=True, exist_ok=True)
    total = len(segments)
    if not total:
        return 0
    state = {"done": 0}
    headers = {"User-Agent": UA, "Referer": referer, "Origin": "https://megaplay.buzz",
               "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    limits = httpx.Limits(max_connections=workers + 2, max_keepalive_connections=workers)
    timeout = httpx.Timeout(90.0, connect=30.0)
    kw = {"headers": headers, "timeout": timeout, "follow_redirects": True, "limits": limits}
    if PROXY:
        kw["proxies"] = PROXY

    # Requests per second actually allowed by the host. Starting modest and
    # probing upward is cheaper than getting throttled and waiting a minute.
    pace = _pace
    async def wait_turn() -> None:
        await _rate_gate()

    async with httpx.AsyncClient(**kw) as client:
        host = _host_of(segments[0])

        async def probe_first():
            try:
                r = await client.get(segments[0])
                return r.status_code, r.content, r.headers.get("content-type", "")
            except Exception:
                return 0, b"", ""

        status, body, ctype = await probe_first()
        use_cffi = False
        if status == 200 and len(body) > 500:
            clear_blocked(host)
        elif hard_wall(status, body, ctype):
            # A challenge page. First rule out a TLS-fingerprint block: one
            # Chrome-impersonated request is cheap and often passes.
            log.warning("segment wall on %s: HTTP %s type=%r body=%r",
                        host, status, (ctype or "")[:60], (body or b"")[:160])
            try:
                probe = await asyncio.to_thread(_cffi_get, segments[0], headers)
            except Exception:
                probe = None
            if probe and probe[0] == 200 and len(probe[1]) > 500:
                use_cffi = True
                clear_blocked(host)
            else:
                # Cloudflare serves the same page for a short rate limit and for
                # a real ban. A single segment always answers 200 when we are
                # merely throttled, so wait out the short window before calling
                # it a ban and moving to another server.
                for wait in (20, 40):
                    await _sleep(wait)
                    s2, b2, c2 = await probe_first()
                    if s2 == 200 and len(b2) > 500:
                        status, body, ctype = s2, b2, c2
                        clear_blocked(host)
                        break
                else:
                    mark_blocked(reason=f"{label}: HTTP {status}", host=host)
                    raise CdnBlocked(
                        f"{label}: the source is refusing this server "
                        f"(HTTP {status}); trying another server")
        elif status in (0, 403, 429, 503):
            # A bare refusal with no challenge page is the rate limit talking:
            # pace harder instead of giving up, and let the workers decide.
            if looks_blocked(status, body, ctype):
                log.warning("segment rate limit on %s: HTTP %s type=%r body=%r",
                            host, status, (ctype or "")[:60], (body or b"")[:120])
            pace["rps"] = max(pace["floor"], pace["rps"] * 0.6)

        async def do_get(i: int):
            if use_cffi:
                return await asyncio.to_thread(_cffi_get, segments[i], headers)
            r = await client.get(segments[i])
            return r.status_code, r.content, r.headers.get("content-type", "")

        def save(i: int, body: bytes) -> None:
            target = dest / f"{i:05d}.ts"
            tmp = target.with_suffix(".part")
            tmp.write_bytes(body)
            tmp.replace(target)
            state["done"] += 1

        def have(i: int) -> bool:
            target = dest / f"{i:05d}.ts"
            return target.exists() and target.stat().st_size > 500

        # A few paced passes. Each pass always makes progress, and whatever is
        # still missing is handed back to the caller, which waits and resumes
        # (files on disk are never discarded) instead of one call blocking for an
        # hour. The 12-minute budget keeps a single pass from running away.
        deadline = time.monotonic() + 60 * 12
        pass_no = 0
        while True:
            pass_no += 1
            todo = [i for i in range(total) if not have(i)]
            if not todo:
                break
            if pass_no > 1:
                state["done"] = total - len(todo)
                await _report(progress, f"{label} resuming {len(todo)} left")
            throttled = {"hits": 0}
            printed = {"n": -1}
            before = state["done"]
            stop = asyncio.Event()
            # Anything that stays refused after this pass is retried in the next.
            queue = asyncio.Queue()
            for i in todo:
                queue.put_nowait(i)

            async def worker():
                while not stop.is_set() and time.monotonic() <= deadline:
                    try:
                        i = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    _check_cancel()
                    for attempt in range(1, 5):
                        _check_cancel()
                        if stop.is_set() or time.monotonic() > deadline:
                            return
                        await wait_turn()
                        try:
                            status, body, ctype = await do_get(i)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            status, body, ctype = 0, b"", ""
                        if status == 200 and len(body) > 500:
                            save(i, body)
                            # A healthy stretch earns a little more speed.
                            if state["done"] % 25 == 0:
                                pace["rps"] = min(pace["ceil"], pace["rps"] * 1.25)
                            # Report on a change of tenths, not every 20th file:
                            # with several workers finishing together, modulo
                            # checking skipped most of the real progress.
                            pct = state["done"] * 10 // max(1, total)
                            if pct != printed["n"] or state["done"] == total:
                                printed["n"] = pct
                                await _report(progress,
                                              f"{label} {state['done']}/{total}")
                            break
                        if looks_blocked(status, body, ctype) or status == 429:
                            # This is the rate limit, not a ban: slow down a lot and
                            # let the rest of this pass drain gently. It must NOT
                            # trip the global cooldown, or one busy minute would
                            # lock every other job out of a perfectly good source.
                            throttled["hits"] += 1
                            pace["rps"] = max(pace["floor"], pace["rps"] * 0.5)
                            if throttled["hits"] >= 8:
                                stop.set()
                                return
                            await _sleep(3 * attempt + random.random() * 2)
                        elif status in (500, 502, 503, 504) or status == 0:
                            await _sleep(min(20, 2 * attempt) + random.random())
                        else:
                            await _sleep(1 + attempt)
                    else:
                        # Keep it for the next pass instead of failing the episode,
                        # but never let one segment spin inside a single pass.
                        if time.monotonic() <= deadline:
                            queue.put_nowait(i)

            await asyncio.gather(*(worker() for _ in range(workers)))

            if all(have(i) for i in range(total)):
                break
            if state["done"] == before and throttled["hits"] and pass_no >= 2:
                # A whole paced pass gained nothing and every reply was a
                # refusal page: this is a wall, not a slow window. Hand the
                # episode to another server instead of spending the budget.
                mark_blocked(reason=f"{label}: no progress", host=host)
                raise CdnBlocked(
                    f"{label}: the source is refusing this server; "
                    f"trying another server")
            if time.monotonic() > deadline or pass_no >= 40:
                break
            left = sum(1 for i in range(total) if not have(i))
            if left and pass_no < 40:
                await _report(progress, f"{label} waiting out the rate limit")
                await _sleep(25 + min(35, left / 4))

    missing = [i for i in range(total) if not have(i)]
    if missing:
        raise RuntimeError(f"{label}: {len(missing)} of {total} segments failed")
    clear_blocked(host)
    return total


def _concat_segments(folder: Path, count: int, out: Path) -> None:
    with open(out, "wb") as w:
        for i in range(count):
            part = folder / f"{i:05d}.ts"
            if not part.exists():
                raise RuntimeError(f"missing segment {i}")
            with open(part, "rb") as r:
                shutil.copyfileobj(r, w, 1048576)


def _saved_segments(outdir: Path) -> int:
    """How many complete segment files are on disk, for an honest retry message."""
    try:
        return sum(1 for p in (outdir / "segments").glob("*/*.ts")
                   if p.stat().st_size > 500)
    except Exception:
        return 0


def seg_dir(root: Path, label: str, key: str, total: int = 0) -> Path:
    """A stable per-episode folder that only resets when the source changes.

    The CDN hands out a fresh token (and sometimes a different host) on every
    resolve, so keying the folder on the segment URL threw away hundreds of
    already downloaded segments on each retry. The folder now stays put and a
    small marker records which server/quality/length it holds; a genuinely
    different stream clears it so two encodings can never be joined together.
    """
    d = root / f"{label}"
    want = f"{key}|{total}"
    marker = d / ".src"
    try:
        old = marker.read_text().strip()
    except Exception:
        old = ""
    # A different server, or a different segment count, means the saved pieces
    # do not line up with the new playlist; mixing them would corrupt the file.
    if old and old.split("|")[0] != key:
        shutil.rmtree(d, ignore_errors=True)
        old = ""
    elif old and total and old.split("|")[-1] != str(total):
        shutil.rmtree(d, ignore_errors=True)
        old = ""
    d.mkdir(parents=True, exist_ok=True)
    if old != want:
        try:
            marker.write_text(want)
        except Exception:
            pass
    return d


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
           "-disposition:s:0", "default+forced",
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


def _subtitle_disposition(path: str) -> dict:
    """Return the first subtitle track's disposition flags."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s:0",
             "-show_entries", "stream_disposition=default,forced",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60).stdout
        streams = (json.loads(out or "{}").get("streams") or [])
        if not streams:
            return {}
        return streams[0].get("disposition") or {}
    except Exception:
        return {}


def ensure_subtitle_default(path: Path) -> bool:
    """Make the embedded English track switch itself on in the player.

    ``default`` alone is ignored by several players (VLC, some TV/mobile apps):
    they still open with subtitles off and ask the viewer to pick the track.
    A track flagged ``forced`` is shown without touching the subtitle menu, so
    the softsub is on from the first second. Only stream flags are rewritten;
    video and audio are copied, so the picture and sound are untouched.
    """
    if not has_subtitle_stream(str(path)):
        return False
    flags = _subtitle_disposition(str(path))
    if flags.get("default") and flags.get("forced"):
        return True
    tmp = path.with_name(path.stem + ".flags.mp4")
    _rm(tmp)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(path), "-map", "0", "-c", "copy",
           "-metadata:s:s:0", "language=eng",
           "-metadata:s:s:0", "title=English",
           "-disposition:s:0", "default+forced",
           "-movflags", "+faststart", str(tmp)]
    try:
        _run_sync(cmd, timeout=1800)
    except Canceled:
        _rm(tmp)
        raise
    except Exception as exc:
        log.warning("subtitle flag pass failed: %s", exc)
        _rm(tmp)
        return False
    if not tmp.exists() or tmp.stat().st_size < path.stat().st_size * 0.8:
        _rm(tmp)
        return False
    try:
        path.unlink()
        tmp.rename(path)
    except Exception as exc:
        log.warning("subtitle flag rename failed: %s", exc)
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

    stderr is written to a temp file, never an undrained pipe: ffmpeg prints a
    progress line twice a second, and on a long split that fills the 64 KB pipe
    buffer and blocks the encoder forever (the process waits on write, we wait
    on the process).
    """
    err = tempfile.TemporaryFile()
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err)
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if is_canceled():
                raise Canceled("cancelled by user")
            if time.monotonic() > deadline:
                raise RuntimeError("ffmpeg timed out")
            time.sleep(0.5)
        if check and proc.returncode != 0:
            err.seek(0)
            tail = err.read().decode("utf-8", "ignore").strip().splitlines()[-4:]
            raise RuntimeError(f"ffmpeg failed: {' | '.join(tail)[-300:]}")
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=30)
            except Exception:
                pass
        err.close()


async def _download_mp4(url: str, referer: str, final: Path, expected: float = 0.0,
                        progress=None) -> None:
    """Fetch a whole MP4 with ffmpeg, copying the streams (no re-encode)."""
    # A single probe catches a blocked address before ffmpeg retries for minutes.
    try:
        with httpx.Client(timeout=45, follow_redirects=True,
                          headers={"User-Agent": UA, "Referer": referer,
                                   "Range": "bytes=0-65535"}) as c:
            r = c.get(url)
        if hard_wall(r.status_code, r.content,
                     r.headers.get("content-type", "")):
            mark_blocked(reason=f"HTTP {r.status_code}", host=_host_of(url))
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
        if subtitle and subtitle.exists():
            if not has_subtitle_stream(str(encoded)):
                _rm(encoded)
                raise encoder.EncodeError("encoded file lost the subtitle")
            # The GitHub runner muxes the track as "default" only, which several
            # players ignore. Re-flag it here so the English softsub is on from
            # the first frame without opening the subtitle menu. Copy-only, so
            # the picture and sound are not touched.
            if not await asyncio.to_thread(ensure_subtitle_default, encoded):
                log.warning("could not flag the subtitle as default/forced")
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
        ctype = r.headers.get("content-type", "")
        out["blocked"] = looks_blocked(r.status_code, r.content, ctype)
        out["wall"] = hard_wall(r.status_code, r.content, ctype)
        host = _host_of(url)
        if out["blocked"]:
            # This probe is diagnostic only: it must not set a cooldown from a
            # single request, or a momentary rate-limit page would lock a host
            # for every job. The download path decides when a wall is real.
            # Is it the address, or the handshake? One Chrome-fingerprint fetch
            # of the same URL tells us whether impersonation is the way out.
            try:
                s2, b2, c2 = _cffi_get(url, headers)
                out["impersonate"] = {"status": s2, "bytes": len(b2),
                                      "blocked": looks_blocked(s2, b2, c2)}
                if s2 == 200 and len(b2) > 500:
                    clear_blocked(host)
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

    # A whole episode is downloaded as segments before it is joined, and those
    # files now survive a retry so the next attempt can resume them. Reserve
    # room for both the pieces and the joined file.
    await asyncio.to_thread(ensure_space, 900)
    async with semaphore():
        started = time.monotonic()
        budget = 60 * 50  # whole-episode ceiling, resumes included
        last = None
        blocked = False
        info = None
        tried: dict[str, str] = {}   # server name -> CDN host that refused it
        waits = 0
        wait_next = True
        for attempt in range(1, 9):
            _check_cancel()
            if time.monotonic() - started > budget:
                break
            if attempt > 1 and wait_next:
                # Segments already on disk are reused, so each attempt only
                # needs to fetch what is left. The wait lets the host's rate
                # window roll over before asking again.
                left_now = _saved_segments(outdir)
                prefix = f" ({left_now} segments saved)" if left_now else ""
                await _report(progress, f"retrying ({attempt}/8){prefix}")
                await _sleep(min(90, 20 * attempt))
            wait_next = True
            cur_host = ""
            try:
                await _report(progress, "resolving stream")
                info = await asyncio.to_thread(_resolve_info, anime_title, slug,
                                               episode, audio, tuple(tried) or None)
                host = _host_of(info.get("url") or "")
                cur_host = host
                left = cdn_cooldown_left(host) if host else 0
                if left > 0:
                    server = info.get("server")
                    if server not in tried:
                        # This host is cooling down but another server exists:
                        # use it instead of making every job wait for one host.
                        tried[server] = host
                        await _report(progress,
                                      f"{host} is cooling down; trying another server")
                        wait_next = False
                        continue
                    # Every server we know is cooling. Wait out the shortest
                    # window once instead of failing the user immediately.
                    waits += 1
                    if waits > 2:
                        last = CdnBlocked(
                            f"the source is still refusing this server; "
                            f"about {max(1, left // 60)} minute(s) left")
                        blocked = True
                        break
                    pause = min(left, 120)
                    await _report(progress,
                                  f"waiting {pause}s for the source to accept us again")
                    await _sleep(pause)
                    clear_blocked(host)
                    wait_next = False
                    continue
                # Do NOT switch servers just because this attempt failed: the same
                # server's segment files stay on disk, and the next attempt resumes
                # from them. Only a real CDN refusal (below) moves to another server.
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
                    # The playlist can point at a different host than info["url"]
                    # (the CDN rotates hosts per session). Check the host that
                    # actually serves the segments, so a cooling host is skipped
                    # immediately instead of spending a 60 s wall probe on it.
                    if vmeta["segments"]:
                        seg_host = _host_of(vmeta["segments"][0])
                        if seg_host:
                            cur_host = seg_host
                            if cdn_cooldown_left(seg_host) > 0:
                                raise CdnBlocked(
                                    f"{seg_host} is cooling down; "
                                    f"trying another server")
                    ameta = None
                    if streams.get("audio"):
                        ameta = await asyncio.to_thread(media_playlist, streams["audio"],
                                                        info["referer"])
                        if ameta.get("segments"):
                            audio_host = _host_of(ameta["segments"][0])
                            if audio_host and cdn_cooldown_left(audio_host) > 0:
                                cur_host = audio_host
                                raise CdnBlocked(
                                    f"{audio_host} is cooling down; "
                                    f"trying another server")
                    # Stable across re-resolves: the same server at the same height
                    # keeps its partial download, a different one starts clean.
                    src_key = f"{info.get('server') or 'cdn'}:{h}"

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
                        if hard_wall(pstatus, pbody, pctype):
                            mark_blocked(reason=f"HTTP {pstatus}",
                                         host=_host_of(probe_url))
                            raise CdnBlocked(
                                f"the source is blocking this server (HTTP {pstatus}); "
                                f"trying another server")
                        if pstatus in (0, 403, 429, 503):
                            # Rate limited rather than walled: let ffmpeg's own
                            # reconnect logic ride it out at a slower pace.
                            pace["rps"] = max(pace["floor"], pace["rps"] * 0.6)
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
                        vdir = seg_dir(seg_root, "video", src_key, len(vmeta["segments"]))
                        count = await _fetch_segments(vmeta["segments"], vdir, info["referer"],
                                                      progress, "video")
                        vts = seg_root / "video.ts"
                        await asyncio.to_thread(_concat_segments, vdir, count, vts)
                        # The segment folder is kept until the whole job succeeds:
                        # if the audio or the encode fails, the next attempt reuses
                        # it instead of re-downloading the video from scratch.
                        vdur = probe_duration(str(vts)) or 0.0
                        if expected and vdur < expected - 5:
                            raise RuntimeError(f"video stream ends at {vdur:.0f}s "
                                               f"of {expected:.0f}s")

                        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(vts)]
                        if ameta and ameta["segments"]:
                            adir = seg_dir(seg_root, "audio", src_key, len(ameta["segments"]))
                            acount = await _fetch_segments(ameta["segments"], adir,
                                                           info["referer"], progress, "audio")
                            ats = seg_root / "audio.ts"
                            await asyncio.to_thread(_concat_segments, adir, acount, ats)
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
                if not sub_path:
                    # No usable embedded track (or it could not be fetched): try
                    # Anikoto's separate English subtitle for the same episode. This
                    # is what a Japanese-audio episode needs when its server ships
                    # none, so it must not be limited to one source.
                    await _report(progress, "fetching English subtitle")
                    try:
                        extra = await asyncio.to_thread(_anikoto_subs, anime_title,
                                                        episode, audio)
                    except Exception:
                        extra = {"tracks": [], "duration": 0.0}
                    if extra.get("tracks"):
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
                shutil.rmtree(outdir / "segments", ignore_errors=True)
                if use_x265:
                    final, soft = await _x265(final, sub_path, outdir, anime_title,
                                              slug, episode, audio, quality,
                                              expected, progress, release_slot=True)
                elif sub_path:
                    soft = await asyncio.to_thread(mux_subtitle, final, sub_path)
                    if not soft:
                        raise SubtitleError(
                            "the English subtitle could not be embedded in the video")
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
                srv = info.get("server") if isinstance(info, dict) else None
                host = cur_host or (_host_of((info or {}).get("url") or "")
                                    if isinstance(info, dict) else "")
                log.warning("download attempt %s refused by the CDN (%s, %s): %s",
                            attempt, srv, host or "-", exc)
                _rm(final)
                if srv:
                    tried[srv] = host
                # Try every server this episode has before giving up: one walled
                # server/host must not sink the whole download.
                if attempt >= 8 or len(tried) >= 6:
                    break
                # A refusal is the one case where the partial files are useless:
                # this server will not serve them. Move to another server.
                shutil.rmtree(outdir / "segments", ignore_errors=True)
                await _report(progress, "source blocked us; trying another server")
                wait_next = False
                continue
            except encoder.EncodeError:
                shutil.rmtree(outdir / "segments", ignore_errors=True)
                raise
            except SubtitleError:
                # The episode downloaded fine; only the subtitle could not be
                # embedded. Re-downloading cannot fix that, and sending a file
                # without its English dialogue would be a silent failure.
                shutil.rmtree(outdir / "segments", ignore_errors=True)
                raise
            except Exception as exc:
                last = exc
                log.warning("download attempt %s failed: %s", attempt, exc)
                _rm(final)
                # Segment files that already landed stay on disk; the top of the
                # next attempt reports how many and waits out the rate window.
                # Deleting the folder here is what used to throw away ~200
                # downloaded segments on every retry.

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
                    fdur = float(fstreams.get("duration") or 0)
                    sub_path = await _subtitle(
                        finfo.get("subtitle_tracks") or finfo.get("subtitles") or [],
                        final, fdur)
                    if not sub_path:
                        # Same rule as the main path: a Japanese-audio episode must
                        # carry its English subtitle, so try the separate source.
                        try:
                            extra = await asyncio.to_thread(_anikoto_subs, anime_title,
                                                            episode, audio)
                        except Exception:
                            extra = {"tracks": [], "duration": 0.0}
                        if extra.get("tracks"):
                            sub_path = await _subtitle(extra["tracks"], final,
                                                       extra["duration"] or fdur)
                    if not sub_path:
                        raise SubtitleError(
                            "this episode has no English subtitle track")
                    soft = False
                    if use_x265:
                        final, soft = await _x265(
                            final, sub_path, outdir, anime_title, slug, episode,
                            audio, quality, float(fstreams.get("duration") or 0),
                            progress, release_slot=True)
                    elif sub_path:
                        soft = await asyncio.to_thread(mux_subtitle, final, sub_path)
                        if not soft:
                            raise SubtitleError(
                                "the English subtitle could not be embedded in the video")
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
            except SubtitleError:
                raise
            except Exception as exc:
                last = exc
                _rm(final)
                if "403" in str(exc) or "forbidden" in str(exc).lower():
                    # The message carries no page, so this cannot tell a real
                    # challenge from the rate limit. Report it, but do not put a
                    # multi-minute global cooldown on a source that may be fine.
                    raise CdnBlocked(
                        f"the source refused this server: {str(exc)[:150]}")

        raise RuntimeError(f"download failed after 8 tries: {last}")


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
                  skip: str | set[str] | tuple[str, ...] | None = None) -> dict:
    """Resolve on MKissa, then fall back to Anikoto for the same episode."""
    if str(slug).startswith("mk:"):
        try:
            first = next(iter(skip)) if isinstance(skip, (set, tuple)) and skip else skip
            return mkissa.resolve(slug, episode, audio, first)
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
            # Strip a UTF-8 BOM first: the sources serve tracks with one, and it
            # used to defeat the WEBVTT check below, so the track was treated as
            # unreadable and the episode shipped with no subtitle.
            text = text.lstrip("\ufeff")
            if text.strip().startswith("WEBVTT") or ("-->" in text and "Dialogue:" not in text):
                text = vtt_to_srt(text)
            elif "[Script Info]" in text and "Dialogue:" in text:
                # Some servers really do ship ASS; handle both without guessing.
                text = ass_to_srt(text)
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


def ass_to_srt(ass: str) -> str:
    """Convert an Advanced SubStation Alpha (ASS/SSA) script to SRT.

    The anime sources ship their English tracks as ASS, not VTT, so a VTT-only
    converter silently rejected every track and the episode was delivered with no
    subtitle at all. Only the dialogue events are kept: ASS timing is
    ``H:MM:SS.cc`` and the text is the last of nine comma-separated fields.
    """
    if "Dialogue:" not in ass:
        return ""
    out, idx = [], 1
    seen = set()
    for raw in ass.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line.lower().startswith("dialogue:"):
            continue
        # Dialogue: layer,start,end,style,name,marginL,marginR,marginV,effect,text
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        start, end, text = parts[1].strip(), parts[2].strip(), parts[9]
        a = _ass_ts(start)
        c = _ass_ts(end)
        if not a or not c:
            continue
        body = _clean_cue(text)
        if not body:
            continue
        key = (a, body)
        if key in seen:
            continue
        seen.add(key)
        out.append(f"{idx}\n{a} --> {c}\n{body}\n")
        idx += 1
    return "\n".join(out)


def _ass_ts(t: str) -> str:
    """``H:MM:SS.cc`` (ASS) to ``HH:MM:SS,mmm`` (SRT)."""
    m = re.match(r"^\s*(\d+):(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*$", t)
    if not m:
        return ""
    h, mnt, s, frac = m.groups()
    ms = int((frac + "00")[:3]) if len(frac) <= 3 else int(frac[:3])
    return f"{int(h):02d}:{int(mnt):02d}:{int(s):02d},{ms:03d}"


# A cue that is only ASS vector-drawing coordinates (\\p1..\\p0), e.g.
# "m 2 0 l 1920 0 1920 160 0 160". Not dialogue; must never be shipped.
_DRAWING_RE = re.compile(r"^[mlbspcMLBSPC0-9.,\-\s]+$")


def _clean_cue(raw: str) -> str:
    """Turn one subtitle body into clean dialogue text (or "" to drop it).

    The sources serve *typeset* tracks: real lines plus a karaoke section where
    every single letter is its own cue (``<b>e</b>``), plus vector-drawing cues.
    Shipping those made a subtitle that was mostly noise, so single-character
    cues and drawing coordinates are dropped here for both VTT and ASS.
    """
    body = re.sub(r"\{[^}]*\}", "", raw)                     # ASS override blocks
    body = body.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    body = re.sub(r"<[^>]+>", "", body)                      # <b>, <i>, <c.x>, ...
    body = body.replace("\u200b", "").strip()
    if not body:
        return ""
    # A lone letter is karaoke timing, never a whole subtitle line.
    if len(body) <= 1:
        return ""
    if _DRAWING_RE.match(body):
        return ""
    return body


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
    seen = set()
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
        text = _clean_cue("\n".join(body))
        if not text:
            continue
        # Karaoke repeats the same cue several times at the same instant; keep one.
        key = (a.strip(), text)
        if key in seen:
            continue
        seen.add(key)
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
            mark_blocked(reason="direct 403", host=_host_of(url))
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
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(src), "-c", "copy", "-map", "0",
             "-f", "segment", "-segment_time", f"{total / n:.3f}",
             "-reset_timestamps", "1", pattern],
            timeout=60 * 60, check=False,
        )
        parts = [p for p in sorted(seg_dir.glob(f"*{src.suffix}"))
                 if p.stat().st_size > 0]
        if not parts:
            break
        biggest = max(p.stat().st_size for p in parts) / 1048576
        if biggest <= max_mb or n >= max_parts:
            break
        # Too big: more slices, and let the next pass aim under the limit.
        target = max(10.0, target * (max_mb / biggest) * 0.9)
    if not parts:
        raise RuntimeError("the episode could not be split for Telegram")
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
