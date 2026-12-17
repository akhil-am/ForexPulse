"""
News Impact Analysis - Gold, Oil and the Dollar (and Nasdaq while TRACK_NASDAQ is on) around high-impact ForexFactory events.

Triggered by cron-job.org jobs created by schedule_jobs.py (exact event times). For each event:
  1. PRE   : 5-20 min before  -> scenario brief using ~3 years of history
  2. POST  : 1-90 min after   -> actual number + "my conclusion right now" cards
State is kept in news_state.json so each stage is sent only once.
"""
import json
import re
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

import actuals
import assets
import bot_memory as mem
import gold_lens
import fed_statement
import formatting as fmt
import monthly_recap
import playbook
import rolls
import weekly_recap
import push
import gemini_client
from botlog import get_logger
from providers import hub as data_hub

log = get_logger("analysis")

IST = ZoneInfo("Asia/Kolkata")
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FEED_NEXT = "https://nfs.faireconomy.media/ff_calendar_nextweek.json"
STATE_FILE = Path("news_state.json")

# Telegram is the backup channel, off unless the repo variable TELEGRAM is "on" (or 1/true/yes). The
# phone gets its notifications from the app's web push; Telegram, when on, carries the same few.
TELEGRAM_ON = (os.environ.get("TELEGRAM") or "").strip().lower() in ("on", "1", "true", "yes")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
GEMINI_KEY = os.environ["GEMINI_API_KEY"]

# Everyone who receives alerts: the main chat plus optional friends (comma-separated secret TELEGRAM_CHAT_IDS)
RECIPIENTS = list(dict.fromkeys([c for c in [TG_CHAT] if c] + [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]))

# Red events of these currencies are analysed (US data plus other central banks that move the dollar and gold)
# `or`, not a default: a workflow that passes an undefined repo variable sets this to "", which would
# otherwise keep only events with no country - i.e. none. That is how the app's calendar went empty.
CURRENCIES = {c.strip().upper() for c in (os.environ.get("CURRENCIES") or "USD").split(",") if c.strip()}
# Optional: also analyse non-red events whose title contains these words
EXTRA_KEYWORDS = [k.strip().lower() for k in os.environ.get("EXTRA_KEYWORDS", "").split(",") if k.strip()]

ASSETS = dict(mem.TRACKED)     # already without Nasdaq while TRACK_NASDAQ is off
# the followed markets as the prompts name them (assets.py)
BRIEF_ASSETS = "Gold, Nasdaq, Oil, the Dollar" if assets.NASDAQ else "Gold, Oil, the Dollar"
VIEW_ASSETS = assets.listing(("Nasdaq", "Gold", "Oil", "the Dollar"))
STOOQ = {"Gold": "xauusd", "Nasdaq": "ndx.f", "Oil (WTI)": "cl.f", "DXY": "dx.f", "US10Y": "10usy.b"}  # backup quotes

FEED_SOURCE = "ForexFactory feed"
OFFICIAL_SOURCE = "BLS (official data)"
WEB_SEARCH_SOURCE = "web search (verify)"      # the only source that is marked with * in alerts

# Events that publish words, not a number: statements, speeches, press conferences, minutes, projections.
QUALITATIVE_WORDS = ("statement", "press conference", "speaks", "speech", "testifies", "testimony", "minutes", "projections")
QUALITATIVE_VALUE = "released"
QUALITATIVE_SOURCE = "no number"

# A Fed decision: for these the published statement is compared word by word with the previous one.
FED_DECISION_WORDS = ("fomc statement", "federal funds rate", "fomc press conference", "fomc economic projections")

PRE_WINDOW = (5, 20)      # minutes before event
POST_WINDOW = (1, 90)     # minutes after event
GROUP_WAIT_MIN = 6        # wait this long for every actual in a group before sending what is available


# ---------------------------------------------------------------- helpers
def now_utc():
    return datetime.now(timezone.utc)


def _chunks(text, limit=3800):
    """Split on line breaks (never inside a tag) so each Telegram message stays under the size limit."""
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            out.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur.rstrip("\n"))
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur.rstrip("\n"))
    return out


def post_to_telegram(path, tries=3, **kwargs):
    """
    One Telegram call, retried on a dropped connection.

    Telegram occasionally resets a connection mid-request. Without a retry that loses the whole alert,
    which is the one thing this bot must not do, so a network error is retried after a short pause.
    An answer from Telegram, even a rejection, is returned as it is: only the connection is retried.
    """
    for attempt in range(1, tries + 1):
        try:
            return requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{path}", **kwargs)
        except requests.RequestException as error:
            if attempt == tries:
                raise
            log.info("telegram connection failed (%s); retrying", str(error)[:60])
            time.sleep(2 * attempt)


def telegram(text, chat_ids=None, html=False, silent=False):
    """
    Send to every recipient. html=True uses Telegram HTML; if Telegram rejects the layout it is resent
    as plain text. silent=True delivers it without a sound or banner: it is in the chat, it does not ring.
    """
    if not (TELEGRAM_ON and TG_TOKEN):
        log.info("telegram is switched off; not sent (it is in the app)")
        return
    for chat in (chat_ids or RECIPIENTS):
        try:
            for part in _chunks(text):
                payload = {"chat_id": chat, "text": part, "disable_web_page_preview": True}
                if silent:
                    payload["disable_notification"] = True
                if html:
                    payload["parse_mode"] = "HTML"
                r = post_to_telegram("sendMessage", json=payload, timeout=30)
                if html and r.status_code == 400:
                    payload.pop("parse_mode")
                    payload["text"] = fmt.to_plain(part)
                    r = post_to_telegram("sendMessage", json=payload, timeout=30)
                r.raise_for_status()
        except Exception as ex:
            log.warning("telegram failed for one recipient: %s", str(ex)[:80])
            if chat == TG_CHAT:
                raise


