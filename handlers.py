import os
import re
import json
import base64
import logging
import random
import asyncio
import time
from collections import defaultdict, deque
from typing import Optional
from config import BOT_TOKEN, GROUP_CHAT_ID, GROQ_API_KEYS, NVIDIA_API_KEYS, JINA_API_KEYS
import httpx
from groq import Groq
from database import (
    save_sms_payment,
    save_screenshot_payment,
    get_sms_payment_by_ref,
    is_ref_matched_already,
    cleanup_old_payments,
    confirm_payment,
    get_paid_numbers,
    get_active_settings,
    get_taken_numbers,
    get_user_by_number,
    get_users_by_number,
    add_winner_balance,
    save_winner,
    log_activity,
    find_matching_sms,
    save_user_fingerprint,
    find_user_by_fingerprint,
    find_unmatched_sms_for_user,
    save_payment_claim,
    delete_payment_claim,
    find_payment_claim_by_fingerprint,
    delete_pending_screenshot_payment,
)
from database import save_message_op, get_message_link  # 😱 undo: መልእክት ↔ ሥራ መዝገብ
from database import count_unmatched_sms_for_user
from database import get_user_fingerprints, count_unmatched_sms_for_fingerprints, delete_sms_payment

# FIX: prebooking / winner-pending ወቅት ያለቀው ሰሌዳ በአዲስ ምዝገባ እንዳይተካ።
# bot.py እነዚህን ከራሱ ተመሳሳይ set ጋር ያስተሳስራል (ባዶ ከሆኑ ምንም አያግዱም)።
PREBOOKING_GROUPS = set()
WINNER_PENDING_GROUPS = set()


def _board_frozen(group_id) -> bool:
    return (group_id in PREBOOKING_GROUPS) or (group_id in WINNER_PENDING_GROUPS)
from jina_brain import get_shared_jina_key

logger = logging.getLogger(__name__)
logger.warning("🟢 handlers.py ተጭኗል (VERSION=2026-10-04-zemen-ad-fix)")

_BOLD_SANS_MAP = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _BOLD_SANS_MAP[_c] = chr(0x1D5D4 + _i)
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _BOLD_SANS_MAP[_c] = chr(0x1D5EE + _i)
for _i, _c in enumerate("0123456789"):
    _BOLD_SANS_MAP[_c] = chr(0x1D7EC + _i)


def to_bold_sans(text: str) -> str:
    """Converts plain ASCII text to Mathematical Sans-Serif Bold unicode
    so it renders bold/eye-catching in plain Telegram messages (no parse_mode needed)."""
    return "".join(_BOLD_SANS_MAP.get(ch, ch) for ch in text)


def format_etb(amount) -> str:
    """Formats a prize amount with thousands separators, dropping a trailing .0."""
    amount = float(amount)
    if amount == int(amount):
        return f"{int(amount):,}"
    return f"{amount:,.2f}"


PAYMENT_SUCCESS_MESSAGES = [
    "መልካም ዕድል, ወዳጄ 🙏",
    "መልካም ዕድል, ይቅናህ ቤተሰብ 🙏",
    "መልካም ዕድል 🙏",
    "እሺ ቤተሰብ 🙏 መልካም ዕድል",
]


def _build_claim_reply(amount, confirmed: list, remaining_balance: float, settings: dict = None) -> str:
    """
    NEW: "ልኬያለው" text-claim / URL fingerprint-fallback ክፍያ ማረጋገጫ ጽሁፍ —
    ቀድሞ "<amount> ብር" ብቻ (bare) ይላክ ነበር፣ አሁን ግን screenshot flow's
    ዘይቤ ይከተላል፦
      - ሙሉ ለሙሉ ከተከፈለ (confirmed non-empty): "<amount> ብር ደርሶኛል
        [ቤተሰብ] መልካም ዕድል🙏"
      - ገና ካልበቃ (shortfall አለ): "<amount> ብር ደርሶኛል፣ ለሙሉ/ለግማሽ
        <shortfall> ብር ይጎላል 🙏"
    """
    try:
        amt_display = int(amount) if float(amount).is_integer() else amount
    except (TypeError, ValueError):
        amt_display = amount

    if confirmed:
        variants = [
            f"{amt_display} ብር ደርሶኛል መልካም ዕድል🙏",
            f"{amt_display} ብር ደርሶኛል ቤተሰብ መልካም ዕድል🙏",
        ]
        return random.choice(variants)

    shortfall_msg = ""
    if settings:
        try:
            price_full = float(settings.get("price_full") or 0)
            price_half = float(settings.get("price_half") or 0)
            if remaining_balance is not None:
                if price_half > 0 and remaining_balance < price_half:
                    short = price_half - remaining_balance
                    shortfall_msg = f" ለግማሽ {short:.0f} ይጎላል"
                elif remaining_balance < price_full:
                    short = price_full - remaining_balance
                    shortfall_msg = f" ለሙሉ {short:.0f} ይጎላል"
        except (TypeError, ValueError):
            pass

    return f"{amt_display} ብር ደርሶኛል{shortfall_msg} 🙏"

# Winner-photo digit confidence (0-100). If the primary vision provider's
# self-reported confidence is below this, a second provider is asked to
# confirm before the result is trusted. Tune this based on real logs —
# lower = fewer cross-checks (faster/cheaper) but more risk of a silent
# misread; higher = more cross-checks (slower) but safer.
WINNER_CONFIDENCE_THRESHOLD = 90

# Gemini is the second-opinion provider (only called when Mistral is below
# WINNER_CONFIDENCE_THRESHOLD). Unlike Mistral, Gemini's result is trusted
# outright (no cross-check against Mistral's reading needed) as long as its
# own confidence clears this lower bar.
GEMINI_TRUST_THRESHOLD = 75

# ============================================================
# GROQ KEY ROTATION
# ============================================================

_groq_index = 0
_groq_clients = [Groq(api_key=key) for key in GROQ_API_KEYS] if GROQ_API_KEYS else []

# Model used for Groq text calls (llama-3.3-70b-versatile was deprecated
# by Groq on 2026-06-17). qwen/qwen3.6-27b is Groq's recommended replacement.
# Groq is now used for text-only calls (parse_sms, HTML parsing, Amharic
# descriptions) — all vision/image calls go through Mistral/Gemini instead.
GROQ_TEXT_MODEL = "qwen/qwen3.8-27b"  # 3.6 deprecated by Groq on 2026-09-14


def _get_groq_client() -> Groq:
    global _groq_index
    if not _groq_clients:
        raise RuntimeError("GROQ_API_KEY ያልተቀመጠ!")
    client = _groq_clients[_groq_index]
    _groq_index = (_groq_index + 1) % len(_groq_clients)
    return client


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)


def _strip_think_block(text: str) -> str:
    """Remove any leaked <think>...</think> reasoning block (safety net —
    reasoning_effort='none' should already prevent this on Groq's qwen3.6-27b,
    but we strip defensively in case a provider/model still emits one)."""
    if not text:
        return text
    return _THINK_BLOCK_RE.sub("", text).strip()


def _extract_json_object(text: str) -> str:
    """Pull out just the {...} object from a response, even if the model
    wrapped it in prose/explanation (e.g. a provider narrating its reasoning
    before the JSON, or markdown fences). Falls back to the original text
    (after fence-stripping) if no braces are found, so json.loads still
    gets a fair shot and raises a normal, catchable error."""
    if not text:
        return text
    cleaned = re.sub(r"^```json\s*", "", text)
    cleaned = re.sub(r"^```\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start:end + 1]
    return cleaned.strip()


# የጽሑፍ ጥሪ ሞዴሎች በቅደም ተከተል። ዋናው qwen ነው፤ ገደቡ (limit) ሲደርስበት ወደ ቀጣዩ ይሄዳል፣
# የቀን ገደብ ካለቀ እስከ ነገ ይቀመጣል፤ የደቂቃ ገደብ ከሆነ ከጥቂት ሰከንድ በኋላ ራሱ ወደ qwen ይመለሳል።
GROQ_TEXT_MODELS = [GROQ_TEXT_MODEL, "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
_groq_blocked_until = {}   # (ሞዴል, key ቁጥር) -> ጊዜ (time.time()) እስከዚህ ድረስ ይዘለላል
_TRY_AGAIN_RE = re.compile(r"try again in\s*(?:(\d+)h)?\s*(?:(\d+)m(?!s))?\s*(?:([\d.]+)s)?", re.IGNORECASE)


def _groq_wait_seconds(err_text: str) -> float:
    """የቀን ገደብ (RPD/TPD) ካለቀ ሞዴሉ እስከ ነገ (00:00 UTC) ይቀመጣል — በ14 ደቂቃ እየተመላለሰ
    አይሞክርም። የደቂቃ ገደብ (RPM/TPM) ከሆነ Groq የነገረውን አጭር ጊዜ ብቻ ይጠብቃል።"""
    low = (err_text or "").lower()
    if "per day" in low or "(rpd)" in low or "(tpd)" in low:
        now = time.time()
        next_midnight = (int(now // 86400) + 1) * 86400
        return next_midnight - now + 60
    m = _TRY_AGAIN_RE.search(err_text or "")
    if m and any(m.groups()):
        h, mi, sec = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(sec or 0) + 2
    return 60.0


async def _call_groq_with_rotation(messages: list, max_tokens: int = 300) -> str:
    global _groq_index
    total_keys = len(_groq_clients)
    if not total_keys:
        raise RuntimeError("GROQ_API_KEY ያልተቀመጠ!")
    last_error = None
    for sweep in range(2):                     # ሁሉም ከተዘጉ አንዴ አጭር ጠብቆ እንደገና
        for model in GROQ_TEXT_MODELS:
            is_gpt_oss = model.startswith("openai/gpt-oss")
            for _ in range(total_keys):
                now = time.time()
                key_idx = None
                for off in range(total_keys):
                    i = (_groq_index + off) % total_keys
                    if _groq_blocked_until.get((model, i), 0) <= now:
                        key_idx = i
                        break
                if key_idx is None:
                    logger.info(f"⏭️ [Groq] {model} በሁሉም key ተይዟል — ወደ ቀጣዩ ሞዴል")
                    break
                _groq_index = (key_idx + 1) % total_keys
                key_num = key_idx + 1
                client = _groq_clients[key_idx]
                try:
                    response = await asyncio.to_thread(
                        lambda c=client, m=model, g=is_gpt_oss: c.chat.completions.create(
                            model=m,
                            messages=messages,
                            max_tokens=max_tokens + (400 if g else 0),   # gpt-oss ማሰቡም ከ token ይበላል
                            temperature=0.1,
                            # qwen ወደ thinking ይገባል — "none"፤ gpt-oss "none" አይቀበልም — "low"
                            reasoning_effort="low" if g else "none",
                        )
                    )
                    raw = response.choices[0].message.content or ""
                    text = _strip_think_block(raw.strip())
                    logger.info(f"ℹ️ [Groq] ጥሬ መልስ (key {key_num}, {model}): {raw[:300]!r}")
                    if not text:
                        logger.warning(f"⚠️ [Groq] Key {key_num} ({model}) ባዶ መልስ መለሰ")
                        continue
                    logger.info(f"✅ [Groq] Key {key_num}/{total_keys} ተጠቅሟል ({model})")
                    return text
                except Exception as e:
                    last_error = e
                    err_str = str(e)
                    low = err_str.lower()
                    if "429" in low or "rate" in low or "limit" in low:
                        wait = _groq_wait_seconds(err_str)
                        _groq_blocked_until[(model, key_idx)] = time.time() + wait
                        if wait > 3600:
                            logger.warning(f"🚨 [GROQ-DAILY-LIMIT] Key {key_num} ({model}) የቀን ገደብ አልቋል — እስከ ነገ ይቀመጣል")
                        logger.warning(f"⛔ [Groq] Key {key_num} ({model}) ተከልክሏል — ለ{int(wait)} ሰከንድ አይጠቀምም")
                        continue
                    logger.error(f"❌ [Groq] {model} ስህተት (rate limit ያልሆነ): {e} — ወደ ቀጣዩ ሞዴል")
                    break                      # ይህ ሞዴል አይሠራም — ቀጣዩን ሞዴል ይሞክር
        if sweep == 0:
            soonest = min((t for t in _groq_blocked_until.values() if t > time.time()), default=0)
            wait = min(max(soonest - time.time(), 0), 10)
            if wait <= 0:
                break
            logger.info(f"⏳ [Groq] ሁሉም ተይዟል — {int(wait)} ሰከንድ ይጠብቃል...")
            await asyncio.sleep(wait)
    raise RuntimeError(f"All Groq keys/models exhausted or returned empty content: {last_error}")


# Groq vision — used ONLY as a last-resort fallback for analyze_winner_photo
# (Mistral and Gemini are tried first). Kept because this used to work
# reliably before the switch.
GROQ_VISION_MODEL = "qwen/qwen3.8-27b"  # 3.6 deprecated by Groq on 2026-09-14


async def _call_groq_vision_with_rotation(image_base64: str, prompt: str) -> str:
    total_keys = len(_groq_clients)
    max_attempts = total_keys * 2
    for attempt in range(max_attempts):
        client = _get_groq_client()
        key_num = (_groq_index - 1) % total_keys + 1
        try:
            response = await asyncio.to_thread(
                lambda c=client: c.chat.completions.create(
                    model=GROQ_VISION_MODEL,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}},
                            {"type": "text", "text": prompt},
                        ],
                    }],
                    max_tokens=600,
                    temperature=0.1,
                    reasoning_effort="none",
                )
            )
            raw = response.choices[0].message.content or ""
            text = _strip_think_block(raw.strip())
            logger.info(f"ℹ️ [Groq Vision] ጥሬ መልስ (key {key_num}): {raw[:300]!r}")
            if not text:
                logger.warning(f"⚠️ [Groq Vision] Key {key_num} ባዶ መልስ መለሰ — ሙከራ {attempt+1}/{max_attempts}")
                continue
            logger.info(f"✅ [Groq Vision] Key {key_num}/{total_keys} ተጠቅሟል ({GROQ_VISION_MODEL})")
            return text
        except Exception as e:
            err_str = str(e).lower()
            if "rate" in err_str or "429" in err_str or "limit" in err_str:
                logger.warning(f"⛔ [Groq Vision] Key {key_num} ተከልክሏል (rate limit) — ሙከራ {attempt+1}/{max_attempts}")
                if (attempt + 1) % total_keys == 0:
                    logger.info("⏳ [Groq Vision] ሁሉም key ተይዘዋል — 10 ሰከንድ ይጠብቃል...")
                    await asyncio.sleep(10)
                continue
            logger.error(f"❌ [Groq Vision] ስህተት (rate limit ያልሆነ): {e}")
            raise
    raise RuntimeError("All Groq keys exhausted")


# ============================================================
# JINA KEY ROTATION
# ============================================================

def _get_jina_key() -> str:
    return get_shared_jina_key()


# ============================================================
# Z.ai / Mistral ኮድ ተወግዷል — የፎቶ ንባብ አሁን Cloudflare (gemma-3-12b-it) ነው።
# bot.py ይህን ተግባር ስለሚጠራ ባዶ (no-op) ሆኖ ይቆያል።
# ============================================================

