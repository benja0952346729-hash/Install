"""
conversation.py — ቁጥር ከያዘ በኋላ ተከትሎ የሚመጣ ስም (AI የለበትም)

"11" → (30 ሰከንድ ውስጥ) "አለሙ"  ⇒  11 ላይ ያለው ስም "አለሙ" ይሆናል።

በተጨማሪ፦ ሰውየው የራሱን ቁጥር ከስም ጋር ከላከ ("11 አየለ"፣ "21 11 አየለ") ጊዜ ገደብ
ሳይኖር በዛ ቁጥሮች ላይ ያለው ስም ይቀየራል። ሁሉም የራሱ ከሆኑ መልእክቱ እዚህ ያበቃል፤
የተወሰኑት ብቻ የራሱ ከሆኑ (ለምሳሌ 11 የራሱ፣ 21 ነጻ) የራሱ የሆኑት ስም ይቀየራል፣
ከዚያ መልእክቱ እንደተለመደው booking ሆኖ ይቀጥላል (21 በዛው ስም ይያዛል)።
"""
import re
import json
import time
import asyncio
import logging

from database import get_conn
from responder import _is_explicit_payment_claim, _claim_evidence, detect_intent
from parser import parse_numbers, _canonical_form, _fuzzy_ratio
from board import get_group_start

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 30
MAX_WORDS = 2
MAX_LETTERS_AMHARIC = 10
MAX_LETTERS_ENGLISH = 17

# ================================================================
# ✏️ ቃላት የምትጨምረው እዚህ ነው
# ================================================================

# ትዕዛዝ ቃላት — ቃሉ ብቻ ይወጣል፣ ስሙ ይቀራል ("Abebe ብለህ ያዝ" → Abebe)
STRIP_WORDS = """
ያዝ ያዚ ያዝልኝ ያዛት ያዛቸው ያዙ ያዙልኝ ፃፍ ፃፍልኝ ፃፉ መዝግብ መዝግብልኝ መዝግቡ
በል በይ በለው በላቸው ብለህ በለህ ብለሽ ብለው ብለ ቢል ብልህ አርግ አርገው አድርግ አድርገው ይሁን
yaz yazi yazu yazligni yazlign yazilign yazuligni yazat yazachew bel belaw ble bleh blesh blew bil blih say
arg arig arigew adrg adrig adrigew yihun
"""

# እነዚህ ካሉ መልእክቱ ሙሉ በሙሉ ስም አይደለም
BLOCK_WORDS = """
ልክያለው ልኬያለው ልኪያለው ላክያለው ልኬአለሁ ልኬለሁ ልኬልሃለው ልኬዋለሁ ልኬያለሁ ልክያለሁ ላኩ ላኩት ላከው
ገብቷል ደርሷል ተልኳል አስገብቻለሁ አስገባሁ ከፍያለው ከፍያለሁ
lkiyalew lkyalew lkeyalew lkalew keflew gebtual derso sent send done paid
ሰላም እሺ እሽ አዎ አይ አይደለም አመሰግናለሁ እናመሰግናለን ደህና ቤተሰብ ወዳጄ ወንድሜ
selam hi hello eshi ishi ok okay yes no thanks thank
አለ የለም ወይ ነው ነበር ማን ምን ስንት ለምን እንዴት የት ቁጥር ተያዘ ክፍት
ሰርዝ አጥፋ አውጣ ቀይር ግማሽ ሙሉ በግማሽ በሙሉ
ቶሎ ፍጠን ይፍጠን ጠብቅ ቆይ ቀሪ ነቃይ ብር አካውንት ውጤት
half full gmash begmash mulu bemulu qeri kifet
"""

# ================================================================

_SAME_SOUND = str.maketrans("ሐሑሒሓሔሕሖኀኁኂኃኄኅኆሠሡሢሣሤሥሦዐዑዒዓዔዕዖጸጹጺጻጼጽጾ",
                            "ሀሁሂሃሄህሆሀሁሂሃሄህሆሰሱሲሳሴስሶአኡኢኣኤእኦፀፁፂፃፄፅፆ")


