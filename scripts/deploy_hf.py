"""Deploy this folder to a Hugging Face Space (Docker, free, no card).

Runs either locally or inside GitHub Actions (which is how it is used here,
because the maintainer's network cannot reach huggingface.co directly).

Environment:
    HF_TOKEN   write token from https://huggingface.co/settings/tokens
    HF_SPACE   space name (default: anime-downloader-bot)
"""
import os
import sys
from pathlib import Path

from huggingface_hub import HfApi

ROOT = Path(__file__).resolve().parents[1]
IGNORE_PATTERNS = [
    ".venv/**", "data/**", "**/__pycache__/**", "token.json", ".env",
    "*.pyc", "testdl*/**", "probe_out.mp4", "scripts/_trace.py",
    "scripts/_test_*.py", ".github/**",
]

SECRETS = {
    "BOT_TOKEN": os.getenv("BOT_TOKEN", ""),
    "GITHUB_TOKEN": os.getenv("GITHUB_TOKEN", ""),
    "GITHUB_REPO": os.getenv("GITHUB_REPO", "anime--sotarge"),
    "GDRIVE_TOKEN_JSON": os.getenv("GDRIVE_TOKEN_JSON", ""),
    "GDRIVE_FOLDER_ID": os.getenv("GDRIVE_FOLDER_ID", ""),
    "ADMIN_IDS": os.getenv("ADMIN_IDS", ""),
    "BOT_API_URL": os.getenv("BOT_API_URL", ""),
    "PROXY": os.getenv("PROXY", ""),
}

token_file = ROOT / "token.json"
if not SECRETS["GDRIVE_TOKEN_JSON"] and token_file.exists():
    SECRETS["GDRIVE_TOKEN_JSON"] = token_file.read_text(encoding="utf-8").replace("\n", "").replace("\r", "")


def main():
    token = os.getenv("HF_TOKEN", "").strip()
    if not token:
        raise SystemExit("HF_TOKEN is not set")
    api = HfApi(token=token)
    user = api.whoami()["name"]
    space = os.getenv("HF_SPACE", "anime-downloader-bot")
    repo_id = f"{user}/{space}"

    api.create_repo(repo_id=repo_id, repo_type="space", space_sdk="docker",
                    private=True, exist_ok=True)
    print(f"space: https://huggingface.co/spaces/{repo_id}", flush=True)

    api.upload_folder(
        repo_id=repo_id, repo_type="space", folder_path=str(ROOT),
        ignore_patterns=IGNORE_PATTERNS, commit_message="deploy anime bot",
    )
    print("files uploaded", flush=True)

    for key, value in SECRETS.items():
        if value:
            api.add_space_secret(repo_id=repo_id, key=key, value=value)
            print(f"secret set: {key}", flush=True)

    try:
        spaces = list(api.list_spaces(author=user))
    except Exception as exc:
        spaces = []
        print(f"list spaces failed: {exc}", flush=True)

    running = []
    for s in spaces:
        stage = getattr(s, "runtime", None)
        stage = getattr(stage, "stage", None) if stage else None
        print(f"space {s.id} stage={stage}", flush=True)
        if stage in ("RUNNING", "BUILDING", "APP_STARTING") and s.id != repo_id:
            running.append(s.id)

    try:
        api.restart_space(repo_id=repo_id)
        print("restarted", flush=True)
    except Exception as exc:
        print(f"restart failed: {exc}", flush=True)
        if "cpu-basic" in str(exc) or "quota" in str(exc).lower():
            for sid in running:
                try:
                    api.pause_space(repo_id=sid)
                    print(f"paused {sid}", flush=True)
                except Exception as inner:
                    print(f"pause {sid} failed: {inner}", flush=True)
            try:
                api.restart_space(repo_id=repo_id)
                print("restarted after pausing others", flush=True)
            except Exception as exc2:
                print(f"restart still failing: {exc2}", flush=True)


if __name__ == "__main__":
    main()