def ensure_nvidia_health_task_started():
    return


async def _call_text_ai_mistral_then_groq(messages: list, max_tokens: int = 400) -> str:
    """
    ጽሑፍ ትንተና በቀጥታ ወደ Groq ይሄዳል። parse_sms(), URL-receipt parsing,
    እና Amharic description ሁሉ ይህንኑ ይጠቀማሉ።
    """
    return await _call_groq_with_rotation(messages, max_tokens=max_tokens)


# ============================================================
# GEMINI KEY ROTATION (NVIDIA-style sliding window RPM tracking)
# ============================================================

try:
    from config import GEMINI_API_KEYS
except ImportError:
    GEMINI_API_KEYS = []

# gemini-2.5-flash ለአዲስ API ቁልፎች ተዘግቷል (404 "no longer available to new users")።
# ሞዴሉን በRailway ተለዋዋጭ GEMINI_MODEL መቀየር ይቻላል (ኮድ ሳይነካ)።
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash").strip()
# Which model reads payment screenshots FIRST (one call per photo):
#   "gemini"  → Gemini only; Mistral is used just if Gemini fails (best for Amharic)
#   "mistral" → old behaviour: Mistral first, and Gemini again if the photo is Amharic (2 calls)
SCREENSHOT_PRIMARY = "mistral"
GEMINI_RPM_LIMIT = 8  # conservative vs free-tier ceiling (10-15 RPM/key)
GEMINI_WINDOW_SECONDS = 60
GEMINI_MAX_WAIT_SECONDS = 120
GEMINI_HEALTH_RECHECK_INTERVAL = 7 * 60
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_gemini_index = 0
_gemini_lock = asyncio.Lock()
_gemini_call_times = defaultdict(deque)
_gemini_blocked_until = {}
_gemini_health_task_started = False


def _gemini_prune_window(idx: int, now: float):
    q = _gemini_call_times[idx]
    while q and now - q[0] > GEMINI_WINDOW_SECONDS:
        q.popleft()


# ⚡ KEY ምርጫ (free tier): ቦቱ ለራሱ ምንም የቁጥር ገደብ (ፍሬን) አያስቀምጥም፣ አይጠብቅምም።
# - በዚያ ቅጽበት ትንሽ ሥራ ያለውን key ይመርጣል (በአንድ ጊዜ የሚመጡ ስክሪንሾቶች በkeyዎች ይከፋፈላሉ)
# - Google 429 የመለሰ key ለ GEMINI_BLOCK_COOLDOWN ሰከንድ ይዘለላል
# - ምንም key ከሌለ ወዲያው ስህተት ይመልሳል → analyze_screenshot ወደ Gemma ይሄዳል
GEMINI_BLOCK_COOLDOWN = 60
_gemini_inflight = defaultdict(int)


def _gemini_is_blocked(idx: int, now: float) -> bool:
    t = _gemini_blocked_until.get(idx)
    return t is not None and (now - t) < GEMINI_BLOCK_COOLDOWN


async def _get_available_gemini_key(exclude=()):
    global _gemini_index
    if not GEMINI_API_KEYS:
        raise RuntimeError("GEMINI_API_KEY ያልተቀመጠ!")

    total_keys = len(GEMINI_API_KEYS)
    async with _gemini_lock:
        now = time.time()
        candidates = [
            i for i in range(total_keys)
            if i not in exclude and not _gemini_is_blocked(i, now)
        ]
        if not candidates:
            raise RuntimeError("No Gemini key available (all rate-limited/tried)")

        start = _gemini_index

        def _load(i):
            _gemini_prune_window(i, now)
            # 1) አሁን እየሠራ ያለ ጥሪ ብዛት  2) ባለፈው ደቂቃ የተጠራ ብዛት  3) ተራ
            return (_gemini_inflight[i], len(_gemini_call_times[i]), (i - start) % total_keys)

        idx = min(candidates, key=_load)
        _gemini_index = (idx + 1) % total_keys
        _gemini_inflight[idx] += 1
        _gemini_call_times[idx].append(now)
        return GEMINI_API_KEYS[idx], idx


def _gemini_mark_blocked(idx: int):
    _gemini_blocked_until[idx] = time.time()


def _gemini_clear_blocked(idx: int):
    _gemini_blocked_until.pop(idx, None)


async def _background_recheck_blocked_gemini_keys():
    while True:
        try:
            await asyncio.sleep(GEMINI_HEALTH_RECHECK_INTERVAL)

            for idx in list(_gemini_blocked_until.keys()):
                if idx >= len(GEMINI_API_KEYS):
                    _gemini_blocked_until.pop(idx, None)
                    continue

                key = GEMINI_API_KEYS[idx]
                try:
                    url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent"
                    async with httpx.AsyncClient(timeout=15) as client:
                        res = await client.post(
                            url,
                            json={"contents": [{"parts": [{"text": "ping"}]}]},
                            headers={"x-goog-api-key": key},
                        )
                    if res.status_code == 200:
                        _gemini_clear_blocked(idx)
                        async with _gemini_lock:
                            _gemini_call_times[idx].clear()
                        logger.info(f"✅ [Gemini Health] Key {idx} ነፃ ሆኗል — ወደ ሥራ ተመለሰ")
                    elif res.status_code == 429:
                        logger.info(f"⏳ [Gemini Health] Key {idx} ገና ተይዟል — {GEMINI_HEALTH_RECHECK_INTERVAL//60} ደቂቃ ቆይቶ እንደገና ይፈተሻል")
                        _gemini_mark_blocked(idx)
                    else:
                        logger.warning(f"⚠️ [Gemini Health] Key {idx} ሲፈተሽ ያልተለመደ መልስ መጣ (HTTP {res.status_code})")
                except Exception as e:
                    logger.warning(f"⚠️ [Gemini Health] Key {idx} መፈተሽ አልተቻለም: {e}")
        except Exception as loop_err:
            logger.error(f"❌ [Gemini Health] የkey ፍተሻ loop ስህተት: {loop_err}", exc_info=True)


def ensure_gemini_health_task_started():
    global _gemini_health_task_started
    if _gemini_health_task_started or not GEMINI_API_KEYS:
        return
    _gemini_health_task_started = True
    try:
        asyncio.create_task(_background_recheck_blocked_gemini_keys())
        logger.info("ℹ️ [Gemini Health] የkey ፍተሻ ከጀርባ ተጀመረ")
    except RuntimeError:
        _gemini_health_task_started = False


async def _call_gemini_with_rotation(image_base64: str, prompt: str) -> str:
    total_keys = len(GEMINI_API_KEYS)
    if total_keys == 0:
        raise RuntimeError("GEMINI_API_KEY ያልተቀመጠ!")

    tried = set()
    last_error = None
    last_limited_idx = None

    # እያንዳንዱ key በአንድ ጥሪ ቢበዛ አንድ ጊዜ ይሞከራል፤ ሁሉም ካልሠሩ ስህተት → Gemma
    for attempt in range(total_keys):
        try:
            key, idx = await _get_available_gemini_key(exclude=tried)
        except RuntimeError as e:
            last_error = e
            logger.warning(f"🔁 [Gemini] የሚሠራ key የለም ({e}) — ወደ ቀጣዩ AI (Gemma) ይሄዳል")
            break
        tried.add(idx)

        try:
            url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent"
            payload = {
                "contents": [{
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": "image/jpeg", "data": image_base64}},
                    ]
                }],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 600},
            }
            async with httpx.AsyncClient(timeout=30) as client:
                res = await client.post(url, json=payload, headers={"x-goog-api-key": key})

            if res.status_code == 429:
                logger.warning(f"⛔ [Gemini] Key {idx+1} በGoogle ተከልክሏል (429) — ለ{GEMINI_BLOCK_COOLDOWN} ሰከንድ አይጠቀምም")
                _gemini_mark_blocked(idx)
                last_limited_idx = idx
                last_error = RuntimeError("429 rate limited")
                continue

            if res.status_code >= 400:
                logger.warning(f"⚠️ [Gemini] Key {idx+1} ስህተት መለሰ (HTTP {res.status_code}) — ቀጣዩን key ይሞክራል")
                last_error = RuntimeError(f"HTTP {res.status_code}")
                continue

            data = res.json()
            candidates = data.get("candidates") or []
            raw = ""
            if candidates:
                parts = candidates[0].get("content", {}).get("parts") or []
                raw = "".join(p.get("text", "") for p in parts)
            text = raw.strip()
            logger.info(f"ℹ️ [Gemini] ጥሬ መልስ (key {idx+1}): {raw[:300]!r}")
            if not text:
                logger.warning(f"⚠️ [Gemini] Key {idx+1} ባዶ ወይም የታገደ መልስ መለሰ ({data.get('promptFeedback')}) — ሙከራ {attempt+1}/{total_keys}")
                last_error = RuntimeError("empty response")
                continue
            _gemini_clear_blocked(idx)
            if last_limited_idx is not None and last_limited_idx != idx:
                logger.info(f"🔁 [Gemini] Key ተቀየረ: Key {last_limited_idx+1} → Key {idx+1}")
            logger.info(f"✅ [Gemini] Key {idx+1}/{total_keys} ተጠቅሟል ({GEMINI_MODEL})")
            return text

        except Exception as e:
            # timeout/network ወዘተ — ቀጣዩን key ይሞክር
            last_error = e
            logger.warning(f"⚠️ [Gemini] Key {idx+1} ስህተት: {type(e).__name__}: {e} — ቀጣዩን key ይሞክራል")
            continue
        finally:
            _gemini_inflight[idx] = max(0, _gemini_inflight[idx] - 1)

    raise RuntimeError(f"All Gemini keys failed/unavailable ({len(tried)}/{total_keys} tried): {last_error}")


# ============================================================
# CLOUDFLARE WORKERS AI (gemma-3-12b-it) — ዋና የscreenshot/winner አንባቢ
# Railway variables:
#   CLOUDFLARE_KEYS = id:token  (አንድ account) | CLOUDFLARE_KEY1, CLOUDFLARE_KEY2, ... = id:token (ብዙ)
#   (ድሮው CLOUDFLARE_ACCOUNT_IDS + CLOUDFLARE_API_TOKENS አሁንም ይሠራል)
#   CLOUDFLARE_GEMMA_MODELS = @cf/google/gemma-3-12b-it  (አማራጭ፣ በኮማ የተለዩ)
# ነፃ ድርሻ: በaccount በቀን 10,000 Neurons። ሲያልቅ ያ account ለጊዜው ይዘለላል።
# Variables ካልተቀመጡ → ይህ አንባቢ ስህተት ይመልሳል፣ ጠሪው ወደ Gemini ይሄዳል።
# ============================================================

# ሞዴሎች በተራ ይሞከራሉ (አንዱ 503/ስህተት ቢመልስ ቀጣዩ)። በRailway ተለዋዋጭ CLOUDFLARE_GEMMA_MODELS (በኮማ የተለዩ) መቀየር ይቻላል።
# ሁሉም ምስል የሚያነቡ (vision) ናቸው። CLOUDFLARE_GEMMA_MODEL (አንድ ሞዴል) ከተቀመጠ ከሁሉም ፊት ይሞከራል።
_DEFAULT_CF_MODELS = "@cf/meta/llama-4-scout-17b-16e-instruct,@cf/mistralai/mistral-small-3.1-24b-instruct,@cf/google/gemma-3-12b-it"
CLOUDFLARE_GEMMA_MODELS = [m.strip() for m in os.environ.get("CLOUDFLARE_GEMMA_MODELS", _DEFAULT_CF_MODELS).split(",") if m.strip()]
_single_cf_model = os.environ.get("CLOUDFLARE_GEMMA_MODEL", "").strip()
if _single_cf_model:
    CLOUDFLARE_GEMMA_MODELS = [_single_cf_model] + [m for m in CLOUDFLARE_GEMMA_MODELS if m != _single_cf_model]
CLOUDFLARE_GEMMA_MODEL = CLOUDFLARE_GEMMA_MODELS[0] if CLOUDFLARE_GEMMA_MODELS else ""


