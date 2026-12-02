import asyncio
import logging
import re
import shutil
import time
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ParseMode, ChatAction
from telegram.error import RetryAfter, TimedOut, NetworkError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)
from telegram.request import HTTPXRequest

from . import db, downloader, backup
from .config import (
    BOT_TOKEN, BOT_API_URL, ADMIN_IDS, QUALITIES,
    DAILY_LIMIT_PER_USER, MAX_FILE_MB,
)
from .sources import anikoto, anikoto_native
from .sources.anikoto import SourceError
from .uploaders import drive as gdrive
from .uploaders import github as gh

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
# One line per HTTP request would drown the useful log lines in the Render panel.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("anime-bot")

TARGET_LABEL = {"telegram": "Telegram", "drive": "Google Drive", "github": "GitHub"}


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    u = update.effective_user
    db.touch_user(u.id, u.username or u.first_name)
    if db.count_today(u.id) >= DAILY_LIMIT_PER_USER:
        if update.callback_query:
            await update.callback_query.answer("Daily limit reached. Try again later.", show_alert=True)
        else:
            await update.message.reply_text("Daily limit reached. Try again later.")
        return False
    return True


def main_menu(user) -> InlineKeyboardMarkup:
    pref = db.get_user(user.id) or {}
    q = pref.get("quality", "720")
    t = pref.get("target", "telegram")
    return kb([
        [InlineKeyboardButton("Search anime", callback_data="search")],
        [InlineKeyboardButton("Paste a direct link", callback_data="direct")],
        [InlineKeyboardButton(f"Quality: {QUALITIES.get(q, q)}", callback_data="pref:q"),
         InlineKeyboardButton(f"Upload: {TARGET_LABEL.get(t, t)}", callback_data="pref:t")],
        [InlineKeyboardButton("History", callback_data="history"),
         InlineKeyboardButton("Help", callback_data="help")],
    ])


