"""
Breaking / unscheduled news monitor for Gold, Oil and the Dollar (and Nasdaq while TRACK_NASDAQ is on, assets.py).

Every run (cron-job.org every ~10 min):
  1. Answer Telegram commands (/today, /week, /prices, /gold ... /history CPI, /digest)
  2. Grade past alerts (1h / 4h / 24h outcomes)
  3. Pull free RSS headlines, keep recent keyword matches that are new, score them in ONE cheap Gemini call,
     which also links each to an open story and says whether it adds a new fact
  4. Decide per story (see _classify): a new story at 8+ is analysed at once; a 7 waits up to an hour for
     the market to confirm it (at once if markets are shut); a later headline on an alerted story is
     analysed only if it adds a new fact, otherwise it is kept as an update under that alert and given
     to the next analysis of the story. Nothing scored 5+ is dropped: it reaches the app and the memory.
     Analysis = live prices + grounded AI -> Telegram + phone push
  5. Price-shock check: sharp move with no scheduled event nearby -> "why is it moving" analysis
Reuses helpers from news_analysis.py (same secrets).
"""
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import yfinance as yf

import assets
import bot_memory as mem
import chart_read
import gold_lens
import market_bridge
import daily_bias
import formatting as fmt
import gemini_client
import gemini_usage
import playbook
import rates
import rolls
import push
from botlog import get_logger
from providers import hub as data_hub
from news_analysis import (IST, RECIPIENTS, SYSTEM_RULES, TELEGRAM_ON, TG_TOKEN, fmt_prices, gemini, gemini_view,
                           load_events, now_utc, price_snapshot, telegram, telegram_photo)

log = get_logger("monitor")

STATE_FILE = Path("news_seen.json")
THRESHOLD = int(os.environ.get("ALERT_THRESHOLD", "7"))
NOTED = 5                   # headlines from this score up to the threshold go into the memory, not to the phone
MAX_ALERTS = int(os.environ.get("MAX_ALERTS_PER_RUN", "2"))
NEW_STORY_ALERT = 8         # a new story at this score alerts at once; at THRESHOLD it needs the market to confirm
STORY_OPEN = timedelta(hours=6)     # a story stays open this long after its last headline
# After an alert, a story's routine developments are gathered for STORY_GAP and analysed together: one
# analysis with every fact in it, instead of one per strike on a busy war morning. Material ones go at once
# (B44, see _go_now): a 10, an escalation, de-escalation, contradiction, official confirmation, new figures
# or a policy change (at 8 or 9 alike), a market already moving on it, or a third small detail.
# Rollback to the pre-B44 behaviour: SAME_STORY_COOLDOWN_MINUTES=30 and STORY_MATERIAL_BYPASS=off.
STORY_GAP = timedelta(minutes=int(os.environ.get("SAME_STORY_COOLDOWN_MINUTES", "") or 60))
OLD_STORY_GAP = timedelta(minutes=30)   # the pre-B44 gap: still used for a development the scorer did not classify
STORY_BYPASS = os.environ.get("STORY_MATERIAL_BYPASS", "on").strip().lower() != "off"
MATERIAL_CHANGES = ("escalation", "de-escalation", "contradiction", "official", "figures", "policy")
ROUTINE_CHANGES = ("repeat", "detail")
CUMULATIVE_DETAILS = 3              # this many small new details held on one story are analysed without waiting
B44 = "b44"                         # stamped once in news_seen.json with the first run, for the 22 Dec review
TOO_LATE = timedelta(hours=2)       # a held headline older than this is noted, not analysed: the moment has passed
WATCH_FOR = timedelta(minutes=60)   # how long a 7 waits for the market to confirm it
SCORED_FROM = 4             # the scorer returns only headlines at or above this; the rest are background
# how far an asset must move after a headline for the market to "confirm" it, in % (about a normal
# hour's range, so a move this size in minutes is the market reacting rather than drifting)
CONFIRM_MOVE = {name: v for name, v in {"Gold": ("GC=F", 0.25), "Nasdaq": ("NQ=F", 0.35), "Oil (WTI)": ("CL=F", 0.6),
                                        "DXY": ("DX-Y.NYB", 0.12)}.items() if assets.on(name)}
QUOTE_DELAY = timedelta(minutes=25)  # a newest print older than this means the market is shut (free quotes run ~10 min late)
MAX_AGE_MIN = 45
# headline-scoring calls per day. B49.1: 150 (was 100). At one run every 10 minutes the old 100 ran out at about
# 16:30 UTC (22:00 IST) every day, leaving the US afternoon and close with no headline scoring at all; 150 covers
# the 144 runs of a day with room for manual runs. Rollback: repo variable MONITOR_AI_BUDGET=100.
AI_BUDGET_PER_DAY = int(os.environ.get("MONITOR_AI_BUDGET", "") or 150)
# headlines per scoring call (B48: 40, unchanged). Above it the rest wait for the next run, gold drivers first.
HEADLINES_PER_RUN = int(os.environ.get("HEADLINES_PER_RUN", "") or 40)

# Shock thresholds: % move over the last 15 minutes
SHOCKS = {name: v for name, v in {"Gold": ("GC=F", 0.6), "Nasdaq": ("NQ=F", 0.7), "Oil (WTI)": ("CL=F", 1.2),
                                  "DXY": ("DX-Y.NYB", 0.35)}.items() if assets.on(name)}
SHOCK_COOLDOWN_MIN = 60

FEEDS = [
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"),
    ("Guardian", "https://www.theguardian.com/world/rss"),
    ("NPR", "https://feeds.npr.org/1004/rss.xml"),
    ("DW", "https://rss.dw.com/rdf/rss-en-world"),
    ("France24", "https://www.france24.com/en/rss"),
]
GOOGLE_QUERIES = [
    "Trump speech OR tariff OR sanctions when:1h",
    "Trump says OR Trump signs OR 'Truth Social' when:1h",
    "attack OR strike OR missile OR explosion OR drone when:1h",
    "Iran OR Israel OR Gaza OR Houthi OR 'Red Sea' OR Hormuz when:1h",
    "Russia OR Ukraine OR NATO OR ceasefire OR offensive when:1h",
    "China OR Taiwan OR 'South China Sea' OR Beijing tariffs when:1h",
    "OPEC OR Saudi OR 'oil supply' OR pipeline OR refinery when:1h",
    "Fed OR Powell OR 'emergency rate' OR ECB OR 'Bank of Japan' when:1h",
] + (["Nvidia OR Apple OR Microsoft OR Amazon OR Meta OR Tesla earnings when:1h"] if assets.NASDAQ else [])
KEYWORDS = [
    "trump", "tariff", "sanction", "attack", "strike", "missile", "drone", "war", "ceasefire",
    "invasion", "iran", "israel", "gaza", "russia", "ukraine", "china", "taiwan", "opec", "oil",
    "crude", "pipeline", "hormuz", "fed ", "powell", "rate cut", "rate hike", "shutdown",
    "default", "explosion", "nuclear", "houthi", "red sea", "coup", "assassinat", "emergency",
    "treasury", "dollar", "gold",
] + (["earnings", "nvidia", "apple", "microsoft", "amazon", "tesla"] if assets.NASDAQ else []) + [
    "ecb", "bank of japan", "boj", "yen", "yuan", "saudi", "nato", "refinery",
]
# B49.1: gold's own drivers the queries above do not ask for (audit of 16 Dec: no query for central-bank gold,
# ETF flows or physical demand, bond yields, banking and credit stress, tanker and shipping disruption, or central
# banks beyond the Fed, ECB and BoJ). Their headlines pass the keyword filter through gold_lens.DRIVERS.
GOLD_QUERIES = [
    '"central bank" gold OR "gold reserves" OR "gold ETF" OR "gold demand" OR "gold imports" OR bullion when:1h',
    '"Treasury yields" OR "real yields" OR "bond market" OR "bond selloff" OR "10-year yield" when:1h',
    '"bank run" OR "credit crisis" OR contagion OR bailout OR "liquidity crisis" OR "bank collapse" when:1h',
    'tanker OR "shipping lane" OR Suez OR "Bab al-Mandab" OR "oil exports" OR "oil output" OR "LNG supply" when:1h',
    '"Bank of England" OR PBOC OR "Swiss National Bank" OR "Reserve Bank" OR "Bank of Canada" OR "rate decision" when:1h',
] if gold_lens.DISCOVERY else []

HELP = ("Commands (answered within about 10 minutes):\n"
        "/today - today's high-impact events\n/week - next 7 days\n/prices - key prices now\n"
        + ("/gold /nasdaq /oil /dollar" if assets.NASDAQ else "/gold /oil /dollar") +
        " - price and latest view\n/history CPI - past reactions for an indicator\n"
        "/digest - weekly track record\n/sources - data source status")
# the followed markets as the prompts name them (Nasdaq only while TRACK_NASDAQ is on)
TRADED = "Gold, Nasdaq 100 futures, WTI oil and the US dollar (DXY)" if assets.NASDAQ else "Gold, WTI oil and the US dollar (DXY)"
N_TRADED = "four" if assets.NASDAQ else "three"
VIEWED = assets.listing(("Nasdaq", "Gold", "Oil", "the Dollar"))
ASSET_CMDS = {cmd: name for cmd, name in {"/gold": "Gold", "/nasdaq": "Nasdaq", "/oil": "Oil (WTI)",
                                          "/dollar": "DXY"}.items() if assets.on(name)}


