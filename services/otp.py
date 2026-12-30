# services/otp.py
"""
Unified OTP sender — used by ALL panels (A1, A2, S3, S4 Shark).
"""

import asyncio
import os

from telegram import Bot, InlineKeyboardMarkup, InlineKeyboardButton, CopyTextButton

from config import (
    OTP_CHANNEL_ID,
    OTP_CHANNEL_LINK,
    MAIN_CHANNEL_LINK,
    JOIN_CHANNEL_LINK,
    NUMBER_BOT_LINK,
)
from utils.logger import get_logger
from utils.helpers import escape_mdv2

logger = get_logger(__name__)

_posted_sms_ids: set[str] = set()


# optional second bot that posts in the OTP group
OTP_BOT_TOKEN = os.getenv("OTP_BOT_TOKEN", "").strip()
_otp_bot = None


async def _get_otp_bot():
    global _otp_bot
    if _otp_bot is None and OTP_BOT_TOKEN:
        new_bot = Bot(OTP_BOT_TOKEN)
        await new_bot.initialize()
        _otp_bot = new_bot
    return _otp_bot


async def _safe_send(bot, chat_id: int, text: str, **kwargs) -> None:
    """Send to the OTP group with the OTP bot; the main bot is the backup."""
    try:
        otp_bot = await _get_otp_bot()
        if otp_bot:
            await otp_bot.send_message(chat_id=chat_id, text=text, **kwargs)
            return
    except Exception as e:
        # only the error type: an invalid-token message contains the token
        logger.error(f"OTP bot send failed, using main bot: {type(e).__name__}")
    try:
        await bot.send_message(chat_id=chat_id, text=text, **kwargs)
    except Exception as e:
        logger.error(f"_safe_send error chat_id={chat_id}: {e}")


def format_range(rng: str) -> str:
    """88017 / 88017XXX / +88017*** -> 88017XXX"""
    base = str(rng).upper().replace("+", "").strip().rstrip("X*")
    return f"{base}XXX" if base else ""


def build_channel_post(
    number_text: str, otp: str, app: str, country: str, flag: str,
    raw_sms: str, panel: str, rng: str,
):
    """Layout shared by the OTP channel post and the range post."""
    clean_sms = raw_sms.replace("<#>", "").strip() if raw_sms else ""

    # Detect language
    try:
        from utils.helpers import detect_language_from_sms
        lang = detect_language_from_sms(clean_sms)
    except Exception:
        lang = "English"

    msg = (
        f"{flag} {escape_mdv2(country)}\n\n"
        # no number from the panel: show the range on that line instead
        + (f"\U0001f4f1 Number : {escape_mdv2(number_text)}\n" if number_text
           else f"\U0001f4e1 Range : {escape_mdv2(format_range(rng))}\n") +
        f"\U0001f510 Code : {escape_mdv2(otp)}\n"
        f"\U0001f4cc Panel : {escape_mdv2(panel.upper())} \\| {escape_mdv2(app)}\n"
        f"\U0001f5e3 Language : {escape_mdv2(lang)}"
    )
    if rng and number_text:
        msg += f"\n   range {escape_mdv2(format_range(rng))}"
    if clean_sms:
        quoted = "\n".join(
            f">{escape_mdv2(line)}"
            for line in clean_sms.splitlines()
            if line.strip()
        )
        msg += f"\n\n{quoted}"

    kb_rows = []
    if otp:
        kb_rows.append([InlineKeyboardButton(
            "🔑 COPY OTP",
            copy_text=CopyTextButton(text=otp),
            api_kwargs={"style": "success"},
        )])
    ch_link = OTP_CHANNEL_LINK or MAIN_CHANNEL_LINK or JOIN_CHANNEL_LINK or ""
    bottom  = []
    if ch_link and len(ch_link) > 10:
        bottom.append(InlineKeyboardButton(
            "📢 Main Channel", url=ch_link,
            api_kwargs={"style": "primary"},
        ))
    if NUMBER_BOT_LINK:
        bottom.append(InlineKeyboardButton(
            "🤖 Number Bot", url=NUMBER_BOT_LINK,
            api_kwargs={"style": "danger"},
        ))
    if bottom:
        kb_rows.append(bottom)
    return msg, InlineKeyboardMarkup(kb_rows) if kb_rows else None


