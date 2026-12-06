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
from openai import OpenAI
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
from jina_brain import get_shared_jina_key

logger = logging.getLogger(__name__)
logger.warning("🟢 handlers.py VERSION=2026-10-04-zemen-ad-fix loaded")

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


async def _call_groq_with_rotation(messages: list, max_tokens: int = 300) -> str:
    total_keys = len(_groq_clients)
    max_attempts = total_keys * 2
    last_limited_key = None
    for attempt in range(max_attempts):
        client = _get_groq_client()
        key_num = (_groq_index - 1) % total_keys + 1
        try:
            response = await asyncio.to_thread(
                lambda c=client: c.chat.completions.create(
                    model=GROQ_TEXT_MODEL,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=0.1,
                    reasoning_effort="none",  # qwen3.6-27b defaults to thinking mode;
                                               # disable it or max_tokens gets eaten by
                                               # <think> reasoning and content comes back empty
                )
            )
            raw = response.choices[0].message.content or ""
            text = _strip_think_block(raw.strip())
            logger.info(f"[Groq] raw response ({key_num}): {raw[:300]!r}")
            if not text:
                logger.warning(f"[Groq] Key #{key_num} returned empty content — attempt {attempt+1}/{max_attempts}")
                continue
            if last_limited_key is not None and last_limited_key != key_num:
                logger.info(f"[Groq] 🔄 Rotated: Key #{last_limited_key} → Key #{key_num}")
            logger.info(f"[Groq] ✅ Key #{key_num}/{total_keys} used ({GROQ_TEXT_MODEL})")
            return text
        except Exception as e:
            err_str = str(e).lower()
            if "rate" in err_str or "429" in err_str or "limit" in err_str:
                logger.warning(f"[Groq] Key #{key_num} rate limited — attempt {attempt+1}/{max_attempts}")
                last_limited_key = key_num
                if (attempt + 1) % total_keys == 0:
                    logger.info("[Groq] All keys exhausted — waiting 10s...")
                    await asyncio.sleep(10)
                continue
            logger.error(f"[Groq] Non-rate error: {e}")
            raise
    raise RuntimeError("All Groq keys exhausted or returned empty content")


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
            logger.info(f"[Groq Vision] raw response ({key_num}): {raw[:300]!r}")
            if not text:
                logger.warning(f"[Groq Vision] Key #{key_num} returned empty content — attempt {attempt+1}/{max_attempts}")
                continue
            logger.info(f"[Groq Vision] ✅ Key #{key_num}/{total_keys} used ({GROQ_VISION_MODEL})")
            return text
        except Exception as e:
            err_str = str(e).lower()
            if "rate" in err_str or "429" in err_str or "limit" in err_str:
                logger.warning(f"[Groq Vision] Key #{key_num} rate limited — attempt {attempt+1}/{max_attempts}")
                if (attempt + 1) % total_keys == 0:
                    logger.info("[Groq Vision] All keys exhausted — waiting 10s...")
                    await asyncio.sleep(10)
                continue
            logger.error(f"[Groq Vision] Non-rate error: {e}")
            raise
    raise RuntimeError("All Groq keys exhausted")


# ============================================================
# JINA KEY ROTATION
# ============================================================

def _get_jina_key() -> str:
    return get_shared_jina_key()


# ============================================================
# MISTRAL KEY ROTATION  (replaces NVIDIA for vision — same rotation/
# rate-limit/health-check structure as before, just pointed at a
# different provider + model. NVIDIA_API_KEYS/config left untouched
# elsewhere in case it's still referenced; this pool reads
# MISTRAL_API_KEYS instead.)
# ============================================================

try:
    from config import ZAI_API_KEYS as MISTRAL_API_KEYS
except ImportError:
    MISTRAL_API_KEYS = []

_nvidia_index = 0
_nvidia_clients = [
    OpenAI(
        base_url="https://api.z.ai/api/paas/v4/",
        api_key=key,
        max_retries=0,  # SDK ራሱ እንደገና እንዳይሞክር — ኮዱ ራሱ rotation ያደርጋል
        timeout=60,
    ) for key in MISTRAL_API_KEYS
] if MISTRAL_API_KEYS else []

# Models are tried in order. If one returns 403 tier_not_allowed (or 404), it is
# skipped for MISTRAL_MODEL_SKIP_SECONDS and the next one is used automatically.
MISTRAL_VISION_MODELS = ["glm-4.6v-flash"]
MISTRAL_VISION_MODEL = MISTRAL_VISION_MODELS[0]  # (used by health-check ping)
MISTRAL_MODEL_SKIP_SECONDS = 3600
_mistral_bad_models = {}  # model -> time when it was marked not-allowed


def _mistral_pick_model(models: list) -> str:
    now = time.time()
    for m in models:
        if now - _mistral_bad_models.get(m, 0) > MISTRAL_MODEL_SKIP_SECONDS:
            return m
    raise RuntimeError("No Mistral model allowed for this key/tier")


def _mistral_is_tier_error(e) -> bool:
    t = str(e).lower()
    return ("tier_not_allowed" in t or "not available in your subscription" in t
            or "error code: 403" in t or "error code: 404" in t)

NVIDIA_RPM_LIMIT = 25  # ministral-14b = 0.5 RPS = 30/min; 25 leaves headroom (vision + text share this limiter)
NVIDIA_WINDOW_SECONDS = 60
# ministral-14b = 0.5 req/sec → at least 2.1s between call STARTS per key.
# Photos that arrive together are queued and processed one by one.
NVIDIA_MIN_INTERVAL = 2.1
_nvidia_next_slot = defaultdict(float)  # key idx -> earliest time the next call may start
NVIDIA_MAX_WAIT_SECONDS = 120
NVIDIA_HEALTH_RECHECK_INTERVAL = 7 * 60

