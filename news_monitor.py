"""
Breaking / unscheduled news monitor for Gold, Nasdaq, Oil and the Dollar.

Every run (cron-job.org every ~10 min):
  1. Answer Telegram commands (/today, /week, /prices, /gold ... /history CPI, /digest)
  2. Grade past alerts (1h / 4h / 24h outcomes)
  3. Pull free RSS headlines, keep recent keyword matches that are new, score them in ONE cheap Gemini call
  4. High scores -> live prices + grounded AI analysis -> Telegram
  5. Price-shock check: sharp move with no scheduled event nearby -> "why is it moving" analysis
Reuses helpers from news_analysis.py (same secrets).
"""
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import yfinance as yf

import bot_memory as mem
import formatting as fmt
import gemini_client
import playbook
import rates
import rolls
import push
from botlog import get_logger
from providers import hub as data_hub
from news_analysis import (IST, RECIPIENTS, SYSTEM_RULES, TG_TOKEN, fmt_prices, gemini, gemini_view, load_events,
                           now_utc, price_snapshot, telegram, telegram_photo)

log = get_logger("monitor")

STATE_FILE = Path("news_seen.json")
THRESHOLD = int(os.environ.get("ALERT_THRESHOLD", "7"))
NOTED = 5                   # headlines from this score up to the threshold go into the memory, not to the phone
MAX_ALERTS = int(os.environ.get("MAX_ALERTS_PER_RUN", "2"))
MAX_AGE_MIN = 45
AI_BUDGET_PER_DAY = int(os.environ.get("MONITOR_AI_BUDGET", "") or 100)   # headline-scoring calls per day

# Shock thresholds: % move over the last 15 minutes
SHOCKS = {"Gold": ("GC=F", 0.6), "Nasdaq": ("NQ=F", 0.7), "Oil (WTI)": ("CL=F", 1.2), "DXY": ("DX-Y.NYB", 0.35)}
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
    "Nvidia OR Apple OR Microsoft OR Amazon OR Meta OR Tesla earnings when:1h",
]
KEYWORDS = [
    "trump", "tariff", "sanction", "attack", "strike", "missile", "drone", "war", "ceasefire",
    "invasion", "iran", "israel", "gaza", "russia", "ukraine", "china", "taiwan", "opec", "oil",
    "crude", "pipeline", "hormuz", "fed ", "powell", "rate cut", "rate hike", "shutdown",
    "default", "explosion", "nuclear", "houthi", "red sea", "coup", "assassinat", "emergency",
    "treasury", "dollar", "gold", "earnings", "nvidia", "apple", "microsoft", "amazon", "tesla",
    "ecb", "bank of japan", "boj", "yen", "yuan", "saudi", "nato", "refinery",
]

HELP = ("Commands (answered within about 10 minutes):\n"
        "/today - today's high-impact events\n/week - next 7 days\n/prices - key prices now\n"
        "/gold /nasdaq /oil /dollar - price and latest view\n/history CPI - past reactions for an indicator\n"
        "/digest - weekly track record\n/sources - data source status")
ASSET_CMDS = {"/gold": "Gold", "/nasdaq": "Nasdaq", "/oil": "Oil (WTI)", "/dollar": "DXY"}


# ---------------------------------------------------------------- state
def load_state():
    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text())
            st.setdefault("seen", {}), st.setdefault("topics", []), st.setdefault("shock", {})
            return st
        except Exception:
            pass
    return {"seen": {}, "topics": [], "shock": {}}