def telegram_photo(path, caption="", chat_ids=None):
    if not (TELEGRAM_ON and TG_TOKEN):
        return
    for chat in (chat_ids or RECIPIENTS):
        try:
            with open(path, "rb") as f:
                post_to_telegram("sendPhoto", data={"chat_id": chat, "caption": caption[:900]},
                                 files={"photo": f}, timeout=60).raise_for_status()
        except Exception as ex:
            log.warning("photo failed: %s", str(ex)[:80])


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {}


def save_state(state):
    cutoff = (now_utc() - timedelta(days=7)).isoformat()
    state = {k: v for k, v in state.items() if v.get("t", "") >= cutoff}
    STATE_FILE.write_text(json.dumps(state, indent=1))


def load_events(urls=None):
    """Red events (plus EXTRA_KEYWORDS matches) for the configured currencies. Pass urls to include next week."""
    events, seen = [], set()
    for url in (urls or [FEED]):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            data = r.json()
        except Exception:
            if urls is None:
                raise
            continue
        for e in data:
            title = e.get("title", "")
            is_red = e.get("impact") == "High"
            is_extra = any(k in title.lower() for k in EXTRA_KEYWORDS)
            if e.get("country", "").upper() not in CURRENCIES or not (is_red or is_extra):
                continue
            try:
                when = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
            except Exception:
                continue
            e["_when"] = when
            e["_id"] = f"{e['date']}|{e['country']}|{title}"
            if e["_id"] not in seen:
                seen.add(e["_id"])
                events.append(e)
    return events


# ---------------------------------------------------------------- prices
def stooq_last(name):
    """Backup quote if Yahoo fails. No history, so no change data."""
    sym = STOOQ.get(name)
    if not sym:
        return None
    try:
        r = requests.get("https://stooq.com/q/l/", params={"s": sym, "f": "sd2t2c", "e": "csv"}, timeout=15)
        return float(r.text.strip().splitlines()[0].split(",")[3])
    except Exception:
        return None


def price_snapshot(event_time):
    """Level now, 24h change, and move since the event time for each tracked asset (US10Y in basis points)."""
    out = {}
    for name, sym in ASSETS.items():
        isy = name == "US10Y"
        try:
            df = yf.Ticker(sym).history(period="2d", interval="1m")
            if df.empty:
                df = yf.Ticker(sym).history(period="5d", interval="5m")
            close = df["Close"].dropna()
            now_px = float(close.iloc[-1])
            day_ago = close[close.index <= close.index[-1] - timedelta(hours=24)]
            ref24 = float(day_ago.iloc[-1]) if len(day_ago) else float(close.iloc[0])
            before = close[close.index <= event_time]
            at_event = float(before.iloc[-1]) if len(before) else None
            # a futures contract switch inside either window is not a market move: take it out
            found = rolls.jumps(sym, close) if sym in rolls.ROLLING else []
            if found:
                last = close.index[-1]
                ref24 *= rolls.factor(sym, None, (day_ago.index[-1] if len(day_ago) else close.index[0]), last, found)
                if at_event:
                    at_event *= rolls.factor(sym, None, before.index[-1], last, found)
            out[name] = {
                "now": round(now_px, 3),
                "chg_24h_pct": round((now_px - ref24) * 100, 1) if isy else round((now_px / ref24 - 1) * 100, 2),
                "since_event_pct": (round((now_px - at_event) * 100, 1) if isy else round((now_px / at_event - 1) * 100, 2))
                if at_event else None,
                "unit": "bp" if isy else "%",
            }
        except Exception as ex:
            last = stooq_last(name)
            out[name] = {"now": round(last, 3), "backup": True, "unit": "bp" if isy else "%"} if last else {"error": str(ex)[:80]}
    return out


def fmt_prices(snap, with_reaction, label="since release", only=None):
    lines = []
    for name, d in snap.items():
        if only and name not in only:
            continue
        if "error" in d:
            lines.append(f"{name}: unavailable")
            continue
        if d.get("backup"):
            lines.append(f"{name}: {d['now']} (backup source, no change data)")
            continue
        u = d.get("unit", "%")
        s = f"{name}: {d['now']} (24h {d['chg_24h_pct']:+.2f}{u})"
        if with_reaction and d.get("since_event_pct") is not None:
            s += f" | {label} {d['since_event_pct']:+.2f}{u}"
        lines.append(s)
    return "\n".join(lines)


# ---------------------------------------------------------------- AI
def gemini(prompt, grounded=True):
    return gemini_client.generate(prompt, role="analysis", grounded=grounded)


def gemini_view(prompt):
    """An analysis in the nine-line format, checked before anything is saved from it (see mem.ensure_format)."""
    log.info("memory given to the AI:\n%s", _memory_part(prompt))
    return mem.ensure_format(gemini(prompt), lambda fix: gemini(fix, grounded=False))


def _memory_part(prompt):
    """The memory block inside a prompt, for the Actions log: exactly what the AI was told about its past."""
    start = prompt.find("MEMORY - ")
    if start < 0:
        return "(no memory block in this prompt)"
    end = prompt.find("\nUSE IT:", start)
    end = prompt.find("\n", end + 1) if end >= 0 else start + 6000
    return prompt[start:end if end > 0 else None]


# B49: web lookups for actual values are paced per event (a value not online yet is not asked for again on every
# overlapping run) and asked for together for the events of one release group (one search, not one per event).
LOOKUP_GAPS_MIN = (3, 5, 8)      # after the 1st, 2nd, 3rd+ "not found yet": wait this long before searching again


