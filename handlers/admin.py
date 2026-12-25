# handlers/admin.py
"""
Admin-only handlers.

Commands:
  /admin  — show admin panel
  /stats  — quick stats

Broadcast helper used by message_handler when waiting_for == "broadcast".
"""

import asyncio
from datetime import datetime
from html import escape

from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

from config import ADMIN_ID, ZENEX_API_KEY, A2_API_KEY
from utils.logger import get_logger
from utils.state import user_data
from keyboards.menus import admin_keyboard, admin_keyboard_s3
from handlers.helpers import safe_edit, init_user
from panels.s3 import (
    get_numbers_pool,
    s3_get_user_count,
    s3_users_db,
    SERVICE_LABELS,
    parse_pool_key,
    otp_cache,
    tg_load_all,
)

logger = get_logger(__name__)

_back_btn = [[InlineKeyboardButton("◀️ Back", callback_data="admin_main",
                                    api_kwargs={"style": "primary"})]]


def _pool_counts() -> str:
    """One line per service: how many numbers are in its pools."""
    totals = {key: 0 for key in SERVICE_LABELS}
    for pk, nums in get_numbers_pool().items():
        totals[parse_pool_key(pk)[1]] += len(nums)
    return "".join(f"📱 {SERVICE_LABELS[k]} pool: `{v}`\n" for k, v in totals.items())


async def _api_status() -> str:
    """Ask each panel for its ranges right now (cache skipped)."""
    from config import YESMS_API_KEY
    from panels import a1, a2, a3

    async def check(name, key, cache, fetch):
        if not key:
            return f"{name}: ❌ API key নেই"
        cache["time"] = 0
        before = cache["data"]
        try:
            ranges = await fetch()
        except Exception as e:
            logger.error(f"API status {name}: {e}")
            ranges = []
        # on failure the panels hand back the old cached list
        if not ranges or ranges is before:
            return f"{name}: ⚠️ response পাওয়া যায়নি"
        return f"{name}: ✅ চলছে ({len(ranges)} ranges)"

    lines = await asyncio.gather(
        check("A1", ZENEX_API_KEY, a1._zenex_ranges_cache, a1.zenex_get_active_ranges),
        check("A2", A2_API_KEY, a2._ranges_cache, a2.a2_get_active_ranges),
        check("A3", YESMS_API_KEY, a3._ranges_cache, a3.a3_get_active_ranges),
    )
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════
#                  /admin COMMAND
# ══════════════════════════════════════════════════════════

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if user_id != ADMIN_ID:
        await update.message.reply_text("❌ Admin only!")
        return
    init_user(user_id)
    await update.message.reply_text(
        "🔧 *Admin Panel*",
        parse_mode="Markdown",
        reply_markup=admin_keyboard(),
    )


