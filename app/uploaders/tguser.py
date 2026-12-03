"""Deliver big videos through the owner's own Telegram account.

A bot is not allowed to upload files larger than 50 MB, which is why a 150 MB
episode used to arrive as four separate parts. With a one-time login by the
owner (api_id/api_hash from my.telegram.org + the code Telegram sends), the
same process can upload up to 2 GB in one message through the user's account.
This is optional: if it is not set up the bot keeps splitting the file.
"""

import asyncio
import logging
from pathlib import Path

from .. import db

log = logging.getLogger("anime-bot")

_KEY_ID = "tg_api_id"
_KEY_HASH = "tg_api_hash"
_KEY_SESSION = "tg_session"

_client = None
_state: dict = {}


class TgUserError(Exception):
    pass


def configured() -> bool:
    return bool(db.cache_get(_KEY_SESSION, ttl=10 ** 9)
                and db.cache_get(_KEY_ID, ttl=10 ** 9)
                and db.cache_get(_KEY_HASH, ttl=10 ** 9))


def _api() -> tuple[int, str]:
    api_id = db.cache_get(_KEY_ID, ttl=10 ** 9)
    api_hash = db.cache_get(_KEY_HASH, ttl=10 ** 9)
    if not api_id or not api_hash:
        raise TgUserError("api_id/api_hash is not configured yet")
    return int(api_id), api_hash


def _telethon():
    try:
        from telethon import TelegramClient  # noqa: F401
        from telethon.sessions import StringSession  # noqa: F401
        from telethon.tl.types import DocumentAttributeVideo  # noqa: F401
    except Exception as exc:  # pragma: no cover - dependency missing
        raise TgUserError(
            "telethon is not installed on the server yet") from exc
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import DocumentAttributeVideo
    return TelegramClient, StringSession, DocumentAttributeVideo


async def get_client(create: bool = False):
    """Return a connected client, or None when the login was never completed."""
    global _client
    TelegramClient, StringSession, _ = _telethon()
    if _client is not None and _client.is_connected():
        return _client
    session = db.cache_get(_KEY_SESSION, ttl=10 ** 9)
    if not session and not create:
        return None
    api_id, api_hash = _api()
    _client = TelegramClient(StringSession(session or ""), api_id, api_hash,
                             connection_retries=8, request_retries=5,
                             auto_reconnect=True)
    await _client.connect()
    return _client


async def close():
    global _client
    if _client is not None:
        try:
            await _client.disconnect()
        except Exception:
            pass
        _client = None


def _save_session(client) -> None:
    db.cache_set(_KEY_SESSION, client.session.save())


async def start_login(api_id: str, api_hash: str, phone: str) -> None:
    """api_id + api_hash + phone number, then ask Telegram for a login code."""
    global _state
    TelegramClient, StringSession, _ = _telethon()
    try:
        aid = int(str(api_id).strip())
    except Exception:
        raise TgUserError("api_id must be a number")
    hash_ = str(api_hash).strip()
    phone = str(phone).strip().replace(" ", "").replace("-", "")
    if not phone.startswith("+"):
        raise TgUserError("phone must start with + and the country code")
    db.cache_set(_KEY_ID, str(aid))
    db.cache_set(_KEY_HASH, hash_)
    await close()
    client = TelegramClient(StringSession(), aid, hash_, connection_retries=8)
    await client.connect()
    sent = await client.send_code_request(phone)
    _state = {"client": client, "phone": phone,
              "phone_code_hash": sent.phone_code_hash}
    globals()["_client"] = client


async def submit_code(code: str) -> bool:
    """Return True when the login is complete, False when a 2FA password is needed."""
    from telethon.errors import SessionPasswordNeededError

    st = _state
    if not st.get("client"):
        raise TgUserError("no login in progress; send /login first")
    client = st["client"]
    try:
        await client.sign_in(phone=st["phone"], code=str(code).strip(),
                             phone_code_hash=st["phone_code_hash"])
    except SessionPasswordNeededError:
        return False
    _save_session(client)
    _state.clear()
    return True


async def submit_password(password: str) -> None:
    st = _state
    if not st.get("client"):
        raise TgUserError("no login in progress; send /login first")
    client = st["client"]
    await client.sign_in(password=str(password))
    _save_session(client)
    _state.clear()


async def cancel_login() -> None:
    global _client
    st = _state
    _state.clear()
    if st.get("client"):
        try:
            await st["client"].disconnect()
        except Exception:
            pass
    if not db.cache_get(_KEY_SESSION, ttl=10 ** 9):
        _client = None


async def logout() -> None:
    global _client
    client = await get_client()
    if client is not None:
        try:
            await client.log_out()
        except Exception:
            pass
    await close()
    db.cache_set(_KEY_SESSION, "")


def self_username() -> str:
    return db.cache_get("tg_self_username", ttl=10 ** 9) or ""


async def whoami() -> str:
    client = await get_client()
    if client is None:
        raise TgUserError("not logged in")
    me = await client.get_me()
    name = me.username or me.first_name or str(me.id)
    db.cache_set("tg_self_username", me.username or "")
    return name


async def send_file(entity, path: str, caption: str = "", progress=None,
                    thumb: str = None) -> None:
    """Upload one file as a streamable video through the user's account."""
    from telethon.errors import FloodWaitError

    client = await get_client()
    if client is None:
        raise TgUserError("2GB mode is not enabled")

    size = Path(path).stat().st_size
    last = {"pct": -10}

    def tick(done: int, total: int):
        if not progress or not total:
            return
        pct = int(done * 100 / total)
        if pct >= last["pct"] + 3 or pct == 100:
            last["pct"] = pct
            try:
                res = progress(pct)
                if asyncio.iscoroutine(res):
                    asyncio.ensure_future(res)
            except Exception:
                pass

    for attempt in range(1, 4):
        try:
            await client.send_file(
                entity, path, caption=caption, supports_streaming=True,
                mime_type="video/mp4", force_document=False, thumb=thumb,
                progress_callback=tick, parse_mode=None)
            return
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 30)) + 2
            log.warning("telegram user upload flood wait %ss", wait)
            await asyncio.sleep(wait)
        except Exception as exc:
            log.warning("telegram user upload attempt %s failed: %s", attempt, exc)
            if attempt == 3:
                raise
            await asyncio.sleep(5 * attempt)
            await close()
    raise TgUserError("upload through the user account failed")