def _free_actual(ev):
    """The actual from the calendar feed or an official source (no AI), or (None, None)."""
    if ev.get("actual"):
        return ev["actual"], FEED_SOURCE
    official = actuals.official_actual(ev)       # U.S. Bureau of Labor Statistics, for jobs and inflation releases
    if official:
        return official, OFFICIAL_SOURCE
    return None, None


def _lookup_due(record, event_id, now=None):
    """Whether this event's actual may be searched for again now (LOOKUP_GAPS_MIN after the last miss)."""
    seen = (record or {}).get("lookups", {}).get(event_id)
    if not seen:
        return True
    gap = LOOKUP_GAPS_MIN[min(seen["misses"], len(LOOKUP_GAPS_MIN)) - 1] if seen["misses"] else 0
    return (now or now_utc()) >= datetime.fromisoformat(seen["last"]) + timedelta(minutes=gap)


def web_actuals(events, record=None):
    """
    {event_id: (value, source)} for the events whose released value one grounded search can confirm, asked
    together. Each line of the answer is checked against its own event (verify_actual): one number, the unit the
    forecast and previous use, a plausible size, the release date of THIS release and a named source. Anything
    else is a miss, paced by LOOKUP_GAPS_MIN, and the reason is kept in record["lookup_rejects"].
    """
    if not events:
        return {}
    lines = "\n".join(
        f"{n}. '{ev['title']}' ({ev['country']}), released {ev['_when'].isoformat()}"
        + (f"; forecast {ev['forecast']}" if ev.get("forecast") else "")
        + (f"; previous {ev['previous']}" if ev.get("previous") else "")
        for n, ev in enumerate(events, 1))
    try:
        ans = gemini(
            f"What were the officially released ACTUAL values of these economic releases? Today is {now_utc().date()}.\n"
            f"{lines}\n"
            "Reply with ONLY one line per release: '<number>: <value with its unit> | <date of that release, "
            "YYYY-MM-DD> | <website of the source>' (e.g. '1: 0.3% | 2026-12-10 | bls.gov'), or '<number>: UNKNOWN' "
            "if it has not been released yet or you cannot confirm it from a reliable source published for this release. "
            "Never give the forecast or the previous value as the actual (a value equal to one of them is fine when "
            "that is what was released)."
        ) or ""
    except Exception as error:   # AI trouble must not stop the run: the actuals are simply "not found yet"
        log.warning("actual lookup failed for %s: %s", [ev["title"] for ev in events], str(error)[:120])
        ans = ""
    found, now = {}, now_utc().isoformat()
    for n, ev in enumerate(events, 1):
        match = re.search(rf"^\s*{n}\s*[:.)-]\s*(.+?)\s*$", ans, re.M)
        line = match.group(1).strip() if match else ""
        value, ref, reason = (None, None, "no answer") if not line or "UNKNOWN" in line.upper() else verify_actual(line, ev)
        if value is not None:
            found[ev["_id"]] = (value, ref)
            continue
        if line and "UNKNOWN" not in line.upper():
            log.info("actual for %s rejected (%s): %r", ev["title"], reason, line[:80])
            if record is not None:
                rejects = record.setdefault("lookup_rejects", {}).setdefault(ev["_id"], [])
                rejects[:] = (rejects + [f"{reason}: {line[:60]}"])[-5:]
        if record is not None:
            seen = record.setdefault("lookups", {}).setdefault(ev["_id"], {"misses": 0})
            seen["misses"] += 1
            seen["last"] = now
    if record is not None:
        record["lookup_calls"] = record.get("lookup_calls", 0) + 1
    log.info("actual lookup: %d of %d found and verified in one search", len(found), len(events))
    return found


# B49.1: what a web-search actual must look like before it is used
_HEDGES = re.compile(r"\b(forecast|expected|expectations?|consensus|previous|prior|est|estimated?|revised|approx\w*|"
                     r"about|around|roughly|likely|projected|range|between|to)\b|~|\?", re.I)
_NUMBER = re.compile(r"[-+\u2212]?\d[\d,]*(?:\.\d+)?")
_VALUE = re.compile(r"([-+\u2212]?\d[\d,]*(?:\.\d+)?)\s*(%|[kmbt](?![a-z]))?", re.I)
_SCALE = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def _unit(text):
    """The unit a value is written in: "%", a size suffix (K, M, B, T) or "" for a plain number."""
    match = _VALUE.search(str(text or ""))
    return (match.group(2) or "").upper() if match else ""


