import asyncio
import logging
import re
import shutil
import time
from html import escape
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ParseMode, ChatAction
from telegram.error import RetryAfter, TimedOut, NetworkError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)
from telegram.request import HTTPXRequest

from . import db, downloader, backup, encoder
from .config import (
    BOT_TOKEN, BOT_API_URL, ADMIN_IDS, QUALITIES, X265,
    DAILY_LIMIT_PER_USER, MAX_FILE_MB, GITHUB_TOKEN, GDRIVE_TOKEN_JSON,
)
from .sources import anikoto, anikoto_native, mkissa
from .sources.anikoto import SourceError
from .uploaders import drive as gdrive
from .uploaders import github as gh
from .uploaders import tguser

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
# One line per HTTP request would drown the useful log lines in the Render panel.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("anime-bot")

# One live job task per user, so /cancel and the ❌ button can stop it for real.
_JOB_TASKS: dict[int, asyncio.Task] = {}


def _spawn_job(app, user_id: int, job_id: int, chat_id: int, message_id: int,
               ud: dict, view=None, delay: float = 0.0) -> asyncio.Task:
    async def runner():
        if delay:
            await asyncio.sleep(delay)
            # A cancel during the wait must also stop the retry it was waiting for.
            if downloader.is_canceled(job_id):
                return
            job = await asyncio.to_thread(db.get_job, job_id)
            if not job or job["status"] != "queued":
                return
        await run_job(app, user_id, job_id, chat_id, message_id, ud, view)

    task = asyncio.create_task(runner(), name=f"job:{job_id}")
    _JOB_TASKS[user_id] = task

    def _drop(t):
        if _JOB_TASKS.get(user_id) is t:
            _JOB_TASKS.pop(user_id, None)

    task.add_done_callback(_drop)
    return task

TARGET_LABEL = {"telegram": "تلگرام", "drive": "گوگل درایو", "github": "گیت‌هاب"}
TARGET_LABEL_EN = {"telegram": "Telegram", "drive": "Google Drive", "github": "GitHub"}
TARGET_HINT = {
    "telegram": "سریع‌ترین راه — فایل مستقیم در چت",
    "drive": "یک لینک تک‌فایل برای دانلود",
    "github": "آرشیو همیشگی با لینک دانلود",
}
TARGET_HINT_EN = {
    "telegram": "Fastest — the file right in this chat",
    "drive": "One single-file download link",
    "github": "Permanent archive with a download link",
}
AUDIO_LABEL = {
    "sub": "زیرنویس (صدای ژاپنی + زیرنویس انگلیسی)",
    "dub": "دوبله انگلیسی",
}
AUDIO_LABEL_EN = {
    "sub": "Sub (Japanese audio + English subtitles)",
    "dub": "English dub",
}
AUDIO_SHORT = {"sub": "زیرنویس", "dub": "دوبله"}
AUDIO_SHORT_EN = {"sub": "Sub", "dub": "Dub"}
QUALITY_LABEL = {"480": "۴۸۰p", "720": "۷۲۰p", "srt": "زیرنویس"}
QUALITY_LABEL_EN = {"480": "480p", "720": "720p", "srt": "Subtitle"}

# Telegram refuses uploads above 50 MB from a bot, so stay a little below it.
TG_SINGLE_LIMIT = 49 * 1024 * 1024
BOT_USERNAME = ""


def tr(lang: str, fa: str, en: str) -> str:
    """Pick the user's language without a translation-table indirection."""
    return en if (lang or "").lower().startswith("en") else fa


def lang_of(user_id) -> str:
    try:
        row = db.get_user(int(user_id)) or {}
        return (row.get("lang") or "fa").lower()
    except Exception:
        return "fa"


def is_en(lang: str) -> bool:
    return (lang or "").lower().startswith("en")


def qlabel(lang: str, q) -> str:
    q = str(q or "")
    table = QUALITY_LABEL_EN if is_en(lang) else QUALITY_LABEL
    return table.get(q, q)


def tlabel(lang: str, key: str) -> str:
    table = TARGET_LABEL_EN if is_en(lang) else TARGET_LABEL
    return table.get(key, key)


def alabel(lang: str, key: str) -> str:
    table = AUDIO_SHORT_EN if is_en(lang) else AUDIO_SHORT
    return table.get(key, key)


def audio_long(lang: str, key: str) -> str:
    table = AUDIO_LABEL_EN if is_en(lang) else AUDIO_LABEL
    return table.get(key, key)


def thint(lang: str, key: str) -> str:
    table = TARGET_HINT_EN if is_en(lang) else TARGET_HINT
    return table.get(key, key)


def human(n: float, lang: str = "fa") -> str:
    units = ("B", "KB", "MB", "GB") if is_en(lang) else ("بایت", "کیلوبایت", "مگابایت", "گیگابایت")
    for unit in units:
        if n < 1024 or unit == units[-1]:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} {units[-1]}"