# ══════════════════════════════════════════════════════════
#                  /stats COMMAND
# ══════════════════════════════════════════════════════════

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if user_id != ADMIN_ID:
        return
    pool     = get_numbers_pool()
    s3_otp   = sum(1 for k in otp_cache if k.startswith("s3:"))
    total    = s3_get_user_count()
    now      = datetime.now().strftime("%Y-%m-%d %H:%M")
    msg = (
        f"📊 *Stats*\n\n"
        f"👥 Users: `{total}`\n"
        f"{_pool_counts()}"
        f"🔴 S3 OTPs: `{s3_otp}`\n"
        f"🆕 A1: {'✅' if ZENEX_API_KEY else '❌'}\n"
        f"⚡ A2: {'✅' if A2_API_KEY else '❌'}\n"
        f"🕐 {now}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


# ══════════════════════════════════════════════════════════
#                  BROADCAST
# ══════════════════════════════════════════════════════════

async def do_broadcast(bot, message=None, message_text: str = "") -> tuple[int, int]:
    """
    Broadcast to all users.
    If message object provided — copy it (text, photo, video, sticker, GIF,
    document, audio, voice, video note, caption — everything).
    Otherwise sends message_text as plain text.
    Handles Telegram flood limits (RetryAfter). Returns (sent, failed).
    """
    from panels.s3 import s3_get_all_users
    user_ids = list(s3_get_all_users())
    sent = failed = 0
    for uid_str in user_ids:
        try:
            uid = int(uid_str)
        except (TypeError, ValueError):
            failed += 1
            continue

        for _attempt in range(3):
            try:
                if message:
                    await bot.copy_message(
                        chat_id=uid,
                        from_chat_id=message.chat_id,
                        message_id=message.message_id,
                    )
                else:
                    await bot.send_message(uid, message_text)
                sent += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(float(e.retry_after) + 1)
            except (Forbidden, BadRequest) as e:
                # user blocked the bot / chat not found — no point retrying
                logger.warning(f"Broadcast skipped for {uid_str}: {e}")
                failed += 1
                break
            except Exception as e:
                logger.warning(f"Broadcast failed for {uid_str}: {e}")
                failed += 1
                break
        else:
            failed += 1   # still flood-limited after 3 tries

        await asyncio.sleep(0.05)   # ~20 msg/sec, under Telegram's limit

    logger.info(f"Broadcast done: sent={sent} failed={failed}")
    return sent, failed


_bg_tasks: set = set()


def start_broadcast(bot, admin_chat_id: int, message=None, message_text: str = ""):
    """
    Run do_broadcast in the BACKGROUND so the bot keeps responding to
    other users meanwhile. Reports the result to the admin when finished.
    """
    async def _run():
        try:
            sent, failed = await do_broadcast(bot, message=message, message_text=message_text)
            await bot.send_message(
                admin_chat_id,
                f"✅ Broadcast শেষ\n\n📤 Sent: {sent}\n❌ Failed: {failed}",
            )
        except Exception as e:
            logger.error(f"Broadcast task error: {e}")
            try:
                await bot.send_message(admin_chat_id, f"❌ Broadcast error: {e}")
            except Exception:
                pass

    task = asyncio.create_task(_run())
    _bg_tasks.add(task)                      # keep a reference so it isn't GC'd
    task.add_done_callback(_bg_tasks.discard)
    return task


# ══════════════════════════════════════════════════════════
#                  ADMIN CALLBACK ACTIONS
# ══════════════════════════════════════════════════════════

async def handle_admin_callback(query, user_id: int, action: str, context) -> None:
    """
    Handle all admin_ and s3admin_ callback actions.
    Called from handlers/callbacks.py.
    """
    if user_id != ADMIN_ID:
        await query.answer("❌ Admin only!", show_alert=True)
        return

    # ── Main panel ──
    if action in ("main", "refresh"):
        await safe_edit(query, "🔧 *Admin Panel*",
                        parse_mode="Markdown", reply_markup=admin_keyboard())
        return

    # ── Stats ──
    if action == "stats":
        pool     = get_numbers_pool()
        s3_otp   = sum(1 for k in otp_cache if k.startswith("s3:"))
        total    = s3_get_user_count()
        now      = datetime.now().strftime("%Y-%m-%d %H:%M")
        await safe_edit(query,
            f"📊 *Bot Statistics*\n\n"
            f"👥 Total Users: `{total}`\n"
            f"{_pool_counts()}"
            f"🔴 S3 OTPs (session): `{s3_otp}`\n"
            f"🆕 A1 (ZENEX): {'✅' if ZENEX_API_KEY else '❌'}\n"
            f"⚡ A2 (VOLTX): {'✅' if A2_API_KEY else '❌'}\n\n"
            f"🕐 {now}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── Users ──
    if action == "allusers":
        latest = list(s3_users_db.items())[-20:]
        lines = "\n".join(
            f"<code>{uid}</code> {escape(str(info.get('username') or ''))[:30]}"
            for uid, info in latest
        )
        await safe_edit(query,
            f"👥 <b>Total Users:</b> {s3_get_user_count()}\n\n{lines}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── API status ──
    if action == "apistatus":
        await safe_edit(query, "⏳ Checking...")
        status = await _api_status()
        await safe_edit(query,
            f"📡 API Status\n\n{status}\n\n🕐 {datetime.now().strftime('%H:%M')}",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── A1 panel info ──
    if action == "a1panel":
        try:
            from panels.a1 import zenex_get_active_ranges
            ranges = await zenex_get_active_ranges()
            rc     = len(ranges)
        except Exception:
            rc = 0
        await safe_edit(query,
            f"🆕 *A1 Panel — ZENEX Network*\n\n"
            f"Status: {'✅ Online' if ZENEX_API_KEY else '❌ API Key নেই'}\n"
            f"Active Ranges: `{rc}`\n\n"
            f"🕐 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh Ranges", callback_data="admin_refresh_a1",
                                      api_kwargs={"style": "success"})],
                *_back_btn,
            ]),
        )
        return

    if action == "refresh_a1":
        from panels.a1 import _zenex_ranges_cache, zenex_get_active_ranges
        _zenex_ranges_cache["time"] = 0
        try:
            rc = len(await zenex_get_active_ranges())
        except Exception:
            rc = 0
        await safe_edit(query,
            f"✅ *A1 Ranges Refreshed!*\n\nActive: `{rc}`\n🕐 {datetime.now().strftime('%H:%M')}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── A2 panel info ──
    if action == "a2panel":
        try:
            from panels.a2 import a2_get_active_ranges
            rc = len(await a2_get_active_ranges())
        except Exception:
            rc = 0
        await safe_edit(query,
            f"⚡ *A2 Panel — VOLTX SMS*\n\n"
            f"Status: {'✅ Online' if A2_API_KEY else '❌ API Key নেই'}\n"
            f"Active Ranges: `{rc}`\n\n"
            f"🕐 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh Ranges", callback_data="admin_refresh_a2",
                                      api_kwargs={"style": "success"})],
                *_back_btn,
            ]),
        )
        return

    if action == "refresh_a2":
        from panels.a2 import _ranges_cache, a2_get_active_ranges
        _ranges_cache["time"] = 0
        try:
            rc = len(await a2_get_active_ranges(force=True))
        except Exception:
            rc = 0
        await safe_edit(query,
            f"✅ *A2 Ranges Refreshed!*\n\nActive: `{rc}`\n🕐 {datetime.now().strftime('%H:%M')}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── S4 Shark ──
    if action == "s4panel":
        from database.supabase import fetch_shark_otps_from_supabase
        rows = await fetch_shark_otps_from_supabase()
        await safe_edit(query,
            f"🦈 *S4 Shark Panel — CR API*\n\n"
            f"Recent OTPs (30 min): `{len(rows)}`\n\n"
            f"🕐 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── Broadcast ──
    if action == "broadcast":
        user_data[ADMIN_ID]["waiting_for"] = "broadcast"
        await safe_edit(query,
            "📢 *Broadcast*\n\nMessage পাঠান — text, photo, video, sticker, GIF, file যেকোনো কিছু। সব user কে যাবে:",
            parse_mode="Markdown",
        )
        return

    # ── Clear cache ──
    if action == "clearcache":
        otp_cache.clear()
        await query.answer("🧹 Cache cleared!")
        await safe_edit(query,
            "🧹 *Cache Cleared!*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return

    # ── Restart ──
    if action == "restart":
        await query.answer("♻️ Restarting...")
        await safe_edit(query,
            "♻️ *Bot restarting...*\n\nকিছুক্ষণ পরে আবার চালু হবে।",
            parse_mode="Markdown",
        )
        import sys, os
        await asyncio.sleep(1)
        os.execv(sys.executable, [sys.executable] + sys.argv)
        return

    # ── Stop ──
    if action == "stop":
        await query.answer("🛑 Bot বন্ধ হচ্ছে...")
        await safe_edit(query, "🛑 *Bot stopped by admin.*", parse_mode="Markdown")
        import asyncio as _a
        _a.get_event_loop().stop()
        return

    # ── S3 admin sub-panel ──
    if action == "s3stats":
        pool         = get_numbers_pool()
        total_nums   = sum(len(v) for v in pool.values())
        await safe_edit(query,
            f"📊 *S3 Statistics*\n\n"
            f"👥 S3 Users: `{s3_get_user_count()}`\n"
            f"📱 Total Numbers: `{total_nums}`\n\n"
            f"{_pool_counts()}\n"
            f"🕐 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            parse_mode="Markdown",
            reply_markup=admin_keyboard_s3(),
        )
        return

    if action == "addnumbers":
        user_data[ADMIN_ID]["waiting_for"] = "upload_numbers"
        await safe_edit(query,
            "📤 *Upload Numbers*\n\n"
            "Format: `pool_key` এর জন্য numbers.txt file পাঠান।\n"
            "প্রতি line এ একটি number।",
            parse_mode="Markdown",
        )
        return

    if action == "delete":
        # Show pool list to choose which pool to clear
        pool = get_numbers_pool()
        if not pool:
            await safe_edit(query,
                "❌ কোনো pool নেই।",
                reply_markup=InlineKeyboardMarkup(_back_btn),
            )
            return
        from panels.s3 import get_button_label
        buttons = []
        for pk, nums in sorted(pool.items()):
            if not nums:
                continue
            label = get_button_label(pk)
            buttons.append([InlineKeyboardButton(
                f"🗑 {label} ({len(nums)})",
                callback_data=f"s3admin_deletepool:{pk}",
                api_kwargs={"style": "danger"},
            )])
        buttons.append([InlineKeyboardButton(
            "🗑 সব pool clear করো",
            callback_data="s3admin_deletepool:__ALL__",
            api_kwargs={"style": "danger"},
        )])
        buttons.extend(_back_btn)
        await safe_edit(query,
            "🗑️ *Delete Pool*\n\nকোন pool clear করবে?",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if action.startswith("deletepool:"):
        pool_key = action.split("deletepool:", 1)[1]
        pool     = get_numbers_pool()
        from panels.s3 import get_button_label
        import httpx
        from config import SUPABASE_URL, SUPABASE_KEY
        sb_headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
        }

        if pool_key == "__ALL__":
            total = sum(len(v) for v in pool.values())
            for pk in list(pool.keys()):
                pool[pk] = []
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    await client.delete(
                        f"{SUPABASE_URL}/rest/v1/s3_numbers",
                        params={"status": "eq.available"},
                        headers=sb_headers,
                    )
            except Exception as e:
                logger.error(f"Delete all pools error: {e}")
            await safe_edit(query,
                f"✅ *সব pool cleared!*\n\n🗑 Deleted: `{total}` numbers",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(_back_btn),
            )
        else:
            nums  = pool.get(pool_key, [])
            count = len(nums)
            label = get_button_label(pool_key)
            pool[pool_key] = []
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    await client.delete(
                        f"{SUPABASE_URL}/rest/v1/s3_numbers",
                        params={"pool_key": f"eq.{pool_key}"},
                        headers=sb_headers,
                    )
            except Exception as e:
                logger.error(f"Delete pool {pool_key} error: {e}")
            await safe_edit(query,
                f"✅ *Pool Cleared!*\n\n"
                f"🌍 Pool: `{label}`\n"
                f"🗑 Deleted: `{count}` numbers",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(_back_btn),
            )
        return


    if action == "broadcast_s3":
        user_data[ADMIN_ID]["waiting_for"] = "broadcast"
        await safe_edit(query,
            "📢 *S3 Broadcast*\n\nMessage পাঠান — text, photo, video, sticker, GIF, file যেকোনো কিছু:",
            parse_mode="Markdown",
        )
        return

    if action == "reload":
        await tg_load_all(context.bot)
        pool   = get_numbers_pool()
        total  = sum(len(v) for v in pool.values())
        await safe_edit(query,
            f"✅ *Pool Reloaded!*\n\nTotal Numbers: `{total}`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(_back_btn),
        )
        return
