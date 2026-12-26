# panels/a1.py
"""
A1 Panel — SHARK SMS panel API
──────────────────────────────
Replaces the old ZENEX version. Public function names are unchanged, so
handlers/, services/jobs.py and the admin menu keep working untouched:

  zenex_get_active_ranges(service=None)  -> list[{"range", "service"}]
  zenex_get_number(range_val)            -> dict | None
  zenex_poll_otp(target)                 -> dict | None
  do_get_number_a1(message, user_id, bot)
  _zenex_ranges_cache                    (admin "Refresh Ranges" resets it)

Panel endpoints used (auth header: X-API-Key):
  GET /liveaccess                   services + ranges
  GET /getnum?rid=<range>&count=<n> get number(s)
  GET /success-otp                  latest 100 OTPs of the account

Railway Variables:
  ZENEX_API_KEY = your SHARK SMS API token   (name kept on purpose)
  A1_API_URL    = http://bot.sharksms.dpdns.org   (optional, this is the default)
  A1_STATIC_RANGES = optional fallback if /liveaccess is unavailable, e.g.
                     Facebook=88017XXX,9477XXX|WhatsApp=2297XXX
"""

import asyncio
import os
import re
import time

import httpx

from config import (
    ZENEX_API_KEY,
    ZENEX_CACHE_TTL,
    A1_OTP_BASE_TIMEOUT_SECONDS,
    A1_OTP_EXTEND_SECONDS,
    A1_INSTAGRAM_NUMBER_COUNT,
    A1_DEFAULT_NUMBER_COUNT,
)
from utils.logger import get_logger
from utils.helpers import (
    extract_otp,
    get_flag_by_iso,
    extract_country_code_from_number,
    COUNTRY_FLAGS_CODE,
    COUNTRY_NAMES_CODE,
)
from utils.state import user_data, user_msg, a1_poll_tasks

logger = get_logger(__name__)

# Panel address — read here (not from config.py) so config.py stays untouched.
A1_API_URL = (os.getenv("A1_API_URL") or "http://bot.sharksms.dpdns.org").strip().rstrip("/")

# Optional fallback if /liveaccess is not available on the panel.
# Format: "Facebook=88017XXX,9477XXX|WhatsApp=2297XXX"
A1_STATIC_RANGES = os.getenv("A1_STATIC_RANGES", "").strip()

# The bot menus group ranges by country using the first digits of the range,
# so custom labels like "Shark-Benin-01" are hidden unless this is False.
A1_ONLY_DIGIT_RANGES = True

A1_MAX_PER_REQUEST = 5   # the panel allows up to 5 numbers per /getnum call
_OTP_CACHE_SECONDS = 3   # share one /success-otp call between all polling users

# ── Caches (module-level, reset on restart) ──
_zenex_ranges_cache: dict = {"data": [], "time": 0}
_otp_cache: dict = {"data": [], "time": 0.0}
_otp_lock: asyncio.Lock | None = None


# ══════════════════════════════════════════════════════════
#                  HTTP HELPERS
# ══════════════════════════════════════════════════════════

def _headers() -> dict:
    return {
        "X-API-Key": ZENEX_API_KEY,
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; A1-Bot/1.0)",
    }


async def _get_json(path: str, params: dict | None = None, timeout: int = 15):
    """GET a panel endpoint. Returns (status_code, payload) — payload is None on failure.
    Never logs the token."""
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            res = await client.get(
                A1_API_URL + path, params=params, headers=_headers()
            )
    except httpx.HTTPError as e:
        logger.error(f"A1 {path} request failed: {type(e).__name__}")
        return None, None

    try:
        return res.status_code, res.json()
    except ValueError:
        snippet = res.text[:150].replace("\n", " ")
        logger.error(
            f"A1 {path} invalid JSON | status={res.status_code} "
            f"| content-type={res.headers.get('content-type', '?')} | body={snippet!r}"
        )
        return res.status_code, None


def _digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _oid(entry: dict) -> int:
    try:
        return int(entry.get("otp_id") or 0)
    except (TypeError, ValueError):
        return 0


# ══════════════════════════════════════════════════════════
#                  RANGE FUNCTIONS
# ══════════════════════════════════════════════════════════

