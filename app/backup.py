"""Keeps the bot database in Google Drive so a restart does not lose state.

Render free instances have no persistent disk: a redeploy or crash starts from a
clean filesystem. The sqlite file is tiny, so a snapshot is uploaded every few
minutes and restored on boot. Only files created by this app are touched
(drive.file scope), so nothing else in the user's Drive is visible.
"""
import json
import shutil
import sqlite3
from pathlib import Path

from . import config

NAME = "anime-bot.db"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _service():
    if not config.GDRIVE_TOKEN_JSON:
        return None
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    info = json.loads(config.GDRIVE_TOKEN_JSON)
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            return None
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _find(service):
    res = service.files().list(
        q=f"name='{NAME}' and trashed=false", spaces="drive",
        fields="files(id,modifiedTime,size)", pageSize=5,
    ).execute()
    files = res.get("files") or []
    return files[0] if files else None


def db_path() -> Path:
    return Path(config.DATA_DIR) / "bot.db"


def restore() -> bool:
    """Download the Drive snapshot when this instance has no local database."""
    try:
        target = db_path()
        if target.exists() and target.stat().st_size > 0:
            return False
        service = _service()
        if not service:
            return False
        found = _find(service)
        if not found:
            return False
        data = service.files().get_media(fileId=found["id"]).execute()
        tmp = target.with_suffix(".restore")
        tmp.write_bytes(data)
        con = sqlite3.connect(tmp)
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        con.close()
        shutil.move(str(tmp), str(target))
        return True
    except Exception:
        return False


def upload() -> bool:
    """Write a consistent snapshot of the open database to Drive."""
    try:
        source = db_path()
        if not source.exists():
            return False
        service = _service()
        if not service:
            return False
        from googleapiclient.http import MediaFileUpload

        tmp = source.with_suffix(".snapshot")
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        media = MediaFileUpload(str(tmp), mimetype="application/octet-stream", resumable=False)
        found = _find(service)
        if found:
            service.files().update(fileId=found["id"], media_body=media).execute()
        else:
            service.files().create(body={"name": NAME}, media_body=media,
                                   fields="id").execute()
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return True
    except Exception:
        return False