# ---------------------------------------------------------------- state
def load_state():
    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text())
            st.setdefault("seen", {}), st.setdefault("topics", []), st.setdefault("shock", {})
            st.setdefault("stories", []), st.setdefault("watch", [])
            st.setdefault("rings", []), st.setdefault("ring_watch", [])
            return st
        except Exception:
            pass
    return {"seen": {}, "topics": [], "shock": {}, "stories": [], "watch": [], "rings": [], "ring_watch": []}


def save_state(st):
    cutoff = (now_utc() - timedelta(days=2)).isoformat()
    st["seen"] = {k: v for k, v in st["seen"].items() if v >= cutoff}
    st["topics"] = [t for t in st["topics"] if t["t"] >= cutoff]
    open_since = (now_utc() - STORY_OPEN).isoformat()
    st["stories"] = [story for story in st.get("stories", []) if story.get("last_t", "") >= open_since]
    st["rings"] = [ring for ring in st.get("rings", []) if ring["t"] >= cutoff]
    if st.get("reconsider"):           # B49.1: an omitted gold-driver headline waits one run, never longer
        recent = _iso(now_utc() - timedelta(hours=2))
        st["reconsider"] = {h: t for h, t in st["reconsider"].items() if t >= recent}
    if st.get("b44"):
        keep_from = (now_utc() - timedelta(days=COUNT_DAYS)).astimezone(IST).strftime("%Y-%m-%d")
        st["b44"]["days"] = {day: n for day, n in st["b44"].get("days", {}).items() if day >= keep_from}
    STATE_FILE.write_text(json.dumps(st, indent=1))


# ---------------------------------------------------------------- B44 monitoring
COUNT_DAYS = 30
OLD_DAY_REBUILD = timedelta(minutes=30)    # the pre-B44 day-view cooldown, for the shadow count only


def stamp(state):
    """The B44 block of the state: when these rules first ran, and what they did each day (IST)."""
    block = state.setdefault("b44", {})
    if not block.get("since"):
        block.update({"build": B44, "since": _iso(now_utc())})
        log.info("B44 rules in force from now: story gap %d min (material bypass %s), day view cooldown %d min",
                 STORY_GAP.total_seconds() // 60, "on" if STORY_BYPASS else "off",
                 daily_bias.REBUILD.total_seconds() // 60)
    block.setdefault("days", {})
    return block


def count(state, key, n=1):
    """Add to today's B44 counter `key` (analyses performed, held, released, bypassed, day views rebuilt or not)."""
    days = stamp(state)["days"]
    today = days.setdefault(now_utc().astimezone(IST).strftime("%Y-%m-%d"), {})
    today[key] = today.get(key, 0) + n


def count_day_view(state, rebuilt, report):
    """
    The day view's B44 counters: rebuilt, and why (a release, the cooldown over, or material news, by kind);
    or held for the cooldown. "day.avoided" counts the rebuilds the pre-B44 rule (every 30 minutes while new
    alerts land) would have made meanwhile, on a shadow clock: an estimate, since those views were never built.
    Returns True when a counter changed.
    """
    if not report:
        return False                       # nothing new since the last view: nothing to count
    block, now = stamp(state), now_utc()
    if rebuilt:
        kind = "material" if "material" in report else report[0]
        count(state, f"day.rebuild:{kind}")
        for reason in report[report.index("material") + 1:] if kind == "material" else []:
            count(state, "day.bypass:" + reason.split(":")[0])
        block["day_old_clock"] = _iso(now)
        return True
    if not report[0].startswith("waiting"):
        count(state, "day.not_built")      # due, but the answer was unreadable or the call failed: kept the last
        return True
    clock = block.get("day_old_clock") or (daily_bias.load() or {}).get("built")
    if not clock or now - datetime.fromisoformat(clock) >= OLD_DAY_REBUILD:
        count(state, "day.avoided")
        block["day_old_clock"] = _iso(now)
        return True
    return False


UNLISTED_SAMPLE = 40


def stamp_b49(state):
    """B49's timestamps, kept apart: first run, shadow filtering first on, production filtering first on.
    Returns True when one was set."""
    block = state.setdefault("b49", {})
    now, set_one = _iso(now_utc()), False
    for key, wanted in (("since", True), ("shadow_since", gold_lens.FILTER == "shadow"),
                        ("filter_since", gold_lens.FILTER == "on")):
        if wanted and not block.get(key):
            block[key] = now
            set_one = True
    if set_one:
        block["build"] = gold_lens.VERSION
        log.info("B49 stamps: %s (gold scoring %s, filter %s, release filter %s)", block,
                 "on" if gold_lens.SCORING else "off", gold_lens.FILTER, gold_lens.RELEASE_FILTER)
    return set_one


def _today_count(state, key):
    return stamp(state)["days"].get(now_utc().astimezone(IST).strftime("%Y-%m-%d"), {}).get(key, 0)


def _change(info):
    """The scorer's change class, or None when it gave none or an unknown one (then the pre-B44 gap applies)."""
    change = str(info.get("change") or "").strip().lower()
    return change if change in MATERIAL_CHANGES + ROUTINE_CHANGES else None


# ---------------------------------------------------------------- Telegram commands
def answer(cmd, arg):
    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/today":
        today = now_utc().astimezone(IST).date()
        evs = sorted((e for e in load_events() if e["_when"].astimezone(IST).date() == today), key=lambda e: e["_when"])
        if not evs:
            return "No high-impact events today."
        return "TODAY (IST)\n" + "\n".join(
            f"{e['_when'].astimezone(IST):%H:%M} {e['title']} ({e['country']}) | fc {e.get('forecast') or 'n/a'} | prev {e.get('previous') or 'n/a'}"
            for e in evs)
    if cmd == "/week":
        from weekly_preview import week_text
        return "NEXT 7 DAYS (IST)\n\n" + week_text()
    if cmd == "/prices":
        return fmt_prices(price_snapshot(now_utc()), False, only=mem.CORE)
    if cmd in ASSET_CMDS:
        asset = ASSET_CMDS[cmd]
        out = fmt_prices(price_snapshot(now_utc()), False, only=[asset])
        lv = mem.latest_view(asset)
        if lv:
            r, d = lv
            out += f"\nLatest view: {d} ({r['title'][:50]}, {r['t'][:10]})"
        return out
    if cmd == "/history":
        titles = mem.history_titles()
        hit = next((t for t in titles if arg and arg.lower() in t.lower()), None)
        if not hit:
            return "Usage: /history CPI\nKnown: " + ", ".join(titles)
        outs = mem._load(mem.OUTCOMES, {})
        recent = "\n".join("- " + mem._fmt(r, outs) for r in mem._scheduled_match(hit)[:3])
        return (hit + "\n" + "\n".join(mem.typical_reaction(hit)) + "\n\nMost recent:\n" + recent)[:3800]
    if cmd == "/digest":
        return mem.weekly_digest()
    if cmd == "/sources":
        return data_hub.status_text()
    return "Unknown command.\n" + HELP


def handle_commands(state):
    if not (TELEGRAM_ON and TG_TOKEN):      # commands arrive through Telegram, so they sleep with it
        return False
    allowed = {str(c) for c in RECIPIENTS}
    try:
        r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                         params={"offset": state.get("tg_offset", 0), "timeout": 0}, timeout=20)
        r.raise_for_status()
        updates = r.json().get("result", [])
    except Exception as ex:
        log.warning("getUpdates failed: %s", str(ex)[:80])
        return False
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat = str((msg.get("chat") or {}).get("id", ""))
        if not text.startswith("/") or chat not in allowed:
            continue  # only people on your recipient list can use the bot
        cmd, _, arg = text.partition(" ")
        try:
            reply = answer(cmd.split("@")[0].lower(), arg.strip())
        except Exception as ex:
            reply = f"Sorry, that failed: {str(ex)[:80]}"
        telegram(reply, chat_ids=[chat])
    return bool(updates)


# ---------------------------------------------------------------- headlines
def norm(title):
    t = re.sub(r"\s+-\s+[^-]{2,40}$", "", title)  # drop trailing " - Source" (Google News)
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


def parse_feed(source, url, params=None):
    out = []
    try:
        r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception as ex:
        log.warning("feed failed %s: %s", source, str(ex)[:80])
        return out
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            continue
        if title:
            out.append({"source": source, "title": title, "link": link, "pub": pub})
    return out