def fmt_time(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def bar(pct: int, width: int = 12) -> str:
    filled = max(0, min(width, round(pct * width / 100)))
    return "█" * filled + "░" * (width - filled)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    u = update.effective_user
    db.touch_user(u.id, u.username or u.first_name)
    lang = lang_of(u.id)
    if db.count_today(u.id) >= DAILY_LIMIT_PER_USER:
        text = tr(lang,
                  f"سهمیه‌ی امروزت ({DAILY_LIMIT_PER_USER} قسمت) تمام شد. "
                  "فردا دوباره سر بزن 🙏",
                  f"You reached today's limit ({DAILY_LIMIT_PER_USER} episodes). "
                  "Come back tomorrow 🙏")
        if update.callback_query:
            await update.callback_query.answer(text, show_alert=True)
        else:
            await update.message.reply_text(text)
        return False
    return True


def main_menu(user, lang: str = None) -> InlineKeyboardMarkup:
    lang = lang or lang_of(user.id)
    pref = db.get_user(user.id) or {}
    q = pref.get("quality", "720")
    t = pref.get("target", "telegram")
    return kb([
        [InlineKeyboardButton(tr(lang, "🔎 جستجوی انیمه", "🔎 Search anime"),
                              callback_data="search")],
        [InlineKeyboardButton(tr(lang, "🔗 لینک مستقیم", "🔗 Direct link"),
                              callback_data="direct")],
        [InlineKeyboardButton(tr(lang, f"🎚 کیفیت: {qlabel(lang, q)}",
                                     f"🎚 Quality: {qlabel(lang, q)}"), callback_data="pref:q"),
         InlineKeyboardButton(tr(lang, f"📤 مقصد: {tlabel(lang, t)}",
                                     f"📤 Target: {tlabel(lang, t)}"), callback_data="pref:t")],
        [InlineKeyboardButton(tr(lang, "🕘 تاریخچه", "🕘 History"), callback_data="history"),
         InlineKeyboardButton(tr(lang, "❓ راهنما", "❓ Help"), callback_data="help")],
        [InlineKeyboardButton(tr(lang, "🌐 English", "🌐 فارسی"),
                              callback_data="lang:en" if not is_en(lang) else "lang:fa")],
    ])


def back_row(lang: str, target: str, label_fa: str = "🔙 بازگشت",
             label_en: str = "🔙 Back") -> list:
    return [InlineKeyboardButton(tr(lang, label_fa, label_en),
                                 callback_data=target)]


def results_kb(lang: str, results) -> InlineKeyboardMarkup:
    # Telegram rejects the whole message when a callback_data is longer than 64
    # bytes, and some catalog slugs are longer than that (e.g. a 60-character
    # title). Buttons therefore carry the position in ud["results"], not the slug.
    rows = [[InlineKeyboardButton(r["title"][:58], callback_data=f"an:{i}")]
            for i, r in enumerate((results or [])[:12])]
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    return kb(rows)


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


async def search_all(query: str) -> list[dict]:
    """Search both catalogs; Anikoto first because it is the most reliable to play."""
    an, errors = [], []
    # A very long title can miss the site's own search; a shorter keyword phrase
    # finds the same show, and ranking puts the exact title first anyway.
    words = [w for w in re.findall(r"[A-Za-z0-9']+", query)
             if w.lower() not in ("the", "a", "an")]
    short = " ".join(words[:5])
    queries = [query] + ([short] if short and short.lower() != query.lower() else [])
    for q in queries:
        try:
            an = await asyncio.to_thread(anikoto.search, q)
        except Exception as exc:
            log.warning("anikoto search failed: %s", exc)
            errors.append(exc)
            an = []
        if an:
            break
    mk = []
    # Search still works while episode endpoints are paused, so never skip it here.
    for q in queries:
        try:
            mk = await asyncio.to_thread(mkissa.search, q)
        except Exception as exc:
            log.warning("mkissa search failed: %s", exc)
            errors.append(exc)
            mk = []
        if mk:
            break
    out, seen = [], set()
    for item in an + mk:
        key = _title_key(item.get("title"))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    if not out and errors:
        # Both catalogs failing is different from "this anime does not exist";
        # say so instead of showing a misleading "nothing found".
        raise errors[0]
    return out[:12]


def source_for(slug: str):
    return mkissa if str(slug).startswith("mk:") else anikoto


async def show_results(q, ud, lang):
    results = ud.get("results") or []
    if not results:
        await q.edit_message_text(welcome_text(lang), parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(q.from_user, lang))
        return
    query = ud.get("query") or ""
    await q.edit_message_text(
        tr(lang, f"🔎 نتایج برای «{escape(query)}»:",
           f"🔎 Results for “{escape(query)}”:"),
        parse_mode=ParseMode.HTML, reply_markup=results_kb(lang, results))


async def show_audio(q, ud, lang):
    meta = ud.get("meta") or {}
    eps = ud.get("eps") or []
    has_sub = any(e.get("sub") for e in eps)
    has_dub = any(e.get("dub") for e in eps)
    rows = []
    if has_sub:
        rows.append([InlineKeyboardButton(
            tr(lang, "📝 زیرنویس — صدای ژاپنی + زیرنویس انگلیسی",
                "📝 Sub — Japanese audio + English subtitles"),
            callback_data="audio:sub")])
    if has_dub:
        rows.append([InlineKeyboardButton(tr(lang, "🎙 دوبله انگلیسی",
                                            "🎙 English dub"),
                                          callback_data="audio:dub")])
    if not rows:
        await q.edit_message_text(
            tr(lang, "برای این عنوان قسمت قابل‌پخشی پیدا نشد.",
               "No playable episodes found for this title."),
            reply_markup=main_menu(q.from_user, lang))
        return
    rows.append(back_row(lang, "back:results", "🔙 نتایج جستجو", "🔙 Search results"))
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    cap = tr(lang,
             f"🎬 <b>{escape(meta.get('title', ''))}</b>\n📺 {len(eps)} قسمت",
             f"🎬 <b>{escape(meta.get('title', ''))}</b>\n📺 {len(eps)} episodes")
    if meta.get("desc"):
        cap += f"\n\n{escape(meta['desc'][:350])}"
    await q.edit_message_text(cap, parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def show_qualities(q, ud, lang):
    rows = [[InlineKeyboardButton(f"🎚 {qlabel(lang, k)}", callback_data=f"q:{k}")]
            for k in QUALITIES]
    rows.append(back_row(lang, "back:kind", "🔙 نوع فایل", "🔙 File type"))
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    text = tr(lang, f"قسمت {ud.get('episode')} — کیفیت را انتخاب کن:",
              f"Episode {ud.get('episode')} — choose the quality:")
    if X265 and encoder.configured():
        text += tr(
            lang,
            "\n\n🧬 در مرحله‌ی بعد بین <b>x265 (کم‌حجم‌تر، ولی انکود می‌گیرد)</b> و "
            "<b>x264 (سریع، بدون انکود)</b> انتخاب می‌کنی.",
            "\n\n🧬 Next you choose <b>x265 (smaller, but needs encoding)</b> or "
            "<b>x264 (fast, no encoding)</b>.")
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def show_codec(q, ud, lang):
    rows = []
    if X265 and encoder.configured():
        rows.append([InlineKeyboardButton(
            tr(lang, "🧬 x265 — کم‌حجم‌تر (کمی طول می‌کشد)",
               "🧬 x265 — smaller (takes a little time)"),
            callback_data="c:x265")])
        rows.append([InlineKeyboardButton(
            tr(lang, "⚡ x264 — سریع، بدون انکود",
               "⚡ x264 — fast, no encoding"),
            callback_data="c:x264")])
    else:
        rows.append([InlineKeyboardButton(
            tr(lang, "⚡ x264 — بدون انکود", "⚡ x264 — no encoding"),
            callback_data="c:x264")])
    rows.append(back_row(lang, "back:quality", "🔙 کیفیت", "🔙 Quality"))
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    text = tr(lang,
              f"قسمت {ud.get('episode')} — کدک ویدیو را انتخاب کن:"
              "\n\n🧬 <b>x265</b>: معمولاً ۲۰ تا ۵۰ درصد کم‌حجم‌تر با همان کیفیت "
              "دیداری؛ ساختش روی گیت‌هاب چند دقیقه طول می‌کشد."
              "\n⚡ <b>x264</b>: همان فایل منبع بدون بازسازی؛ چند لحظه‌ای آماده می‌شود "
              "ولی حجم بیشتر است.",
              f"Episode {ud.get('episode')} — choose the video codec:"
              "\n\n🧬 <b>x265</b>: typically 20–50% smaller at the same visual "
              "quality; encoding it on GitHub takes a few minutes."
              "\n⚡ <b>x264</b>: the source file delivered as-is; ready almost "
              "instantly but larger.")
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def show_targets(q, ud, lang):
    rows = [[InlineKeyboardButton(f"📤 {tlabel(lang, k)} — {thint(lang, k)}",
                                  callback_data=f"to:{k}")]
            for k in TARGET_LABEL]
    rows.append(back_row(lang, "back:codec", "🔙 کدک", "🔙 Codec"))
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    await q.edit_message_text(tr(lang, "کجا برایت بفرستم؟", "Where should I send it?"),
                              reply_markup=kb(rows))


def welcome_text(lang: str) -> str:
    if is_en(lang):
        return (
            "🎌 <b>Anime downloader</b>\n\n"
            "Search for a show, pick the <b>subbed</b> or <b>dubbed</b> version, "
            "choose an episode and quality, then say where to send it:\n\n"
            "📥 <b>Telegram</b> — the file right in this chat (up to 50 MB; bigger "
            "episodes arrive as complete lossless parts)\n"
            "☁️ <b>Google Drive</b> — one single-file download link\n"
            "🐙 <b>GitHub</b> — a permanent archive\n\n"
            "You choose the codec for each episode: <b>x265 (HEVC)</b> is much "
            "smaller but is encoded on GitHub (a few minutes), while <b>x264</b> is "
            "the source delivered almost instantly. The full English dialogue "
            "subtitle is embedded as a soft track you can switch on and off."
        )
    return (
        "🎌 <b>ربات دانلود انیمه</b>\n\n"
        "یک انیمه را جستجو کن، نسخه‌ی <b>زیرنویس</b> یا <b>دوبله</b> را انتخاب کن، "
        "قسمت و کیفیت را بزن و بگو کجا برایت بفرستم:\n\n"
        "📥 <b>تلگرام</b> — فایل مستقیم در چت (تا ۵۰ مگابایت؛ بزرگ‌تر به‌صورت "
        "بخش‌های کامل و بدون افت کیفیت)\n"
        "☁️ <b>گوگل درایو</b> — یک لینک تک‌فایل\n"
        "🐙 <b>گیت‌هاب</b> — آرشیو همیشگی\n\n"
        "کدک را خودت انتخاب می‌کنی: <b>x265 (HEVC)</b> حجم را خیلی کم می‌کند ولی روی "
        "گیت‌هاب انکود می‌شود (چند دقیقه)، و <b>x264</b> همان فایل منبع است که تقریباً "
        "فوری آماده می‌شود. زیرنویس کامل دیالوگ انگلیسی هم به‌صورت softsub داخل فایل "
        "قرار می‌گیرد."
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.touch_user(update.effective_user.id, update.effective_user.username)
    context.user_data.clear()
    lang = lang_of(update.effective_user.id)
    await update.message.reply_text(welcome_text(lang), parse_mode=ParseMode.HTML,
                                    reply_markup=main_menu(update.effective_user, lang))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(update.effective_user.id)
    if is_en(lang):
        text = (
            "<b>How to use</b>\n\n"
            "1️⃣ Send the anime name (English works best)\n"
            "2️⃣ Pick the title\n"
            "3️⃣ Choose sub or dub\n"
            "4️⃣ Pick an episode\n"
            "5️⃣ Choose “Video + subtitles” or “Subtitles only”\n"
            "6️⃣ Pick 480p or 720p, then x265 (smaller, encoded) or x264 (fast)\n"
            "7️⃣ Pick a target and press Start\n\n"
            "<b>About Telegram</b>\n"
            "Telegram does not let bots upload more than 50 MB. Files up to 50 MB "
            "arrive right in this chat; bigger episodes arrive as complete "
            "lossless parts, and each part says which part it is. Only the episode "
            "itself is encoded once (to x265); splitting copies the streams, so no "
            "scene is cut out. For one single file, pick Google Drive or GitHub.\n\n"
            "<b>Commands</b>\n"
            "/start — main menu\n"
            "/history — recent downloads\n"
            "/settings — defaults\n"
            "/language — فارسی / English\n"
            "/cancel — cancel the current step\n\n"
            "You can also send a direct m3u8 link."
        )
    else:
        text = (
            "<b>راهنمای استفاده</b>\n\n"
            "1️⃣ نام انیمه را بفرست (انگلیسی بهتر جواب می‌دهد)\n"
            "2️⃣ عنوان را انتخاب کن\n"
            "3️⃣ زیرنویس یا دوبله را بزن\n"
            "4️⃣ قسمت را انتخاب کن\n"
            "5️⃣ «ویدیو + زیرنویس» یا «فقط زیرنویس» را انتخاب کن\n"
            "6️⃣ کیفیت ۴۸۰p یا ۷۲۰p را بزن، بعد x265 (کم‌حجم، با انکود) یا x264 (سریع)\n"
            "7️⃣ مقصد را انتخاب کن و «شروع» را بزن\n\n"
            "<b>نکته‌ی مهم درباره‌ی تلگرام</b>\n"
            "تلگرام به ربات‌ها اجازه نمی‌دهد فایل بیشتر از ۵۰ مگابایت آپلود کنند. "
            "فایل‌های تا ۵۰ مگابایت مستقیم در چت می‌آیند؛ قسمت‌های بزرگ‌تر به‌صورت "
            "<b>بخش‌های کامل و بدون افت کیفیت</b> فرستاده می‌شوند و روی هر بخش نوشته "
            "شده کدام قسمت از چند قسمت است. خود قسمت یک‌بار به x265 تبدیل می‌شود و "
            "بخش‌بندی فقط کپی است؛ پس هیچ صحنه‌ای حذف نمی‌شود. اگر <b>یک فایل "
            "یکپارچه</b> می‌خواهی، مقصد گوگل درایو یا گیت‌هاب را انتخاب کن.\n\n"
            "<b>دستورها</b>\n"
            "/start — منوی اصلی\n"
            "/history — دانلودهای اخیر\n"
            "/settings — کیفیت و مقصد پیش‌فرض\n"
            "/language — فارسی / English\n"
            "/cancel — لغو مرحله‌ی فعلی\n\n"
            "می‌توانی لینک مستقیم m3u8 یا صفحه‌ی ویدیو هم بفرستی تا خودم بگیرم."
        )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(update.effective_user.id)
    rows = db.user_history(update.effective_user.id, 20)
    if not rows:
        await update.message.reply_text(tr(lang, "هنوز چیزی دانلود نکرده‌ای.",
                                           "Nothing downloaded yet."),
                                        reply_markup=main_menu(update.effective_user, lang))
        return
    lines = [tr(lang, "<b>🕘 دانلودهای اخیر</b>", "<b>🕘 Recent downloads</b>")]
    links = []
    for r in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
        lines.append(
            f"\n🎬 <b>{escape(r['anime'])}</b> — "
            f"{tr(lang, 'قسمت', 'E')} {r['episode']}\n"
            f"   {alabel(lang, r['audio'])} • {r['quality']} • "
            f"{tlabel(lang, r['target'])} • {when}")
        if r.get("link"):
            lines.append(f"   {r['link']}")
            links.append([InlineKeyboardButton(
                f"🔗 {escape(r['anime'])[:24]} E{r['episode']}", url=r["link"])])
    rows_kb = links[:5] + [[InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                callback_data="menu")]]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                    reply_markup=kb(rows_kb))


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(update.effective_user.id)
    pref = db.get_user(update.effective_user.id) or {}
    q = pref.get("quality", "720")
    t = pref.get("target", "telegram")
    big = tr(lang, "فعال ✅", "on ✅") if tguser.configured() else tr(lang, "غیرفعال", "off")
    rows = [
        [InlineKeyboardButton(tr(lang, "🎚 تغییر کیفیت", "🎚 Change quality"),
                              callback_data="pref:q")],
        [InlineKeyboardButton(tr(lang, "📤 تغییر مقصد", "📤 Change target"),
                              callback_data="pref:t")],
        [InlineKeyboardButton(tr(lang, "🌐 English", "🌐 فارسی"),
                              callback_data="lang:en" if not is_en(lang) else "lang:fa")],
    ]
    if update.effective_user.id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(
            tr(lang, f"🚀 ارسال تک‌فایل (۲GB): {big}", f"🚀 Single file (2GB): {big}"),
            callback_data="login")])
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منوی اصلی", "🏠 Main menu"),
                                      callback_data="menu")])
    await update.message.reply_text(
        tr(lang,
           f"⚙️ <b>پیش‌فرض‌ها</b>\n\nکیفیت: {qlabel(lang, q)}\n"
           f"مقصد: {tlabel(lang, t)}\nارسال تک‌فایل: {big}",
           f"⚙️ <b>Defaults</b>\n\nQuality: {qlabel(lang, q)}\n"
           f"Target: {tlabel(lang, t)}\nSingle file: {big}"),
        parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def cmd_language(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(update.effective_user.id)
    rows = [
        [InlineKeyboardButton("🇮🇷 فارسی", callback_data="lang:fa")],
        [InlineKeyboardButton("🇬🇧 English", callback_data="lang:en")],
        [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"), callback_data="menu")],
    ]
    await update.message.reply_text(tr(lang, "زبان ربات را انتخاب کن:",
                                       "Choose the bot language:"), reply_markup=kb(rows))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(update.effective_user.id)
    context.user_data.clear()
    stopped = _cancel_user_job(update.effective_user.id)
    if stopped:
        await update.message.reply_text(
            tr(lang, "🛑 دانلود لغو شد و هیچ تلاش دوباره‌ای انجام نمی‌شود.",
                "🛑 Download cancelled; no further retries will run."),
            reply_markup=main_menu(update.effective_user, lang))
        return
    await update.message.reply_text(tr(lang, "لغو شد.", "Cancelled."),
                                    reply_markup=main_menu(update.effective_user, lang))


def _cancel_user_job(user_id: int) -> bool:
    """Stop the user's in-flight job, retries included. Returns True if one ran."""
    task = _JOB_TASKS.pop(user_id, None)
    if not task or task.done():
        return False
    # The flag stops ffmpeg children running in worker threads; the cancel stops
    # the async side and any pending retry timer.
    name = task.get_name() or ""
    job_id = 0
    if name.startswith("job:"):
        job_id = int(name.split(":", 1)[1])
        downloader.request_cancel(job_id)
        try:
            db.update_job(job_id, status="cancelled", error="cancelled by user",
                          finished_at=int(time.time()))
        except Exception:
            pass
    task.cancel()
    if job_id:
        # Delete the partial download only once the task (and any worker-thread
        # child) has really stopped, so nothing recreates the folder afterwards.
        async def _after():
            try:
                await task
            except BaseException:
                pass
            await asyncio.to_thread(downloader.cleanup_job_dir, job_id)
        try:
            asyncio.create_task(_after())
        except Exception:
            pass
    return True


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    s = db.stats()
    await update.message.reply_text(
        f"کاربران: {s['users']}\nکارها: {s['jobs']}\nموفق: {s['done']}")


LOGIN_INTRO = (
    "<b>🚀 فعال‌سازی ارسال تک‌فایل (تا ۲ گیگابایت)</b>\n\n"
    "تلگرام به ربات‌ها اجازه نمی‌دهد فایل بیشتر از ۵۰ مگابایت بفرستند. با این "
    "تنظیم یک‌باره، فایل‌های بزرگ با حساب خودت و به‌صورت <b>یک فایل کامل</b> "
    "فرستاده می‌شوند (بدون بخش‌بندی).\n\n"
    "<b>مرحله ۱ از ۴ — api_id</b>\n"
    "1. به نشانی <code>my.telegram.org</code> برو و با شماره‌ی خودت وارد شو.\n"
    "2. «API development tools» را بزن.\n"
    "3. یک اپ بساز (اسم و پلتفرم را هرچه بود بگذار).\n"
    "4. عدد <b>App api_id</b> را همین‌جا بفرست.\n\n"
    "🔒 این اطلاعات فقط در دیتابیس خودت (گوگل درایو خصوصی) ذخیره می‌شود."
)


def _login_input_ok(step: str, text: str) -> bool:
    """Only accept input that matches the current login step."""
    if step == "id":
        return bool(text) and text.isdigit()
    if step == "hash":
        return bool(re.fullmatch(r"[0-9a-fA-F]{20,80}", text))
    if step == "phone":
        return bool(re.fullmatch(r"\+?\d{6,18}", re.sub(r"[\s\-()]", "", text)))
    return True


async def begin_login(chat_id, context, via_button=False):
    context.user_data["login_step"] = "id"
    await context.bot.send_message(
        chat_id, LOGIN_INTRO, parse_mode=ParseMode.HTML,
        reply_markup=kb([[InlineKeyboardButton("✖️ لغو / Cancel",
                                               callback_data="cancel_login")]]))


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    if tguser.configured():
        try:
            name = await tguser.whoami()
        except Exception:
            name = "?"
        await update.message.reply_text(
            f"✅ ارسال تک‌فایل فعال است (حساب: {escape(str(name))}).\n"
            "برای غیرفعال کردن: /logout")
        return
    await begin_login(update.effective_chat.id, context)


async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    context.user_data.pop("login_step", None)
    try:
        await tguser.logout()
    except Exception as exc:
        log.warning("logout failed: %s", exc)
        db.cache_set("tg_session", "")
    await update.message.reply_text("ارسال تک‌فایل غیرفعال شد؛ از این به بعد فایل‌ها "
                                    "در صورت نیاز چند بخش می‌شوند.")


async def handle_login_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    step = ud.get("login_step")
    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id

    async def scrub():
        try:
            await update.message.delete()
        except Exception:
            pass

    try:
        if step == "id":
            if not text.isdigit():
                await update.message.reply_text("api_id فقط عدد است. دوباره بفرست.")
                return
            ud["api_id"] = text
            ud["login_step"] = "hash"
            await update.message.reply_text(
                "<b>مرحله ۲ از ۴ — api_hash</b>\n"
                "همان صفحه، رشته‌ی ۳۲ کاراکتری <b>App api_hash</b> را بفرست.",
                parse_mode=ParseMode.HTML)
            return

        if step == "hash":
            if len(text) < 20:
                await update.message.reply_text("api_hash کوتاه است. دوباره بفرست.")
                return
            ud["api_hash"] = text
            ud["login_step"] = "phone"
            await scrub()
            await update.message.reply_text(
                "<b>مرحله ۳ از ۴ — شماره‌ی موبایل</b>\n"
                "شماره‌ای که با آن در تلگرام حساب داری، با کد کشور، مثلاً:\n"
                "<code>+989121234567</code>",
                parse_mode=ParseMode.HTML)
            return

        if step == "phone":
            await scrub()
            await update.message.reply_text("⏳ کد ورود را برایت می‌فرستم...")
            await tguser.start_login(ud["api_id"], ud["api_hash"], text)
            ud["login_step"] = "code"
            await context.bot.send_message(
                chat_id,
                "<b>مرحله ۴ از ۴ — کد ورود</b>\n"
                "تلگرام همین حالا یک کد ۵ رقمی برایت فرستاد. کد را همین‌جا بفرست "
                "(اگر رمز دومرحله‌ای داری، بعد از کد آن را می‌پرسم).",
                parse_mode=ParseMode.HTML)
            return

        if step == "code":
            await scrub()
            done = await tguser.submit_code(text)
            if not done:
                ud["login_step"] = "password"
                await context.bot.send_message(
                    chat_id,
                    "🔐 رمز دومرحله‌ای (Two-Step Verification) حسابت را بفرست.\n"
                    "بعد از ارسال، پیامت پاک می‌شود.")
                return
            await finish_login(update, context)
            return

        if step == "password":
            await scrub()
            await tguser.submit_password(text)
            await finish_login(update, context)
            return
    except Exception as exc:
        log.warning("login step %s failed: %s", step, exc)
        ud.pop("login_step", None)
        await tguser.cancel_login()
        await context.bot.send_message(
            chat_id,
            f"ورود انجام نشد: <code>{escape(str(exc)[:200])}</code>\n\n"
            "اگر کد اشتباه بود یا منقضی شد، دوباره /login را بزن.",
            parse_mode=ParseMode.HTML)


async def finish_login(update, context):
    context.user_data.pop("login_step", None)
    name = "?"
    try:
        name = await tguser.whoami()
    except Exception:
        pass
    await context.bot.send_message(
        update.effective_chat.id,
        f"✅ فعال شد! از این به بعد فایل‌های بزرگ به‌صورت <b>یک فایل کامل</b> "
        f"فرستاده می‌شوند (حساب: <b>{escape(str(name))}</b>).\n\n"
        "🏠 /start",
        parse_mode=ParseMode.HTML)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    ud = context.user_data
    uid = update.effective_user.id
    lang = lang_of(uid)
    ud["lang"] = lang

    if data == "cancel":
        stopped = _cancel_user_job(uid)
        try:
            await q.edit_message_text(
                tr(lang,
                   "🛑 دانلود لغو شد. هیچ تلاش دوباره‌ای انجام نمی‌شود.",
                   "🛑 Download cancelled. No further retries will run.")
                if stopped else tr(lang, "چیزی برای لغو نبود.", "Nothing was running."),
                reply_markup=main_menu(update.effective_user, lang))
        except Exception:
            pass
        return

    if data.startswith("lang:"):
        new = "en" if data.split(":")[1].startswith("en") else "fa"
        db.set_pref(uid, "lang", new)
        ud["lang"] = new
        await q.edit_message_text(welcome_text(new), parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user, new))
        return

    if data == "menu":
        await q.edit_message_text(welcome_text(lang), parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user, lang))
        return

    if data == "login":
        if uid not in ADMIN_IDS:
            return
        if tguser.configured():
            await q.edit_message_text(
                tr(lang, "✅ ارسال تک‌فایل فعال است. برای غیرفعال کردن /logout را بزن.",
                    "✅ Single-file mode is on. Use /logout to turn it off."),
                reply_markup=main_menu(update.effective_user, lang))
            return
        await begin_login(q.message.chat_id, context)
        return

    if data == "cancel_login":
        ud.pop("login_step", None)
        try:
            await tguser.cancel_login()
        except Exception:
            pass
        await q.edit_message_text(
            tr(lang, "ورود تک‌فایل لغو شد. جستجو را ادامه بده.",
                "Single-file login cancelled. You can search again."),
            reply_markup=main_menu(update.effective_user, lang))
        return

    if data == "search":
        ud["mode"] = "search"
        await q.edit_message_text(
            tr(lang, "🔎 نام انیمه را بفرست. (انگلیسی نتیجه‌ی بهتری می‌دهد)",
                "🔎 Send the anime name (English works best)."),
            reply_markup=kb([back_row(lang, "menu", "🏠 منو", "🏠 Menu")]))
        return

    if data == "direct":
        ud["mode"] = "direct"
        await q.edit_message_text(
            tr(lang, "🔗 لینک مستقیم ویدیو یا m3u8 را بفرست.",
                "🔗 Send a direct video or m3u8 link."),
            reply_markup=kb([back_row(lang, "menu", "🏠 منو", "🏠 Menu")]))
        return

    if data == "help":
        await q.edit_message_text(
            tr(lang,
               "برای شروع «جستجوی انیمه» را بزن، بعد نسخه، قسمت، کیفیت و مقصد را "
               "انتخاب کن.\n\n📥 تلگرام: تا ۵۰ مگابایت در چت؛ بزرگ‌تر به‌صورت بخش‌های "
               "کامل و بدون افت کیفیت\n☁️ گوگل درایو: یک لینک تک‌فایل\n🐙 گیت‌هاب: "
               "لینک آرشیو با نام کامل فارسی/انگلیسی\n\nزیرنویس انگلیسی در همه‌ی "
               "حالت‌ها داخل خود فایل (softsub) است.",
               "Press “Search anime”, then pick version, episode, quality and "
               "target.\n\n📥 Telegram: up to 50 MB in the chat; bigger episodes as "
               "complete lossless parts\n☁️ Google Drive: one single-file link\n"
               "🐙 GitHub: archive link with the full file name\n\nThe English "
               "subtitle is embedded in the file (softsub)."),
            parse_mode=ParseMode.HTML, reply_markup=main_menu(update.effective_user, lang))
        return

    if data == "history":
        rows = db.user_history(uid, 10)
        if not rows:
            await q.edit_message_text(tr(lang, "هنوز چیزی دانلود نکرده‌ای.",
                                         "Nothing downloaded yet."),
                                      reply_markup=main_menu(update.effective_user, lang))
            return
        txt = [tr(lang, "<b>🕘 دانلودهای اخیر</b>", "<b>🕘 Recent downloads</b>")]
        links = []
        for r in rows:
            txt.append(f"• {escape(r['anime'])} — "
                       f"{tr(lang, 'قسمت', 'E')} {r['episode']} "
                       f"({alabel(lang, r['audio'])})")
            if r.get("link"):
                txt.append(f"   {r['link']}")
                links.append([InlineKeyboardButton(
                    f"🔗 {escape(r['anime'])[:24]} E{r['episode']}", url=r["link"])])
        rows_kb = links[:10] + [[InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                      callback_data="menu")]]
        await q.edit_message_text("\n".join(txt), parse_mode=ParseMode.HTML,
                                  disable_web_page_preview=True,
                                  reply_markup=kb(rows_kb))
        return

    if data == "pref:q":
        rows = [[InlineKeyboardButton(f"🎚 {qlabel(lang, k)}", callback_data=f"setq:{k}")]
                for k in QUALITIES]
        rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                          callback_data="menu")])
        await q.edit_message_text(tr(lang, "کیفیت پیش‌فرض را انتخاب کن:",
                                     "Choose the default quality:"), reply_markup=kb(rows))
        return

    if data == "pref:t":
        rows = [[InlineKeyboardButton(f"📤 {tlabel(lang, k)} — {thint(lang, k)}",
                                      callback_data=f"sett:{k}")]
                for k in TARGET_LABEL]
        rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                          callback_data="menu")])
        await q.edit_message_text(tr(lang, "مقصد پیش‌فرض را انتخاب کن:",
                                     "Choose the default target:"), reply_markup=kb(rows))
        return

    if data.startswith("setq:"):
        db.set_pref(uid, "quality", data.split(":")[1])
        await q.edit_message_text(tr(lang, "ذخیره شد ✅", "Saved ✅"),
                                  reply_markup=main_menu(update.effective_user, lang))
        return

    if data.startswith("sett:"):
        db.set_pref(uid, "target", data.split(":")[1])
        await q.edit_message_text(tr(lang, "ذخیره شد ✅", "Saved ✅"),
                                  reply_markup=main_menu(update.effective_user, lang))
        return

    if data.startswith("an:") or data.startswith("anime:"):
        # "an:<index>" is what current buttons send; "anime:<slug>" keeps old
        # messages in a chat working.
        ref = data.split(":", 1)[1]
        if data.startswith("an:") and ref.isdigit():
            results = ud.get("results") or []
            index = int(ref)
            if index >= len(results):
                await q.edit_message_text(
                    tr(lang, "این نتیجه قدیمی است؛ دوباره جستجو کن.",
                       "That result is stale; please search again."),
                    reply_markup=main_menu(update.effective_user, lang))
                return
            slug = results[index]["slug"]
        else:
            slug = ref
        ud["slug"] = slug
        await q.edit_message_text(tr(lang, "⏳ در حال دریافت قسمت‌ها...",
                                     "⏳ Loading episodes..."))
        try:
            src = source_for(slug)
            # The search card already knows the site's numeric anime id, so the
            # episode list can be fetched while the title page is still loading.
            hint = ""
            if data.startswith("an:") and ref.isdigit():
                hint = (ud.get("results") or [{}])[index].get("ani_id") or ""
            if hint:
                meta, eps = await asyncio.gather(
                    asyncio.to_thread(src.anime_meta, slug, hint),
                    asyncio.to_thread(src.episodes, hint))
            else:
                meta = await asyncio.to_thread(src.anime_meta, slug)
                eps = await asyncio.to_thread(src.episodes, meta["ani_id"])
        except Exception as exc:
            await q.edit_message_text(
                tr(lang, f"دریافت این عنوان ممکن نشد:\n{str(exc)[:120]}",
                   f"Could not load this title:\n{str(exc)[:120]}"),
                reply_markup=main_menu(update.effective_user, lang))
            return
        ud["meta"] = meta
        ud["eps"] = eps
        await show_audio(q, ud, lang)
        return

    if data == "back:results":
        await show_results(q, ud, lang)
        return

    if data == "back:audio":
        if not ud.get("meta"):
            await q.edit_message_text(welcome_text(lang), parse_mode=ParseMode.HTML,
                                      reply_markup=main_menu(update.effective_user, lang))
            return
        await show_audio(q, ud, lang)
        return

    if data == "back:eps":
        nums = ud.get("ep_list") or []
        if not nums:
            await show_audio(q, ud, lang)
            return
        try:
            idx = nums.index(int(ud.get("episode") or nums[0]))
        except ValueError:
            idx = 0
        await show_episodes(q, ud, idx // 24)
        return

    if data == "back:kind":
        await ask_kind(q, ud)
        return

    if data == "back:quality":
        await show_qualities(q, ud, lang)
        return

    if data == "back:codec":
        await show_codec(q, ud, lang)
        return

    if data == "back:target":
        if ud.get("kind") == "srt":
            await ask_kind(q, ud)
        else:
            await show_targets(q, ud, lang)
        return

    if data.startswith("audio:"):
        audio = data.split(":")[1]
        ud["audio"] = audio
        eps = [e for e in ud.get("eps", []) if e.get(audio)]
        if not eps:
            await q.edit_message_text(
                tr(lang, "این نسخه قسمتی ندارد.", "This version has no episodes."),
                reply_markup=main_menu(update.effective_user, lang))
            return
        ud["ep_list"] = [e["num"] for e in eps]
        await show_episodes(q, ud, 0)
        return

    if data.startswith("eppage:"):
        await show_episodes(q, ud, int(data.split(":")[1]))
        return

    if data.startswith("ep:"):
        if not ud.get("meta"):
            await q.edit_message_text(
                tr(lang, "این گفتگو منقضی شده. /start را بزن.",
                    "This menu expired. Send /start."),
                reply_markup=main_menu(update.effective_user, lang))
            return
        ud["episode"] = int(data.split(":")[1])
        await ask_kind(q, ud)
        return

    if data == "kind:video":
        ud["kind"] = "video"
        await show_qualities(q, ud, lang)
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
        await show_codec(q, ud, lang)
        return

    if data.startswith("c:"):
        ud["codec"] = "x264" if data.split(":")[1] == "x264" else "x265"
        if ud.get("mode") == "direct" and ud.get("direct_url"):
            ud["target"] = (db.get_user(update.effective_user.id)
                            or {}).get("target", "telegram")
            await q.edit_message_text(tr(lang, "⏳ شروع می‌کنم...", "⏳ Starting..."))
            await start_job(update, context)
            return
        await show_targets(q, ud, lang)
        return

    if data.startswith("to:"):
        ud["target"] = data.split(":")[1]
        await confirm(q, ud)
        return

    if data == "edit:back":
        if ud.get("kind") == "srt":
            await ask_kind(q, ud)
        else:
            await show_targets(q, ud, lang)
        return

    if data == "go":
        if not (ud.get("meta") or ud.get("direct_url")):
            await q.edit_message_text(
                tr(lang, "این گفتگو منقضی شده. /start را بزن.",
                    "This menu expired. Send /start."),
                reply_markup=main_menu(update.effective_user, lang))
            return
        await start_job(update, context)
        return

    if data == "next":
        await next_episode(q, ud, update.effective_user)
        return

    if data == "again":
        ud.clear()
        await q.edit_message_text(welcome_text(lang), parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user, lang))
        return