def _norm(word: str) -> str:
    return word.lower().translate(_SAME_SOUND)


_STRIP = {_norm(w) for w in STRIP_WORDS.split()}
_BLOCK = {_norm(w) for w in BLOCK_WORDS.split()}

# ── fuzzy ማመሳሰል (የፊደል አጻጻፍ ስህተት፦ "likialew" ≈ "ልክያለው") ─────────────────────
# ጥንቃቄ፦ አጫጭር ቃላት ላይ fuzzy ቢሆን እውነተኛ ስሞች ይታገዳሉ (ለምሳሌ "አየለ" ≈ "የለም")፣
# ስለዚህ fuzzy የሚሰራው በረጅም BLOCK ቃላት (≥7 ፊደል በ latin ቅርጽ) ላይ ብቻ ነው።
# አጫጭር ቃላት (ሰላም፣ አለ፣ ok…) ትክክለኛ ተመሳሳይነት ብቻ ይፈለግባቸዋል።
_FUZZY_MIN_BLOCK_LEN = 7
_FUZZY_MIN_WORD_LEN = 6
_FUZZY_THRESHOLD = 0.76


def _canon(word: str) -> str:
    return _canonical_form(_norm(word))


_BLOCK_FUZZY = sorted({c for c in (_canon(w) for w in BLOCK_WORDS.split())
                       if len(c) >= _FUZZY_MIN_BLOCK_LEN})


def _is_block_word(word: str) -> bool:
    """ከ BLOCK ቃል ጋር ትክክል ወይም (ረጅም ቃል ከሆነ) በግምት ተመሳሳይ ነው?"""
    if _norm(word) in _BLOCK:
        return True
    c = _canon(word)
    if len(c) < _FUZZY_MIN_WORD_LEN:
        return False
    for b in _BLOCK_FUZZY:
        if abs(len(c) - len(b)) <= 1 and _fuzzy_ratio(c, b) / 100 >= _FUZZY_THRESHOLD:
            return True
    return False

# (group_id, user_id) -> (game_id, መልእክቱ የተላከበት ሰዓት, [(ቁጥር, slot)])
_last_booking: dict = {}

# ለ😱 back የቀድሞ ስሞች በdatabase ይቀመጣሉ (restart ቢሆንም አይጠፉም)
_UNDO_KEEP_SECONDS = 7 * 24 * 3600


def _ensure_table(cur):
    cur.execute(
        "CREATE TABLE IF NOT EXISTS conversation_renames ("
        "group_id BIGINT NOT NULL, message_id BIGINT NOT NULL, "
        "game_id BIGINT NOT NULL, new_name TEXT NOT NULL, "
        "old_rows TEXT NOT NULL, created_at BIGINT NOT NULL, "
        "PRIMARY KEY (group_id, message_id))")


def extract_name(text: str):
    """ትክክለኛ ስም ከሆነ ስሙን፣ ካልሆነ None ይመልሳል።"""
    text = (text or "").strip()
    if not text or re.search(r"\d|\?|፧|http|✅", text):
        return None
    if _is_explicit_payment_claim(text) or _claim_evidence(text):
        return None

    words = re.sub(r"[^\w\s]|_|[፠-፨]", " ", text).split()
    if any(_is_block_word(w) for w in words):
        return None

    words = [w for w in words if _norm(w) not in _STRIP]
    if not words or len(words) > MAX_WORDS:
        return None

    name = " ".join(words)
    letters = sum(ch.isalpha() for ch in name)
    is_amharic = any("\u1200" <= ch <= "\u137f" for ch in name)
    limit = MAX_LETTERS_AMHARIC if is_amharic else MAX_LETTERS_ENGLISH
    if letters < 2 or letters > limit:
        return None

    # responder በእርግጠኝነት የሚያውቀው ጥያቄ ከሆነ ስም አይደለም
    _, score = detect_intent(text)
    if score >= 1.0:
        return None
    return name


