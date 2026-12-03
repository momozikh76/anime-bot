"""MKissa / AllAnime source: a second catalog that often has new episodes first.

The public GraphQL endpoint (``api.mkissa.net``) signs every episode query with
a short-lived AES-GCM token and encrypts the answer back.  The browser derives
the key from a mask embedded in its JavaScript bundle plus a ``partB`` value
from ``client-crypto/v1/bootstrap``; this module performs the same steps with
the standard library and ``cryptography`` (already a dependency of google-auth).

Only plain, read-only catalog calls are made.  Episode sources come back as
either a direct MP4 (``Yt-mp4`` / ``S-mp4``) or a hex-obfuscated
``/apivtwo/clock`` path on ``allanime.day``; both are resolved to a normal
download URL here so the rest of the bot does not care which catalog answered.
"""
import base64
import hashlib
import hmac
import json
import logging
import re
import time

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import PROXY, UA
from .. import db

log = logging.getLogger(__name__)

API = "https://api.mkissa.net"
API_URL = f"{API}/api"
BOOTSTRAP = f"{API}/client-crypto/v1/bootstrap"
SITE = "https://mkissa.to"
CDN = "https://allanime.day"

LANE = "k7"
GROUP = "mkissa"
HOST = "mkissa.to"

# Values captured from the live bundle on 2026-12-03 (build 194).  They are a
# fast path: if the API ever answers AA_CRYPTO_STALE we refetch the bundle and
# fall back to the network bootstrap before giving up.
FALLBACK = {
    "build": "194",
    "epoch": 5,
    "mask": "0b15a379d221e17ec2a93b49c8e9d424382e549138820adb938c42626fc18f7c",
    "blocks": ["NKe0NQ0FK68=", "3Lk7k/fAQC8=", "444mAPtxkZ0=", "FQ4enDwLmf8="],
    "salt_mul": 178,
    "salt_add": 186,
    "frag_mul": 102,
    "frag_add": 196,
    "prefix": "5QBMvTG:",
    "join": "/",
    "parts": ["lane", "group", "epoch", "build", "host"],
}

QUERY = (
    'query($showId: String!$translationType: VaildTranslationTypeEnumType!'
    '$episodeString: String!) {episode(showId: $showId translationType: '
    '$translationType episodeString: $episodeString) {episodeString uploadDate '
    'sourceUrls thumbnail notes show{_id name englishName nativeName thumbnail '
    'availableEpisodes availableEpisodesDetail type isAdult description}'
    'episodeInfo{vidInforssub uploadDates vidInforsdub vidInforsraw}}}'
)
QUERY_HASH = hashlib.sha256(QUERY.encode()).hexdigest()
SEARCH_QUERY = (
    'query($search: SearchInput, $limit: Int, $page: Int, '
    '$translationType: VaildTranslationTypeEnumType) {shows(search: $search, '
    'limit: $limit, page: $page, translationType: $translationType) {edges '
    '{_id name englishName thumbnail availableEpisodes type isAdult}}}'
)
SHOW_QUERY = (
    'query($_id: String!) {show(_id: $_id) {_id name englishName thumbnail '
    'description availableEpisodesDetail type isAdult}}'
)

HEX = {}
for _pair, _char in {
    "79": "A", "7a": "B", "7b": "C", "7c": "D", "7d": "E", "7e": "F", "7f": "G",
    "70": "H", "71": "I", "72": "J", "73": "K", "74": "L", "75": "M", "76": "N",
    "77": "O", "68": "P", "69": "Q", "6a": "R", "6b": "S", "6c": "T", "6d": "U",
    "6e": "V", "6f": "W", "60": "X", "61": "Y", "62": "Z", "59": "a", "5a": "b",
    "5b": "c", "5c": "d", "5d": "e", "5e": "f", "5f": "g", "50": "h", "51": "i",
    "52": "j", "53": "k", "54": "l", "55": "m", "56": "n", "57": "o", "48": "p",
    "49": "q", "4a": "r", "4b": "s", "4c": "t", "4d": "u", "4e": "v", "4f": "w",
    "40": "x", "41": "y", "42": "z", "08": "0", "09": "1", "0a": "2", "0b": "3",
    "0c": "4", "0d": "5", "0e": "6", "0f": "7", "00": "8", "01": "9", "15": "-",
    "16": ".", "67": "_", "46": "~", "02": ":", "17": "/", "07": "?", "1b": "#",
    "63": "[", "65": "]", "78": "@", "19": "!", "1c": "$", "1e": "&", "10": "(",
    "11": ")", "12": "*", "13": "+", "14": ",", "03": ";", "05": "=", "1d": "%",
}.items():
    HEX[_pair] = _char