_nvidia_lock = asyncio.Lock()
_zai_key_locks = defaultdict(asyncio.Lock)  # key idx -> በአንድ ጊዜ አንድ ጥሪ ብቻ (Z.ai free: 1 concurrent)
_nvidia_call_times = defaultdict(deque)
_nvidia_blocked_until = {}
_nvidia_health_task_started = False


def _get_nvidia_client():
    global _nvidia_index
    if not _nvidia_clients:
        raise RuntimeError("MISTRAL_API_KEYS ያልተቀመጠ!")
    client = _nvidia_clients[_nvidia_index]
    _nvidia_index = (_nvidia_index + 1) % len(_nvidia_clients)
    return client


def _nvidia_prune_window(idx: int, now: float):
    q = _nvidia_call_times[idx]
    while q and now - q[0] > NVIDIA_WINDOW_SECONDS:
        q.popleft()


async def _get_available_nvidia_client(max_wait: int = NVIDIA_MAX_WAIT_SECONDS):
    """Pick a key and reserve a time-slot on it. Calls to the same key are spaced
    NVIDIA_MIN_INTERVAL seconds apart, so photos arriving together are queued and
    processed one by one instead of all hitting Mistral at once (→ 429)."""
    global _nvidia_index
    deadline = time.time() + max_wait

    while True:
        chosen = None  # (idx, delay)
        soonest_free_at = None

        async with _nvidia_lock:
            now = time.time()
            for _ in range(len(_nvidia_clients)):
                idx = _nvidia_index
                _nvidia_index = (_nvidia_index + 1) % len(_nvidia_clients)

                _nvidia_prune_window(idx, now)
                q = _nvidia_call_times[idx]

                if len(q) < NVIDIA_RPM_LIMIT:
                    slot = max(now, _nvidia_next_slot[idx] + NVIDIA_MIN_INTERVAL)
                    if slot - now <= max_wait:
                        _nvidia_next_slot[idx] = slot
                        q.append(slot)
                        chosen = (idx, slot - now)
                        break
                    key_free_at = slot
                else:
                    key_free_at = q[0] + NVIDIA_WINDOW_SECONDS

                if soonest_free_at is None or key_free_at < soonest_free_at:
                    soonest_free_at = key_free_at

        if chosen is not None:
            idx, delay = chosen
            if delay > 0.05:
                logger.info(f"[Mistral] queued — waiting {delay:.1f}s for key #{idx+1} slot")
                await asyncio.sleep(delay)
            return _nvidia_clients[idx], idx

        now = time.time()
        if now >= deadline:
            raise RuntimeError("All Mistral keys are at their rate limit — timed out waiting")

        wait_time = max(0.5, (soonest_free_at or now + 1) - now)
        wait_time = min(wait_time, deadline - now, 5)
        logger.info(f"[Mistral] ሁሉም keys busy — {wait_time:.1f}s እየጠበቅን...")
        await asyncio.sleep(wait_time)


def _nvidia_mark_blocked(idx: int):
    _nvidia_blocked_until[idx] = time.time()


def _nvidia_clear_blocked(idx: int):
    _nvidia_blocked_until.pop(idx, None)


async def _background_recheck_blocked_nvidia_keys():
    while True:
        try:
            await asyncio.sleep(NVIDIA_HEALTH_RECHECK_INTERVAL)

            for idx in list(_nvidia_blocked_until.keys()):
                if idx >= len(_nvidia_clients):
                    _nvidia_blocked_until.pop(idx, None)
                    continue

                client = _nvidia_clients[idx]
                try:
                    await asyncio.to_thread(
                        lambda c=client: c.chat.completions.create(
                            model=MISTRAL_VISION_MODEL,
                            messages=[{"role": "user", "content": "ping"}],
                            max_tokens=1,
                        )
                    )
                    _nvidia_clear_blocked(idx)
                    async with _nvidia_lock:
                        _nvidia_call_times[idx].clear()
                    logger.info(f"[Mistral Health] Key {idx} ነፃ ሆኗል — ወደ rotation ተመለሰ")
                except Exception as e:
                    err_str = str(e).lower()
                    if "rate" in err_str or "429" in err_str or "limit" in err_str:
                        logger.info(f"[Mistral Health] Key {idx} ገና busy — {NVIDIA_HEALTH_RECHECK_INTERVAL//60} ደቂቃ ይጠብቅ")
                        _nvidia_mark_blocked(idx)
                    else:
                        logger.warning(f"[Mistral Health] Key {idx} non-rate error during recheck: {e}")
        except Exception as loop_err:
            logger.error(f"[Mistral Health] background loop error: {loop_err}", exc_info=True)


def ensure_nvidia_health_task_started():
    global _nvidia_health_task_started
    if _nvidia_health_task_started or not _nvidia_clients:
        return
    _nvidia_health_task_started = True
    try:
        asyncio.create_task(_background_recheck_blocked_nvidia_keys())
        logger.info("[Mistral Health] background recheck task started")
    except RuntimeError:
        _nvidia_health_task_started = False


def _log_mistral_limit_info(e, label: str):
    """429 ሲመጣ Mistral የላከውን rate-limit headers እና body ሎግ ላይ አሳይ።"""
    try:
        resp = getattr(e, "response", None)
        if resp is None:
            logger.warning(f"[{label}] 429 (no response object): {e}")
            return
        info = {
            k: v for k, v in resp.headers.items()
            if "ratelimit" in k.lower() or k.lower() == "retry-after"
        }
        logger.warning(f"[{label}] 429 headers={info} body={resp.text[:300]}")
    except Exception as ex:
        logger.warning(f"[{label}] could not read limit info: {ex}")


