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

from . import db, downloader, backup
from .config import (
    BOT_TOKEN, BOT_API_URL, ADMIN_IDS, QUALITIES,
    DAILY_LIMIT_PER_USER, MAX_FILE_MB,
)
from .sources import anikoto, anikoto_native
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

TARGET_LABEL = {"telegram": "تلگرام", "drive": "گوگل درایو", "github": "گیت‌هاب"}
TARGET_HINT = {
    "telegram": "سریع‌ترین راه — فایل مستقیم در چت",
    "drive": "یک لینک تک‌فایل برای دانلود",
    "github": "آرشیو همیشگی با لینک دانلود",
}
AUDIO_LABEL = {
    "sub": "زیرنویس (صدای ژاپنی + زیرنویس انگلیسی)",
    "dub": "دوبله انگلیسی",
}
AUDIO_SHORT = {"sub": "زیرنویس", "dub": "دوبله"}
QUALITY_LABEL = {"480": "۴۸۰p", "720": "۷۲۰p", "srt": "زیرنویس"}

# Telegram refuses uploads above 50 MB from a bot, so stay a little below it.
TG_SINGLE_LIMIT = 49 * 1024 * 1024
BOT_USERNAME = ""


def human(n: float) -> str:
    for unit in ("بایت", "کیلوبایت", "مگابایت", "گیگابایت"):
        if n < 1024 or unit == "گیگابایت":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} گیگابایت"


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
    if db.count_today(u.id) >= DAILY_LIMIT_PER_USER:
        text = (f"سهمیه‌ی امروزت ({DAILY_LIMIT_PER_USER} قسمت) تمام شد. "
                "فردا دوباره سر بزن 🙏")
        if update.callback_query:
            await update.callback_query.answer(text, show_alert=True)
        else:
            await update.message.reply_text(text)
        return False
    return True


def main_menu(user) -> InlineKeyboardMarkup:
    pref = db.get_user(user.id) or {}
    q = pref.get("quality", "720")
    t = pref.get("target", "telegram")
    return kb([
        [InlineKeyboardButton("🔎 جستجوی انیمه", callback_data="search")],
        [InlineKeyboardButton("🔗 لینک مستقیم", callback_data="direct")],
        [InlineKeyboardButton(f"🎚 کیفیت: {QUALITY_LABEL.get(q, q)}", callback_data="pref:q"),
         InlineKeyboardButton(f"📤 مقصد: {TARGET_LABEL.get(t, t)}", callback_data="pref:t")],
        [InlineKeyboardButton("🕘 تاریخچه", callback_data="history"),
         InlineKeyboardButton("❓ راهنما", callback_data="help")],
    ])


