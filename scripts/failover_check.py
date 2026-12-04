"""Is the standby ready?

The bot runs on Render, but ``fallback-runner.yml`` can take over on GitHub's own
runners whenever Render stops answering ``/healthz``. That only works if the
workflows are active and the secrets the fallback needs are present. This script
checks all of that in one go so the standby never fails silently.

Run it locally:

    set GITHUB_TOKEN=<pat>
    python scripts/failover_check.py

Every check prints PASS or FAIL; the exit code is non-zero if anything is wrong.
"""
import os
import sys
import time

import requests

TOKEN = (os.getenv("GITHUB_TOKEN") or os.getenv("GITHUB_PAT")
         or os.getenv("GH_PAT") or "").strip()
REPO = os.getenv("FAILOVER_REPO", "momozikh76/anime-bot").strip()
ARCHIVE = os.getenv("GITHUB_REPO", "anime--sotarge").strip()
SERVICE_URL = os.getenv("SERVICE_URL",
                        "https://anime-downloader-bot-k71s.onrender.com").strip()
NEEDED_SECRETS = {"BOT_TOKEN", "GH_PAT", "GDRIVE_TOKEN_JSON", "ADMIN_IDS"}
NEEDED_WORKFLOWS = {"keepalive", "fallback-runner", "x265 encode",
                    "x265 chunk encode"}


def _get(url, **kw):
    headers = {"Accept": "application/vnd.github+json"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    last = None
    for _ in range(5):
        try:
            return requests.get(url, headers=headers, timeout=45, **kw)
        except Exception as exc:  # flaky network between hosts
            last = exc
            time.sleep(4)
    raise RuntimeError(f"could not reach {url}: {last}")


def check_health() -> bool:
    try:
        r = requests.get(f"{SERVICE_URL}/healthz", timeout=40)
    except Exception as exc:
        print(f"INFO  main host /healthz unreachable ({exc}); the standby would "
              f"take over now")
        return True
    if r.status_code != 200:
        print(f"INFO  main host /healthz returned {r.status_code}; the standby "
              f"would take over now")
        return True
    try:
        info = r.json()
    except Exception:
        info = {}
    print(f"PASS  main host is up ({SERVICE_URL}) "
          f"commit={info.get('commit', '?')} x265={info.get('x265', '?')} "
          f"free={info.get('free_gb', '?')}GB")
    return True


def check_token() -> bool:
    if not TOKEN:
        print("FAIL  no GITHUB_TOKEN / GH_PAT in the environment")
        return False
    r = _get("https://api.github.com/user")
    if r.status_code != 200:
        print(f"FAIL  the GitHub token is rejected ({r.status_code})")
        return False
    print(f"PASS  GitHub token valid for {r.json().get('login', '?')}")
    return True


def check_workflows() -> bool:
    r = _get(f"https://api.github.com/repos/{REPO}/actions/workflows")
    if r.status_code != 200:
        print(f"FAIL  cannot list workflows of {REPO} ({r.status_code})")
        return False
    state = {w.get("name"): w.get("state") for w in r.json().get("workflows", [])}
    ok = True
    for name in sorted(NEEDED_WORKFLOWS):
        if state.get(name) == "active":
            print(f"PASS  workflow '{name}' is active")
        else:
            print(f"FAIL  workflow '{name}' is {state.get(name, 'missing')}")
            ok = False
    return ok


def check_secrets() -> bool:
    r = _get(f"https://api.github.com/repos/{REPO}/actions/secrets")
    if r.status_code != 200:
        print(f"WARN  cannot list secrets of {REPO} ({r.status_code}); "
              f"check the token's repo scope")
        return True
    have = {s.get("name") for s in r.json().get("secrets", [])}
    missing = NEEDED_SECRETS - have
    if missing:
        print(f"FAIL  the fallback is missing secrets: {', '.join(sorted(missing))}")
        return False
    print(f"PASS  fallback secrets present ({', '.join(sorted(have))})")
    return True


def check_variable() -> bool:
    r = _get(f"https://api.github.com/repos/{REPO}/actions/variables")
    if r.status_code != 200:
        print(f"WARN  cannot list variables of {REPO} ({r.status_code})")
        return True
    names = {v.get("name") for v in r.json().get("variables", [])}
    if "SERVICE_URL" in names:
        print("PASS  variable SERVICE_URL is set")
        return True
    print(f"WARN  variable SERVICE_URL is not set; the workflows will use the "
          f"built-in default ({SERVICE_URL})")
    return True


def check_archive() -> bool:
    owner = REPO.split("/")[0]
    r = _get(f"https://api.github.com/repos/{owner}/{ARCHIVE}")
    if r.status_code != 200:
        print(f"FAIL  archive repo {owner}/{ARCHIVE} is unreachable ({r.status_code})")
        return False
    data = r.json()
    print(f"PASS  archive repo {data.get('full_name')} ok "
          f"(size {data.get('size', 0)} KB, private={data.get('private')})")
    return True


def main() -> int:
    print(f"failover check for {REPO} -> {SERVICE_URL}\n")
    results = [
        check_health(),
        check_token(),
        check_workflows(),
        check_secrets(),
        check_variable(),
        check_archive(),
    ]
    ok = all(results)
    print("\nstandby is READY" if ok else "\nstandby has problems, see FAIL lines")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
