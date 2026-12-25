# panels/s5_ivas.py
"""
S5 Panel — iVASMS (REST API polling)
────────────────────────────────────
Pool numbers are uploaded by the admin as a txt file named  91_v2.txt  (or
91_v2_fb.txt). The "_v2" in the pool key marks an iVASMS pool.

Every poll:
  • GET /messages from iVASMS (yesterday + today, newest first)
  • skip messages already seen (iVASMS messages have no id, so a hash is used)
  • post each OTP to the OTP channel
  • send it to the users who hold that number in an iVAS (_v2) pool, and add
    their balance reward

iVASMS allows only 10 requests per minute for the whole account, so this module
calls the API at most once every IVAS_MIN_INTERVAL seconds, however often the
scheduler runs it.

Railway Variables:
  IVAS_API_KEY   your iVASMS key (sk_live_...)
  IVAS_API_URL   optional, default https://www.ivasms.com/api/v1
"""

import asyncio
import hashlib
import os
import time
from datetime import datetime, timedelta, timezone

import httpx

from config import (
    OTP_CHANNEL_LINK,
    MAIN_CHANNEL_LINK,
    JOIN_CHANNEL_LINK,
    NUMBER_BOT_LINK,
)
from panels.s3 import (
    s3_find_users_by_number,
    s3_get_session,
    is_ivas_pool,
    _s3_send_with_retry,
)
from utils.logger import get_logger
from utils.helpers import (
    extract_otp,
    extract_country_code_from_number,
    detect_app_from_message,
    hide_number,
    COUNTRY_FLAGS_CODE,
    COUNTRY_NAMES_CODE,
)

logger = get_logger(__name__)

IVAS_API_KEY = os.getenv("IVAS_API_KEY", "").strip()
IVAS_API_URL = (os.getenv("IVAS_API_URL") or "https://www.ivasms.com/api/v1").strip().rstrip("/")

IVAS_MIN_INTERVAL = 20      # seconds between API calls (limit: 10 per minute)
IVAS_PER_PAGE = 200

_seen: dict[str, float] = {}   # message fingerprint -> time seen (insertion ordered)
_primed = False                # first successful poll only records, never sends
_last_call = 0.0
_blocked_until = 0.0           # set when the API answers 429


def _fingerprint(m: dict) -> str:
    raw = "|".join(str(m.get(k, "")) for k in ("received_at", "number", "source", "message"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


async def fetch_ivas_messages() -> list[dict] | None:
    """Returns messages oldest first, [] when there are none, None on failure
    or when the call was skipped by the throttle."""
    global _last_call, _blocked_until

    if not IVAS_API_KEY:
        logger.error("S5: IVAS_API_KEY is not set")
        return None

    now = time.time()
    if now < _blocked_until or now - _last_call < IVAS_MIN_INTERVAL:
        return None
    _last_call = now

    start = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    headers = {"Authorization": f"Bearer {IVAS_API_KEY}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                f"{IVAS_API_URL}/messages",
                params={"per_page": IVAS_PER_PAGE, "start_date": start},
                headers=headers,
            )
    except httpx.HTTPError as e:
        logger.error(f"S5 request failed: {type(e).__name__}")
        return None

    if resp.status_code == 429:
        try:
            wait = int(resp.headers.get("Retry-After") or 60)
        except ValueError:
            wait = 60
        _blocked_until = time.time() + wait
        logger.warning(f"S5 rate limited, pausing {wait}s")
        return None

    try:
        payload = resp.json()
    except ValueError:
        logger.error(f"S5 invalid JSON (status {resp.status_code})")
        return None

    if resp.status_code != 200 or not payload.get("success"):
        err = payload.get("error") or {}
        logger.error(f"S5 API error {resp.status_code}: {err.get('code', 'unknown')}")
        return None

    data = payload.get("data")
    if not isinstance(data, list):
        return []
    return list(reversed(data))   # API is newest first -> oldest first


async def poll_ivas_otps(context) -> None:
    """Scheduler job. Called from services/jobs.py together with S3/S4."""
    global _primed

    from panels.s3 import pool_app_for_number
    from telegram import InlineKeyboardMarkup, InlineKeyboardButton, CopyTextButton
    from services.otp import send_otp_to_channel

    try:
        rows = await fetch_ivas_messages()
        if rows is None:
            return

        # First successful poll after a (re)start: remember what is already
        # there instead of re-posting up to two days of old OTPs.
        if not _primed:
            for m in rows:
                _seen[_fingerprint(m)] = time.time()
            _primed = True
            logger.info(f"S5 iVAS primed with {len(rows)} existing message(s)")
            return

        sent = 0
        for m in rows:
            fp = _fingerprint(m)
            if fp in _seen:
                continue
            _seen[fp] = time.time()
            while len(_seen) > 5000:
                _seen.pop(next(iter(_seen)))

            number  = str(m.get("number", "")).strip().lstrip("+")
            message = str(m.get("message", "")).strip()
            if not number or not message:
                continue

            otp_code = extract_otp(message) or ""
            if not otp_code:
                continue

            code         = extract_country_code_from_number(number)
            flag         = COUNTRY_FLAGS_CODE.get(code, "🌍")
            country_name = COUNTRY_NAMES_CODE.get(code, "Unknown")
            source       = str(m.get("source", "") or "").strip()
            app_cap      = detect_app_from_message(
                message, default_app=pool_app_for_number(number, source.upper() or "FACEBOOK")
            ).capitalize()

            logger.info(f"S5 OTP: {hide_number(number)} | {otp_code} | {app_cap}")

            try:
                await send_otp_to_channel(
                    context.bot, number, otp_code,
                    app_cap, country_name, flag, message, "S3 V2",
                )
                sent += 1
            except Exception as e:
                logger.error(f"S5 channel post error: {e}")

            # ── user inbox: only users holding this number in an iVAS (_v2) pool ──
            for uid in s3_find_users_by_number(number):
                try:
                    session  = s3_get_session(int(uid))
                    pool_key = session.get("pool_key", "") if session else ""
                    if not is_ivas_pool(pool_key):
                        continue

                    header = f"{flag} {country_name} {app_cap} (S3 V2) → 🟢"
                    kb = [[InlineKeyboardButton(
                        f"📱 Phone : {number}",
                        copy_text=CopyTextButton(text=str(number)),
                        api_kwargs={"style": "primary"},
                    )]]
                    row = [
                        InlineKeyboardButton(
                            "📋 Full SMS",
                            copy_text=CopyTextButton(text=message[:256]),
                            api_kwargs={"style": "success"},
                        ),
                        InlineKeyboardButton(
                            f"📋 {otp_code}",
                            copy_text=CopyTextButton(text=otp_code),
                            api_kwargs={"style": "success"},
                        ),
                    ]
                    kb.append(row)

                    delivered = await _s3_send_with_retry(
                        context.bot, int(uid), header,
                        reply_markup=InlineKeyboardMarkup(kb),
                    )
                    if delivered:
                        try:
                            from database.supabase import db_award_otp_balance
                            asyncio.create_task(db_award_otp_balance(int(uid)))
                        except Exception:
                            pass
                    else:
                        logger.error(f"S5 inbox FAILED [{uid}] for {hide_number(number)}")
                except Exception as e:
                    logger.error(f"S5 inbox error [{uid}]: {e}")

        if sent:
            logger.info(f"S5 iVAS poll done: {sent} OTP(s) sent")

    except Exception as e:
        logger.error(f"poll_ivas_otps error: {e}", exc_info=True)