def _load_cloudflare_accounts():
    """ሁለት መንገድ ይቀበላል:
    1) አንድ account: CLOUDFLARE_KEYS = id:token
       ብዙ account: CLOUDFLARE_KEY1 = id1:token1, CLOUDFLARE_KEY2 = id2:token2, CLOUDFLARE_KEY3 = ... (ወይም CLOUDFLARE_KEYS ውስጥ በኮማ)
    2) ድሮው: CLOUDFLARE_ACCOUNT_IDS + CLOUDFLARE_API_TOKENS (በኮማ የተለዩ፣ በቅደም ተከተል የተጣመሩ)
    ሁለቱም ከተቀመጡ ሁለቱም ይጣመራሉ (ተደጋጋሚ ጥንድ አንድ ጊዜ ብቻ)።"""
    pairs = []
    # ምንጮች: CLOUDFLARE_KEYS (አንድ ወይም በኮማ ብዙ) + CLOUDFLARE_KEY1, CLOUDFLARE_KEY2, ... (እያንዳንዱ አንድ id:token)
    sources = [("CLOUDFLARE_KEYS", os.environ.get("CLOUDFLARE_KEYS") or "")]
    numbered = sorted(
        (int(m.group(1)), name) for name in os.environ
        for m in [re.fullmatch(r"CLOUDFLARE_KEY(\d+)", name)] if m
    )
    for _, name in numbered:
        sources.append((name, os.environ.get(name) or ""))
    for var_name, raw in sources:
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" not in item:
                logging.getLogger(__name__).warning(f"⚠️ [Cloudflare] {var_name} ውስጥ አንድ ንጥል 'id:token' ቅርጸት የለውም — ተዘሏል")
                continue
            acct, tok = item.split(":", 1)
            acct, tok = acct.strip(), tok.strip()
            if acct and tok and (acct, tok) not in pairs:
                pairs.append((acct, tok))

    ids = [x.strip() for x in (os.environ.get("CLOUDFLARE_ACCOUNT_IDS") or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").split(",") if x.strip()]
    toks = [x.strip() for x in (os.environ.get("CLOUDFLARE_API_TOKENS") or os.environ.get("CLOUDFLARE_API_TOKEN") or "").split(",") if x.strip()]
    legacy = list(zip(ids, toks))
    if ids and len(ids) != len(toks):
        logging.getLogger(__name__).warning(
            f"⚠️ [Cloudflare] የAccount ID ብዛት ({len(ids)}) ከToken ብዛት ({len(toks)}) ጋር አይመሳሰልም — {len(legacy)} ጥንድ ብቻ ይጠቀማል"
        )
    for p in legacy:
        if p not in pairs:
            pairs.append(p)
    return pairs


CLOUDFLARE_ACCOUNTS = _load_cloudflare_accounts()
_cf_blocked_until = {}          # idx -> ጊዜ (time.time()) እስከዚህ ድረስ ይዘለላል
_cf_inflight = defaultdict(int)
_cf_lock = asyncio.Lock()
_cf_index = 0
CF_LIMIT_COOLDOWN = 15 * 60     # 429 / ነፃ ድርሻ ሲያልቅ
CF_ERROR_COOLDOWN = 30          # ሌላ ስህተት ሲመጣ
CF_MODEL_DENIED_COOLDOWN = 60 * 60   # 400/403/404/410 → ይህ ሞዴል ለዚህ account አይሠራም፤ ለ1 ሰዓት ይዘለላል
CF_MODEL_ERROR_COOLDOWN = 30         # 5xx / timeout / ሌላ → ለ30 ሰከንድ ይዘለላል
_cf_model_blocked_until = {}         # (account idx, model) -> ጊዜ


async def _cf_pick_account(exclude=()):
    global _cf_index
    async with _cf_lock:
        now = time.time()
        total = len(CLOUDFLARE_ACCOUNTS)
        cands = [i for i in range(total) if i not in exclude and _cf_blocked_until.get(i, 0) <= now]
        if not cands:
            raise RuntimeError("No Cloudflare account available (all limited/tried)")
        start = _cf_index
        idx = min(cands, key=lambda i: (_cf_inflight[i], (i - start) % total))
        _cf_index = (idx + 1) % total
        _cf_inflight[idx] += 1
        return idx


def _cf_extract_text(data) -> str:
    """OpenAI-ቅርጽ (choices) ወይም native (result.response) መልስ ያነባል።"""
    if not isinstance(data, dict):
        return ""
    node = data.get("result") if isinstance(data.get("result"), dict) else data
    choices = node.get("choices") or data.get("choices") or []
    if choices:
        msg = (choices[0] or {}).get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if content:
            return str(content)
    resp = node.get("response")
    if isinstance(resp, str):
        return resp
    return ""


async def _call_cloudflare_gemma(image_base64: str, prompt: str) -> str:
    total = len(CLOUDFLARE_ACCOUNTS)
    tried = set()
    last_error = None
    for attempt in range(total):
        try:
            idx = await _cf_pick_account(exclude=tried)
        except RuntimeError as e:
            last_error = e
            break
        tried.add(idx)
        acct, token = CLOUDFLARE_ACCOUNTS[idx]
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"
            account_limited = False
            tried_any_model = False
            for model in CLOUDFLARE_GEMMA_MODELS:
                if _cf_model_blocked_until.get((idx, model), 0) > time.time():
                    continue  # በቅርቡ ወድቋል/አይፈቀድም — ጊዜ አናጠፋም
                tried_any_model = True
                try:
                    payload = {
                        "model": model,
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}},
                            ],
                        }],
                        "max_tokens": 1000,
                        "temperature": 0.1,
                    }
                    async with httpx.AsyncClient(timeout=45) as client:
                        res = await client.post(url, json=payload, headers={"Authorization": f"Bearer {token}"})

                    if res.status_code != 200:
                        body = (res.text or "")[:300]
                        limited = res.status_code == 429 or any(w in body.lower() for w in ("neuron", "daily", "quota", "allocation"))
                        last_error = RuntimeError(f"HTTP {res.status_code} ({model})")
                        if limited:
                            # የነፃ ድርሻ ማለቁ ለaccountው ሁሉ ነው — ሌሎች ሞዴሎችን መሞከር ዋጋ የለውም
                            _cf_blocked_until[idx] = time.time() + CF_LIMIT_COOLDOWN
                            account_limited = True
                            logger.warning(f"⛔ [Cloudflare] Account {idx+1} የነፃ ድርሻ አልቋል ወይም ተከልክሏል (HTTP {res.status_code}, {model}) — ለ{CF_LIMIT_COOLDOWN//60} ደቂቃ አይጠቀምም | {body}")
                            break
                        # 503 / 5xx / 404 / 403 → ይህ ሞዴል ብቻ ችግር አለበት፤ ቀጣዩን ሞዴል ይሞክራል
                        denied = res.status_code in (400, 403, 404, 410)
                        _cf_model_blocked_until[(idx, model)] = time.time() + (CF_MODEL_DENIED_COOLDOWN if denied else CF_MODEL_ERROR_COOLDOWN)
                        logger.warning(f"⚠️ [Cloudflare] {model} HTTP {res.status_code} መለሰ — ቀጣዩን ሞዴል ይሞክራል | {body}")
                        continue

                    data = res.json()
                    raw = _cf_extract_text(data)
                    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
                    text = raw.strip()
                    logger.info(f"ℹ️ [Cloudflare] ጥሬ መልስ (account {idx+1}, {model}): {raw[:300]!r}")
                    if not text:
                        logger.warning(f"⚠️ [Cloudflare] {model} ባዶ መልስ መለሰ — ቀጣዩን ሞዴል ይሞክራል")
                        last_error = RuntimeError(f"empty response ({model})")
                        continue
                    logger.info(f"✅ [Cloudflare] Account {idx+1}/{total} ተጠቅሟል ({model})")
                    return text
                except Exception as e:
                    last_error = e
                    _cf_model_blocked_until[(idx, model)] = time.time() + CF_MODEL_ERROR_COOLDOWN
                    logger.warning(f"⚠️ [Cloudflare] {model} ስህተት: {type(e).__name__}: {e} — ቀጣዩን ሞዴል ይሞክራል")
                    continue
            if not tried_any_model and last_error is None:
                last_error = RuntimeError("all models temporarily skipped")
            if not account_limited:
                _cf_blocked_until[idx] = time.time() + CF_ERROR_COOLDOWN
        finally:
            _cf_inflight[idx] = max(0, _cf_inflight[idx] - 1)
    raise RuntimeError(f"All Cloudflare accounts/models failed ({len(tried)}/{total} accounts tried): {last_error}")


async def _call_gemma_with_rotation(image_base64: str, prompt: str) -> str:
    """Cloudflare ምስል አንባቢ ዋና መግቢያ። ካልተዋቀረ ወይም ሲወድቅ ስህተት → ጠሪው ወደ Gemini ይሄዳል።"""
    if not CLOUDFLARE_ACCOUNTS:
        raise RuntimeError("Cloudflare ያልተዋቀረ (CLOUDFLARE_KEYS ወይም CLOUDFLARE_KEY1 = id:token)")
    return await _call_cloudflare_gemma(image_base64, prompt)


# ============================================================
# SMS PARSER
# ============================================================

# የቴሌብር "ተቀብለዋል" SMS ቅርጽ — AI ሳይጠራ በቀጥታ ይነበባል። ቅርጹ ከተቀየረ ወይም አንድ ክፍል ካልተገኘ
# None ይመልሳል፣ parse_sms ወደ AI ይሄዳል (ስለዚህ የቅርጽ ለውጥ ምንም ሊያበላሽ አይችልም)።
_TELEBIRR_RECEIVED_RE = re.compile(
    r"ከ\s*(?P<name>[^()\n]{2,60}?)\s*\((?P<phone>[\d*]{6,15})\)\s*"
    r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*ብር\s*በ\s*[\d/]+\s+[\d:]+\s*ተቀብለዋል"
)
_TELEBIRR_REF_RE = re.compile(r"ቁጥርዎ\s*(?P<ref>[A-Z0-9]{8,14})\s*ነ")


def _parse_telebirr_received_fast(sms: str) -> Optional[dict]:
    try:
        m = _TELEBIRR_RECEIVED_RE.search(sms or "")
        r = _TELEBIRR_REF_RE.search(sms or "")
        if not m or not r:
            return None
        amount = float(m.group("amount").replace(",", ""))
        if amount <= 0:
            return None
        last4 = re.search(r"(\d{4})$", m.group("phone"))
        url = re.search(r"https?://\S+", sms)
        return {
            "is_incoming": True,
            "type": "Telebirr",
            "amount": amount,
            "sender_name": m.group("name").strip(),
            "ref": r.group("ref"),
            "phone_last4": last4.group(1) if last4 else None,
            "account_last4": None,
            "url": url.group(0).rstrip(".,)") if url else None,
        }
    except Exception:
        return None


# የንግድ ባንክ (CBE) "You have received" SMS — ልክ እንደ ቴሌብር AI ሳይጠራ በቀጥታ ይነበባል።
_CBE_RECEIVED_RE = re.compile(
    r"You have received ETB\s*(?P<amount>\d[\d,]*(?:\.\d+)?)\s*from account\s*"
    r"(?P<acc>[\d*]{6,20})\s*\((?P<name>[^()\n]{2,60}?)\)",
    re.IGNORECASE,
)


def _parse_cbe_received_fast(sms: str) -> Optional[dict]:
    try:
        m = _CBE_RECEIVED_RE.search(sms or "")
        if not m or "cbe" not in (sms or "").lower():
            return None
        amount = float(m.group("amount").replace(",", ""))
        if amount <= 0:
            return None
        last4 = re.search(r"(\d{4})$", m.group("acc"))
        # የደረሰኝ link (mbreciept…) — "for feedback" የሆነውን forms.gle አይወስድም
        urls = [u.rstrip(".,)") for u in re.findall(r"https?://\S+", sms)]
        receipt = next((u for u in urls if "forms.gle" not in u and "feedback" not in u.lower()), None)
        return {
            "is_incoming": True,
            "type": "CBE",
            "amount": amount,
            "sender_name": m.group("name").strip(),
            "ref": None,
            "phone_last4": None,
            "account_last4": last4.group(1) if last4 else None,
            "url": receipt,
        }
    except Exception:
        return None


async def parse_sms(sms: str) -> Optional[dict]:
    prompt = """You are an Ethiopian bank SMS parser.

Analyze this SMS and extract payment information.

Rules:
- is_incoming: true only if money was RECEIVED (credited, received). false if money was SENT (transferred, debited).
- type: "Telebirr", "CBE", "Awash", "BOA", or "Other"
- amount: the amount received (not including service charges/VAT)
- sender_name: name of who sent the money (if mentioned). null if not found.
- ref: the transaction/reference number, if the SMS shows one (e.g. Telebirr's transaction number, Awash's "የግብይት ቁጥር", CBE's reference number, or any other bank's transaction ID). Extract it for ANY bank, not just Telebirr. null if no reference number appears in the SMS at all.
- phone_last4: the LAST 4 DIGITS of the sender's phone number, if a phone number appears in the SMS (common for Telebirr). null if not found.
- account_last4: the LAST 4 DIGITS of the SENDER's bank account number (the account money came FROM), if it appears. IMPORTANT: many CBE-style SMS mention TWO accounts — "from account X (Sender Name) to your account Y". X is the sender's account (use this), Y is your own/recipient account (ignore this, never use it). null if not found.
- url: any URL found in the SMS. null if none.

Respond ONLY in this exact JSON format with no extra text:
{
  "is_incoming": true or false,
  "type": "CBE" or "Telebirr" or "Awash" or "BOA" or "Other",
  "amount": <number or null>,
  "sender_name": "<name or null>",
  "ref": "<ref or null>",
  "phone_last4": "<4 digits or null>",
  "account_last4": "<4 digits or null>",
  "url": "<url or null>"
}"""

    fast = _parse_telebirr_received_fast(sms)
    if fast:
        logger.info(f"⚡ [SMS Parse] ቴሌብር በቀጥታ ተነበበ (AI አልተጠራም): ብር={fast['amount']} ref={fast['ref']}")
        return fast

    fast = _parse_cbe_received_fast(sms)
    if fast:
        logger.info(f"⚡ [SMS Parse] CBE በቀጥታ ተነበበ (AI አልተጠራም): ብር={fast['amount']} sender={fast['sender_name']}")
        return fast

    _low = (sms or "").lower()
    if "you have received" in _low and "cbe" in _low:
        logger.warning(
            "🚨 [SMS-FORMAT-CHANGED] የንግድ ባንክ (CBE) SMS ቅርጽ የተቀየረ ይመስላል — ቀጥታ ንባቡ አልተመሳሰለም፣ AI ተጠቅሟል።"
            f" handlers.py ውስጥ _CBE_RECEIVED_RE ን ያስተካክሉ | SMS: {(sms or '')[:400]!r}"
        )
    if "ተቀብለዋል" in (sms or "") and ("ቴሌብር" in sms or "ቴሌኮም" in sms or "telebirr" in _low):
        # የቴሌብር "ተቀብለዋል" SMS ነው ግን ቀጥታ ንባቡ አልተመሳሰለም — ቅርጹ ተቀይሯል ማለት ነው
        _miss = []
        if not _TELEBIRR_RECEIVED_RE.search(sms):
            _miss.append("ስም/ስልክ/ብር/ቀን ክፍል (_TELEBIRR_RECEIVED_RE)")
        if not _TELEBIRR_REF_RE.search(sms):
            _miss.append("የግብይት ቁጥር (_TELEBIRR_REF_RE)")
        logger.warning(
            "🚨 [SMS-FORMAT-CHANGED] የቴሌብር SMS ቅርጽ የተቀየረ ይመስላል — ቀጥታ ንባቡ አልተመሳሰለም፣ AI ተጠቅሟል።"
            f" ያልተገኘው: {', '.join(_miss) or 'ሌላ ምክንያት'} | handlers.py ውስጥ regexውን ያስተካክሉ | SMS: {(sms or '')[:400]!r}"
        )

    try:
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": sms},
        ]
        text = await _call_text_ai_mistral_then_groq(messages)
        text = re.sub(r"^```json\s*", "", text)
        text = re.sub(r"^```\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        parsed = json.loads(text.strip())

        for field in ("sender_name", "ref", "url", "phone_last4", "account_last4"):
            if parsed.get(field) in ("null", "None", "", "N/A"):
                parsed[field] = None

        return parsed

    except Exception as e:
        logger.error(f"❌ [SMS Parse] SMSን ማንበብ አልተቻለም: {e}", exc_info=True)
        return None


# ============================================================
# JINA URL → full payment data
# ============================================================

async def _parse_html_with_groq(html: str, url: str) -> Optional[dict]:
    messages = [
        {"role": "system", "content": """You are an Ethiopian bank receipt parser. Extract payment info from receipt page HTML or text.

Supported banks: CBE, Telebirr, Awash, BOA, Dashen, Abay, Nib, Wegagen, United, Lion, Oromia, Bunna, Berhan, Coopbank, Enat, Amhara, Zemen, and any other Ethiopian bank.

AMOUNT RULES (very important):
- Use ONLY the base transferred/sent amount
- Do NOT use "Total amount debited" or "Total" (includes service charge)
- Do NOT use service charge / VAT / fee amounts
- Look for: "Transferred Amount", "Amount", "የተላከ መጠን", "ክፍያ መጠን"
- If only total is available, subtract service charge to get base amount

SENDER NAME RULES:
- Look for: "Payer", "Sender", "From", "የላኪ ስም", "ላኪ"
- Return full name as shown

REFERENCE RULES:
- Look for: "Reference No", "Transaction ID", "Ref", "Transaction No", "የግብይት ቁጥር"
- Return as-is

LAST-4-DIGIT RULES:
- phone_last4: last 4 digits of sender's/payer's phone number if shown
- account_last4: last 4 digits of the SENDER's/PAYER's bank account (the account money came FROM). If the receipt also shows the recipient's own account, ignore that one — only use the payer's account.

BANK DETECTION:
- mbreciept.cbe.com.et → "CBE"
- telebirr → "Telebirr"
- awash → "Awash"
- boa → "BOA"
- dashen → "Dashen"
- Otherwise detect from page content

If the page is NOT a bank receipt at all, return:
{"amount": null, "sender_name": null, "ref": null, "bank": null, "phone_last4": null, "account_last4": null}

Only return amount if you are confident this is a payment receipt.

Respond ONLY in JSON with no extra text:
{"amount": <number or null>, "sender_name": "<name or null>", "ref": "<ref or null>", "bank": "<bank name or null>", "phone_last4": "<4 digits or null>", "account_last4": "<4 digits or null>"}"""},
        {"role": "user", "content": html[:4000]},
    ]
    try:
        logger.info(f"ℹ️ [URL Fetch] የገጹ መጀመሪያ (600 ፊደል): {html[:600]!r}")
        result_text = await _call_text_ai_mistral_then_groq(messages, max_tokens=400)
        logger.info(f"ℹ️ [URL Fetch] የAI ጥሬ መልስ: {result_text!r}")
        result_text = re.sub(r"^```json\s*", "", result_text)
        result_text = re.sub(r"^```\s*", "", result_text)
        result_text = re.sub(r"\s*```$", "", result_text)
        parsed = json.loads(result_text.strip())
        logger.info(f"ℹ️ [URL Fetch] AI ያወጣው: {parsed}")
        if parsed.get("amount"):
            return parsed
        return None
    except Exception as e:
        logger.warning(f"⚠️ [URL Fetch] AI ደረሰኙን ማንበብ አልቻለም: {e}")
        return None


async def fetch_payment_data_from_url(url: str) -> Optional[dict]:
    fail_reason = "unknown"

    jina_url = f"https://r.jina.ai/{url}"
    jina_key = _get_jina_key()
    headers = {
        "Accept": "text/plain",
        "User-Agent": "Mozilla/5.0",
        "X-Timeout": "30",
        "X-Return-Format": "text",
    }
    if jina_key:
        headers["Authorization"] = f"Bearer {jina_key}"

    for attempt in range(len(JINA_API_KEYS) if JINA_API_KEYS else 1):
        try:
            async with httpx.AsyncClient(timeout=45) as client:
                res = await client.get(jina_url, headers=headers)

            if res.status_code == 200 and res.text.strip():
                logger.info(f"✅ [URL Fetch] በJina ገጹ ተከፈተ (ሙከራ {attempt+1})")
                result = await _parse_html_with_groq(res.text, url)
                if result:
                    return result
                fail_reason = "jina_ok_no_amount"
                logger.info("🔁 [URL Fetch] Jina ገጹን አመጣ ግን ብር የለውም — በቀጥታ ይሞክራል")
                break

            elif res.status_code == 429:
                fail_reason = f"jina_rate_limit_{attempt+1}"
                logger.warning(f"⛔ [URL Fetch] Jina ተከልክሏል (ሙከራ {attempt+1}) — ሌላ key ይሞክራል")
                new_key = _get_jina_key()
                if new_key:
                    headers["Authorization"] = f"Bearer {new_key}"
                await asyncio.sleep(2)
                continue

            else:
                fail_reason = f"jina_status_{res.status_code}"
                logger.warning(f"🔁 [URL Fetch] Jina ስህተት መለሰ ({res.status_code}) — በቀጥታ ይሞክራል")
                break

        except Exception as e:
            fail_reason = f"jina_error_{type(e).__name__}"
            logger.warning(f"⚠️ [URL Fetch] Jina ስህተት (ሙከራ {attempt+1}): {e}")
            break

    try:
        headers_direct = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        }
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            res = await client.get(url, headers=headers_direct)
            if res.status_code == 200 and res.text.strip():
                logger.info("✅ [URL Fetch] ገጹ በቀጥታ ተከፈተ")
                result = await _parse_html_with_groq(res.text, url)
                if result:
                    return result
                fail_reason = "direct_ok_no_amount"
                logger.info("⚠️ [URL Fetch] ገጹ በቀጥታ ተከፈተ ግን ብር አልተገኘም")
            else:
                fail_reason = f"direct_status_{res.status_code}"
    except Exception as e:
        fail_reason = f"direct_error_{type(e).__name__}"
        logger.warning(f"⚠️ [URL Fetch] በቀጥታ መክፈት አልተቻለም: {e}")

    logger.error(f"❌ [URL Fetch] ሁሉም መንገዶች አልሠሩም: {url} | ምክንያት: {fail_reason}")
    return {"_fail_reason": fail_reason}