async def ask_kind(q, ud):
    lang = lang_of(q.from_user.id)
    rows = [
        [InlineKeyboardButton(tr(lang, "🎬 ویدیو + زیرنویس (softsub)",
                                "🎬 Video + subtitles (softsub)"),
                              callback_data="kind:video")],
        [InlineKeyboardButton(tr(lang, "📝 فقط زیرنویس (.srt)", "📝 Subtitles only (.srt)"),
                              callback_data="kind:srt")],
        [InlineKeyboardButton(tr(lang, "🔙 بازگشت به قسمت‌ها", "🔙 Back to episodes"),
                              callback_data="back:eps")],
    ]
    await q.edit_message_text(
        tr(lang, f"قسمت {ud.get('episode')} — چه چیزی می‌خواهی؟",
           f"Episode {ud.get('episode')} — what do you want?"), reply_markup=kb(rows))


async def next_episode(q, ud, user):
    lang = lang_of(user.id)
    eps = ud.get("ep_list") or []
    cur = int(ud.get("episode") or 0)
    nxt = next((n for n in eps if n > cur), None)
    if not nxt:
        await q.edit_message_text(
            tr(lang, "قسمت بعدی در این نسخه موجود نیست.",
               "There is no next episode in this version."),
            reply_markup=kb([[InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                   callback_data="menu")]]))
        return
    ud["episode"] = nxt
    await ask_kind(q, ud)


