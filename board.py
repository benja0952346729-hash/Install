from parser import format_number

_BOLD_DIGITS = str.maketrans("0123456789", "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵")

# ዙር ቁጥር በትልቅ keycap emoji (5️⃣) ይታያል — ለዓይን ግልጽ እንዲሆን
_KEYCAPS = {str(d): f"{d}\ufe0f\u20e3" for d in range(10)}

# ባነሩ ከላይና ከታች የሚያጌጥበት (ደማቅ 🅾 ካሬዎች)
_BANNER_DECOR = "\U0001F17E\ufe0f" * 9

try:
    from config import GROUP_ID as _DEFAULT_GROUP_ID
except Exception:
    _DEFAULT_GROUP_ID = None


def round_banner(group_id) -> str:
    """ግልጽ የዕለት + ዙር ባነር፣ ለምሳሌ «ዕለተ ቅዳሜ  ዙር = 5️⃣»። መረጃ ከሌለ ባዶ ጽሁፍ (ሰሌዳው አይሰበርም)።"""
    try:
        from database import get_round_info
        info = get_round_info(group_id if group_id is not None else _DEFAULT_GROUP_ID)
    except Exception:
        info = None
    if not info:
        return ""
    day, number = info
    number_txt = "".join(_KEYCAPS.get(c, c) for c in str(number))
    return (
        f"{_BANNER_DECOR}\n"
        f"📅 ዕለተ {day}    🔔 ዙር = {number_txt}\n"
        f"{_BANNER_DECOR}"
    )


def _pretty_list(title: str, labels: list) -> str:
    body = "\n\n".join(label.translate(_BOLD_DIGITS) for label in labels)
    return f"{title}\n\n{body}"


def build_board(settings: dict, taken: dict, paid: dict = None) -> str:
    total = settings["total_numbers"]
    per_person = settings["numbers_per_person"]
    price_full = settings["price_full"]
    price_half = settings.get("price_half")
    prize_1st = settings["prize_1st"]
    prize_2nd = settings.get("prize_2nd")
    prize_3rd = settings.get("prize_3rd")
    payment_info = settings["payment_info"]
    game_rule = settings.get("game_rule")
    symbol = settings.get("slot_symbol") or "#"
    show_all = settings.get("show_all_slots", False)

    if paid is None:
        paid = {}

    lines = []

    if game_rule:
        lines.append(game_rule)
        lines.append("")

    lines.append("🎲 ፈጣን ዕድል ጨዋታ")
    lines.append(f"💰 ዋጋ: {price_full} ብር" + (f" | ግማሽ: {price_half} ብር" if price_half else ""))
    lines.append(f"🥇 1ኛ: {prize_1st} ብር")
    if prize_2nd:
        lines.append(f"🥈 2ኛ: {prize_2nd} ብር")
    if prize_3rd:
        lines.append(f"🥉 3ኛ: {prize_3rd} ብር")
    lines.append("")

    if per_person == 1:
        for n in range(1, total + 1):
            label = format_number(n)
            entry = taken.get(n, [])
            paid_slots = paid.get(n, set())
            if not entry:
                lines.append(f"{label}{symbol}")
            else:
                display = _format_entry(entry, paid_slots)
                lines.append(f"{label}{symbol} {display}")
    else:
        n = 1
        while n <= total:
            group_start = n
            group_end = min(n + per_person - 1, total)

            label = format_number(group_start)
            entry = taken.get(group_start, [])
            paid_slots = paid.get(group_start, set())
            if not entry:
                lines.append(f"{label}{symbol}")
            else:
                display = _format_entry(entry, paid_slots)
                lines.append(f"{label}{symbol} {display}")

            for sub in range(group_start + 1, group_end + 1):
                if show_all and entry:
                    display = _format_entry(entry, paid_slots)
                    lines.append(f"{format_number(sub)}{symbol} {display}")
                else:
                    lines.append(f"{format_number(sub)}{symbol}")

            lines.append("")
            n += per_person

    lines.append("─────────────────")
    lines.append(payment_info)

    # FIX: ዕለት + ዙር ግልጽ ባነር ከሰሌዳው ታች (የአሸናፊ ሰሌዳው ባነር ከላይ እንደነበረ ነው)
    _banner = round_banner(settings.get("group_id"))
    if _banner:
        lines.append("")
        lines.append(_banner)

    return "\n".join(lines)


