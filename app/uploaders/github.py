import os
from pathlib import Path

import requests

from ..config import GITHUB_TOKEN, GITHUB_REPO

API = "https://api.github.com"


class GithubError(Exception):
    pass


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


def upload(path: str, tag: str, asset_name: str = None, repo: str = None) -> dict:
    full = repo or ensure_repo()
    asset_name = asset_name or Path(path).name
    tag = tag.replace(" ", "-")[:80]

    rel = requests.get(f"{API}/repos/{full}/releases/tags/{tag}", headers=_headers(), timeout=30)
    if rel.status_code == 404:
        rel = requests.post(f"{API}/repos/{full}/releases", headers=_headers(), timeout=60,
                            json={"tag_name": tag, "name": tag, "draft": False, "prerelease": False})
        if rel.status_code not in (200, 201):
            raise GithubError(f"release create failed: {rel.status_code} {rel.text[:200]}")
    rel = rel.json()

    upload_url = rel["upload_url"].split("{")[0]
    size = Path(path).stat().st_size
    with open(path, "rb") as fh:
        r = requests.post(
            f"{upload_url}?name={requests.utils.quote(asset_name)}",
            headers={**_headers(), "Content-Type": "application/octet-stream",
                     "Content-Length": str(size)},
            data=fh, timeout=60 * 60,
        )
    if r.status_code not in (200, 201):
        raise GithubError(f"asset upload failed: {r.status_code} {r.text[:200]}")
    data = r.json()
    return {
        "link": data["browser_download_url"],
        "page": rel["html_url"],
        "size": data.get("size", size),
    }