# ============================================================
# SMS WEBHOOK
# ============================================================

_sms_bg_tasks = set()  # background tasks እንዳይጠፉ reference ይይዛል


async def handle_sms_webhook(raw_sms: str, bot=None, nekay_cb=None, group_id: int = None) -> dict:
    """ለ SMS Forwarder መተግበሪያ ወዲያውኑ መልስ ይሰጣል (timeout እንዳይሆን)፤
    ትክክለኛው ሥራ (_handle_sms_webhook_impl) በጀርባ ይሮጣል። bot.py አይቀየርም።"""
    async def _run():
        try:
            result = await _handle_sms_webhook_impl(raw_sms, bot=bot, nekay_cb=nekay_cb, group_id=group_id)
            logger.info(f"ℹ️ [SMS] ተስተናግዷል: {result}")
        except Exception as e:
            logger.error(f"❌ [SMS] ከጀርባ ሲሠራ ስህተት: {e}", exc_info=True)

    _task = asyncio.create_task(_run())
    _sms_bg_tasks.add(_task)
    _task.add_done_callback(_sms_bg_tasks.discard)
    return {"success": True, "queued": True}


async def _handle_sms_webhook_impl(raw_sms: str, bot=None, nekay_cb=None, group_id: int = None) -> dict:
    logger.info(f"📩 [SMS] ደረሰ: {raw_sms}")

    parsed = await parse_sms(raw_sms)
    if not parsed:
        return {"success": False, "reason": "unparseable"}

    if not parsed.get("is_incoming"):
        logger.info("ℹ️ [SMS] የወጪ SMS ነው (ገንዘብ የተላከ) — ይዘለላል")
        return {"success": False, "reason": "outgoing"}

    amount = parsed.get("amount")
    sender_name = parsed.get("sender_name")
    ref = parsed.get("ref")
    sms_type = parsed.get("type")
    url = parsed.get("url")
    phone_last4 = parsed.get("phone_last4")
    account_last4 = parsed.get("account_last4")

    if not amount:
        return {"success": False, "reason": "no_amount"}

    # ✅ Fingerprint feature — ስም ወይም last4 (phone/account) ካጣ ብቻ URL fetch
    # ይሞክር (ካለ)፣ ስም እና last4 ሁለቱም ካሉ ተጨማሪ API ጥሪ አያስፈልግም
    if url and (not sender_name or (not phone_last4 and not account_last4)):
        logger.info(f"🔁 [SMS] ስም ወይም last4 ይጎድላል — ከlink ይፈልጋል: {url}")
        url_data = await fetch_payment_data_from_url(url)
        if url_data:
            if url_data.get("sender_name"):
                sender_name = url_data["sender_name"]
            if url_data.get("amount") and not amount:
                amount = url_data["amount"]
            if url_data.get("ref") and not ref:
                ref = url_data["ref"]
            if url_data.get("phone_last4") and not phone_last4:
                phone_last4 = url_data["phone_last4"]
            if url_data.get("account_last4") and not account_last4:
                account_last4 = url_data["account_last4"]

    logger.info(f"ℹ️ [SMS] ባንክ={sms_type} | ብር={amount} | ላኪ={sender_name} | ref={ref} | group={group_id}")

    settings = get_active_settings(group_id=group_id)
    game_id = settings["id"] if settings else None

    result = save_sms_payment(
        amount=amount,
        sender_name=sender_name,
        ref=ref,
        sms_type=sms_type,
        raw_sms=raw_sms,
        group_id=group_id,
        game_id=game_id,
        phone_last4=phone_last4,
        account_last4=account_last4,
    )

    if result.get("matched") and bot:
        matched = result["matched"]
        target_chat = matched.get("group_id") or group_id or GROUP_CHAT_ID
        await notify_match(
            bot, matched, chat_id=target_chat, nekay_cb=nekay_cb,
            receipt_msg_id=matched.get("receipt_message_id"),
            receipt_chat_id=matched.get("receipt_chat_id"),
        )
    elif not result.get("matched") and group_id:
        # ✅ Screenshot ጋር match ካልተገኘ፣ pending "ልኬያለው" claim (ቀድሞ ጽሁፍ
        # ብቻ የተላከ ግን SMS ገና ያልነበረው) ጋር fingerprint via ማዛመድ ይሞከራል።
        try:
            from database import find_payment_claim_by_fingerprint
            claim = find_payment_claim_by_fingerprint(
                group_id=group_id, sender_name=sender_name,
                phone_last4=phone_last4, account_last4=account_last4,
                pay_type=sms_type,
            )
        except Exception as e:
            logger.warning(f"⚠️ [SMS] 'ልኬያለው' fingerprint መፈለግ አልተቻለም: {e}")
            claim = None

        if claim and bot:
            claim_telegram_id = claim["telegram_id"]
            confirm_result = confirm_payment(claim_telegram_id, amount, group_id=group_id)
            confirmed = confirm_result["confirmed"]
            _record_pay_op(group_id, claim.get("claim_message_id"), claim_telegram_id, confirm_result)

            try:
                claim_reply_text = _build_claim_reply(
                    amount, confirmed, confirm_result.get("remaining_balance"), settings,
                )
                await bot.send_message(
                    chat_id=claim["claim_chat_id"], text=claim_reply_text,
                    reply_to_message_id=claim.get("claim_message_id"),
                )
            except Exception as e:
                logger.warning(f"⚠️ [SMS] 'ልኬያለው' ላይ መልስ መላክ አልተቻለም: {e}")

            try:
                save_user_fingerprint(
                    group_id=group_id, telegram_id=claim_telegram_id,
                    full_name=sender_name, phone_last4=phone_last4,
                    account_last4=account_last4, pay_type=sms_type or "",
                )
            except Exception as e:
                logger.warning(f"⚠️ [SMS] 'ልኬያለው' fingerprint መማር አልተቻለም: {e}")

            try:
                delete_pending_screenshot_payment(group_id, claim_telegram_id)
            except Exception:
                pass

            # ይህ SMS በ "ልኬያለው" claim ክፍያ አጽድቋል — ረድፉ በpool ውስጥ ከቀረ ተጠቃሚው
            # በኋላ ስክሪንሾት ሲልክ ዳግም ይዛመድና ሁለተኛ ጊዜ ይጸድቃል፤ ስለዚህ ወዲያው ይጠፋል።
            try:
                if result.get("sms_id"):
                    delete_sms_payment(result["sms_id"])
            except Exception as e:
                logger.warning(f"⚠️ [SMS] በ'ልኬያለው' የተጠቀመውን SMS ማጥፋት አልተቻለም: {e}")

            # ⚡ ዘግይቶ በመጣ SMS የጸደቀ "ልኬያለው" — ቀሪ ቁጥር ዝርዝር/"ሁሉም ከፍለዋል?" ቼክ እንዲሠራ
            if confirmed and nekay_cb:
                try:
                    await nekay_cb(confirmed)
                except Exception as e:
                    logger.warning(f"⚠️ [SMS] 'ልኬያለው' ከጸደቀ በኋላ ቦርድ ማደስ አልተቻለም: {e}")

            if confirmed and settings and not _board_frozen(group_id):
                try:
                    fresh_taken = get_taken_numbers(settings["id"])
                    fresh_paid = get_paid_numbers(settings["id"])
                    from board import build_board
                    board_text = build_board(settings, fresh_taken, fresh_paid)
                    board_msg_id = settings.get("board_message_id")
                    if board_msg_id:
                        await bot.edit_message_text(
                            chat_id=group_id, message_id=board_msg_id, text=board_text
                        )
                except Exception:
                    pass

            try:
                from ai_fallback import log_transaction
                log_transaction(
                    group_id=group_id, game_id=game_id,
                    telegram_id=claim_telegram_id, amount=amount,
                    reason="payment_confirmed_claim_sms", done_by="user",
                    balance_after=confirm_result.get("remaining_balance"),
                )
            except Exception as _log_err:
                logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

            result["matched"] = {
                "telegram_id": claim_telegram_id, "amount": amount,
                "type": sms_type, "sender_name": sender_name, "group_id": group_id,
            }

    return {
        "success": True,
        "matched": result.get("matched"),
        "amount": amount,
        "sender_name": sender_name,
        "ref": ref,
        "type": sms_type,
    }


# ============================================================
# PAYMENT PHOTO HANDLER
# ============================================================