def fresh_headlines(state):
    items = []
    for name, url in FEEDS:
        items += parse_feed(name, url)
    for q in GOOGLE_QUERIES + GOLD_QUERIES:
        items += parse_feed("Google News", "https://news.google.com/rss/search",
                            {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    cutoff = now_utc() - timedelta(minutes=MAX_AGE_MIN)
    recent = [it for it in items if it["pub"] >= cutoff]
    matched = [it for it in recent if any(k in it["title"].lower() + " " for k in KEYWORDS)
               or (gold_lens.DISCOVERY and gold_lens.driver_hit(it["title"]))]
    picked, keys = [], set()
    for it in matched:
        h = hashlib.md5(norm(it["title"]).encode()).hexdigest()
        if h in state["seen"] or h in keys:
            continue
        it["h"] = h
        keys.add(h)
        picked.append(it)
    log.info("headlines: %d fetched, %d from the last %d min, %d match market keywords, %d new",
             len(items), len(recent), MAX_AGE_MIN, len(matched), len(picked))
    return cap_headlines(state, picked)


def cap_headlines(state, picked):
    """
    At most HEADLINES_PER_RUN headlines for this run's scoring call; the rest wait for the next run (they are not
    marked seen). B48 cut in feed order, so the last queries (the Fed and central banks among them) lost out on
    every busy run - and on 15-16 Dec every run was full. B49.1 (GOLD_DISCOVERY=on): gold-driver headlines first,
    then protected subjects, then the rest; oldest first within each, and each run a headline waits moves it up a
    tier, so nothing starves before it ages out. The chosen ones keep their feed order in the prompt.
    """
    deferred = state.setdefault("deferred", {})
    if len(picked) <= HEADLINES_PER_RUN or not gold_lens.DISCOVERY:
        chosen = picked[:HEADLINES_PER_RUN]
    else:
        def rank(n_item):
            n, item = n_item
            waited = (deferred.get(item["h"]) or {}).get("n", 0)
            return max(0, gold_lens.priority(item["title"]) - waited), item["pub"], n
        keep = {n for n, _ in sorted(enumerate(picked), key=rank)[:HEADLINES_PER_RUN]}
        chosen = [item for n, item in enumerate(picked) if n in keep]
    chosen_h = {item["h"] for item in chosen}
    now = _iso(now_utc())
    for item in picked:
        if item["h"] in chosen_h:
            deferred.pop(item["h"], None)
            continue
        entry = deferred.setdefault(item["h"], {"t": now, "n": 0, "p": gold_lens.priority(item["title"])})
        entry["n"] += 1
        if entry["p"] == 0:
            entry["title"] = item["title"][:100]
    if len(picked) > len(chosen):
        count(state, "discovery.cut", len(picked) - len(chosen))
        log.info("%d new headlines over the cap of %d wait for the next run (gold drivers went first)",
                 len(picked) - len(chosen), HEADLINES_PER_RUN)
    return chosen


def _age_out_deferred(state):
    """Headlines that waited at the cap and were never scored (gone from the feeds or past MAX_AGE_MIN): counted,
    and the gold-driver ones logged in the shadow log so a missed development can be found."""
    deferred = state.get("deferred") or {}
    limit = _iso(now_utc() - timedelta(minutes=MAX_AGE_MIN + 15))
    lost = [h for h, entry in deferred.items() if entry["t"] < limit and h not in state["seen"]]
    for h in [h for h, entry in deferred.items() if entry["t"] < limit]:
        entry = deferred.pop(h)
        if h in lost:
            count(state, "discovery.aged_out")
            if entry.get("p") == 0:
                count(state, "discovery.aged_out_driver")
                gold_lens.record([{"t": _iso(now_utc()), "title": entry.get("title"), "verdict": "aged_out",
                                   "why": f"waited {entry['n']} run(s) at the headline cap, never scored",
                                   "mode": gold_lens.FILTER}])
    return bool(lost)


# ---------------------------------------------------------------- AI
def open_stories(state, now=None):
    """Stories alerted in the last STORY_OPEN hours, newest first."""
    since = ((now or now_utc()) - STORY_OPEN).isoformat()
    return sorted((st for st in state.get("stories", []) if st.get("last_t", "") >= since),
                  key=lambda st: st["last_t"], reverse=True)


TOLD = 4    # headlines already reported per open story that the scorer is shown


def _story_line(story):
    """
    An open story as the scorer sees it: its label and the last few headlines already reported on it.

    It used to see only the latest headline, so the same event reported again by another outlet
    ("Trump signs trade deal with India", five times on 15 Dec) looked new and was alerted again.
    """
    seen = [(t["t"], t["title"]) for t in story.get("told") or []]
    seen += [(u["t"], u["title"]) for u in story.get("updates") or []]
    if story.get("title") and story["title"] not in [title for _, title in seen]:
        seen.append((story.get("alerted_t") or story.get("last_t") or "", story["title"]))
    recent = sorted(seen, key=lambda pair: pair[0])[-TOLD:]
    told = " | ".join(f"{datetime.fromisoformat(t).astimezone(IST):%H:%M} {title.rsplit(' - ', 1)[0][:80]}" if t
                      else title.rsplit(" - ", 1)[0][:80] for t, title in recent)
    return f"{story['id']}: {story['topic']} - already reported: {told}"


def score(items, state):
    """
    Score the new headlines, link each to an open story, and say whether it adds a new fact and what
    kind of change it is (B44: "change" decides whether a follow-up waits for the story's gap or goes now).

    One call does all of it, so following a story costs nothing extra. Only headlines scoring
    SCORED_FROM or more come back: listing every irrelevant one was most of the output, and output
    is the expensive part of the bill.

    B49.1: gold-driver headlines are marked "!" and must come back with an explicit gold verdict (item["_must"]).
    """
    for n in gold_lens.must_list(items):
        items[n]["_must"] = True
    txt = gemini_client.generate(_score_prompt(items, state), role="score", grounded=False, timeout=90)
    if "[" not in txt:
        return []
    return json.loads(txt[txt.index("["): txt.rindex("]") + 1])


def baseline_score(items, state):
    """B49.1 shadow check: the same headlines through the B48 scoring prompt exactly (no gold fields, no marks), so
    the any-market score the B49 prompt produces can be compared with a genuine B48 one. Never used for alerts."""
    txt = gemini_client.generate(_score_prompt(items, state, gold=False), role="score", grounded=False, timeout=90)
    if "[" not in txt:
        return []
    return json.loads(txt[txt.index("["): txt.rindex("]") + 1])


def _score_prompt(items, state, gold=None):
    """The scoring prompt; gold=False is the B48 prompt exactly."""
    gold = gold_lens.SCORING if gold is None else gold
    stories = open_stories(state)
    listed = "\n".join(_story_line(st) for st in stories) or "none"
    lines = "\n".join(f"{i}. {'! ' if gold and it.get('_must') else ''}[{it['source']}] {it['title']}"
                      for i, it in enumerate(items))
    return f"""You triage breaking news for a trader of {TRADED}.
Score each headline 1-10 for how much it will move THOSE {N_TRADED.upper()} by itself in the next hours. Most headlines,
even big human stories, are 1-5: a trader is alerted only when one of the {N_TRADED} is likely to move on it.
10 = rare: a new war front or direct strike between major powers, closure of Hormuz or a major oil facility hit,
an unscheduled Fed move, a sweeping new US tariff on a major economy.
8-9 = a confirmed event that changes oil supply, US rates or global risk appetite now: an attack on tankers, ports or
oil and gas facilities, an official sanction or tariff decision on a major economy, a policy change from the Fed chair
or the US president.
7 = the same kind of event but smaller, partial or not yet confirmed.
Score 5 or less, never higher:
- disasters, accidents and attacks that do not hit oil, gas or shipping supply (mines, earthquakes, plant fires, local strikes);
- company deals, purchases and investment pledges; a trade deal said to be "close" or "progressing";
- price reports and market wraps ("oil rebounds", "gold slides"): the move already happened;
- previews, "what to watch", meetings scheduled, someone arriving, polls, opinion and analysis pieces;
- another casualty count or claim in a conflict already open below, unless it is a new kind of escalation.

Open stories (already alerted or being watched):
{listed}

A story is the wider situation (for example "Iran-US conflict", "Russia-Ukraine war", "US-China trade"), not each
incident: link every headline that is part of the same conflict, negotiation or crisis as an open story by setting
"story" to its id (for example "S3"); else null. New headlines on the same new event must get the exact same "topic".
For linked headlines set "new_fact": true only for a NEW kind of development: a new target or front, a first strike
by a new party, an official decision, a confirmed hit on oil or shipping supply, a ceasefire or talks breaking down
or agreed. Set it false for more strikes of the kind already reported, denials, claims, reactions, commentary,
recaps and repeats from other outlets. Compare with the headlines already reported under the story: the same event
told again - another outlet, a new detail, the formal signing of a deal already announced, a ceasefire already
reported being confirmed - is not a new fact.
For linked headlines also set "change" to what it adds to the story, whatever new_fact says: "repeat" (the same
event told again: reworded, another outlet, a recap, a reaction), "detail" (a small new detail that does not change
the picture), "escalation", "de-escalation", "contradiction" (it denies, reverses or contradicts what was reported),
"official" (an official decision or confirmation replacing reports or claims), "figures" (new numbers that size the
event: barrels, rates, amounts, a tariff level) or "policy" (a change of government or central-bank policy).
"change" never changes the score. For headlines not linked to a story set it to null.
{gold_lens.prompt_block(gold)}
Headlines:
{lines}

Return ONLY a JSON array, {gold_lens.listing_rule(SCORED_FROM, gold)}. For a score of
7 or more, "why" names the asset and how it moves it, in at most 8 words:
[{{"id":0,"score":8,"topic":"short story label, max 6 words","story":null,"new_fact":false,"change":null,"why":"oil: tankers hit near Hormuz"{gold_lens.example_fields(gold)}}}]"""


def breaking_prompt(it, snap, hist, ctx="", story=""):
    return f"""{SYSTEM_RULES}

BREAKING headline ({it['source']}, {it['pub'].astimezone(IST):%d %b %H:%M} IST): {it['title']}
{story}

Market now:
{fmt_prices(snap, True, "since headline")}

{hist}

{ctx}
{gold_lens.lens()}
Use live search to verify this is real and confirmed (not a rumour) and to find the latest facts. Then work through these points and give ONLY the final answer in the format of item 5:
1) What happened (confirmed facts only; say clearly if unconfirmed).
2) Why it matters: likely direction bias for {VIEWED} (with yields), and the reason (safe haven, supply risk, rates).
3) Whether the moves so far fit the news or look like noise.
4) What to watch next and what would flip this view.
5) {mem.BIAS_INSTR}"""


def shock_prompt(moves, snap, hist, ctx=""):
    return f"""{SYSTEM_RULES}

Unusual price moves in the last 15 minutes with NO scheduled economic release:
{moves}

Market now:
{fmt_prices(snap, False)}

{hist}

{ctx}
{gold_lens.lens()}
Use live search to find what is driving this right now (news, speeches, geopolitical events, data, flows).
Work through these points, then give ONLY the final answer in the format of item 4:
1) Most likely cause, with confidence level and sources you found; if you cannot find a cause, say so plainly.
2) Whether the moves look connected (safe-haven, risk-off, oil-driven, dollar-driven).
3) View and risks for {VIEWED}, and what to watch next.
4) {mem.BIAS_INSTR}"""


# ---------------------------------------------------------------- shocks
def detect_shocks(state):
    hits = []
    now = now_utc()
    for name, (sym, thr) in SHOCKS.items():
        last_sent = state["shock"].get(name)
        if last_sent and datetime.fromisoformat(last_sent) > now - timedelta(minutes=SHOCK_COOLDOWN_MIN):
            continue
        try:
            close = yf.Ticker(sym).history(period="1d", interval="1m")["Close"].dropna()
            last_ts = close.index[-1]
            if last_ts < now - timedelta(minutes=10):
                continue  # market closed / stale data
            ref = close[close.index <= last_ts - timedelta(minutes=15)]
            if ref.empty:
                continue
            switch = 1.0
            if sym in rolls.ROLLING and rolls.in_window(sym, now):
                # in a roll window, part of the move may be the switch to the next contract, not news
                switch = rolls.factor(sym, close, ref.index[-1], last_ts)
            move = (float(close.iloc[-1]) / switch / float(ref.iloc[-1]) - 1) * 100
            if abs(move) >= thr:
                hits.append((name, move))
        except Exception as ex:
            log.warning("shock check failed %s: %s", name, str(ex)[:60])
    return hits


def near_scheduled_event():
    now = now_utc()
    try:
        for ev in load_events():
            d = (ev["_when"] - now).total_seconds() / 60
            if -30 <= d <= 20:
                return True
    except Exception:
        pass
    return False


def send_chart(mark, caption):
    """Off by default. Set the repo variable SEND_CHART to 1 to get the price chart after an alert again."""
    if os.getenv("SEND_CHART") != "1":
        return
    try:
        import bot_chart
        telegram_photo(bot_chart.make_chart(mark), caption)
    except Exception as error:
        log.warning("chart failed: %s", str(error)[:80])


# ---------------------------------------------------------------- breaking headlines
def gold_triage(state, ranked, items):
    """
    B49: the gold verdict on each scored headline (gold_lens.decide), logged in gold_shadow.jsonl with what the
    previous rule did. GOLD_FILTER=on uses the gold value; shadow (default) and off keep the previous score, so
    production is unchanged until the shadow evidence is reviewed. Returns the ranked list the rest of the run uses.

    B49.1: each logged decision carries its discovery delay ("lag", minutes from publication to scoring), the
    priority tier, and the path the old and the new value give ("now", "watch", "note", "none") - the latency side
    of a decision. A gold-driver headline the scorer was told to judge ("!") but left out is "omitted": it is NOT
    marked seen, so the next run's existing scoring call judges it again (no extra call); omitted twice, it is
    logged as such and let go. Other protected-subject headlines below the listing bar keep the daily sample.
    """
    count(state, "gold.evaluated", len(items))
    entries, out, listed = [], [], set()
    now = now_utc()
    for old, info, headline in ranked:
        listed.add(id(headline))
        value, verdict, why = gold_lens.decide(old, info, headline["title"], THRESHOLD)
        g, status, problem = gold_lens.check(info)
        g = g or {}
        count(state, f"gold.{verdict}")
        count(state, f"gold.rel:{g.get('g') or status}")
        if g.get("p"):
            count(state, "gold.protected")
        if headline.get("_must"):
            count(state, "gold.must_listed")
        low = old < NOTED and (g.get("gs") or 0) < NOTED
        if verdict in ("same", "irrelevant") and low and not (headline.get("_must") and
                                                              _today_count(state, "gold.must_low_kept") < UNLISTED_SAMPLE):
            out.append((old, info, headline))       # low on both and no difference: counted, not logged
            continue
        if verdict in ("same", "irrelevant") and low:
            count(state, "gold.must_low_kept")      # a sample of explicit low verdicts on gold-driver headlines
        entries.append({"t": _iso(now), "pub": _iso(headline["pub"]), "lag": _lag(headline, now),
                        "title": headline["title"][:160], "src": headline.get("source"), "old": old,
                        "gs": g.get("gs"), "g": g.get("g"), "ch": g.get("ch"), "p": g.get("p"), "x": g.get("x"),
                        "status": status, "problem": problem, "kw": gold_lens.protected_hit(headline["title"]),
                        "tier": gold_lens.priority(headline["title"]), "must": bool(headline.get("_must")),
                        "story": info.get("story"), "nf": info.get("new_fact"), "chg": info.get("change"),
                        "verdict": verdict, "why": why, "value": value,
                        "path_old": gold_lens.path(old, THRESHOLD, NEW_STORY_ALERT),
                        "path_new": gold_lens.path(value, THRESHOLD, NEW_STORY_ALERT),
                        "used": value if gold_lens.FILTER == "on" else old, "mode": gold_lens.FILTER})
        if gold_lens.FILTER == "on" and value != old:
            info["score_any"] = old       # the record keeps both: "score" is the gold value it was judged on
            info["score"] = value
            out.append((value, info, headline))
        else:
            out.append((old, info, headline))
    retry = state.setdefault("reconsider", {})
    for item in items:
        if id(item) in listed:
            continue
        if item.get("_must"):
            again = item.get("h") in retry
            count(state, "gold.omitted_twice" if again else "gold.omitted")
            entries.append({"t": _iso(now), "pub": _iso(item["pub"]), "lag": _lag(item, now),
                            "title": item["title"][:160], "src": item.get("source"), "old": None, "must": True,
                            "kw": gold_lens.protected_hit(item["title"]), "tier": 0,
                            "verdict": "omitted_twice" if again else "omitted",
                            "why": ("left out again: let go" if again else
                                    "told to judge it, left out: judged again in the next run's scoring call"),
                            "mode": gold_lens.FILTER})
            if again:
                retry.pop(item.get("h"), None)
            elif item.get("h"):
                retry[item["h"]] = _iso(now)
                item["_retry"] = True                  # scan_headlines leaves it unseen for one more run
            continue
        # Protected-subject headlines below the listing bar on BOTH scores: dropped before B49 too, so they are not
        # a B49 difference. Counted, and a sample of UNLISTED_SAMPLE a day kept for spot checks.
        hit = gold_lens.protected_hit(item["title"])
        if hit:
            count(state, "gold.unlisted_protected")
            if _today_count(state, "gold.unlisted_kept") < UNLISTED_SAMPLE:
                count(state, "gold.unlisted_kept")
                entries.append({"t": _iso(now), "pub": _iso(item["pub"]), "lag": _lag(item, now),
                                "title": item["title"][:160], "src": item.get("source"), "old": None, "kw": hit,
                                "tier": gold_lens.priority(item["title"]), "verdict": "unlisted",
                                "why": "below the listing bar on both scores (not confirmed irrelevant)",
                                "mode": gold_lens.FILTER})
    for item in items:
        count(state, "gold.lag:" + _lag_bucket(_lag(item, now)))
    gold_lens.record(entries)
    return sorted(out, key=lambda entry: -entry[0])


def _lag(item, now):
    """Minutes from the headline's publication to its scoring: the discovery delay."""
    return max(0, round((now - item["pub"]).total_seconds() / 60))


def _lag_bucket(minutes):
    return "0-10" if minutes < 10 else "10-20" if minutes < 20 else "20-30" if minutes < 30 else "30+"


def _baseline_due(state):
    """One B48-prompt baseline call an hour, at most 24 a day, only while GOLD_FILTER is in shadow."""
    if not gold_lens.BASELINE or gold_lens.FILTER != "shadow":
        return False
    last = (state.get("b49") or {}).get("baseline_t")
    return (not last or now_utc() - datetime.fromisoformat(last) >= timedelta(minutes=60)) \
        and _today_count(state, "baseline.calls") < 24


def _baseline_sample(state, items, ranked):
    """
    Compare this run's any-market scores (B49 prompt) with the B48 prompt on the same headlines. Counts how often
    they differ and cross the alert bar; logs the crossings and the headlines B48 would keep that B49 left out
    ("omitted by the new scorer"). Never changes the run; a failure is only logged.
    """
    state.setdefault("b49", {})["baseline_t"] = _iso(now_utc())
    count(state, "baseline.calls")
    try:
        b48 = {info["id"]: int(info.get("score") or 0) for info in baseline_score(items, state)
               if isinstance(info, dict) and isinstance(info.get("id"), int) and 0 <= info["id"] < len(items)}
    except Exception as error:
        count(state, "baseline.failed")
        log.warning("B48 baseline sample failed: %s", str(error)[:120])
        return
    b49 = {}
    for _, info, headline in ranked:
        b49[next(n for n, item in enumerate(items) if item is headline)] = int(info.get("score_any", info.get("score")) or 0)
    entries = []
    for n, item in enumerate(items):
        old, new = b48.get(n, 0), b49.get(n, 0)      # 0 = not listed (under SCORED_FROM)
        count(state, "baseline.items")
        if old == new or (old < SCORED_FROM and new < SCORED_FROM):
            continue
        count(state, "baseline.differ")
        crossed = (old >= THRESHOLD) != (new >= THRESHOLD)
        omitted = old >= NOTED and new < SCORED_FROM
        if crossed:
            count(state, "baseline.crossed_up" if new > old else "baseline.crossed_down")
        if omitted:
            count(state, "baseline.omitted")
        if crossed or omitted:
            entries.append({"t": _iso(now_utc()), "title": item["title"][:160], "verdict": "baseline",
                            "b48": old or None, "b49": new or None, "why": ("B49 prompt left out a headline B48 "
                            "kept" if omitted else "the alert bar crossed between the prompts"),
                            "mode": gold_lens.FILTER})
    gold_lens.record(entries)


def _rank_headlines(scores, items):
    """[(score, score_info, headline)] from the AI scores, best first. Ignores ids that do not match a headline."""
    ranked = [(int(info.get("score") or 0), info, items[info["id"]]) for info in scores
              if isinstance(info, dict) and isinstance(info.get("id"), int) and 0 <= info["id"] < len(items)]
    return sorted(ranked, key=lambda entry: -entry[0])


def _iso(when):
    return when.astimezone(timezone.utc).isoformat(timespec="minutes")


def _note(entries):
    """Keep headlines that mattered but did not alert, so the analysis memory and the app see them."""
    if not entries:
        return
    try:
        mem.log_news(entries)
    except Exception as error:                     # the memory is a nice-to-have; never let it stop an alert
        log.warning("could not keep the news log: %s", str(error)[:100])


def _news_entry(headline, value, topic, note=None, story=None):
    entry = {"t": _iso(headline["pub"]), "title": headline["title"], "source": headline.get("source"),
             "score": value, "topic": topic}
    if note:
        entry["note"] = note
    if story:
        entry["story"] = story
    return entry


# ---------------------------------------------------------------- stories
def _new_story(state, headline, value, topic, status):
    state["story_n"] = state.get("story_n", 0) + 1
    story = {"id": f"S{state['story_n']}", "topic": topic or headline["title"][:40], "status": status,
             "first_t": _iso(now_utc()), "last_t": _iso(now_utc()), "score": value,
             "title": headline["title"], "source": headline.get("source"), "record_id": None, "updates": []}
    state["stories"].append(story)
    return story


def _add_update(story, headline, value, note=None, pending=False, change=None):
    """
    A later headline on a story that does not get its own analysis.

    It is not dropped: it is kept on the story, shown under the alert in the app, and handed to the
    next analysis of this story, so a later call is made knowing everything reported in between.
    `pending`: it came in the same run as the headline about to be analysed, so it is given to that
    analysis and kept under the alert that comes out of it, not under the one before.
    """
    update = {"t": _iso(headline["pub"]), "title": headline["title"], "source": headline.get("source"), "score": value}
    if note:
        update["note"] = note
    if change:
        update["change"] = change     # B44: what the scorer said it adds (repeat, detail, ...), for the review
    if any(u["title"] == update["title"] for u in story["updates"]):
        return
    if pending:
        update["pending"] = True
    story["updates"] = (story["updates"] + [update])[-12:]
    story["last_t"] = _iso(now_utc())
    if story.get("record_id") and not pending:
        try:
            mem.add_update(story["record_id"], update)
        except Exception as error:
            log.warning("could not add the update to the alert: %s", str(error)[:100])


def story_block(story, confirmed=None):
    """What the analysis is told about the story this headline belongs to."""
    lines = []
    if story and story.get("record_id"):
        record = mem.find(story["record_id"]) or {}
        calls = ", ".join(f"{mem._short(a)} {w}" for a, w in (record.get("bias") or {}).items())
        when = datetime.fromisoformat(record["t"]).astimezone(IST) if record.get("t") else None
        lines.append(f"THIS IS A NEW DEVELOPMENT IN A STORY ALREADY ALERTED"
                     + (f" at {when:%H:%M} IST" if when else "") + f": {story['title']}"
                     + (f". Your call then: {calls}." if calls else "."))
    elif story:
        lines.append(f"First reported at {datetime.fromisoformat(story['first_t']).astimezone(IST):%H:%M} IST: {story['title']}")
    if story and story.get("updates"):
        lines.append("Reported since, not analysed on their own: " + " | ".join(
            f"{datetime.fromisoformat(u['t']).astimezone(IST):%H:%M} {u['title']} ({u.get('source') or '?'}"
        + (f", {u['note']})" if u.get("note") else ")")
            for u in story["updates"][-8:]))
    if confirmed:
        lines.append("Markets reacted after the headline: " + ", ".join(f"{name} {move:+.2f}%" for name, move in confirmed.items()))
    if story and story.get("record_id"):
        lines.append("Say in CHANGED what this adds to that call, and whether the call still holds.")
    return "\n".join(lines)


# ---------------------------------------------------------------- market confirmation
def market_check(published, closes=None):
    """
    Has the market reacted since a headline? Returns (state, moves).

    state is "confirmed" (some asset moved past its CONFIRM_MOVE since the headline), "quiet" (open
    but no such move), "closed" (no fresh price on any asset: weekend or the daily break) or
    "unknown" (no prices at all). Read from the prices themselves, not from a trading calendar.
    The move is measured from 5 minutes before the headline, because the timestamp on a feed often
    lags the first report and the market can move first. What counts is the move net of the trend
    before it (the same length of time before the headline): on a day oil is already climbing on
    another story, a headline that oil simply keeps climbing through is not confirmed by it.
    """
    start = published - timedelta(minutes=5)
    moves, fresh, readable = {}, False, False
    for name, (symbol, _) in CONFIRM_MOVE.items():
        try:
            if closes is not None and symbol in closes:
                close = closes[symbol]
            else:
                close = yf.Ticker(symbol).history(period="2d", interval="1m")["Close"].dropna()
                if closes is not None:
                    closes[symbol] = close        # read once per run when several headlines are checked
            if close.empty:
                continue
            readable = True
            last = close.index[-1]
            if now_utc() - last.to_pydatetime() <= QUOTE_DELAY:
                fresh = True
            before = close[close.index <= start]
            if not len(before):
                continue
            found = rolls.jumps(symbol, close) if symbol in rolls.ROLLING else []   # a contract switch is not a reaction
            move = float(close.iloc[-1]) / float(before.iloc[-1]) / rolls.factor(symbol, None, before.index[-1], last, found)
            earlier = close[close.index <= before.index[-1] - (last - before.index[-1])]
            trend = (float(before.iloc[-1]) / float(earlier.iloc[-1])
                     / rolls.factor(symbol, None, earlier.index[-1], before.index[-1], found)) if len(earlier) else 1.0
            moves[name] = (round((move - 1) * 100, 2), round((trend - 1) * 100, 2))
        except Exception as error:
            log.warning("no prices for %s: %s", name, str(error)[:80])
    if not readable:
        return "unknown", {}
    if not fresh:
        return "closed", {}
    confirmed = {n: m for n, (m, t) in moves.items()
                 if abs(m) >= CONFIRM_MOVE[n][1] and abs(m - t) >= CONFIRM_MOVE[n][1]}
    return ("confirmed", confirmed) if confirmed else ("quiet", {n: m for n, (m, _) in moves.items()})


def _headline_from(entry):
    return {"title": entry["title"], "source": entry.get("source"), "link": entry.get("link", ""),
            "pub": datetime.fromisoformat(entry["pub"])}


def _watch(state, story, headline, value, escalation=False, force=False, tries=0, not_before=None, info=None):
    entry = {"story": story["id"], "title": headline["title"], "source": headline.get("source"),
             "link": headline.get("link", ""), "pub": headline["pub"].astimezone(timezone.utc).isoformat(),
             "score": value, "escalation": escalation, "force": force,
             "until": _iso(now_utc() + WATCH_FOR), "seen_open": False, "after": story.get("record_id")}
    if tries:
        entry["tries"] = tries
    if not_before:
        entry["not_before"] = not_before
    held_t = (info or {}).get("held_t") or (_iso(now_utc()) if not_before else None)
    if held_t:
        entry["held_t"] = held_t            # when it was first held for its story's gap (B44)
    for key in ("change", "new_fact"):      # B44: kept so a held or watched headline is judged as it was scored
        if (info or {}).get(key) is not None:
            entry[key] = info[key]
    state["watch"].append(entry)


# ---------------------------------------------------------------- deciding
SAME_EVENT_WORDS = 3    # new headlines in one batch sharing this many words (outlet name left out) are one event


def _words(text):
    return {w.rstrip("s") for w in mem._tok(text)}


def _same_event(headline, topic, stories):
    """
    A story opened earlier in this same batch that this headline reports too, or None.

    The scorer labels each headline on its own, so two outlets on one event can come back with two
    labels ("Kuwait neutralises incoming drone attacks", "Kuwait air defences repel drone attacks")
    and went out as two alerts. Within one batch - minutes apart - several shared words mean one event.
    Across runs the scorer links them itself, from the list of open stories it is given.
    """
    words = _words(topic + " " + headline["title"].rsplit(" - ", 1)[0])
    best, most = None, SAME_EVENT_WORDS - 1
    for story in stories:
        shared = len(words & _words(story["topic"] + " " + story["title"].rsplit(" - ", 1)[0]))
        if shared > most:
            best, most = story, shared
    return best


def _classify(state, ranked):
    """
    Decide what each scored headline gets. Returns [(story, info, headline, confirmed)] to analyse now.

    A new story at 8+ is analysed at once. A new story at 7 is analysed at once when the market has
    already reacted or is shut (nothing to confirm with), and otherwise watched for up to an hour.
    A later headline on an alerted story is analysed again only when it adds a new fact and is
    itself an 8+ (or a 7 the market confirms); anything else on that story becomes an update.
    """
    stories = {story["id"]: story for story in state["stories"]}
    now_sending, new_by_topic, news, updates = [], {}, [], []
    for value, info, headline in ranked:
        if value < SCORED_FROM:
            continue
        info["change"] = _change(info)
        topic = str(info.get("topic") or headline["title"][:40])
        story = stories.get(str(info.get("story") or ""))
        if story is None:                      # two outlets on one new story in the same batch
            story = new_by_topic.get(topic.lower()) or _same_event(headline, topic, new_by_topic.values())
            if story is not None:
                _add_update(story, headline, value, pending=True)
                continue
        if story is not None:
            fresh_fact = bool(info.get("new_fact"))
            if story["status"] == "alerted" and fresh_fact and value >= NEW_STORY_ALERT:
                now_sending.append((story, info, headline, None))
            elif story["status"] == "alerted" and fresh_fact and value >= THRESHOLD:
                _watch(state, story, headline, value, escalation=True, info=info)
            elif story["status"] != "alerted" and value >= NEW_STORY_ALERT:
                now_sending.append((story, info, headline, None))
            else:
                updates.append((story, headline, value, info.get("change")))
            continue
        if value >= NEW_STORY_ALERT:
            story = _new_story(state, headline, value, topic, "new")
            new_by_topic[topic.lower()] = story
            now_sending.append((story, info, headline, None))
        elif value >= THRESHOLD:
            story = _new_story(state, headline, value, topic, "watch")
            new_by_topic[topic.lower()] = story
            _watch(state, story, headline, value)
        elif value >= NOTED:
            news.append(_news_entry(headline, value, topic))
    _note(news)
    # one analysis per story per run: the best headline; the others on it become updates
    best = {}
    for entry in sorted(now_sending, key=lambda e: -int(e[1].get("score") or 0)):
        if entry[0]["id"] in best:
            _add_update(entry[0], entry[2], int(entry[1].get("score") or 0), pending=True, change=entry[1].get("change"))
            count(state, "story.folded")
        else:
            best[entry[0]["id"]] = entry
    # an update on a story analysed in this same run goes to that analysis and under its alert
    for story, headline, value, change in updates:
        _add_update(story, headline, value, pending=story["id"] in best, change=change)
        count(state, f"story.update:{change or 'unclassified'}")
    return list(best.values())


def _check_watch(state):
    """Headlines waiting for the market: [(story, info, headline, confirmed)] ready to analyse now."""
    stories = {story["id"]: story for story in state["stories"]}
    ready, keep, closes = [], [], {}
    for entry in state["watch"]:
        story = stories.get(entry["story"])
        if story is None:
            continue
        headline = _headline_from(entry)
        info = {"score": entry["score"], "topic": story["topic"], "tries": entry.get("tries", 0)}
        info.update({key: entry[key] for key in ("change", "new_fact", "held_t") if entry.get(key) is not None})
        if entry.get("force"):
            held = entry.get("not_before")
            # a headline held for its story's gap is judged late from the end of the gap, not from when it was
            # published: the wait was ours, and a held development is analysed in the end, never dropped (B44)
            late_from = max(headline["pub"], datetime.fromisoformat(held)) if held else headline["pub"]
            if now_utc() - late_from > TOO_LATE:
                log.info("'%s' waited too long to be worth an analysis; noted", entry["title"][:60])
                count(state, "story.too_late")
                if story.get("record_id"):
                    _add_update(story, headline, entry["score"], "held, then too old to analyse")
                else:
                    _note([_news_entry(headline, entry["score"], story["topic"], "too old to analyse", story["id"])])
            elif held and _iso(now_utc()) < held:
                # held for the gap: it goes before the end if the market is already moving on it (B44; prices
                # are read once per run for all held and watched headlines, no AI)
                verdict, moves = market_check(headline["pub"], closes) if STORY_BYPASS else ("off", {})
                if verdict == "confirmed":
                    log.info("market moving on held '%s' (%s): analysed before the end of the gap", entry["title"][:60], moves)
                    ready.append((story, info, headline, moves))
                else:
                    keep.append(entry)
            else:
                if held:
                    count(state, "story.released")      # the gap ended: analysed with no new headline needed
                ready.append((story, info, headline, None))
            continue
        if story.get("record_id") != entry.get("after"):     # the story was analysed since: this is now an update
            _add_update(story, headline, entry["score"], change=entry.get("change"))
            continue
        verdict, moves = market_check(headline["pub"], closes)
        if verdict == "confirmed":
            log.info("market confirmed '%s': %s", entry["title"][:60], moves)
            ready.append((story, info, headline, moves))
        elif verdict in ("closed", "unknown") and not entry.get("seen_open"):
            # nothing to confirm with: weekend, the daily break, or no prices. It goes out as before.
            log.info("markets shut or unreadable (%s); '%s' goes out without waiting", verdict, entry["title"][:60])
            ready.append((story, info, headline, None))
        elif _iso(now_utc()) >= entry["until"]:
            note = f"no clear market reaction within {int(WATCH_FOR.total_seconds() // 60)} min"
            log.info("'%s': %s, kept in the app and the memory, not analysed", entry["title"][:60], note)
            if entry.get("escalation"):
                _add_update(story, headline, entry["score"], note, change=entry.get("change"))
            else:
                story["status"] = "noted"
                _note([_news_entry(headline, entry["score"], story["topic"], note, story["id"])])
        else:
            entry["seen_open"] = entry.get("seen_open") or verdict == "quiet"
            keep.append(entry)
    state["watch"] = keep
    return ready


# ---------------------------------------------------------------- phone notifications
# Every alert is analysed and goes to the app as before; only a few make the phone ring. On 14 Dec
# 115 breaking alerts each rang the phone (Telegram, web push and ntfy). Now breaking news rings only
# when it is truly big or the market is visibly moving on it:
#   - a 10 (a new war front, Hormuz shut, an unscheduled Fed move) rings at once;
#   - a new story at 9 rings at once;
#   - any other alerted story rings later if the market moves hard on it within the hour
#     (RING_MOVE times the confirmation move, net of the trend before it);
#   - one story rings at most every RING_GAP (a 10: every RING_TEN_GAP), and apart from 10s no more
#     than RING_PER_DAY times a day. Scheduled releases are not touched: they ring as before.
# A quiet alert is analysed and goes to the app as before; nothing is lost but the sound. Telegram,
# the backup channel, carries only what rings.
RING_TEN_GAP = timedelta(hours=2)
RING_GAP = timedelta(hours=6)
RING_PER_DAY = 3
RING_MOVE = 2.0
RING_WATCH = timedelta(minutes=60)


def _rang_today(state):
    """Rings for breaking news today (IST), 10s not counted."""
    today = now_utc().astimezone(IST).date()
    return sum(1 for ring in state["rings"]
               if ring.get("why") != "10" and datetime.fromisoformat(ring["t"]).astimezone(IST).date() == today)


def _may_ring(state, story, value):
    if value >= 10:     # a 10 rings even if the story rang for something smaller; only another 10 holds it back
        last = story.get("rang10_t")
        return not last or now_utc() - datetime.fromisoformat(last) >= RING_TEN_GAP
    last = story.get("rang_t")
    since = now_utc() - datetime.fromisoformat(last) if last else None
    if since is not None and since < RING_GAP:
        return False
    return _rang_today(state) < RING_PER_DAY


def _rang(state, story, why):
    story["rang_t"] = _iso(now_utc())
    if why == "10":
        story["rang10_t"] = story["rang_t"]
    state["rings"].append({"t": _iso(now_utc()), "story": story.get("id"), "why": why})


def _watch_for_ring(state, story, headline, record):
    """Keep an alerted story that did not ring, to ring later if the market moves hard on it."""
    for entry in state["ring_watch"]:
        if entry["story"] == story["id"]:
            entry.update({"record_id": record["id"], "title": headline["title"], "bias": record.get("bias")})
            return
    state["ring_watch"].append({"story": story["id"], "record_id": record["id"], "title": headline["title"],
                                "bias": record.get("bias"), "pub": headline["pub"].astimezone(timezone.utc).isoformat(),
                                "until": _iso(now_utc() + RING_WATCH)})


def _check_rings(state):
    """Ring for alerted stories the market is now moving hard on. Prices are read once for all of them."""
    if not state["ring_watch"]:
        return False
    stories = {story["id"]: story for story in state["stories"]}
    closes, keep, changed = {}, [], False
    for entry in state["ring_watch"]:
        story = stories.get(entry["story"])
        if story is None or _iso(now_utc()) >= entry["until"]:
            changed = True
            continue
        verdict, moves = market_check(datetime.fromisoformat(entry["pub"]), closes)
        strong = {n: m for n, m in moves.items() if abs(m) >= RING_MOVE * CONFIRM_MOVE[n][1]} if verdict == "confirmed" else {}
        if strong and _may_ring(state, story, 0):
            moved = ", ".join(f"{n} {m:+.2f}%" for n, m in strong.items())
            push.send(entry["title"], bias=entry.get("bias"), kind="breaking", alert_id=entry["record_id"],
                      note=f"market moving: {moved} since the headline")
            _rang(state, story, "move")
            log.info("rang for '%s': %s", entry["title"][:60], moved)
            changed = True
            continue
        keep.append(entry)
    changed = changed or len(keep) != len(state["ring_watch"])
    state["ring_watch"] = keep
    return changed


def _one_per_story(picked):
    """
    One analysis per story per run, even when a waiting headline and a new one land on the same story
    (as on 14 Dec: the held "Iran shoots down US drone" and the new "Iran launches retaliatory strike").
    The strongest goes, the newest of equals; the others are handed to it as updates.
    """
    best = {}
    for entry in sorted(picked, key=lambda e: (int(e[1].get("score") or 0), e[2]["pub"]), reverse=True):
        story = entry[0]
        if story["id"] in best:
            _add_update(story, entry[2], int(entry[1].get("score") or 0), pending=True, change=entry[1].get("change"))
        else:
            best[story["id"]] = entry
    return list(best.values())


def _gap(info):
    """How long a story's routine development waits after its last analysis: STORY_GAP, or the pre-B44 30 minutes
    when the scorer did not say what kind of change it is (no slower than before when unsure)."""
    return STORY_GAP if info.get("change") else min(OLD_STORY_GAP, STORY_GAP)


def _go_now(state, story, info, confirmed):
    """
    Why a development on a story still inside its gap is analysed now (B44), or None to hold it for the gap.

    Material: a 10; the market already moving on it; an escalation, de-escalation, contradiction, official
    confirmation, new figures or a policy change, whatever its score (it has already passed the alert bar:
    8+ with a new fact, or a 7 the market confirmed); or the third small detail held on the story, so small
    steps that add up are not left waiting. Everything else joins the story's next analysis.
    A 9 goes at once when it is genuinely new - one of the material changes above - not for its score alone: on
    14-16 Dec, 36 of 152 follow-ups were 9s on stories already alerted (25 analyses on one Iran story), and a 9
    that only repeats or adds a detail to an event already analysed is read best with the rest, at the gap's end.
    """
    value = int(info.get("score") or 0)
    if value >= 10:
        return "10"
    if not STORY_BYPASS:
        return None
    if confirmed:
        return "market reacting"
    if info.get("change") in MATERIAL_CHANGES:
        return info["change"]
    if info.get("change") == "detail":
        held = sum(1 for e in state["watch"]
                   if e["story"] == story["id"] and e.get("not_before") and e.get("change") == "detail")
        if held + 1 >= CUMULATIVE_DETAILS:
            return "details adding up"
    return None


def _hold_recent(state, picked):
    """Developments on a story alerted under its gap ago wait for the gap to end, unless they are material."""
    ready = []
    for story, info, headline, confirmed in picked:
        # alerts sent before this field existed carry their time in the record id: "breaking|<time>|<title>"
        last = story.get("alerted_t") or (story.get("record_id") or "||").split("|")[1] or None
        # to the minute, as the held entry stores it, so a release at the end of the gap is not held again
        until = datetime.fromisoformat(_iso(datetime.fromisoformat(last) + _gap(info))) \
            if story.get("status") == "alerted" and last else None
        if until and now_utc() < until:
            why = _go_now(state, story, info, confirmed)
            if why is None:
                log.info("'%s' (%s) joins %s's next analysis at %s UTC", headline["title"][:60],
                         info.get("change") or "unclassified", story["id"], until.strftime("%H:%M"))
                _watch(state, story, headline, int(info.get("score") or 0), force=True, not_before=_iso(until), info=info)
                if not info.get("held_t"):
                    count(state, "story.held")
                continue
            log.info("'%s' goes now, inside %s's gap: %s", headline["title"][:60], story["id"], why)
            info["why_now"] = why
            count(state, f"story.bypass:{why}")
        ready.append((story, info, headline, confirmed))
    return ready


def _send(state, picked):
    """
    Analyse up to MAX_ALERTS; the rest wait for the next run (about 10 minutes), never dropped.
    An analysis that fails is tried again on the next two runs before the headline is only noted.
    """
    picked = sorted(_hold_recent(state, picked), key=lambda e: -int(e[1].get("score") or 0))
    for story, info, headline, confirmed in picked[:MAX_ALERTS]:
        # anything this story was holding for its next analysis goes into this one
        for entry in [e for e in state["watch"] if e["story"] == story["id"] and e.get("not_before")]:
            state["watch"].remove(entry)
            _add_update(story, _headline_from(entry), entry["score"], pending=True, change=entry.get("change"))
            count(state, "story.folded")      # one analysis fewer: it is read inside this one
        try:
            analysis = _analyse(story, info, headline, confirmed)
            state["fails"] = 0
            count(state, "story.analysed:" + ("follow-up" if story.get("status") == "alerted" else "new"))
        except Exception as error:
            _record_ai_failure(state, error)
            tries = int(info.get("tries") or 0) + 1
            if tries < 3:
                _watch(state, story, headline, int(info.get("score") or 0), force=True, tries=tries, info=info)
            else:
                _note([_news_entry(headline, int(info.get("score") or 0), story["topic"], "analysis failed", story["id"])])
            continue
        try:
            _send_breaking_alert(state, story, info, headline, confirmed, analysis)
        except Exception as error:
            log.warning("could not deliver the alert: %s", str(error)[:200])
    for story, info, headline, _ in picked[MAX_ALERTS:]:
        log.info("more than %d alerts this run; '%s' goes out next run", MAX_ALERTS, headline["title"][:60])
        _watch(state, story, headline, int(info.get("score") or 0), force=True, info=info)


def _analyse(story, info, headline, confirmed):
    snapshot = price_snapshot(headline["pub"])
    context, used, _ = data_hub.context()
    rules = playbook.for_events([{"title": headline["title"] + " " + str(info.get("topic", ""))}])
    if rules:
        context = f"{context}\n\n{rules}"
    history = mem.history_block("breaking", headline["title"] + " " + str(info.get("topic", "")))
    text = gemini_view(breaking_prompt(headline, snapshot, history, context, story_block(story, confirmed)))
    return snapshot, used, text


def _send_breaking_alert(state, story, info, headline, confirmed, analysis):
    snapshot, used, text = analysis
    followed = story.get("status") == "alerted"
    value = int(info.get("score") or 0)
    ring = (value >= 10 or (value >= 9 and not followed)) and _may_ring(state, story, value)
    if ring:   # Telegram is the backup channel: it carries only what rings the phone
        telegram(fmt.compose(
            f"🚨 <b>BREAKING {info['score']}/10</b>{' · UPDATE' if followed else ''} · {fmt.esc(headline['source'])} · "
            f"{headline['pub'].astimezone(IST):%H:%M} IST",
            f"{fmt.esc(headline['title'])}\n{fmt.esc(headline['link'])}",
            fmt.price_block(snapshot, mem.CORE, "MARKETS · move since headline", "since_event_pct"),
            mem.render_conclusion(text), data_hub.attribution(used)), html=True)
        send_chart(headline["pub"], "Last 6h, dashed line = headline time")
    extra = {"source": headline["source"], "score": info["score"], "story_id": story["id"]}
    if followed and story.get("record_id"):
        extra["follows"] = story["record_id"]
    if confirmed:
        extra["confirmed"] = confirmed
    for key in ("change", "why_now", "held_t"):   # B44: what kind of change, why it went inside the gap, when held
        if info.get(key):
            extra[key] = info[key]
    carried = [{k: v for k, v in u.items() if k != "pending"} for u in story.get("updates", []) if u.get("pending")]
    if carried:
        extra["updates"] = carried
    record = mem.make_record("breaking", headline["title"], now_utc(), snapshot, text, **extra)
    mem.log_alert("breaking", record)
    if ring:
        push.send(headline["title"], bias=record.get("bias"), kind="breaking", alert_id=record["id"], alert=mem.card(record))
        _rang(state, story, "10" if value >= 10 else "new")
    else:
        log.info("'%s' analysed quietly: in the app, no notification", headline["title"][:60])
        _watch_for_ring(state, story, headline, record)
    told = (story.get("told") or []) + [{"t": _iso(headline["pub"]), "title": headline["title"]}]
    story.update({"status": "alerted", "record_id": record["id"], "title": headline["title"], "alerted_t": _iso(now_utc()),
                  "last_t": _iso(now_utc()), "score": max(story.get("score", 0), int(info["score"])), "updates": carried,
                  "told": told[-TOLD:]})


def _record_ai_failure(state, error):
    """Count consecutive AI failures; warn once after three in a row."""
    log.warning("scoring/analysis failed, will retry next run: %s", str(error)[:300])
    state["fails"] = state.get("fails", 0) + 1
    if state["fails"] == 3:
        try:
            push.send("ForexPulse: the AI step is failing", link="today", level="normal",
                      note=f"3 runs in a row (Gemini quota, spend cap or key?). {str(error)[:120]}")
            if RECIPIENTS:
                telegram("Warning: the news monitor's AI step failed 3 runs in a row (possible Gemini quota or key issue). "
                         f"Last error: {str(error)[:150]}", chat_ids=[RECIPIENTS[0]])
        except Exception:
            log.warning("could not send the failure warning")


def _ai_budget_left(state):
    """True while today's scoring budget lasts. Keeps the monitor from using up the Gemini quota that release-day analyses need."""
    today = now_utc().strftime("%Y-%m-%d")
    usage = state.setdefault("ai_calls", {"date": today, "n": 0})
    if usage.get("date") != today:
        usage["date"], usage["n"] = today, 0
    return usage["n"] < AI_BUDGET_PER_DAY


def scan_headlines(state):
    """Score new headlines and alert on the market-moving ones. Returns True if the saved state changed."""
    state.setdefault("stories", []), state.setdefault("watch", [])
    state.setdefault("rings", []), state.setdefault("ring_watch", [])
    changed = bool(state["watch"]) or bool(state["ring_watch"])
    picked = []
    if not _ai_budget_left(state):
        log.info("today's AI budget for headline scoring (%d calls) is used up; resuming tomorrow", AI_BUDGET_PER_DAY)
        items = []
    else:
        items = fresh_headlines(state)
    if items:
        changed = True
        state["ai_calls"]["n"] += 1
        try:
            ranked = gold_triage(state, _rank_headlines(score(items, state), items), items)
            state["fails"] = 0
            log.info("scored %d of %d headlines at %d+: %s", len(ranked), len(items), SCORED_FROM,
                     [(value, info.get("story"), item["title"][:50], info.get("why")) for value, info, item in ranked[:5]])
            for item in items:
                if not item.get("_retry"):         # B49.1: an omitted gold-driver headline is judged once more
                    state["seen"][item["h"]] = now_utc().isoformat()
            picked += _classify(state, ranked)
            if _baseline_due(state):
                try:
                    _baseline_sample(state, items, ranked)
                except Exception as error:          # a check only: never let it touch the run
                    log.warning("B48 baseline comparison failed: %s", str(error)[:120])
        except Exception as error:
            count(state, "score.failed")
            _record_ai_failure(state, error)
    changed = _age_out_deferred(state) or changed
    # after scoring, so a new 7 is checked against the market in the same run; re-checking costs no AI
    waiting = picked + _check_watch(state)
    picked = _one_per_story(waiting)
    if len(waiting) > len(picked):
        count(state, "story.folded", len(waiting) - len(picked))
    if picked:
        _send(state, picked)
    elif items:
        log.info("nothing to analyse this run (normal on quiet news)")
    changed = _check_rings(state) or changed
    return changed or bool(picked)


# ---------------------------------------------------------------- price shocks
def scan_price_shocks(state):
    """Alert when prices jump with no scheduled release nearby. Returns True if the saved state changed."""
    hits = detect_shocks(state)
    if not hits or near_scheduled_event():
        return False
    moves = "\n".join(f"{name}: {move:+.2f}% in 15 min" for name, move in hits)
    fifteen_minutes_ago = now_utc() - timedelta(minutes=15)
    snapshot = price_snapshot(fifteen_minutes_ago)
    try:
        context, used, _ = data_hub.context()
        history = mem.history_block("breaking", "price shock " + " ".join(name for name, _ in hits))
        text = gemini_view(shock_prompt(moves, snapshot, history, context))
        state.setdefault("rings", [])
        ring = _rang_today(state) < RING_PER_DAY     # a sharp move is worth a ring, within the day's budget
        if ring:
            telegram(fmt.compose(
                f"⚡ <b>PRICE SHOCK</b> · {now_utc().astimezone(IST):%H:%M} IST\n{fmt.esc(moves)}",
                fmt.price_block(snapshot, mem.CORE, "MARKETS · move in the last 15 minutes", "since_event_pct"),
                mem.render_conclusion(text), data_hub.attribution(used)), html=True)
            send_chart(fifteen_minutes_ago, "Last 6h, dashed line = 15 min ago")
        record = mem.make_record("breaking", "Price shock: " + moves.replace("\n", "; "), now_utc(), snapshot, text,
                                 source="price")
        mem.log_alert("breaking", record)      # logged exactly as before; only the sound depends on the ring
        if ring:
            push.send("Price shock: " + moves.replace("\n", "; "), bias=record.get("bias"), kind="breaking",
                      alert_id=record["id"], alert=mem.card(record))
            state["rings"].append({"t": _iso(now_utc()), "story": None, "why": "shock"})
        for name, _ in hits:
            state["shock"][name] = now_utc().isoformat()
        return True
    except Exception as error:
        log.warning("shock analysis failed: %s", str(error)[:120])
        return False


# ---------------------------------------------------------------- entry point
RUN_BUDGET = 6 * 60      # seconds this script may use; the job allows 8 minutes including setup


def main():
    started = time.monotonic()
    state = load_state()
    changed = handle_commands(state)
    if not (state.get("b44") or {}).get("since"):
        stamp(state)            # B44's first run: the deployment time and build, for the 22 Dec review
        changed = True
    changed = stamp_b49(state) or changed
    try:
        mem.fill_outcomes()  # grade past alerts that have reached 1h / 4h / 24h
    except Exception as error:
        log.warning("outcome tracking failed: %s", str(error)[:100])
    try:
        rates.record_all(mem._records())   # trial: the rates reaction is recorded, not yet shown to the AI
    except Exception as error:
        log.warning("rates reaction recording failed: %s", str(error)[:100])

    changed = scan_headlines(state) or changed
    changed = scan_price_shocks(state) or changed
    # the day as a whole, read again when something new has landed (releases included: this is the
    # one writer of daily_bias.json, and it picks a release up on its next run). The analysis model:
    # weighing four markets against a day of news, a trend and a backdrop is reasoning, not sorting.
    analyse = lambda prompt, **extra: gemini_client.generate(prompt, role="analysis", grounded=False, timeout=120, **extra)
    report = []
    rebuilt = daily_bias.refresh(mem._records(), analyse, price_snapshot, report=report)
    changed = count_day_view(state, rebuilt, report) or changed
    # the technical view of gold (chart_read.py), separate from the day view above and never shown to it:
    # the chart is checked every run (its facts kept current); Gemini reads it when the event engine finds
    # new evidence, when the chart has changed materially, or at the heartbeat. It runs last and only with
    # time to spare, so it can never hold up the work above.
    # The day view in force is recorded with it, so the two can be compared.
    views = daily_bias._load_log()
    technical = lambda prompt, **extra: gemini_client.generate(prompt, role="analysis", grounded=False, timeout=60, **extra)
    market_bridge.register(chart_read)   # MARKET_DATA=bridge: live futures candles for it (market_bridge.py)
    chart_read.watch(technical, price_snapshot, views[-1] if views else None, deadline=started + RUN_BUDGET)
    daily_bias.fill_grades()    # how the day views turned out, for the Record tab
    daily_bias.fill_grades(path=chart_read.LOG)

    if changed:
        save_state(state)
    else:
        log.info("Nothing new.")
    try:
        today = gemini_usage.summary()["today"]
        log.info("Gemini today (estimated, all jobs): Rs %s in %d calls", today["inr"], today["calls"])
    except Exception as error:
        log.warning("usage summary failed: %s", str(error)[:100])


if __name__ == "__main__":
    main()
