# main.py
"""
Bot entry point.

Startup sequence:
  1. Validate required config
  2. Build PTB Application
  3. Load S3 number pool from Supabase
  4. Register all handlers
  5. Register background jobs
  6. Start polling
"""

import asyncio
import logging

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from telegram.request import HTTPXRequest

from config import BOT_TOKEN, ADMIN_ID, validate_required_config
from utils.logger import get_logger
from services.jobs import register_jobs
from panels.s3 import tg_load_all

logger = get_logger(__name__)


# ══════════════════════════════════════════════════════════
#                  HANDLER REGISTRATION
# ══════════════════════════════════════════════════════════

def register_handlers(app: Application) -> None:
    from handlers.start import start_handler, message_handler
    from handlers.callbacks import callback_handler
    from handlers.admin import admin_command, stats_command
    from handlers.balance import balance_command, balance_callback

    # ── Commands ──
    app.add_handler(CommandHandler("start",   start_handler))
    app.add_handler(CommandHandler("admin",   admin_command))
    app.add_handler(CommandHandler("stats",   stats_command))
    app.add_handler(CommandHandler("balance", balance_command))
    app.add_handler(CommandHandler("stop",    _stop_handler))

    # ── Callbacks ──
    # Balance/withdraw callbacks are registered first with a pattern filter
    # so they're handled here without touching the main callback_handler.
    app.add_handler(CallbackQueryHandler(balance_callback, pattern=r"^(wd_|withdraw_)"))
    app.add_handler(CallbackQueryHandler(callback_handler))

    # ── Media (photo/video/sticker/GIF/audio/voice/file) ──
    # Admin broadcast mode → broadcast it. Otherwise a .txt file still goes
    # to the S3 number-pool upload handler; everything else is ignored.
    app.add_handler(MessageHandler(
        (
            filters.PHOTO | filters.VIDEO | filters.Sticker.ALL
            | filters.ANIMATION | filters.AUDIO | filters.VOICE
            | filters.VIDEO_NOTE | filters.Document.ALL
        ) & filters.ChatType.PRIVATE,
        _media_handler,
    ))

    # ── Text messages ──
    app.add_handler(MessageHandler(
        filters.TEXT & filters.ChatType.PRIVATE,
        message_handler,
    ))

    logger.info("✅ All handlers registered")


# ══════════════════════════════════════════════════════════
#                  EXTRA COMMAND HANDLERS
# ══════════════════════════════════════════════════════════

async def _stop_handler(update, context):
    """User /stop — cancel all their OTP tasks."""
    from handlers.helpers import cancel_all_otp_tasks, init_user
    from keyboards.menus import main_keyboard
    user_id = update.effective_user.id
    init_user(user_id)
    cancel_all_otp_tasks(user_id)
    await update.message.reply_text(
        "🛑 Auto OTP বন্ধ হয়েছে.",
        reply_markup=main_keyboard(user_id),
    )


async def _media_handler(update, context):
    """Admin broadcast with media, else fall back to .txt pool upload."""
    from config import ADMIN_ID
    from handlers.helpers import init_user
    from handlers.admin import start_broadcast
    from keyboards.menus import main_keyboard
    from utils.state import user_data

    user_id = update.effective_user.id
    init_user(user_id)

    if user_id == ADMIN_ID and user_data[user_id].get("waiting_for") == "broadcast":
        user_data[user_id]["waiting_for"] = None
        start_broadcast(context.bot, update.effective_chat.id, message=update.message)
        await update.message.reply_text(
            "📢 Broadcast শুরু হয়েছে। শেষ হলে result জানানো হবে।",
            reply_markup=main_keyboard(user_id),
        )
        return

    doc = update.message.document
    if doc and (doc.file_name or "").lower().endswith(".txt"):
        await _txt_file_handler(update, context)