async def handle_payment_photo(bot, msg, nekay_cb=None, group_id: int = None):
    chat_id = msg.chat.id
    telegram_id = msg.from_user.id
    username = msg.from_user.username or msg.from_user.first_name or "Unknown"
    _group_id = group_id or chat_id

    try:
        photo = msg.photo[-1]
        image_base64 = await download_image_as_base64(photo.file_id)
        receipt_msg = await msg.reply_text("እሺ ቤተሰብ 🙏")

        # ⚡ FAST PATH (AI ሳይጠራ): ተጠቃሚው fingerprint ካለው እና ከዚያ አካውንት የመጣ ያልተዛመደ SMS ካለ
        # ወዲያው ያጸድቃል ("መልካም ዕድል")። ካልተገኘ ከታች እንደ ድሮው AI ያነባል።
        fast_match = None
        try:
            _fast_settings = get_active_settings(group_id=_group_id)
            if _fast_settings:
                # ደህንነት: ልክ 1 ያልተዛመደ SMS ሲኖር ብቻ ፈጣኑ መንገድ ይሰራል።
                # ከ1 በላይ (ሁለት ክፍያ) ከሆነ ስክሪንሾቱ የትኛውን እንደሚወክል AI ማንበብ አለበት።
                _fast_n = await _count_fingerprint_sms(_group_id, telegram_id, _fast_settings["id"])
                if _fast_n == 1:
                    fast_match = await _fingerprint_fallback_match(
                        group_id=_group_id, telegram_id=telegram_id, game_id=_fast_settings["id"],
                        context_label="Payment Photo (fast)",
                    )
                elif _fast_n > 1:
                    logger.info(
                        f"🔁 [Payment Photo] የዚህ ሰው {_fast_n} ያልተዛመዱ SMS አሉ (telegram_id={telegram_id}) — fast path ተዘለለ፣ AI screenshotኡን ያነባል"
                    )
        except Exception as _fast_err:
            logger.warning(f"⚠️ [Payment Photo] በfingerprint በፍጥነት ማጽደቅ (fast path) ስህተት: {_fast_err}")
            fast_match = None

        if fast_match:
            await notify_match(
                bot,
                {**fast_match, "telegram_id": telegram_id, "group_id": _group_id},
                msg.message_id, _group_id,
                nekay_cb=nekay_cb,
                success_msg=random.choice(PAYMENT_SUCCESS_MESSAGES),
                receipt_msg_id=receipt_msg.message_id,
                receipt_chat_id=chat_id,
            )
            try:
                log_activity(_group_id, payments=1)
            except Exception:
                pass
            return

        analysis = await analyze_screenshot(image_base64)

        if not analysis:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=receipt_msg.message_id,
                    text="⚠️ ምስሉ ሊተነተን አልቻለም። ግልጽ screenshot ይላኩ።"
                )
            except Exception:
                pass
            return

        photo_type = analysis.get("photoType", "other")

        if photo_type == "other":
            description = analysis.get("description", "ክፍያ ያልሆነ ምስል")
            try:
                desc = await describe_photo_in_amharic(description)
            except Exception as e:
                logger.warning(f"⚠️ [Describe] የፎቶ ገለጻ አልተሳካም: {e}")
                desc = "ℹ️ ይህ ምስል የክፍያ ደረሰኝ አይደለም።"
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=receipt_msg.message_id, text=desc
                )
            except Exception:
                pass
            return

        amount = analysis.get("amount")
        sender_name = analysis.get("sender_name")
        ref = analysis.get("ref")

        if not amount:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=receipt_msg.message_id,
                    text="⚠️ Amount ሊነበብ አልቻለም። ግልጽ screenshot ይላኩ።"
                )
            except Exception:
                pass
            return

        logger.info(f"ℹ️ [Payment] screenshot: ባንክ={photo_type} | ብር={amount} | ላኪ={sender_name} | ref={ref} | user={username} | group={_group_id}")

        settings = get_active_settings(group_id=_group_id)
        game_id = settings["id"] if settings else None

        match = find_matching_sms(
            telegram_id=telegram_id, amount=amount, sender_name=sender_name,
            ref=ref, pay_type=photo_type, group_id=_group_id,
            game_id=game_id,
        )

        if not match:
            match = await _fingerprint_fallback_match(
                group_id=_group_id, telegram_id=telegram_id, game_id=game_id,
                context_label="Payment Photo", expect_amount=amount,
            )

        if not match:
            save_screenshot_payment(
                telegram_id=telegram_id, amount=amount, sender_name=sender_name,
                ref=ref, pay_type=photo_type,
                description=analysis.get("description", ""), group_id=_group_id,
                game_id=game_id,
                receipt_chat_id=chat_id,
                receipt_message_id=receipt_msg.message_id,
            )
            try:
                save_message_op(_group_id, receipt_msg.message_id, "link", telegram_id, game_id,
                                {"anchor": msg.message_id})
            except Exception as _lk_err:
                logger.warning(f"⚠️ [MessageOps] የመልእክት ግንኙነት መመዝገብ አልተቻለም: {_lk_err}")
            return

        await notify_match(
            bot,
            {**match, "telegram_id": telegram_id, "group_id": _group_id},
            msg.message_id, _group_id,
            nekay_cb=nekay_cb,
            success_msg=random.choice(PAYMENT_SUCCESS_MESSAGES),
            receipt_msg_id=receipt_msg.message_id,
            receipt_chat_id=chat_id,
        )

        try:
            log_activity(_group_id, payments=1)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"❌ [Payment] screenshot ሲመረመር ስህተት: {e}", exc_info=True)
        await msg.reply_text("❌ Error ተፈጥሯል። እንደገና ይምከሩ።")


# ============================================================
# NEW — FINGERPRINT FALLBACK MATCHING (screenshot/URL analysis ውጤት
# ስም/ref ጎድሎ ወይም ref ኖሮ ግን match ካላገኘ ወይም ጨርሶ bank type ብቻ ታውቆ
# ምንም ካልተገኘ (amount ካለ በስተቀር ግድ የለም) ጥቅም ላይ ይውላል)።
#
# telegram_id (ፎቶ/URL የላከው ሰው) already ይታወቃል፣ ስለዚህ ያ ሰው ቀድሞ
# የተማረውን fingerprint (full_name/phone_last4/account_last4 —
# save_user_fingerprint() ካለፈ የተረጋገጠ ክፍያ የተማረው) ተጠቅመን unmatched
# SMS ፈልገን በዚያ ስም/ last4 እንዲዛመድ እናደርጋለን። find_matching_sms() ራሱ
# ምንም አልተነካም — ይህ ተጨማሪ ደረጃ (second-chance) ብቻ ነው።
# ============================================================

async def _count_fingerprint_sms(group_id: int, telegram_id: int, game_id) -> int:
    """
    ከተጠቃሚው fingerprints (ስም + last4 + ባንክ) ጋር የሚመሳሰሉ ያልተዛመዱ SMS ብዛት
    (ምንም አያጠፋም)። ስህተት ወይም fingerprint የለም ከሆነ -1 (ፈጣኑ መንገድ አይሰራም → AI)።
    """
    try:
        fps = await asyncio.to_thread(get_user_fingerprints, group_id, telegram_id)
        usable = [fp for fp in fps if fp[0] and (fp[1] or fp[2])]
        if not usable:
            return -1
        return await asyncio.to_thread(
            count_unmatched_sms_for_fingerprints, group_id, usable, game_id,
        )
    except Exception as e:
        logger.warning(f"⚠️ [Payment Photo] fingerprint ያላቸውን SMS መቁጠር አልተቻለም: {e}")
        return -1


async def _fingerprint_fallback_match(group_id: int, telegram_id: int, game_id, context_label: str = "", expect_amount=None):
    try:
        fps = await asyncio.to_thread(get_user_fingerprints, group_id, telegram_id)
    except Exception as e:
        logger.warning(f"⚠️ [{context_label}] fingerprint መፈለግ አልተቻለም: {e}")
        fps = []

    fp_match = None
    for fp_name, fp_phone, fp_account, fp_type in fps:
        if not (fp_name and (fp_phone or fp_account)):
            continue
        try:
            fp_match = find_unmatched_sms_for_user(
                group_id=group_id, sender_name=fp_name,
                phone_last4=fp_phone, account_last4=fp_account,
                game_id=game_id, pay_type=fp_type, expect_amount=expect_amount,
            )
        except Exception as e:
            logger.warning(f"⚠️ [{context_label}] በfingerprint SMS ማዛመድ አልተቻለም: {e}")
            fp_match = None
        if fp_match:
            break

    if fp_match:
        logger.info(f"✅ [{context_label}] በfingerprint ተዛመደ | telegram_id={telegram_id} | ብር={fp_match.get('amount')}")
    return fp_match


# ============================================================
# Receipt URL handler
# ============================================================

async def handle_receipt_url(bot, msg, url: str, telegram_id: int, group_id: int, nekay_cb=None):
    chat_id = msg.chat.id
    _group_id = group_id or chat_id

    try:
        receipt_msg = await msg.reply_text("እሺ ቤተሰብ 🙏")

        # ⚡ FAST PATH (linkኡ ሳይከፈት፣ AI ሳይጠራ): ልክ እንደ screenshot — የዚህ ሰው
        # fingerprint የሚገጥመው ያልተዛመደ SMS በትክክል 1 ከሆነ ወዲያው ያጸድቃል።
        # 0 ወይም ከ1 በላይ ከሆነ ከታች እንደ ድሮው linkኡ ተከፍቶ ይነበባል።
        fast_match = None
        try:
            _fast_settings = get_active_settings(group_id=_group_id)
            if _fast_settings:
                _fast_n = await _count_fingerprint_sms(_group_id, telegram_id, _fast_settings["id"])
                if _fast_n == 1:
                    fast_match = await _fingerprint_fallback_match(
                        group_id=_group_id, telegram_id=telegram_id, game_id=_fast_settings["id"],
                        context_label="Receipt URL (fast)",
                    )
                elif _fast_n > 1:
                    logger.info(
                        f"🔁 [Receipt URL] የዚህ ሰው {_fast_n} ያልተዛመዱ SMS አሉ (telegram_id={telegram_id}) — fast path ተዘለለ፣ linkኡ ይከፈታል"
                    )
        except Exception as _fast_err:
            logger.warning(f"⚠️ [Receipt URL] በfingerprint በፍጥነት ማጽደቅ (fast path) ስህተት: {_fast_err}")
            fast_match = None

        if fast_match:
            logger.info(f"⚡ [Receipt URL] linkኡ ሳይከፈት በfingerprint ጸደቀ | telegram_id={telegram_id} | group={_group_id}")
            await notify_match(
                bot,
                {**fast_match, "telegram_id": telegram_id, "group_id": _group_id},
                msg.message_id, _group_id,
                nekay_cb=nekay_cb,
                success_msg=random.choice(PAYMENT_SUCCESS_MESSAGES),
                receipt_msg_id=receipt_msg.message_id,
                receipt_chat_id=chat_id,
            )
            try:
                log_activity(_group_id, payments=1)
            except Exception:
                pass
            return

        payment_data = await fetch_payment_data_from_url(url)

        # ባንክ ያልሆነ URL → ዝም በል
        if not payment_data or not payment_data.get("amount"):
            try:
                await bot.delete_message(chat_id=chat_id, message_id=receipt_msg.message_id)
            except Exception:
                pass
            return

        amount = payment_data["amount"]
        sender_name = payment_data.get("sender_name")
        ref = payment_data.get("ref")
        bank = payment_data.get("bank", "Bank")

        logger.info(f"ℹ️ [Receipt URL] ደረሰኝ link: ባንክ={bank} | ብር={amount} | ላኪ={sender_name} | ref={ref} | group={_group_id}")

        settings = get_active_settings(group_id=_group_id)
        game_id = settings["id"] if settings else None

        match = find_matching_sms(
            telegram_id=telegram_id, amount=amount,
            sender_name=sender_name, ref=ref,
            pay_type=bank, group_id=_group_id,
            game_id=game_id,
        )

        fallback_used = False
        if not match:
            match = await _fingerprint_fallback_match(
                group_id=_group_id, telegram_id=telegram_id, game_id=game_id,
                context_label="Receipt URL", expect_amount=amount,
            )
            fallback_used = match is not None

        if not match:
            save_screenshot_payment(
                telegram_id=telegram_id, amount=amount,
                sender_name=sender_name, ref=ref,
                pay_type=bank,
                description="Receipt URL: " + url,
                group_id=_group_id,
                game_id=game_id,
                receipt_chat_id=chat_id,
                receipt_message_id=receipt_msg.message_id,
            )
            # SMS በኋላ ሲመጣ "መልካም ዕድል" በተጠቃሚው URL መልእክት ላይ reply እንዲሆን link ይመዘገባል
            # (receipt መልእክቱ ከታች ቢጠፋም ID-ው ለ link ይበቃል)
            try:
                save_message_op(_group_id, receipt_msg.message_id, "link", telegram_id, game_id,
                                {"anchor": msg.message_id})
            except Exception as _lk_err:
                logger.warning(f"⚠️ [MessageOps] የlink መልእክት ግንኙነት መመዝገብ አልተቻለም: {_lk_err}")
            try:
                await bot.delete_message(chat_id=chat_id, message_id=receipt_msg.message_id)
            except Exception:
                pass
            return

        # NEW: fingerprint fallback ካገኘ (URL ራሱ ስም/ref ባይኖረውም) ውጤቱን
        # screenshot flow ዘይቤ እንዲከተል (confirmed → "<amount> ብር ደርሶኛል
        # መልካም ዕድል🙏"፣ shortfall ካለ → "<amount> ብር ደርሶኛል ለሙሉ <X> ይጎላል 🙏")
        # — normal ref/name-matched URL ግን እንደ ነባሩ "መልካም ዕድል" ይቀጥላል
        custom_reply_fn = None
        if fallback_used:
            claim_settings = settings
            custom_reply_fn = lambda conf, rem_bal: _build_claim_reply(
                amount, conf, rem_bal, claim_settings,
            )

        await notify_match(
            bot,
            {**match, "telegram_id": telegram_id, "group_id": _group_id},
            msg.message_id, _group_id,
            nekay_cb=nekay_cb,
            success_msg=random.choice(PAYMENT_SUCCESS_MESSAGES),
            receipt_msg_id=receipt_msg.message_id,
            receipt_chat_id=chat_id,
            custom_reply_fn=custom_reply_fn,
        )

        try:
            log_activity(_group_id, payments=1)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"❌ [Receipt URL] ደረሰኝ link ሲመረመር ስህተት: {e}", exc_info=True)
        await msg.reply_text("❌ Error ተፈጥሯል።")


# ============================================================
# SCREENSHOT ANALYZER — Cloudflare ብቻ፣ ሲወድቅ ብቻ Groq ተጠባባቂ
# ============================================================

async def analyze_screenshot(image_base64: str) -> dict:
    prompt = """You are a payment receipt analyzer for Ethiopian banks.

You must recognize ALL Ethiopian bank receipts including but not limited to:
- CBE, Telebirr, Awash, BOA, Dashen, Abay, Nib, Wegagen, United, Lion,
  Oromia, Bunna, Berhan, Coopbank, Enat, Amhara, ZemenBank and any other Ethiopian bank.

RULES:
- If image is ANY Ethiopian bank receipt → extract info, never return "other"
- photoType: use bank name like "CBE", "Telebirr", "Awash", "BOA", "Dashen", etc.
- amount: transferred amount (number only)
- sender_name: name of sender/payer. null if not found.
- ref: the transaction/reference number if visible on the receipt (any bank — Telebirr, CBE, Awash, etc, not just Telebirr). null if not shown.
- description: brief English description
- lang: is the receipt text in "amharic" or "english"?

HOW TO IDENTIFY THE BANK (very important):
- Decide the bank ONLY from the receipt/app itself: its header, logo, colors and layout.
- IGNORE advertisement banners and promo images shown on the receipt. They are NOT the bank.
  Example: "Zemen GEBEYA" (ዘመን ገበያ) is an e-commerce ad shown inside the Telebirr app.
  It is NOT Zemen Bank. Only return "Zemen" if the receipt itself is from Zemen Bank.
- Telebirr clues: green theme, round green check mark with "ተሳክቷል" (Successful),
  "የግብይት ቁጥር" (transaction no.), "ገንዘብ ለመላክ" (send money), "QR Code" link,
  amount in ETB, "Finished" button. If these appear → photoType = "Telebirr".

CRITICAL:
- ONLY return photoType = "other" if image is clearly NOT a bank receipt

Do NOT explain your reasoning or describe the image in prose. Do NOT include
any text before or after the JSON. Your entire response must be ONLY the
JSON object below, starting with { and ending with }.

{
  "photoType": "<bank name or other>",
  "amount": <number or null>,
  "sender_name": "<name or null>",
  "ref": "<ref or null>",
  "description": "<description>",
  "lang": "amharic" or "english"
}"""

    def _parse(raw: str, label: str) -> dict:
        cleaned = _strip_think_block(raw)
        cleaned = _extract_json_object(cleaned)
        parsed = json.loads(cleaned.strip())
        for field in ("sender_name", "ref"):
            if parsed.get(field) in ("null", "None", "", "N/A"):
                parsed[field] = None
        logger.info(f"✅ [Screenshot] በ{label} ተነበበ | ዓይነት={parsed.get('photoType')} ብር={parsed.get('amount')}")
        return parsed

    # Cloudflare ብቻውን ያነባል (አማርኛንም ጨምሮ)። ሲወድቅ ብቻ Groq ተጠባባቂ ነው። Gemini አይጠራም።
    try:
        text = await _call_gemma_with_rotation(image_base64, prompt)
        logger.info(f"ℹ️ [Screenshot] የCloudflare ጥሬ መልስ: {text[:300]!r}")
        return _parse(text, "Cloudflare")
    except Exception as e:
        logger.warning(f"🔁 [Screenshot] Cloudflare አልሠራም ወይም መልሱ አይነበብም: {e} — Groq ይሞክራል")

    try:
        text = await _call_groq_vision_with_rotation(image_base64, prompt)
        logger.info(f"ℹ️ [Screenshot] የGroq ጥሬ መልስ: {text[:300]!r}")
        return _parse(text, "Groq")
    except Exception as e2:
        logger.error(f"❌ [Screenshot] Cloudflareም Groqም አልሠሩም: {e2}")

    return {"photoType": "other", "amount": None, "sender_name": None, "ref": None, "description": "Could not analyze"}


