"""Custom Anikoto extractor: episode metadata, server lists, and signed HLS manifests.

The third party `anikoto` CLI is useful as a reference but breaks whenever the CDN
changes its player payload, so this module speaks to the site endpoints directly.
"""
import re
import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..config import PROXY, UA
from .. import db

HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "*/*",
}
MEGA_REFERER = "https://megaplay.buzz/"


class ExtractError(Exception):
    pass


# English tracks that only cover on-screen text / songs are useless for a viewer
# who needs the dialogue, so they are ranked last and never win a tie.
_SIGNS = ("sign", "song", "forced", "typeset", "caption", "sdh", "op/ed")


def _track_rank(label: str) -> int:
    low = (label or "").lower()
    return 1 if any(k in low for k in _SIGNS) else 0


def _client(timeout=25):
    kw = {"timeout": timeout, "headers": HEADERS, "follow_redirects": True}
    if PROXY:
        kw["proxy"] = PROXY
    return httpx.Client(**kw)


def _mirror() -> str:
    from .anikoto import live_host
    return live_host()


def episode_rows(slug: str, ep: int) -> list[dict]:
    """Return raw episode dicts (with encrypted server ids) for one episode number."""
    from .anikoto import _request
    html = _request(f"/watch/{slug}/ep-{ep}")
    ani_id = re.search(r'data-anime-id="(\d+)"', html)
    if not ani_id:
        raise ExtractError("anime id missing")
    data = _request(f"/ajax/episode/list/{ani_id.group(1)}", ajax=True, expect_json=True)
    html = data.get("result", "")
    rows = []
    for a in BeautifulSoup(html, "html.parser").find_all("a"):
        num = a.get("data-num")
        if not num or int(num) != ep:
            continue
        rows.append({
            "num": int(num),
            "sub": a.get("data-sub") == "1",
            "dub": a.get("data-dub") == "1",
            "ids": a.get("data-ids", ""),
        })
    if not rows:
        raise ExtractError(f"episode {ep} not found")
    return rows


def servers(ids: str) -> list[dict]:
    from .anikoto import _request
    data = _request("/ajax/server/list", params={"servers": ids}, ajax=True, expect_json=True)
    html = data.get("result", "")
    out = []
    soup = BeautifulSoup(html, "html.parser")
    for group in soup.find_all("div", class_="type"):
        kind = (group.get("data-type") or "").lower()
        for li in group.find_all("li"):
            out.append({
                "audio": "dub" if kind == "dub" else "sub",
                "link_id": li.get("data-link-id"),
                "name": li.get_text(strip=True),
            })
    return [s for s in out if s["link_id"]]


def embed_url(link_id: str) -> str:
    from .anikoto import _request
    payload = _request("/ajax/server", params={"get": link_id}, ajax=True, expect_json=True)
    data = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(data, str):
        m = re.search(r'<iframe[^>]+src="([^"]+)"', data)
        data = {"url": m.group(1)} if m else None
    url = data.get("url") if isinstance(data, dict) else None
    if not url:
        raise ExtractError("server url missing")
    return url


def _player_params(js: str):
    try:
        from anikoto.anikoto import player_parameters
        return player_parameters(js)
    except Exception as exc:
        raise ExtractError(f"player params failed: {exc}")


def _decrypt(enc: str, js: str) -> str:
    from anikoto.anikoto import decrypt_source, signed_url
    key, iv, secret, ttl = _player_params(js)
    value = decrypt_source(enc, key, iv)
    if isinstance(value, list):
        value = next((s for s in value if isinstance(s, dict) and s.get("file")), None)
    if isinstance(value, dict):
        value = value.get("file")
    return signed_url(value, secret, ttl)


def manifest(link_id: str) -> dict:
    embed = embed_url(link_id)
    with _client() as c:
        page = c.get(embed, headers={"Referer": _mirror() + "/"})
        if page.status_code >= 400:
            raise ExtractError(f"embed page {page.status_code}")
        html = page.text
        soup = BeautifulSoup(html, "html.parser")
        player = soup.select_one("#megaplay-player[data-id]")
        script = next((s["src"] for s in soup.select("script[src]") if "e1-player" in s["src"]), None)
        if not player:
            m = re.search(r'data-id="(\d+)"', html)
            if not m:
                raise ExtractError("embed layout unsupported")
            pid = m.group(1)
        else:
            pid = player.get("data-id")

        payload = None
        last = None
        for _ in range(3):
            try:
                r = c.get("https://megaplay.buzz/stream/getSourcesNew", params={"id": pid},
                          headers={"Referer": MEGA_REFERER})
                if r.status_code == 200:
                    payload = r.json()
                    break
                last = f"getSourcesNew {r.status_code}"
            except Exception as exc:
                last = exc
            time.sleep(1.5)
        if payload is None:
            raise ExtractError(f"getSourcesNew failed: {last}")
        if "sources" in payload and payload["sources"]:
            url = payload["sources"]["file"]
        elif payload.get("enc"):
            if not script:
                raise ExtractError("player script missing")
            js = c.get(urljoin(embed, script)).text
            url = _decrypt(payload["enc"], js)
        else:
            raise ExtractError("no source in payload")
        subs, tracks = [], []
        seen = set()
        for t in payload.get("tracks") or []:
            label = (t.get("label") or "").strip()
            file = t.get("file") or ""
            if not file or "english" not in label.lower() or file in seen:
                continue
            seen.add(file)
            tracks.append({"url": file, "label": label})
        # Dialogue tracks first, signs/songs last: callers that only take the first
        # URL must still get the full conversation, not the on-screen typesetting.
        tracks.sort(key=lambda t: _track_rank(t["label"]))
        subs = [t["url"] for t in tracks]
    if not url:
        raise ExtractError("empty manifest url")
    return {"url": url, "referer": MEGA_REFERER, "subtitles": subs,
            "subtitle_tracks": tracks}


def resolve(slug: str, ep: int, audio: str,
            skip: str | set[str] | tuple[str, ...] | None = None) -> dict:
    rows = episode_rows(slug, ep)
    candidates = []
    for row in rows:
        if audio == "dub" and not row["dub"]:
            continue
        if audio != "dub" and not row["sub"]:
            continue
        try:
            srv = servers(row["ids"])
        except Exception:
            continue
        for s in srv:
            if s["audio"] == audio:
                candidates.append(s)
    if not candidates:
        raise ExtractError(f"no {audio} server for episode {ep}")

    # Remember the server that worked last time for this episode: it is usually the
    # fastest and least overloaded one, and re-resolving after a restart stays cheap.
    # `skip` lists servers that just failed mid-download, so they go to the back.
    cache_key = f"anikoto:srv:{slug}:{ep}:{audio}"
    preferred = db.cache_get(cache_key, ttl=6 * 3600)
    skip_set = {skip} if isinstance(skip, str) else set(skip or ())
    candidates.sort(key=lambda s: (1 if s["name"] in skip_set else 0,
                                   0 if preferred and s["name"] == preferred else 1))

    last = None
    deadline = time.monotonic() + 120
    for s in candidates:
        if time.monotonic() > deadline:
            break
        try:
            info = manifest(s["link_id"])
            info["server"] = s["name"]
            info["audio"] = audio
            db.cache_set(cache_key, s["name"])
            return info
        except Exception as exc:
            last = exc
            continue
    raise ExtractError(f"all servers failed: {last}")