def verify_actual(line, ev):
    """
    (value, source, None) when one search answer line is a believable actual for THIS release, else
    (None, None, reason). Checks: exactly one number and no hedge ("forecast", "about", a range); the unit of the
    forecast or previous (a plain 215,000 is written 215K when the forecast is in K); not wildly off their size
    (a unit or scale slip); the date of this release (a date a month earlier is the previous release); a named
    source. A value equal to the forecast or the previous is accepted - releases do land on them. The source is
    the search's own claim, so a found value keeps its "verify" mark in the alert whatever site it names.
    """
    parts = [part.strip() for part in line.split("|")]
    raw = re.sub(r"[$\u20ac\u00a3\u00a5]", "", parts[0]).strip("'\" ")       # currency signs carry no unit here
    for word, suffix in (("thousand", "K"), ("million", "M"), ("billion", "B"), ("trillion", "T")):
        raw = re.sub(rf"\s*\b{word}\b", suffix, raw, flags=re.I)
    if len(parts) < 3 or not parts[1] or not parts[2]:
        return None, None, "no release date or source"
    if not raw or len(raw) > 24 or _HEDGES.search(raw):
        return None, None, "not a single plain value"
    if len(_NUMBER.findall(raw)) != 1:
        return None, None, "not exactly one number"
    match = _VALUE.search(raw)
    number = float(match.group(1).replace(",", "").replace("\u2212", "-"))
    unit = (match.group(2) or "").upper()
    expected = next((_unit(ev[key]) for key in ("forecast", "previous") if ev.get(key)), None)
    value = match.group(1).replace("\u2212", "-") + unit
    if expected in _SCALE and not unit and abs(number) >= _SCALE[expected]:
        number, unit = number / _SCALE[expected], expected          # 215,000 where the calendar writes 215K
        value = f"{number:g}{unit}"
    if expected is not None and unit != expected:
        return None, None, f"unit {unit or 'none'} where {expected or 'a plain number'} is expected"
    refs = [abs(mem._num(ev[key])) for key in ("forecast", "previous") if mem._num(ev.get(key)) is not None]
    if refs and abs(number) > 20 * max(refs) + (1 if expected == "%" else 0):
        return None, None, "implausible size against the forecast and previous"
    try:
        released = datetime.strptime(parts[1][:10], "%Y-%m-%d").date()
    except ValueError:
        return None, None, "release date unreadable"
    if abs((released - ev["_when"].date()).days) > 1:
        return None, None, f"dated {released}, not this release"
    source = parts[2][:60]
    if not re.search(r"[a-z]", source, re.I) or "unknown" in source.lower():
        return None, None, "no named source"
    return value, source, None


def get_actual(ev):
    value, source = _free_actual(ev)
    if value is not None:
        return value, source
    try:
        ans = gemini(
            f"What was the officially released ACTUAL value of '{ev['title']}' ({ev['country']}) "
            f"scheduled at {ev['_when'].isoformat()}? Today is {now_utc().date()}. "
            "Reply with ONLY the number with its unit (e.g. 0.3% or 3.1%). "
            "If it has not been released yet or you cannot confirm it from a reliable source, reply exactly UNKNOWN."
        )
    except Exception as error:   # AI trouble must not stop the run: the actual is simply "not found yet"
        log.warning("actual lookup failed for %s: %s", ev["title"], str(error)[:120])
        return None, None
    if not ans or "UNKNOWN" in ans.upper() or len(ans) > 40:
        return None, None
    return ans, WEB_SEARCH_SOURCE


SYSTEM_RULES = (
    "You are a macro markets analyst. Write for a retail trader in plain English, tight and specific. "
    "No hype, no guarantees, no financial advice; give conditional views and key risks. "
    "Use live search to check current context: recent related data, Fed/central-bank expectations, "
    "dollar and yields, geopolitics and supply news for oil. Facts about rates, macro data, CFTC positioning, EIA energy data, "
    "news and earnings come from a VERIFIED DATA BLOCK in the prompt: use those numbers exactly and name the source briefly. "
    "Use live search only for what the block lacks (for example CME FedWatch odds, gold ETF flows, the VIX). Never invent figures "
    "for sources the block lists as unavailable. Mention only what is relevant to the view. Plain text, no markdown symbols.\n"
    "WRITE TIGHT. Under 180 words in total. Short sentences, plain words, no filler and no hedging phrases. Say the point once. "
    "Every sentence must carry a fact or a view; if it carries neither, delete it.\n"
    "SOURCING RULES. (a) Name a source only if it supplied that exact figure in the VERIFIED DATA BLOCK. The forecast and previous values "
    "come from the economic calendar, never from FRED. (b) A number that is not in the block (a dot-plot median, market odds, a quote from a "
    "statement) must be tagged '(web, unverified)' or left out. For a release that has no number, say what was said only if you found it, "
    "and tag it the same way. (c) Do not state the result of a Fed projection, statement or speech as fact when the block does not contain it. "
    "(d) Check cause and effect before writing it: higher rates and a stronger dollar usually weigh on oil, gold and equities; say why."
)


def _lines(evs, actuals=None, srcs=None):
    """One line per event: forecast/previous before the release, actual and surprise after it."""
    out = []
    for e in evs[:8]:
        a = (actuals or {}).get(e["_id"])
        if actuals is None:
            out.append(f"- {e['title']} ({e['country']}): forecast {e.get('forecast') or 'n/a'} | previous {e.get('previous') or 'n/a'}")
        elif a == QUALITATIVE_VALUE:
            out.append(f"- {e['title']} ({e['country']}): RELEASED (statement, speech or press conference: there is no number; "
                       "judge it from what was said, using live search)")
        elif a:
            sp = mem.surprise(a, e.get("forecast"))
            star = "*" if (srcs or {}).get(e["_id"]) == WEB_SEARCH_SOURCE else ""
            out.append(f"- {e['title']} ({e['country']}): ACTUAL {a}{star} | forecast {e.get('forecast') or 'n/a'} | "
                       f"previous {e.get('previous') or 'n/a'}" + (f" | {sp}" if sp else ""))
        else:
            out.append(f"- {e['title']} ({e['country']}): actual not available yet | forecast {e.get('forecast') or 'n/a'}")
    if len(evs) > 8:
        out.append(f"- ... and {len(evs) - 8} more")
    return "\n".join(out)


def pre_prompt(evs, snap, hist, ctx=""):
    when = evs[0]["_when"]
    return f"""{SYSTEM_RULES}

Upcoming release time: {when.astimezone(IST):%d %b %H:%M} IST. {len(evs)} event(s) at this same time:
{_lines(evs)}

Current market:
{fmt_prices(snap, False)}

{hist}

{ctx}
{gold_lens.lens("brief")}
Write ONE brief covering all of these releases together. Plain text only, no markdown. Use exactly these headings, each on its own line, with ONE short line under each (30 words at most, no filler, no repeated figures):
EXPECTATIONS
(what the market expects and which release matters most right now)
HOT
(likely combined move in {BRIEF_ASSETS} and the 10Y yield if the data comes in hotter or stronger than forecast)
IN LINE
(same, if the data is in line)
COOL
(same, if the data is cooler or weaker than forecast)
HISTORY
(how these indicators moved these assets before, from the logged averages above)
RISK
(what could invalidate these reactions)"""