# ============================================================
# WINNER PHOTO ANALYZER — Mistral primary, Gemini fallback
# ============================================================

async def analyze_winner_photo(image_base64: str, settings: dict) -> dict:
    prize_1st = settings.get("prize_1st", 0)
    prize_2nd = settings.get("prize_2nd")
    prize_3rd = settings.get("prize_3rd")

    prizes_desc = f"1st prize: {prize_1st} ETB"
    if prize_2nd:
        prizes_desc += f", 2nd: {prize_2nd} ETB"
    if prize_3rd:
        prizes_desc += f", 3rd: {prize_3rd} ETB"

    prompt = f"""You are a lottery ticket analyzer for Ethiopian lottery.
Game prizes: {prizes_desc}

A REAL lottery ticket: small physical paper cubes with Amharic series label and numbers.
NOT lottery → return type "other": bank receipts, screenshots, phone screens.

CRITICAL ORDER RULES:
- If numbers arranged VERTICALLY: TOP = 1st, MIDDLE = 2nd, BOTTOM = 3rd
- If numbers arranged HORIZONTALLY: LEFT = 1st, MIDDLE = 2nd, RIGHT = 3rd

CONFIDENCE:
- Rate your confidence in the extracted numbers from 0 to 100.
- 100 = every digit is perfectly clear and unambiguous.
- Lower the score for any blur, glare, unusual angle, partial occlusion,
  or digits that could be confused with another digit (e.g. 6 vs 8, 3 vs 8, 1 vs 7).
- Be honest and self-critical — do not default to a high number.

Do NOT explain your reasoning or describe the image in prose. Do NOT include
any text before or after the JSON. Your entire response must be ONLY the
JSON object below, starting with {{ and ending with }}.

{{
  "type": "lottery" or "other",
  "first": <top number as integer or null>,
  "second": <middle number as integer or null>,
  "third": <bottom number as integer or null>,
  "confidence": <integer 0-100>
}}"""

    async def _try_provider(provider_name: str, call_fn) -> Optional[dict]:
        """Call one provider and parse its response. Returns a dict with
        keys {result, confidence, raw_parsed} on success, or None on any failure."""
        try:
            text = await call_fn(image_base64, prompt)
        except Exception as e:
            logger.warning(f"⚠️ [Winner] {provider_name} አልሠራም: {e}")
            return None

        try:
            cleaned = _strip_think_block(text)
            cleaned = _extract_json_object(cleaned)
            parsed = json.loads(cleaned.strip())
        except Exception as e:
            logger.warning(f"⚠️ [Winner] {provider_name} የማይነበብ መልስ (JSON) መለሰ ({e})")
            return None

        logger.info(f"ℹ️ [Winner] {provider_name} ያወጣው: {parsed}")

        if parsed.get("type") != "lottery":
            return {"result": None, "confidence": 100, "not_lottery": True}

        def _to_int(v):
            # GLM ሲያነብ አንዳንዴ የአማርኛ ተከታታይ ፊደል ("nz99") ያያይዛል — ቁጥሩን ብቻ ወስድ
            return int(re.sub(r"\D", "", str(v)))

        result = {}
        try:
            if parsed.get("first") is not None:
                result[1] = _to_int(parsed["first"])
            if parsed.get("second") is not None:
                result[2] = _to_int(parsed["second"])
            if parsed.get("third") is not None:
                result[3] = _to_int(parsed["third"])
        except (TypeError, ValueError) as e:
            logger.warning(f"⚠️ [Winner] {provider_name} ቁጥር ያልሆነ የቲኬት ዋጋ መለሰ ({e})")
            return None
        if not result:
            return None
        if any(not (1 <= n <= 100) for n in result.values()):
            logger.warning(f"⚠️ [Winner] {provider_name} ከክልል ውጪ ቁጥር(ሮች) መለሰ {result} — ውድቅ ተደርጓል")
            return None

        try:
            confidence = int(parsed.get("confidence", 0))
        except (TypeError, ValueError):
            confidence = 0
        return {"result": result, "confidence": confidence, "not_lottery": False}

    # 1) Mistral first. High confidence (>= WINNER_CONFIDENCE_THRESHOLD) → trust it outright.
    mistral_outcome = await _try_provider("Gemma", _call_gemma_with_rotation)
    if mistral_outcome and mistral_outcome["not_lottery"]:
        return None  # valid classification (not a lottery photo)

    if mistral_outcome and mistral_outcome["confidence"] >= WINNER_CONFIDENCE_THRESHOLD:
        logger.info(f"✅ [Winner] በGemma ተመረመረ (እርግጠኝነት={mistral_outcome['confidence']}) | ውጤት={mistral_outcome['result']}")
        return mistral_outcome["result"]

    # 2) Mistral missing/failed/low-confidence → ask Gemini. Gemini's own
    # reading is trusted outright (no cross-check against Mistral) as long
    # as it clears the lower GEMINI_TRUST_THRESHOLD bar.
    if mistral_outcome:
        logger.info(f"🔁 [Winner] የGemma እርግጠኝነት={mistral_outcome['confidence']} ከ{WINNER_CONFIDENCE_THRESHOLD} ያንሳል — Gemini ይጠየቃል")
    else:
        logger.info("🔁 [Winner] Gemma አይሠራም — Gemini ይጠየቃል")

    gemini_outcome = await _try_provider("Gemini", _call_gemini_with_rotation)
    if gemini_outcome and gemini_outcome["not_lottery"]:
        return None  # valid classification (not a lottery photo)

    if gemini_outcome and gemini_outcome["confidence"] >= GEMINI_TRUST_THRESHOLD:
        logger.info(f"✅ [Winner] በGemini ተመረመረ (እርግጠኝነት={gemini_outcome['confidence']}) | ውጤት={gemini_outcome['result']}")
        return gemini_outcome["result"]

    # 3) Neither provider cleared its trust bar — fall back to whichever
    # reading we do have, preferring the higher-confidence one.
    if gemini_outcome and mistral_outcome:
        if gemini_outcome["confidence"] >= mistral_outcome["confidence"]:
            logger.warning(f"⚠️ [Winner] ሁለቱም በቂ እርግጠኛ አይደሉም — የGemini ውጤት ይወሰዳል: {gemini_outcome['result']} (እርግጠኝነት={gemini_outcome['confidence']})")
            return gemini_outcome["result"]
        logger.warning(f"⚠️ [Winner] ሁለቱም በቂ እርግጠኛ አይደሉም — የGemma ውጤት ይወሰዳል: {mistral_outcome['result']} (እርግጠኝነት={mistral_outcome['confidence']})")
        return mistral_outcome["result"]
    if gemini_outcome:
        logger.warning(f"⚠️ [Winner] Gemini ብቻ መለሰ (እርግጠኝነቱ ዝቅተኛ) — ውጤቱ ይወሰዳል: {gemini_outcome['result']} (እርግጠኝነት={gemini_outcome['confidence']})")
        return gemini_outcome["result"]
    if mistral_outcome:
        logger.warning(f"⚠️ [Winner] Gemma ብቻ መለሰ (እርግጠኝነቱ ዝቅተኛ) — ውጤቱ ይወሰዳል: {mistral_outcome['result']} (እርግጠኝነት={mistral_outcome['confidence']})")
        return mistral_outcome["result"]

    logger.error("❌ [Winner] Gemmaም Geminiም የአሸናፊ ፎቶውን ማንበብ አልቻሉም")
    return None


# ============================================================
# WINNER PHOTO HANDLER
# ============================================================

async def handle_winner_photo(bot, msg, settings: dict, group_id: int = None) -> bool:
    try:
        photo = msg.photo[-1]
        image_base64 = await download_image_as_base64(photo.file_id)

        winners = await analyze_winner_photo(image_base64, settings)
        if not winners:
            # Not a winner-ticket photo (or couldn't be read) — admin photos
            # aren't always meant to be winner results, so no text message.
            # Just leave a quiet 🔥 reaction on the photo so the admin can
            # notice at a glance if it *was* meant to be a winner photo.
            try:
                await bot.set_message_reaction(chat_id=msg.chat.id, message_id=msg.message_id, reaction=["🔥"])
            except Exception as e:
                logger.warning(f"⚠️ [Winner] reaction ማድረግ አልተቻለም: {e}")
            return False

        prize_map = {
            1: settings.get("prize_1st", 0),
            2: settings.get("prize_2nd"),
            3: settings.get("prize_3rd"),
        }
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        per_person = settings.get("numbers_per_person", 1)
        blocks = [f"🏆 {to_bold_sans('Winners!')}"]
        _group_id = group_id or settings.get("group_id")
        # FIX: ዕለት + ዙር ግልጽ ባነር በአሸናፊ ሰሌዳ ራስጌ
        _r_day, _r_no = None, None
        try:
            from board import round_banner
            _rb = round_banner(_group_id)
            if _rb:
                blocks.insert(0, _rb)
            from database import get_round_info
            _ri = get_round_info(_group_id)
            if _ri:
                _r_day, _r_no = _ri
        except Exception as _rb_err:
            logger.warning(f"⚠️ [Winner] ዙር ባነር መጨመር አልተቻለም: {_rb_err}")

        for place in sorted(winners.keys()):
            number = winners[place]
            prize = prize_map.get(place)
            medal = medals.get(place, "🎖️")

            if not prize:
                blocks.append(f"{medal} {place}ኛ #{number} — prize አልተቀመጠም")
                continue

            if per_person > 1:
                from board import get_group_start
                lookup_number = get_group_start(number, per_person)
            else:
                lookup_number = number

            users = get_users_by_number(settings["id"], lookup_number)

            if not users:
                blocks.append(f"{medal} {place}ኛ #{number} — user አልተገኘም")
                continue

            split_prize = round(prize / len(users), 2)

            winner_parts = []
            for u in users:
                telegram_id = u["telegram_id"]
                user_name = u["user_name"]

                add_winner_balance(settings["id"], telegram_id, split_prize, group_id=_group_id)
                save_winner(
                    settings["id"], place, telegram_id, user_name,
                    number, split_prize, group_id=_group_id
                )
                # FIX: የሽልማት መዝገብ (ብሩ ከጠፋ በኋላ በ7 ቀን ውስጥ ለ admin መመለሻ ጥያቄ ለመላክ)
                try:
                    from database import save_winner_restore
                    save_winner_restore(_group_id, telegram_id, user_name, place, split_prize,
                                        settings["id"], _r_day, _r_no)
                except Exception as _wr_err:
                    logger.warning(f"⚠️ [WinnerRestore] መዝገብ ማስቀመጥ አልተቻለም: {_wr_err}")

                winner_parts.append(
                    f"✅ {user_name} — {to_bold_sans('ETB')} {to_bold_sans(format_etb(split_prize))}"
                )

                try:
                    from ai_fallback import log_transaction
                    if _group_id:
                        log_transaction(
                            group_id=_group_id, game_id=settings["id"],
                            telegram_id=telegram_id, amount=split_prize,
                            reason="winner_prize", number=number,
                            done_by="system", balance_after=split_prize,
                        )
                except Exception as _log_err:
                    logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

            place_block = f"{medal} {place}ኛ #{number}\n   " + "\n   ".join(winner_parts)
            blocks.append(place_block)

        announcement = "\n\n".join(blocks)
        _sent_ann = await msg.reply_text(announcement)

        # FIX: የሽልማት መዝገቦች ከማስታወቂያው መልዕክት ጋር ይያያዛሉ
        try:
            from database import tag_winner_restore_announce
            tag_winner_restore_announce(_group_id, settings["id"], getattr(_sent_ann, "message_id", None))
        except Exception as _tg_err:
            logger.warning(f"⚠️ [WinnerRestore] መዝገቡን ከማስታወቂያ ጋር ማያያዝ አልተቻለም: {_tg_err}")

        # FIX: የአሸናፊ ሰሌዳ ለ admin(ዎች) በግል — ቢከሽፍ ዋናውን ፍሰት አይነካም
        try:
            await _send_winner_board_to_admins(bot, _group_id, getattr(_sent_ann, "message_id", None), announcement)
        except Exception as _dm_err:
            logger.warning(f"⚠️ [WinnerDM] ለ admin መላክ አልተቻለም: {_dm_err}")

        return True

    except Exception as e:
        logger.error(f"❌ [Winner] የአሸናፊ ፎቶ ሲሠራ ስህተት: {e}", exc_info=True)
        await msg.reply_text("❌ Error ተፈጥሯል።")
        return False


# ============================================================
# MATCH NOTIFICATION
# ============================================================

def track_bot_reply(group_id, user_msg_id, sent):
    """😱 ስረዛ: ቦቱ ለአንድ የተጠቃሚ መልእክት የሰጠውን መልስ ID ይመዘግባል (አብሮ እንዲጠፋ)።"""
    try:
        if group_id and user_msg_id and sent is not None and getattr(sent, "message_id", None):
            save_message_op(group_id, user_msg_id, "reply", None, None, {"message_id": sent.message_id})
    except Exception as _tr_err:
        logger.warning(f"⚠️ [MessageOps] የመልስ መልእክት መመዝገብ አልተቻለም: {_tr_err}")


class TrackedMsg:
    """msg ን ይጠቀልላል — msg.reply_text() ሲጠራ የቦቱን መልስ ID ይመዘግባል፤ ሌላው ሁሉ እንዳለ ይተላለፋል።"""

    def __init__(self, msg, group_id):
        object.__setattr__(self, "_m", msg)
        object.__setattr__(self, "_gid", group_id)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_m"), name)

    async def reply_text(self, *args, **kwargs):
        m = object.__getattribute__(self, "_m")
        sent = await m.reply_text(*args, **kwargs)
        track_bot_reply(object.__getattribute__(self, "_gid"), m.message_id, sent)
        return sent


async def _send_tracked(bot, group_id, anchor_id, **kwargs):
    sent = await bot.send_message(**kwargs)
    track_bot_reply(group_id, anchor_id, sent)
    return sent


async def _send_reply_tracked(bot, group_id, anchor_id, reply_to, **kwargs):
    """reply_to ካለ በዚያ መልእክት ላይ reply ያደርጋል፤ ዋናው መልእክት ከተሰረዘ (reply አልተቻለም)
    ያለ reply ይልካል — ክፍያ ማረጋገጫ መልእክት እንዳይጠፋ።"""
    if reply_to:
        try:
            return await _send_tracked(bot, group_id, anchor_id, reply_to_message_id=reply_to, **kwargs)
        except Exception as e:
            logger.info(f"ℹ️ [NotifyMatch] ለመልእክት {reply_to} reply ማድረግ አልተቻለም ({e}) — ያለ reply ይላካል")
    return await _send_tracked(bot, group_id, anchor_id, **kwargs)


