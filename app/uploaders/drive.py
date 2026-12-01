import json
import os
from pathlib import Path

from ..config import GDRIVE_CLIENT_JSON, GDRIVE_TOKEN_JSON, GDRIVE_FOLDER_ID

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


class DriveError(Exception):
    pass


def _credentials():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request

    if not GDRIVE_TOKEN_JSON:
        raise DriveError("GDRIVE_TOKEN_JSON not configured")
    info = json.loads(GDRIVE_TOKEN_JSON)
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            raise DriveError("drive token invalid, re-run scripts/drive_auth.py")
    return creds


def upload(path: str, name: str = None, folder_id: str = None, progress=None) -> dict:
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = _credentials()
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    name = name or Path(path).name
    meta = {"name": name}
    fid = folder_id or GDRIVE_FOLDER_ID
    if fid:
        meta["parents"] = [fid]
    media = MediaFileUpload(path, mimetype="video/mp4", resumable=True, chunksize=16 * 1024 * 1024)
    req = service.files().create(body=meta, media_body=media, fields="id,name,size,webViewLink,webContentLink")
    res = None
    while res is None:
        status, res = req.next_chunk()
        if status and progress:
            progress(int(status.progress() * 100))
    file_id = res["id"]
    try:
        service.permissions().create(
            fileId=file_id, body={"type": "anyone", "role": "reader"},
            fields="id",
        ).execute()
    except Exception:
        pass
    return {
        "id": file_id,
        "link": f"https://drive.google.com/uc?export=download&id={file_id}",
        "view": res.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
        "size": int(res.get("size") or Path(path).stat().st_size),
    }
