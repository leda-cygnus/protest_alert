"""
Protest alerts for Tel Aviv -> Telegram.

Reads Israeli news RSS feeds, keeps only items about protests/road blocks
in the places you care about, and sends them to Telegram:
  - UPCOMING protest  -> message WITH sound
  - ALREADY HAPPENING -> message WITHOUT sound
  - Same event again  -> no message

Environment variables:
  TELEGRAM_TOKEN    bot token from @BotFather
  TELEGRAM_CHAT_ID  your chat id
Optional:
  DRY_RUN=1         print instead of sending
"""

import difflib
import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests

# ---------------------------------------------------------------- settings

FEEDS = [
    "https://www.ynet.co.il/Integration/StoryRss1854.xml",       # ynet breaking news
    "https://www.maariv.co.il/rss/rssfeedsmivzakichadashot",     # Maariv breaking news
    "https://www.inn.co.il/Rss.aspx",                            # Arutz 7 breaking news
    "https://www.walla.co.il/rss/feed/news/breaking-news",       # Walla breaking news
    "https://www.israelhayom.co.il/rss.xml"                      # Israel Hayom
]

STATE_FILE = "state.json"
MAX_ITEM_AGE_HOURS = 3       # ignore older news (runs are hourly, so 3h is plenty)
QUIET_HOURS = (23, 7)        # Israel time: all alerts silent from 23:00 to 07:00
DEDUPE_WINDOW_HOURS = 6      # same event within this time = repeat
SIMILARITY = 0.55            # 0..1, how similar two titles must be to count as same event

# PROTEST words: the headline TITLE must contain one of these.
# (Summaries often mention protests in passing, which caused false alerts.)
PROTEST = [
    "הפגנ", "הפגינו", "מפגינ", "מחאה", "מחאת", "במחאה", "עצרת", "צעדת",
    "צעדה", "מוחים", "המוחים", "מיצג מחאה", "משמרת מחאה",
]
# Road-block words count only together with a PROTEST or ACTOR word,
# so "road blocked after rain / cliff collapse" is ignored.
BLOCK = ["חסימ", "נחסמ", "חוסמים", "חוסמות", " חסמו", "חסום", "חסומים"]
ACTORS = ["פעילי", "פעילים", "חרדים", "קנאים", "הפלג", "תושבים", "מילואימניקים",
          "סטודנטים", "משפחות החטופים", "עובדים", "מתנחלים"]

# Not a protest even if a protest word appears (laws, diplomacy)
NOT_PROTEST = [
    "הגבלת ההפגנות", "חוק ההפגנות", "זכות ההפגנה", "מחאה חריפה",
    "מחאה דיפלומטית", "הגיש מחאה", "הגישה מחאה", "מכתב מחאה",
    "זכות המחאה", "זכות להפגין", "הזכות להפגין",
]
# Court and sentencing news: about the past, never an alert
# (unless the headline also has a road block or something planned)
COURT = [
    "גזר הדין", "גזר דין", "נגזר", "נגזרו", "עבודות שירות", "הורשע", "הורשעו",
    "פסילת רישיון", "שנות מאסר", "חודשי מאסר", "בית המשפט", "בית משפט", "בג\"ץ",
    "כתב אישום", "הוגש אישום", "נידון", "זוכה", "זוכו", "ערעור",
]
OLD_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")

# Road blocked for another reason: ignored unless a protest word is present
OTHER_CAUSE = ["גשמ", "שיטפ", "הצפ", "סערה", "מצוק", "קריסת", "קרס", "תאונ",
               "עבודות", "שריפ", "דליפ", "חפץ חשוד"]

# Places outside Israel. Ignored unless an Israeli place is also named
# ("הפגנה בתל אביב נגד המלחמה בעזה" still counts).
FOREIGN = [
    "לבנון", "ביירות", "סוריה", "דמשק", "איראן", "טהרן", "עזה", "רצועת",
    "ארה\"ב", "ארצות הברית", "וושינגטון", "ניו יורק", "אירופה", "בריטניה",
    "לונדון", "פריז", "צרפת", "גרמניה", "ברלין", "טורקיה", "ירדן", "מצרים",
    "רוסיה", "אוקראינה", "סין", "הודו", "אוסטרליה", "קנדה", "אמסטרדם",
    "חו\"ל", "בעולם", "קמפוס", "אוניברסיטאות בארה",
]