async def zenex_get_active_ranges(service: str | None = None) -> list[dict]:
    """
    Fetch ranges from /liveaccess, cached for ZENEX_CACHE_TTL seconds.
    Each item: {"range": "88017XXX", "service": "Facebook"}.
    Pass service= to filter (e.g. "Facebook", "Whatsapp"), case-insensitive.
    """
    global _zenex_ranges_cache

    fresh = (
        (time.time() - _zenex_ranges_cache["time"]) < ZENEX_CACHE_TTL
        and _zenex_ranges_cache["data"]
    )
    if fresh:
        ranges = _zenex_ranges_cache["data"]
    else:
        status, payload = await _get_json("/liveaccess")
        services = None
        if status == 200 and isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                services = data.get("services")

        if isinstance(services, list):
            ranges, seen = [], set()
            for svc in services:
                sid = str(svc.get("sid") or "").strip()
                if not sid:
                    continue
                for raw in svc.get("ranges") or []:
                    rng = str(raw or "").strip()
                    if not rng:
                        continue
                    if rng[0].isdigit():
                        rng = rng.upper().replace("*", "X")
                    elif A1_ONLY_DIGIT_RANGES:
                        continue
                    key = (sid.lower(), rng)
                    if key in seen:
                        continue
                    seen.add(key)
                    ranges.append({"range": rng, "service": sid})
            _zenex_ranges_cache = {"data": ranges, "time": time.time()}
        elif A1_STATIC_RANGES:
            ranges = []
            for block in A1_STATIC_RANGES.split("|"):
                sid, _, vals = block.partition("=")
                for rng in vals.split(","):
                    rng = rng.strip().upper().replace("*", "X")
                    if sid.strip() and rng:
                        ranges.append({"range": rng, "service": sid.strip()})
            _zenex_ranges_cache = {"data": ranges, "time": time.time()}
        else:
            logger.warning(f"A1 liveaccess failed (status={status}), using old cache")
            ranges = _zenex_ranges_cache["data"]

    if service:
        ranges = [r for r in ranges if r.get("service", "").upper() == service.upper()]
    return ranges


# ══════════════════════════════════════════════════════════
#                  NUMBER PROVISION
# ══════════════════════════════════════════════════════════

async def a1_get_numbers(range_val: str, count: int = 1) -> list[dict]:
    """
    GET /getnum — returns up to `count` numbers in ONE request.
    Each item: {"full_number": "+88017...", "digits": "88017...",
                "alloc_id": <id>, "country": "<name or ''>"}
    Empty list on stock-out or error.
    """
    count = max(1, min(A1_MAX_PER_REQUEST, int(count)))
    params = {"rid": range_val}
    if count > 1:
        params["count"] = count
    status, payload = await _get_json("/getnum", params, timeout=30)
    if not isinstance(payload, dict):
        return []

    data = payload.get("data")
    if status != 200 or not isinstance(data, dict):
        meta = payload.get("meta") or {}
        logger.warning(
            f"A1 getnum failed: status={status} meta={meta.get('status')} "
            f"msg={str(payload.get('message'))[:120]}"
        )
        return []

    rows = data.get("allocations")
    if not (isinstance(rows, list) and rows):
        rows = [{
            "id": data.get("id"),
            "number": data.get("no_plus_number") or data.get("full_number"),
            "country": data.get("country"),
        }]

    out, seen = [], set()
    for a in rows:
        digits = _digits(
            a.get("number") or a.get("no_plus_number") or a.get("full_number")
        )
        if not digits or digits in seen:
            continue
        seen.add(digits)
        out.append({
            "full_number": "+" + digits,
            "digits": digits,
            "alloc_id": a.get("id"),
            "country": a.get("country") or "",
        })
    return out


async def zenex_get_number(range_val: str) -> dict | None:
    """Single number (kept for compatibility with the old module)."""
    nums = await a1_get_numbers(range_val, 1)
    return nums[0] if nums else None


# ══════════════════════════════════════════════════════════
#                  OTP POLLING
# ══════════════════════════════════════════════════════════

async def _fetch_success_otps() -> list[dict]:
    """/success-otp with a tiny shared cache, so many users polling at once
    cost only one panel request every few seconds."""
    global _otp_lock
    if _otp_lock is None:
        _otp_lock = asyncio.Lock()

    async with _otp_lock:
        if time.time() - _otp_cache["time"] < _OTP_CACHE_SECONDS:
            return _otp_cache["data"]
        status, payload = await _get_json("/success-otp", timeout=20)
        if status == 200 and isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                _otp_cache["data"] = data
                _otp_cache["time"] = time.time()
        return _otp_cache["data"]