async def show_episodes(q, ud, page: int):
    lang = lang_of(q.from_user.id)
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
        nav.append(InlineKeyboardButton("◀️", callback_data=f"eppage:{page-1}"))
    nav.append(InlineKeyboardButton(f"{page+1} / {pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"eppage:{page+1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton(tr(lang, "🔙 صدا / نسخه", "🔙 Audio / version"),
                                      callback_data="back:audio"),
                 InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                      callback_data="menu")])
    meta = ud.get("meta", {})
    await q.edit_message_text(
        f"<b>{escape(meta.get('title', ''))}</b> — "
        f"{alabel(lang, ud.get('audio', 'sub'))}\n"
        f"{tr(lang, 'قسمت را انتخاب کن:', 'Choose an episode:')}",
        parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def confirm(q, ud):
    lang = lang_of(q.from_user.id)
    meta = ud.get("meta", {})
    kind = ud.get("kind", "video")
    lines = [
        tr(lang, "🧾 <b>خلاصه‌ی سفارش</b>", "🧾 <b>Order summary</b>"),
        "",
        f"🎬 <b>{escape(meta.get('title', '?'))}</b>",
        tr(lang, f"🔢 قسمت {ud.get('episode')}", f"🔢 Episode {ud.get('episode')}"),
        f"🗣 {audio_long(lang, ud.get('audio'))}",
    ]
    if kind == "srt":
        lines.append(tr(lang, "📝 فقط زیرنویس انگلیسی (.srt) → تلگرام",
                        "📝 English subtitles only (.srt) → Telegram"))
    else:
        codec = ud.get("codec", "x265")
        lines.append(tr(lang, f"🎚 کیفیت: {qlabel(lang, ud.get('quality'))}",
                        f"🎚 Quality: {qlabel(lang, ud.get('quality'))}"))
        lines.append(tr(lang, f"🧬 کدک: {codec}", f"🧬 Codec: {codec}"))
        lines.append(tr(lang, f"📤 مقصد: {tlabel(lang, ud.get('target'))}",
                        f"📤 Target: {tlabel(lang, ud.get('target'))}"))
        lines.append("")
        if codec == "x265":
            lines.append(tr(lang,
                            "ویدیو روی GitHub Actions یک‌بار به x265 تبدیل و زیرنویس کامل "
                            "دیالوگ انگلیسی به‌صورت softsub داخلش قرار می‌گیرد؛ صدا دست "
                            "نمی‌خورد.",
                            "The video is encoded once to x265 on GitHub Actions and the "
                            "full English dialogue subtitle is embedded as a soft track; "
                            "the audio is untouched."))
        else:
            lines.append(tr(lang,
                            "ویدیو بدون بازسازی (همان کیفیت منبع) و با زیرنویس کامل "
                            "دیالوگ انگلیسی به‌صورت softsub تحویل می‌شود؛ سریع آماده می‌شود.",
                            "The video is delivered without re-encoding (the source "
                            "quality) with the full English dialogue subtitle as a soft "
                            "track; it is ready quickly."))
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML,
                              reply_markup=kb([
                                  [InlineKeyboardButton(
                                      tr(lang, "🚀 شروع دانلود", "🚀 Start download"),
                                      callback_data="go")],
                                  [InlineKeyboardButton(
                                      tr(lang, "✏️ تغییر انتخاب", "✏️ Change selection"),
                                      callback_data="edit:back")],
                                  [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                        callback_data="menu")],
                              ]))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    text = (update.message.text or "").strip()
    # A half-finished single-file login must never swallow a normal message:
    # only input that actually looks like api_id/api_hash/phone continues it.
    if ud.get("login_step"):
        if _login_input_ok(ud["login_step"], text):
            await handle_login_text(update, context)
            return
        ud.pop("login_step", None)
        try:
            await tguser.cancel_login()
        except Exception:
            pass
        await update.message.reply_text(
            tr(lang_of(update.effective_user.id),
               "ورود تک‌فایل لغو شد (ورودی با مرحله‌ی ورود نمی‌خواند). "
               "حالا پیامت را به‌عنوان جستجو پردازش می‌کنم…",
               "Single-file login cancelled (that input did not match the login "
               "step). Treating your message as a search…"))
    if not await guard(update, context):
        return
    lang = lang_of(update.effective_user.id)
    ud["lang"] = lang
    if not text:
        return
    mode = ud.get("mode")

    if text.startswith("http"):
        url = text.split()[0]
        if ".m3u8" in url or re.search(r"\.(mp4|mkv|webm)(\?|$)", url):
            ud.update({"mode": "direct", "direct_url": url,
                       "title": tr(lang, "لینک مستقیم", "Direct link")})
            rows = [[InlineKeyboardButton(f"🎚 {qlabel(lang, k)}", callback_data=f"dq:{k}")]
                    for k in QUALITIES]
            rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                              callback_data="menu")])
            await update.message.reply_text(
                tr(lang, "🔗 لینک شناسایی شد. کیفیت را انتخاب کن:",
                    "🔗 Link detected. Choose the quality:"),
                reply_markup=kb(rows))
            return
        ud["mode"] = "search"
        text = url

    if mode not in ("search", "direct") and len(text) < 2:
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        results = await search_all(text)
    except Exception as exc:
        await update.message.reply_text(
            tr(lang, f"جستجو ناموفق بود:\n{str(exc)[:150]}",
               f"Search failed:\n{str(exc)[:150]}"))
        return
    if not results:
        await update.message.reply_text(
            tr(lang, "چیزی پیدا نشد. املای انگلیسی یا نام دیگری را امتحان کن.",
               "Nothing found. Try the English spelling or another title."))
        return
    ud["results"] = results[:12]
    ud["query"] = text
    await update.message.reply_text(
        tr(lang, f"🔎 نتایج برای «{escape(text)}»:", f"🔎 Results for “{escape(text)}”:"),
        parse_mode=ParseMode.HTML, reply_markup=results_kb(lang, results))