def save_state(st):
    cutoff = (now_utc() - timedelta(days=2)).isoformat()
    st["seen"] = {k: v for k, v in st["seen"].items() if v >= cutoff}
    st["topics"] = [t for t in st["topics"] if t["t"] >= cutoff]
    STATE_FILE.write_text(json.dumps(st, indent=1))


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
    for q in GOOGLE_QUERIES:
        items += parse_feed("Google News", "https://news.google.com/rss/search",
                            {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    cutoff = now_utc() - timedelta(minutes=MAX_AGE_MIN)
    recent = [it for it in items if it["pub"] >= cutoff]
    matched = [it for it in recent if any(k in it["title"].lower() + " " for k in KEYWORDS)]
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
    return picked[:40]


# ---------------------------------------------------------------- AI
def score(items, state):
    recent = [t["topic"] for t in state["topics"] if t["t"] >= (now_utc() - timedelta(hours=4)).isoformat()]
    lines = "\n".join(f"{i}. [{it['source']}] {it['title']}" for i, it in enumerate(items))
    prompt = f"""You triage breaking news for a trader of Gold, Nasdaq futures, WTI oil and the US dollar.
Score each headline 1-10 for likely market impact on those assets in the next hours:
10 = major war escalation or attack on key infrastructure, surprise tariff/Fed shock; 7 = clearly market-moving
(including big-tech earnings surprises and central-bank surprises); 4 = background; 1 = irrelevant (sports, crime, lifestyle).
Opinion, recaps, explainers and old stories score 1-3.
Recently alerted stories (set dup=true if a headline is the same story without a major new development): {recent or 'none'}

Headlines:
{lines}

Return ONLY a JSON array, one object per headline:
[{{"id":0,"score":7,"topic":"short story label, max 6 words","dup":false}}]"""
    txt = gemini_client.generate(prompt, role="score", grounded=False, timeout=90)
    return json.loads(txt[txt.index("["): txt.rindex("]") + 1])


def breaking_prompt(it, snap, hist, ctx=""):
    return f"""{SYSTEM_RULES}

BREAKING headline ({it['source']}, {it['pub'].astimezone(IST):%d %b %H:%M} IST): {it['title']}

Market now:
{fmt_prices(snap, True, "since headline")}

{hist}

{ctx}

Use live search to verify this is real and confirmed (not a rumour) and to find the latest facts. Then work through these points and give ONLY the final answer in the format of item 5:
1) What happened (confirmed facts only; say clearly if unconfirmed).
2) Why it matters: likely direction bias for Nasdaq, Gold, Oil and the Dollar (with yields), and the reason (safe haven, supply risk, rates).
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

Use live search to find what is driving this right now (news, speeches, geopolitical events, data, flows).
Work through these points, then give ONLY the final answer in the format of item 4:
1) Most likely cause, with confidence level and sources you found; if you cannot find a cause, say so plainly.
2) Whether the moves look connected (safe-haven, risk-off, oil-driven, dollar-driven).
3) View and risks for Nasdaq, Gold, Oil and the Dollar, and what to watch next.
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
def _rank_headlines(scores, items):
    """[(score, score_info, headline)] from the AI scores, best first. Ignores ids that do not match a headline."""
    ranked = [(info.get("score", 0), info, items[info["id"]]) for info in scores
              if isinstance(info.get("id"), int) and 0 <= info["id"] < len(items)]
    return sorted(ranked, key=lambda entry: -entry[0])


def _note_headlines(ranked):
    """Keep the notable headlines that will not be alerted, so the analysis memory sees the wider news."""
    try:
        mem.log_news([{"t": headline["pub"].astimezone(timezone.utc).isoformat(timespec="minutes"),
                       "title": headline["title"], "source": headline.get("source"), "score": value,
                       "topic": info.get("topic")}
                      for value, info, headline in ranked if NOTED <= value < THRESHOLD and not info.get("dup")])
    except Exception as error:                     # the memory is a nice-to-have; never let it stop an alert
        log.warning("could not keep the news log: %s", str(error)[:100])


def _select_alerts(ranked):
    """Headlines worth an alert: score at or above the threshold, not a repeat, best one per story, at most MAX_ALERTS."""
    best_per_story = {}
    for score_value, info, headline in ranked:         # best first, so the first one seen per story wins
        if score_value >= THRESHOLD and not info.get("dup"):
            best_per_story.setdefault(str(info.get("topic", headline["title"])).lower(), (info, headline))
    return sorted(best_per_story.values(), key=lambda pair: -pair[0]["score"])[:MAX_ALERTS]


def _send_breaking_alert(state, info, headline):
    snapshot = price_snapshot(headline["pub"])
    context, used, _ = data_hub.context()
    rules = playbook.for_events([{"title": headline["title"] + " " + str(info.get("topic", ""))}])
    if rules:
        context = f"{context}\n\n{rules}"
    history = mem.history_block("breaking", headline["title"] + " " + str(info.get("topic", "")))
    text = gemini_view(breaking_prompt(headline, snapshot, history, context))
    telegram(fmt.compose(
        f"🚨 <b>BREAKING {info['score']}/10</b> · {fmt.esc(headline['source'])} · {headline['pub'].astimezone(IST):%H:%M} IST",
        f"{fmt.esc(headline['title'])}\n{fmt.esc(headline['link'])}",
        fmt.price_block(snapshot, mem.CORE, "MARKETS · move since headline", "since_event_pct"),
        mem.render_conclusion(text), data_hub.attribution(used)), html=True)
    send_chart(headline["pub"], "Last 6h, dashed line = headline time")
    record = mem.make_record("breaking", headline["title"], now_utc(), snapshot, text,
                             source=headline["source"], score=info["score"])
    mem.log_alert("breaking", record)
    push.send(headline["title"], bias=record.get("bias"), kind="breaking", alert_id=record["id"], alert=mem.card(record))
    state["topics"].append({"topic": info.get("topic", headline["title"][:40]), "t": now_utc().isoformat()})


def _record_ai_failure(state, error):
    """Count consecutive AI failures; warn once after three in a row."""
    log.warning("scoring/analysis failed, will retry next run: %s", str(error)[:300])
    state["fails"] = state.get("fails", 0) + 1
    if state["fails"] == 3:
        try:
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
    if not _ai_budget_left(state):
        log.info("today's AI budget for headline scoring (%d calls) is used up; resuming tomorrow", AI_BUDGET_PER_DAY)
        return False
    items = fresh_headlines(state)
    if not items:
        return False
    state["ai_calls"]["n"] += 1
    try:
        ranked = _rank_headlines(score(items, state), items)
        state["fails"] = 0
        log.info("highest scores: %s (alert threshold %d)", [(value, item["title"][:50]) for value, _, item in ranked[:3]], THRESHOLD)
        for item in items:
            state["seen"][item["h"]] = now_utc().isoformat()
        _note_headlines(ranked)
        alerts = _select_alerts(ranked)
        if not alerts:
            log.info("no headline reached the alert threshold, so nothing was sent (normal on quiet news)")
        for info, headline in alerts:
            _send_breaking_alert(state, info, headline)
    except Exception as error:
        _record_ai_failure(state, error)
    return True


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
        telegram(fmt.compose(
            f"⚡ <b>PRICE SHOCK</b> · {now_utc().astimezone(IST):%H:%M} IST\n{fmt.esc(moves)}",
            fmt.price_block(snapshot, mem.CORE, "MARKETS · move in the last 15 minutes", "since_event_pct"),
            mem.render_conclusion(text), data_hub.attribution(used)), html=True)
        send_chart(fifteen_minutes_ago, "Last 6h, dashed line = 15 min ago")
        mem.log_alert("breaking", mem.make_record("breaking", "Price shock: " + moves.replace("\n", "; "),
                                                   now_utc(), snapshot, text, source="price"))
        for name, _ in hits:
            state["shock"][name] = now_utc().isoformat()
        return True
    except Exception as error:
        log.warning("shock analysis failed: %s", str(error)[:120])
        return False


# ---------------------------------------------------------------- entry point
def main():
    state = load_state()
    changed = handle_commands(state)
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

    if changed:
        save_state(state)
    else:
        log.info("Nothing new.")


if __name__ == "__main__":
    main()