def _format_entry(entry: list, paid_slots: set = None) -> str:
    if paid_slots is None:
        paid_slots = set()

    if len(entry) == 1:
        name, is_half, slot, is_paid, pending_upgrade = entry[0]
        check = "✅" if slot in paid_slots else ""
        if is_half:
            if pending_upgrade:
                return f"{name}{check}?"
            return f"{name}{check}+"
        else:
            if pending_upgrade:
                if check:
                    return f"{name}{check}?"
                return f"{name}+"
            return f"{name}{check}"

    elif len(entry) == 2:
        name1, _, slot1, is_paid1, _ = entry[0]
        name2, _, slot2, is_paid2, _ = entry[1]
        check1 = "✅" if slot1 in paid_slots else ""
        check2 = "✅" if slot2 in paid_slots else ""
        return f"{name1}{check1}+{name2}{check2}"

    return ""


def get_group_start(number: int, per_person: int) -> int:
    return ((number - 1) // per_person) * per_person + 1


def build_remaining(settings: dict, taken: dict) -> str:
    """
    FIX: ቀሪ ቁጥሮች ዝርዝር ማሳያ 3 ደረጃ ይከተላል፣ threshold ራሱ የሚሰላው ሙሉ ለሙሉ
    ክፍት (full_open) ቁጥሮች ብዛት ላይ ብቻ ነው — ግማሽ ("+") ቁጥሮችን ሳይቆጥር።
    ድምር (combined) ብዛት ምንም ያህል ትልቅ ቢሆንም ግድ የለውም፦

      • full_open > 6  → ምንም ልዩ ዝርዝር አይታይም (None ይመለሳል)
      • full_open 3-6  → ዝርዝር ይታያል፣ ግን ሙሉ-ብቻ ቁጥሮች (ግማሽ አይታይም)
      • full_open ≤ 2  → ኦርጅናል/አሁኑ ባህሪ — ሙሉ እና ግማሽ ሁሉም አንድ ላይ ይታያሉ

    ይህ display-only ለውጥ ነው፤ booking/count_remaining logic አልተነካም።
    """
    total = settings["total_numbers"]
    per_person = settings["numbers_per_person"]

    full_open = []
    half_open = []

    def _classify(n):
        entry = taken.get(n, [])
        if not entry:
            full_open.append(n)
        elif len(entry) == 1 and entry[0][1] and not entry[0][4]:
            half_open.append(n)

    if per_person == 1:
        for n in range(1, total + 1):
            _classify(n)
    else:
        n = 1
        while n <= total:
            _classify(n)
            n += per_person

    if not full_open and not half_open:
        return None

    full_count = len(full_open)

    if full_count > 6:
        return None

    lines = []

    if full_count <= 2:
        combined = sorted(set(full_open) | set(half_open))
        for num in combined:
            label = format_number(num)
            lines.append(f"{label}+" if num in half_open else label)
    else:
        for num in sorted(full_open):
            lines.append(format_number(num))

    return _pretty_list("ቀሪ", lines)


def count_remaining(settings: dict, taken: dict) -> int:
    total = settings["total_numbers"]
    per_person = settings["numbers_per_person"]
    count = 0

    if per_person == 1:
        for n in range(1, total + 1):
            entry = taken.get(n, [])
            if not entry:
                count += 1
            elif len(entry) == 1 and entry[0][1] and not entry[0][4]:
                count += 1
    else:
        n = 1
        while n <= total:
            entry = taken.get(n, [])
            if not entry:
                count += 1
            elif len(entry) == 1 and entry[0][1] and not entry[0][4]:
                count += 1
            n += per_person

    return count


def build_warning(countdown_text: str = None) -> str:
    if countdown_text is None:
        middle_line = "║      💥 ጊዜ እያለቀ ነው! 💥      ║"
        bar_line    = "║  🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥  ║"
    else:
        padded = countdown_text.center(28)
        middle_line = f"║{padded}║"
        bar_line    = "║  🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥  ║"

    return (
        "╔══════════════════════════════╗\n"
        "║                              ║\n"
        "║  🚨🚨🚨🚨🚨🚨🚨🚨🚨🚨🚨🚨  ║\n"
        "║                              ║\n"
        "║   ⚠️⚠️  ያልከፈላችሁ  ⚠️⚠️    ║\n"
        "║      💰  አሁን  ክፈሉ!  💰     ║\n"
        "║                              ║\n"
        f"{middle_line}\n"
        "║                              ║\n"
        f"{bar_line}\n"
        "║                              ║\n"
        "║  🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥  ║\n"
        "║                              ║\n"
        "╚══════════════════════════════╝"
    )


def build_nekay(unpaid: list) -> str:
    lines = []
    for number, is_half in unpaid:
        label = format_number(number)
        lines.append(f"{label}+" if is_half else label)
    return _pretty_list("ነቃይ", lines)