def note_booking(msg, group_id, user_id, game_id, items):
    """ቁጥር ያለበት መልእክት ሲመዘገብ የመጨረሻውን booking ይይዛል።"""
    if not re.search(r"\d", getattr(msg, "text", "") or ""):
        return  # ለምሳሌ "አዎ" የሚል መልስ — ሰዓቱን አይቀይርም
    key = (group_id, user_id)
    if items:
        _last_booking[key] = (game_id, msg.date, list(items))
    else:
        _last_booking.pop(key, None)


def _rename(group_id, message_id, game_id, user_id, name, items) -> list:
    """ስሙን ይቀይራል፤ የቀድሞ ስሞችን በዛው transaction ያስቀምጣል።"""
    conn = get_conn()
    try:
        cur = conn.cursor()
        old = []
        for number, slot in items:
            where = "WHERE game_id=%s AND user_id=%s AND number=%s"
            args = [game_id, user_id, number]
            if slot is not None:
                where += " AND slot=%s"
                args.append(slot)
            cur.execute("SELECT slot, user_name FROM registrations " + where, args)
            for row_slot, old_name in cur.fetchall():
                cur.execute(
                    "UPDATE registrations SET user_name=%s "
                    "WHERE game_id=%s AND user_id=%s AND number=%s AND slot=%s",
                    (name, game_id, user_id, number, row_slot))
                old.append((number, row_slot, old_name))
        if old:
            _ensure_table(cur)
            now = int(time.time())
            cur.execute("DELETE FROM conversation_renames WHERE created_at < %s",
                        (now - _UNDO_KEEP_SECONDS,))
            cur.execute(
                "INSERT INTO conversation_renames "
                "(group_id, message_id, game_id, new_name, old_rows, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (group_id, message_id) DO NOTHING",
                (group_id, message_id, game_id, name, json.dumps(old), now))
        conn.commit()
        cur.close()
        return old
    finally:
        conn.close()


def _restore(group_id, message_id):
    conn = get_conn()
    try:
        cur = conn.cursor()
        _ensure_table(cur)
        cur.execute(
            "SELECT game_id, new_name, old_rows FROM conversation_renames "
            "WHERE group_id=%s AND message_id=%s", (group_id, message_id))
        record = cur.fetchone()
        if not record:
            conn.commit()
            return None
        game_id, new_name, old_rows = record
        changed = 0
        for number, slot, old_name in json.loads(old_rows):
            # ስሙ ከዛ በኋላ ተቀይሮ ከሆነ አይነካም
            cur.execute(
                "UPDATE registrations SET user_name=%s "
                "WHERE game_id=%s AND number=%s AND slot=%s AND user_name=%s",
                (old_name, game_id, number, slot, new_name))
            changed += cur.rowcount
        cur.execute(
            "DELETE FROM conversation_renames WHERE group_id=%s AND message_id=%s",
            (group_id, message_id))
        conn.commit()
        cur.close()
        return changed
    finally:
        conn.close()


async def undo_rename(group_id, message_id):
    """😱: None = ይህ የስም መልእክት አይደለም፤ አለበለዚያ የተመለሱ ቁጥሮች ብዛት።"""
    try:
        return await asyncio.to_thread(_restore, group_id, message_id)
    except Exception as e:
        logger.warning(f"[conversation] undo error: {e}")
        return None