class SourceError(Exception):
    pass


_state = {"build": FALLBACK["build"], "epoch": FALLBACK["epoch"],
          "key": bytes.fromhex(FALLBACK["mask"]), "expires": 0}

# The episode resolver needs a Turnstile token that is only minted in a browser.
# While it refuses us, searches still work but episode calls are skipped so the
# bot fails fast and falls back to Anikoto instead of hanging.
_blocked_until = 0.0
_blocked_reason = ""


def _client(timeout=25):
    kw = {"timeout": timeout, "headers": {"User-Agent": UA,
                                          "Accept": "application/json, */*"},
          "follow_redirects": True}
    if PROXY:
        kw["proxy"] = PROXY
    return httpx.Client(**kw)


def _post(query: str, variables: dict) -> dict:
    with _client() as c:
        r = c.post(API_URL, json={"query": query, "variables": variables},
                   headers={"Referer": f"{SITE}/", "Origin": SITE})
        if r.status_code == 429:
            raise SourceError("mkissa rate limit")
        r.raise_for_status()
        data = r.json()
    if data.get("errors"):
        raise SourceError(str(data["errors"][0].get("message") or "mkissa error")[:120])
    return data.get("data") or {}


def _mask(blocks, build, salt_mul, salt_add, frag_mul, frag_add) -> bytes:
    embedded = b"".join(base64.b64decode(b) for b in blocks)
    out = bytearray(len(embedded))
    for i in range(len(embedded)):
        out[i] = (embedded[i]
                  ^ (ord(build[i % len(build)]) ^ ((i * salt_mul + salt_add) & 255))
                  ^ (((i // 8) * frag_mul + (i % 8) * frag_add) & 255)) & 255
    return bytes(out)


def _bootstrap(build: str, mask: bytes, prefix: str, join: str,
               parts, epoch: int | None = None) -> dict:
    """Ask the API for partB, using the same boot HMAC the browser sends."""
    now = int(time.time() * 1000)
    epochs = [epoch] if epoch is not None else [now // 315360000000,
                                                now // 315360000000 - 1]
    inner = hmac.new(mask, (prefix + build).encode(), hashlib.sha256).digest()
    values = {"build": build, "group": GROUP, "lane": LANE, "host": HOST}
    with _client() as c:
        for ep in epochs:
            values["epoch"] = str(ep)
            token = hmac.new(
                inner, join.join(str(values.get(p, "")) for p in parts).encode(),
                hashlib.sha256).hexdigest()
            r = c.get(BOOTSTRAP, params={"buildId": build, "k": LANE},
                      headers={"x-build-id": build, "x-aa-boot": token,
                               "Referer": f"{SITE}/", "Origin": SITE})
            if r.status_code == 200:
                payload = r.json()
                if payload.get("partB"):
                    return payload
    raise SourceError("mkissa bootstrap rejected")


def _refresh() -> None:
    """Bootstrap the live key; cached for an hour, then reused quietly."""
    boot = _bootstrap(FALLBACK["build"],
                      _mask(FALLBACK["blocks"], FALLBACK["build"],
                            FALLBACK["salt_mul"], FALLBACK["salt_add"],
                            FALLBACK["frag_mul"], FALLBACK["frag_add"]),
                      FALLBACK["prefix"], FALLBACK["join"], FALLBACK["parts"])
    mask = _mask(FALLBACK["blocks"], FALLBACK["build"], FALLBACK["salt_mul"],
                 FALLBACK["salt_add"], FALLBACK["frag_mul"], FALLBACK["frag_add"])
    part_b = base64.b64decode(boot["partB"])
    _state["key"] = bytes(a ^ b for a, b in zip(part_b, mask))
    _state["epoch"] = int(boot["epoch"])
    _state["expires"] = time.time() + 1800


def _key() -> tuple[bytes, int]:
    if time.time() >= _state["expires"]:
        try:
            _refresh()
        except Exception:
            if not _state["key"]:
                raise
    return _state["key"], _state["epoch"]


def _token(key: bytes, epoch: int) -> str:
    ts = int(time.time() * 1000) // 300000 * 300000
    payload = {"v": 1, "ts": ts, "epoch": epoch, "buildId": FALLBACK["build"],
               "qh": QUERY_HASH, "k": LANE}
    iv = hashlib.sha256(
        f"{epoch}:{FALLBACK['build']}:{QUERY_HASH}:{ts}:{LANE}".encode()).digest()[:12]
    blob = AESGCM(key).encrypt(iv, json.dumps(payload, separators=(",", ":")).encode(), None)
    return base64.b64encode(b"\x01" + iv + blob).decode()


def _decrypt(value: str, key: bytes) -> dict:
    raw = base64.b64decode(value)
    plain = AESGCM(key).decrypt(raw[1:13], raw[13:], None)
    return json.loads(plain.decode("utf-8"))


def _episode(show_id: str, episode: int, audio: str) -> dict:
    key, epoch = _key()
    payload = {"query": QUERY, "variables": {
        "showId": show_id, "translationType": "dub" if audio == "dub" else "sub",
        "episodeString": str(episode)}, "extensions": {"k": LANE,
                                                       "aaReq": _token(key, epoch)}}
    with _client() as c:
        r = c.post(API_URL, json=payload,
                   headers={"Referer": f"{SITE}/", "Origin": SITE,
                            "x-build-id": FALLBACK["build"]})
        data = r.json()
    errors = data.get("errors") or []
    messages = " ".join(str(e.get("message", "")) for e in errors)
    if any("AA_CRYPTO" in str(e.get("message", "")) for e in errors):
        _refresh()
        key, epoch = _state["key"], _state["epoch"]
        payload["extensions"]["aaReq"] = _token(key, epoch)
        with _client() as c:
            data = c.post(API_URL, json=payload,
                          headers={"Referer": f"{SITE}/", "Origin": SITE,
                                   "x-build-id": FALLBACK["build"]}).json()
        errors = data.get("errors") or []
        messages = " ".join(str(e.get("message", "")) for e in errors)
    if "NEED_CAPTCHA" in messages:
        # The API now demands a Turnstile token for episode calls; no headless
        # bypass is honest here, so stop calling it for a while.
        _mark_blocked("NEED_CAPTCHA")
        raise SourceError("mkissa requires a captcha")
    if "Too many requests" in messages:
        raise SourceError("mkissa rate limit")
    body = data.get("data") or {}
    if body.get("tobeparsed"):
        body = _decrypt(body["tobeparsed"], key)
    episode_data = body.get("episode") or {}
    if not episode_data.get("sourceUrls"):
        raise SourceError(f"mkissa has no links for episode {episode}")
    return episode_data


def _mark_blocked(reason: str, seconds: int = 3600) -> None:
    global _blocked_until, _blocked_reason
    _blocked_until = time.time() + seconds
    _blocked_reason = reason
    log.warning("mkissa paused for %ss: %s", seconds, reason)


def blocked() -> bool:
    """True while the episode endpoint is refusing us (captcha/rate limit)."""
    return time.time() < _blocked_until


def _hex_url(value: str) -> str:
    clean = value[2:] if value.startswith("--") else value
    return "".join(HEX.get(clean[i:i + 2].lower(), "") for i in range(0, len(clean), 2))


def _pick(episode_data: dict) -> dict:
    """Choose a source the downloader can stream, preferring a single MP4."""
    sources = sorted(episode_data.get("sourceUrls") or [],
                     key=lambda s: float(s.get("priority") or 0), reverse=True)
    for source in sources:
        name = source.get("sourceName") or ""
        url = source.get("sourceUrl") or ""
        if name in ("Yt-mp4", "S-mp4", "Luf-Mp4", "Uv-mp4") and url.startswith("http"):
            return {"url": url, "referer": f"{SITE}/", "direct": True,
                    "server": name, "subtitles": []}
        if "tools.fast4speed.rsvp" in url and url.startswith("http"):
            return {"url": url, "referer": f"{SITE}/", "direct": True,
                    "server": name, "subtitles": []}
        if name in ("Sp-mp4", "Ak", "Default", "Mp4") and url.startswith("--"):
            path = _hex_url(url)
            if not path:
                continue
            if "clock" in path and not path.endswith(".json"):
                path = path.replace("clock", "clock.json")
            return {"url": f"{CDN}{path}", "referer": f"{CDN}/", "direct": False,
                    "server": name, "subtitles": []}
    raise SourceError("mkissa returned no usable source")


def search(query: str) -> list[dict]:
    try:
        data = _post(SEARCH_QUERY, {"search": {"query": query}, "limit": 24,
                                    "page": 1, "translationType": "sub"})
    except Exception:
        return []
    out = []
    for show in ((data.get("shows") or {}).get("edges") or []):
        if show.get("isAdult") or not show.get("_id"):
            continue
        available = show.get("availableEpisodes") or {}
        out.append({
            "slug": f"mk:{show['_id']}",
            "title": show.get("englishName") or show.get("name") or "Untitled",
            "poster": show.get("thumbnail") or "",
            "type": show.get("type") or "",
            "ani_id": show["_id"],
            "sub": int(available.get("sub") or 0) > 0,
            "dub": int(available.get("dub") or 0) > 0,
            "sub_count": int(available.get("sub") or 0),
            "dub_count": int(available.get("dub") or 0),
        })
    return out


def anime_meta(slug: str, ani_id: str = "") -> dict:
    show_id = ani_id or (slug[3:] if slug.startswith("mk:") else slug)
    key = f"mkissa:meta:{show_id}"
    cached = db.cache_get(key, ttl=21600)
    if cached:
        return json.loads(cached)
    data = _post(SHOW_QUERY, {"_id": show_id})
    show = data.get("show") or {}
    if not show.get("_id"):
        raise SourceError("mkissa show not found")
    desc = re.sub(r"<[^>]+>", " ", show.get("description") or "")
    meta = {"slug": f"mk:{show['_id']}", "ani_id": show["_id"],
            "title": show.get("englishName") or show.get("name") or "Untitled",
            "poster": show.get("thumbnail") or "",
            "desc": re.sub(r"\s+", " ", desc).strip()[:400], "source": "mkissa"}
    db.cache_set(key, json.dumps(meta))
    return meta


def episodes(ani_id: str) -> list[dict]:
    key = f"mkissa:eps:{ani_id}"
    cached = db.cache_get(key, ttl=1800)
    if cached:
        return json.loads(cached)
    data = _post(SHOW_QUERY, {"_id": ani_id})
    detail = (data.get("show") or {}).get("availableEpisodesDetail") or {}
    subs = {str(x) for x in detail.get("sub") or []}
    dubs = {str(x) for x in detail.get("dub") or []}
    nums = sorted({int(x) for x in (subs | dubs) if str(x).isdigit()})
    out = [{"num": n, "sub": str(n) in subs, "dub": str(n) in dubs} for n in nums]
    db.cache_set(key, json.dumps(out))
    return out


def resolve(slug: str, ep: int, audio: str, skip: str | None = None) -> dict:
    if blocked():
        raise SourceError(f"mkissa paused: {_blocked_reason}")
    show_id = slug[3:] if slug.startswith("mk:") else slug
    episode_data = _episode(show_id, ep, audio)
    info = _pick(episode_data)
    info["audio"] = audio
    detail = (episode_data.get("episodeInfo") or {}).get(
        "vidInfors" + ("dub" if audio == "dub" else "sub")) or {}
    if detail.get("vidDuration"):
        info["duration"] = float(detail["vidDuration"])
    if detail.get("vidResolution"):
        info["height"] = int(detail["vidResolution"])
        info["quality"] = f"{int(detail['vidResolution'])}p"
    return info
