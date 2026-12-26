# services/jobs.py
"""
APScheduler background jobs — registered once in main.py.

Jobs:
  job_poll_s3_and_shark   — poll CR API (S3) + Supabase shark_otps (S3 V1) every 30s
  job_a1_range_post       — broadcast live A1 ranges to channel every 5 min
  job_a2_range_post       — broadcast live A2 ranges to channel every 5 min
  job_cleanup_sessions    — expire stale S3 user sessions every 10 min
"""

import asyncio
import re
from datetime import datetime, timedelta, timezone

from utils.logger import get_logger
from utils.state import s3_user_sessions

logger = get_logger(__name__)

# ── Range post filter: Facebook, Instagram, WhatsApp ─────
POST_ICONS = {"Facebook": "📘", "Instagram": "📸", "WhatsApp": "💬"}

_SMS_APPS = (
    ("WhatsApp",  re.compile(r"whats\s?app", re.I)),
    ("Instagram", re.compile(r"instagram", re.I)),
    ("Facebook",  re.compile(r"facebook|\bfb\b|\bfb[-:\s]?\d", re.I)),
)
_OTHER_APP_RE = re.compile(
    r"\bimo\b|tiktok|telegram|twitter|\bx\.com\b|snapchat|google|gmail|paypal|amazon|"
    r"microsoft|binance|uber|viber|wechat|signal|discord|linkedin|netflix|botim|likee|"
    r"bigo|truecaller|shopee|apple",
    re.I,
)
_SERVICE_NAMES = {
    "facebook": "Facebook", "fb": "Facebook", "meta": "Facebook",
    "instagram": "Instagram", "ig": "Instagram",
    "whatsapp": "WhatsApp", "wa": "WhatsApp",
}


def post_app(service: str = "", message: str = "") -> str | None:
    """App to show in a range post, or None to skip. The SMS text wins."""
    for app, pattern in _SMS_APPS:
        if pattern.search(message or ""):
            return app
    if _OTHER_APP_RE.search(message or ""):
        return None
    return _SERVICE_NAMES.get((service or "").strip().lower())


# ══════════════════════════════════════════════════════════
#              S3 + S3V1 OTP POLL (every 30s)
# ══════════════════════════════════════════════════════════

async def job_poll_s3_and_shark(context) -> None:
    from panels.s3 import poll_otps_s3
    from panels.s4_shark import poll_shark_otps
    from panels.s5_ivas import poll_ivas_otps
    await asyncio.gather(
        poll_otps_s3(context),
        poll_shark_otps(context),
        poll_ivas_otps(context),
        return_exceptions=True,
    )


# ══════════════════════════════════════════════════════════
#              A1 RANGE POST (every 5 min)
# ══════════════════════════════════════════════════════════

_posted_otps: set[tuple] = set()
_primed_panels: set[str] = set()


def _match_range(number: str, ranges: list) -> dict | None:
    """The active panel range this number belongs to (longest prefix)."""
    best, best_len = None, 0
    for r in ranges or []:
        raw    = str(r.get("range") or r.get("range_id") or r.get("rid") or "")
        prefix = re.sub(r"[+\s]", "", raw).upper().rstrip("X*")
        if len(prefix) >= 4 and number.startswith(prefix) and len(prefix) > best_len:
            best, best_len = {**r, "_range": prefix}, len(prefix)
    return best


async def post_new_otps(bot, panel: str, entries: list, ranges: list, per_app: int) -> None:
    """
    Range post: same layout as the OTP post. Only OTPs that really arrived,
    with their real number. Nothing is made up; incomplete rows are skipped.
    """
    from config import RANGE_CHANNEL_ID
    from services.otp import build_channel_post
    from utils.helpers import (
        extract_otp, extract_country_code_from_number,
        COUNTRY_FLAGS_CODE, COUNTRY_NAMES_CODE,
    )

    found = []
    for e in entries:
        raw_number = str(e.get("full_number") or e.get("number") or "").strip()
        number     = re.sub(r"[+\s-]", "", raw_number)
        if not number.isdigit() or len(number) < 8:   # masked or missing
            continue
        sms = e.get("message") or e.get("full_message") or e.get("sms") or ""
        otp = str(e.get("otp_code") or "") or extract_otp(sms)
        if otp:
            found.append((number, otp, sms, e))

    # first run after a restart: remember old OTPs instead of posting them again
    if panel not in _primed_panels:
        if found:
            _primed_panels.add(panel)
            _posted_otps.update((panel, n, o) for n, o, _, _ in found)
        return

    posted = {app: 0 for app in POST_ICONS}
    for number, otp, sms, e in found:
        key = (panel, number, otp)
        match = _match_range(number, ranges)
        if key in _posted_otps or not match:
            continue
        app = post_app(str(e.get("service") or match.get("service") or ""), sms)
        if not app or posted[app] >= per_app:
            continue
        code = extract_country_code_from_number(number)
        text, keyboard = build_channel_post(
            f"{number[:4]}******{number[-3:]}", otp, app,
            COUNTRY_NAMES_CODE.get(code, code), COUNTRY_FLAGS_CODE.get(code, "🌍"),
            sms, panel, match["_range"],
        )
        try:
            await bot.send_message(chat_id=RANGE_CHANNEL_ID, text=text,
                                   parse_mode="MarkdownV2", reply_markup=keyboard)
            _posted_otps.add(key)
            posted[app] += 1
            await asyncio.sleep(1)
        except Exception as err:
            logger.error(f"{panel} range post error: {err}")