async def on_direct_quality(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    lang = lang_of(update.effective_user.id)
    ud["lang"] = lang
    ud["quality"] = q.data.split(":")[1]
    if ud.get("mode") == "direct" and ud.get("direct_url"):
        await show_codec(q, ud, lang)
        return
    rows = [[InlineKeyboardButton(f"📤 {tlabel(lang, k)} — {thint(lang, k)}",
                                  callback_data=f"to:{k}")]
            for k in TARGET_LABEL]
    rows.append([InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"), callback_data="menu")])
    await q.edit_message_text(tr(lang, "کجا برایت بفرستم؟", "Where should I send it?"),
                              reply_markup=kb(rows))


async def start_job(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    ud = context.user_data
    lang = lang_of(update.effective_user.id)
    ud["lang"] = lang
    video = tr(lang, "ویدیو", "video")
    meta = ud.get("meta") or {"title": ud.get("title", video),
                              "slug": ud.get("slug", "direct")}
    kind = "video" if ud.get("mode") == "direct" else ud.get("kind", "video")
    if kind == "srt":
        ud["target"] = "telegram"
        ud["quality"] = "srt"
    ud.setdefault("codec", "x265")
    job_id = db.create_job(
        update.effective_user.id, meta.get("title", video), meta.get("slug", "direct"),
        int(ud.get("episode") or 1), ud.get("audio", "sub"),
        ud.get("quality", "720"), ud.get("target", "telegram"),
        chat_id=q.message.chat_id, message_id=q.message.message_id, kind=kind,
        codec=ud.get("codec", "x265"),
    )
    view = Progress(context.application.bot, q.message.chat_id, q.message.message_id,
                    meta, ud)
    await view.force("queued")
    _spawn_job(context.application, update.effective_user.id, job_id,
               q.message.chat_id, q.message.message_id, dict(ud), view)


def ud_from_job(job: dict) -> dict:
    return {
        "meta": {"title": job.get("anime") or "video", "slug": job.get("slug") or "direct"},
        "episode": int(job.get("episode") or 1),
        "audio": job.get("audio") or "sub",
        "quality": job.get("quality") or "720",
        "target": job.get("target") or "telegram",
        "kind": job.get("kind") or "video",
        "codec": job.get("codec") or "x265",
        "lang": lang_of(job.get("user_id") or 0),
    }


async def _retry_later(app, job_id: int, delay: int):
    """Retained for older call sites: schedule a queued job after a delay."""
    job = await asyncio.to_thread(db.get_job, job_id)
    if not job:
        return
    view = Progress(app.bot, job.get("chat_id") or 0, job.get("message_id") or 0,
                    {"title": job.get("anime") or "ویدیو"}, ud_from_job(job))
    _spawn_job(app, job["user_id"], job_id, job.get("chat_id") or 0,
               job.get("message_id") or 0, ud_from_job(job), view, delay=delay)


async def _resume_job(app, job: dict):
    view = Progress(app.bot, job["chat_id"], job.get("message_id") or 0,
                    {"title": job.get("anime") or "ویدیو"}, ud_from_job(job))
    _spawn_job(app, job["user_id"], job["id"], job["chat_id"],
               job.get("message_id") or 0, ud_from_job(job), view)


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
    thumb_path = downloader.make_thumb(path) if kind == "video" else None
    info = downloader.describe(path) if kind == "video" else {}
    for attempt in range(4):
        try:
            with open(path, "rb") as fh:
                if kind == "video":
                    thumb = open(thumb_path, "rb") if thumb_path else None
                    try:
                        return await bot.send_video(
                            chat_id, video=fh, caption=caption,
                            supports_streaming=True,
                            filename=Path(path).name,
                            thumbnail=thumb,
                            duration=int(info.get("duration") or 0) or None,
                            width=info.get("width") or None,
                            height=info.get("height") or None,
                            read_timeout=900, write_timeout=900)
                    finally:
                        if thumb:
                            thumb.close()
                return await bot.send_document(chat_id, document=fh, caption=caption,
                                               filename=Path(path).name,
                                               read_timeout=600, write_timeout=600)
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except (TimedOut, NetworkError):
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError(f"telegram upload failed: {Path(path).name}")


class Progress:
    """One message that turns into a live progress bar, then into the result card."""

    STAGES = {
        "queued": ("⏳ در صف...", "⏳ Queued..."),
        "resolving stream": ("🔎 پیدا کردن سرور...", "🔎 Finding a server..."),
        "downloaded": ("📦 دانلود کامل شد", "📦 Download complete"),
        "fetching subtitles": ("📝 دریافت زیرنویس...", "📝 Fetching subtitles..."),
        "subtitle ready": ("📝 زیرنویس آماده شد", "📝 Subtitle ready"),
        "trying a second downloader": ("🔁 تلاش با روش دوم...", "🔁 Trying a second downloader..."),
    }

    def __init__(self, bot, chat_id, message_id, meta, ud):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.lang = ud.get("lang") or "fa"
        self.en = is_en(self.lang)
        self.title = meta.get("title") or ("video" if self.en else "ویدیو")
        self.ep = int(ud.get("episode") or 1)
        self.audio = ud.get("audio") or "sub"
        self.quality = ud.get("quality") or "720"
        self.target = ud.get("target") or "telegram"
        self.stage = self._stage("queued")
        self.streams = {}
        self.t0 = time.monotonic()
        self.last = ""
        self.last_sent = 0.0

    def _t(self, fa: str, en: str) -> str:
        return en if self.en else fa

    def _stage(self, key: str) -> str:
        fa, en = self.STAGES.get(key, (key, key))
        return en if self.en else fa

    def head(self) -> str:
        return (f"🎬 <b>{escape(self.title)}</b> — "
                f"{self._t('قسمت', 'Episode')} {self.ep}\n"
                f"{alabel(self.lang, self.audio)} • {qlabel(self.lang, self.quality)}")

    def render(self, text: str):
        """Return (html, throttled). Segment counters are throttled to save rate limits."""
        throttled = False
        m = re.fullmatch(r"(video|audio) (\d+)/(\d+)", text)
        if m:
            kind, done, total = m.group(1), int(m.group(2)), int(m.group(3))
            st = self.streams.setdefault(kind, {"done": 0, "total": total,
                                                "t0": time.monotonic()})
            st["done"], st["total"] = done, total
            finished = all(s["done"] >= s["total"] for s in self.streams.values())
            self.stage = (self._t("✅ دانلود رسانه‌ها کامل شد", "✅ All media downloaded")
                          if finished
                          else self._t("⬇️ در حال دانلود...", "⬇️ Downloading..."))
            throttled = True
        elif m := re.fullmatch(r"download (\d+)/(\d+)", text):
            self.stage = self._t("⬇️ در حال دانلود...", "⬇️ Downloading...")
            throttled = True
        elif text.startswith("downloading from"):
            server = text.split("downloading from ", 1)[-1].split(" at ")[0]
            self.streams = {}
            self.stage = self._t(f"⬇️ دانلود از سرور {escape(server)}",
                                 f"⬇️ Downloading from {escape(server)}")
        elif text.startswith("retrying ("):
            self.streams = {}
            self.stage = self._t("♻️ تلاش دوباره...", "♻️ Retrying...")
        elif text.startswith("upload telegram "):
            self.streams = {}
            m = re.fullmatch(r"upload telegram (\d+)/(\d+)", text)
            if m:
                self.stage = self._t(
                    f"📤 ارسال به تلگرام — بخش {m.group(1)} از {m.group(2)}",
                    f"📤 Sending to Telegram — part {m.group(1)} of {m.group(2)}")
            throttled = True
        elif text.startswith("upload drive"):
            self.streams = {}
            pct = text.split()[-1]
            label = self._t("☁️ آپلود به گوگل درایو", "☁️ Uploading to Google Drive")
            self.stage = f"{label}\n{bar(int(pct))} {pct}%" if pct.isdigit() else f"{label}..."
            throttled = True
        elif text.startswith("upload github"):
            self.streams = {}
            pct = text.split()[-1]
            label = self._t("🐙 آپلود به گیت‌هاب", "🐙 Uploading to GitHub")
            self.stage = f"{label}\n{bar(int(pct))} {pct}%" if pct.isdigit() else f"{label}..."
            throttled = True
        elif text.startswith("upload user"):
            self.streams = {}
            pct = text.split()[-1]
            label = self._t("📤 ارسال فایل تک‌پارچه به تلگرام",
                            "📤 Sending as one single file to Telegram")
            self.stage = f"{label}\n{bar(int(pct))} {pct}%" if pct.isdigit() else f"{label}..."
            throttled = True
        elif text.startswith("x265"):
            self.streams = {}
            tail = text[4:].strip()
            if tail.startswith("downloading result"):
                pct = tail.split()[-1].rstrip("%")
                label = self._t("⬇️ دریافت فایل x265", "⬇️ Downloading the x265 file")
                self.stage = (f"{label}\n{bar(int(pct))} {pct}%"
                              if pct.isdigit() else f"{label}...")
                throttled = True
            elif tail.startswith("uploading source"):
                pct = tail.split()[-1].rstrip("%")
                label = self._t("⬆️ آپلود فایل برای انکود x265",
                                "⬆️ Uploading the file for x265")
                self.stage = (f"{label}\n{bar(int(pct))} {pct}%"
                              if pct.isdigit() else f"{label}...")
                throttled = True
            elif tail.endswith("min") and tail[:-3].strip().isdigit():
                mins = int(tail[:-3].strip())
                self.stage = self._t(
                    f"🧬 ساخت نسخه x265 — {mins} دقیقه گذشته...",
                    f"🧬 Encoding x265 — {mins} min elapsed...")
            elif tail == "queued on GitHub":
                self.stage = self._t("🧬 در صف انکود x265 روی گیت‌هاب...",
                                     "🧬 Queued for x265 encoding on GitHub...")
            elif tail == "retrying":
                self.stage = self._t("♻️ تلاش دوباره برای انکود x265...",
                                     "♻️ Retrying the x265 encode...")
            else:
                self.stage = self._t("🧬 آماده‌سازی انکود x265...",
                                     "🧬 Preparing the x265 encode...")
        elif text == "single file failed, sending parts":
            self.stage = self._t("📤 ارسال به‌صورت چند بخش...",
                                 "📤 Sending as several parts...")
        elif text in self.STAGES:
            self.stage = self._stage(text)
        else:
            self.stage = escape(text)

        lines = [self.head(), "", self.stage]
        elapsed = time.monotonic() - self.t0
        active_eta = None
        for kind, icon in (("video", self._t("🎞 ویدیو", "🎞 Video")),
                           ("audio", self._t("🔊 صدا", "🔊 Audio"))):
            st = self.streams.get(kind)
            if not st or not st["total"]:
                continue
            pct = st["done"] * 100 // st["total"]
            lines.append(f"{icon}  {bar(pct)}  {pct}%  ({st['done']}/{st['total']})")
            if 0 < st["done"] < st["total"]:
                rate = st["done"] / max(1e-6, time.monotonic() - st["t0"])
                if rate > 0:
                    active_eta = (st["total"] - st["done"]) / rate
        if active_eta is not None:
            lines.append(self._t(
                f"⏱ {fmt_time(elapsed)} گذشته • ≈ {fmt_time(active_eta)} مانده",
                f"⏱ {fmt_time(elapsed)} elapsed • ≈ {fmt_time(active_eta)} left"))
        elif self.streams:
            lines.append(self._t(f"⏱ زمان: {fmt_time(elapsed)}",
                                 f"⏱ Time: {fmt_time(elapsed)}"))
        return "\n".join(lines), throttled

    async def _edit(self, text: str, throttled: bool, force: bool = False):
        if not self.chat_id or not self.message_id:
            return
        now = time.monotonic()
        if not force and throttled and now - self.last_sent < 2.5:
            return
        if text == self.last:
            return
        markup = kb([[InlineKeyboardButton(
            self._t("🛑 لغو دانلود", "🛑 Cancel download"), callback_data="cancel")]])
        for attempt in range(3):
            try:
                await self.bot.edit_message_text(text, chat_id=self.chat_id,
                                                 message_id=self.message_id,
                                                 parse_mode=ParseMode.HTML,
                                                 reply_markup=markup)
                self.last = text
                self.last_sent = now
                return
            except RetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except Exception:
                return

    async def push(self, text: str):
        msg, throttled = self.render(text)
        await self._edit(msg, throttled)

    async def force(self, text: str):
        msg, _ = self.render(text)
        await self._edit(msg, False, force=True)

    async def finish(self, html: str, markup=None):
        if not self.chat_id:
            return
        if not self.message_id:
            await send_text(self.bot, self.chat_id, html, markup, preview=False)
            return
        for attempt in range(3):
            try:
                await self.bot.edit_message_text(html, chat_id=self.chat_id,
                                                 message_id=self.message_id,
                                                 parse_mode=ParseMode.HTML,
                                                 reply_markup=markup,
                                                 disable_web_page_preview=True)
                return
            except RetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except Exception:
                if markup:
                    await send_text(self.bot, self.chat_id, html, markup,
                                    preview=False)
                return


def codec_label(name: str) -> str:
    return {"h264": "H.264", "hevc": "HEVC", "vp9": "VP9", "av1": "AV1"}.get(
        (name or "").lower(), (name or "").upper())


def details_card(res, ud, kind, parts=None, link=None, target=None, note="") -> str:
    lang = ud.get("lang") or "fa"
    en = is_en(lang)
    title = escape(ud.get("meta", {}).get("title")
                   or ("video" if en else "ویدیو"))
    lines = [tr(lang, "✅ <b>آماده شد</b>", "✅ <b>Ready</b>"), "",
             f"🎬 <b>{title}</b> — {tr(lang, 'قسمت', 'Episode')} {ud.get('episode')}"]
    if kind == "srt":
        lines.append(tr(lang, "📝 زیرنویس انگلیسی (.srt)",
                        "📝 English subtitle (.srt)"))
    else:
        target = target or ud.get("target") or "telegram"
        lines.append(f"🗣 {audio_long(lang, ud.get('audio'))}")
        q = str(res.get("quality") or ud.get("quality") or "720")
        qkey = {"480p": "480", "720p": "720"}.get(q, q)
        lines.append(f"🎚 {tr(lang, 'کیفیت', 'Quality')}: {qlabel(lang, qkey)}")
        info = downloader.describe(res["path"]) if res.get("path") else {}
        if info.get("width"):
            lines.append(f"📺 {info['width']}×{info['height']} • "
                         f"{codec_label(info.get('vcodec'))}")
        if info.get("duration"):
            lines.append(f"⏱ {fmt_time(info['duration'])}")
        lines.append(f"💾 {human(res.get('size') or info.get('size') or 0, lang)}")
        if info.get("acodec") == "":
            lines.append(tr(lang, "⚠️ بدون صدا", "⚠️ No audio"))
        delivered = tlabel(lang, target)
        if parts and parts > 1:
            delivered += tr(lang, f" — {parts} بخش", f" — {parts} parts")
        lines.append(f"📤 {delivered}")
        soft = res.get("softsub")
        if soft is None and res.get("path"):
            soft = downloader.has_subtitle_stream(res["path"])
        if soft:
            lines.append(tr(lang, "📝 زیرنویس انگلیسی: داخل فایل (softsub)",
                            "📝 English subtitle: embedded (softsub)"))
        else:
            lines.append(tr(lang, "📝 زیرنویس انگلیسی: داخل فایل نیست",
                            "📝 English subtitle: not embedded"))
        if parts and parts > 1:
            lines.append("")
            lines.append(tr(
                lang,
                "ℹ️ تلگرام برای ربات‌ها سقف ۵۰ مگابایت دارد؛ این قسمت بدون افت کیفیت "
                "به بخش‌های پیوسته تقسیم شد و هیچ صحنه‌ای حذف نشده. برای یک فایل "
                "یکپارچه، مقصد «گوگل درایو» یا «گیت‌هاب» را انتخاب کن.",
                "ℹ️ Telegram caps bot uploads at 50 MB, so this episode was split "
                "into continuous lossless parts; no scene was removed. For one "
                "single file pick Google Drive or GitHub."))
    if link:
        lines.append("")
        lines.append(tr(lang, f"🔗 <b>لینک دانلود:</b>\n{link}",
                        f"🔗 <b>Download link:</b>\n{link}"))
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


def _release_if_terminal(job_id: int) -> None:
    """Drop the /cancel flag once the job can no longer be resumed."""
    try:
        st = (db.get_job(job_id) or {}).get("status")
        if st in ("done", "cancelled", "failed"):
            downloader.clear_cancel(job_id)
    except Exception:
        pass


async def run_job(app, user_id: int, job_id: int, chat_id: int, message_id: int,
                  ud: dict, view: Progress | None = None):
    # A retry that was cancelled during its delay must not start: the cancel flag
    # is set before the wait ends.
    if downloader.is_canceled(job_id):
        _release_if_terminal(job_id)
        return
    token = downloader.bind_job(job_id)
    try:
        await _run_job_inner(app, user_id, job_id, chat_id, message_id, ud, view)
    finally:
        downloader.unbind_job(token)
        _release_if_terminal(job_id)


async def _deliver(bot, chat_id: int, res: dict, meta: dict, ud: dict, edit, lang: str):
    """Send the finished file to the chosen target, with fast, local fallback.

    The download has already succeeded and the file is on disk, so nothing here
    may throw the job back into the download retry loop. Each target gets two
    quick attempts; if it still refuses, the episode is delivered another way
    (Telegram → GitHub → Drive, or Drive → GitHub → Telegram) so the user gets
    their file in seconds instead of a multi-minute re-download.
    """
    target = ud.get("target", "telegram")
    parts = None
    link = None
    note = ""

    async def try_drive():
        pruned = {"b": 0}
        info = await _upload_drive(res, edit, pruned)
        extra = ""
        if pruned["b"]:
            extra = tr(
                lang,
                "ℹ️ گوگل درایو پر بود، بنابراین قدیمی‌ترین قسمت‌های همین ربات "
                "خودکار پاک شدند تا این قسمت جا شود. فایل‌های دیگر حسابت دست "
                "نخورده‌اند.",
                "ℹ️ Google Drive was full, so the oldest episodes this bot had "
                "uploaded were removed automatically to make room. Nothing else "
                "in your account was touched.")
        return info.get("link"), extra

    async def try_github():
        info = await _upload_github(res, meta, ud, edit)
        return info.get("link")

    async def try_telegram():
        return await send_telegram(bot, chat_id, res, ud, on_part=edit)

    # Order the attempts: the chosen target first, then sensible fallbacks.
    order = {
        "drive": ["drive", "github", "telegram"],
        "github": ["github", "telegram", "drive"],
        "telegram": ["telegram", "github", "drive"],
    }.get(target, ["telegram"])
    # Do not waste a fallback slot on a target that is not configured at all.
    if not GITHUB_TOKEN:
        order = [c for c in order if c != "github"]
    if not GDRIVE_TOKEN_JSON:
        order = [c for c in order if c != "drive"]
    if target not in order:
        order.insert(0, target)

    last = None
    for choice in order:
        # When a target is not the one the user picked, explain the switch once.
        switch = ""
        if choice != target:
            if choice == "telegram":
                switch = tr(
                    lang,
                    f"ℹ️ مقصد انتخابی ({tlabel(lang, target)}) پاسخ نداد، بنابراین فایل "
                    "مستقیم در تلگرام فرستاده شد.",
                    f"ℹ️ The chosen destination ({tlabel(lang, target)}) did not "
                    "respond, so the file was sent here in Telegram instead.")
            elif choice == "github":
                switch = tr(
                    lang,
                    f"ℹ️ مقصد انتخابی ({tlabel(lang, target)}) پاسخ نداد، بنابراین این "
                    "قسمت در گیت‌هاب آرشیو شد.",
                    f"ℹ️ The chosen destination ({tlabel(lang, target)}) did not "
                    "respond, so this episode was archived on GitHub instead.")
            else:
                switch = tr(
                    lang,
                    f"ℹ️ مقصد انتخابی ({tlabel(lang, target)}) پاسخ نداد، بنابراین این "
                    "قسمت در گوگل درایو ذخیره شد.",
                    f"ℹ️ The chosen destination ({tlabel(lang, target)}) did not "
                    "respond, so this episode was saved to Google Drive instead.")
        for attempt in (1, 2):
            try:
                if choice == "drive":
                    link, extra = await try_drive()
                    note = "\n\n".join(x for x in (switch, extra, note) if x)
                    return "drive", link, None, note
                if choice == "github":
                    link = await try_github()
                    note = "\n\n".join(x for x in (switch, note) if x)
                    return "github", link, None, note
                parts = await try_telegram()
                note = "\n\n".join(x for x in (switch, note) if x)
                return "telegram", None, parts, note
            except gdrive.DriveQuotaError:
                # Drive is full with nothing left to prune: go straight on.
                last = "drive full"
                break
            except downloader.Canceled:
                raise
            except Exception as exc:
                last = exc
                log.warning("delivery to %s failed (attempt %s): %s",
                            choice, attempt, exc)
                if attempt == 1:
                    await asyncio.sleep(3)
        await edit(tr(lang, f"⚠️ {tlabel(lang, choice)} پاسخ نداد؛ روش دیگری را امتحان می‌کنم...",
                      f"⚠️ {tlabel(lang, choice)} did not respond; trying another way..."))
    raise RuntimeError(f"delivery failed: {last}")


async def _run_job_inner(app, user_id: int, job_id: int, chat_id: int, message_id: int,
                         ud: dict, view: Progress | None = None):
    bot = app.bot
    lang = ud.get("lang") or lang_of(user_id)
    ud["lang"] = lang
    meta = ud.get("meta") or {"title": ud.get("title") or tr(lang, "ویدیو", "video"),
                              "slug": ud.get("slug") or "direct"}
    if view is None:
        view = Progress(bot, chat_id, message_id, meta, ud)

    async def edit(text):
        await view.push(text)

    try:
        db.update_job(job_id, status="running", chat_id=chat_id, message_id=message_id)
        job = db.get_job(job_id) or {}

        kind = ud.get("kind", "video")
        res = None
        keep = job.get("file_path")
        want_hevc = ud.get("codec", "x265") == "x265" and X265 and kind == "video"
        if (keep and want_hevc
                and (downloader.describe(keep).get("vcodec") or "").lower() != "hevc"):
            # A file cached by an older version is H.264: never deliver it as x265.
            keep = None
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
            if kind == "video":
                res["softsub"] = downloader.has_subtitle_stream(keep)
            await edit(tr(lang, "♻️ استفاده از فایل دانلودشده‌ی قبلی...",
                          "♻️ Reusing the file downloaded earlier..."))

        if res is None:
            if kind == "srt":
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit(tr(lang, "📝 دریافت زیرنویس...", "📝 Fetching subtitles..."))
                res = await downloader.download_subtitles(
                    meta["title"], meta["slug"], int(ud.get("episode") or 1),
                    ud.get("audio", "sub"), job_id, progress=edit)
            elif ud.get("mode") == "direct" and ud.get("direct_url"):
                await edit(tr(lang, "⬇️ دانلود لینک مستقیم...",
                              "⬇️ Downloading the direct link..."))
                res = await downloader.download_direct(ud["direct_url"], meta["title"], job_id,
                                                       ud.get("quality", "720"), progress=edit,
                                                       codec=ud.get("codec", "x265"))
            else:
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit(tr(lang, "🔎 پیدا کردن سرور...", "🔎 Finding a server..."))
                res = await downloader.download(meta["title"], meta["slug"],
                                                int(ud.get("episode") or 1), ud.get("audio", "sub"),
                                                ud.get("quality", "720"), job_id, progress=edit,
                                                codec=ud.get("codec", "x265"))

            db.update_job(job_id, status="downloaded", file_path=res["path"],
                          size_bytes=res["size"])

        if job.get("uploaded"):
            # The delivery finished on an earlier try; a late error must not repeat it.
            db.update_job(job_id, status="done", finished_at=int(time.time()))
            if res is None:
                res = {"path": "", "size": job.get("size_bytes") or 0,
                       "quality": job.get("quality") or "720",
                       "audio": job.get("audio") or "sub"}
            if job.get("target") == "telegram" and job.get("result_link"):
                res["fallback_link"] = job["result_link"]
            await view.finish(details_card(res, ud, kind, link=job.get("result_link")),
                              markup=kb([[InlineKeyboardButton(
                                  tr(lang, "🎬 قسمت بعدی", "🎬 Next episode"),
                                  callback_data="next")],
                                  [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                        callback_data="menu")]]))
            return

        target = ud.get("target", "telegram")
        parts = None
        link = None
        drive_note = ""

        if kind == "srt":
            await _send_file(bot, "document", chat_id, res["path"],
                             tr(lang, "زیرنویس انگلیسی", "English subtitle")
                             + f" — {Path(res['path']).stem}")
        else:
            # Delivery is a separate step from downloading. The file is already on
            # disk, so a failed upload must be retried (and fall back) right here,
            # never by waiting 45/90 s and running the whole job again: that is
            # what made picking Drive/Telegram feel like it retried for minutes.
            target, link, parts, drive_note = await _deliver(
                bot, chat_id, res, meta, ud, edit, lang)

        # Record the delivery the moment the file lands: a later hiccup must never
        # upload the same episode again (that used to produce two links).
        db.update_job(job_id, uploaded=1, result_link=link)

        notes = []
        if drive_note:
            notes.append(drive_note)
        if parts and parts > 1:
            notes.append(tr(
                lang,
                "ℹ️ این قسمت از سقف ۵۰ مگابایتی تلگرام بزرگ‌تر بود؛ به بخش‌های پیوسته و "
                "بدون افت کیفیت تقسیم شد. هیچ صحنه‌ای حذف نشده و برای چسباندن بخش‌ها "
                "فقط باید پشت سر هم پخش شوند. برای یک فایل یکپارچه، مقصد گوگل درایو "
                "یا گیت‌هاب را انتخاب کن.",
                "ℹ️ This episode is over Telegram's 50 MB bot limit, so it was split "
                "into continuous lossless parts. No scene was removed; play the parts "
                "in order. For one single file pick Google Drive or GitHub."))
        if kind == "video":
            soft = res.get("softsub")
            if soft is None and res.get("path"):
                soft = downloader.has_subtitle_stream(res["path"])
            if not soft:
                notes.append(tr(
                    lang,
                    "⚠️ زیرنویس انگلیسی این قسمت پیدا نشد؛ فایل ویدیو سالم و کامل است. "
                    "برای گرفتن زیرنویس از منو «فقط زیرنویس» را بزن.",
                    "⚠️ The English subtitle for this episode was not available; the "
                    "video file itself is complete. Use “Subtitles only” to try again."))
        note = "\n\n".join(notes)

        db.add_history(user_id, meta["title"], int(ud.get("episode") or 1),
                       ud.get("audio", "sub"), res["quality"], target, link)
        db.update_job(job_id, status="done", finished_at=int(time.time()))

        markup = [[InlineKeyboardButton(tr(lang, "🎬 قسمت بعدی", "🎬 Next episode"),
                                        callback_data="next")],
                  [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"), callback_data="menu")]]
        if parts and parts > 1 and not tguser.configured() and user_id in ADMIN_IDS:
            markup.insert(0, [InlineKeyboardButton(
                tr(lang, "🚀 ارسال تک‌فایل (فعال‌سازی ۲GB)",
                   "🚀 Single file (turn on 2GB)"), callback_data="login")])
        await view.finish(
            details_card(res, ud, kind, parts=parts, link=link, target=target, note=note),
            markup=kb(markup))
    except asyncio.CancelledError:
        # /cancel kills the task; the flag also stops any worker-thread child.
        downloader.request_cancel(job_id)
        db.update_job(job_id, status="cancelled", error="cancelled by user",
                      finished_at=int(time.time()))
        await view.finish(
            tr(lang,
               f"🛑 <b>لغو شد</b>\n\n🎬 {escape(meta.get('title', ''))} — "
               f"قسمت {ud.get('episode')}\n\nهیچ بخشی از این دانلود ادامه پیدا نمی‌کند.",
               f"🛑 <b>Cancelled</b>\n\n🎬 {escape(meta.get('title', ''))} — "
               f"episode {ud.get('episode')}\n\nNothing from this download continues."),
            markup=kb([[InlineKeyboardButton(tr(lang, "🔁 دوباره", "🔁 Retry"),
                                             callback_data=f"ep:{ud.get('episode')}")],
                       [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                             callback_data="menu")]]))
        raise
    except Exception as exc:
        log.exception("job %s failed", job_id)
        msg = str(exc)[:250]
        if isinstance(exc, downloader.Canceled):
            db.update_job(job_id, status="cancelled", error="cancelled by user",
                          finished_at=int(time.time()))
            await view.finish(
                tr(lang,
                   f"🛑 <b>لغو شد</b>\n\n🎬 {escape(meta.get('title', ''))} — "
                   f"قسمت {ud.get('episode')}\n\nهیچ بخشی از این دانلود ادامه پیدا نمی‌کند.",
                   f"🛑 <b>Cancelled</b>\n\n🎬 {escape(meta.get('title', ''))} — "
                   f"episode {ud.get('episode')}\n\nNothing from this download continues."),
                markup=kb([[InlineKeyboardButton(tr(lang, "🔁 دوباره", "🔁 Retry"),
                                                 callback_data=f"ep:{ud.get('episode')}")],
                           [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                                 callback_data="menu")]]))
            return
        # An encode failure already burned the download and a long GitHub run; a
        # missing full-dialogue subtitle cannot be fixed by downloading again.
        no_retry = isinstance(exc, (encoder.EncodeError, downloader.SubtitleError,
                                    downloader.CdnBlocked))
        tries = 3 if no_retry else db.bump_attempt(job_id)
        if tries < 3:
            db.update_job(job_id, status="queued", error=msg)
            wait = 45 * tries
            await edit(tr(lang, f"⚠️ مشکلی پیش آمد؛ {wait} ثانیه‌ی دیگر دوباره تلاش می‌کنم...",
                          f"⚠️ Something went wrong; retrying in {wait} seconds..."))
            # Registered like any other job task, so /cancel also stops the wait.
            _spawn_job(app, user_id, job_id, chat_id, message_id, ud, view, delay=wait)
            return
        db.update_job(job_id, status="failed", error=msg[:400], finished_at=int(time.time()))
        hint = tr(lang,
                  "معمولاً با انتخاب کیفیت ۴۸۰p یا چند دقیقه بعد دوباره امتحان کردن حل می‌شود.",
                  "Choosing 480p or trying again in a few minutes usually fixes it.")
        if isinstance(exc, encoder.EncodeError):
            hint = tr(lang,
                      "دانلود و زیرنویس سالم بود، ولی ساخت نسخه‌ی x265 روی گیت‌هاب ناموفق "
                      "شد. چند دقیقه‌ی دیگر دوباره امتحان کن.",
                      "The download and subtitle were fine, but the x265 encode on "
                      "GitHub failed. Try again in a few minutes.")
        elif isinstance(exc, downloader.SubtitleError):
            hint = tr(lang,
                      "برای این قسمت فقط زیرنویس «علائم و آهنگ» موجود است، نه دیالوگ "
                      "کامل؛ به‌جای تحویل زیرنویس ناقص، کار متوقف شد. نسخه‌ی زیرنویس "
                      "(sub) همین قسمت معمولاً دیالوگ کامل دارد.",
                      "This episode only has a signs/songs subtitle, not the full "
                      "dialogue, so nothing incomplete was delivered. The sub version "
                      "of the same episode usually has the full dialogue.")
        elif isinstance(exc, downloader.CdnBlocked):
            mins = max(1, downloader.cdn_cooldown_left() // 60)
            hint = tr(lang,
                      "سرورِ منبع، اتصال این سرور را موقتاً مسدود کرده (محافظ ضد ربات). "
                      f"خودکار تا حدود {mins} دقیقه‌ی دیگر دوباره امتحان می‌شود؛ لطفاً در "
                      "این فاصله درخواست تازه نزن، چون فقط مسدودسازی را طولانی می‌کند. "
                      "اگر عجله داری، نسخه‌ی x264 یا کیفیت ۴۸۰p را انتخاب کن.",
                      "The source's anti-bot shield is temporarily refusing this server. "
                      f"It retries automatically in about {mins} minute(s); please do not "
                      "start new requests meanwhile, since that only extends the block. "
                      "If you need it now, pick x264 or 480p.")
        elif (isinstance(exc, downloader.DiskFullError)
              or "no space left" in msg.lower()):
            hint = tr(lang,
                      "فضای موقت سرور پر شد (فایل‌های قدیمی خودکار پاک می‌شوند). یک "
                      "دقیقه صبر کن و دوباره بزن؛ اگر باز هم تکرار شد، کیفیت ۴۸۰p را "
                      "انتخاب کن.",
                      "The server's temporary disk filled up (old files are cleaned "
                      "automatically). Wait a minute and try again; if it repeats, "
                      "choose 480p.")
        elif any(w in msg.lower() for w in ("quota", "storage", "insufficient")):
            hint = tr(lang,
                      "مقصد انتخابی (معمولاً گوگل درایو) جا ندارد. مقصد دیگری مثل "
                      "تلگرام یا گیت‌هاب را انتخاب کن، یا فایل‌های قدیمی را از آن مقصد "
                      "پاک کن.",
                      "The chosen destination (usually Google Drive) is out of space. "
                      "Pick another target such as Telegram or GitHub, or delete old "
                      "files from that destination.")
        await view.finish(
            tr(lang,
               f"❌ <b>این قسمت آماده نشد</b>\n\n"
               f"🎬 {escape(meta.get('title', ''))} — قسمت {ud.get('episode')}\n\n"
               f"پس از چند تلاش موفق نشد. {hint}\n\n"
               f"<code>{escape(msg)}</code>",
               f"❌ <b>This episode could not be prepared</b>\n\n"
               f"🎬 {escape(meta.get('title', ''))} — episode {ud.get('episode')}\n\n"
               f"It failed after several tries. {hint}\n\n"
               f"<code>{escape(msg)}</code>"),
            markup=kb([[InlineKeyboardButton(tr(lang, "🔁 دوباره", "🔁 Retry"),
                                             callback_data=f"ep:{ud.get('episode')}")],
                       [InlineKeyboardButton(tr(lang, "🏠 منو", "🏠 Menu"),
                                             callback_data="menu")]]))
    finally:
        final_job = db.get_job(job_id)
        status = (final_job or {}).get("status")
        if status == "done":
            # Delivered: the downloaded file and its segments are no longer needed.
            downloader.cleanup_job_dir(job_id)
        elif status == "cancelled":
            # Cancelled: nothing will resume it, so do not keep the partial files.
            downloader.cleanup_job_dir(job_id)
        # A failed job keeps its segments on disk on purpose: the automatic retry
        # resumes from them. sweep_old() removes them if no retry ever comes.


async def _upload_drive(res, edit, pruned=None):
    pct = {"v": 0, "done": False}

    async def ticker():
        while not pct["done"]:
            await edit(f"upload drive {pct['v']}")
            await asyncio.sleep(3)

    task = asyncio.create_task(ticker())
    try:
        info = await asyncio.to_thread(
            gdrive.upload, res["path"],
            progress=lambda p: pct.__setitem__("v", int(p)))
        if pruned is not None:
            pruned["b"] = int(info.get("pruned") or 0)
        return info
    finally:
        pct["done"] = True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _upload_github(res, meta, ud, edit):
    pct = {"v": 0, "done": False}

    async def ticker():
        while not pct["done"]:
            await edit(f"upload github {pct['v']}")
            await asyncio.sleep(3)

    episode = int(ud.get("episode") or 1)
    tag = (f"{meta.get('slug')}-e{episode:03d}-"
           f"{ud.get('audio', 'sub')}-{ud.get('quality', '720')}p")
    codec = ""
    if (downloader.describe(res.get("path") or "").get("vcodec") or "").lower() == "hevc":
        codec = "x265"
    pretty = downloader.episode_name(
        meta.get("title", ""), episode, ud.get("audio", "sub"),
        ud.get("quality", "720"), codec=codec) + (Path(res["path"]).suffix or ".mp4")
    task = asyncio.create_task(ticker())
    try:
        info = await asyncio.to_thread(
            gh.upload, res["path"], tag, asset_name=pretty, label=pretty,
            progress=lambda p: pct.__setitem__("v", int(p)))
        # Deliver GitHub's own download link, as the user asked for GitHub. A /d/
        # proxy link would stream through this free host instead and die with it;
        # the release label keeps the spaced name on the release page.
        return info
    finally:
        pct["done"] = True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def send_telegram(bot, chat_id, res, ud, on_part=None):
    path = Path(res["path"])
    if res["size"] > MAX_FILE_MB * 1048576:
        raise RuntimeError("file too large for the configured upload limit")
    lang = ud.get("lang") or "fa"
    title = ud.get("meta", {}).get("title") or ud.get("title") or tr(lang, "ویدیو", "video")
    q = str(res.get("quality") or ud.get("quality") or "720")
    qkey = {"480p": "480", "720p": "720"}.get(q, q)
    cap = (f"🎬 {title} — {tr(lang, 'قسمت', 'Episode')} {int(ud.get('episode') or 1)}\n"
           f"🗣 {alabel(lang, ud.get('audio'))} • "
           f"🎚 {qlabel(lang, qkey)} • 💾 {human(res.get('size') or 0, lang)}")

    if res["size"] <= TG_SINGLE_LIMIT and path.suffix.lower() in (".mp4", ".mkv"):
        await _send_file(bot, "video", chat_id, str(path), cap)
        return 1

    # Above the bot limit: the owner's own account can send it as one message.
    if tguser.configured() and path.suffix.lower() in (".mp4", ".mkv"):
        try:
            async def up(pct):
                if on_part:
                    await on_part(f"upload user {pct}")

            username = BOT_USERNAME or getattr(bot, "username", None)
            entity = f"@{username}" if username else "me"
            await tguser.send_file(entity, str(path), cap + tr(
                lang, "\n✅ تک‌فایل — بدون بخش‌بندی",
                "\n✅ One single file — no splitting"),
                progress=up, thumb=downloader.make_thumb(str(path)))
            return 1
        except Exception as exc:
            log.warning("single-file send failed, falling back to parts: %s", exc)
            if on_part:
                await on_part("single file failed, sending parts")

    # No user account available. Telegram's cloud Bot API refuses bot uploads
    # above 50 MB and also refuses to fetch such a file by URL, so the only way
    # to deliver the complete episode without re-encoding is lossless parts.
    # (Never silently move a Telegram order to Drive: the user asked for the file
    # in this chat and would otherwise get a link they did not choose.)
    parts = await asyncio.to_thread(downloader.split_for_telegram, str(path))
    for i, part in enumerate(parts, 1):
        if on_part:
            await on_part(f"upload telegram {i}/{len(parts)}")
        await _send_file(bot, "document", chat_id, str(part),
                         f"{cap}\n" + tr(lang, f"📦 بخش {i} از {len(parts)}",
                                        f"📦 Part {i} of {len(parts)}"))
    return len(parts)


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
                if encoder.configured():
                    gone = await asyncio.to_thread(encoder.sweep, 6)
                    if gone:
                        log.info("swept %d temporary x265 release(s)", gone)
                if GITHUB_TOKEN:
                    pruned = await asyncio.to_thread(gh.prune)
                    if pruned:
                        log.info("pruned %d old archive release(s)", pruned)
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
        _spawn_job(app, job["user_id"], job["id"], job["chat_id"],
                   job.get("message_id") or 0, ud_from_job(job))

    await _probe_source()
    asyncio.create_task(_housekeeping())

    for admin in ADMIN_IDS:
        try:
            extra = f"\n{len(pending)} کار نیمه‌تمام ادامه یافت." if pending else ""
            await app.bot.send_message(admin, f"ربات آنلاین است.{extra}")
        except Exception:
            pass


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    import subprocess
    lines = [f"کارهای فعال: {db.active_jobs()}",
             f"فضای آزاد: {downloader.free_gb():.1f} GB",
             f"ارسال تک‌فایل: {'فعال' if tguser.configured() else 'غیرفعال'}"]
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
    global BOT_USERNAME
    try:
        me = await app.bot.get_me()
        BOT_USERNAME = me.username or ""
    except Exception:
        pass
    await app.bot.set_my_commands([
        BotCommand("start", "منوی اصلی"),
        BotCommand("history", "دانلودهای اخیر"),
        BotCommand("settings", "تنظیمات پیش‌فرض"),
        BotCommand("language", "فارسی / English"),
        BotCommand("cancel", "لغو مرحله‌ی فعلی"),
        BotCommand("help", "راهنما"),
    ])
    asyncio.create_task(_startup(app))


def build_app() -> Application:
    request = HTTPXRequest(connect_timeout=30, read_timeout=300, write_timeout=900)
    builder = (Application.builder().token(BOT_TOKEN).request(request)
               # Updates used to be handled one at a time: one slow search froze
               # every later button press in the queue. Buttons now respond at once.
               .concurrent_updates(4).post_init(post_init))
    if BOT_API_URL:
        builder = builder.base_url(f"{BOT_API_URL}/bot").base_file_url(f"{BOT_API_URL}/file/bot")
    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("language", cmd_language))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("logout", cmd_logout))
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