async def _call_nvidia_with_rotation(image_base64: str, prompt: str) -> str:
    total_keys = len(_nvidia_clients)
    if total_keys == 0:
        raise RuntimeError("MISTRAL_API_KEYS ያልተቀመጠ!")

    max_attempts = total_keys * 3 + len(MISTRAL_VISION_MODELS)
    last_error = None
    last_limited_idx = None

    for attempt in range(max_attempts):
        try:
            client, idx = await _get_available_nvidia_client()
        except RuntimeError as e:
            logger.warning(f"[Mistral] {e} — retrying once more after short wait")
            await asyncio.sleep(2)
            continue

        model = _mistral_pick_model(MISTRAL_VISION_MODELS)
        try:
            async with _zai_key_locks[idx]:
                response = await asyncio.to_thread(
                    lambda c=client, m=model: c.chat.completions.create(
                        model=m,
                        messages=[{
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}},
                                {"type": "text", "text": prompt},
                            ],
                        }],
                        max_tokens=600,
                        temperature=0.1,
                        extra_body={"thinking": {"type": "disabled"}},
                    )
                )
            _nvidia_clear_blocked(idx)
            _u = getattr(response, "usage", None)
            if _u:
                logger.info(f"[Mistral] tokens used: total={_u.total_tokens}")
            raw = response.choices[0].message.content or ""
            text = raw.strip()
            logger.info(f"[Mistral] raw response (key {idx+1}): {raw[:300]!r}")
            if not text:
                logger.warning(f"[Mistral] Key #{idx+1} returned empty content — attempt {attempt+1}/{max_attempts}")
                last_limited_idx = idx
                continue
            if last_limited_idx is not None and last_limited_idx != idx:
                logger.info(f"[Mistral] 🔄 Rotated: Key #{last_limited_idx+1} → Key #{idx+1}")
            logger.info(f"[Mistral] ✅ Key #{idx+1}/{total_keys} used ({model})")
            return text
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            if "rate" in err_str or "429" in err_str or "limit" in err_str:
                _log_mistral_limit_info(e, "Mistral")
                logger.warning(f"[Mistral] Key #{idx+1} rate limited — attempt {attempt+1}/{max_attempts}")
                _nvidia_mark_blocked(idx)
                last_limited_idx = idx
                continue
            if _mistral_is_tier_error(e):
                logger.warning(f"[Mistral] model {model} not allowed — skipping it, trying next: {e}")
                _mistral_bad_models[model] = time.time()
                continue
            logger.error(f"[Mistral] Non-rate error: {e}")
            raise

    raise RuntimeError(f"All Mistral keys exhausted after {max_attempts} attempts: {last_error}")


# Mistral text-only model — used for SMS parsing / URL-receipt parsing /
# Amharic descriptions (Mistral has noticeably better Amharic quality than
# Groq's qwen3.6-27b). Uses the SAME rotation/rate-limit pool as the vision
# calls above (_get_available_nvidia_client) since it's the same provider —
# just without an image in the payload. Groq is now only a fallback here,
# used ONLY when the Mistral pool itself is exhausted/rate-limited/erroring.
MISTRAL_TEXT_MODELS = ["glm-4.7-flash"]
MISTRAL_TEXT_MODEL = MISTRAL_TEXT_MODELS[0]


async def _call_mistral_text_with_rotation(messages: list, max_tokens: int = 400) -> str:
    total_keys = len(_nvidia_clients)
    if total_keys == 0:
        raise RuntimeError("MISTRAL_API_KEYS ያልተቀመጠ!")

    max_attempts = total_keys * 3 + len(MISTRAL_TEXT_MODELS)
    last_error = None
    last_limited_idx = None

    for attempt in range(max_attempts):
        try:
            client, idx = await _get_available_nvidia_client()
        except RuntimeError as e:
            logger.warning(f"[Mistral Text] {e} — retrying once more after short wait")
            await asyncio.sleep(2)
            continue

        model = _mistral_pick_model(MISTRAL_TEXT_MODELS)
        try:
            async with _zai_key_locks[idx]:
                response = await asyncio.to_thread(
                    lambda c=client, m=model: c.chat.completions.create(
                        model=m,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=0.1,
                        extra_body={"thinking": {"type": "disabled"}},
                    )
                )
            _nvidia_clear_blocked(idx)
            _u = getattr(response, "usage", None)
            if _u:
                logger.info(f"[Mistral Text] tokens used: total={_u.total_tokens}")
            raw = response.choices[0].message.content or ""
            text = raw.strip()
            logger.info(f"[Mistral Text] raw response (key {idx+1}): {raw[:300]!r}")
            if not text:
                logger.warning(f"[Mistral Text] Key #{idx+1} returned empty content — attempt {attempt+1}/{max_attempts}")
                last_limited_idx = idx
                continue
            if last_limited_idx is not None and last_limited_idx != idx:
                logger.info(f"[Mistral Text] 🔄 Rotated: Key #{last_limited_idx+1} → Key #{idx+1}")
            logger.info(f"[Mistral Text] ✅ Key #{idx+1}/{total_keys} used ({model})")
            return text
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            if "rate" in err_str or "429" in err_str or "limit" in err_str:
                _log_mistral_limit_info(e, "Mistral Text")
                logger.warning(f"[Mistral Text] Key #{idx+1} rate limited — attempt {attempt+1}/{max_attempts}")
                _nvidia_mark_blocked(idx)
                last_limited_idx = idx
                continue
            if _mistral_is_tier_error(e):
                logger.warning(f"[Mistral Text] model {model} not allowed — skipping it, trying next: {e}")
                _mistral_bad_models[model] = time.time()
                continue
            logger.error(f"[Mistral Text] Non-rate error: {e}")
            raise

    raise RuntimeError(f"All Mistral text keys exhausted after {max_attempts} attempts: {last_error}")