# Place: at least one must match. Add your office street / junction here.
PLACES = [
    # Areas and big roads (count even if another city is also mentioned)
    "תל אביב", "ת\"א", "תל-אביב", "איילון", "גהה", "מסובים", "אלוף שדה",
    "אם המושבות", "מחלף גנות", "גלילות", "מרכז הארץ", "באזור המרכז",
    "במרכז הארץ", "גוש דן", "רמת גן", "בני ברק", "פתח תקווה", "גבעתיים",
    "חולון", "הרצליה", "קיבוץ גלויות", "מחלף השלום", "דרך השלום",
    "צומת השלום", "עזריאלי", "צומת בר אילן", "מחלף בר אילן",
    "אוניברסיטת בר אילן", "בת ים", "רמת השרון", "קריית אונו", "גבעת שמואל",
    "אור יהודה", "נתיבי איילון",
]
# Street names that also exist in other cities: count only if
# no other city is named in the same headline.
STREETS = [
    "קפלן", "הבימה", "דיזנגוף", "אבן גבירול", "ארלוזורוב", "דרך בגין",
    "מנחם בגין", "רחוב בגין", "לה גווארדיה", "רוטשילד",
]
OTHER_CITY = [
    "ירושלים", "בי-ם", "י-ם", "בירושלים", "חיפה", "באר שבע", "בית שמש",
    "אשדוד", "ביתר", "מודיעין עילית", "אלעד", "צפת", "טבריה", "נתניה",
    "הכנסת", "קריית הממשלה", "יו\"ש", "שומרון", "יהודה ושומרון", "גבעת משה",
    "אשקלון", "עכו", "נצרת", "אילת", "דימונה", "שדרות", "רחובות", "מודיעין",
    "ב\"ש", "כפר סבא", "רעננה", "הוד השרון", "ראש העין", "נס ציונה", "ראשון לציון",
    "רמלה", "לוד", "קריית גת", "קריית שמונה", "קריית אתא", "קריית ביאליק",
    "קריית מוצקין", "קריית ים", "קריות", "טירת כרמל", "נשר", "זכרון יעקב", "כרכור",
    "פרדס חנה", "חדרה", "אור עקיבא", "קיסריה", "טייבה", "טירה", "כפר קאסם",
    "אום אל-פחם", "אום אל פחם", "באקה", "שפרעם", "סחנין", "רהט", "ערד",
    "מצפה רמון", "נתיבות", "אופקים", "גדרה", "יבנה", "קריית מלאכי", "בית שאן",
    "עפולה", "כרמיאל", "נהריה", "מעלות", "מירון", "יקנעם", "מגדל העמק", "עמק",
    "גליל", "רמת הגולן", "ים המלח", "ערבה", "שוהם", "אלקנה", "אריאל",
    "מעלה אדומים", "גוש עציון", "קריית ארבע", "חברון", "שכם", "רמאללה", "ג'נין",
    "בית אל", "עפרה", "יצהר", "בקעה", "פולג", "רגר", "גשר המיתרים", "כיכר פריז",
    "מבשרת", "מוצא", "שער הגיא", "לטרון", "נתב\"ג", "נמל התעופה", "נצרת עילית",
    "נוף הגליל", "טמרה", "דליית אל-כרמל", "עספיא", "מג'דל שמס", "קצרין",
]
# Words that show a real physical place without naming a town
# ("צומת X", "מול ביתו של"): the headline is about an event, not an opinion.
GENERIC_PLACE = re.compile(
    r"(?<![א-ת])[ובלמהשכ]{0,3}(?:צומת|מחלף|כיכר|גשר|כביש|רחוב|שדרות|כניסה ל|בכניסה ל|מול בית|ליד בית|מתחת לבית|מול מעונ|ליד מעונ)"
)
# Nationwide road info (roads authority lists): silent, place "ארצי"
NATIONWIDE = ["ברחבי הארץ", "בכל הארץ", "בכל רחבי הארץ", "נתיבי ישראל"]
# Road numbers need an exact match (so 4 does not match 40 or 44)
ROADS = ["1", "2", "4", "20", "481"]

