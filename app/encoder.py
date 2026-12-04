"""Build x265 (HEVC) episodes on GitHub Actions.

The free Render box only gets a fraction of a CPU, so encoding HEVC there takes
hours per episode. A public GitHub Actions runner has real cores and free
minutes, so the bot uploads the already verified H.264 episode to a temporary
release, dispatches a workflow that re-encodes it to x265 (keeping the original
audio and muxing the chosen English subtitle), then downloads the result and
checks it before the normal delivery targets run.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests

from .config import DOWNLOAD_DIR, GITHUB_TOKEN
from .uploaders import github as gh

API = "https://api.github.com"
EVENT = "encode_x265"
WORKFLOW = "encode.yml"

# One stream between the free Render box and GitHub moves roughly half a
# megabyte per second. Splitting the big transfers into a few byte ranges and
# running them at once multiplies that.
PARTS = max(1, int(os.getenv("X265_PARTS", "4") or 4))
SPLIT_OVER = 48 * 1024 * 1024

_owner_cache: str | None = None

log = logging.getLogger("anime-bot")


class EncodeError(Exception):
    pass


def configured() -> bool:
    return bool(GITHUB_TOKEN)


def _headers() -> dict:
    if not GITHUB_TOKEN:
        raise EncodeError("GITHUB_TOKEN is not configured")
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _owner() -> str:
    global _owner_cache
    if _owner_cache is None:
        try:
            _owner_cache = gh._whoami()
        except Exception as exc:
            raise EncodeError(f"GitHub auth failed: {exc}")
    return _owner_cache


def encode_repo() -> str:
    """Repo that holds the workflow and the temporary release assets."""
    return os.getenv("ENCODE_REPO", "").strip() or f"{_owner()}/anime-bot"


def tag_for(slug: str, episode: int, audio: str, height: int) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", str(slug).replace("mk:", "").lower()).strip("-")
    return f"x265-{stem[:40]}-e{episode}-{audio}-{height}p-{int(time.time())}"


def _dispatch(payload: dict) -> None:
    r = requests.post(f"{API}/repos/{encode_repo()}/dispatches", headers=_headers(),
                      json={"event_type": EVENT, "client_payload": payload}, timeout=45)
    if r.status_code not in (200, 201, 204):
        raise EncodeError(f"dispatch failed: {r.status_code} {r.text[:200]}")


def _release(repo: str, tag: str) -> dict | None:
    r = requests.get(f"{API}/repos/{repo}/releases/tags/{tag}", headers=_headers(),
                     timeout=30)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        return None
    return r.json()


def _asset(repo: str, tag: str) -> dict | None:
    rel = _release(repo, tag)
    if not rel:
        return None
    for asset in rel.get("assets") or []:
        if asset.get("state") == "uploaded" and int(asset.get("size") or 0) > 0:
            return asset
    return None


def _run_state(tag: str) -> tuple[str, str]:
    """('wait', '') / ('ok', '') / ('failed', 'message') for this encode tag."""
    url = f"{API}/repos/{encode_repo()}/actions/workflows/{WORKFLOW}/runs"
    try:
        r = requests.get(url, headers=_headers(), timeout=30,
                         params={"event": "repository_dispatch", "per_page": 40})
    except Exception:
        return "wait", ""
    if r.status_code != 200:
        return "wait", ""
    seen = False
    for run in r.json().get("workflow_runs") or []:
        title = str(run.get("display_title") or "")
        if tag not in title:
            continue
        seen = True
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status == "completed":
            if conclusion == "success":
                return "ok", ""
            return "failed", (f"GitHub Actions run {conclusion}: "
                              f"{run.get('html_url')}")
    return ("wait" if seen else "missing"), ""


def _delete_release(tag: str) -> None:
    repo = encode_repo()
    try:
        rel = _release(repo, tag)
        if rel:
            requests.delete(f"{API}/repos/{repo}/releases/{rel['id']}",
                            headers=_headers(), timeout=60)
    except Exception:
        pass


def drop_release(tag: str) -> None:
    """Remove the temporary release once the caller accepted the file."""
    _delete_release(tag)


def sweep(max_age_hours: float = 6.0) -> int:
    """Delete temporary x265 releases left behind by a restart or a failure."""
    from datetime import datetime, timezone
    repo = encode_repo()
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    try:
        for page in range(1, 6):
            r = requests.get(f"{API}/repos/{repo}/releases", headers=_headers(),
                             params={"per_page": 100, "page": page}, timeout=45)
            if r.status_code != 200:
                break
            releases = r.json()
            if not releases:
                break
            for rel in releases:
                tag = str(rel.get("tag_name") or "")
                if not tag.startswith("x265-"):
                    continue
                try:
                    created = datetime.fromisoformat(
                        str(rel.get("created_at") or "").replace("Z", "+00:00"))
                    stamp = created.replace(tzinfo=created.tzinfo or timezone.utc).timestamp()
                except Exception:
                    continue
                if stamp < cutoff:
                    requests.delete(f"{API}/repos/{repo}/releases/{rel['id']}",
                                    headers=_headers(), timeout=60)
                    removed += 1
    except Exception:
        pass
    return removed


def _asset_url(asset: dict) -> str:
    return f"{API}/repos/{encode_repo()}/releases/assets/{asset['id']}"


def _range_size(asset: dict) -> int | None:
    """Total size if GitHub's asset endpoint honours a byte range."""
    try:
        r = requests.get(_asset_url(asset),
                         headers={**_headers(), "Accept": "application/octet-stream",
                                  "Range": "bytes=0-0"},
                         stream=True, timeout=(30, 60), allow_redirects=True)
        try:
            if r.status_code != 206:
                return None
            span = r.headers.get("Content-Range") or ""
            if "/" in span and span.rsplit("/", 1)[1].isdigit():
                return int(span.rsplit("/", 1)[1])
        finally:
            r.close()
    except Exception:
        return None
    return None


