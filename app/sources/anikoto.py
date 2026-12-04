import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    """Cached working mirror first, then every other known mirror."""
    out = []
    cached = db.cache_get("anikoto:host", ttl=3600)
    if cached and not db.cache_get(f"anikoto:dead:{cached}", ttl=3600):
        out.append(cached)
    for h in SITE_HOSTS:
        if h in out or db.cache_get(f"anikoto:dead:{h}", ttl=3600):
            continue
        out.append(h)
    if not out:
        out = list(SITE_HOSTS)
    return out


# Some retired mirrors answer 200 with a parked/redirect page instead of the site.
# Returning that HTML would look like "search found nothing", so treat it as dead.
_DEAD_MARKERS = ("this domain is for sale", "domain for sale",
                 "just a moment", "enable javascript and cookies")
_SITE_MARKERS = ("anikoto", "aniwatch", "anikotoapi")


def looks_like_site(html: str) -> bool:
    low = (html or "").lower()
    if not low:
        return False
    if any(m in low for m in _DEAD_MARKERS):
        return False
    return any(m in low for m in _SITE_MARKERS)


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
                if not expect_json and not looks_like_site(r.text):
                    db.cache_set(f"anikoto:dead:{host}", "1")
                    raise SourceError(f"{host} is not serving the site")
                data = r.json() if expect_json else r.text
                if db.cache_get("anikoto:host", ttl=3600) != host:
                    db.cache_set("anikoto:host", host)
                return data
        except Exception as exc:
            last = exc
            continue
    raise SourceError(f"anikoto mirrors unreachable: {last}")


def live_host() -> str:
    cached = db.cache_get("anikoto:host", ttl=3600)
    if cached and not db.cache_get(f"anikoto:dead:{cached}", ttl=3600):
        return cached
    for host in SITE_HOSTS:
        if db.cache_get(f"anikoto:dead:{host}", ttl=3600):
            continue
        try:
            with _client(10) as c:
                r = c.get(host)
                if r.status_code == 200 and looks_like_site(r.text):
                    db.cache_set("anikoto:host", host)
                    return host
                db.cache_set(f"anikoto:dead:{host}", "1")
        except Exception:
            continue
    raise SourceError("no anikoto mirror reachable")


def _search_page(host: str, query: str, page: int = 1) -> str:
    """Search one mirror. A challenge page answers 200 but has no result cards.

    Both candidate paths are asked at the same time: a slow or dead mirror used
    to cost two separate 20-second timeouts before the next mirror was tried,
    which is most of the delay between tapping two buttons in the chat.
    """
    paths = [(f"{host}/filter", {"keyword": query, "page": page}),
             (f"{host}/search", {"keyword": query})]
    best = ""
    with httpx.Client(timeout=8, headers=HEADERS, follow_redirects=True,
                      limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                      **({"proxy": PROXY} if PROXY else {})) as c:
        def ask(path):
            r = c.get(path[0], params=path[1])
            return r

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(ask, p) for p in paths]
            for fut in futures:
                try:
                    r = fut.result()
                except Exception:
                    continue
                if r.status_code < 400:
                    if 'id="list-items"' in r.text:
                        return r.text
                    if not best:
                        best = r.text
    return best


def search(query: str, page: int = 1) -> list[dict]:
    """Return result cards from the first mirror that really answers with results.

    Some mirrors sit behind a bot wall: they reply 200 with a challenge page that
    still mentions the site name, so "first page that looks like the site" is not
    enough. Only a page containing result cards counts as a working search.

    Mirrors are asked in parallel, cached-first, and the first real result set
    wins. Serially walking three mirrors was the reason a search took a third of
    a minute whenever one mirror was slow.
    """
    hosts = _hosts()
    if not hosts:
        return []
    if len(hosts) == 1:
        return _search_one(hosts[0], query, page)[1]

    results: dict[int, tuple[str, list[dict]]] = {}
    pool = ThreadPoolExecutor(max_workers=min(3, len(hosts)))
    futures = {pool.submit(_search_one, h, query, page): i
               for i, h in enumerate(hosts)}
    try:
        for fut in as_completed(futures, timeout=25):
            i = futures[fut]
            try:
                host, out = fut.result()
            except Exception:
                continue
            results[i] = (host, out)
            if out:
                break
    except Exception:
        pass
    finally:
        # Do not block on a mirror that is still hanging after we have an answer.
        pool.shutdown(wait=False, cancel_futures=True)

    for i in sorted(results):
        host, out = results[i]
        if out:
            if db.cache_get("anikoto:host", ttl=3600) != host:
                db.cache_set("anikoto:host", host)
            return out
    return []


def _search_one(host: str, query: str, page: int = 1) -> tuple[str, list[dict]]:
    try:
        html = _search_page(host, query, page)
        if not looks_like_site(html):
            db.cache_set(f"anikoto:dead:{host}", "1")
            return host, []
        return host, _parse_results(html, exclude=query)
    except Exception:
        db.cache_set(f"anikoto:dead:{host}", "1")
        return host, []


def _parse_results(html: str, exclude: str = "") -> list[dict]:
    """Parse result cards; keep exact title hits even if the site ranks them low."""
    blocks = re.split(r'<div class="item\s*">', html)[1:]
    parsed = []
    want = _title_key(exclude)
    for block in blocks:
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
        parsed.append({
            "slug": slug, "title": title, "poster": poster, "type": typ,
            "ani_id": ani_id, "sub": bool(sub_n), "dub": bool(dub_n),
        })
        if len(parsed) >= 40:
            break
    if want:
        # Put exact and prefix matches on top; the rest keep the site order.
        def rank(item):
            got = _title_key(item["title"])
            if got == want:
                return 0
            if got.startswith(want):
                return 1
            if want in got:
                return 2
            return 3
        parsed.sort(key=rank)
    return parsed[:24]


def _title_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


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
