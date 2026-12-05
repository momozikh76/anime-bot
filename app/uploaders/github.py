import time
from pathlib import Path
from urllib.parse import quote

import requests

from ..config import GITHUB_TOKEN, GITHUB_REPO, PUBLIC_URL

API = "https://api.github.com"


class GithubError(Exception):
    pass


class _ProgressFile:
    """File wrapper so requests reports upload progress for big assets."""

    def __init__(self, fh, total: int, progress):
        self._fh = fh
        self._total = total
        self._sent = 0
        self._progress = progress
        self._last = -10

    def read(self, size: int = -1):
        data = self._fh.read(size)
        self._sent += len(data)
        if self._progress and self._total:
            pct = int(self._sent * 100 / self._total)
            if pct >= self._last + 5 or pct >= 100:
                self._last = pct
                try:
                    self._progress(pct)
                except Exception:
                    pass
        return data

    def __len__(self):
        return self._total


def _headers():
    if not GITHUB_TOKEN:
        raise GithubError("GITHUB_TOKEN not configured")
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _whoami() -> str:
    r = requests.get(f"{API}/user", headers=_headers(), timeout=30)
    r.raise_for_status()
    return r.json()["login"]


def ensure_repo(name: str = None, private: bool = False) -> str:
    name = name or GITHUB_REPO
    owner = _whoami()
    full = f"{owner}/{name}"
    r = requests.get(f"{API}/repos/{full}", headers=_headers(), timeout=30)
    if r.status_code == 200:
        return full
    r = requests.post(f"{API}/user/repos", headers=_headers(), timeout=30,
                      json={"name": name, "private": private, "auto_init": True,
                            "description": "Anime archive mirror"})
    if r.status_code not in (200, 201):
        raise GithubError(f"repo create failed: {r.status_code} {r.text[:200]}")
    return r.json()["full_name"]


def _release(full: str, tag: str) -> dict:
    r = requests.get(f"{API}/repos/{full}/releases/tags/{tag}",
                     headers=_headers(), timeout=30)
    if r.status_code == 404:
        r = requests.post(f"{API}/repos/{full}/releases", headers=_headers(), timeout=60,
                          json={"tag_name": tag, "name": tag,
                                "draft": False, "prerelease": False})
        if r.status_code not in (200, 201):
            raise GithubError(f"release create failed: {r.status_code} {r.text[:200]}")
    elif r.status_code != 200:
        raise GithubError(f"release lookup failed: {r.status_code} {r.text[:200]}")
    return r.json()


def _assets(full: str, release_id: int) -> list[dict]:
    r = requests.get(f"{API}/repos/{full}/releases/{release_id}/assets",
                     headers=_headers(), timeout=30)
    if r.status_code != 200:
        return []
    return r.json()


def _delete_asset(full: str, asset_id: int) -> None:
    try:
        requests.delete(f"{API}/repos/{full}/releases/assets/{asset_id}",
                        headers=_headers(), timeout=30)
    except Exception:
        pass


def _clear_name(full: str, release_id: int, name: str, wait: float = 25.0) -> bool:
    """Delete every asset with this name and wait until GitHub really drops it.

    GitHub answers 422 already_exists while a deleted asset is still settling,
    so firing the upload immediately after the DELETE makes a retry fail forever.
    """
    deadline = time.time() + wait
    while True:
        left = [a for a in _assets(full, release_id) if a.get("name") == name]
        if not left:
            return True
        for asset in left:
            _delete_asset(full, asset["id"])
        if time.time() > deadline:
            return False
        time.sleep(2)


def _proxy_link(full: str, asset_id: int, filename: str) -> str:
    """A link that downloads the asset with the exact name the user asked for.

    GitHub rewrites spaces in release asset names to dots and always sends that
    dotted name in Content-Disposition. Our own /d/ endpoint streams the same
    bytes but sets the pretty name, so one link still delivers one complete file.
    """
    if not (PUBLIC_URL and asset_id and filename):
        return ""
    return f"{PUBLIC_URL}/d/{full}/{asset_id}/{quote(filename, safe='')}"


def _set_label(full: str, asset_id: int, label: str) -> None:
    """The asset name cannot contain spaces, but the release label can."""
    if not label:
        return
    try:
        requests.patch(f"{API}/repos/{full}/releases/assets/{asset_id}",
                       headers=_headers(), json={"label": label}, timeout=30)
    except Exception:
        pass


def _result(full: str, rel: dict, asset: dict, size: int, filename: str) -> dict:
    asset_id = int(asset.get("id") or 0)
    return {
        "link": asset.get("browser_download_url"),
        "proxy_link": _proxy_link(full, asset_id, filename),
        "page": rel.get("html_url"),
        "size": int(asset.get("size") or size),
        "asset_id": asset_id,
        "repo": full,
        "name": asset.get("name") or "",
        "label": asset.get("label") or "",
    }