def post_prompt(evs, actuals, snap, hist, ctx=""):
    when = evs[0]["_when"]
    return f"""{SYSTEM_RULES}

Released together at {when.astimezone(IST):%d %b %H:%M} IST ({len(evs)} event(s)):
{_lines(evs, actuals)}

Market now and reaction since release:
{fmt_prices(snap, True)}

{hist}

{ctx}
{gold_lens.lens()}
Treat these releases as ONE combined picture: say which release is driving the reaction and whether they agree or conflict.
Work through these points, then give ONLY the final answer in the format of item 5:
1) Surprise: each actual vs forecast and vs previous, and what it signals (inflation, jobs, growth, etc). For statements, speeches and press conferences there is no number: say what was said (search for it) and whether it was more hawkish or dovish than expected.
2) Rate/Fed implications using the latest related data you can find (other recent releases, current rate expectations).
3) View for {VIEW_ASSETS} (DXY, with the 10Y yield): direction bias, whether the observed move fits the data or looks like noise, key levels or catalysts to watch next.
4) One line of risk: what would flip this view.
5) {mem.BIAS_INSTR}"""


# ---------------------------------------------------------------- message pieces
def _explain_ai_error(error):
    """A short, readable reason for the person reading Telegram (the full error goes to the log)."""
    text = str(error)
    if "quota" in text.lower():
        return ("the Gemini API quota is used up for this key. A Google AI Pro subscription does not include API quota; "
                "enable billing for the key's project in Google AI Studio")
    return text[:140]


def _try_ai(call):
    """(text, None) on success, (None, reason) on failure. A quota or model problem must never stop the data-only alert."""
    try:
        return call(), None
    except Exception as error:
        log.warning("AI step failed: %s", str(error)[:600])
        return None, _explain_ai_error(error)


def _history_lines(events):
    lines = []
    for event in events[:4]:
        reactions = mem.typical_reaction(event["title"])
        if reactions:
            lines.append(f"{event['title']}: " + " | ".join(reactions))
    return "\n".join(lines) or "No logged history yet."


def _event_blocks(events, values=None, sources=None):
    """Event list for a message: forecasts before the release, actuals (or 'pending') after it."""
    blocks = []
    for event in events[:8]:
        forecast, previous = event.get("forecast"), event.get("previous")
        actual = (values or {}).get(event["_id"])
        if values is None:
            blocks.append(fmt.event_block(event["title"], event["country"], forecast, previous))
        elif actual == QUALITATIVE_VALUE:
            name = event["title"] if event["country"] == "USD" else f"{event['title']} ({event['country']})"
            blocks.append(f"🗣 <b>{fmt.esc(name)}</b>\n   Released · words, not a number")
        elif actual:
            from_web = (sources or {}).get(event["_id"]) == WEB_SEARCH_SOURCE
            blocks.append(fmt.event_block(event["title"], event["country"], forecast, previous, actual,
                                          mem.surprise(actual, forecast), "*" if from_web else ""))
        else:
            blocks.append(fmt.event_block(event["title"], event["country"], forecast, previous, pending=True))
    if len(events) > 8:
        blocks.append(f"…and {len(events) - 8} more")
    return "\n\n".join(blocks)


def _log_to_history(events, values, snapshot, text, group_id):
    """
    One history record per released event. Only the first carries the AI view, so the track record counts it once.
    Returns that first record's id, which the phone notification uses to deep-link into the app.
    """
    released = [event for event in events if event["_id"] in values]
    first_id = None
    for index, event in enumerate(released):
        record = mem.make_record(
            "scheduled", event["title"], now_utc(), snapshot, text if index == 0 else "",
            country=event["country"], forecast=event.get("forecast"), previous=event.get("previous"),
            actual=None if values[event["_id"]] == QUALITATIVE_VALUE else values[event["_id"]], group=group_id)
        mem.log_alert("scheduled", record)
        first_id = first_id or record["id"]
    return first_id


def _send_release_message(title, group, values, sources, snapshot, body, used, statement=""):
    from_web = any(source == WEB_SEARCH_SOURCE for source in sources.values())
    note = "<i>* actual found by web search, please verify it</i>" if from_web else ""
    telegram(fmt.compose(
        title, _event_blocks(group.events, values, sources), note,
        fmt.price_block(snapshot, mem.CORE, "MARKETS · move since release", "since_event_pct"), statement, body,
        data_hub.attribution(used)), html=True)


def _send_chart(group):
    """Off by default. Set the repo variable SEND_CHART to 1 to get the price chart after an alert again."""
    if os.getenv("SEND_CHART") != "1":
        return
    try:
        import bot_chart  # imported here so a plotting problem can never stop an alert
        telegram_photo(bot_chart.make_chart(group.when), f"{group.name} | last 6h, dashed line = release")
    except Exception as error:
        log.warning("chart failed: %s", str(error)[:80])


# ---------------------------------------------------------------- one release time
class ReleaseGroup:
    """Every event released at the same minute. They are analysed and announced together, once."""

    def __init__(self, when, events, state):
        self.when = when
        self.events = sorted(events, key=lambda event: event.get("impact") != "High")   # red first, otherwise calendar order
        self.id = "G|" + when.isoformat()
        self.record = state.setdefault(self.id, {"t": when.isoformat()})                 # progress saved between runs
        self.when_ist = when.astimezone(IST)
        self.name = self.events[0]["title"] if len(self.events) == 1 else f"{len(self.events)} releases"