def _entry_number(entry: dict) -> str:
    return _digits(entry.get("full_number") or entry.get("number"))


async def zenex_poll_otp(target_number: str) -> dict | None:
    """
    Latest OTP entry for a number (+88017...) or for a range prefix (88017XXX).
    Returns None if nothing matches. Entry keys: otp_id, allocation_id,
    number, full_number, otp, message, service.
    """
    target = str(target_number or "").strip()
    if not target:
        return None

    if re.search(r"[^0-9+]", target):
        # Range like 88017XXX -> match by prefix. Custom labels are not supported.
        if not target.lstrip("+")[:1].isdigit():
            return None
        prefix = _digits(re.sub(r"[Xx*]+$", "", target))
        if len(prefix) < 3:
            return None
        matches = lambda n: n.startswith(prefix)
    else:
        want = _digits(target)
        if not want:
            return None
        matches = lambda n: n == want or (len(want) >= 7 and n.endswith(want[-7:]))

    best = None
    for entry in await _fetch_success_otps():
        num = _entry_number(entry)
        if num and matches(num) and (best is None or _oid(entry) > _oid(best)):
            best = entry
    return best


async def a1_otps_for(alloc_id, number: str) -> list[dict]:
    """All OTPs of one number (a 2nd OTP on the same number is included),
    oldest first. Uses allocation_id when the panel sends it, else the number."""
    want = _digits(number)
    out = []
    for entry in await _fetch_success_otps():
        entry_alloc = entry.get("allocation_id")
        if alloc_id is not None and entry_alloc is not None:
            if str(entry_alloc) == str(alloc_id):
                out.append(entry)
        elif _entry_number(entry) == want:
            out.append(entry)
    out.sort(key=_oid)
    return out


# ══════════════════════════════════════════════════════════
#              NUMBER ASSIGNMENT + OTP FLOW
# ══════════════════════════════════════════════════════════

