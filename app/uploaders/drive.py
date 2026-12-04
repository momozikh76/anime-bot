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


QUOTA_MARKERS = ("storagequotaexceeded", "storage quota", "quota been exceeded",
                 "quota has been exceeded", "insufficient storage", "quota exceeded",
                 "storagequota")


def _folder(service) -> str:
    """Where new uploads go: the configured folder, else Drive's root.

    A dedicated folder is deliberately NOT invented here: uploads made by older
    versions live at the root, and pruning has to be able to find them.
    """
    return GDRIVE_FOLDER_ID or ""


def _app_files(service, parents: list[str]) -> list[dict]:
    """Files the app created, oldest first (the natural deletion order).

    The token uses the ``drive.file`` scope, so Google itself only exposes files
    this app created; the owner clause keeps that guarantee explicit. When a
    folder is configured, pruning is confined to it as well.
    """
    q = ("trashed = false and 'me' in owners "
         "and mimeType != 'application/vnd.google-apps.folder'")
    if parents:
        q += f" and '{parents[0]}' in parents"
    try:
        res = service.files().list(
            q=q, fields="files(id,name,size,createdTime)",
            orderBy="createdTime asc", pageSize=200,
        ).execute()
        return res.get("files") or []
    except Exception:
        return []


def _delete(service, file_id: str) -> None:
    try:
        service.files().delete(fileId=file_id).execute()
    except Exception:
        pass


def _free_space(service, parents: list[str], need: int) -> int:
    """Delete oldest app files until ``need`` bytes fit in the 15 GB quota.

    Reads the real free space from Drive's ``about`` endpoint when the scope
    allows it. When it does not, it still deletes conservatively: only as many
    oldest files as the *sum* of their sizes requires to cover ``need``.
    Returns the number of bytes freed, so the caller can decide whether to try.
    """
    free = None
    try:
        about = service.about().get(fields="storageQuota").execute()
        quota = about.get("storageQuota") or {}
        limit = int(quota.get("limit") or 0)
        used = int(quota.get("usage") or 0)
        if limit:
            free = max(0, limit - used)
    except Exception:
        free = None
    if free is not None and free >= need:
        return 0

    # Always leave a little breathing room for Drive's own metadata.
    want = need + (64 << 20)
    freed = 0
    for f in _app_files(service, parents):
        if free is None:
            # Unknown remaining space: stop as soon as the deleted bytes cover
            # the upload. Never wipe the whole archive on a guess.
            if freed >= want:
                break
        elif free + freed >= want:
            break
        size = int(f.get("size") or 0)
        _delete(service, f["id"])
        freed += size
    return freed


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


def upload(path: str, name: str = None, folder_id: str = None, progress=None,
           auto_prune: bool = True) -> dict:
    from googleapiclient.http import MediaFileUpload

    service = _service()
    p = Path(path)
    name = name or p.name
    size = p.stat().st_size
    fid = folder_id or _folder(service)
    parents = [fid] if fid else []

    for existing in _find(service, name, parents):
        if int(existing.get("size") or 0) == size:
            _public(service, existing["id"])
            return {"id": existing["id"], "link": _link(existing["id"]),
                    "view": f"https://drive.google.com/file/d/{existing['id']}/view",
                    "size": size, "reused": True}

    pruned = 0
    media = MediaFileUpload(path, mimetype=MIME.get(p.suffix.lower(), "application/octet-stream"),
                            resumable=True, chunksize=16 * 1024 * 1024)
    meta = {"name": name}
    if parents:
        meta["parents"] = parents

    last = None
    for attempt in range(1, 5):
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
                    "size": int(res.get("size") or size),
                    **({"pruned": pruned} if pruned else {})}
        except Exception as exc:
            last = exc
            if any(m in str(exc).lower() for m in QUOTA_MARKERS):
                if auto_prune and attempt == 1:
                    # Drive is full: delete the oldest files this bot uploaded
                    # until this episode fits, then upload again. Never fails a
                    # delivery while older archives are still there.
                    freed = _free_space(service, parents, size + (16 << 20))
                    if freed:
                        pruned += freed
                        media = MediaFileUpload(
                            path, mimetype=media.mimetype(),
                            resumable=True, chunksize=16 * 1024 * 1024)
                        continue
                raise DriveQuotaError(
                    "google drive is full (15 GB quota exceeded) and no old "
                    "files could be removed to make room")
            # Restart the resumable upload from where it stopped when possible.
            if attempt < 4:
                media = MediaFileUpload(path, mimetype=media.mimetype(),
                                        resumable=True, chunksize=16 * 1024 * 1024)
                time.sleep(4 * attempt)
    raise DriveError(f"upload failed: {str(last)[:200]}")