def _with_playbook(context, group):
    """The standard reaction for this kind of release, so the AI starts from it rather than reasoning backwards."""
    rules = playbook.for_events(group.events)
    return f"{context}\n\n{rules}" if rules else context


def _send_pre_release(group):
    snapshot = price_snapshot(group.when)
    context, used, _ = data_hub.context()
    context = _with_playbook(context, group)
    history = mem.history_block_multi([(event["title"], None, None) for event in group.events])
    log.info("memory given to the AI:\n%s", _memory_part(history))
    text, error = _try_ai(lambda: gemini(pre_prompt(group.events, snapshot, history, context)))
    if text:
        body = fmt.render_brief(text)
    else:
        body = (f"<i>AI analysis is unavailable right now ({fmt.esc(error)}).</i>\n\n<b>Typical past reactions (bot memory)</b>\n"
                + fmt.esc(_history_lines(group.events)))
    telegram(fmt.compose(
        fmt.header("⏰", "PRE-RELEASE", group.name, group.when_ist), _event_blocks(group.events),
        fmt.price_block(snapshot, mem.CORE, "MARKETS NOW · 24h move", "chg_24h_pct"), body,
        data_hub.attribution(used)), html=True)
    mem.log_brief({
        "id": group.id, "t": group.when.isoformat(), "title": group.name,
        "events": [{"title": event["title"], "forecast": event.get("forecast"),
                    "previous": event.get("previous")} for event in group.events],
        "text": (text or "")[:1800],
    })
    _push_heads_up(group)
    group.record["pre"] = True


def _push_heads_up(group):
    """
    A heads-up on the phone before the release, opening the brief.

    The brief used to be visible only in Telegram or by opening the app on the off chance. This is
    the one notification that lets you act rather than react, so it carries the numbers to beat.
    It rings for the releases that matter and stays silent for the rest - never louder than the
    release itself, which gets its own push a few minutes later.
    """
    first = group.events[0]
    title = first["title"] + (f" + {len(group.events) - 1} more" if len(group.events) > 1 else "")
    expected = [f"forecast {first['forecast']}" if first.get("forecast") else "",
                f"previous {first['previous']}" if first.get("previous") else ""]
    when = group.when_ist.strftime("%I:%M %p").lstrip("0")
    push.send(title, note=" · ".join([f"due {when}"] + [part for part in expected if part]),
              link="brief/" + requests.utils.quote(group.id, safe=""),
              level="normal" if push.urgency(title) == "loud" else "quiet")


def _fed_statement_changes(group):
    """For a Fed decision: what the new statement says differently from the last one. None otherwise."""
    titles = " ".join(event["title"].lower() for event in group.events)
    if not any(word in titles for word in FED_DECISION_WORDS):
        return None
    return fed_statement.changes_for(group.when)


def _is_qualitative(event):
    title = event["title"].lower()
    return any(word in title for word in QUALITATIVE_WORDS)


def _collect_actuals(events, actuals, record=None):
    """Every actual it can get: the feed and official sources first, then ONE search for the group's remaining
    events whose pacing allows it (B49). `record` is the group's saved progress (pacing lives there)."""
    search = []
    for event in events:
        if event["_id"] in actuals:
            continue
        if _is_qualitative(event):               # words, not a number: nothing to look up or wait for
            actuals[event["_id"]] = {"v": QUALITATIVE_VALUE, "src": QUALITATIVE_SOURCE}
            continue
        value, source = _free_actual(event)
        if value is not None:
            actuals[event["_id"]] = {"v": value, "src": source}
        elif _lookup_due(record, event["_id"]):
            search.append(event)
        else:
            log.info("%s: searched recently, not found yet; next search after the pause", event["title"])
    for event_id, (value, ref) in web_actuals(search, record).items():
        actuals[event_id] = {"v": value, "src": WEB_SEARCH_SOURCE, "ref": ref}     # ref: the source it named


def _post_release_step(group, minutes_since):
    """Collect the actuals, then send one combined analysis (or a data-only alert if the AI is down)."""
    record = group.record
    actuals = record.setdefault("actuals", {})

    if not record.get("basic"):                       # first pass: gather the numbers
        _collect_actuals(group.events, actuals, record)
        missing = [event for event in group.events if event["_id"] not in actuals]
        if not actuals or (missing and minutes_since < GROUP_WAIT_MIN):
            log.info("%s: waiting for actuals (%d missing)", group.name, len(missing))
            if not actuals and minutes_since >= GROUP_WAIT_MIN:
                _send_waiting_notice(group)
            return
        record["pending"] = [event["_id"] for event in missing]

    values = {key: item["v"] for key, item in actuals.items()}
    sources = {key: item["src"] for key, item in actuals.items()}
    snapshot = price_snapshot(group.when)
    context, used, _ = data_hub.context()
    context = _with_playbook(context, group)
    statement = _fed_statement_changes(group)
    if statement:
        context = f"{context}\n\n{statement['prompt']}"
    statement_block = statement["telegram"] if statement else ""
    history_items = [
        (event["title"], mem.surprise(values[event["_id"]], event.get("forecast")),
         mem.vs_previous(values[event["_id"]], event.get("previous")))
        for event in group.events if event["_id"] in values
    ]
    text, error = _try_ai(lambda: gemini_view(
        post_prompt(group.events, values, snapshot, mem.history_block_multi(history_items), context)))
    title = fmt.header("📊", "RELEASED", group.name, group.when_ist)

    if text is None:                                  # AI unavailable: send the data now, retry the analysis on the next runs
        if not record.get("basic"):
            note = f"<i>AI conclusion unavailable right now ({fmt.esc(error)}). It will follow here if the AI recovers within 90 minutes.</i>"
            _send_release_message(title, group, values, sources, snapshot, note, [], statement_block)
            alert_id = _log_to_history(group.events, values, snapshot, "", group.id)
            push.send(group.name, note="numbers are out, analysis to follow", alert_id=alert_id,
                      alert=mem.card(mem.find(alert_id)))
            record["basic"] = True
            record["alert_id"] = alert_id              # so the late analysis can find its alert again
        return

    if record.get("basic"):                           # the data went out earlier; this is the delayed analysis
        telegram(fmt.compose(fmt.header("🧠", "ANALYSIS (delayed)", group.name, group.when_ist),
                             mem.render_conclusion(text), data_hub.attribution(used)), html=True)
        # the app's copy of this alert has been empty since release; fill it, then say so
        if record.get("alert_id") and mem.attach_view(record["alert_id"], text):
            push.send(group.name, bias=mem.parse_bias(text), note="analysis is in",
                      alert_id=record["alert_id"], level="normal", alert=mem.card(mem.find(record["alert_id"])))
    else:
        _send_release_message(title, group, values, sources, snapshot, mem.render_conclusion(text), used, statement_block)
        alert_id = _log_to_history(group.events, values, snapshot, text, group.id)
        record["alert_id"] = alert_id                  # B49.1: a late material figure is reassessed against it
        push.send(group.name, bias=mem.parse_bias(text), alert_id=alert_id, alert=mem.card(mem.find(alert_id)))
    _send_chart(group)
    record["post"] = True
    _send_month_recap(group)
    _refresh_week(group)