# Z.ai free text model (glm-4.7-flash) ሁልጊዜ 429 (code 1302) ይመታል → SMS ትንተና 6+ ሰከንድ ይዘገያል።
# False = text ትንተና በቀጥታ ወደ Groq ይሄዳል (Z.ai ለፎቶ ብቻ)። ወደ Z.ai ለመመለስ True አድርግ።
TEXT_USE_ZAI = False


async def _call_text_ai_mistral_then_groq(messages: list, max_tokens: int = 400) -> str:
    """
    Mistral primary → Groq fallback (Groq ጥቅም ላይ የሚውለው Mistral pool ራሱ
    ሙሉ በሙሉ ሲያልቅ/rate-limit ሲመታ/error ሲሰጥ ብቻ ነው)። parse_sms(),
    URL-receipt parsing, እና Amharic description ሁሉ ይህንኑ ይጠቀማሉ።
    """
    if TEXT_USE_ZAI and _nvidia_clients:
        try:
            return await _call_mistral_text_with_rotation(messages, max_tokens=max_tokens)
        except Exception as e:
            logger.warning(f"[TextAI] Mistral exhausted/failed — falling back to Groq: {e}")
    elif TEXT_USE_ZAI:
        logger.warning("[TextAI] No Mistral keys configured — using Groq directly")

    return await _call_groq_with_rotation(messages, max_tokens=max_tokens)


# ============================================================
# GEMINI KEY ROTATION (NVIDIA-style sliding window RPM tracking)
# ============================================================

try:
    from config import GEMINI_API_KEYS
except ImportError:
    GEMINI_API_KEYS = []

GEMINI_MODEL = "gemini-2.5-flash"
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


async def _get_available_gemini_key(max_wait: int = GEMINI_MAX_WAIT_SECONDS):
    global _gemini_index
    if not GEMINI_API_KEYS:
        raise RuntimeError("GEMINI_API_KEY ያልተቀመጠ!")

    deadline = time.time() + max_wait
    total_keys = len(GEMINI_API_KEYS)

    while True:
        async with _gemini_lock:
            now = time.time()
            soonest_free_at = None

            for _ in range(total_keys):
                idx = _gemini_index
                _gemini_index = (_gemini_index + 1) % total_keys

                _gemini_prune_window(idx, now)
                q = _gemini_call_times[idx]

                if len(q) < GEMINI_RPM_LIMIT:
                    q.append(now)
                    return GEMINI_API_KEYS[idx], idx

                key_free_at = q[0] + GEMINI_WINDOW_SECONDS
                if soonest_free_at is None or key_free_at < soonest_free_at:
                    soonest_free_at = key_free_at

        now = time.time()
        if now >= deadline:
            raise RuntimeError("All Gemini keys are at their rate limit — timed out waiting")

        wait_time = max(0.5, (soonest_free_at or now + 1) - now)
        wait_time = min(wait_time, deadline - now, 5)
        logger.info(f"[Gemini] ሁሉም keys busy — {wait_time:.1f}s እየጠበቅን...")
        await asyncio.sleep(wait_time)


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
                    url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent?key={key}"
                    async with httpx.AsyncClient(timeout=15) as client:
                        res = await client.post(
                            url,
                            json={"contents": [{"parts": [{"text": "ping"}]}]},
                        )
                    if res.status_code == 200:
                        _gemini_clear_blocked(idx)
                        async with _gemini_lock:
                            _gemini_call_times[idx].clear()
                        logger.info(f"[Gemini Health] Key {idx} ነፃ ሆኗል — ወደ rotation ተመለሰ")
                    elif res.status_code == 429:
                        logger.info(f"[Gemini Health] Key {idx} ገና busy — {GEMINI_HEALTH_RECHECK_INTERVAL//60} ደቂቃ ይጠብቅ")
                        _gemini_mark_blocked(idx)
                    else:
                        logger.warning(f"[Gemini Health] Key {idx} non-rate status {res.status_code} during recheck")
                except Exception as e:
                    logger.warning(f"[Gemini Health] Key {idx} recheck error: {e}")
        except Exception as loop_err:
            logger.error(f"[Gemini Health] background loop error: {loop_err}", exc_info=True)


def ensure_gemini_health_task_started():
    global _gemini_health_task_started
    if _gemini_health_task_started or not GEMINI_API_KEYS:
        return
    _gemini_health_task_started = True
    try:
        asyncio.create_task(_background_recheck_blocked_gemini_keys())
        logger.info("[Gemini Health] background recheck task started")
    except RuntimeError:
        _gemini_health_task_started = False


async def _call_gemini_with_rotation(image_base64: str, prompt: str) -> str:
    total_keys = len(GEMINI_API_KEYS)
    if total_keys == 0:
        raise RuntimeError("GEMINI_API_KEY ያልተቀመጠ!")

    max_attempts = total_keys * 3
    last_error = None
    last_limited_idx = None

    for attempt in range(max_attempts):
        try:
            key, idx = await _get_available_gemini_key()
        except RuntimeError as e:
            logger.warning(f"[Gemini] {e} — retrying once more after short wait")
            await asyncio.sleep(2)
            continue

        try:
            url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent?key={key}"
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
                res = await client.post(url, json=payload)

            if res.status_code == 429:
                logger.warning(f"[Gemini] Key #{idx+1} rate limited — attempt {attempt+1}/{max_attempts}")
                _gemini_mark_blocked(idx)
                last_limited_idx = idx
                continue

            res.raise_for_status()
            data = res.json()
            candidates = data.get("candidates") or []
            raw = ""
            if candidates:
                parts = candidates[0].get("content", {}).get("parts") or []
                raw = "".join(p.get("text", "") for p in parts)
            text = raw.strip()
            logger.info(f"[Gemini] raw response (key {idx+1}): {raw[:300]!r}")
            if not text:
                logger.warning(f"[Gemini] Key #{idx+1} returned empty/blocked content ({data.get('promptFeedback')}) — attempt {attempt+1}/{max_attempts}")
                last_limited_idx = idx
                continue
            _gemini_clear_blocked(idx)
            if last_limited_idx is not None and last_limited_idx != idx:
                logger.info(f"[Gemini] 🔄 Rotated: Key #{last_limited_idx+1} → Key #{idx+1}")
            logger.info(f"[Gemini] ✅ Key #{idx+1}/{total_keys} used ({GEMINI_MODEL})")
            return text

        except httpx.HTTPStatusError as e:
            last_error = e
            logger.error(f"[Gemini] HTTP error on key #{idx+1}: {e}")
            raise
        except Exception as e:
            last_error = e
            logger.error(f"[Gemini] Non-rate error on key #{idx+1}: {e}")
            raise

    raise RuntimeError(f"All Gemini keys exhausted after {max_attempts} attempts: {last_error}")