async def send_otp_to_channel(
    bot,
    number: str,
    otp: str,
    app: str,
    country: str,
    flag: str,
    raw_sms: str = "",
    panel: str   = "A1",
    rng: str     = "",
) -> None:
    if not OTP_CHANNEL_ID:
        logger.warning("OTP_CHANNEL_ID not set — skipping channel post")
        return

    try:
        app_cap   = app.capitalize()
        clean_num = str(number).replace("+", "").strip()
        if len(clean_num) > 7:
            hidden = "+" + clean_num[:4] + "******" + clean_num[-3:]
        else:
            hidden = clean_num

        # Dedup
        uid = f"ch_{clean_num}_{otp}"
        if uid in _posted_sms_ids:
            return
        _posted_sms_ids.add(uid)
        if len(_posted_sms_ids) > 10_000:
            for k in list(_posted_sms_ids)[:5000]:
                _posted_sms_ids.discard(k)

        clean_sms   = raw_sms.replace("<#>", "").strip() if raw_sms else ""
        panel_label = str(panel).upper()
        # pool numbers have no panel range: use the number's own first 5 digits
        rng = rng or clean_num[:5]

        msg, keyboard = build_channel_post(
            hidden, otp, app_cap, country, flag, raw_sms, panel_label, rng,
        )

        try:
            await _safe_send(
                bot, OTP_CHANNEL_ID, msg,
                parse_mode="MarkdownV2", reply_markup=keyboard,
            )
            logger.info(f"OTP channel post OK: {clean_num} | {otp}")
        except Exception as e:
            logger.warning(f"MarkdownV2 failed, trying plain: {e}")
            plain = f"{flag} {country}\n📱 {hidden}\n🔐 {otp}\n📌 {panel_label} | {app_cap}"
            if clean_sms:
                plain += f"\n\n{clean_sms[:150]}"
            await _safe_send(bot, OTP_CHANNEL_ID, plain, reply_markup=keyboard)

    except Exception as e:
        logger.error(f"send_otp_to_channel error: {e}", exc_info=True)


async def send_otp_to_inbox(
    bot,
    chat_id: int,
    number: str,
    otp: str,
    app: str,
    country: str,
    flag: str,
    raw_sms: str = "",
    panel: str   = "A1",
) -> None:
    try:
        clean_num   = str(number).replace("+", "").strip()
        app_cap     = app.capitalize()
        panel_label = panel.upper()

        header = f"{flag} {country} {app_cap} ({panel_label}) \u2192 \U0001f7e2\n\U0001f4b0 +0.20 Tk credited!"

        buttons = []
        buttons.append([InlineKeyboardButton(
            f"📱 Phone : {clean_num}",
            copy_text=CopyTextButton(text=clean_num),
            api_kwargs={"style": "primary"},
        )])

        row2 = []
        if raw_sms:
            row2.append(InlineKeyboardButton(
                "📋 Full SMS",
                copy_text=CopyTextButton(text=raw_sms[:256]),
                api_kwargs={"style": "success"},
            ))
        if otp:
            row2.append(InlineKeyboardButton(
                f"📋 {otp}",
                copy_text=CopyTextButton(text=otp),
                api_kwargs={"style": "success"},
            ))
        if row2:
            buttons.append(row2)

        await bot.send_message(
            chat_id,
            header,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )

        # Award balance
        try:
            from database.supabase import db_award_otp_balance
            asyncio.create_task(db_award_otp_balance(chat_id))
        except Exception:
            pass

    except Exception as e:
        logger.error(f"send_otp_to_inbox error chat_id={chat_id}: {e}", exc_info=True)
