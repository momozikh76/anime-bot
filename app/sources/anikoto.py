import json
import re
from urllib.parse import quote

import httpx

from ..config import SITE_HOSTS, UA, PROXY
from .. import db

HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}


class SourceError(Exception):
    pass


def _client(timeout=25):
    kw = {"timeout": timeout, "headers": HEADERS, "follow_redirects": True}
    if PROXY:
        kw["proxy"] = PROXY
    return httpx.Client(**kw)


def _hosts() -> list[str]:
    """Cached working mirror first, then every known mirror as fallback."""
    out = []
    cached = db.cache_get("anikoto:host", ttl=3600)
    if cached:
        out.append(cached)
    for h in SITE_HOSTS:
        if h not in out:
            out.append(h)
    return out


def _request(path: str, params=None, ajax: bool = False, timeout: int = 25,
             expect_json: bool = False):
    """GET a path on whichever mirror answers, promoting the working one to cache."""
    last = None
    for host in _hosts():
        try:
            with _client(timeout) as c:
                headers = {"X-Requested-With": "XMLHttpRequest"} if ajax else None
                r = c.get(f"{host}{path}", params=params, headers=headers)
                if r.status_code >= 500:
                    raise SourceError(f"{host} returned {r.status_code}")
                r.raise_for_status()
                if host != db.cache_get("anikoto:host", ttl=3600):
                    db.cache_set("anikoto:host", host)
                return r.json() if expect_json else r.text
        except Exception as exc:
            last = exc
            continue
    raise SourceError(f"anikoto mirrors unreachable: {last}")


def live_host() -> str:
    cached = db.cache_get("anikoto:host", ttl=3600)
    if cached:
        return cached
    for host in SITE_HOSTS:
        try:
            with _client(10) as c:
                r = c.get(host)
                if r.status_code == 200:
                    db.cache_set("anikoto:host", host)
                    return host
        except Exception:
            continue
    raise SourceError("no anikoto mirror reachable")


def search(query: str, page: int = 1) -> list[dict]:
    html = _request("/filter", params={"keyword": query, "page": page})
    if 'id="list-items"' not in html:
        html = _request("/search", params={"keyword": query})
    out = []
    for block in re.split(r'<div class="item\s*">', html)[1:]:
        slug_m = re.search(r'/watch/([^"/?]+)', block)
        if not slug_m:
            continue
        slug = slug_m.group(1)
        alt = _first(block, r'<img[^>]+alt="([^"]*)"')
        name = _first(block, r'<a class="name[^"]*"[^>]*>(.*?)</a>')
        title = _unescape(name or alt or slug.replace("-", " ").title())
        poster = _first(block, r'<img[^>]+src="([^"]+)"')
        typ = _clean(_first(block, r'<div class="right"[^>]*>\s*([^<]+)'))
        ani_id = _first(block, r'data-tip="(\d+)"')
        sub_n = _first(block, r'class="ep-status sub"[^>]*><span>\s*(\d+)')
        dub_n = _first(block, r'class="ep-status dub"[^>]*><span>\s*(\d+)')
        if not title:
            continue
        out.append({
            "slug": slug, "title": title, "poster": poster, "type": typ,
            "ani_id": ani_id, "sub": bool(sub_n), "dub": bool(dub_n),
        })
        if len(out) >= 24:
            break
    return out


def _first(text, pat):
    m = re.search(pat, text, re.S)
    return m.group(1) if m else ""


def _unescape(s: str) -> str:
    import html as _html
    return _clean(_html.unescape(s or ""))


def _clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def anime_meta(slug: str, ani_id: str = "") -> dict:
    key = f"anikoto:meta:{slug}"
    cached = db.cache_get(key, ttl=21600)
    if cached:
        return json.loads(cached)
    try:
        html = _request(f"/watch/{slug}/ep-1")
    except Exception:
        html = _request(f"/watch/{slug}")
    ani_id = _first(html, r'data-anime-id="(\d+)"') or ani_id
    title = _unescape(_first(html, r'<h1[^>]*>(.*?)</h1>') or slug.replace("-", " ").title())
    poster = _first(html, r'property="og:image"\s+content="([^"]+)"')
    desc = _unescape(_first(html, r'name="description"\s+content="([^"]+)"'))
    if not ani_id:
        raise SourceError("anime id not found")
    meta = {"slug": slug, "ani_id": ani_id, "title": title, "poster": poster, "desc": desc,
            "host": db.cache_get("anikoto:host", ttl=3600) or ""}
    db.cache_set(key, json.dumps(meta))
    return meta


def episodes(ani_id: str) -> list[dict]:
    key = f"anikoto:eps:{ani_id}"
    cached = db.cache_get(key, ttl=1800)
    if cached:
        return json.loads(cached)
    data = _request(f"/ajax/episode/list/{ani_id}", ajax=True, expect_json=True)
    html = data.get("result") or ""
    eps = []
    for tag in re.findall(r"<a[^>]*>", html):
        num = re.search(r'data-num="(\d+)"', tag)
        if not num:
            continue
        eps.append({
            "num": int(num.group(1)),
            "sub": bool(re.search(r'data-sub="1"', tag)),
            "dub": bool(re.search(r'data-dub="1"', tag)),
        })
    seen = {}
    for e in eps:
        seen.setdefault(e["num"], {"num": e["num"], "sub": False, "dub": False})
        seen[e["num"]]["sub"] |= e["sub"]
        seen[e["num"]]["dub"] |= e["dub"]
    out = [seen[k] for k in sorted(seen)]
    db.cache_set(key, json.dumps(out))
    return out


def episode_url(slug: str, num: int) -> str:
    return f"{live_host()}/watch/{slug}/ep-{num}"