async def do_get_number_a1(message, user_id: int, bot) -> None:
    """
    Main entry point for A1 number assignment.

    Flow:
      1. Fetch 1+ numbers from the panel in one request
      2. Show number card to user
      3. Start background OTP poll (20 min window)
      4. On OTP: notify user inbox + broadcast to channel
    """
    from services.otp import send_otp_to_inbox, send_otp_to_channel
    from keyboards.menus import after_number_inline_a1
    from handlers.helpers import init_user

    init_user(user_id)

    range_val    = user_data[user_id].get("range", "")
    service_name = user_data[user_id].get("a1_service", "Facebook New Account")
    zenex_svc    = user_data[user_id].get("a1_zenex_service", "Facebook")
    chat_id      = message.chat.id

    if not range_val:
        await bot.send_message(chat_id, "❌ Range select করা হয়নি!")
        return
    if not ZENEX_API_KEY:
        await bot.send_message(
            chat_id,
            "❌ A1 API key সেট করা নেই! Railway ENV এ ZENEX_API_KEY add করুন।",
        )
        return

    is_instagram = "instagram" in zenex_svc.lower() or "instagram" in service_name.lower()
    fetch_count  = A1_INSTAGRAM_NUMBER_COUNT if is_instagram else A1_DEFAULT_NUMBER_COUNT

    # ── Loading message ──
    existing_msg_id = user_msg.get(chat_id)
    if existing_msg_id:
        class _FakeMsg:
            def __init__(self, mid): self.message_id = mid
        loading_msg = _FakeMsg(existing_msg_id)
    else:
        loading_msg = await bot.send_message(chat_id, "⏳ Searching Number...")
        await asyncio.sleep(1)
        try:
            await bot.edit_message_text(
                "📡 Connecting Server...",
                chat_id=chat_id,
                message_id=loading_msg.message_id,
            )
            await asyncio.sleep(1)
        except Exception:
            pass
        user_msg[chat_id] = loading_msg.message_id

    # ── Fetch numbers (one request) ──
    try:
        numbers = await a1_get_numbers(range_val, fetch_count)
    except Exception as e:
        logger.error(f"A1 get numbers error: {e}")
        numbers = []

    if not numbers:
        try:
            await bot.edit_message_text(
                "❌ Number পাওয়া যায়নি! আবার try করুন।",
                chat_id=chat_id,
                message_id=loading_msg.message_id,
            )
        except Exception:
            pass
        return

    first    = numbers[0]
    code     = extract_country_code_from_number(first["digits"])
    country  = first.get("country") or COUNTRY_NAMES_CODE.get(code, "Unknown")
    flag     = COUNTRY_FLAGS_CODE.get(code) or get_flag_by_iso(country)
    num_list = [n["full_number"] for n in numbers]

    user_data[user_id]["a1_numbers"]      = num_list
    user_data[user_id]["a1_otp_received"] = {}

    # ── Build card ──
    card_text = (
        f"✅ <b>Numbers Assigned!</b>\n\n"
        f"<b>Service:</b> {service_name} [A1]\n"
        f"🌍 <b>Country:</b> {flag} {country}\n"
        f"⏳ <b>Reserved:</b> 20 min\n\n"
        f"📩 OTPs forwarded automatically."
    )
    otp_status: dict[str, bool] = {}

    card_msg_id = loading_msg.message_id
    try:
        await bot.edit_message_text(
            card_text,
            chat_id=chat_id,
            message_id=card_msg_id,
            parse_mode="HTML",
            reply_markup=after_number_inline_a1(num_list, service_name, otp_status),
        )
    except Exception as e:
        logger.warning(f"A1 card edit failed: {e}")

    # ── OTP poll task ──
    async def _poll_a1():
        deadline = {n["full_number"]: time.time() + A1_OTP_BASE_TIMEOUT_SECONDS
                    for n in numbers}
        seen: dict[str, set] = {n["full_number"]: set() for n in numbers}

        # Matching can be by number, so ignore OTPs that were already on the
        # account before this number was handed out (a fresh number has none).
        try:
            for n in numbers:
                for e in await a1_otps_for(n.get("alloc_id"), n["full_number"]):
                    seen[n["full_number"]].add(e.get("otp_id"))
        except Exception:
            pass

        async def _refresh_card():
            try:
                await bot.edit_message_text(
                    card_text,
                    chat_id=chat_id,
                    message_id=card_msg_id,
                    parse_mode="HTML",
                    reply_markup=after_number_inline_a1(num_list, service_name, otp_status),
                )
            except Exception:
                pass

        while True:
            now = time.time()
            if all(now >= deadline.get(n["full_number"], 0) for n in numbers):
                break

            for num_data in numbers:
                full  = num_data["full_number"]
                clean = full.replace("+", "").strip()
                if time.time() >= deadline.get(full, 0):
                    continue

                try:
                    entries = await a1_otps_for(num_data.get("alloc_id"), full)
                except Exception as e:
                    logger.error(f"A1 otp fetch error: {e}")
                    continue

                for entry in entries:
                    key = entry.get("otp_id")
                    if key is None:
                        key = entry.get("otp") or entry.get("message")
                    if key in seen[full]:
                        continue

                    raw_otp  = str(entry.get("otp") or entry.get("message") or "")
                    otp_code = extract_otp(raw_otp) or raw_otp[:10]
                    if not otp_code:
                        continue
                    seen[full].add(key)

                    sms_text = str(entry.get("message") or raw_otp)
                    otp_status[clean] = True
                    deadline[full] = max(
                        deadline.get(full, 0),
                        time.time() + A1_OTP_EXTEND_SECONDS,
                    )

                    try:
                        await send_otp_to_inbox(
                            bot, chat_id, full, otp_code,
                            service_name, country, flag, sms_text, "A1",
                        )
                    except Exception as e:
                        logger.error(f"A1 inbox send error: {e}")

                    try:
                        await send_otp_to_channel(
                            bot, full, otp_code,
                            service_name, country, flag, sms_text, "A1", rng=range_val,
                        )
                    except Exception as e:
                        logger.error(f"A1 channel send error: {e}")

                    await _refresh_card()

            await asyncio.sleep(5)

        # Task finished — remove from tracker
        a1_poll_tasks.pop(user_id, None)

    # Cancel any existing poll for this user
    old_task = a1_poll_tasks.pop(user_id, None)
    if old_task and not old_task.done():
        old_task.cancel()

    task = asyncio.create_task(_poll_a1())
    a1_poll_tasks[user_id] = task