# ============================================================
# SMS PARSER
# ============================================================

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
        logger.error(f"[SMS Parse] error: {e}", exc_info=True)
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
        logger.info(f"[URL Fetch] HTML preview (first 600): {html[:600]!r}")
        result_text = await _call_text_ai_mistral_then_groq(messages, max_tokens=400)
        logger.info(f"[URL Fetch] AI raw response: {result_text!r}")
        result_text = re.sub(r"^```json\s*", "", result_text)
        result_text = re.sub(r"^```\s*", "", result_text)
        result_text = re.sub(r"\s*```$", "", result_text)
        parsed = json.loads(result_text.strip())
        logger.info(f"[URL Fetch] AI parsed: {parsed}")
        if parsed.get("amount"):
            return parsed
        return None
    except Exception as e:
        logger.warning(f"[URL Fetch] AI parse error: {e}")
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
                logger.info(f"[URL Fetch] Jina succeeded (attempt {attempt+1})")
                result = await _parse_html_with_groq(res.text, url)
                if result:
                    return result
                fail_reason = "jina_ok_no_amount"
                logger.info("[URL Fetch] Jina content ok but no amount — trying direct")
                break

            elif res.status_code == 429:
                fail_reason = f"jina_rate_limit_{attempt+1}"
                logger.warning(f"[URL Fetch] Jina rate limited (attempt {attempt+1}) — rotating key")
                new_key = _get_jina_key()
                if new_key:
                    headers["Authorization"] = f"Bearer {new_key}"
                await asyncio.sleep(2)
                continue

            else:
                fail_reason = f"jina_status_{res.status_code}"
                logger.warning(f"[URL Fetch] Jina status {res.status_code} — trying direct")
                break

        except Exception as e:
            fail_reason = f"jina_error_{type(e).__name__}"
            logger.warning(f"[URL Fetch] Jina error (attempt {attempt+1}): {e}")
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
                logger.info("[URL Fetch] Direct fetch succeeded")
                result = await _parse_html_with_groq(res.text, url)
                if result:
                    return result
                fail_reason = "direct_ok_no_amount"
                logger.info("[URL Fetch] Direct fetch — no amount found")
            else:
                fail_reason = f"direct_status_{res.status_code}"
    except Exception as e:
        fail_reason = f"direct_error_{type(e).__name__}"
        logger.warning(f"[URL Fetch] Direct fetch failed: {e}")

    logger.error(f"[URL Fetch] All methods failed for: {url} | reason: {fail_reason}")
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
            logger.info(f"[SMS] processed: {result}")
        except Exception as e:
            logger.error(f"[SMS] background error: {e}", exc_info=True)

    _task = asyncio.create_task(_run())
    _sms_bg_tasks.add(_task)
    _task.add_done_callback(_sms_bg_tasks.discard)
    return {"success": True, "queued": True}


async def _handle_sms_webhook_impl(raw_sms: str, bot=None, nekay_cb=None, group_id: int = None) -> dict:
    logger.info(f"[SMS] Received: {raw_sms}")

    parsed = await parse_sms(raw_sms)
    if not parsed:
        return {"success": False, "reason": "unparseable"}

    if not parsed.get("is_incoming"):
        logger.info("[SMS] Outgoing SMS — skipping")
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
        logger.info(f"[SMS] Sender name/last4 incomplete — fetching from URL: {url}")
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

    logger.info(f"[SMS] type={sms_type} | amount={amount} | sender={sender_name} | ref={ref} | group={group_id}")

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
            )
        except Exception as e:
            logger.warning(f"[SMS] payment_claim fingerprint lookup error: {e}")
            claim = None

        if claim and bot:
            claim_telegram_id = claim["telegram_id"]
            confirm_result = confirm_payment(claim_telegram_id, amount, group_id=group_id)
            confirmed = confirm_result["confirmed"]

            try:
                claim_reply_text = _build_claim_reply(
                    amount, confirmed, confirm_result.get("remaining_balance"), settings,
                )
                await bot.send_message(
                    chat_id=claim["claim_chat_id"], text=claim_reply_text,
                    reply_to_message_id=claim.get("claim_message_id"),
                )
            except Exception as e:
                logger.warning(f"[SMS] payment_claim reply error: {e}")

            try:
                save_user_fingerprint(
                    group_id=group_id, telegram_id=claim_telegram_id,
                    full_name=sender_name, phone_last4=phone_last4,
                    account_last4=account_last4, pay_type=sms_type or "",
                )
            except Exception as e:
                logger.warning(f"[SMS] payment_claim fingerprint learn error: {e}")

            try:
                delete_pending_screenshot_payment(group_id, claim_telegram_id)
            except Exception:
                pass

            if confirmed and settings:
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
                logger.warning(f"[log_transaction] Error: {_log_err}")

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
                logger.warning(f"[Describe] Failed: {e}")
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

        logger.info(f"[Payment] type={photo_type} | amount={amount} | sender={sender_name} | ref={ref} | user={username} | group={_group_id}")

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
                context_label="Payment Photo",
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
        logger.error(f"[Payment] Photo handler error: {e}", exc_info=True)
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

