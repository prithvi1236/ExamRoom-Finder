"""ExamRoom Telegram bot.

Students register their KTU ID. Anyone (or only trusted uploaders, if configured)
sends a seating-arrangement PDF to the bot, as a file, a Google Drive link or a
photo of a QR code for one; it parses the PDF and messages
every registered student their course, date, session, room and seat.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import links
from db import DB, Change
from parser import Allocation, ParseError, normalize_ktu_id, parse_pdf, weekday

log = logging.getLogger("examroom")


# --- config --------------------------------------------------------------
def load_dotenv(path: str = ".env") -> None:
    p = Path(__file__).with_name(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _int_set(raw: str) -> set[int]:
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


load_dotenv()
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
DB_PATH = os.environ.get("DB_PATH", str(Path(__file__).with_name("examroom.db")))
ADMIN_IDS = _int_set(os.environ.get("ADMIN_IDS", ""))
# If set, only these Telegram user IDs (plus admins) may upload PDFs. Empty = anyone,
# even when ADMIN_IDS is set: adding an admin must not lock everyone else out.
_trusted = _int_set(os.environ.get("TRUSTED_UPLOADERS", ""))
TRUSTED_UPLOADERS = (_trusted | ADMIN_IDS) if _trusted else set()
MAX_PDF_MB = float(os.environ.get("MAX_PDF_MB", "10"))
SEND_DELAY = 0.05  # stay well under Telegram's ~30 msg/s limit

db: DB  # set in main()
_upload_lock = asyncio.Lock()


def today() -> date:
    return datetime.now(TZ).date()


# --- formatting ----------------------------------------------------------
SESSION_NAMES = {"FN": "Forenoon", "AN": "Afternoon"}


def fmt_alloc(a: Allocation) -> str:
    e = html.escape
    return (
        f"🆔 KTU ID: <code>{e(a.ktu_id)}</code>\n"
        f"📘 Course: <b>{e(a.course)}</b>\n"
        f"📅 Date: <b>{a.exam_date:%d-%m-%Y}</b> ({weekday(a.exam_date)})\n"
        f"🕘 Session: <b>{a.session}</b> ({SESSION_NAMES.get(a.session, a.session)})\n"
        f"🚪 Room: <b>{e(a.room)}</b>\n"
        f"💺 Seat: <b>{e(a.seat)}</b>"
    )


def fmt_change(c: Change) -> str:
    if c.is_update:
        head = "⚠️ <b>Seat changed</b> (revised arrangement)\n"
        was = f"\n<s>Was: Room {html.escape(c.old_room)}, Seat {html.escape(c.old_seat)}</s>"
    else:
        head = "🪑 <b>Exam seat allotted</b>\n"
        was = ""
    return head + "\n" + fmt_alloc(c.new) + was


def fmt_sessions(keys) -> str:
    """'02-12-2026 FN, 02-12-2026 AN' from (date, session) pairs, FN before AN."""
    ordered = sorted(set(keys), key=lambda k: (k[0], k[1] != "FN"))
    return ", ".join(f"{d:%d-%m-%Y} {s}" for d, s in ordered)


FOOTER ="\n\n<i>Shared via ExamRoom. Double-check on the notice board.</i>"

HELP = (
    "<b>ExamRoom</b>: get your KTU exam seat the moment the seating PDF is out.\n\n"
    "<b>Register:</b> <code>/register MDL23ME048</code>\n"
    "<b>Check now:</b> just send your KTU ID, or /seat\n"
    "<b>Your IDs:</b> /myids\n"
    "<b>Stop:</b> <code>/unregister MDL23ME048</code> or /unregister for all\n\n"
    "<b>Got the seating PDF?</b> Forward it here and everyone registered "
    "gets notified. A Google Drive link or a photo of its QR code works too."
)


# --- sending -------------------------------------------------------------
async def safe_send(bot, chat_id: int, text: str) -> bool:
    for attempt in range(3):
        try:
            await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
            return True
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except Forbidden:
            # User blocked the bot or deleted their account: stop messaging them.
            removed = db.unregister(chat_id)
            log.info("chat %s blocked bot; removed %d registrations", chat_id, removed)
            return False
        except TelegramError as exc:
            log.warning("send to %s failed (attempt %d): %s", chat_id, attempt + 1, exc)
            await asyncio.sleep(1)
    return False


async def broadcast(bot, per_chat: dict[int, list[str]], footer: str = FOOTER) -> int:
    sent = 0
    for chat_id, blocks in per_chat.items():
        text = "\n\n━━━━━━━━━━\n\n".join(blocks) + footer
        if await safe_send(bot, chat_id, text):
            sent += 1
        await asyncio.sleep(SEND_DELAY)
    return sent


def group_changes_by_chat(changes: list[Change]) -> dict[int, list[str]]:
    per_chat: dict[int, list[str]] = defaultdict(list)
    for c in sorted(changes, key=lambda c: (c.new.exam_date, c.new.session != "FN")):
        for chat_id in db.chats_for_id(c.new.ktu_id):
            per_chat[chat_id].append(fmt_change(c))
    return per_chat


# --- commands ------------------------------------------------------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ctx.args:  # deep link: t.me/<bot>?start=MDL23ME048
        ctx.args = ctx.args[:1]
        await cmd_register(update, ctx)
        return
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


async def _register_and_reply(update: Update, ktu_id: str) -> None:
    msg = update.effective_message
    new = db.register(update.effective_chat.id, ktu_id)
    text = (
        f"✅ Registered <code>{ktu_id}</code>. You'll be notified when a seating PDF lists you."
        if new else f"ℹ️ <code>{ktu_id}</code> is already registered here."
    )
    upcoming = db.lookup(ktu_id, from_date=today())
    if upcoming:
        text += "\n\nAlready allotted:\n\n" + "\n\n".join(fmt_alloc(a) for a in upcoming)
    await msg.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_register(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text(
            "Send it like this: <code>/register MDL23ME048</code>", parse_mode=ParseMode.HTML
        )
        return
    ktu_id = normalize_ktu_id("".join(ctx.args))
    if not ktu_id:
        await msg.reply_text("That doesn't look like a KTU ID (e.g. MDL23ME048).")
        return
    if len(db.ids_for_chat(update.effective_chat.id)) >= 10:
        await msg.reply_text("You can register up to 10 IDs. Remove one with /unregister first.")
        return
    await _register_and_reply(update, ktu_id)


async def cmd_unregister(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    ktu_id = normalize_ktu_id("".join(ctx.args)) if ctx.args else None
    if ctx.args and not ktu_id:
        await update.effective_message.reply_text("That doesn't look like a KTU ID.")
        return
    n = db.unregister(chat_id, ktu_id)
    if n:
        what = f"<code>{ktu_id}</code>" if ktu_id else "all your IDs"
        text = f"🗑 Unregistered {what}. No more notifications for it."
    else:
        text = "Nothing to unregister."
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_myids(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ids = db.ids_for_chat(update.effective_chat.id)
    text = (
        "Registered IDs:\n" + "\n".join(f"• <code>{i}</code>" for i in ids)
        if ids else "No IDs registered. Use <code>/register MDL23ME048</code>"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def _reply_lookup(update: Update, ktu_id: str, offer_register: bool) -> None:
    allocs = db.lookup(ktu_id, from_date=today())
    if allocs:
        text = "\n\n━━━━━━━━━━\n\n".join(fmt_alloc(a) for a in allocs)
    else:
        text = f"No upcoming seat found for <code>{ktu_id}</code> yet."
    markup = None
    if offer_register and ktu_id not in db.ids_for_chat(update.effective_chat.id):
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🔔 Notify me for {ktu_id}", callback_data=f"reg:{ktu_id}")]]
        )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def cmd_seat(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ctx.args:
        ktu_id = normalize_ktu_id("".join(ctx.args))
        if not ktu_id:
            await update.effective_message.reply_text("That doesn't look like a KTU ID.")
            return
        await _reply_lookup(update, ktu_id, offer_register=True)
        return
    ids = db.ids_for_chat(update.effective_chat.id)
    if not ids:
        await update.effective_message.reply_text(
            "Send <code>/seat MDL23ME048</code> or register first with /register.",
            parse_mode=ParseMode.HTML,
        )
        return
    for ktu_id in ids:
        await _reply_lookup(update, ktu_id, offer_register=False)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A bare KTU ID in a private chat = look it up and offer to register."""
    text = update.effective_message.text
    ktu_id = normalize_ktu_id(text)
    if ktu_id:
        await _reply_lookup(update, ktu_id, offer_register=True)
    elif "://" in text:
        await update.effective_message.reply_text(
            "I can only open Google Drive links. Send the PDF's Drive link, or the PDF itself."
        )
    else:
        await update.effective_message.reply_text(
            "Send your KTU ID (e.g. MDL23ME048), or /help.", parse_mode=ParseMode.HTML
        )


