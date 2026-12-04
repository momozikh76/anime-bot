import json
import time
from pathlib import Path

from ..config import GDRIVE_CLIENT_JSON, GDRIVE_TOKEN_JSON, GDRIVE_FOLDER_ID

SCOPES = ["https://www.googleapis.com/auth/drive.file"]

MIME = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".srt": "text/plain"}


class DriveError(Exception):
    pass


class DriveQuotaError(DriveError):
    """Google Drive's 15 GB free storage is full; retrying cannot help."""


QUOTA_MARKERS = ("storagequotaexceeded", "storage quota", "quota has been exceeded",
                 "insufficient storage", "quota exceeded")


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


def _service():
    from googleapiclient.discovery import build

    return build("drive", "v3", credentials=_credentials(), cache_discovery=False)


def _public(service, file_id: str) -> None:
    try:
        service.permissions().create(
            fileId=file_id, body={"type": "anyone", "role": "reader"},
            fields="id",
        ).execute()
    except Exception:
        pass


def _link(file_id: str) -> str:
    return (f"https://drive.usercontent.google.com/download?id={file_id}"
            f"&export=download&confirm=t")


def _find(service, name: str, parents: list[str]) -> list[dict]:
    """Files already stored under this exact name, newest first."""
    safe = name.replace("\\", "\\\\").replace("'", "\\'")
    q = f"name = '{safe}' and trashed = false"
    if parents:
        q += f" and '{parents[0]}' in parents"
    try:
        res = service.files().list(
            q=q, fields="files(id,name,size,webContentLink)",
            orderBy="createdTime desc", pageSize=10,
        ).execute()
        return res.get("files") or []
    except Exception:
        return []


def upload(path: str, name: str = None, folder_id: str = None, progress=None) -> dict:
    from googleapiclient.http import MediaFileUpload

    service = _service()
    p = Path(path)
    name = name or p.name
    size = p.stat().st_size
    fid = folder_id or GDRIVE_FOLDER_ID
    parents = [fid] if fid else []

    for existing in _find(service, name, parents):
        if int(existing.get("size") or 0) == size:
            _public(service, existing["id"])
            return {"id": existing["id"], "link": _link(existing["id"]),
                    "view": f"https://drive.google.com/file/d/{existing['id']}/view",
                    "size": size, "reused": True}

    media = MediaFileUpload(path, mimetype=MIME.get(p.suffix.lower(), "application/octet-stream"),
                            resumable=True, chunksize=16 * 1024 * 1024)
    meta = {"name": name}
    if parents:
        meta["parents"] = parents

    last = None
    for attempt in range(1, 4):
        try:
            req = service.files().create(
                body=meta, media_body=media,
                fields="id,name,size,webViewLink,webContentLink")
            res = None
            while res is None:
                status, res = req.next_chunk()
                if status and progress:
                    progress(int(status.progress() * 100))
            file_id = res["id"]
            _public(service, file_id)
            return {"id": file_id, "link": _link(file_id),
                    "view": res.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
                    "size": int(res.get("size") or size)}
        except Exception as exc:
            last = exc
            if any(m in str(exc).lower() for m in QUOTA_MARKERS):
                raise DriveQuotaError("google drive is full (15 GB quota exceeded)")
            # Restart the resumable upload from where it stopped when possible.
            if attempt < 3:
                media = MediaFileUpload(path, mimetype=media.mimetype(),
                                        resumable=True, chunksize=16 * 1024 * 1024)
                time.sleep(4 * attempt)
    raise DriveError(f"upload failed: {str(last)[:200]}")