async def _txt_file_handler(update, context):
    """Admin uploads a .txt file to add numbers to the S3 pool."""
    import re
    from config import ADMIN_ID
    from panels.s3 import add_numbers_to_pool, count_numbers, is_shark_pool
    from telegram import InlineKeyboardMarkup, InlineKeyboardButton

    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Admin only!")
        return

    doc      = update.message.document
    filename = doc.file_name or ""
    file     = await doc.get_file()
    content  = await file.download_as_bytearray()
    text     = content.decode("utf-8", errors="ignore")

    # Filename: 91.txt | 91_v1.txt | 224_fb.txt
    match = re.match(r'([\d]+(?:[_-](?:v[12]|s\d+))?)', filename, re.IGNORECASE)
    if not match:
        await update.message.reply_text(
            "❌ *Invalid filename!*\n\nFormat:\n`91.txt` — S3 normal\n`91_v1.txt` — Shark (S4)\n`91_v2.txt` — V2 (S5)",
            parse_mode="Markdown",
        )
        return

    base_pool_key = match.group(1).lower().replace("-", "_")
    new_numbers   = [
        line.strip().lstrip("+")
        for line in text.splitlines()
        if line.strip() and len(line.strip()) >= 7
    ]
    if not new_numbers:
        await update.message.reply_text("❌ File empty or invalid format!")
        return

    is_shark = "_v1" in base_pool_key
    is_ivas  = "_v2" in base_pool_key
    context.user_data["pending_numbers"]  = new_numbers
    context.user_data["pending_pool_key"] = base_pool_key

    await update.message.reply_text(
        f"📁 *File:* `{filename}`\n"
        f"📊 *Numbers:* `{len(new_numbers)}`\n"
        f"{'🦈 Shark Panel (S4)' if is_shark else ('🟣 V2 Panel (S5)' if is_ivas else '🔴 S3 (CR API)')}\n\n"
        f"কোন service এর জন্য add করবো?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            *[
                [InlineKeyboardButton(text, callback_data=f"pool_service_{key}",
                                      api_kwargs={"style": "primary"})]
                for key, text in (
                    ("fb", "📘 Facebook"), ("ig", "📸 Instagram"), ("wa", "💬 WhatsApp"),
                    ("x", "✖️ X App"), ("apple", "🍎 Apple"), ("google", "🔍 Google"),
                )
            ],
            [InlineKeyboardButton("📘📸 Facebook + Instagram", callback_data="pool_service_both",
                                   api_kwargs={"style": "success"})],
        ]),
    )


# ══════════════════════════════════════════════════════════
#                  POST-INIT STARTUP
# ══════════════════════════════════════════════════════════

async def post_init(app: Application) -> None:
    """Load S3 pool from Supabase after the bot connects."""
    logger.info("⏳ Loading S3 number pool from Supabase...")
    await tg_load_all(app.bot)
    logger.info("✅ S3 pool loaded. Bot is ready.")


# ══════════════════════════════════════════════════════════
#                  MAIN
# ══════════════════════════════════════════════════════════

def main() -> None:
    validate_required_config()

    # Default HTTPXRequest pool size is 1 — with many concurrent OTP poll
    # loops (A1/S3/S4) all calling send/edit at once, that single connection
    # becomes a bottleneck and causes cascading delays / ReadTimeouts.
    request = HTTPXRequest(
        connection_pool_size=64,
        pool_timeout=10.0,
        connect_timeout=10.0,
        read_timeout=20.0,
        write_timeout=20.0,
    )
    # get_updates uses long-polling and needs its own dedicated connection
    # so it doesn't compete with regular send/edit calls for a pool slot.
    updates_request = HTTPXRequest(
        connection_pool_size=8,
        pool_timeout=10.0,
        connect_timeout=10.0,
        read_timeout=40.0,
        write_timeout=20.0,
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(updates_request)
        .post_init(post_init)
        .concurrent_updates(True)   # one slow handler must not block other users
        .build()
    )

    register_handlers(app)
    register_jobs(app)

    logger.info("🚀 Bot starting...")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
