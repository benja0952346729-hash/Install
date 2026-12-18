"""
conversation.py — ቁጥር ከያዘ በኋላ ተከትሎ የሚመጣ ስም (AI የለበትም)

"11" → (30 ሰከንድ ውስጥ) "አለሙ"  ⇒  11 ላይ ያለው ስም "አለሙ" ይሆናል።

በተጨማሪ፦ ሰውየው የራሱን ቁጥር ከስም ጋር ከላከ ("11 አየለ"፣ "21 11 አየለ") ቁጥሩ ከተያዘ
በ30 ሰከንድ ውስጥ ከሆነ በዛ ቁጥሮች ላይ ያለው ስም ይቀየራል። ሰዓቱ የሚለካው በ Telegram የመልእክት
ሰዓት (msg.date) ነው፦ ቁጥሩን ከያዘው መልእክት እስከ ስሙ መልእክት ድረስ (bot ቢዘገይም አይነካም)።
ሁሉም ቁጥሮች የራሱ እና ትኩስ (≤30 ሰከንድ) ከሆኑ መልእክቱ እዚህ ያበቃል፤ የተወሰኑት ብቻ
ከሆኑ (ለምሳሌ 11 የራሱ፣ 21 ነጻ) የራሱ እና ትኩስ የሆኑት ስም ይቀየራል፣ ከዚያ መልእክቱ
እንደተለመደው booking ሆኖ ይቀጥላል (21 በዛው ስም ይያዛል)። ከ30 ሰከንድ በኋላ ምንም አይቀየርም።
"""
import re
import json
import random
import time
import asyncio
import logging