def _record_pay_op(group_id, message_id, user_id, result):
    """😱 ስረዛ እንዲቻል: ክፍያው ምን እንደለወጠ በተጠቃሚው መልእክት ID ስር ይመዘግባል።"""
    try:
        undo = (result or {}).get("undo")
        if undo and message_id and group_id:
            save_message_op(group_id, message_id, "pay", user_id, undo.get("game_id"), undo)
    except Exception as _op_err:
        logger.warning(f"⚠️ [MessageOps] የክፍያ ሥራ መመዝገብ አልተቻለም: {_op_err}")


async def notify_match(bot, match_data: dict, reply_msg_id=None, chat_id=None, nekay_cb=None, success_msg: str = None, receipt_msg_id: int = None, receipt_chat_id: int = None, custom_reply_fn=None):
    from board import build_board

    telegram_id = match_data["telegram_id"]
    amount = match_data["amount"]
    _group_id = match_data.get("group_id") or chat_id or GROUP_CHAT_ID

    result = confirm_payment(telegram_id, amount, group_id=_group_id)
    confirmed = result["confirmed"]
    remaining_balance = result["remaining_balance"]

    # 😱 undo anchor: የተጠቃሚው ስክሪንሾት/መልእክት (reply_msg_id)፤ SMS በኋላ ከመጣ ከ receipt መልእክት ወደ ዋናው ይያያዛል
    # SMS ከስክሪንሾት በኋላ ሲመጣ reply_msg_id የለም፤ የተጠቃሚው ስክሪንሾት መልእክት ID ከ receipt መልእክቱ
    # link ይገኛል — "መልካም ዕድል" በዚያ ስክሪንሾት ላይ reply ሆኖ ይላካል።
    _linked_id = None
    if not reply_msg_id and receipt_msg_id:
        _linked_id = get_message_link(_group_id, receipt_msg_id)
    _anchor_id = reply_msg_id or _linked_id or receipt_msg_id
    _reply_to_id = reply_msg_id or _linked_id
    _record_pay_op(_group_id, _anchor_id, telegram_id, result)

    logger.info(f"✅ [Match] ክፍያ ተዛመደ | TelegramID: {telegram_id} | ብር {amount} | የጸደቁ ቁጥሮች: {len(confirmed)}")

    # ✅ Fingerprint learn — ክፍያ በተሳካ ሁኔታ ሲረጋገጥ (screenshot/SMS ማች)
    # ይህ user's phone/account last-4 + ስም ይማራል/ይዘምናል፣ ወደፊት "ልኬያለው"
    # ብቻ ቢል ራስ-ሰር እንዲዛመድ
    try:
        pay_type = match_data.get("type") or ""
        sender_name = match_data.get("sender_name")
        phone_last4 = match_data.get("phone_last4")
        account_last4 = match_data.get("account_last4")
        # ስም (ከ SMS) + last4 (ከ SMS) ሁለቱም ሲኖሩ ብቻ፣ ከ SMS ባንክ (pay_type) ጋር ይቀመጣል።
        # last4 የሌለው fingerprint ማዛመድ ስለማይችል አይቀመጥም።
        if _group_id and sender_name and (phone_last4 or account_last4):
            save_user_fingerprint(
                group_id=_group_id, telegram_id=telegram_id,
                full_name=sender_name, phone_last4=phone_last4,
                account_last4=account_last4, pay_type=pay_type,
            )
        elif _group_id:
            logger.info(
                f"⚠️ [Fingerprint] አልተቀመጠም — SMS ላይ ስም ወይም last4 የለም | telegram_id={telegram_id} | ስም={bool(sender_name)} ስልክ={bool(phone_last4)} አካውንት={bool(account_last4)} | ባንክ={pay_type}"
            )
    except Exception as _fp_err:
        logger.warning(f"⚠️ [Fingerprint] fingerprint መማር (ማስቀመጥ) አልተቻለም: {_fp_err}")

    # ✅ Stale-claim cleanup — user screenshot/URL እና "ልኬያለው" ሁለቱንም
    # (ለተመሳሳይ ክፍያ) ቢጠቀም፣ ገንዘቡ በዚህ (screenshot/URL/SMS-direct) path
    # ከተረጋገጠ ቀድሞ "ልኬያለው" ብሎ የተቀመጠው pending payment_claim (ካለ)
    # stale ሆኖ እንዳይቀር ወዲያውኑ ይጠፋል።
    try:
        if _group_id and telegram_id:
            delete_payment_claim(_group_id, telegram_id)
    except Exception as _claim_err:
        logger.warning(f"⚠️ [PaymentClaim] የቆዩ 'ልኬያለው' ጥያቄዎችን ማጽዳት አልተቻለም: {_claim_err}")

    target_chat = _group_id

    if confirmed:
        final_msg = success_msg or random.choice(PAYMENT_SUCCESS_MESSAGES)
        if custom_reply_fn:
            try:
                final_msg = custom_reply_fn(confirmed, remaining_balance)
            except Exception as _cr_err:
                logger.warning(f"⚠️ [NotifyMatch] የተለየ መልስ (ጸድቋል) መላክ ስህተት: {_cr_err}")
        if receipt_msg_id and receipt_chat_id:
            try:
                await bot.delete_message(chat_id=receipt_chat_id, message_id=receipt_msg_id)
            except Exception:
                pass
        if target_chat:
            await _send_reply_tracked(bot, _group_id, _anchor_id, _reply_to_id, chat_id=target_chat, text=final_msg)
    else:
        settings_check = get_active_settings(group_id=_group_id)
        needed_msg = ""
        if settings_check:
            price_full = float(settings_check.get("price_full") or 0)
            price_half = float(settings_check.get("price_half") or 0)
            if remaining_balance < price_half and price_half > 0:
                short = price_half - remaining_balance
                needed_msg = f"\n⚠️ ቀሪ: ETB {short:.0f} ይላኩ (ለግማሽ)"
            elif remaining_balance < price_full:
                short = price_full - remaining_balance
                needed_msg = f"\n⚠️ ቀሪ: ETB {short:.0f} ይላኩ (ለሙሉ)"

        message = (
            f"💰 ETB {amount} ደረሰ።\n"
            f"💳 ባላንስ: ETB {remaining_balance}"
            + needed_msg
        )
        if custom_reply_fn:
            try:
                message = custom_reply_fn(confirmed, remaining_balance)
            except Exception as _cr_err:
                logger.warning(f"⚠️ [NotifyMatch] የተለየ መልስ (አልጸደቀም) መላክ ስህተት: {_cr_err}")
        if receipt_msg_id and receipt_chat_id:
            try:
                await bot.edit_message_text(
                    chat_id=receipt_chat_id, message_id=receipt_msg_id, text=message
                )
            except Exception:
                try:
                    await bot.delete_message(chat_id=receipt_chat_id, message_id=receipt_msg_id)
                except Exception:
                    pass
                if target_chat:
                    await _send_reply_tracked(bot, _group_id, _anchor_id, _reply_to_id, chat_id=target_chat, text=message)
        elif target_chat:
            await _send_reply_tracked(bot, _group_id, _anchor_id, _reply_to_id, chat_id=target_chat, text=message)

    if nekay_cb and confirmed:
        await nekay_cb(confirmed)

    try:
        from ai_fallback import log_transaction
        if confirmed and _group_id:
            settings_log = get_active_settings(group_id=_group_id)
            if settings_log:
                game_id_log = settings_log["id"]
                price_full_log = float(settings_log.get("price_full") or 0)
                price_half_log = float(settings_log.get("price_half") or 0)
                log_transaction(
                    group_id=_group_id, game_id=game_id_log,
                    telegram_id=telegram_id, amount=amount,
                    reason="payment_confirmed", done_by="user",
                    balance_after=remaining_balance,
                )
                for c in confirmed:
                    cost = price_half_log if c["is_half"] else price_full_log
                    reason = f"number_registered_{'half' if c['is_half'] else 'full'}"
                    log_transaction(
                        group_id=_group_id, game_id=game_id_log,
                        telegram_id=telegram_id, amount=-cost,
                        reason=reason, number=c["number"],
                        done_by="user", balance_after=remaining_balance,
                    )
    except Exception as _log_err:
        logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

    if confirmed and target_chat and not _board_frozen(_group_id):
        settings = get_active_settings(group_id=_group_id)
        if settings:
            game_id = settings["id"]
            taken = get_taken_numbers(game_id)
            paid = get_paid_numbers(game_id)
            board_text = build_board(settings, taken, paid)
            board_msg_id = settings.get("board_message_id")

            if board_msg_id:
                try:
                    await bot.edit_message_text(
                        chat_id=target_chat,
                        message_id=board_msg_id,
                        text=board_text
                    )
                except Exception as e:
                    if "not modified" not in str(e).lower():
                        new_msg = await bot.send_message(chat_id=target_chat, text=board_text)
                        from database import update_board_message_id
                        update_board_message_id(game_id, new_msg.message_id)


# ============================================================
# PAYMENT CLAIM ("ልኬያለው"/"done"/"✅" text-only claim) HANDLER
# ============================================================

async def handle_payment_claim(bot, msg, user_id: int, group_id: int, settings: dict = None, nekay_cb=None):
    """
    User "ልኬያለው"/"done"/"✅" ወዘተ ብቻ ጽሁፍ (ምንም screenshot ሳይኖር) ሲልክ ይጠራል።

    1) ይህ user ቀድሞ fingerprint (phone/account last4 + ስም) ካለው፣ unmatched
       sms_payments pool ውስጥ fingerprint-matched SMS ካገኘ → confirm_payment()
       ጠርቶ **"<amount> ብር"** ብቻ (ምንም ተጨማሪ ጽሁፍ) reply ያደርጋል።
    2) fingerprint የለውም ወይም unmatched SMS ገና ካልደረሰ → ምንም ጽሁፍ አይላክም፣
       🙏 reaction ብቻ ተደርጎ ይጠብቃል (SMS webhook ወይም admin ## paste ይመጣል)።
    """
    _group_id = group_id or msg.chat.id

    try:
        fps = await asyncio.to_thread(get_user_fingerprints, _group_id, user_id)
    except Exception as e:
        logger.warning(f"⚠️ [PaymentClaim] 'ልኬያለው' fingerprint መፈለግ አልተቻለም: {e}")
        fps = []
    fps = [fp for fp in fps if fp[0] and (fp[1] or fp[2])]

    if not fps:
        # fingerprint የለም — ምንም አናድርግ፣ 🙏 reaction ብቻ
        try:
            await bot.set_message_reaction(chat_id=msg.chat.id, message_id=msg.message_id, reaction=["🙏"])
        except Exception as e:
            logger.warning(f"⚠️ [PaymentClaim] reaction ማድረግ አልተቻለም: {e}")
        return

    game_id = settings["id"] if settings else None
    sms_match = None
    for full_name, phone_last4, account_last4, fp_type in fps:
        sms_match = find_unmatched_sms_for_user(
            group_id=_group_id, sender_name=full_name,
            phone_last4=phone_last4, account_last4=account_last4,
            game_id=game_id, pay_type=fp_type,
            newest_first=True,  # "ልኬያለው": ከ2 SMS አዲሱን መጀመሪያ ይወስዳል
        )
        if sms_match:
            break

    if not sms_match:
        # ገና SMS አልደረሰም — pending claim አድርጎ ያስቀምጠው (ልክ screenshot style)
        # SMS ሲደርስ handle_sms_webhook ራሱ find_payment_claim_by_fingerprint()
        # ተጠቅሞ ይህን claim ያገኘዋል፣ ኦርጅናል "ልኬያለው" message ላይ reply
        # ተደርጎ amount ይነገራል (ራሱ ይህ handler ዳግም አይጠራም)
        try:
            save_payment_claim(
                group_id=_group_id, telegram_id=user_id,
                claim_chat_id=msg.chat.id, claim_message_id=msg.message_id,
                game_id=game_id,
            )
        except Exception as e:
            logger.warning(f"⚠️ [PaymentClaim] 'ልኬያለው' ጥያቄውን ማስቀመጥ አልተቻለም: {e}")
        try:
            await bot.set_message_reaction(chat_id=msg.chat.id, message_id=msg.message_id, reaction=["🙏"])
        except Exception as e:
            logger.warning(f"⚠️ [PaymentClaim] reaction ማድረግ አልተቻለም: {e}")
        return

    amount = sms_match["amount"]
    result = confirm_payment(user_id, amount, group_id=_group_id)
    confirmed = result["confirmed"]
    _record_pay_op(_group_id, msg.message_id, user_id, result)

    try:
        delete_payment_claim(_group_id, user_id)
    except Exception:
        pass
    try:
        delete_pending_screenshot_payment(_group_id, user_id)
    except Exception:
        pass

    # ✅ ውጤት: screenshot flow style ("<amount> ብር ደርሶኛል መልካም ዕድል🙏"
    # ወይም shortfall ካለ "<amount> ብር ደርሶኛል ለሙሉ/ለግማሽ <X> ይጎላል 🙏")
    try:
        claim_reply_text = _build_claim_reply(
            amount, confirmed, result.get("remaining_balance"), settings,
        )
        await msg.reply_text(claim_reply_text)
    except Exception as e:
        logger.warning(f"⚠️ [PaymentClaim] መልስ መላክ አልተቻለም: {e}")

    if confirmed and settings and not _board_frozen(_group_id):
        taken = get_taken_numbers(settings["id"])
        paid = get_paid_numbers(settings["id"])
        from board import build_board
        board_text = build_board(settings, taken, paid)
        board_msg_id = settings.get("board_message_id")
        if board_msg_id:
            try:
                await bot.edit_message_text(chat_id=_group_id, message_id=board_msg_id, text=board_text)
            except Exception:
                pass

    try:
        from ai_fallback import log_transaction
        if confirmed:
            log_transaction(
                group_id=_group_id, game_id=game_id,
                telegram_id=user_id, amount=amount,
                reason="payment_confirmed_claim", done_by="user",
                balance_after=result.get("remaining_balance"),
            )
    except Exception as _log_err:
        logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

    # ቀሪ / ነቃይ ዝርዝር ከታች እንዲላክ (ልክ እንደ screenshot)
    if confirmed and nekay_cb:
        try:
            await nekay_cb(confirmed)
        except Exception as e:
            logger.warning(f"⚠️ [PaymentClaim] ቀሪ ዝርዝር መላክ አልተቻለም: {e}")


# ============================================================
# ADMIN "##<SMS text>" PASTE HANDLER (reply-to-user)
# ============================================================