WELCOME = (
    "🎌 <b>ربات دانلود انیمه</b>\n\n"
    "یک انیمه را جستجو کن، نسخه‌ی <b>زیرنویس</b> یا <b>دوبله</b> را انتخاب کن، "
    "قسمت و کیفیت را بزن و بگو کجا برایت بفرستم:\n\n"
    "📥 <b>تلگرام</b> — فایل مستقیم در چت\n"
    "☁️ <b>گوگل درایو</b> — یک لینک تک‌فایل\n"
    "🐙 <b>گیت‌هاب</b> — آرشیو همیشگی\n\n"
    "همه‌ی فایل‌ها بدون کدگذاری مجدد و با کیفیت اصلی آماده می‌شوند و "
    "زیرنویس انگلیسی هم جداگانه فرستاده می‌شود."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.touch_user(update.effective_user.id, update.effective_user.username)
    context.user_data.clear()
    await update.message.reply_text(WELCOME, parse_mode=ParseMode.HTML,
                                    reply_markup=main_menu(update.effective_user))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>راهنمای استفاده</b>\n\n"
        "1️⃣ نام انیمه را بفرست (انگلیسی بهتر جواب می‌دهد)\n"
        "2️⃣ عنوان را انتخاب کن\n"
        "3️⃣ زیرنویس یا دوبله را بزن\n"
        "4️⃣ قسمت را انتخاب کن\n"
        "5️⃣ «ویدیو + زیرنویس» یا «فقط زیرنویس» را انتخاب کن\n"
        "6️⃣ کیفیت ۴۸۰p یا ۷۲۰p را بزن\n"
        "7️⃣ مقصد را انتخاب کن و «شروع» را بزن\n\n"
        "<b>نکته‌ی مهم درباره‌ی تلگرام</b>\n"
        "تلگرام به ربات‌ها اجازه نمی‌دهد فایل بیشتر از ۵۰ مگابایت آپلود کنند. "
        "با یک‌بار فعال‌سازی «ارسال تک‌فایل» (دستور /login)، فایل‌های بزرگ با "
        "حساب خودت و به‌صورت یک فایل کامل فرستاده می‌شوند. اگر فعال نباشد، "
        "فایل به چند بخش شماره‌دار تقسیم می‌شود.\n"
        "در هر سه مقصد (تلگرام، گوگل درایو، گیت‌هاب) زیرنویس انگلیسی جداگانه "
        "در تلگرام فرستاده می‌شود.\n\n"
        "<b>دستورها</b>\n"
        "/start — منوی اصلی\n"
        "/history — دانلودهای اخیر\n"
        "/settings — کیفیت و مقصد پیش‌فرض\n"
        "/cancel — لغو مرحله‌ی فعلی\n\n"
        "می‌توانی لینک مستقیم m3u8 یا صفحه‌ی ویدیو هم بفرستی تا خودم بگیرم."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.user_history(update.effective_user.id, 10)
    if not rows:
        await update.message.reply_text("هنوز چیزی دانلود نکرده‌ای.",
                                        reply_markup=main_menu(update.effective_user))
        return
    lines = ["<b>🕘 دانلودهای اخیر</b>"]
    for r in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
        lines.append(
            f"\n🎬 <b>{escape(r['anime'])}</b> — قسمت {r['episode']}\n"
            f"   {AUDIO_SHORT.get(r['audio'], r['audio'])} • {r['quality']} • "
            f"{TARGET_LABEL.get(r['target'], r['target'])} • {when}")
        if r.get("link"):
            lines.append(f"   {r['link']}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                    reply_markup=main_menu(update.effective_user))


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pref = db.get_user(update.effective_user.id) or {}
    q = pref.get("quality", "720")
    t = pref.get("target", "telegram")
    big = "فعال ✅" if tguser.configured() else "غیرفعال"
    rows = [
        [InlineKeyboardButton("🎚 تغییر کیفیت", callback_data="pref:q")],
        [InlineKeyboardButton("📤 تغییر مقصد", callback_data="pref:t")],
    ]
    if update.effective_user.id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(f"🚀 ارسال تک‌فایل (۲GB): {big}",
                                          callback_data="login")])
    rows.append([InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu")])
    await update.message.reply_text(
        f"⚙️ <b>پیش‌فرض‌ها</b>\n\nکیفیت: {QUALITY_LABEL.get(q, q)}\n"
        f"مقصد: {TARGET_LABEL.get(t, t)}\nارسال تک‌فایل: {big}",
        parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("لغو شد.", reply_markup=main_menu(update.effective_user))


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


async def begin_login(chat_id, context, via_button=False):
    context.user_data["login_step"] = "id"
    await context.bot.send_message(chat_id, LOGIN_INTRO, parse_mode=ParseMode.HTML)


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

    if data == "menu":
        await q.edit_message_text(WELCOME, parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user))
        return

    if data == "login":
        if uid not in ADMIN_IDS:
            return
        if tguser.configured():
            await q.edit_message_text(
                "✅ ارسال تک‌فایل فعال است. برای غیرفعال کردن /logout را بزن.",
                reply_markup=main_menu(update.effective_user))
            return
        await begin_login(q.message.chat_id, context)
        return

    if data == "search":
        ud["mode"] = "search"
        await q.edit_message_text("🔎 نام انیمه را بفرست. (انگلیسی نتیجه‌ی بهتری می‌دهد)")
        return

    if data == "direct":
        ud["mode"] = "direct"
        await q.edit_message_text("🔗 لینک مستقیم ویدیو یا m3u8 را بفرست.")
        return

    if data == "help":
        await q.edit_message_text(
            "برای شروع «جستجوی انیمه» را بزن، بعد نسخه، قسمت، کیفیت و مقصد را انتخاب کن.\n\n"
            "📥 تلگرام: فایل در چت (با فعال‌سازی /login به‌صورت تک‌فایل)\n"
            "☁️ گوگل درایو: یک لینک تک‌فایل\n"
            "🐙 گیت‌هاب: لینک آرشیو\n\n"
            "زیرنویس انگلیسی در همه‌ی حالت‌ها جداگانه در تلگرام فرستاده می‌شود.",
            parse_mode=ParseMode.HTML, reply_markup=main_menu(update.effective_user))
        return

    if data == "history":
        rows = db.user_history(uid, 5)
        if not rows:
            await q.edit_message_text("هنوز چیزی دانلود نکرده‌ای.",
                                      reply_markup=main_menu(update.effective_user))
            return
        txt = ["<b>🕘 دانلودهای اخیر</b>"]
        for r in rows:
            txt.append(f"• {escape(r['anime'])} — قسمت {r['episode']} "
                       f"({AUDIO_SHORT.get(r['audio'], r['audio'])})")
        await q.edit_message_text("\n".join(txt), parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user))
        return

    if data == "pref:q":
        rows = [[InlineKeyboardButton(f"🎚 {QUALITY_LABEL[k]}", callback_data=f"setq:{k}")]
                for k in QUALITIES]
        rows.append([InlineKeyboardButton("🏠 منو", callback_data="menu")])
        await q.edit_message_text("کیفیت پیش‌فرض را انتخاب کن:", reply_markup=kb(rows))
        return

    if data == "pref:t":
        rows = [[InlineKeyboardButton(f"📤 {v} — {TARGET_HINT[k]}", callback_data=f"sett:{k}")]
                for k, v in TARGET_LABEL.items()]
        rows.append([InlineKeyboardButton("🏠 منو", callback_data="menu")])
        await q.edit_message_text("مقصد پیش‌فرض را انتخاب کن:", reply_markup=kb(rows))
        return

    if data.startswith("setq:"):
        db.set_pref(uid, "quality", data.split(":")[1])
        await q.edit_message_text("ذخیره شد ✅", reply_markup=main_menu(update.effective_user))
        return

    if data.startswith("sett:"):
        db.set_pref(uid, "target", data.split(":")[1])
        await q.edit_message_text("ذخیره شد ✅", reply_markup=main_menu(update.effective_user))
        return

    if data.startswith("anime:"):
        slug = data.split(":", 1)[1]
        ud["slug"] = slug
        await q.edit_message_text("⏳ در حال دریافت قسمت‌ها...")
        try:
            meta = await asyncio.to_thread(anikoto.anime_meta, slug)
            eps = await asyncio.to_thread(anikoto.episodes, meta["ani_id"])
        except Exception as exc:
            await q.edit_message_text(f"دریافت این عنوان ممکن نشد:\n{str(exc)[:120]}",
                                      reply_markup=main_menu(update.effective_user))
            return
        ud["meta"] = meta
        ud["eps"] = eps
        has_sub = any(e["sub"] for e in eps)
        has_dub = any(e["dub"] for e in eps)
        rows = []
        if has_sub:
            rows.append([InlineKeyboardButton("📝 زیرنویس — صدای ژاپنی + زیرنویس انگلیسی",
                                              callback_data="audio:sub")])
        if has_dub:
            rows.append([InlineKeyboardButton("🎙 دوبله انگلیسی", callback_data="audio:dub")])
        if not rows:
            await q.edit_message_text("برای این عنوان قسمت قابل‌پخشی پیدا نشد.",
                                      reply_markup=main_menu(update.effective_user))
            return
        rows.append([InlineKeyboardButton("🏠 منو", callback_data="menu")])
        cap = f"🎬 <b>{escape(meta['title'])}</b>\n📺 {len(eps)} قسمت"
        if meta.get("desc"):
            cap += f"\n\n{escape(meta['desc'][:350])}"
        await q.edit_message_text(cap, parse_mode=ParseMode.HTML, reply_markup=kb(rows))
        return

    if data.startswith("audio:"):
        audio = data.split(":")[1]
        ud["audio"] = audio
        eps = [e for e in ud.get("eps", []) if e.get(audio)]
        if not eps:
            await q.edit_message_text("این نسخه قسمتی ندارد.",
                                      reply_markup=main_menu(update.effective_user))
            return
        ud["ep_list"] = [e["num"] for e in eps]
        await show_episodes(q, ud, 0)
        return

    if data.startswith("eppage:"):
        await show_episodes(q, ud, int(data.split(":")[1]))
        return

    if data.startswith("ep:"):
        if not ud.get("meta"):
            await q.edit_message_text("این گفتگو منقضی شده. /start را بزن.",
                                      reply_markup=main_menu(update.effective_user))
            return
        ud["episode"] = int(data.split(":")[1])
        await ask_kind(q, ud)
        return

    if data == "kind:video":
        ud["kind"] = "video"
        rows = [[InlineKeyboardButton(f"🎚 {QUALITY_LABEL[k]}", callback_data=f"q:{k}")]
                for k in QUALITIES]
        rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data=f"ep:{ud.get('episode', 1)}")])
        await q.edit_message_text(
            f"قسمت {ud.get('episode')} — کیفیت را انتخاب کن:", reply_markup=kb(rows))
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
        rows = [[InlineKeyboardButton(f"📤 {v} — {TARGET_HINT[k]}", callback_data=f"to:{k}")]
                for k, v in TARGET_LABEL.items()]
        rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="kind:video")])
        await q.edit_message_text("کجا برایت بفرستم؟", reply_markup=kb(rows))
        return

    if data.startswith("to:"):
        ud["target"] = data.split(":")[1]
        await confirm(q, ud)
        return

    if data == "edit:back":
        await ask_kind(q, ud)
        return

    if data == "go":
        if not (ud.get("meta") or ud.get("direct_url")):
            await q.edit_message_text("این گفتگو منقضی شده. /start را بزن.",
                                      reply_markup=main_menu(update.effective_user))
            return
        await start_job(update, context)
        return

    if data == "next":
        await next_episode(q, ud, update.effective_user)
        return

    if data == "again":
        ud.clear()
        await q.edit_message_text(WELCOME, parse_mode=ParseMode.HTML,
                                  reply_markup=main_menu(update.effective_user))
        return