from database import get_conn
from responder import _is_explicit_payment_claim, _claim_evidence, detect_intent
from parser import parse_numbers, _canonical_form, _fuzzy_ratio
import parser as _parser_mod
import responder as _responder_mod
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
ስም ስሜ ስሙ ስሙን ስሜን
sm sime simu
አርም አርምልኝ ይስተካከል
arm armlgn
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
እባክህ እባክሽ እባካችሁ እባክዎ ይቅርታ ደግሞ አሁን ዛሬ ነገ ትናንት ጠዋት ማታ ከሰዓት ምሽት ሰዓት ደቂቃ
በጣም ሌላ ሌሎች ቀጣይ መጨረሻ መጀመሪያ የኔ የእኔ ያንተ ይሄ ይህ እኔ አንተ ያለ
ቁጥሩ ቁጥሮች ቦታ ጨዋታ ሎተሪ ዕጣ ሂሳብ ስክሪንሸት ፎቶ ባንክ ቴሌብር ተቀበል ክፈል
ከፈልኩ ከፍዬያለሁ ላክኩ ላክሁ ልኬ ላኩልኝ አስገባ ገባ ገባልኝ ደርሶኛል አልደረሰም አልገባም አልተላከም አይታይም አልታየም አይሰራም
ስህተት ተሳስቻለሁ ልክ ትክክል እርማት አስተካክል ቀይሩልኝ ቀይሩ ሰርዙ ሰርዝልኝ ተው ይቅር ተወው
ነጻ ነፃ አለኝ ይቻላል አይቻልም ተይዟል ተይዞ ተይዛል ይኖራል
እንደምን እንኳን ጤናይስጥልኝ ደህናነህ ደህናናችሁ ሰላምነው አዎን አዎአ ምንድነው ማነው የማነው ስንቱ አሜን
please pls plz thx tnx tnxx tenx thanx thankyou kk ya yeah yea nope hey hola ayzo
gebal gebaw yelem betam bezu tinish ketay mechereshaw yene yante
bank birr account screenshot photo ticket number numbers mine cancel delete remove change edit fix
wrong mistake sorry available free taken left lottery game when who what how
amesegnalu amesginalew wow lol haha good nice great fine sure maybe welcome right correct really
bro brother sis sister
ነቀለው ሰረዘው ሸጥኩት ተሸጠ ብሬ አለን
nekelew neqelew serezew shetu bire keri dun alen
ንቀለው ንቀልልኝ ንቀል ነቅለው ነቅለህ ነቅለሽ ነቅል ነቀልከው ነቀልኩት ነቅሎ ይነቀል ይነቀልልኝ ተነቅሏል ነቃይ
ሰርዘው ሰርዘህ ሰርዘሽ ሰርዙ ሰርዙልኝ ሰርዝልኝ ሰርዞ ሰረዝኩት ይሰረዝ ይሰረዝልኝ ተሰርዟል መተው ተውት ተወኝ
ተውልኝ ተወልኝ ትተው ትተህ ትተሽ ይተው ይተውልኝ ተትቷል ተይው ተይ ተዪው ተይልኝ ተዪልኝ ተይልኝና
ተይዋት ሽጠው ሽጥ ሽጥልኝ ሽጠህ ሽጠሽ ሽጡ ሽጡልኝ ሸጠው ሸጥ ሸጥልኝ ሸጠህ ሸጡ ይሸጥ
ይሸጥልኝ መሸጥ ተሸጧል አቃተኝ አቃተን አቃተው አቅቶኛል አቅቶናል አቅቶታል አቅቶት አቃተህ አልቻልኩም አልተቻለም ቀሪ
ቀሪዎች ቀሪውን ላክ ላክልኝ ላክሉኝ ብር አለው ጋብዘኝ ጋብዙኝ ጋብዘን ጋብዝልኝ ጋብዘው ጋብዘኝና ጋብዞኝ
ጋብዙን ይጋበዝ መጋበዝ ግብዣ
don doen dne donn donee neklew nkelew nekalew nekilew nekeklew nekayi neqay serzew serzu
serzlgn serzligni serzewu tewu tewew tewlgn tewligni metew teweh tetew teyu teyew teyiw teyi
teyilgn teyligni shetew shitew shtew shetlgn shetligni meshet yeshet teshetual akategn akategni akateny akatenyi
akatewal akitoal alchalkum alchalku qeri qerewoch qeriwn lak laklgn lakulgn lakligni bir alegn aleny
gabzegn gabzign gabzegni gabizegn gabizeny gabzen gabzew gabzulgn gebza gebzegn
"""

# ================================================================

_SAME_SOUND = str.maketrans("ሐሑሒሓሔሕሖኀኁኂኃኄኅኆሠሡሢሣሤሥሦዐዑዒዓዔዕዖጸጹጺጻጼጽጾዉ",
                            "ሀሁሂሃሄህሆሀሁሂሃሄህሆሰሱሲሳሴስሶአኡኢኣኤእኦፀፁፂፃፄፅፆው")


def _norm(word: str) -> str:
    return word.lower().translate(_SAME_SOUND)


_STRIP = {_norm(w) for w in STRIP_WORDS.split()}
_BLOCK = {_norm(w) for w in BLOCK_WORDS.split()}

# ── ከ parser.py እና responder.py በራስ-ሰር የሚወሰዱ ቃላት ─────────────────────────────────
# እዚያ ያሉ "ስም ያልሆኑ" ቃላት (NON_NAME_WORDS፣ QUESTION_WORDS፣ NOT_BOOKING_PHRASES፣
# INTENT_EXAMPLES ሐረጎች፣ የ change/cancel ቃላት…) ሁሉ እዚህም እንዳይመዘገቡ ይታገዳሉ፤ ስለዚህ
# በእነዚያ ፋይሎች ቃል ሲጨመር እዚህ በራሱ ይደርሳል። (ፋይሉ ሲጫን አንድ ጊዜ ይሰላል።)
#   • ስም ማስተካከያ ግስ (ያዝ፣ መዝግብ፣ አርግ…) ከሆነ → ይወጣል (STRIP)፣ ስሙ ይቀራል
#   • ሌላው ሁሉ → ይታገዳል (BLOCK)
# AUTO_EXCLUDE = እዚያ ምሳሌ ሆነው የገቡ ወይም እውነተኛ ስም የሆኑ — በጭራሽ አይታገዱም።
AUTO_EXCLUDE = """
አበበ ቢንያም ደረሰ ገና Gena Berhan Zemen
"""
_AUTO_STRIP_EXTRA = """
መዝግባት አርግልኝ አስቀምጥልኝ ጻፍልኝ ፃፍልኝ book register
adrgew argew mezgib mezgibligni tsaf tsafligni yazlg yazlgni yibelachew yibelat areg aregew
"""
_AUTO_HELPER_NOUNS = {"ወንድሜ", "wendme", "ቤተሰብ", "beteseb", "ወዳጄ", "wodaje"}
# ሁለቱ ፋይሎች ውስጥ በ inline list የተጻፉ (ከላይ ባሉት ስሞች የማይደርሱ) ቃላት
_AUTO_BLOCK_EXTRA = """
Abyssinia Amhara Awash BOA Bunna CBE Coopbank Dashen Nib Oromia Tele Telebirr United Wegagen
akaunt akawnt akount alderesegnim alfelegim algeba alteYaze alteyaz altsaf alyaz atlikm awash awta
booking cbe claim complaint derash fetsen gar kesint keyir likenal lkanal lkenal my nigid not
owner ownership players price qere query received registered removed request result sew shilmat
shortfall sold specific telebirr telebr type unknown wagaw wetset why won yahil yeteYaze yiftsen
yitaaremi yitaram yitarem ytaaremi ytaram ytarem ytarm ytarrem
ሊወጣ ልከናል ልኬናል ልክናል ሳልይዝ ሸጠ ቀረው ትላንትና ነቀል አስገብቻለሀ ይታረሚ ይታረም ይታራሚ ይታራም ይታርም ይችላል ገብቶአል ገብቶዋል
"""


def _auto_tokens(items, minlen=2):
    out = set()
    for it in items or []:
        for t in re.split(r"[\s,።፣፤፥፦፧?!.:;()\[\]{}\"'/\\|+*=<>_-]+", str(it)):
            if len(t) >= minlen and not re.search(r"[\d\\^$]", t):
                out.add(_norm(t))
    return out


def _collect_auto_words():
    P, R = _parser_mod, _responder_mod
    g = lambda mod, name: getattr(mod, name, None) or ()
    block = set()
    for name in ("NON_NAME_WORDS", "NOT_NAME_FIRST", "NEBER_WORDS", "QUERY_WORDS_SET", "QUESTION_WORDS",
                 "NOT_BOOKING_EXACT_ONLY", "NOT_BOOKING_PHRASES", "GLOBAL_HALF_WORDS", "GLOBAL_FULL_WORDS",
                 "HALF_WORDS", "FULL_WORDS"):
        block |= _auto_tokens(g(P, name), 1)
    helper = {_norm(w) for w in g(P, "BOOKING_HELPER_WORDS")}
    block |= helper
    for name in ("CHANGE_CANCEL_WORDS_LAT", "CHANGE_CONFIRM_WORDS_LAT", "CHANGE_WEDE_WORDS_LAT"):
        block |= _auto_tokens(g(R, name), 1)
    for phrases in (getattr(R, "INTENT_EXAMPLES", None) or {}).values():
        block |= _auto_tokens(phrases, 2)
    block |= _auto_tokens(_AUTO_BLOCK_EXTRA.split(), 2)
    strip = (helper - {_norm(w) for w in _AUTO_HELPER_NOUNS}) | _auto_tokens(_AUTO_STRIP_EXTRA.split(), 2)
    strip |= _auto_tokens((getattr(R, "INTENT_EXAMPLES", None) or {}).get("booking", []), 2) & strip
    exclude = _auto_tokens(AUTO_EXCLUDE.split(), 1)
    return (block - strip - exclude), (strip - exclude)


_AUTO_BLOCK, _AUTO_STRIP = _collect_auto_words()
_STRIP |= _AUTO_STRIP
_BLOCK |= (_AUTO_BLOCK - _STRIP)

# ── fuzzy ማመሳሰል (የፊደል አጻጻፍ ስህተት፦ "likialew" ≈ "ልክያለው") ─────────────────────
# ጥንቃቄ፦ አጫጭር ቃላት ላይ fuzzy ቢሆን እውነተኛ ስሞች ይታገዳሉ (ለምሳሌ "አየለ" ≈ "የለም")፣
# ስለዚህ fuzzy የሚሰራው በረጅም BLOCK ቃላት (≥7 ፊደል በ latin ቅርጽ) ላይ ብቻ ነው።
# አጫጭር ቃላት (ሰላም፣ አለ፣ ok…) ትክክለኛ ተመሳሳይነት ብቻ ይፈለግባቸዋል።
_FUZZY_MIN_BLOCK_LEN = 7
_FUZZY_MIN_WORD_LEN = 6
_FUZZY_THRESHOLD = 0.76


def _canon(word: str) -> str:
    return _canonical_form(_norm(word))


# ── አጫጭር "ትዕዛዝ" ቃላት ጥብቅ fuzzy ───────────────────────────────────────────────
# ሁሉንም አጫጭር ቃላት fuzzy ማድረግ እውነተኛ ስሞችን ያግዳል (ሰላሙ≈ሰላም፣ መዝገቡ≈መዝግብ…)።
# ስለዚህ እውነተኛ ስም ሊሆኑ የማይችሉ ትዕዛዝ ቃላት ብቻ በዚህ ዝርዝር ይገባሉ፣ እና ህጉ ጥብቅ ነው፦
#   (ሀ) የመጀመሪያና የመጨረሻ ፊደል አንድ ሆኖ፣ ርዝመት ልዩነት ≤1፣ ተመሳሳይነት ≥75%፤ ወይም
#   (ለ) አናባቢ ሲወጣ (consonant skeleton) እኩል ሆኖ፣ መጀመሪያና መጨረሻ ፊደል አንድ ሲሆን
#       ("yiker"≈"ይቅር"፣ "mezgib"≈"መዝግብ")።
# ቃል ወደ ዝርዝሩ ሲጨመር በእውነተኛ ስሞች ዝርዝር መፈተሽ አለበት።
FUZZY_SHORT_BLOCK = """
ለምን ይፍጠን ፍጠን ይቅር ቀይር ተው ተወው ሰርዝ አጥፋ አውጣ ጠብቅ ቆይ ይታረም ሽጥ ላክ ንቀል ነቅል አለኝ ሽጠው ሰርዘው ንቀለው ተይው ተውልኝ
"""
FUZZY_SHORT_STRIP = """
መዝግብ መዝግብልኝ አርም ያዝ ያዝልኝ አድርግ አድርገው በል ብለህ ይሁን
"""
_SHORT_RATIO = 0.75


def _skeleton(c: str) -> str:
    sk = c[0] + re.sub(r"[aeiou]", "", c[1:])
    return re.sub(r"(.)\1+", r"\1", sk)


def _short_match(c: str, b: str) -> bool:
    if c == b:
        return True
    if len(c) < 3 or c[0] != b[0] or c[-1] != b[-1]:
        return False
    if abs(len(c) - len(b)) <= 1 and _fuzzy_ratio(c, b) / 100 >= _SHORT_RATIO:
        return True
    sb = _skeleton(b)
    return len(sb) >= 3 and _skeleton(c) == sb


# fuzzy የሚሰራው በእጅ በተመረጡ BLOCK_WORDS ላይ ብቻ ነው፤ ከ parser/responder የመጡት (_AUTO_*) ትክክለኛ ተመሳሳይነት ብቻ ይጠይቃሉ
_BLOCK_FUZZY = sorted({c for c in (_canon(w) for w in BLOCK_WORDS.split())
                       if len(c) >= _FUZZY_MIN_BLOCK_LEN})
# ── የተጠበቁ እውነተኛ ስሞች ─────────────────────────────────────────────────────────
# እነዚህ ስሞች ከ BLOCK ቃል ጋር በፊደል ቢመሳሰሉ (fuzzy) አይታገዱም። ለምሳሌ "ነቀለው" ይታገዳል
# ግን "በቀለ/Bekele" ይቀበላል። ጥንቃቄ፦ ትክክለኛ (exact) BLOCK ቃል ከሆነ ግን ይታገዳል።
# አዲስ ስም ከተገኘ እዚህ ይጨመራል።
PROTECTED_NAMES = """
በቀለ Bekele በቀለች Bekelech ሰረቀ Sereke እሸቱ Eshetu ሽታዬ Shetaye Shetie
አበበ አለሙ አየለ በቀለ ተስፉ ከበደ ቢንያም ሄኖክ ዮናስ ሳምሶን ሰላማዊት ማርታ
ብርሃኑ ገብሬ ገብረ ሀብቴ ፍቅሩ ዳዊት ሰለሞን ኤልያስ ዮሴፍ ታደሰ ፍሰሃ መሳይ
ሚካኤል ገመቹ ቃልኪዳን አሸናፊ ቶሎሳ ተክሌ ሙሉጌታ ሙሉነህ ሙሉቀን ግርማ ገዛኸኝ ደሳለኝ
ደረሰ ደርሰ ሰላሙ ቤተልሔም ሊዲያ ሕይወት ትዕግስት መቅደስ ሰናይት ብሩክ ናትናኤል ኤፍሬም
ዘሪሁን ምስጋናው ቴዎድሮስ አብርሃም ኢዮብ ዮሐንስ ተመስገን ደስታ ፀሐይ ሃና ሩት ሳራ
ወንድወሰን ገብረማርያም ሀይለስላሴ አሰለፈች ወርቅነህ ታምራት ቴዲ ሲሳይ አስቻለው አስራት አለማየሁ አብይ
ወርቁ ጌታቸው ጌታሁን መስፍን ሳሙኤል ዮዲት ትርሲት ህሊና ሄለን ፍቅርተ ሰብለ ኤደን
ቤዛዊት ሜሮን ራሄል ሶስና ዘላለም ደመቀ ደጀኔ ዲባባ ቆንጂት ብርሃኔ ብርቱካን አዲስ
አማረ አማን አሰፋ አስናቀ አብዱ አብዲ ሀብታሙ ሃብቱ ሃይሉ ለገሰ ሊሊ መኮንን
መላኩ መሰረት መንግስቱ ሞገስ ምህረት አምሳል አርዓያ ተዋበች ተሾመ ተፈሪ ቶማስ ይታገሱ
ይርጋ ይልማ ይሁኔ ይስሃቅ ይድነቃቸው ዮናታን ዮሃንስ ልዑል ልደት ለማ ለሜሳ ምንያህል
ምንተስኖት መዝገቡ መዝሙር መዘምር ቀነኒሳ ቀለብ ቀሲስ በላይ በላቸው በለጠ በሪሁን በየነ
ተሰማ ተወልደ ተውፊቅ ታሪኩ ታዬ ታደለ ሀይማኖት ሄርሜላ ቆይሳ ጠብቀው ጠባቂ ፍጥነት
ፍጠነው ቀይሳ ቀያ ተወልድ ሰርጸ ሰርግ አውጤ አጥናፉ አጥላው ያዕቆብ ያሬድ ያሲን
ያዝዳኒ Abebe Alemu Ayele Bekele Tesfu Tesfaye Kebede Biniyam Henok Yonas Samson
Selamawit Martha Birhanu Gebre Dawit Solomon Elias Yosef Tadesse Messay Michael Girma
Desta Derese Dereje Lemma Kalkidan Ashenafi Tolosa Tekle Mulugeta Mulatu Hailu Kidus
Kirubel Lidya Hana Ruth Sara Selamu Yared Fikru Fikadu Tamirat Temesgen Wondimu
Wendwosen Girum Abel Amanuel Nahom Eyob Eden Bezawit Meron Rahel Mekdes Sosina
Tigist Zelalem Zerihun Lakachew Delelegn Kefale Betelhem Beteselam Mesganaw Hailesilase Gebremariam Sisay
Yohannes Astrat Alemayehu Abiy Worku Getachew Getahun Mesfin Samuel Yodit Hilina Helen
Fikirte Seble Demeke Dessalegn Dejene Birtukan Addis Amare Aman Assefa Asnake Habtamu
Haile Legesse Lily Mekonnen Melaku Meseret Mengistu Moges Mihret Yeshi Eshetu Ermias
Esayas Etsegenet Tsegaye Tsion Tinsae Tizita Tadele Tamene Tsehay Kassahun Kassa Kidist
Kenean Kibrom Kiya Nebiyu Nigist Nardos Natnael Netsanet Roman Rediet Saron Samrawit
Senait Simret Surafel Tihitina Wegene Winta Wubet Yabsira Yafet Yididiya Yisak Yishak
Yonatan Zekarias Zenebe Zewdu Yilma Yirga Yimer Yitbarek Yihune Tewodros Tewelde Tewfik
Taye Tariku Mezmur Mezgebu Meles Melese Lemlem Lemessa Leul Lidet Arega Tilahun
Tesema Tesfahun Kaleab Kalab Atnafu Tefera Tena Tesfa Teka Temam Yitayew Yitayal
Leyu Legese Mere Menen Tewabe Biruk Biru Birhan Berhane Gabriel Gabisa Lakew
Tewabech Yeshiwas Yeshitila Meshesha Mesheshe Shetie Shiferaw Shewit Sergio Serkalem Akalu Akale
Akilu Alemitu ጋብርኤል ጋቢሳ ብሩ ቢሩ ላቀው ላካቸው ሌሊሳ ቀሪሳ ቀሪማ ኬሪ
ተይባ ተይቤ ተዋቸው ተዋህዶ የሽ የሺ የሺዋስ ሽታዬ ሽፈራው ሸዋ ሸዊት ነቃ
ነቅዐ ነቀምት ሰረቀ ሰርካለም ሰርፀ አካሉ አቃቤ አቃቱ አልማዝ አለም አለን Habte
Girmay Hagos Kahsay Mulat Eyasu Ephrem Fitsum Gizachew Hiwot Kaleb Liya Mahlet
Meklit Robel Sintayehu Wondwossen Yeabsira Zemene Bereket Bethlehem Biruktawit Daniel Eskinder Estifanos
Eyerusalem Feven Firaol Genet Gedion Haregewoin Hirut Lulit Makeda Mekonen Mulualem Negash
Nuredin Rakeb Rufael Semhal Sena Sifan Soliyana Tamrat Teshome Tsedeke Wubshet Yakob
Yenework Zinash Abraham Addisu Alazar Almaz Amsalu Anteneh Ayalew Ayana Azeb Bantayehu
Behailu Belay Belete Berhanu Berta Bisrat Bogale Chala Dagim Dagmawi Dinku Efrem
Eleni Ermiyas Ezra Fasil Fekadu Fikiru Fantahun Gashaw Gebeyehu Gelila Gemechu Hanna
Hawi Ibrahim Jemal Kebron Kedir Kokeb Kumsa Lensa Lijalem Mastewal Mebrat Mekuria
Merid Mikias Mistire Muluken Natan Nigatu Obsa Rahwa Sewasew Shewaye Sofia Tadelech
Tesfalem Tolera Welela Worknesh Yidnekachew Yoseph Zeritu Zewditu አያሌው ነጋሽ ዘነበ ወገኔ
ይትባረክ ተስፋዬ ተስፋሁን ጌታነህ አስማማው
"""
_PROTECTED = {_norm(w) for w in PROTECTED_NAMES.split()}
_PROTECTED_C = {_canonical_form(_norm(w)) for w in PROTECTED_NAMES.split()}
_SHORT_BLOCK_C = sorted({_canon(w) for w in FUZZY_SHORT_BLOCK.split()})
_SHORT_STRIP_C = sorted({_canon(w) for w in FUZZY_SHORT_STRIP.split()})


def _is_block_word(word: str) -> bool:
    """ከ BLOCK ቃል ጋር ትክክል ወይም (ረጅም ቃል ከሆነ) በግምት ተመሳሳይ ነው?"""
    if _norm(word) in _BLOCK:
        return True
    c = _canon(word)
    if _norm(word) in _PROTECTED or c in _PROTECTED_C:
        return False          # እውነተኛ ስም — በ fuzzy አይታገድም
    if any(_short_match(c, b) for b in _SHORT_BLOCK_C):
        return True
    if len(c) < _FUZZY_MIN_WORD_LEN:
        return False
    for b in _BLOCK_FUZZY:
        if abs(len(c) - len(b)) <= 1 and _fuzzy_ratio(c, b) / 100 >= _FUZZY_THRESHOLD:
            return True
    return False


def _is_strip_word(word: str) -> bool:
    """ከስም በፊት/በኋላ የሚወጣ ትዕዛዝ ቃል (ያዝ፣ መዝግብ፣ አርም…) — ትክክል ወይም በግምት።"""
    if _norm(word) in _STRIP:
        return True
    c = _canon(word)
    return any(_short_match(c, b) for b in _SHORT_STRIP_C)

# (group_id, user_id) -> (game_id, መልእክቱ የተላከበት ሰዓት, [(ቁጥር, slot)])
_last_booking: dict = {}
# (group_id, user_id) → {ቁጥር: (game_id, ቁጥሩን የያዘው መልእክት ሰዓት)}
# — "የራስ ቁጥር + ስም" ለውጥ ትኩስ መሆኑን (≤30 ሰከንድ) ለመለካት።
_number_booked: dict = {}
_NUMBER_KEEP_SECONDS = 3600
# (group_id, game_id, ቁጥር) → ቁጥሩን የያዘው መልእክት ሰዓት (የማንኛውም ሰው) — "ተቀደምክ" ለመወሰን
_taken_at: dict = {}
TAKEN_BEATEN_WINDOW = 20      # ሰከንድ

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

    words = [w for w in words if not _is_strip_word(w)]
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
        times = _number_booked.setdefault(key, {})
        for n, slot in items:
            if slot is not None:      # slot=None = "ለውጥ የለም" (ቁጥሩ ቀድሞ የራሱ ነበር) — ሰዓት አያድስም
                times[n] = (game_id, msg.date)
                _taken_at[(group_id, game_id, n)] = msg.date
        if len(_taken_at) > 5000:
            for k in [k for k, t in _taken_at.items()
                      if abs((msg.date - t).total_seconds()) > _NUMBER_KEEP_SECONDS]:
                del _taken_at[k]
        for n in [n for n, (_g, t) in times.items()
                  if abs((msg.date - t).total_seconds()) > _NUMBER_KEEP_SECONDS]:
            del times[n]
    else:
        _last_booking.pop(key, None)


_TAKEN_FALLBACK = "ተይዟል ቤተሰብ 🙏"


def _taken_reply_pools():
    """responder.RESPONSES ከሚገኙ "ተይዟል" መልሶች → (ተቀደምክ ዓይነት, ቀይር/ሌላ-ምረጥ ዓይነት, ገለልተኛ)።"""
    R = getattr(_responder_mod, "RESPONSES", None) or {}
    lines = list(dict.fromkeys(list(R.get("booking_taken", [])) + list(R.get("number_taken", []))))
    beaten = [x for x in lines if "ተቀደም" in x]
    change = [x for x in lines if x not in beaten and ("ቀይር" in x or "ሌላ ምረጥ" in x or "ሌላ ምረጡ" in x)]
    neutral = [x for x in lines if x not in beaten and x not in change]
    return beaten, change, neutral


def taken_reply(msg, group_id, game_id, numbers, free_left) -> str:
    """ቁጥሩ ተይዞ ለነበረ ሙከራ የሚላክ መልስ።

    ህጎች፦
      1. "ተቀደምክ" የሚል መልስ ቁጥሩ ከተያዘ ≤ TAKEN_BEATEN_WINDOW ሰከንድ ውስጥ ሙከራው ከመጣ ብቻ።
         (የመያዣ ሰዓት ካልታወቀ — ለምሳሌ ከ bot restart በፊት — "ተቀደምክ" አይባልም።)
      2. ክፍት ቁጥር ከሌለ (free_left=False) "ቀይር / ሌላ ምረጥ" የሚሉ መልሶች አይነገሩም።
    numbers = ተይዘው የተገኙ (actual) ቁጥሮች፤ free_left = ክፍት ቁጥር ወይም ግማሽ ቀሪ አለ?
    """
    beaten, change, neutral = _taken_reply_pools()
    within = False
    for n in numbers or []:
        t = _taken_at.get((group_id, game_id, n))
        if t is not None and 0 <= (msg.date - t).total_seconds() <= TAKEN_BEATEN_WINDOW:
            within = True
            break
    if within:
        pool = beaten + (change if free_left else [])
    else:
        pool = neutral + (change if free_left else [])
    return random.choice(pool) if pool else _TAKEN_FALLBACK


def _is_fresh(group_id, user_id, game_id, number, now) -> bool:
    """ቁጥሩ በ game ውስጥ ከተያዘ ≤ WINDOW_SECONDS (በ Telegram ሰዓት) ሆኗል?"""
    entry = _number_booked.get((group_id, user_id), {}).get(number)
    if not entry:
        return False
    booked_game, booked_at = entry
    return booked_game == game_id and (now - booked_at).total_seconds() <= WINDOW_SECONDS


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
    """የራስ ቁጥር + ስም ("11 አየለ") → ቁጥሩ ከተያዘ በ30 ሰከንድ ውስጥ ከሆነ ስሙን ይቀይራል።

    True  = ሁሉም ቁጥሮች የራሱ እና ትኩስ ነበሩ፣ ስም ተቀይሯል፣ መልእክቱ እዚህ ያበቃል።
    False = ምንም አልተቀየረም (ባለቤት አይደለም ወይም ከ30 ሰከንድ አልፏል)፣ ወይም የራሱ እና
            ትኩስ የሆኑት ብቻ ተቀይረው ቀሪው ቁጥር (ለምሳሌ ነጻ 21) እንደ booking እንዲቀጥል ተለቋል።
    """
    request = _own_rename_request(getattr(msg, "text", None))
    if not request:
        return False
    name, numbers = request
    try:
        owned, all_own = await asyncio.to_thread(_owned_items, game_id, user_id, numbers)
        items = [it for it in owned if _is_fresh(group_id, user_id, game_id, it[0], msg.date)]
        if len(items) < len(owned):
            all_own = False           # የራሱ ሆኖ ያረጀ ቁጥር አለ — እነሱ አይቀየሩም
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