async def on_register_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    ktu_id = normalize_ktu_id(q.data.split(":", 1)[1])
    if ktu_id:
        await q.edit_message_reply_markup(None)
        await _register_and_reply(update, ktu_id)


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in ADMIN_IDS:
        return
    chats, ids = db.count_registrations()
    await update.effective_message.reply_text(f"{chats} chats, {ids} distinct KTU IDs registered.")


async def cmd_whoami(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        f"Your Telegram user ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML
    )


# --- PDF intake ----------------------------------------------------------
def _is_private(update: Update) -> bool:
    return update.effective_chat.type == ChatType.PRIVATE


async def _reply_private(update: Update, text: str) -> None:
    """Explain a problem in private chats; stay quiet in groups."""
    if _is_private(update):
        await update.effective_message.reply_text(text)


async def _may_upload(update: Update) -> bool:
    if TRUSTED_UPLOADERS and update.effective_user.id not in TRUSTED_UPLOADERS:
        await _reply_private(update, "Only approved uploaders can submit seating PDFs to this bot.")
        return False
    return True


def _too_big(file_size: int | None) -> bool:
    return bool(file_size and file_size > MAX_PDF_MB * 1024 * 1024)


async def _download_attachment(attachment) -> bytes:
    return bytes(await (await attachment.get_file()).download_as_bytearray())