def _download_parallel(asset: dict, dest: Path, state: dict, parts: int) -> Path | None:
    """Fetch several byte ranges at once; None means 'use the single stream'."""
    size = _range_size(asset)
    if not size or size < SPLIT_OVER:
        return None
    parts = max(2, min(parts, 6))
    step = (size + parts - 1) // parts
    sent = {}
    lock = threading.Lock()

    def one(index: int) -> None:
        start = index * step
        end = min(size, start + step) - 1
        if start > end:
            return
        got = 0
        url = _asset_url(asset)
        headers = {**_headers(), "Accept": "application/octet-stream",
                   "Range": f"bytes={start}-{end}"}
        with requests.get(url, headers=headers, stream=True,
                          timeout=(30, 120)) as r:
            if r.status_code != 206:
                raise EncodeError(f"range {index} answered {r.status_code}")
            with open(dest.with_suffix(f".part{index}"), "wb") as fh:
                for chunk in r.iter_content(1024 * 256):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    got += len(chunk)
                    with lock:
                        sent[index] = got
                        state["pct"] = int(sum(sent.values()) * 100 / size)

    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(max_workers=parts) as pool:
            list(pool.map(one, range(parts)))
        with open(dest, "wb") as out:
            for index in range(parts):
                part = dest.with_suffix(f".part{index}")
                if part.exists():
                    with open(part, "rb") as fh:
                        while True:
                            data = fh.read(1024 * 1024)
                            if not data:
                                break
                            out.write(data)
                    part.unlink()
    except Exception:
        for index in range(parts):
            dest.with_suffix(f".part{index}").unlink(missing_ok=True)
        return None
    if dest.stat().st_size < size - 1024:
        return None
    state["pct"] = 100
    return dest


def _download_sync(asset: dict, dest: Path, state: dict, parts: int = 1) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if parts > 1:
        got = _download_parallel(asset, dest, state, parts)
        if got is not None:
            return got
    url = _asset_url(asset)
    total = int(asset.get("size") or 0)
    done = 0
    with requests.get(url, headers={**_headers(), "Accept": "application/octet-stream"},
                      stream=True, timeout=(30, 300)) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1024 * 512):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if total:
                    state["pct"] = int(done * 100 / total)
    if total and dest.stat().st_size < total - 1024:
        raise EncodeError(f"encoded file ended at {dest.stat().st_size} of {total} bytes")
    state["pct"] = 100
    return dest


async def _download(asset: dict, dest: Path, progress=None, parts: int = 1) -> Path:
    """Stream the release asset in a thread and keep the progress card alive."""
    state = {"pct": 0}
    task = asyncio.create_task(
        asyncio.to_thread(_download_sync, asset, dest, state, parts))
    last = -10
    while True:
        done, _ = await asyncio.wait({task}, timeout=8)
        if done:
            task.result()
            return dest
        pct = int(state.get("pct") or 0)
        if progress and pct >= last + 5:
            last = pct
            await _say(progress, f"x265 downloading result {pct}%")