# Signs it is ANNOUNCED / in the future
UPCOMING = [
    "צפוי", "יתקיים", "תתקיים", "יתקיימו",
    "ייחסמ", "ייסגר", "יחסמו", "מתוכננ", "מתכננים", "קוראים", "קריאה ל",
    "הערב", "מחר", "בהמשך היום", "החל מ", "החל משעה", "בשעות אחר הצהריים",
    "היערכות", "נערך", "נערכ", "צאו מהעבודה", "יצאו", "ייצאו", "הודיעו על",
    "ינאם", "ינאמו", "לקראת", "יפגינו", "יתכנסו", "יצעדו", "ייערך", "תיערך",
    "ייערכו", "יגיעו", "יחסמו", "תצא", "ייצא",
]
# Signs it is ALREADY HAPPENING / over
ONGOING = [
    "כעת", "ברגעים אלה", "חוסמים", " חסמו", "נחסם", "נחסמה", "נחסמו",
    "נעצר", "עצורים", "פינו", "פונו", "עימותים", "שוב נחסם",
    "מפגינים התפרעו", "הפגינו", "התכנסו", "הגיעו", "נמלטו", "עוכבו",
]
# Signs the protest is OVER / roads open again
ENDED = [
    "הסתיימ", "התפזרו", "נפתח לתנועה", "נפתחו לתנועה", "נפתח מחדש",
    "הוסרה החסימה", "הכבישים נפתחו", "חזר לתנועה",
]
# Follow-up news (arrests, police investigation). Without a block or
# planning word, the headline only reports what police did.
AFTERMATH = [
    "נעצר", "נעצרו", "עוכב", "חשוד", "לחקירה", "כתב אישום", "הואשמ",
    "שוחרר", "הורחק", "הוגש", "בחשד",
]
ACTIVE_HOURS = 3   # a loud center alert in this time = protest already known

FINALS = str.maketrans("ךםןףץ", "כמנפצ")


def norm(text: str) -> str:
    """Final letters -> normal letters, so "נחסם" matches "נחסמ", "מפגין" matches "מפגינ"."""
    return text.translate(FINALS)


CLOCK = re.compile(r"(?<!\d)((?:[01]?\d|2[0-3]):[0-5]\d)(?!\d)")
# "במרכז" alone = central Israel, but not "במרכז ירושלים", "במרכז העיר" etc.
CENTER_RE = re.compile(norm(r"במרכז(?![\w\-])(?!\s+(?:ירושלים|חיפה|באר|העיר|של|המסחרי|הקניות|הכנסים|לבריאות|רפואי))"))
ROAD_RE = re.compile(norm(r"(?:כביש|כבישים|נתיבי)\s*(" + "|".join(ROADS) + r")(?!\d)"))
ANY_ROAD_RE = re.compile(norm(r"(?:כביש|כבישים)\s*(\d+)"))

try:
    from zoneinfo import ZoneInfo
    IL_TZ = ZoneInfo("Asia/Jerusalem")      # handles summer time
except Exception:
    IL_TZ = timezone(timedelta(hours=2))

# ---------------------------------------------------------------- helpers

NIQQUD = re.compile(r"[֑-ׇ]")