async def post_console(bot, panel: str, rows: list, per_app: int) -> None:
    """Range post from live console rows, which carry a range but no number."""
    from config import RANGE_CHANNEL_ID
    from services.otp import build_channel_post
    from utils.helpers import (
        extract_otp, extract_country_code_from_number,
        COUNTRY_FLAGS_CODE, COUNTRY_NAMES_CODE,
    )

    posted = {app: 0 for app in POST_ICONS}
    for r in rows or []:
        raw    = str(r.get("range") or r.get("range_id") or "")
        prefix = re.sub(r"[+\s]", "", raw).upper().rstrip("X*")
        if not prefix.isdigit() or len(prefix) < 4:
            continue
        sms = r.get("message") or ""
        otp = str(r.get("otp") or "") or extract_otp(sms)
        if not otp or any(k[0] == panel and k[2] == otp for k in _posted_otps):
            continue
        service = (r.get("service") or r.get("app") or r.get("platform")
                   or r.get("sid") or "")
        app = post_app(str(service), sms)
        if not app or posted[app] >= per_app:
            continue
        code = extract_country_code_from_number(prefix)
        text, keyboard = build_channel_post(
            "", otp, app, COUNTRY_NAMES_CODE.get(code, code),
            COUNTRY_FLAGS_CODE.get(code, "🌍"), sms, panel, prefix,
        )
        try:
            await bot.send_message(chat_id=RANGE_CHANNEL_ID, text=text,
                                   parse_mode="MarkdownV2", reply_markup=keyboard)
            _posted_otps.add((panel, prefix, otp))
            posted[app] += 1
            await asyncio.sleep(1)
        except Exception as err:
            logger.error(f"{panel} console post error: {err}")


async def job_a1_range_post(context) -> None:
    from config import ZENEX_API_KEY, RANGE_CHANNEL_ID
    if not ZENEX_API_KEY or not RANGE_CHANNEL_ID:
        return
    from panels.a1 import zenex_get_active_ranges, _fetch_success_otps

    try:
        ranges  = await zenex_get_active_ranges()
        entries = await _fetch_success_otps()
        await post_new_otps(context.bot, "A1", entries, ranges, per_app=1)
    except Exception as e:
        logger.error(f"job_a1_range_post error: {e}")


# ══════════════════════════════════════════════════════════
#              A2 RANGE POST (every 5 min)
# ══════════════════════════════════════════════════════════

async def job_a2_range_post(context) -> None:
    """A2 range post — delegates to panels/a2.py (has full logic + buttons)."""
    from panels.a2 import job_a2_range_post as _a2_job
    await _a2_job(context)


# ══════════════════════════════════════════════════════════
#              A3 RANGE POST (every 2 min)
# ══════════════════════════════════════════════════════════

async def job_a3_range_post(context) -> None:
    """Post new A3 OTPs (real number and code) to the range channel."""
    try:
        from config import YESMS_API_KEY, RANGE_CHANNEL_ID
    except ImportError:
        return
    if not YESMS_API_KEY or not RANGE_CHANNEL_ID:
        return
    from panels.a3 import a3_get_active_ranges, a3_fetch_otps

    try:
        ranges  = await a3_get_active_ranges(force=True)
        entries = await a3_fetch_otps()
        await post_new_otps(context.bot, "A3", entries, ranges, per_app=1)
        await post_console(context.bot, "A3", ranges, per_app=1)
    except Exception as e:
        logger.error(f"job_a3_range_post error: {e}", exc_info=True)


# ══════════════════════════════════════════════════════════
#              SESSION CLEANUP (every 10 min)
# ══════════════════════════════════════════════════════════

async def job_cleanup_sessions(context) -> None:
    cutoff = datetime.now() - timedelta(minutes=30)
    expired = []
    for uid, session in list(s3_user_sessions.items()):
        try:
            t = datetime.fromisoformat(session.get("assigned_time", ""))
            if t < cutoff:
                expired.append(uid)
        except Exception:
            expired.append(uid)
    for uid in expired:
        s3_user_sessions.pop(uid, None)
    if expired:
        logger.info(f"Session cleanup: removed {len(expired)} expired sessions")


# ══════════════════════════════════════════════════════════
#              REGISTRATION
# ══════════════════════════════════════════════════════════

def register_jobs(app) -> None:
    jq = app.job_queue
    jq.run_repeating(job_poll_s3_and_shark, interval=15,  first=5,   name="poll_s3_shark")
    jq.run_repeating(job_a1_range_post,     interval=300, first=60,  name="a1_range_post")
    jq.run_repeating(job_a2_range_post,     interval=120, first=90,  name="a2_range_post")
    jq.run_repeating(job_cleanup_sessions,  interval=600, first=120, name="cleanup_sessions")
    jq.run_repeating(job_a3_range_post,     interval=120, first=30,  name="a3_range_post")
    logger.info("✅ All background jobs registered")