async def handle_admin_sms_paste(bot, msg, sms_text: str, target_user_id: int, group_id: int):
    """
    Admin የተጠቃሚውን መልእክት reply አድርጎ "##<SMS text>" ሲለጥፍ ይጠራል።
    parse_sms() (Groq) ጽሁፉን ተንትኖ amount/sender_name/phone_last4/
    account_last4/url ያወጣል፣ ስም ወይም last4 ሁለቱም ካጡ ብቻ (URL ካለ)
    fetch_payment_data_from_url() ን በመጠቀም ሙሉ receipt ያመጣል። ከዛ
    reply-to ያለው target_user_id ላይ በቀጥታ confirm_payment() ተጠርቶ
    fingerprint ይማራል።

    ውጤት (dict) ይመልሳል: {"success": bool, "amount": float|None, "reason": str}
    """
    _group_id = group_id or msg.chat.id

    parsed = await parse_sms(sms_text)
    if not parsed or not parsed.get("amount"):
        return {"success": False, "amount": None, "reason": "unparseable"}

    amount = parsed.get("amount")
    sender_name = parsed.get("sender_name")
    pay_type = parsed.get("type")
    phone_last4 = parsed.get("phone_last4")
    account_last4 = parsed.get("account_last4")
    url = parsed.get("url")

    # ስም ወይም last4 ካጣ ብቻ (URL ካለ) Jina+Groq ገብቶ ሙሉ receipt ያመጣል
    if url and (not sender_name or (not phone_last4 and not account_last4)):
        url_data = await fetch_payment_data_from_url(url)
        if url_data:
            if url_data.get("sender_name") and not sender_name:
                sender_name = url_data["sender_name"]
            if url_data.get("amount") and not amount:
                amount = url_data["amount"]
            if url_data.get("phone_last4") and not phone_last4:
                phone_last4 = url_data["phone_last4"]
            if url_data.get("account_last4") and not account_last4:
                account_last4 = url_data["account_last4"]

    result = confirm_payment(target_user_id, amount, group_id=_group_id)
    _record_pay_op(
        _group_id,
        getattr(getattr(msg, "reply_to_message", None), "message_id", None),
        target_user_id, result,
    )

    try:
        save_user_fingerprint(
            group_id=_group_id, telegram_id=target_user_id,
            full_name=sender_name, phone_last4=phone_last4,
            account_last4=account_last4, pay_type=pay_type or "",
        )
    except Exception as e:
        logger.warning(f"⚠️ [AdminSmsPaste] ## ላይ fingerprint ማስቀመጥ አልተቻለም: {e}")

    settings = get_active_settings(group_id=_group_id)
    if result["confirmed"] and settings and not _board_frozen(_group_id):
        taken = get_taken_numbers(settings["id"])
        paid = get_paid_numbers(settings["id"])
        from board import build_board
        board_text = build_board(settings, taken, paid)
        board_msg_id = settings.get("board_message_id")
        if board_msg_id:
            try:
                await bot.edit_message_text(chat_id=_group_id, message_id=board_msg_id, text=board_text)
            except Exception:
                pass

    try:
        from ai_fallback import log_transaction
        if result["confirmed"]:
            log_transaction(
                group_id=_group_id, game_id=settings["id"] if settings else None,
                telegram_id=target_user_id, amount=amount,
                reason="payment_confirmed_admin_sms", done_by="admin",
                balance_after=result.get("remaining_balance"),
            )
    except Exception as _log_err:
        logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

    # ✅ ይህ user pending "ልኬያለው" claim ካለው (SMS ገና ስላልደረሰ pending ሆኖ
    # የቆየ) ያጸዳል — admin በቀጥታ በ##paste አረጋግጦታልና ድጋሚ ላዳግም አያስፈልግም
    try:
        delete_payment_claim(_group_id, target_user_id)
    except Exception:
        pass
    try:
        delete_pending_screenshot_payment(_group_id, target_user_id)
    except Exception:
        pass

    return {"success": True, "amount": amount, "reason": "ok"}


# ============================================================
# አማርኛ ማብራሪያ (screenshot ክፍያ ካልሆነ አጭር መግለጫ)
# ============================================================

async def describe_photo_in_amharic(description: str) -> str:
    try:
        messages = [{
            "role": "user",
            "content": (
                f'ይህ ምስል "{description}" ነው። '
                "በአማርኛ በ2-3 emoji ተጠቅሞ ምስሉ ምን እንደሆነ ብቻ አስረዳ። አጭር ሁን።"
            ),
        }]
        return await _call_text_ai_mistral_then_groq(messages, max_tokens=100)
    except Exception as e:
        logger.error(f"❌ [Describe] የፎቶ ገለጻ ስህተት: {e}")
        return "ℹ️ ይህ ምስል የክፍያ ደረሰኝ አይደለም።"


# ============================================================
# WINNER CORRECTION (admin replies to a winner announcement with
# "#/ 10 20 31" to fix a misread number). Self-contained addition —
# does not touch any existing handler. Wiring into bot.py (detecting
# the reply + fetching `previous_winners` from the DB) comes next.
# ============================================================

# ============================================================
# የአሸናፊ ሰሌዳ ለ admin(ዎች) በግል — የእያንዳንዱ ቡድን admin የራሱን ቡድን ሰሌዳ ብቻ ያገኛል።
# አሸናፊው በቡድኑ ሲስተካከል በ admin የግል ቻት ያለው መልዕክትም በዚያው edit ይደረጋል።
# ከቦቱ ጋር በግል ያልጀመረ admin ይዘለላል (Telegram አይፈቅድም)፤ ሌሎችን አይከለክልም።
# ============================================================

async def _winner_dm_prefix(bot, group_id) -> str:
    try:
        chat = await bot.get_chat(group_id)
        title = getattr(chat, "title", None)
        if title:
            return f"📍 {title}\n\n"
    except Exception:
        pass
    return ""


async def _send_winner_board_to_admins(bot, group_id, group_msg_id, announcement: str):
    from database import get_group_admins, save_winner_dm
    from config import ADMIN_IDS
    if not group_id or not group_msg_id:
        return
    admins = get_group_admins(group_id) or list(ADMIN_IDS)
    prefix = await _winner_dm_prefix(bot, group_id)
    for admin_id in dict.fromkeys(admins):
        try:
            sent = await bot.send_message(chat_id=admin_id, text=prefix + announcement)
            save_winner_dm(group_id, group_msg_id, admin_id, sent.message_id)
        except Exception as e:
            logger.warning(f"⚠️ [WinnerDM] ለ admin {admin_id} መላክ አልተቻለም (ቦቱን በግል አልጀመረ ይሆናል): {e}")


async def _edit_winner_board_for_admins(bot, group_id, group_msg_id, announcement: str):
    from database import get_winner_dms, save_winner_dm
    if not group_id or not group_msg_id:
        return
    rows = get_winner_dms(group_id, group_msg_id)
    if not rows:
        return
    prefix = await _winner_dm_prefix(bot, group_id)
    for admin_id, dm_id in rows:
        try:
            await bot.edit_message_text(chat_id=admin_id, message_id=dm_id, text=prefix + announcement)
        except Exception as e:
            if "not modified" in str(e).lower():
                continue
            try:
                sent = await bot.send_message(chat_id=admin_id, text=prefix + announcement)
                save_winner_dm(group_id, group_msg_id, admin_id, sent.message_id)
            except Exception as e2:
                logger.warning(f"⚠️ [WinnerDM] ለ admin {admin_id} ማስተካከል አልተቻለም: {e2}")


WINNER_CORRECTION_RE = re.compile(r"^\s*#/\s*(\d+)(?:\s+(\d+))?(?:\s+(\d+))?\s*$")


def parse_winner_correction(text: str) -> Optional[list]:
    """Parse an admin correction command like '#/ 10 20 31'.
    Supports 1, 2, or 3 numbers depending on how many prize places the game has:
      '#/ 6'          -> only 1st place (single-winner game)
      '#/ 10 20'      -> 1st + 2nd
      '#/ 10 20 31'   -> 1st + 2nd + 3rd
    Returns a list of numbers in place order (index 0 = 1st place), or None
    if the text doesn't match the command format at all.
    """
    if not text:
        return None
    m = WINNER_CORRECTION_RE.match(text.strip())
    if not m:
        return None
    numbers = [int(g) for g in m.groups() if g is not None]
    return numbers if numbers else None


async def handle_winner_correction(bot, msg, previous_winners: list, settings: dict, group_id: int = None) -> bool:
    """Handle an admin reply-correction to a winner announcement.

    previous_winners: list of dicts describing what was previously paid out
    for this announcement, one entry per place that had a winner, e.g.:
        [
          {"place": 1, "number": 9,  "users": [
              {"telegram_id": 123, "user_name": "Abebe", "split_prize": 400.0}
          ]},
          {"place": 2, "number": 35, "users": [...]},
        ]
    The caller (bot.py) is responsible for fetching this from the database
    BEFORE calling this function, and for confirming the sender is an admin
    and is replying to a bot winner-announcement message.

    ⚠️ REQUIRES two new database.py helpers that don't exist yet — add these
    when database.py is shared:
      - reverse_winner_balance(game_id, telegram_id, amount, group_id=None)
            → subtracts `amount` from the user's balance (undo a wrong payout)
      - delete_winner(game_id, place, group_id=None)
            → removes the old winner record(s) for that place
    """
    from database import reverse_winner_balance, delete_winner  # new helpers — see note above

    numbers = parse_winner_correction(getattr(msg, "text", None) or getattr(msg, "caption", None) or "")
    if not numbers:
        return False  # not a correction command — caller should fall through to normal handling

    chat_id = msg.chat.id
    _group_id = group_id or chat_id
    game_id = settings["id"]

    prize_map = {
        1: settings.get("prize_1st", 0),
        2: settings.get("prize_2nd"),
        3: settings.get("prize_3rd"),
    }
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    per_person = settings.get("numbers_per_person", 1)

    prev_by_place = {w["place"]: w for w in (previous_winners or [])}
    blocks = [f"🏆 {to_bold_sans('Winners')} (ተስተካክሏል)!"]
    # FIX: የተስተካከለው ማስታወቂያ የመጀመሪያውን ዕለት + ዙር ባነር ይይዛል (ዙሩ ወደ ሌላ ቢሸጋገርም አይቀየርም)
    try:
        _orig_text = getattr(getattr(msg, "reply_to_message", None), "text", None) or ""
        _cut = _orig_text.find("🏆")
        if _cut > 0:
            _orig_banner = _orig_text[:_cut].strip()
            if "ዕለተ" in _orig_banner and "ዙር" in _orig_banner:
                blocks.insert(0, _orig_banner)
    except Exception as _ob_err:
        logger.warning(f"⚠️ [Correction] የመጀመሪያውን ባነር ማንበብ አልተቻለም: {_ob_err}")

    # FIX: የሽልማት መዝገቦች የመጀመሪያውን ዕለት + ዙር ይይዛሉ
    _c_day, _c_no = None, None
    try:
        from database import get_restore_round_for_announcement
        _c_day, _c_no = get_restore_round_for_announcement(_group_id, msg.reply_to_message.message_id)
    except Exception as _cr_err:
        logger.warning(f"⚠️ [Correction] የዙር መረጃ ማንበብ አልተቻለም: {_cr_err}")

    for place, new_number in enumerate(numbers, start=1):
        prize = prize_map.get(place)
        medal = medals.get(place, "🎖️")

        # FIX: ለዚህ ደረጃ ገና ያልተመለሱ የድሮ የሽልማት መዝገቦች ይጥፉ (የተስተካከለው ይተካቸዋል)
        try:
            from database import delete_open_winner_restore
            delete_open_winner_restore(_group_id, msg.reply_to_message.message_id, place)
        except Exception as _dr_err:
            logger.warning(f"⚠️ [Correction] የድሮ መዝገብ ማጥፋት አልተቻለም: {_dr_err}")

        # 1) Reverse whatever was previously (incorrectly) paid for this place
        old = prev_by_place.get(place)
        if old:
            for u in old.get("users", []):
                try:
                    reverse_winner_balance(game_id, u["telegram_id"], u["split_prize"], group_id=_group_id)
                    logger.info(f"↩️ [Correction] ብር {u['split_prize']} ከ{u.get('user_name')} ተመለሰ ({place}ኛ ደረጃ)")
                except Exception as e:
                    logger.error(f"❌ [Correction] የ{u.get('telegram_id')} balance መመለስ አልተቻለም: {e}")
            try:
                delete_winner(game_id, place, group_id=_group_id)
            except Exception as e:
                logger.warning(f"⚠️ [Correction] የ{place}ኛ ደረጃ አሸናፊን ማጥፋት አልተቻለም: {e}")

        # 2) Pay the corrected number — only if a real owner is found
        if not prize:
            blocks.append(f"{medal} {place}ኛ #{new_number} — prize አልተቀመጠም")
            continue

        if per_person > 1:
            from board import get_group_start
            lookup_number = get_group_start(new_number, per_person)
        else:
            lookup_number = new_number

        users = get_users_by_number(game_id, lookup_number)

        if not users:
            blocks.append(f"{medal} {place}ኛ #{new_number} — user አልተገኘም (ምንም አልተከፈለም)")
            continue

        split_prize = round(prize / len(users), 2)
        winner_parts = []

        for u in users:
            telegram_id = u["telegram_id"]
            user_name = u["user_name"]

            add_winner_balance(game_id, telegram_id, split_prize, group_id=_group_id)
            save_winner(game_id, place, telegram_id, user_name, new_number, split_prize, group_id=_group_id)
            try:
                from database import save_winner_restore
                save_winner_restore(_group_id, telegram_id, user_name, place, split_prize, game_id,
                                    _c_day, _c_no, announce_msg_id=msg.reply_to_message.message_id)
            except Exception as _wr_err:
                logger.warning(f"⚠️ [WinnerRestore] መዝገብ ማስቀመጥ አልተቻለም: {_wr_err}")

            winner_parts.append(
                f"✅ {user_name} — {to_bold_sans('ETB')} {to_bold_sans(format_etb(split_prize))}"
            )

            try:
                from ai_fallback import log_transaction
                if _group_id:
                    log_transaction(
                        group_id=_group_id, game_id=game_id,
                        telegram_id=telegram_id, amount=split_prize,
                        reason="winner_prize_correction", number=new_number,
                        done_by="admin", balance_after=split_prize,
                    )
            except Exception as _log_err:
                logger.warning(f"⚠️ [log_transaction] የገንዘብ እንቅስቃሴ መመዝገብ አልተቻለም: {_log_err}")

        place_block = f"{medal} {place}ኛ #{new_number}\n   " + "\n   ".join(winner_parts)
        blocks.append(place_block)

    announcement = "\n\n".join(blocks)

    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg.reply_to_message.message_id,
            text=announcement,
        )
    except Exception as e:
        logger.warning(f"⚠️ [Correction] የቀደመውን የአሸናፊ ማስታወቂያ ማስተካከል አልተቻለም — አዲስ መልእክት ይላካል: {e}")
        await bot.send_message(chat_id=_group_id, text=announcement)

    # FIX: በ admin የግል ቻት ያለው የአሸናፊ ሰሌዳም በዚያው edit ይደረግ
    try:
        await _edit_winner_board_for_admins(bot, _group_id, msg.reply_to_message.message_id, announcement)
    except Exception as _dm_err:
        logger.warning(f"⚠️ [WinnerDM] ለ admin ማስተካከል አልተቻለም: {_dm_err}")

    return True


# ============================================================
# HELPERS
# ============================================================

async def download_image_as_base64(file_id: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        get_file_res = await client.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
            params={"file_id": file_id}
        )
        get_file_res.raise_for_status()
        file_path = get_file_res.json()["result"]["file_path"]
        file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
        res = await client.get(file_url)
        res.raise_for_status()
        return base64.b64encode(res.content).decode("utf-8")