def clean(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = NIQQUD.sub("", text)
    text = text.replace("״", '"').replace("׳", "'")
    return re.sub(r"\s+", " ", text).strip()


def hits(text: str, words) -> list:
    """Substring match, ignoring Hebrew final letters."""
    n = norm(text)
    return [w for w in words if norm(w) in n]


_place_re = {}


def place_hits(text: str, names) -> list:
    """Whole-word match for place names, allowing Hebrew prefixes (ב, ל, מ, ו, ה, ש, כ).
    So "נתניה" does NOT match "נתניהו", but matches "בנתניה"."""
    n = norm(text)
    out = []
    for name in names:
        r = _place_re.get(name)
        if r is None:
            r = _place_re[name] = re.compile(
                r"(?<![א-ת])[ובלמהשכ]{0,3}" + re.escape(norm(name)) + r"(?![א-ת])")
        if r.search(n):
            out.append(name)
    return out


QUOTE_RE = re.compile(r'(?:(?<=^)|(?<=[\s:–\-(]))["“”\'](?![\s])([^"“”]{2,}?)["“”](?=[\s,.:;!?\-–)]|$)')


def no_quotes(text: str) -> str:
    """Remove quoted speech: "נעשה קפלן על סטרואידים" is a quote, not a place.
    Hebrew abbreviations (ח"כ, ת"א, יו"ר) are kept."""
    return QUOTE_RE.sub(" ", text)


def find_places(text: str):
    """Return (center places, other places, generic place found)."""
    n = norm(text)
    places = place_hits(text, PLACES) + [f"כביש {m}" for m in ROAD_RE.findall(n)]
    if CENTER_RE.search(n):
        places.append("במרכז")
    other = place_hits(text, OTHER_CITY)
    other += [f"כביש {m}" for m in ANY_ROAD_RE.findall(n) if m not in ROADS]
    if not other:
        places += place_hits(text, STREETS)
    generic = bool(GENERIC_PLACE.search(n)) or bool(hits(text, NATIONWIDE))
    return places, other, generic


def short(names):
    """['ירושלים', 'בירושלים', 'בי-ם'] -> ['ירושלים']"""
    out = []
    for n in sorted(set(names), key=len):
        if n in ("בי-ם", "י-ם", "בירושלים"):
            n = "ירושלים"
        if not any(n == o or n.endswith(o) or o.endswith(n) for o in out):
            out.append(n)
    return out


def classify(title: str, summary: str = "", now: datetime | None = None):
    """Return (kind, details).
    kind: 'upcoming' or 'ongoing' (or None = ignore)
    details['center']: True = center of Israel -> LOUD, False = elsewhere -> silent
    """
    t = " " + no_quotes(clean(title)) + " "
    sm = " " + no_quotes(clean(summary)) + " "

    # 1. Topic: decided by the TITLE only
    protest = hits(t, PROTEST)
    block = hits(t, BLOCK)
    actor = hits(t, ACTORS)
    if not (protest or (block and actor)):
        return None, {}
    if hits(t, NOT_PROTEST) or (not protest and hits(t, OTHER_CAUSE)):
        return None, {}
    # Court news, or an event from an earlier year ("ב-2023"): not happening now
    this_year = str((now or datetime.now(IL_TZ)).year)
    old_year = any(y != this_year and y != str(int(this_year) + 1) for y in OLD_YEAR_RE.findall(t))
    future = hits(t, UPCOMING)
    if (hits(t, COURT) or old_year) and not block and not future:
        return None, {}

    # 2. Place: title first, summary only if the title names no place
    places, other, generic = find_places(t)
    if not places and not other:
        p2, o2, g2 = find_places(sm)
        if p2 or o2:
            places, other = p2, o2
        generic = generic or g2
    if hits(t, FOREIGN) and not places and not other:
        return None, {}
    # No place at all = talk ABOUT protests (a judge, the UN, a minister), not a protest
    if not places and not other and not generic:
        return None, {}
    center = bool(places)

    # 3. Upcoming or happening: title first, summary only if the title has no sign
    up, on = hits(t, UPCOMING), hits(t, ONGOING)
    now = now or datetime.now(IL_TZ)
    for c in CLOCK.findall(t):
        h, m = c.split(":")
        if (int(h), int(m)) > (now.hour, now.minute):
            up.append(f"{h}:{m}")
    if not up and not on:
        up, on = hits(sm, UPCOMING), hits(sm, ONGOING)

    # A tie counts as upcoming: "blocking in Jerusalem, another protest expected
    # in the center" must ring. Better one extra loud alert than a missed one.
    kind = "upcoming" if up and len(up) >= len(on) else "ongoing"
    if hits(t, ENDED) and not up and not block:
        kind = "ended"
    # Follow-up news: arrest words, but no road block and nothing planned
    aftermath = bool(hits(t, AFTERMATH)) and not block and not up
    where = short(places) if center else (short(other) or
                                           (["ארצי"] if hits(t, NATIONWIDE) else ["בארץ"]))
    return kind, {"places": where, "center": center, "up": up, "on": on,
                  "aftermath": aftermath}


def is_loud(kind, d, recent, now):
    """Decide if the alert rings.
    - Outside the center, or protest over: silent.
    - Follow-up news (arrests) in the center: silent if a loud center alert
      was sent in the last ACTIVE_HOURS (you already know). Otherwise LOUD,
      because it may be the first sign that a protest is happening now."""
    if not d["center"] or kind == "ended":
        return False
    h = now.astimezone(IL_TZ).hour
    start, end = QUIET_HOURS
    if (h >= start or h < end) if start > end else (start <= h < end):
        return False   # night: never ring
    if d.get("aftermath"):
        cutoff = now - timedelta(hours=ACTIVE_HOURS)
        known = any(r.get("loud") and datetime.fromisoformat(r["time"]) > cutoff
                    for r in recent)
        return not known
    return True


def label(kind, center):
    if kind == "ended":
        return "✅ הסתיים / Over – roads open" + ("" if center else " (outside center)")
    if center:
        return ("🚨 צפויה הפגנה במרכז / Protest expected – center" if kind == "upcoming"
                else "🚧 מתרחש עכשיו במרכז / Happening now – center")
    return ("ℹ️ צפויה הפגנה (מחוץ למרכז) / Protest expected – outside center" if kind == "upcoming"
            else "ℹ️ מתרחש עכשיו (מחוץ למרכז) / Happening now – outside center")


def translate(text: str) -> str | None:
    """Hebrew -> English. Uses DeepL if the DEEPL_KEY secret exists,
    otherwise the free MyMemory service (no key). Returns None on failure,
    and the alert is then sent in Hebrew only."""
    key = os.environ.get("DEEPL_KEY", "").strip()
    try:
        if key:
            host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
            r = requests.post(
                f"https://{host}/v2/translate",
                headers={"Authorization": f"DeepL-Auth-Key {key}"},
                data={"text": text, "source_lang": "HE", "target_lang": "EN-US"},
                timeout=15,
            )
            if r.ok:
                return r.json()["translations"][0]["text"].strip()
            print("DeepL error:", r.status_code, r.text[:150])
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text, "langpair": "he|en",
                    "de": os.environ.get("TRANSLATE_EMAIL", "")} if os.environ.get("TRANSLATE_EMAIL")
                   else {"q": text, "langpair": "he|en"},
            timeout=15,
        )
        if r.ok:
            data = r.json()
            out = (data.get("responseData") or {}).get("translatedText", "").strip()
            # MyMemory returns warning text instead of a translation when over its limit
            if out and data.get("responseStatus") == 200 and "MYMEMORY WARNING" not in out.upper():
                return html.unescape(out)
        print("Translation failed:", r.status_code, r.text[:150])
    except Exception as e:
        print("Translation error:", e)
    return None