WELCOME = (
    "<b>Anime Downloader</b>\n\n"
    "Search any anime, pick <b>Sub</b> or <b>Dub</b>, choose an episode and a quality, "
    "then choose where to send it: Telegram, Google Drive or GitHub.\n\n"
    "Streams are remuxed without re-encoding, so the quality stays exactly what the source serves."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.touch_user(update.effective_user.id, update.effective_user.username)
    await update.message.reply_text(WELCOME, parse_mode=ParseMode.HTML,
                                    reply_markup=main_menu(update.effective_user))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>How to use</b>\n\n"
        "1. Search anime\n"
        "2. Pick the title\n"
        "3. Pick Sub or Dub\n"
        "4. Pick an episode\n"
        "5. Choose video + subtitles, or subtitles only (.srt)\n"
        "6. Pick 480p or 720p\n"
        "7. Pick Telegram / Drive / GitHub\n\n"
        "<b>Commands</b>\n"
        "/start - main menu\n"
        "/history - your last downloads\n"
        "/settings - default quality and upload target\n"
        "/cancel - cancel the current flow\n\n"
        "You can also paste any pasted m3u8 or video page link and I will grab it directly."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.user_history(update.effective_user.id, 10)
    if not rows:
        await update.message.reply_text("Nothing downloaded yet.")
        return
    lines = ["<b>Recent downloads</b>"]
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"]))
        line = f"- {r['anime']} E{r['episode']} [{r['audio']}] {r['quality']} -> {r['target']} ({when})"
        if r.get("link"):
            line += f"\n  {r['link']}"
        lines.append(line)
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Defaults:", reply_markup=kb([
        [InlineKeyboardButton("Quality", callback_data="pref:q")],
        [InlineKeyboardButton("Upload target", callback_data="pref:t")],
    ]))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Cancelled.", reply_markup=main_menu(update.effective_user))


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    s = db.stats()
    await update.message.reply_text(
        f"users: {s['users']}\njobs: {s['jobs']}\ndone: {s['done']}")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    ud = context.user_data

    if data == "search":
        ud["mode"] = "search"
        await q.edit_message_text("Send the anime name.")
        return

    if data == "direct":
        ud["mode"] = "direct"
        await q.edit_message_text("Send the direct video or m3u8 link.")
        return

    if data == "help":
        await q.edit_message_text("Search, pick Sub/Dub, pick episode, pick quality, pick upload target.")
        return

    if data == "history":
        rows = db.user_history(update.effective_user.id, 5)
        if not rows:
            await q.edit_message_text("Nothing downloaded yet.")
            return
        txt = "\n".join(f"- {r['anime']} E{r['episode']} [{r['audio']}] {r['quality']}" for r in rows)
        await q.edit_message_text(txt)
        return

    if data == "pref:q":
        rows = [[InlineKeyboardButton(QUALITIES[k], callback_data=f"setq:{k}")] for k in QUALITIES]
        await q.edit_message_text("Default quality:", reply_markup=kb(rows))
        return

    if data == "pref:t":
        rows = [[InlineKeyboardButton(v, callback_data=f"sett:{k}")] for k, v in TARGET_LABEL.items()]
        await q.edit_message_text("Default upload target:", reply_markup=kb(rows))
        return

    if data.startswith("setq:"):
        db.set_pref(update.effective_user.id, "quality", data.split(":")[1])
        await q.edit_message_text("Saved.", reply_markup=main_menu(update.effective_user))
        return

    if data.startswith("sett:"):
        db.set_pref(update.effective_user.id, "target", data.split(":")[1])
        await q.edit_message_text("Saved.", reply_markup=main_menu(update.effective_user))
        return

    if data.startswith("anime:"):
        slug = data.split(":", 1)[1]
        ud["slug"] = slug
        await q.edit_message_text("Loading episodes...")
        try:
            meta = await asyncio.to_thread(anikoto.anime_meta, slug)
            eps = await asyncio.to_thread(anikoto.episodes, meta["ani_id"])
        except Exception as exc:
            await q.edit_message_text(f"Could not load this title: {str(exc)[:120]}")
            return
        ud["meta"] = meta
        ud["eps"] = eps
        has_sub = any(e["sub"] for e in eps)
        has_dub = any(e["dub"] for e in eps)
        rows = []
        if has_sub:
            rows.append([InlineKeyboardButton("Sub (original + English subtitles)", callback_data="audio:sub")])
        if has_dub:
            rows.append([InlineKeyboardButton("Dub (English audio)", callback_data="audio:dub")])
        if not rows:
            await q.edit_message_text("No playable episodes found for this title.")
            return
        cap = f"<b>{meta['title']}</b>\n{len(eps)} episodes"
        if meta.get("desc"):
            cap += f"\n\n{meta['desc'][:400]}"
        await q.edit_message_text(cap, parse_mode=ParseMode.HTML, reply_markup=kb(rows))
        return

    if data.startswith("audio:"):
        audio = data.split(":")[1]
        ud["audio"] = audio
        eps = [e for e in ud.get("eps", []) if e.get(audio)]
        if not eps:
            await q.edit_message_text("No episodes in that version.")
            return
        ud["ep_list"] = [e["num"] for e in eps]
        await show_episodes(q, ud, 0)
        return

    if data.startswith("eppage:"):
        await show_episodes(q, ud, int(data.split(":")[1]))
        return

    if data.startswith("ep:"):
        if not ud.get("meta"):
            await q.edit_message_text("Session expired. Send /start and search again.")
            return
        ud["episode"] = int(data.split(":")[1])
        rows = [
            [InlineKeyboardButton("Video + English subtitles",
                                  callback_data="kind:video")],
            [InlineKeyboardButton("English subtitles only (.srt)",
                                  callback_data="kind:srt")],
        ]
        await q.edit_message_text(f"Episode {ud['episode']} - what do you need?",
                                  reply_markup=kb(rows))
        return

    if data == "kind:video":
        ud["kind"] = "video"
        rows = [[InlineKeyboardButton(v, callback_data=f"q:{k}")] for k, v in QUALITIES.items()]
        await q.edit_message_text(f"Episode {ud['episode']} - pick quality:", reply_markup=kb(rows))
        return

    if data == "kind:srt":
        ud["kind"] = "srt"
        ud["quality"] = "srt"
        ud["target"] = "telegram"
        await confirm(q, ud)
        return

    if data.startswith("q:"):
        ud["kind"] = "video"
        ud["quality"] = data.split(":")[1]
        rows = [[InlineKeyboardButton(v, callback_data=f"to:{k}")] for k, v in TARGET_LABEL.items()]
        await q.edit_message_text("Where should I send it?", reply_markup=kb(rows))
        return

    if data.startswith("to:"):
        ud["target"] = data.split(":")[1]
        await confirm(q, ud)
        return

    if data == "go":
        if not (ud.get("meta") or ud.get("direct_url")):
            await q.edit_message_text("Session expired. Send /start and search again.")
            return
        await start_job(update, context)
        return

    if data == "again":
        ud.clear()
        await q.edit_message_text(WELCOME, parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user))
        return