def _send_month_recap(group):
    """After the CPI analysis has gone out, one short recap of the month between this CPI and the last."""
    if group.record.get("recap") or not monthly_recap.is_cpi_day(group.events):
        return
    group.record["recap"] = True
    text = monthly_recap.message(ask=gemini)
    if text:
        telegram(text, html=True)
        log.info("month-in-review sent")


def _refresh_week(group):
    """
    Rewrite the week's view after a release big enough to reshape it, without alerting again.

    A frozen weekly view goes wrong quickly: a Fed decision on Wednesday would leave the app
    showing last Friday's reading of the week until this Friday. Only inflation, jobs and the
    central bank qualify - the bot alerts on eight to ten releases a week, and rewriting on all of
    them would make the week slide a slower copy of the day slide.

    The file is updated; no Telegram message. The Friday job is still what sends the write-up, so
    this costs one extra AI call on the handful of days that genuinely change the picture.
    """
    if group.record.get("week_refreshed") or not playbook.is_major(group.events):
        return
    group.record["week_refreshed"] = True
    try:
        if weekly_recap.message(ask=gemini):
            log.info("week-in-review rebuilt after %s", (group.events[0] or {}).get("title", "a release"))
    except Exception as error:
        log.info("could not rebuild the week: %s", str(error)[:120])


def _send_waiting_notice(group):
    """The release time has passed but no actual could be found: say so once, instead of staying silent."""
    if group.record.get("waiting_notice"):
        return
    telegram(fmt.compose(
        fmt.header("📊", "RELEASED", group.name, group.when_ist), _event_blocks(group.events, {}),
        "<i>The numbers could not be found yet (the calendar feed has no actuals and the web lookup found none). "
        "The bot keeps trying until 90 minutes after the release and will send the analysis as soon as they appear.</i>"),
        html=True)
    group.record["waiting_notice"] = True


def _send_late_actuals(group):
    """
    Actuals that arrived after the main alert. B49.1: when one of them is a material surprise on a core or high-
    impact release, ONE reassessment runs with all the figures and the earlier conclusion, and replaces the data-only
    update (its conclusion is logged and graded; the phone hears only if the gold view changed). Otherwise, or when
    the AI fails, the short data-only update goes out exactly as before.
    """
    still_pending, late = [], {}
    events = [e for e in group.events if e["_id"] in group.record["pending"]]
    found = {}
    _collect_actuals(events, found, group.record)      # free sources first, then one paced search (B49)
    for event in events:
        if event["_id"] in found:
            late[event["_id"]] = found[event["_id"]]["v"]
            group.record.setdefault("actuals", {})[event["_id"]] = found[event["_id"]]
        else:
            still_pending.append(event["_id"])
    if late:
        late_events = [event for event in group.events if event["_id"] in late]
        snapshot = price_snapshot(group.when)
        material = [event for event in late_events if material_surprise(event, late[event["_id"]])]
        if not (material and not group.record.get("reassessed") and _reassess_late(group, late_events, late, material,
                                                                                    snapshot)):
            telegram(fmt.compose(
                fmt.header("🔔", "UPDATE", "late actuals", group.when_ist), _event_blocks(late_events, late),
                "<i>The conclusion above did not include these. Check whether they change the view.</i>"), html=True)
            _log_to_history(late_events, late, snapshot, "", group.id)
    group.record["pending"] = still_pending


def material_surprise(event, value):
    """
    A late figure that may change the conclusion: a core or high-impact release (gold_lens.release_tier) whose
    actual misses the forecast (else the previous) by 0.1 point or more for a percentage, or 5% or more otherwise.
    Qualitative and unreadable values never count.
    """
    if value == QUALITATIVE_VALUE or not (gold_lens.release_tier([event]) == "core"
                                          or str(event.get("impact") or "").lower() == "high"):
        return False
    actual = mem._num(value)
    base_text = event.get("forecast") or event.get("previous")
    base = mem._num(base_text)
    if actual is None or base is None:
        return False
    if str(base_text).strip().endswith("%"):
        return abs(actual - base) >= 0.1 - 1e-9
    return abs(actual - base) >= 0.05 * max(abs(base), 1e-9)