def message(kind, d, title, link=""):
    en = translate(title)
    lines = [label(kind, d["center"]), title]
    if en:
        lines.append(f"🇬🇧 {en}")
    lines.append(f"📍 {', '.join(d['places'])}")
    if link:
        lines.append(link)
    return "\n".join(lines)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def is_repeat(title, places, kind, recent):
    """Same event already sent? Upgrade from ongoing->upcoming is never a repeat."""
    for r in recent:
        same_place = set(places) & set(r["places"])
        similar = difflib.SequenceMatcher(None, title, r["title"]).ratio() >= SIMILARITY
        if (same_place and similar) and not (kind == "upcoming" and r["kind"] == "ongoing"):
            return True
    return False


def chat_ids():
    """TELEGRAM_CHAT_ID can hold several targets, separated by commas:
    your private chat, a group (-123...), a channel (-100... or @name).
    The first one is "you": test messages go only there."""
    return [c.strip() for c in os.environ["TELEGRAM_CHAT_ID"].split(",") if c.strip()]


def send(text, silent, only_first=False):
    if os.environ.get("DRY_RUN"):
        print(("[silent] " if silent else "[LOUD]   ") + text.replace("\n", " | "))
        return
    token = os.environ["TELEGRAM_TOKEN"]
    targets = chat_ids()[:1] if only_first else chat_ids()
    for chat in targets:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat,
                    "text": text,
                    "disable_notification": silent,
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
            if not r.ok:
                # one broken target must not stop the others
                print(f"Telegram error for chat {chat}:", r.status_code, r.text[:200])
        except Exception as e:
            print(f"Telegram error for chat {chat}:", e)