async def show_episodes(q, ud, page: int):
    nums = ud.get("ep_list", [])
    per = 24
    pages = max(1, (len(nums) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = nums[page * per:(page + 1) * per]
    row, rows = [], []
    for n in chunk:
        row.append(InlineKeyboardButton(str(n), callback_data=f"ep:{n}"))
        if len(row) == 6:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("<", callback_data=f"eppage:{page-1}"))
    nav.append(InlineKeyboardButton(f"{page+1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(">", callback_data=f"eppage:{page+1}"))
    rows.append(nav)
    meta = ud.get("meta", {})
    await q.edit_message_text(
        f"<b>{meta.get('title','')}</b> - {ud.get('audio','sub').upper()}\nPick an episode:",
        parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def confirm(q, ud):
    meta = ud.get("meta", {})
    kind = ud.get("kind", "video")
    lines = [
        f"<b>{meta.get('title','?')}</b>",
        f"Episode {ud.get('episode')}",
        f"Audio: {ud.get('audio')}",
    ]
    if kind == "srt":
        lines.append("Content: English subtitles only (.srt) -> Telegram")
    else:
        lines.append(f"Quality: {QUALITIES.get(ud.get('quality'), ud.get('quality'))}")
        lines.append(f"Upload: {TARGET_LABEL.get(ud.get('target'), ud.get('target'))}")
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML,
                              reply_markup=kb([[InlineKeyboardButton("Start", callback_data="go")],
                                               [InlineKeyboardButton("Back", callback_data="search")]]))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    ud = context.user_data
    text = (update.message.text or "").strip()
    mode = ud.get("mode")

    if text.startswith("http"):
        url = text.split()[0]
        if ".m3u8" in url or re.search(r"\.(mp4|mkv|webm)(\?|$)", url):
            ud.update({"mode": "direct", "direct_url": url, "title": "Direct link"})
            rows = [[InlineKeyboardButton(v, callback_data=f"dq:{k}")] for k, v in QUALITIES.items()]
            await update.message.reply_text("Direct link detected. Pick quality:", reply_markup=kb(rows))
            return
        ud["mode"] = "search"
        text = url

    if mode not in ("search", "direct") and len(text) < 2:
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        results = await asyncio.to_thread(anikoto.search, text)
    except Exception as exc:
        await update.message.reply_text(f"Search failed: {str(exc)[:150]}")
        return
    if not results:
        await update.message.reply_text("No results. Try a different spelling or an English title.")
        return
    rows = []
    for r in results[:12]:
        label = r["title"][:58]
        rows.append([InlineKeyboardButton(label, callback_data=f"anime:{r['slug']}")])
    await update.message.reply_text(f"Results for <b>{text}</b>:", parse_mode=ParseMode.HTML,
                                    reply_markup=kb(rows))


async def on_direct_quality(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    ud["quality"] = q.data.split(":")[1]
    if ud.get("mode") == "direct" and ud.get("direct_url"):
        ud["target"] = (db.get_user(update.effective_user.id) or {}).get("target", "telegram")
        await start_job(update, context)
        return
    rows = [[InlineKeyboardButton(v, callback_data=f"to:{k}")] for k, v in TARGET_LABEL.items()]
    await q.edit_message_text("Where should I send it?", reply_markup=kb(rows))


async def start_job(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    ud = context.user_data
    meta = ud.get("meta") or {"title": ud.get("title", "Video"), "slug": ud.get("slug", "direct")}
    kind = "video" if ud.get("mode") == "direct" else ud.get("kind", "video")
    if kind == "srt":
        ud["target"] = "telegram"
        ud["quality"] = "srt"
    job_id = db.create_job(
        update.effective_user.id, meta.get("title", "Video"), meta.get("slug", "direct"),
        int(ud.get("episode") or 1), ud.get("audio", "sub"),
        ud.get("quality", "720"), ud.get("target", "telegram"),
        chat_id=q.message.chat_id, message_id=q.message.message_id, kind=kind,
    )
    await q.edit_message_text("Queued. Working...")
    asyncio.create_task(run_job(context.application, update.effective_user.id, job_id,
                                q.message.chat_id, q.message.message_id, dict(ud)))


def ud_from_job(job: dict) -> dict:
    return {
        "meta": {"title": job.get("anime") or "Video", "slug": job.get("slug") or "direct"},
        "episode": int(job.get("episode") or 1),
        "audio": job.get("audio") or "sub",
        "quality": job.get("quality") or "720",
        "target": job.get("target") or "telegram",
        "kind": job.get("kind") or "video",
    }


async def _retry_later(app, job_id: int, delay: int):
    await asyncio.sleep(delay)
    job = await asyncio.to_thread(db.get_job, job_id)
    if not job or job["status"] != "queued":
        return
    await run_job(app, job["user_id"], job_id, job.get("chat_id") or 0,
                  job.get("message_id") or 0, ud_from_job(job))


async def send_text(bot, chat_id, text, markup=None, preview=True):
    for attempt in range(4):
        try:
            return await bot.send_message(chat_id, text, reply_markup=markup,
                                          disable_web_page_preview=not preview)
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except (TimedOut, NetworkError):
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError("telegram send failed")


async def _send_file(bot, kind, chat_id, path, caption):
    for attempt in range(4):
        try:
            with open(path, "rb") as fh:
                if kind == "video":
                    return await bot.send_video(chat_id, video=fh, caption=caption,
                                                supports_streaming=True,
                                                filename=Path(path).name)
                return await bot.send_document(chat_id, document=fh, caption=caption,
                                               filename=Path(path).name)
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except (TimedOut, NetworkError):
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError(f"telegram upload failed: {Path(path).name}")


async def run_job(app, user_id: int, job_id: int, chat_id: int, message_id: int, ud: dict):
    bot = app.bot
    state = {"text": "Queued."}

    async def edit(text):
        if text == state["text"]:
            return
        state["text"] = text
        if not chat_id or not message_id:
            return
        for attempt in range(3):
            try:
                await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id)
                return
            except RetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except Exception:
                return

    try:
        meta = ud.get("meta") or {"title": ud.get("title") or "Video",
                                  "slug": ud.get("slug") or "direct"}
        db.update_job(job_id, status="running", chat_id=chat_id, message_id=message_id)
        job = db.get_job(job_id) or {}

        kind = ud.get("kind", "video")
        res = None
        keep = job.get("file_path")
        if keep and Path(keep).exists() and Path(keep).stat().st_size > 0:
            # A previous try already downloaded this file; never download it twice.
            res = {"path": keep,
                   "size": job.get("size_bytes") or Path(keep).stat().st_size,
                   "quality": job.get("quality") or ud.get("quality", "720"),
                   "audio": job.get("audio") or ud.get("audio", "sub"),
                   "subs": None}
            srt = Path(keep).with_suffix(".srt")
            if srt.exists():
                res["subs"] = str(srt)
            await edit("Reusing the file from the previous try...")

        if res is None:
            if kind == "srt":
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit("Fetching subtitles...")
                res = await downloader.download_subtitles(
                    meta["title"], meta["slug"], int(ud.get("episode") or 1),
                    ud.get("audio", "sub"), job_id, progress=edit)
            elif ud.get("mode") == "direct" and ud.get("direct_url"):
                await edit("Downloading directly...")
                res = await downloader.download_direct(ud["direct_url"], meta["title"], job_id,
                                                       ud.get("quality", "720"))
            else:
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit("Fetching stream...")
                res = await downloader.download(meta["title"], meta["slug"],
                                                int(ud.get("episode") or 1), ud.get("audio", "sub"),
                                                ud.get("quality", "720"), job_id, progress=edit)

            db.update_job(job_id, status="downloaded", file_path=res["path"],
                          size_bytes=res["size"])

        if job.get("uploaded"):
            # The delivery finished on an earlier try; a late error must not repeat it.
            db.update_job(job_id, status="done", finished_at=int(time.time()))
            await edit("Done.")
            await send_text(bot, chat_id, "Finished. Tap below for another episode.",
                            markup=kb([[InlineKeyboardButton("New search", callback_data="again")]]))
            return

        await edit(f"Downloaded {human(res['size'])}. Uploading to "
                   f"{TARGET_LABEL.get(ud.get('target', 'telegram'))}...")
        db.update_job(job_id, status="uploading")

        target = ud.get("target", "telegram")
        link = None
        if kind == "srt":
            cap = (f"{meta['title']} - E{int(ud.get('episode') or 1):03d} "
                   f"[{ud.get('audio', 'sub')}] English subtitles")
            await _send_file(bot, "document", chat_id, res["path"], cap)
        elif target == "drive":
            info = await asyncio.to_thread(gdrive.upload, res["path"])
            link = info["link"]
            await send_text(bot, chat_id, f"Google Drive:\n{info['view']}\n{info['link']}")
        elif target == "github":
            tag = (f"{meta['slug']}-e{int(ud.get('episode') or 1):03d}-"
                   f"{ud.get('audio', 'sub')}-{ud.get('quality', '720')}p")
            info = await asyncio.to_thread(gh.upload, res["path"], tag)
            link = info["link"]
            await send_text(bot, chat_id, f"GitHub release:\n{info['link']}")
        else:
            await send_telegram(bot, chat_id, res, {"meta": meta,
                                                    "episode": ud.get("episode") or 1,
                                                    "audio": ud.get("audio", "sub")})

        # Mark as delivered the moment the upload lands, so a later failure retries
        # only the messaging and never creates a second file or a second link.
        db.update_job(job_id, uploaded=1, result_link=link)
        db.add_history(user_id, meta["title"], int(ud.get("episode") or 1),
                       ud.get("audio", "sub"), res["quality"], target, link)
        db.update_job(job_id, status="done", finished_at=int(time.time()))
        await edit("Done.")
        await send_text(bot, chat_id, "Finished. Tap below for another episode.",
                        markup=kb([[InlineKeyboardButton("New search", callback_data="again")]]))
    except Exception as exc:
        log.exception("job %s failed", job_id)
        msg = str(exc)[:250]
        tries = db.bump_attempt(job_id)
        if tries < 3:
            db.update_job(job_id, status="queued", error=msg)
            wait = 45 * tries
            await edit(f"Hit a snag. Retrying in {wait}s ({tries}/3)...")
            asyncio.create_task(_retry_later(app, job_id, wait))
            return
        db.update_job(job_id, status="failed", error=msg[:400], finished_at=int(time.time()))
        await edit(f"Failed after {tries} tries: {msg}")
    finally:
        final_job = db.get_job(job_id)
        if final_job and final_job["status"] == "done":
            downloader.cleanup_job_dir(job_id)


async def send_telegram(bot, chat_id, res, ud):
    path = Path(res["path"])
    cap = f"{ud['meta']['title']} - E{int(ud['episode']):03d} [{ud.get('audio')}][{res['quality']}]"
    if res["size"] > MAX_FILE_MB * 1048576:
        raise RuntimeError("file too large for the configured upload limit")
    parts = await asyncio.to_thread(downloader.split_for_telegram, str(path))
    if len(parts) == 1 and path.suffix.lower() in (".mp4", ".mkv"):
        await _send_file(bot, "video", chat_id, str(path), cap)
    else:
        for i, part in enumerate(parts, 1):
            label = cap if len(parts) == 1 else f"{cap} (part {i}/{len(parts)})"
            await _send_file(bot, "document", chat_id, part, label)
    if res.get("subs") and Path(res["subs"]).exists():
        await _send_file(bot, "document", chat_id, res["subs"], "English subtitles")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("handler error: %s", context.error, exc_info=context.error)


async def _probe_source():
    t0 = time.monotonic()
    try:
        results = await asyncio.to_thread(anikoto.search, "solo leveling")
        log.info("source check ok: %d results in %.1fs", len(results), time.monotonic() - t0)
    except Exception as exc:
        log.error("source check failed: %s", exc)
        return
    try:
        info = await asyncio.to_thread(anikoto_native.resolve, "solo-leveling-ilh08", 1, "sub")
        log.info("stream check ok: server=%s", info.get("server"))
    except Exception as exc:
        log.warning("stream check failed: %s", exc)


async def _housekeeping():
    ticks = 0
    while True:
        try:
            await asyncio.to_thread(backup.upload)
        except Exception:
            pass
        try:
            if ticks % 12 == 0:
                removed = await asyncio.to_thread(downloader.sweep_old, 12)
                if removed:
                    log.info("swept %d stale download dir(s)", removed)
        except Exception:
            pass
        ticks += 1
        await asyncio.sleep(300)


async def _startup(app: Application):
    try:
        pending = await asyncio.to_thread(db.recover_jobs)
    except Exception as exc:
        log.error("job recovery failed: %s", exc)
        pending = []
    for job in pending:
        if not job.get("chat_id") or (job.get("slug") or "direct") == "direct":
            db.update_job(job["id"], status="failed", error="interrupted before start",
                          finished_at=int(time.time()))
            continue
        log.info("resuming job %s (%s E%s)", job["id"], job.get("anime"), job.get("episode"))
        asyncio.create_task(run_job(app, job["user_id"], job["id"], job["chat_id"],
                                    job.get("message_id") or 0, ud_from_job(job)))

    await _probe_source()
    asyncio.create_task(_housekeeping())

    for admin in ADMIN_IDS:
        try:
            extra = f"\nresumed {len(pending)} job(s)" if pending else ""
            await app.bot.send_message(admin, f"Bot is live.{extra}")
        except Exception:
            pass


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    import subprocess
    lines = [f"active jobs: {db.active_jobs()}", f"free disk: {downloader.free_gb():.1f} GB"]
    try:
        first = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True,
                               timeout=20).stdout.splitlines()[0]
        lines.append(first.split(" Copyright")[0])
    except Exception as exc:
        lines.append(f"ffmpeg: missing ({exc})")
    t0 = time.monotonic()
    try:
        res = await asyncio.to_thread(anikoto.search, "one piece")
        lines.append(f"search: {len(res)} results in {time.monotonic() - t0:.1f}s")
    except Exception as exc:
        lines.append(f"search: FAIL {str(exc)[:120]}")
    t0 = time.monotonic()
    try:
        info = await asyncio.to_thread(anikoto_native.resolve, "solo-leveling-ilh08", 1, "sub")
        lines.append(f"stream: {info.get('server')} in {time.monotonic() - t0:.1f}s")
    except Exception as exc:
        lines.append(f"stream: FAIL {str(exc)[:120]}")
    await update.message.reply_text("\n".join(lines))


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("start", "main menu"),
        BotCommand("history", "recent downloads"),
        BotCommand("settings", "defaults"),
        BotCommand("cancel", "cancel current flow"),
        BotCommand("help", "how it works"),
    ])
    asyncio.create_task(_startup(app))


def build_app() -> Application:
    request = HTTPXRequest(connect_timeout=30, read_timeout=120, write_timeout=600)
    builder = Application.builder().token(BOT_TOKEN).request(request).post_init(post_init)
    if BOT_API_URL:
        builder = builder.base_url(f"{BOT_API_URL}/bot").base_file_url(f"{BOT_API_URL}/file/bot")
    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CallbackQueryHandler(on_direct_quality, pattern=r"^dq:"))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN missing")
    build_app().run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