def _reassess_late(group, late_events, late, material, snapshot):
    """One post-release analysis with every figure now known and the earlier conclusion. True when it went out."""
    record = group.record
    earlier = mem.find(record["alert_id"]) if record.get("alert_id") else None
    values = {key: item["v"] for key, item in record.get("actuals", {}).items()}
    sources = {key: item["src"] for key, item in record.get("actuals", {}).items()}
    names = ", ".join(f"{event['title']} {late[event['_id']]} (forecast {event.get('forecast') or '-'})" for event in material)
    try:
        context, used, _ = data_hub.context()
        context = (f"{_with_playbook(context, group)}\n\nLATE FIGURES, released after the first conclusion: {names}.\n"
                   f"EARLIER CONCLUSION (written without them): {(earlier or {}).get('view') or 'not available'}\n"
                   "Reassess with ALL the figures: keep the earlier view where the late ones do not change it, and say "
                   "plainly in CHANGED what they change.")
        history_items = [(event["title"], mem.surprise(values[event["_id"]], event.get("forecast")),
                          mem.vs_previous(values[event["_id"]], event.get("previous")))
                         for event in group.events if event["_id"] in values]
        text, error = _try_ai(lambda: gemini_view(
            post_prompt(group.events, values, snapshot, mem.history_block_multi(history_items), context)))
    except Exception as error:
        log.warning("late reassessment failed: %s", str(error)[:120])
        return False
    if text is None:
        log.info("late reassessment unavailable (%s): the data-only update goes out", error)
        return False
    record["reassessed"] = True
    telegram(fmt.compose(fmt.header("🧠", "ANALYSIS (updated: late figures)", group.name, group.when_ist),
                         _event_blocks(late_events, late, sources), mem.render_conclusion(text),
                         data_hub.attribution(used)), html=True)
    alert_id = _log_to_history(late_events, late, snapshot, text, group.id)
    before = ((earlier or {}).get("bias") or {}).get("Gold")
    after = (mem.parse_bias(text) or {}).get("Gold")
    log.info("late figures reassessed (%s): gold %s -> %s", names, before, after)
    if after and after != before:                      # few notifications: only when the gold view changed
        push.send(group.name, bias=mem.parse_bias(text), note="late figures change the gold view",
                  alert_id=alert_id, alert=mem.card(mem.find(alert_id)))
    return True


def process(group, now):
    """Advance one release group as far as the clock allows. Returns True if its saved progress changed."""
    minutes_to_release = (group.when - now).total_seconds() / 60
    minutes_since = -minutes_to_release
    record, changed = group.record, False

    if not record.get("pre") and PRE_WINDOW[0] <= minutes_to_release <= PRE_WINDOW[1]:
        tier = gold_lens.release_tier(group.events)
        record["tier"] = tier
        if tier == "conditional" and gold_lens.RELEASE_FILTER == "on":
            # B49: a routine foreign or minor release gets no standalone pre-release analysis; its post-release
            # analysis is untouched (a surprise there is caught as before), and it stays in the calendar
            log.info("%s: conditional release, pre-release analysis skipped (RELEASE_FILTER=on)", group.name)
            record["pre"] = "skipped"
        else:
            if tier == "conditional":
                log.info("%s: conditional release - RELEASE_FILTER=%s would skip this pre-release analysis",
                         group.name, gold_lens.RELEASE_FILTER)
                record["pre_would_skip"] = gold_lens.RELEASE_FILTER == "shadow"
            _send_pre_release(group)
        changed = True
    if not record.get("post") and POST_WINDOW[0] <= minutes_since <= POST_WINDOW[1]:
        _post_release_step(group, minutes_since)
        changed = True
    if record.get("post") and record.get("pending") and minutes_since <= POST_WINDOW[1]:
        _send_late_actuals(group)
        changed = True
    return changed


def _weekly_due(now):
    """
    True on a Friday evening when the week has not been written yet today.

    No flag, deliberately. An environment variable that makes main() return early is a switch that
    silently stops the bot if anyone forgets to turn it off, and nothing would say so - the runs
    would stay green while no release was ever analysed again. A day and a clock cannot be left on.
    21:00 UTC is after the US cash close, so the week is finished by then.
    """
    if now.weekday() != 4 or now.hour < 21:
        return False
    try:
        return json.loads(weekly_recap.STORE.read_text())["built"][:10] != now.date().isoformat()
    except Exception:
        return True                                   # never written, or unreadable: write it


# ---------------------------------------------------------------- entry point
def main():
    if os.getenv("SEND_RECAP") == "1":                # manual run: send the month-in-review and nothing else
        text = monthly_recap.message(ask=gemini)
        telegram(text, html=True) if text else log.info("nothing to recap yet")
        return

    if os.getenv("SEND_WEEK_RECAP") == "1":
        # A one-off, for writing the first week by hand. Leaving this variable set would stop the
        # bot analysing anything, because it returns here on every run - the weekly write-up is
        # otherwise automatic, below, and needs no flag at all.
        log.info("week in review written" if weekly_recap.message(ask=gemini) else "too thin a week to recap")
        return

    state = load_state()
    now = now_utc()

    events_by_minute = {}                             # ONE alert per release time
    for event in load_events():
        events_by_minute.setdefault(event["_when"].replace(second=0, microsecond=0), []).append(event)

    changed = False
    for when in sorted(events_by_minute):
        group = ReleaseGroup(when, events_by_minute[when], state)
        changed = process(group, now) or changed

    if _weekly_due(now):
        log.info("week in review written" if weekly_recap.message(ask=gemini) else "too thin a week to recap")

    if changed:
        save_state(state)
    else:
        log.info("Nothing due.")


if __name__ == "__main__":
    main()
