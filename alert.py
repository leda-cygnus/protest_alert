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
    # All checked working on 20 Nov 2026. The script skips any feed that fails.
    "https://www.ynet.co.il/Integration/StoryRss1854.xml",    # ynet breaking news
    "https://www.maariv.co.il/rss/rssfeedsmivzakichadashot",  # Maariv breaking news
    "https://www.inn.co.il/Rss.aspx",                         # Arutz 7 breaking news
    # Kan has no official RSS. Add it here if one appears.
]

STATE_FILE = "state.json"
MAX_ITEM_AGE_HOURS = 12      # ignore older news
DEDUPE_WINDOW_HOURS = 6      # same event within this time = repeat
SIMILARITY = 0.55            # 0..1, how similar two titles must be to count as same event

# Topic. STRONG words are clearly a protest/road block anywhere in Israel.
# WEAK words ("מחאה" can also be a diplomatic protest) count only in the center.
TOPIC_STRONG = [
    "הפגנ", "מפגינ", "חסימ", "נחסמ", "חוסמים", "חוסמות", " חסמו",
    "עצרת", "צעדת", "צעדה", "מתפרע",
]
TOPIC_WEAK = ["מחא", "סגירת כביש", "כבישים ייסגרו", "הסדרי תנועה"]

# Protests outside Israel: never alert
FOREIGN = [
    "באיראן", "איראן", "בלבנון", "בסוריה", "בארה\"ב", "בארצות הברית", "באירופה",
    "בבריטניה", "בלונדון", "בפריז", "בצרפת", "בגרמניה", "בניו יורק",
    "בוושינגטון", "בחו\"ל", "בעולם", "בטורקיה", "בירדן", "במצרים", "ברוסיה",
    "באוקראינה", "בסין", "בהודו", "באוסטרליה", "בקנדה", "באמסטרדם",
    "בברלין", "באוניברסיט", "בקמפוס",
]

# Place: at least one must match. Add your office street / junction here.
PLACES = [
    # Areas and big roads (count even if another city is also mentioned)
    "תל אביב", "ת\"א", "תל-אביב", "איילון", "גהה", "מסובים", "אלוף שדה",
    "אם המושבות", "מחלף גנות", "גלילות", "מרכז הארץ", "באזור המרכז",
    "במרכז הארץ", "גוש דן", "רמת גן", "בני ברק", "פתח תקווה", "גבעתיים",
    "חולון", "הרצליה", "קיבוץ גלויות", "מחלף השלום", "דרך השלום",
    "צומת השלום", "עזריאלי", "צומת בר אילן", "מחלף בר אילן",
    "אוניברסיטת בר אילן",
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
]
# Road numbers need an exact match (so 4 does not match 40 or 44)
ROADS = ["1", "2", "4", "20", "481"]

# Signs it is ANNOUNCED / in the future
UPCOMING = [
    "צפוי", "יתקיים", "תתקיים", "יתקיימו",
    "ייחסמ", "ייסגר", "יחסמו", "מתוכננ", "מתכננים", "קוראים", "קריאה ל",
    "הערב", "מחר", "בהמשך היום", "החל מ", "החל משעה", "בשעות אחר הצהריים",
    "היערכות", "נערך", "נערכ", "צאו מהעבודה", "יצאו", "ייצאו", "הודיעו על",
]
# Signs it is ALREADY HAPPENING / over
ONGOING = [
    "כעת", "ברגעים אלה", "חוסמים", " חסמו", "נחסם", "נחסמה", "נחסמו",
    "נעצר", "עצורים", "פינו", "פונו", "עימותים", "הסתיימ", "נפתח לתנועה",
    "נפתחו", "שוב נחסם", "מפגינים התפרעו",
]

CLOCK = re.compile(r"(?<!\d)((?:[01]?\d|2[0-3]):[0-5]\d)(?!\d)")
# "במרכז" alone = central Israel, but not "במרכז ירושלים", "במרכז העיר" etc.
CENTER_RE = re.compile(r"במרכז(?![\w\-])(?!\s+(?:ירושלים|חיפה|באר|העיר|של|המסחרי|הקניות|הכנסים|לבריאות|רפואי))")
ROAD_RE = re.compile(r"(?:כביש|כבישים|נתיבי)\s*(" + "|".join(ROADS) + r")(?!\d)")