async def _wait_for_asset(tag: str, progress=None, timeout: float = 10800.0) -> dict:
    start = time.monotonic()
    last_report = -10
    while time.monotonic() - start < timeout:
        asset = await asyncio.to_thread(_asset, encode_repo(), tag)
        if asset:
            return asset
        state, message = await asyncio.to_thread(_run_state, tag)
        elapsed = time.monotonic() - start
        if state == "failed" and elapsed > 45:
            raise EncodeError(message)
        if state == "missing" and elapsed > 300:
            raise EncodeError("the x265 workflow did not start on GitHub")
        minutes = int(elapsed / 60)
        if progress and minutes >= last_report + 1:
            try:
                await progress(f"x265 {minutes} min")
            except Exception:
                pass
            last_report = minutes
        await asyncio.sleep(20)
    raise EncodeError("x265 encoding took too long (over 3 hours)")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _split_source(path: Path, parts: int, workdir: Path) -> list[Path]:
    """Cut a file into byte ranges without loading it all into memory."""
    size = path.stat().st_size
    parts = max(2, min(parts, 6))
    step = (size + parts - 1) // parts
    workdir.mkdir(parents=True, exist_ok=True)
    out = []
    remaining = size
    with open(path, "rb") as src:
        for index in range(parts):
            if remaining <= 0:
                break
            target = workdir / f"src.part{index}"
            want = min(step, remaining)
            with open(target, "wb") as dst:
                left = want
                while left > 0:
                    block = src.read(min(1024 * 1024, left))
                    if not block:
                        break
                    dst.write(block)
                    left -= len(block)
            remaining -= want
            out.append(target)
    return out


def _upload_parts(paths: list[Path], tag: str, repo: str, label: str,
                  progress, loop) -> list[str]:
    """Upload the byte ranges at the same time, reporting one combined percent."""
    sizes = [p.stat().st_size for p in paths]
    total = sum(sizes) or 1
    sent = [0] * len(paths)
    lock = threading.Lock()
    state = {"pct": 0}
    links: list[str | None] = [None] * len(paths)

    def make_cb(index: int):
        def cb(value: int) -> None:
            with lock:
                sent[index] = int(sizes[index] * max(0, min(100, value)) / 100)
                pct = int(sum(sent) * 100 / total)
                if pct < state["pct"] + 5 and pct != 100:
                    return
                state["pct"] = pct
            try:
                if loop is not None:
                    loop.call_soon_threadsafe(_push_pct, progress, loop, pct)
            except Exception:
                pass
        return cb

    def one(index: int) -> None:
        links[index] = gh.upload(str(paths[index]), tag,
                                 f"source.part{index}", repo,
                                 make_cb(index), f"{label}.part{index}")["link"]

    from concurrent.futures import ThreadPoolExecutor
    # Create the release once: four simultaneous creates would race and one of
    # them would fail with a tag validation error.
    gh._release(repo, tag)
    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        list(pool.map(one, range(len(paths))))
    missing = [i for i, link in enumerate(links) if not link]
    if missing:
        raise EncodeError(f"source part upload failed: {missing}")
    return [link for link in links if link]


def bench_transfer(mb: int = 8, parts: int = 4) -> dict:
    """Measure upload and download throughput to GitHub, single vs parallel."""
    import tempfile
    from concurrent.futures import ThreadPoolExecutor
    mb = max(1, min(mb, 16))
    blob = os.urandom(1024 * 1024)
    work = Path(tempfile.mkdtemp(prefix="bench-"))
    data = work / "blob.bin"
    with open(data, "wb") as fh:
        for _ in range(mb):
            fh.write(blob)
    out = {"mb": mb, "upload": {}, "download": {}}
    tag = f"x265-bench-{int(time.time())}"
    try:
        started = time.monotonic()
        up = gh.upload(str(data), tag, "blob.bin", encode_repo(), None, "blob")
        out["upload"]["single_mbps"] = round(
            mb / max(0.001, time.monotonic() - started), 2)
        asset = _asset(encode_repo(), tag)
        started = time.monotonic()
        target = work / "single.bin"
        if asset:
            _download_sync(asset, target, {}, 1)
            out["download"]["single_mbps"] = round(
                target.stat().st_size / 1048576 / max(0.001, time.monotonic() - started), 2)
        if parts > 1 and asset:
            got = _download_parallel(asset, work / "multi.bin", {}, parts)
            out["download"]["parallel_parts"] = parts
            out["download"]["parallel_ok"] = got is not None
        if parts > 1:
            slices = _split_source(data, parts, work / "parts")
            started = time.monotonic()
            _upload_parts(slices, tag, encode_repo(), "blob", None, None)
            out["upload"]["parallel_mbps"] = round(
                mb / max(0.001, time.monotonic() - started), 2)
            out["upload"]["parallel_parts"] = len(slices)
    except Exception as exc:
        out["error"] = str(exc)[:200]
    finally:
        _delete_release(tag)
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    return out