async def on_pdf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.effective_message.document
    if not await _may_upload(update):
        return
    if _too_big(doc.file_size):
        await _reply_private(update, f"That PDF is over {MAX_PDF_MB:g} MB, too big to be a seating list.")
        return
    await _ingest_pdf(update, ctx, await _download_attachment(doc))


async def on_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A message containing a Google Drive link (or a short link to one)."""
    if await _may_upload(update):
        await _ingest_links(update, ctx, links.message_links(update.effective_message))


async def on_image(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A photo or image file: use a link in its caption, else look for a QR code."""
    msg = update.effective_message
    if not await _may_upload(update):
        return
    urls = links.message_links(msg)
    if not urls:
        image = msg.photo[-1] if msg.photo else msg.document  # last photo size is the largest
        if _too_big(image.file_size):
            await _reply_private(update, "That image is too large. Send a smaller photo of the QR code.")
            return
        try:
            codes = await asyncio.to_thread(links.read_qr, await _download_attachment(image))
        except links.LinkError as exc:
            await _reply_private(update, f"❌ {exc}")
            return
        if not codes:
            await _reply_private(
                update,
                "I couldn't find a QR code in that image. Try a closer, sharper photo, "
                "or send the PDF or its Google Drive link.",
            )
            return
        urls = links.supported_links(codes)
        if not urls:
            await _reply_private(update, "That QR code doesn't lead to a Google Drive file.")
            return
    await _ingest_links(update, ctx, urls)


async def _ingest_links(update: Update, ctx: ContextTypes.DEFAULT_TYPE, urls: list[str]) -> None:
    for url in urls:
        try:
            data = await links.fetch_pdf(url, int(MAX_PDF_MB * 1024 * 1024))
        except links.RecentlyDownloaded as exc:
            await _reply_private(update, f"👍 {exc}")
            continue
        except links.LinkError as exc:
            log.info("link from %s rejected: %s", update.effective_user.id, exc)
            await _reply_private(update, f"❌ {exc}")
            continue
        await _ingest_pdf(update, ctx, data)