IL_TZ = timezone(timedelta(hours=2))  # good enough for "is this clock time later today"

# ---------------------------------------------------------------- helpers

NIQQUD = re.compile(r"[֑-ׇ]")


def clean(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = NIQQUD.sub("", text)
    text = text.replace("״", '"').replace("׳", "'")
    return re.sub(r"\s+", " ", text).strip()


def hits(text: str, words) -> list:
    return [w for w in words if w in text]


def classify(title: str, summary: str = "", now: datetime | None = None):
    """Return (kind, details).
    kind: 'upcoming' or 'ongoing' (or None = ignore)
    details['center']: True = center of Israel -> LOUD, False = elsewhere -> silent
    """
    text = " " + clean(f"{title} {summary}")
    if hits(text, FOREIGN):
        return None, {}

    strong = hits(text, TOPIC_STRONG)
    weak = hits(text, TOPIC_WEAK)

    places = hits(text, PLACES) + [f"כביש {m}" for m in ROAD_RE.findall(text)]
    if CENTER_RE.search(text):
        places.append("במרכז")
    if not hits(text, OTHER_CITY):
        places += hits(text, STREETS)
    center = bool(places)

    # Center: any protest word. Elsewhere: only strong protest words.
    if not (strong or (center and weak)):
        return None, {}

    up = hits(text, UPCOMING)
    on = hits(text, ONGOING)

    # A clock time later than now = announced for later today
    now = now or datetime.now(IL_TZ)
    for t in CLOCK.findall(text):
        h, m = t.split(":")
        if (int(h), int(m)) > (now.hour, now.minute):
            up.append(f"{h}:{m}")

    # A tie counts as upcoming: "blocking in Jerusalem, another protest expected
    # in the center" must ring. Better one extra loud alert than a missed one.
    kind = "upcoming" if up and len(up) >= len(on) else "ongoing"
    where = sorted(set(places)) if center else (hits(text, OTHER_CITY) or ["בארץ"])
    return kind, {"places": where, "center": center, "up": up, "on": on}


def label(kind, center):
    if center:
        return "🚨 צפויה הפגנה במרכז" if kind == "upcoming" else "🚧 מתרחש עכשיו במרכז"
    return "ℹ️ צפויה הפגנה (מחוץ למרכז)" if kind == "upcoming" else "ℹ️ מתרחש עכשיו (מחוץ למרכז)"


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


def send(text, silent):
    if os.environ.get("DRY_RUN"):
        print(("[silent] " if silent else "[LOUD]   ") + text.replace("\n", " | "))
        return
    token = os.environ["TELEGRAM_TOKEN"]
    chat = os.environ["TELEGRAM_CHAT_ID"]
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
        print("Telegram error:", r.status_code, r.text[:200])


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
        send("✅ Protest alerts are running. You will get new items from now on.", silent=True)
        save_state(state)
        return

    found.sort(key=lambda x: x[0])
    for _, kind, title, link, d in found:
        if is_repeat(title, d["places"], kind, state["recent"]):
            print("Repeat, skipped:", title)
            continue
        send(f"{label(kind, d['center'])}\n{title}\n📍 {', '.join(d['places'])}\n{link}",
             silent=not d["center"])
        state["recent"].append({"time": now.isoformat(), "title": title,
                                "places": d["places"], "kind": kind})

    save_state(state)


def run_test(headline):
    """Classify one headline you typed and send the result to Telegram."""
    kind, d = classify(headline)
    if kind:
        sound = "LOUD" if d["center"] else "silent"
        send(f"🧪 TEST → {sound}\n{label(kind, d['center'])}\n{headline}\n📍 {', '.join(d['places'])}",
             silent=not d["center"])
    else:
        send(f"🧪 TEST → ❌ ignored\n{headline}", silent=False)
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