async def _fingerprint_fallback_match(group_id: int, telegram_id: int, game_id, context_label: str = ""):
    try:
        from database import get_conn
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT full_name, phone_last4, account_last4
            FROM user_payment_fingerprints
            WHERE group_id=%s AND telegram_id=%s
            LIMIT 1
        """, (group_id, telegram_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
    except Exception as e:
        logger.warning(f"[{context_label}] fingerprint lookup error: {e}")
        row = None

    if not row:
        return None

    fp_name, fp_phone, fp_account = row
    if not fp_name and not fp_phone and not fp_account:
        return None

    try:
        fp_match = find_unmatched_sms_for_user(
            group_id=group_id, sender_name=fp_name,
            phone_last4=fp_phone, account_last4=fp_account,
            game_id=game_id,
        )
    except Exception as e:
        logger.warning(f"[{context_label}] fingerprint SMS match error: {e}")
        return None

    if fp_match:
        logger.info(f"[{context_label}] ✅ Fallback matched via fingerprint | telegram_id={telegram_id} | amount={fp_match.get('amount')}")
    return fp_match


# ============================================================
# Receipt URL handler
# ============================================================

async def handle_receipt_url(bot, msg, url: str, telegram_id: int, group_id: int, nekay_cb=None):
    chat_id = msg.chat.id
    _group_id = group_id or chat_id

    try:
        receipt_msg = await msg.reply_text("እሺ ቤተሰብ 🙏")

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

        logger.info(f"[Receipt URL] bank={bank} | amount={amount} | sender={sender_name} | ref={ref} | group={_group_id}")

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
                context_label="Receipt URL",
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
            )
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
        logger.error(f"[Receipt URL] Error: {e}", exc_info=True)
        await msg.reply_text("❌ Error ተፈጥሯል።")


# ============================================================
# SCREENSHOT ANALYZER — Mistral primary, Gemini fallback (Amharic)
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
        logger.info(f"[Screenshot] ✅ parsed via {label} | photoType={parsed.get('photoType')} amount={parsed.get('amount')}")
        return parsed

    if SCREENSHOT_PRIMARY == "gemini":
        try:
            text2 = await _call_gemini_with_rotation(image_base64, prompt)
            logger.info(f"[Screenshot] Gemini raw response: {text2[:300]!r}")
            return _parse(text2, "Gemini")
        except Exception as e:
            logger.warning(f"[Screenshot] Gemini failed/unparseable: {e} — trying Mistral")
            try:
                text = await _call_nvidia_with_rotation(image_base64, prompt)
                logger.info(f"[Screenshot] Mistral raw response: {text[:300]!r}")
                return _parse(text, "Mistral")
            except Exception as e2:
                logger.error(f"[Screenshot] Both Gemini and Mistral failed: {e2}")
                return {"photoType": "other", "amount": None, "sender_name": None, "ref": None, "description": "Could not analyze"}

    nvidia_parsed = None
    try:
        text = await _call_nvidia_with_rotation(image_base64, prompt)
        logger.info(f"[Screenshot] Mistral raw response: {text[:300]!r}")
        nvidia_parsed = _parse(text, "Mistral")
    except Exception as e:
        logger.warning(f"[Screenshot] Mistral failed/unparseable: {e}")

    # Use Gemini if Mistral failed outright, OR if Mistral succeeded but flagged Amharic text
    needs_gemini = nvidia_parsed is None or nvidia_parsed.get("lang") == "amharic"

    if needs_gemini:
        try:
            reason = "detected Amharic" if nvidia_parsed else "Mistral failed"
            logger.info(f"[Screenshot] → Gemini fallback ({reason})")
            text2 = await _call_gemini_with_rotation(image_base64, prompt)
            logger.info(f"[Screenshot] Gemini raw response: {text2[:300]!r}")
            return _parse(text2, "Gemini")
        except Exception as e:
            logger.warning(f"[Screenshot] Gemini fallback failed: {e}")
            if nvidia_parsed is not None:
                # Mistral succeeded (even if Amharic) — better than nothing
                return nvidia_parsed

    if nvidia_parsed is not None:
        return nvidia_parsed

    logger.error("[Screenshot] Both Mistral and Gemini failed to produce a parseable result")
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
            logger.warning(f"[Winner] {provider_name} call failed: {e}")
            return None

        try:
            cleaned = _strip_think_block(text)
            cleaned = _extract_json_object(cleaned)
            parsed = json.loads(cleaned.strip())
        except Exception as e:
            logger.warning(f"[Winner] {provider_name} returned unparseable JSON ({e})")
            return None

        logger.info(f"[Winner] {provider_name} parsed: {parsed}")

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
            logger.warning(f"[Winner] {provider_name} returned non-numeric ticket value ({e})")
            return None
        if not result:
            return None
        if any(not (1 <= n <= 100) for n in result.values()):
            logger.warning(f"[Winner] {provider_name} returned out-of-range ticket number(s) {result} — rejecting")
            return None

        try:
            confidence = int(parsed.get("confidence", 0))
        except (TypeError, ValueError):
            confidence = 0
        return {"result": result, "confidence": confidence, "not_lottery": False}

    # 1) Mistral first. High confidence (>= WINNER_CONFIDENCE_THRESHOLD) → trust it outright.
    mistral_outcome = await _try_provider("Mistral", _call_nvidia_with_rotation)
    if mistral_outcome and mistral_outcome["not_lottery"]:
        return None  # valid classification (not a lottery photo)

    if mistral_outcome and mistral_outcome["confidence"] >= WINNER_CONFIDENCE_THRESHOLD:
        logger.info(f"[Winner] ✅ Analyzed via Mistral (confidence={mistral_outcome['confidence']}) | result={mistral_outcome['result']}")
        return mistral_outcome["result"]

    # 2) Mistral missing/failed/low-confidence → ask Gemini. Gemini's own
    # reading is trusted outright (no cross-check against Mistral) as long
    # as it clears the lower GEMINI_TRUST_THRESHOLD bar.
    if mistral_outcome:
        logger.info(f"[Winner] Mistral confidence={mistral_outcome['confidence']} < {WINNER_CONFIDENCE_THRESHOLD} — asking Gemini")
    else:
        logger.info("[Winner] Mistral unavailable — asking Gemini")

    gemini_outcome = await _try_provider("Gemini", _call_gemini_with_rotation)
    if gemini_outcome and gemini_outcome["not_lottery"]:
        return None  # valid classification (not a lottery photo)

    if gemini_outcome and gemini_outcome["confidence"] >= GEMINI_TRUST_THRESHOLD:
        logger.info(f"[Winner] ✅ Analyzed via Gemini (confidence={gemini_outcome['confidence']}) | result={gemini_outcome['result']}")
        return gemini_outcome["result"]

    # 3) Neither provider cleared its trust bar — fall back to whichever
    # reading we do have, preferring the higher-confidence one.
    if gemini_outcome and mistral_outcome:
        if gemini_outcome["confidence"] >= mistral_outcome["confidence"]:
            logger.warning(f"[Winner] Neither cleared trust bar — using Gemini's lower-confidence result: {gemini_outcome['result']} (confidence={gemini_outcome['confidence']})")
            return gemini_outcome["result"]
        logger.warning(f"[Winner] Neither cleared trust bar — using Mistral's lower-confidence result: {mistral_outcome['result']} (confidence={mistral_outcome['confidence']})")
        return mistral_outcome["result"]
    if gemini_outcome:
        logger.warning(f"[Winner] Only Gemini responded (low confidence) — using its result: {gemini_outcome['result']} (confidence={gemini_outcome['confidence']})")
        return gemini_outcome["result"]
    if mistral_outcome:
        logger.warning(f"[Winner] Only Mistral responded (low confidence) — using its result: {mistral_outcome['result']} (confidence={mistral_outcome['confidence']})")
        return mistral_outcome["result"]

    logger.error("[Winner] Both Mistral and Gemini failed to produce a parseable result")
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
                logger.warning(f"[Winner] Could not set reaction: {e}")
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
                    logger.warning(f"[log_transaction] Error: {_log_err}")

            place_block = f"{medal} {place}ኛ #{number}\n   " + "\n   ".join(winner_parts)
            blocks.append(place_block)

        announcement = "\n\n".join(blocks)
        await msg.reply_text(announcement)

        return True

    except Exception as e:
        logger.error(f"[Winner] Handler error: {e}", exc_info=True)
        await msg.reply_text("❌ Error ተፈጥሯል።")
        return False


# ============================================================
# MATCH NOTIFICATION
# ============================================================

async def notify_match(bot, match_data: dict, reply_msg_id=None, chat_id=None, nekay_cb=None, success_msg: str = None, receipt_msg_id: int = None, receipt_chat_id: int = None, custom_reply_fn=None):
    from board import build_board

    telegram_id = match_data["telegram_id"]
    amount = match_data["amount"]
    _group_id = match_data.get("group_id") or chat_id or GROUP_CHAT_ID

    result = confirm_payment(telegram_id, amount, group_id=_group_id)
    confirmed = result["confirmed"]
    remaining_balance = result["remaining_balance"]

    logger.info(f"[Match] ✅ TelegramID: {telegram_id} | ETB {amount} | confirmed: {len(confirmed)}")

    # ✅ Fingerprint learn — ክፍያ በተሳካ ሁኔታ ሲረጋገጥ (screenshot/SMS ማች)
    # ይህ user's phone/account last-4 + ስም ይማራል/ይዘምናል፣ ወደፊት "ልኬያለው"
    # ብቻ ቢል ራስ-ሰር እንዲዛመድ
    try:
        pay_type = match_data.get("type") or ""
        sender_name = match_data.get("sender_name")
        phone_last4 = match_data.get("phone_last4")
        account_last4 = match_data.get("account_last4")
        if _group_id and (sender_name or phone_last4 or account_last4):
            save_user_fingerprint(
                group_id=_group_id, telegram_id=telegram_id,
                full_name=sender_name, phone_last4=phone_last4,
                account_last4=account_last4, pay_type=pay_type,
            )
    except Exception as _fp_err:
        logger.warning(f"[Fingerprint] learn error: {_fp_err}")

    # ✅ Stale-claim cleanup — user screenshot/URL እና "ልኬያለው" ሁለቱንም
    # (ለተመሳሳይ ክፍያ) ቢጠቀም፣ ገንዘቡ በዚህ (screenshot/URL/SMS-direct) path
    # ከተረጋገጠ ቀድሞ "ልኬያለው" ብሎ የተቀመጠው pending payment_claim (ካለ)
    # stale ሆኖ እንዳይቀር ወዲያውኑ ይጠፋል።
    try:
        if _group_id and telegram_id:
            delete_payment_claim(_group_id, telegram_id)
    except Exception as _claim_err:
        logger.warning(f"[PaymentClaim] stale cleanup error: {_claim_err}")

    target_chat = _group_id

    if confirmed:
        final_msg = success_msg or random.choice(PAYMENT_SUCCESS_MESSAGES)
        if custom_reply_fn:
            try:
                final_msg = custom_reply_fn(confirmed, remaining_balance)
            except Exception as _cr_err:
                logger.warning(f"[NotifyMatch] custom_reply_fn error (confirmed): {_cr_err}")
        if receipt_msg_id and receipt_chat_id:
            try:
                await bot.delete_message(chat_id=receipt_chat_id, message_id=receipt_msg_id)
            except Exception:
                pass
        if target_chat:
            if reply_msg_id:
                await bot.send_message(chat_id=target_chat, text=final_msg, reply_to_message_id=reply_msg_id)
            else:
                await bot.send_message(chat_id=target_chat, text=final_msg)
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
                logger.warning(f"[NotifyMatch] custom_reply_fn error (not confirmed): {_cr_err}")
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
                    if reply_msg_id:
                        await bot.send_message(chat_id=target_chat, text=message, reply_to_message_id=reply_msg_id)
                    else:
                        await bot.send_message(chat_id=target_chat, text=message)
        elif target_chat:
            if reply_msg_id:
                await bot.send_message(chat_id=target_chat, text=message, reply_to_message_id=reply_msg_id)
            else:
                await bot.send_message(chat_id=target_chat, text=message)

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
        logger.warning(f"[log_transaction] Error: {_log_err}")

    if confirmed and target_chat:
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

async def handle_payment_claim(bot, msg, user_id: int, group_id: int, settings: dict = None):
    """
    User "ልኬያለው"/"done"/"✅" ወዘተ ብቻ ጽሁፍ (ምንም screenshot ሳይኖር) ሲልክ ይጠራል።

    1) ይህ user ቀድሞ fingerprint (phone/account last4 + ስም) ካለው፣ unmatched
       sms_payments pool ውስጥ fingerprint-matched SMS ካገኘ → confirm_payment()
       ጠርቶ **"<amount> ብር"** ብቻ (ምንም ተጨማሪ ጽሁፍ) reply ያደርጋል።
    2) fingerprint የለውም ወይም unmatched SMS ገና ካልደረሰ → ምንም ጽሁፍ አይላክም፣
       🙏 reaction ብቻ ተደርጎ ይጠብቃል (SMS webhook ወይም admin ## paste ይመጣል)።
    """
    _group_id = group_id or msg.chat.id

    fp_conn_ok = True
    try:
        from database import get_conn
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT full_name, phone_last4, account_last4
            FROM user_payment_fingerprints
            WHERE group_id=%s AND telegram_id=%s
            LIMIT 1
        """, (_group_id, user_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
    except Exception as e:
        logger.warning(f"[PaymentClaim] fingerprint lookup error: {e}")
        row = None

    if not row:
        # fingerprint የለም — ምንም አናድርግ፣ 🙏 reaction ብቻ
        try:
            await bot.set_message_reaction(chat_id=msg.chat.id, message_id=msg.message_id, reaction=["🙏"])
        except Exception as e:
            logger.warning(f"[PaymentClaim] Could not set reaction: {e}")
        return

    full_name, phone_last4, account_last4 = row

    game_id = settings["id"] if settings else None
    sms_match = find_unmatched_sms_for_user(
        group_id=_group_id, sender_name=full_name,
        phone_last4=phone_last4, account_last4=account_last4,
        game_id=game_id,
    )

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
            logger.warning(f"[PaymentClaim] save_payment_claim error: {e}")
        try:
            await bot.set_message_reaction(chat_id=msg.chat.id, message_id=msg.message_id, reaction=["🙏"])
        except Exception as e:
            logger.warning(f"[PaymentClaim] Could not set reaction: {e}")
        return

    amount = sms_match["amount"]
    result = confirm_payment(user_id, amount, group_id=_group_id)
    confirmed = result["confirmed"]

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
        logger.warning(f"[PaymentClaim] reply error: {e}")

    if confirmed and settings:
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
        logger.warning(f"[log_transaction] Error: {_log_err}")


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

    try:
        save_user_fingerprint(
            group_id=_group_id, telegram_id=target_user_id,
            full_name=sender_name, phone_last4=phone_last4,
            account_last4=account_last4, pay_type=pay_type or "",
        )
    except Exception as e:
        logger.warning(f"[AdminSmsPaste] fingerprint save error: {e}")

    settings = get_active_settings(group_id=_group_id)
    if result["confirmed"] and settings:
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
        logger.warning(f"[log_transaction] Error: {_log_err}")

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
        logger.error(f"[Describe] Error: {e}")
        return "ℹ️ ይህ ምስል የክፍያ ደረሰኝ አይደለም።"


# ============================================================
# WINNER CORRECTION (admin replies to a winner announcement with
# "#/ 10 20 31" to fix a misread number). Self-contained addition —
# does not touch any existing handler. Wiring into bot.py (detecting
# the reply + fetching `previous_winners` from the DB) comes next.
# ============================================================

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

    for place, new_number in enumerate(numbers, start=1):
        prize = prize_map.get(place)
        medal = medals.get(place, "🎖️")

        # 1) Reverse whatever was previously (incorrectly) paid for this place
        old = prev_by_place.get(place)
        if old:
            for u in old.get("users", []):
                try:
                    reverse_winner_balance(game_id, u["telegram_id"], u["split_prize"], group_id=_group_id)
                    logger.info(f"[Correction] ↩️ Reversed ETB {u['split_prize']} from {u.get('user_name')} (place {place})")
                except Exception as e:
                    logger.error(f"[Correction] Failed to reverse balance for {u.get('telegram_id')}: {e}")
            try:
                delete_winner(game_id, place, group_id=_group_id)
            except Exception as e:
                logger.warning(f"[Correction] delete_winner failed for place {place}: {e}")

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
                logger.warning(f"[log_transaction] Error: {_log_err}")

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
        logger.warning(f"[Correction] Could not edit original announcement, sending new message: {e}")
        await bot.send_message(chat_id=_group_id, text=announcement)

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