def _own_rename_request(text):
    """"11 አየለ" / "21 11 አየለ" → (ስም, [ቁጥሮች])፤ ሌላ ከሆነ None።

    ወግ አጥባቂ ነው፦ ግልጽ booking + አንድ ተመሳሳይ ስም + ግማሽ ምልክት የሌለው ብቻ።
    """
    text = (text or "").strip()
    if not text or not re.search(r"\d", text):
        return None
    if text.startswith("#"):          # admin ትዕዛዞች ("#/ 01 21"፣ "#name ...")
        return None
    if re.search(r"\?|፧|http|✅", text):
        return None
    if _is_explicit_payment_claim(text) or _claim_evidence(text):
        return None
    try:
        parsed = parse_numbers(text)
    except Exception as e:
        logger.warning(f"[conversation] parse error: {e}")
        return None
    if not parsed or not parsed.get("is_clear_pattern") or parsed.get("ambiguous"):
        return None
    entries = parsed.get("numbers") or []
    if not entries:
        return None
    if any(is_half for _, is_half, _ in entries):
        return None                    # "11+ አየለ" የግማሽ ጥያቄ ነው — እንደ booking ይቀጥል
    names = {nm for _, _, nm in entries}
    if len(names) != 1:
        return None
    raw_name = next(iter(names))
    if not raw_name:
        return None
    name = extract_name(raw_name)      # BLOCK/ርዝመት/intent ፍተሻዎች ለስሙ
    if not name:
        return None
    numbers = []
    for n, _, _ in entries:
        if n not in numbers:
            numbers.append(n)
    return name, numbers


def _owned_items(game_id, user_id, numbers):
    """(የራሱ የሆኑ [(ቁጥር, None)], ሁሉም የራሱ ናቸው?) ይመልሳል።"""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT numbers_per_person FROM game_settings WHERE id=%s", (game_id,))
        row = cur.fetchone()
        per_person = int(row[0] or 1) if row else 1
        items = []
        all_own = True
        for n in numbers:
            actual = get_group_start(n, per_person) if per_person > 1 else n
            cur.execute(
                "SELECT 1 FROM registrations WHERE game_id=%s AND user_id=%s "
                "AND number=%s AND COALESCE(is_nekay, FALSE)=FALSE LIMIT 1",
                (game_id, user_id, actual))
            if cur.fetchone():
                if (actual, None) not in items:
                    items.append((actual, None))
            else:
                all_own = False
        cur.close()
        return items, all_own
    finally:
        conn.close()


async def _try_rename_own(msg, group_id, user_id, game_id) -> bool:
    """የራስ ቁጥር + ስም ("11 አየለ") → ጊዜ ገደብ ሳይኖር ስሙን ይቀይራል።

    True  = ሁሉም ቁጥሮች የራሱ ነበሩ፣ ስም ተቀይሯል፣ መልእክቱ እዚህ ያበቃል።
    False = ምንም አልተቀየረም፣ ወይም የራሱ የሆኑት ብቻ ተቀይረው ቀሪው ቁጥር
            (ለምሳሌ ነጻ 21) እንደ booking እንዲቀጥል ተለቋል።
    """
    request = _own_rename_request(getattr(msg, "text", None))
    if not request:
        return False
    name, numbers = request
    try:
        items, all_own = await asyncio.to_thread(_owned_items, game_id, user_id, numbers)
        if not items:
            return False
        old = await asyncio.to_thread(
            _rename, group_id, msg.message_id, game_id, user_id, name, items)
    except Exception as e:
        logger.warning(f"[conversation] own-rename error: {e}")
        return False
    if not old:
        return False
    if not all_own:
        return False   # የራሱ የሆኑት ተቀይረዋል፤ ቀሪው booking ይቀጥል
    # ከዚህ በኋላ በ30 ሰከንድ ውስጥ ስም ብቻ ቢመጣ እንደ ማስተካከያ ይሰራል
    _last_booking[(group_id, user_id)] = (game_id, msg.date, list(items))
    return True


async def try_rename(msg, group_id, user_id, game_id) -> bool:
    """True ከሆነ መልእክቱ ስም ነበር እና ተመዝግቧል።"""
    if await _try_rename_own(msg, group_id, user_id, game_id):
        return True
    last = _last_booking.get((group_id, user_id))
    if not last:
        return False
    booked_game, booked_at, items = last
    if booked_game != game_id or (msg.date - booked_at).total_seconds() > WINDOW_SECONDS:
        _last_booking.pop((group_id, user_id), None)
        return False

    name = extract_name(msg.text)
    if not name:
        return False
    try:
        old = await asyncio.to_thread(
            _rename, group_id, msg.message_id, game_id, user_id, name, items)
    except Exception as e:
        logger.warning(f"[conversation] rename error: {e}")
        return False
    if not old:
        return False
    return True