async def encode(source: Path, subtitle: Path | None, out_name: str, tag: str,
                 height: int, expected: float = 0.0, progress=None,
                 crf: int = 26, preset: str = "fast", attempts: int = 2) -> Path:
    """Upload the verified H.264 episode, encode it to x265, fetch the result."""
    if not configured():
        raise EncodeError("GITHUB_TOKEN is not configured")
    repo = encode_repo()
    src_tag = f"{tag}-src"
    source = Path(source)
    size = source.stat().st_size
    work = Path(DOWNLOAD_DIR) / tag / "src-parts"
    slices: list[Path] = []
    try:
        await _say(progress, "x265 uploading source")
        if PARTS > 1 and size >= SPLIT_OVER:
            try:
                slices = await asyncio.to_thread(_split_source, source, PARTS, work)
                urls = await asyncio.to_thread(
                    _upload_parts, slices, src_tag, repo, out_name, progress,
                    asyncio.get_running_loop())
                digest = await asyncio.to_thread(_sha256, source)
                source_url = urls[0]
            except Exception as exc:
                # One slow or rejected part must not lose the episode: fall back
                # to the single stream that has always worked.
                log.warning("parallel source upload failed (%s); retrying as one stream", exc)
                for part in slices:
                    part.unlink(missing_ok=True)
                slices = []
                await asyncio.to_thread(_delete_release, src_tag)
                await _say(progress, "x265 uploading source")
                up = await asyncio.to_thread(_upload_with_progress, str(source),
                                             src_tag, "source.mp4", repo, out_name,
                                             progress, asyncio.get_running_loop())
                urls, digest, source_url = [up["link"]], "", up["link"]
        else:
            up = await asyncio.to_thread(_upload_with_progress, str(source), src_tag,
                                         "source.mp4", repo, out_name, progress,
                                         asyncio.get_running_loop())
            urls, digest, source_url = [up["link"]], "", up["link"]
        payload = {
            "source_url": source_url,
            "source_parts": json.dumps(urls) if len(urls) > 1 else "",
            "source_size": str(size),
            "source_sha256": digest,
            "subtitle_url": "",
            "tag": tag,
            "height": str(height),
            "crf": str(crf),
            "preset": preset,
            "duration": f"{expected:.1f}",
        }
        if subtitle and Path(subtitle).exists() and Path(subtitle).stat().st_size > 0:
            sub = await asyncio.to_thread(gh.upload, str(subtitle), src_tag,
                                         "subtitle.srt", repo, None,
                                         Path(subtitle).name)
            payload["subtitle_url"] = sub["link"]

        dest = Path(DOWNLOAD_DIR) / tag / out_name
        last: Exception | None = None
        total = max(1, attempts)
        for attempt in range(1, total + 1):
            try:
                # A retry may only need to fetch an already finished asset.
                asset = await asyncio.to_thread(_asset, encode_repo(), tag)
                if not asset:
                    await asyncio.to_thread(_dispatch, payload)
                    await _say(progress, "x265 queued on GitHub")
                    asset = await _wait_for_asset(tag, progress)
                return await _download(asset, dest, progress, PARTS)
            except EncodeError as exc:
                last = exc
                if dest.exists():
                    dest.unlink(missing_ok=True)
                if attempt >= total:
                    break
                await _say(progress, "x265 retrying")
                await asyncio.sleep(15 * attempt)
        raise last or EncodeError("x265 encoding failed")
    finally:
        for part in slices:
            part.unlink(missing_ok=True)
        try:
            work.rmdir()
        except Exception:
            pass
        # The source release is always temporary. The encoded release stays until
        # the caller has verified the file, so a failed check can retry cheaply.
        await asyncio.to_thread(_delete_release, src_tag)


async def _say(progress, text: str) -> None:
    if not progress:
        return
    try:
        r = progress(text)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        pass


def _upload_with_progress(path: str, tag: str, asset_name: str, repo: str,
                          label: str, progress, loop) -> dict:
    """Upload in this thread while publishing the percentage to the async loop."""
    state = {"pct": 0}

    def pct(value: int) -> None:
        try:
            if value < state["pct"] + 5 and value < 100:
                return
            state["pct"] = value
            loop.call_soon_threadsafe(_push_pct, progress, loop, value)
        except Exception:
            pass

    return gh.upload(path, tag, asset_name, repo, pct, label)


def _push_pct(progress, loop, value: int) -> None:
    if not progress:
        return
    try:
        r = progress(f"x265 uploading source {value}%")
        if asyncio.iscoroutine(r):
            loop.create_task(r)
    except Exception:
        pass
