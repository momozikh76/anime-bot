import asyncio
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import httpx

from .config import DOWNLOAD_DIR, PROXY, QUALITIES, UA
from .sources import anikoto_native

_sem = None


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
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    tail = []
    try:
        async with asyncio.timeout(timeout):
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                tail.append(line)
                del tail[:-5]
            await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("download timed out")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg/yt-dlp failed: {' | '.join(tail)[-300:]}")
    return "\n".join(tail)


def _headers(referer: str) -> list[str]:
    return [
        "--user-agent", UA,
        "--add-header", f"Referer:{referer}",
        "--add-header", "Origin:https://megaplay.buzz",
        "--add-header", "Accept-Language:en-US,en;q=0.9",
    ]


def pick_variant(master_url: str, height: int, referer: str) -> str:
    """Read a master playlist and return the media playlist closest to `height`."""
    kw = {"timeout": 40, "follow_redirects": True,
          "headers": {"User-Agent": UA, "Referer": referer}}
    if PROXY:
        kw["proxy"] = PROXY
    try:
        with httpx.Client(**kw) as c:
            text = c.get(master_url).text
    except Exception:
        return master_url
    if "#EXT-X-STREAM-INF" not in text:
        return master_url
    best, best_score = master_url, 10 ** 9
    lines = [l.strip() for l in text.splitlines()]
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
    return best


def probe_duration(path: str) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=90).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def _complete(path: Path, min_seconds: float = 60) -> bool:
    if not path.exists() or path.stat().st_size < 2_000_000:
        return False
    duration = probe_duration(str(path))
    return duration is not None and duration >= min_seconds


async def download(anime_title: str, slug: str, episode: int, audio: str, quality: str,
                   job_id: int, progress=None) -> dict:
    if quality not in QUALITIES:
        quality = "720"
    audio = "dub" if audio == "dub" else "sub"
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    h = int(quality)
    final = outdir / f"{safe_name(anime_title)} - E{episode:03d} [{audio}][{QUALITIES[quality]}].mp4"

    async with semaphore():
        last = None
        for attempt in range(1, 4):
            if attempt > 1:
                await _report(progress, f"retrying ({attempt}/3)")
                await asyncio.sleep(4 * attempt)
            try:
                await _report(progress, "resolving stream")
                info = await asyncio.to_thread(anikoto_native.resolve, slug, episode, audio)
                variant = await asyncio.to_thread(pick_variant, info["url"], h, info["referer"])
                await _report(progress,
                              f"downloading from {info.get('server', 'cdn')} at {QUALITIES[quality]}")

                hdr = (f"Referer: {info['referer']}\r\nOrigin: https://megaplay.buzz\r\n"
                       "Accept-Language: en-US,en;q=0.9\r\n")
                cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-extension_picky", "0",
                    "-user_agent", UA, "-headers", hdr,
                    "-reconnect", "1", "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "10",
                    "-i", variant, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart", str(final),
                ]
                try:
                    await _run(cmd)
                except Exception:
                    await _report(progress, "ffmpeg failed, trying yt-dlp")
                    _rm(final)
                    ytdlp_cmd = [
                        sys.executable, "-m", "yt_dlp", "-f",
                        f"bv*[height<={h}]+ba/b[height<={h}]/b",
                        "--merge-output-format", "mp4", "--concurrent-fragments", "4",
                        "--retries", "10", "--fragment-retries", "20",
                        "-o", str(final), *_headers(info["referer"]), info["url"],
                    ]
                    await _run(ytdlp_cmd)

                if not _complete(final):
                    others = sorted(outdir.glob("*.mp4"),
                                    key=lambda p: p.stat().st_size, reverse=True)
                    if others and _complete(others[0]):
                        final = others[0]
                    else:
                        raise RuntimeError("downloaded file looks incomplete")

                sub_path = await _subtitle(info.get("subtitles") or [], final)
                await _report(progress, "downloaded")
                return {
                    "path": str(final),
                    "subs": str(sub_path) if sub_path else None,
                    "size": final.stat().st_size,
                    "quality": QUALITIES[quality],
                    "audio": audio,
                }
            except Exception as exc:
                last = exc
                _rm(final)
        raise RuntimeError(f"download failed after 3 tries: {last}")