def item_time(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime(*t[:6], tzinfo=timezone.utc) if t else datetime.now(timezone.utc)


# ---------------------------------------------------------------- main

def main():
    state = load_state()
    first_run = state is None
    state = state or {"seen": {}, "recent": []}
    now = datetime.now(timezone.utc)

    # forget old data
    cutoff = now - timedelta(hours=48)
    state["seen"] = {k: v for k, v in state["seen"].items()
                     if datetime.fromisoformat(v) > cutoff}
    state["recent"] = [r for r in state["recent"]
                       if datetime.fromisoformat(r["time"]) > now - timedelta(hours=DEDUPE_WINDOW_HOURS)]

    found = []
    for url in FEEDS:
        try:
            resp = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"Feed failed: {url} ({e})")
            continue
        print(f"Feed ok: {url} ({len(feed.entries)} items)")
        for e in feed.entries:
            title = clean(e.get("title", ""))
            link = e.get("link", "")
            key = hashlib.sha1((link or title).encode()).hexdigest()[:16]
            if key in state["seen"]:
                continue
            state["seen"][key] = now.isoformat()
            if item_time(e) < now - timedelta(hours=MAX_ITEM_AGE_HOURS):
                continue
            kind, d = classify(title, e.get("summary", ""))
            if kind:
                found.append((item_time(e), kind, title, link, d))

    if first_run:
        # Do not flood you with old news on the first run
        send("✅ Protest alerts are running. You will get new items from now on.", silent=True,
             only_first=True)
        save_state(state)
        return

    found.sort(key=lambda x: x[0])
    for _, kind, title, link, d in found:
        if is_repeat(title, d["places"], kind, state["recent"]):
            print("Repeat, skipped:", title)
            continue
        loud = is_loud(kind, d, state["recent"], now)
        send(message(kind, d, title, link), silent=not loud)
        state["recent"].append({"time": now.isoformat(), "title": title,
                                "places": d["places"], "kind": kind, "loud": loud})

    save_state(state)


def run_test(headline):
    """Classify one headline you typed and send the result to Telegram.
    Uses the real alert history, so follow-up news shows what it would do now."""
    kind, d = classify(headline)
    if kind:
        state = load_state() or {"recent": []}
        loud = is_loud(kind, d, state.get("recent", []), datetime.now(timezone.utc))
        note = " (follow-up news)" if d.get("aftermath") else ""
        send(f"🧪 TEST → {'LOUD' if loud else 'silent'}{note}\n" + message(kind, d, headline),
             silent=not loud, only_first=True)
    else:
        send(f"🧪 TEST → ❌ ignored\n{headline}", silent=False, only_first=True)
    print("Test result:", kind, d)


if __name__ == "__main__":
    if os.environ.get("TEST_HEADLINE", "").strip():
        run_test(os.environ["TEST_HEADLINE"].strip())
    elif len(sys.argv) > 1 and sys.argv[1] == "test":
        noon = datetime(2026, 11, 19, 12, 0, tzinfo=IL_TZ)
        samples = [
            "הפגנה צפויה הערב בקפלן: כבישים ייחסמו החל מ-18:00",
            "מפגינים חוסמים כעת את איילון צפון",
            "עצרת מחאה תתקיים מחר בכיכר הבימה",
            "חסימות צפויות בכביש 4 בשעות אחר הצהריים",
            "נעצרו 3 מפגינים בעזריאלי",
            "עומס כבד בכביש 40",
            "מרכז הקניות בתל אביב נפתח מחדש",
            "הפגנות בירושלים מול מעון ראש הממשלה",
            "מפגינים חרדים חוסמים כבישים בירושלים, הפגנה נוספת צפויה במרכז",
            "הפגנה במרכז ירושלים",
            "מפגינים חוסמים כבישים ברחוב בר אילן בירושלים",
            "הפגנה צפויה בגין מעצר עריק בירושלים",
            "מחאה צפויה נגד הסכם השלום מול הכנסת",
            "הפגנה צפויה במחלף השלום",
            "הפגנה צפויה בצומת מסובים",
            "הפגנה צפויה ברחוב קפלן",
            "מפגינים חרדים חוסמים את התנועה בצומת גבעת משה בירושלים",
            "צפויה הפגנה מחר בחיפה",
            "מפגינים חוסמים את כביש 6 ליד חדרה",
            "הפגנות ענק באיראן נגד המשטר",
            "ישראל הגישה מחאה חריפה לשגריר",
            "מחאת המילואימניקים צפויה מחר בקפלן",
        ]
        for s in samples:
            k, d = classify(s, now=noon)
            sound = "-" if not k else ("LOUD" if d["center"] else "silent")
            print(f"{sound:6} {str(k):9} | {s} | {d.get('places')}")
    else:
        main()