async def _ingest_pdf(update: Update, ctx: ContextTypes.DEFAULT_TYPE, data: bytes) -> None:
    """Parse a PDF from any source, store its seats and notify registered students."""
    msg = update.effective_message
    user = update.effective_user
    private = _is_private(update)
    pdf_hash = hashlib.sha256(data).hexdigest()

    async with _upload_lock:
        if db.pdf_seen(pdf_hash):
            if private:
                await msg.reply_text("👍 Already have this one. Everyone's been notified.")
            return
        try:
            result = await asyncio.to_thread(parse_pdf, data)
        except ParseError as exc:
            if private:
                await msg.reply_text(f"❌ Couldn't read a seating arrangement from that PDF.\n{exc}")
            return
        except Exception:
            log.exception("parse failed")
            if private:
                await msg.reply_text("❌ Something went wrong reading that PDF.")
            return

        # Exams before today are over: don't store them or notify anyone.
        cutoff = today()
        upcoming = [a for a in result.allocations if a.exam_date >= cutoff]
        past_sessions = fmt_sessions(k for k in result.exam_dates if k[0] < cutoff)
        if not upcoming:
            log.info("PDF from %s ignored: past exam %s", user.id, past_sessions)
            if private:
                await msg.reply_text(
                    f"🗓 This PDF is for a past exam ({past_sessions}), so there's nothing to do."
                )
            return

        db.purge_before(cutoff)
        changes = db.upsert_allocations(upcoming, pdf_hash)
        sessions = fmt_sessions({(a.exam_date, a.session) for a in upcoming})
        rooms = {(a.exam_date, a.session, a.room) for a in upcoming}
        summary = f"{sessions}: {len(upcoming)} students, {len(rooms)} rooms, {len(changes)} new/changed"
        db.record_pdf(pdf_hash, user.id, summary)
        per_chat = group_changes_by_chat(changes)

    log.info("PDF from %s: %s; notifying %d chats", user.id, summary, len(per_chat))
    skipped = f"\n(Skipped past exam: {past_sessions})" if past_sessions else ""
    await msg.reply_text(
        f"✅ Parsed <b>{html.escape(sessions)}</b>\n"
        f"{len(upcoming)} students in {len(rooms)} rooms "
        f"({len(changes)} new or changed).{html.escape(skipped)}\n"
        f"🔔 Notifying {len(per_chat)} registered chat(s). Thanks for sharing!",
        parse_mode=ParseMode.HTML,
    )
    if per_chat:
        ctx.application.create_task(broadcast(ctx.bot, per_chat))


# --- background cleanup --------------------------------------------------
def purge_expired() -> int:
    """Delete seats 24 hours after the start of their exam date, i.e. once that day is over."""
    removed = db.purge_before(today())
    if removed:
        log.info("deleted %d seat allocations for past exams", removed)
    return removed


def _until_next_purge(now: datetime) -> float:
    """Seconds until just after midnight, but at most an hour in case the clock changes."""
    midnight = datetime.combine(now.date() + timedelta(days=1), time.min, now.tzinfo)
    return min((midnight - now).total_seconds() + 1, 3600)


async def purge_loop() -> None:
    while True:
        try:
            purge_expired()
        except Exception:
            log.exception("deleting past seats failed; will retry")
        await asyncio.sleep(_until_next_purge(datetime.now(TZ)))


async def _start_background(app: Application) -> None:
    app.bot_data["purge_task"] = asyncio.create_task(purge_loop())


async def _stop_background(app: Application) -> None:
    task = app.bot_data.pop("purge_task", None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _HasLink(filters.MessageFilter):
    def filter(self, message) -> bool:
        return bool(links.message_links(message))


# --- main ----------------------------------------------------------------
def build_app(token: str) -> Application:
    app = (
        Application.builder()
        .token(token)
        .post_init(_start_background)
        .post_stop(_stop_background)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("register", cmd_register))
    app.add_handler(CommandHandler("unregister", cmd_unregister))
    app.add_handler(CommandHandler("myids", cmd_myids))
    app.add_handler(CommandHandler("seat", cmd_seat))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("whoami", cmd_whoami))
    app.add_handler(CallbackQueryHandler(on_register_button, pattern=r"^reg:"))
    app.add_handler(
        MessageHandler(filters.Document.PDF | filters.Document.FileExtension("pdf"), on_pdf)
    )
    # block=False: a slow download must not hold up everyone else's messages.
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_image, block=False))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & _HasLink(), on_link, block=False)
    )
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_text)
    )
    return app


def main() -> None:
    global db
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Set BOT_TOKEN (from @BotFather) in .env or the environment.")
    db = DB(DB_PATH)
    app = build_app(token)
    log.info("ExamRoom bot starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