async def download_subtitles(anime_title: str, slug: str, episode: int, audio: str,
                             job_id: int, progress=None) -> dict:
    """Fetch only the English subtitle of one episode, converted to SRT."""
    audio = "dub" if audio == "dub" else "sub"
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    target = outdir / f"{safe_name(anime_title)} - E{episode:03d} [{audio}].srt"

    async with semaphore():
        last = None
        for attempt in range(1, 4):
            if attempt > 1:
                await _report(progress, f"retrying ({attempt}/3)")
                await asyncio.sleep(3 * attempt)
            try:
                await _report(progress, "fetching subtitles")
                info = await asyncio.to_thread(anikoto_native.resolve, slug, episode, audio)
                urls = info.get("subtitles") or []
                if not urls:
                    raise RuntimeError("this episode has no English subtitle track")
                path = await _subtitle(urls, target)
                if not path or not path.exists() or path.stat().st_size < 200:
                    raise RuntimeError("subtitle download failed")
                await _report(progress, "subtitle ready")
                return {"path": str(path), "subs": None, "size": path.stat().st_size,
                        "quality": "srt", "audio": audio}
            except Exception as exc:
                last = exc
        raise RuntimeError(f"subtitle failed after 3 tries: {last}")


def _rm(path: Path):
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


async def _subtitle(urls: list[str], video: Path) -> Path | None:
    if not urls:
        return None
    target = video.with_suffix(".srt")
    for url in urls[:2]:
        try:
            kw = {"timeout": 60, "follow_redirects": True,
                  "headers": {"Referer": "https://megaplay.buzz/", "User-Agent": UA}}
            if PROXY:
                kw["proxy"] = PROXY
            with httpx.Client(**kw) as c:
                text = c.get(url).text
            if text.strip().startswith("WEBVTT") or "-->" in text:
                if text.strip().startswith("WEBVTT"):
                    text = vtt_to_srt(text)
                target.write_text(text, encoding="utf-8")
                return target
        except Exception:
            continue
    return None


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
                          progress=None) -> dict:
    outdir = Path(DOWNLOAD_DIR) / str(job_id)
    outdir.mkdir(parents=True, exist_ok=True)
    h = 480 if str(quality).startswith("480") else 720
    fmt = f"bv*[height<={h}]+ba/b[height<={h}]/b"
    final = outdir / f"{safe_name(title)} [{h}p].mp4"
    cmd = [sys.executable, "-m", "yt_dlp", "-f", fmt, "--merge-output-format", "mp4",
           "--concurrent-fragments", "8", "--retries", "10", "--fragment-retries", "20",
           "-o", str(final), "--user-agent", UA, url]
    await _report(progress, "downloading")
    await _run(cmd)
    if not final.exists():
        matches = sorted(outdir.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
        if not matches:
            raise RuntimeError("no video produced")
        final = matches[0]
    return {"path": str(final), "subs": None, "size": final.stat().st_size,
            "quality": f"{h}p", "audio": "unknown"}


def split_for_telegram(path: str, max_mb: int = 45, parts: int = 6) -> list[str]:
    src = Path(path)
    size_mb = src.stat().st_size / 1048576
    if size_mb <= max_mb:
        return [str(src)]
    n = max(1, min(parts, int(size_mb // max_mb) + 1))
    seg_dir = src.parent / f"parts_{src.stem}"
    seg_dir.mkdir(exist_ok=True)
    total = probe_duration(str(src)) or 1440.0
    chunk = total / n
    pattern = str(seg_dir / f"{safe_name(src.stem)}_part%02d{src.suffix}")
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), "-c", "copy", "-map", "0",
         "-f", "segment", "-segment_time", f"{chunk:.3f}",
         "-reset_timestamps", "1", pattern],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return sorted(str(p) for p in seg_dir.glob(f"*{src.suffix}"))


def cleanup_job_dir(job_id) -> None:
    shutil.rmtree(Path(DOWNLOAD_DIR) / str(job_id), ignore_errors=True)


def free_gb() -> float:
    try:
        return shutil.disk_usage(DOWNLOAD_DIR).free / 1073741824
    except Exception:
        return 0.0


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