async def ask_kind(q, ud):
    rows = [
        [InlineKeyboardButton("🎬 ویدیو + زیرنویس انگلیسی", callback_data="kind:video")],
        [InlineKeyboardButton("📝 فقط زیرنویس (.srt)", callback_data="kind:srt")],
        [InlineKeyboardButton("🔙 انتخاب قسمت دیگر", callback_data="eppage:0")],
    ]
    await q.edit_message_text(
        f"قسمت {ud.get('episode')} — چه چیزی می‌خواهی؟", reply_markup=kb(rows))


async def next_episode(q, ud, user):
    eps = ud.get("ep_list") or []
    cur = int(ud.get("episode") or 0)
    nxt = next((n for n in eps if n > cur), None)
    if not nxt:
        await q.edit_message_text(
            "قسمت بعدی در این نسخه موجود نیست.",
            reply_markup=kb([[InlineKeyboardButton("🏠 منو", callback_data="menu")]]))
        return
    ud["episode"] = nxt
    await ask_kind(q, ud)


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
        nav.append(InlineKeyboardButton("◀️", callback_data=f"eppage:{page-1}"))
    nav.append(InlineKeyboardButton(f"{page+1} / {pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"eppage:{page+1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("🏠 منو", callback_data="menu")])
    meta = ud.get("meta", {})
    await q.edit_message_text(
        f"<b>{escape(meta.get('title', ''))}</b> — "
        f"{AUDIO_SHORT.get(ud.get('audio', 'sub'), '')}\n"
        f"قسمت را انتخاب کن:",
        parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def confirm(q, ud):
    meta = ud.get("meta", {})
    kind = ud.get("kind", "video")
    lines = [
        "🧾 <b>خلاصه‌ی سفارش</b>",
        "",
        f"🎬 <b>{escape(meta.get('title', '?'))}</b>",
        f"🔢 قسمت {ud.get('episode')}",
        f"🗣 {AUDIO_LABEL.get(ud.get('audio'), ud.get('audio'))}",
    ]
    if kind == "srt":
        lines.append("📝 فقط زیرنویس انگلیسی (.srt) → تلگرام")
    else:
        lines.append(f"🎚 کیفیت: {QUALITY_LABEL.get(ud.get('quality'), ud.get('quality'))}")
        lines.append(f"📤 مقصد: {TARGET_LABEL.get(ud.get('target'), ud.get('target'))}")
        lines.append("")
        lines.append("فایل بدون تغییر کیفیت آماده می‌شود؛ زیرنویس انگلیسی هم جداگانه می‌آید.")
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML,
                              reply_markup=kb([
                                  [InlineKeyboardButton("🚀 شروع دانلود", callback_data="go")],
                                  [InlineKeyboardButton("✏️ تغییر انتخاب", callback_data="edit:back")],
                                  [InlineKeyboardButton("🏠 منو", callback_data="menu")],
                              ]))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("login_step"):
        await handle_login_text(update, context)
        return
    if not await guard(update, context):
        return
    ud = context.user_data
    text = (update.message.text or "").strip()
    mode = ud.get("mode")

    if text.startswith("http"):
        url = text.split()[0]
        if ".m3u8" in url or re.search(r"\.(mp4|mkv|webm)(\?|$)", url):
            ud.update({"mode": "direct", "direct_url": url, "title": "لینک مستقیم"})
            rows = [[InlineKeyboardButton(f"🎚 {QUALITY_LABEL[k]}", callback_data=f"dq:{k}")]
                    for k in QUALITIES]
            await update.message.reply_text("🔗 لینک شناسایی شد. کیفیت را انتخاب کن:",
                                            reply_markup=kb(rows))
            return
        ud["mode"] = "search"
        text = url

    if mode not in ("search", "direct") and len(text) < 2:
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        results = await asyncio.to_thread(anikoto.search, text)
    except Exception as exc:
        await update.message.reply_text(f"جستجو ناموفق بود:\n{str(exc)[:150]}")
        return
    if not results:
        await update.message.reply_text(
            "چیزی پیدا نشد. املای انگلیسی یا نام دیگری را امتحان کن.")
        return
    rows = []
    for r in results[:12]:
        rows.append([InlineKeyboardButton(r["title"][:58], callback_data=f"anime:{r['slug']}")])
    rows.append([InlineKeyboardButton("🏠 منو", callback_data="menu")])
    await update.message.reply_text(f"🔎 نتایج برای «{escape(text)}»:",
                                    parse_mode=ParseMode.HTML, reply_markup=kb(rows))


async def on_direct_quality(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    ud["quality"] = q.data.split(":")[1]
    if ud.get("mode") == "direct" and ud.get("direct_url"):
        ud["target"] = (db.get_user(update.effective_user.id) or {}).get("target", "telegram")
        await q.edit_message_text("⏳ شروع می‌کنم...")
        await start_job(update, context)
        return
    rows = [[InlineKeyboardButton(f"📤 {v} — {TARGET_HINT[k]}", callback_data=f"to:{k}")]
            for k, v in TARGET_LABEL.items()]
    await q.edit_message_text("کجا برایت بفرستم؟", reply_markup=kb(rows))


async def start_job(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    ud = context.user_data
    meta = ud.get("meta") or {"title": ud.get("title", "ویدیو"), "slug": ud.get("slug", "direct")}
    kind = "video" if ud.get("mode") == "direct" else ud.get("kind", "video")
    if kind == "srt":
        ud["target"] = "telegram"
        ud["quality"] = "srt"
    job_id = db.create_job(
        update.effective_user.id, meta.get("title", "ویدیو"), meta.get("slug", "direct"),
        int(ud.get("episode") or 1), ud.get("audio", "sub"),
        ud.get("quality", "720"), ud.get("target", "telegram"),
        chat_id=q.message.chat_id, message_id=q.message.message_id, kind=kind,
    )
    view = Progress(context.application.bot, q.message.chat_id, q.message.message_id,
                    meta, ud)
    await view.force("⏳ در صف...")
    asyncio.create_task(run_job(context.application, update.effective_user.id, job_id,
                                q.message.chat_id, q.message.message_id, dict(ud), view))


def ud_from_job(job: dict) -> dict:
    return {
        "meta": {"title": job.get("anime") or "ویدیو", "slug": job.get("slug") or "direct"},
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
    view = Progress(app.bot, job.get("chat_id") or 0, job.get("message_id") or 0,
                    {"title": job.get("anime") or "ویدیو"}, ud_from_job(job))
    await run_job(app, job["user_id"], job_id, job.get("chat_id") or 0,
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
        "Queued.": "⏳ در صف...",
        "resolving stream": "🔎 پیدا کردن سرور...",
        "downloaded": "📦 دانلود کامل شد",
        "fetching subtitles": "📝 دریافت زیرنویس...",
        "subtitle ready": "📝 زیرنویس آماده شد",
        "trying a second downloader": "🔁 تلاش با روش دوم...",
    }

    def __init__(self, bot, chat_id, message_id, meta, ud):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.title = meta.get("title") or "ویدیو"
        self.ep = int(ud.get("episode") or 1)
        self.audio = ud.get("audio") or "sub"
        self.quality = ud.get("quality") or "720"
        self.target = ud.get("target") or "telegram"
        self.stage = "⏳ در صف..."
        self.streams = {}
        self.t0 = time.monotonic()
        self.last = ""
        self.last_sent = 0.0

    def head(self) -> str:
        return (f"🎬 <b>{escape(self.title)}</b> — قسمت {self.ep}\n"
                f"{AUDIO_SHORT.get(self.audio, self.audio)} • "
                f"{QUALITY_LABEL.get(self.quality, self.quality)}")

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
            self.stage = ("✅ دانلود رسانه‌ها کامل شد" if finished
                          else "⬇️ در حال دانلود...")
            throttled = True
        elif m := re.fullmatch(r"download (\d+)/(\d+)", text):
            self.stage = "⬇️ در حال دانلود..."
            throttled = True
        elif text.startswith("downloading from"):
            server = text.split("downloading from ", 1)[-1].split(" at ")[0]
            self.streams = {}
            self.stage = f"⬇️ دانلود از سرور {escape(server)}"
        elif text.startswith("retrying ("):
            self.streams = {}
            self.stage = "♻️ تلاش دوباره..."
        elif text.startswith("upload telegram "):
            m = re.fullmatch(r"upload telegram (\d+)/(\d+)", text)
            if m:
                self.stage = f"📤 ارسال به تلگرام — بخش {m.group(1)} از {m.group(2)}"
            throttled = True
        elif text.startswith("upload drive"):
            pct = text.split()[-1]
            if pct.isdigit() and self.stage.startswith("☁️"):
                self.stage = f"☁️ آپلود به گوگل درایو\n{bar(int(pct))} {pct}%"
            elif pct.isdigit():
                self.stage = f"☁️ آپلود به گوگل درایو\n{bar(int(pct))} {pct}%"
            else:
                self.stage = "☁️ آپلود به گوگل درایو..."
            throttled = True
        elif text.startswith("upload github"):
            pct = text.split()[-1]
            if pct.isdigit():
                self.stage = f"🐙 آپلود به گیت‌هاب\n{bar(int(pct))} {pct}%"
            else:
                self.stage = "🐙 آپلود به گیت‌هاب..."
            throttled = True
        elif text.startswith("upload user"):
            pct = text.split()[-1]
            if pct.isdigit():
                self.stage = f"📤 ارسال فایل تک‌پارچه به تلگرام\n{bar(int(pct))} {pct}%"
            else:
                self.stage = "📤 ارسال فایل تک‌پارچه به تلگرام..."
            throttled = True
        elif text == "single file failed, sending parts":
            self.stage = "📤 ارسال به‌صورت چند بخش..."
        elif text in self.STAGES:
            self.stage = self.STAGES[text]
        else:
            self.stage = escape(text)

        lines = [self.head(), "", self.stage]
        elapsed = time.monotonic() - self.t0
        active_eta = None
        for kind, icon in (("video", "🎞 ویدیو"), ("audio", "🔊 صدا")):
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
            lines.append(f"⏱ {fmt_time(elapsed)} گذشته • ≈ {fmt_time(active_eta)} مانده")
        elif self.streams:
            lines.append(f"⏱ زمان: {fmt_time(elapsed)}")
        return "\n".join(lines), throttled

    async def _edit(self, text: str, throttled: bool, force: bool = False):
        if not self.chat_id or not self.message_id:
            return
        now = time.monotonic()
        if not force and throttled and now - self.last_sent < 2.5:
            return
        if text == self.last:
            return
        for attempt in range(3):
            try:
                await self.bot.edit_message_text(text, chat_id=self.chat_id,
                                                 message_id=self.message_id,
                                                 parse_mode=ParseMode.HTML)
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
    title = escape(ud.get("meta", {}).get("title") or "ویدیو")
    lines = ["✅ <b>آماده شد</b>", "", f"🎬 <b>{title}</b> — قسمت {ud.get('episode')}"]
    if kind == "srt":
        lines.append("📝 زیرنویس انگلیسی (.srt)")
    else:
        target = target or ud.get("target") or "telegram"
        lines.append(f"🗣 {AUDIO_LABEL.get(ud.get('audio'), ud.get('audio'))}")
        q = str(res.get("quality") or ud.get("quality") or "720")
        qkey = {"480p": "480", "720p": "720"}.get(q, q)
        lines.append(f"🎚 کیفیت: {QUALITY_LABEL.get(qkey, q)}")
        info = downloader.describe(res["path"]) if res.get("path") else {}
        if info.get("width"):
            lines.append(f"📺 {info['width']}×{info['height']} • "
                         f"{codec_label(info.get('vcodec'))}")
        if info.get("duration"):
            lines.append(f"⏱ {fmt_time(info['duration'])}")
        lines.append(f"💾 {human(res.get('size') or info.get('size') or 0)}")
        if info.get("acodec") == "":
            lines.append("⚠️ بدون صدا")
        delivered = TARGET_LABEL.get(target, target)
        if parts and parts > 1:
            delivered += f" — {parts} بخش"
        lines.append(f"📤 {delivered}")
        lines.append("📝 زیرنویس انگلیسی: جداگانه فرستاده شد" if not note
                     else "📝 زیرنویس انگلیسی: ارسال نشد")
        if parts and parts > 1:
            lines.append("")
            lines.append("ℹ️ تلگرام برای ربات‌ها سقف ۵۰ مگابایت دارد؛ برای فایل "
                         "یکپارچه مقصد «گوگل درایو» را انتخاب کن، یا «ارسال تک‌فایل» "
                         "را بزن تا این محدودیت برای همیشه برداشته شود.")
    if link:
        lines.append("")
        lines.append(f"🔗 <b>لینک دانلود:</b>\n{link}")
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


async def run_job(app, user_id: int, job_id: int, chat_id: int, message_id: int,
                  ud: dict, view: Progress | None = None):
    bot = app.bot
    meta = ud.get("meta") or {"title": ud.get("title") or "ویدیو",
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
            await edit("♻️ استفاده از فایل دانلودشده‌ی قبلی...")

        if res is None:
            if kind == "srt":
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit("📝 دریافت زیرنویس...")
                res = await downloader.download_subtitles(
                    meta["title"], meta["slug"], int(ud.get("episode") or 1),
                    ud.get("audio", "sub"), job_id, progress=edit)
            elif ud.get("mode") == "direct" and ud.get("direct_url"):
                await edit("⬇️ دانلود لینک مستقیم...")
                res = await downloader.download_direct(ud["direct_url"], meta["title"], job_id,
                                                       ud.get("quality", "720"), progress=edit)
            else:
                if not meta.get("slug") or meta.get("slug") == "direct":
                    raise RuntimeError("job data incomplete")
                await edit("🔎 پیدا کردن سرور...")
                res = await downloader.download(meta["title"], meta["slug"],
                                                int(ud.get("episode") or 1), ud.get("audio", "sub"),
                                                ud.get("quality", "720"), job_id, progress=edit)

            db.update_job(job_id, status="downloaded", file_path=res["path"],
                          size_bytes=res["size"])

        if job.get("uploaded"):
            # The delivery finished on an earlier try; a late error must not repeat it.
            db.update_job(job_id, status="done", finished_at=int(time.time()))
            if res is None:
                res = {"path": "", "size": job.get("size_bytes") or 0,
                       "quality": job.get("quality") or "720",
                       "audio": job.get("audio") or "sub"}
            await view.finish(details_card(res, ud, kind, target=ud.get("target")),
                              markup=kb([[InlineKeyboardButton("🎬 قسمت بعدی", callback_data="next")],
                                         [InlineKeyboardButton("🏠 منو", callback_data="menu")]]))
            return

        target = ud.get("target", "telegram")
        parts = None
        link = None

        if kind == "srt":
            await _send_file(bot, "document", chat_id, res["path"],
                             f"زیرنویس انگلیسی — {meta['title']} "
                             f"قسمت {int(ud.get('episode') or 1)}")
        elif target == "drive":
            info = await _upload_drive(res, edit)
            link = info.get("link")
        elif target == "github":
            info = await _upload_github(res, meta, ud, edit)
            link = info.get("link")
        else:
            parts = await send_telegram(bot, chat_id, res, ud, on_part=edit)

        # Record the delivery the moment the file lands: a later hiccup must never
        # upload the same episode again (that used to produce two links).
        db.update_job(job_id, uploaded=1, result_link=link)

        note = ""
        if kind == "video":
            try:
                if not (res.get("subs") and Path(res["subs"]).exists()):
                    # The video download did not keep a subtitle: fetch it now so
                    # Drive/GitHub deliveries also get the .srt in Telegram.
                    sub = await downloader.download_subtitles(
                        meta["title"], meta["slug"], int(ud.get("episode") or 1),
                        ud.get("audio", "sub"), job_id, progress=edit)
                    res["subs"] = sub["path"]
                await _send_file(bot, "document", chat_id, res["subs"],
                                 f"زیرنویس انگلیسی — {meta['title']} "
                                 f"قسمت {int(ud.get('episode') or 1)}")
            except Exception as exc:
                log.warning("subtitle delivery failed for job %s: %s", job_id, exc)
                note = ("⚠️ زیرنویس این قسمت در دسترس نبود؛ فایل ویدیو سالم است. "
                        "برای گرفتن زیرنویس از منو «فقط زیرنویس» را بزن.")

        db.add_history(user_id, meta["title"], int(ud.get("episode") or 1),
                       ud.get("audio", "sub"), res["quality"], target, link)
        db.update_job(job_id, status="done", finished_at=int(time.time()))

        markup = [[InlineKeyboardButton("🎬 قسمت بعدی", callback_data="next")],
                  [InlineKeyboardButton("🏠 منو", callback_data="menu")]]
        if parts and parts > 1 and not tguser.configured() and user_id in ADMIN_IDS:
            markup.insert(0, [InlineKeyboardButton("🚀 ارسال تک‌فایل (فعال‌سازی ۲GB)",
                                                   callback_data="login")])
        await view.finish(
            details_card(res, ud, kind, parts=parts, link=link, target=target, note=note),
            markup=kb(markup))
    except Exception as exc:
        log.exception("job %s failed", job_id)
        msg = str(exc)[:250]
        tries = db.bump_attempt(job_id)
        if tries < 3:
            db.update_job(job_id, status="queued", error=msg)
            wait = 45 * tries
            await edit(f"⚠️ مشکلی پیش آمد؛ {wait} ثانیه‌ی دیگر دوباره تلاش می‌کنم...")
            asyncio.create_task(_retry_later(app, job_id, wait))
            return
        db.update_job(job_id, status="failed", error=msg[:400], finished_at=int(time.time()))
        await view.finish(
            f"❌ <b>این قسمت آماده نشد</b>\n\n"
            f"🎬 {escape(meta.get('title', ''))} — قسمت {ud.get('episode')}\n\n"
            f"پس از چند تلاش موفق نشد. معمولاً با انتخاب کیفیت ۴۸۰p یا چند دقیقه "
            f"بعد دوباره امتحان کردن حل می‌شود.\n\n"
            f"<code>{escape(msg)}</code>",
            markup=kb([[InlineKeyboardButton("🔁 دوباره", callback_data=f"ep:{ud.get('episode')}")],
                       [InlineKeyboardButton("🏠 منو", callback_data="menu")]]))
    finally:
        final_job = db.get_job(job_id)
        if final_job and final_job["status"] == "done":
            downloader.cleanup_job_dir(job_id)


async def _upload_drive(res, edit):
    pct = {"v": 0, "done": False}

    async def ticker():
        while not pct["done"]:
            await edit(f"upload drive {pct['v']}")
            await asyncio.sleep(3)

    task = asyncio.create_task(ticker())
    try:
        return await asyncio.to_thread(
            gdrive.upload, res["path"],
            progress=lambda p: pct.__setitem__("v", int(p)))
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

    tag = (f"{meta.get('slug')}-e{int(ud.get('episode') or 1):03d}-"
           f"{ud.get('audio', 'sub')}-{ud.get('quality', '720')}p")
    task = asyncio.create_task(ticker())
    try:
        return await asyncio.to_thread(
            gh.upload, res["path"], tag,
            progress=lambda p: pct.__setitem__("v", int(p)))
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
    title = ud.get("meta", {}).get("title") or ud.get("title") or "ویدیو"
    q = str(res.get("quality") or ud.get("quality") or "720")
    qkey = {"480p": "480", "720p": "720"}.get(q, q)
    cap = (f"🎬 {title} — قسمت {int(ud.get('episode') or 1)}\n"
           f"🗣 {AUDIO_SHORT.get(ud.get('audio'), ud.get('audio'))} • "
           f"🎚 {QUALITY_LABEL.get(qkey, q)} • 💾 {human(res.get('size') or 0)}")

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
            await tguser.send_file(entity, str(path), cap + "\n✅ تک‌فایل — بدون بخش‌بندی",
                                   progress=up, thumb=downloader.make_thumb(str(path)))
            return 1
        except Exception as exc:
            log.warning("single-file send failed, falling back to parts: %s", exc)
            if on_part:
                await on_part("single file failed, sending parts")

    parts = await asyncio.to_thread(downloader.split_for_telegram, str(path))
    for i, part in enumerate(parts, 1):
        if on_part:
            await on_part(f"upload telegram {i}/{len(parts)}")
        await _send_file(bot, "document", chat_id, str(part),
                         f"{cap}\n📦 بخش {i} از {len(parts)}")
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
        view = Progress(app.bot, job["chat_id"], job.get("message_id") or 0,
                        {"title": job.get("anime") or "ویدیو"}, ud_from_job(job))
        asyncio.create_task(run_job(app, job["user_id"], job["id"], job["chat_id"],
                                    job.get("message_id") or 0, ud_from_job(job), view))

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
        BotCommand("cancel", "لغو مرحله‌ی فعلی"),
        BotCommand("help", "راهنما"),
    ])
    asyncio.create_task(_startup(app))


def build_app() -> Application:
    request = HTTPXRequest(connect_timeout=30, read_timeout=300, write_timeout=900)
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