def upload(path: str, tag: str, asset_name: str = None, repo: str = None,
           progress=None, label: str = None, _unique: bool = False) -> dict:
    """Upload one file to a GitHub release, tolerating a half-finished retry.

    A previous attempt can leave an empty or partial asset behind; GitHub then
    answers 422 already_exists forever. We look the asset up, reuse it when the
    size is right and replace it otherwise.

    GitHub turns spaces in ``asset_name`` into dots. ``label`` keeps the pretty
    name on the release page and the returned ``proxy_link`` downloads it with
    spaces intact.
    """
    full = repo or ensure_repo()
    asset_name = asset_name or Path(path).name
    # GitHub rewrites spaces to dots in asset names ("Name S01E01.mp4" becomes
    # "Name.S01E01.mp4"). Use that same form for lookup and upload, otherwise a
    # retry never finds its own asset and GitHub answers 422 already_exists
    # forever. ``label`` still carries the pretty, space-preserving name.
    asset_name = asset_name.replace(" ", ".")
    label = label or asset_name
    tag = tag.replace(" ", "-")[:80]
    size = Path(path).stat().st_size

    rel = _release(full, tag)
    existing = [a for a in _assets(full, rel["id"]) if a.get("name") == asset_name]
    for asset in existing:
        if int(asset.get("size") or 0) == size and asset.get("state") == "uploaded":
            _set_label(full, asset["id"], label)
            return _result(full, rel, asset, size, label)
    if existing:
        _clear_name(full, rel["id"], asset_name)

    last = None
    for attempt in range(1, 4):
        rel = _release(full, tag)
        upload_url = rel["upload_url"].split("{")[0]
        with open(path, "rb") as fh:
            body = _ProgressFile(fh, size, progress)
            try:
                r = requests.post(
                    f"{upload_url}?name={requests.utils.quote(asset_name)}",
                    headers={**_headers(), "Content-Type": "application/octet-stream",
                             "Content-Length": str(size)},
                    data=body, timeout=(30, 60 * 30),
                )
            except Exception as exc:
                last = exc
                r = None
        if r is not None and r.status_code in (200, 201):
            data = r.json()
            _set_label(full, data["id"], label)
            data["label"] = label
            return _result(full, rel, data, size, label)
        if r is not None and r.status_code in (422, 409):
            # Our own interrupted attempt is in the way: clear it, wait for
            # GitHub to finish the delete, then go again.
            _clear_name(full, rel["id"], asset_name)
            last = GithubError(f"asset upload failed: {r.status_code} {r.text[:160]}")
        elif r is not None:
            last = GithubError(f"asset upload failed: {r.status_code} {r.text[:160]}")
        else:
            last = GithubError(f"asset upload failed: {last}")
        time.sleep(4 * attempt)
    if not _unique:
        # A name can stay reserved even after the delete settles. Deliver under
        # a unique asset name instead of losing the whole upload; the label
        # still shows the pretty episode name on the release page.
        unique = f"{Path(asset_name).stem}-{int(time.time())}{Path(asset_name).suffix}"
        return upload(path, tag, unique, repo, progress, label, _unique=True)
    raise last if isinstance(last, Exception) else GithubError(str(last))


def prune(full: str = None, keep: int = None, max_bytes: int = None) -> int:
    """Delete the oldest archive releases so the repo never grows without bound.

    GitHub keeps every release asset forever, so an always-on archive would fill
    up. The newest ``keep`` releases are kept, plus a total-size cap
    (``GITHUB_ARCHIVE_GB``) because a handful of 720p episodes can outweigh a
    large count. The /d/ link of a pruned episode stops working, which is the
    documented retention behaviour. At least the newest release is always kept.
    """
    from ..config import GITHUB_KEEP_RELEASES, GITHUB_ARCHIVE_GB
    keep = GITHUB_KEEP_RELEASES if keep is None else keep
    if max_bytes is None:
        max_bytes = int(GITHUB_ARCHIVE_GB * 1073741824) if GITHUB_ARCHIVE_GB > 0 else 0
    if keep <= 0 and max_bytes <= 0:
        return 0
    full = full or ensure_repo()
    removed = 0
    try:
        rels: list[dict] = []
        for page in range(1, 6):
            r = requests.get(f"{API}/repos/{full}/releases", headers=_headers(),
                             params={"per_page": 100, "page": page}, timeout=45)
            if r.status_code != 200:
                break
            data = r.json()
            if not data:
                break
            rels.extend(data)
            if len(data) < 100:
                break
        kept_bytes = 0
        for index, rel in enumerate(rels):  # the API returns newest first
            size = sum(int(a.get("size") or 0) for a in rel.get("assets") or [])
            over_count = keep > 0 and index >= keep
            over_size = max_bytes > 0 and index > 0 and (kept_bytes + size) > max_bytes
            if over_count or over_size:
                try:
                    requests.delete(f"{API}/repos/{full}/releases/{rel['id']}",
                                    headers=_headers(), timeout=60)
                    removed += 1
                except Exception:
                    pass
            else:
                kept_bytes += size
    except Exception:
        pass
    return removed
