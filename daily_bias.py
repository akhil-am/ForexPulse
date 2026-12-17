"""
The day's bias: what everything that happened today adds up to for Gold, Oil and the Dollar (and Nasdaq while
TRACK_NASDAQ is on, see assets.py).

The app's DAY slide and market tile used to show whatever the latest alert said. A view on a data
release is a reading of everything known so far, so for releases "newest wins" was sound. Breaking
news is not like that: an alert on a side story ("Israeli strikes in Gaza") says "Oil flat" because
that headline does not move oil, and on 14 Dec it overwrote twenty Iran-Hormuz calls that all said
oil up. The day's picture was decided by whichever minor headline landed last.

So the day is read as a whole, by one AI call on the analysis model. The first version gave it only
the day's alerts, and on 14 Dec it called gold bullish and oil strongly bullish on fifty war headlines
- while two independent reads with the wider picture (ChatGPT's and Claude's) both had gold bearish
and oil only slightly bullish: the Fed had just hiked, WTI was down 7% on the week, and gold fell
after most of the war headlines. The model was not wrong; it was blind. Now it is given:
  - the backdrop: the last week's releases (the Fed decision, CPI) and the stored week/month verdicts;
  - the trend: each asset's 1, 5 and 20-day change;
  - the market's verdict on the news: how each asset actually moved after each story's headlines;
  - the day's releases and strongest stories with the bot's call on each;
and rules that make prices outrank headlines. It answers in the alert format plus THEME and CHECK
(do prices confirm the headlines?). No web search: it reasons over data the bot already holds.

Every view is logged and graded at 1h/4h/24h like an alert (fill_grades), so the Record tab can say
whether the day view is actually right, not just plausible.

Written by news_monitor.py only (one writer per state file). Read by app_data.py. When the AI is
unavailable the app falls back to a weighted tally of the same calls (app_data.tally_view).
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yfinance as yf

import assets
import bot_memory as mem
import gold_lens
import rolls
from botlog import get_logger

log = get_logger("daybias")

STORE = Path("daily_bias.json")
LOG = Path("daily_bias_log.json")  # every view, with prices at the time and what happened after: graded
LOG_DAYS = 120
# bumped when the prompt changes, so a stored view is rebuilt on the new one; switching Nasdaq off or on
# changes the prompt too, so it rebuilds then as well
# B49: the gold lens (GOLD_LENS, on by default) changes the prompt and adds the DRIVERS line: 6/7; off: 4/5 as before
VERSION = (4 if assets.NASDAQ else 5) + (2 if gold_lens.LENS else 0)
BACKDROP_DAYS = 7                # releases this far back set the backdrop (the Fed, CPI, jobs)
BACKDROP_MAX = 20
TREND_SYMBOLS = {name: symbol for name, symbol in {"Gold": "GC=F", "Nasdaq": "NQ=F", "Oil (WTI)": "CL=F",
                                                   "DXY": "DX-Y.NYB", "US10Y": "^TNX"}.items() if assets.on(name)}
TREND_DAYS = (1, 5, 20)
GRADED = tuple(assets.keep(["Gold", "Nasdaq", "Oil (WTI)", "DXY"]))
DAY_HOURS = 20                   # the same "today" the app uses, so an overnight release still counts
# Routine breaking news rebuilds the day at most every REBUILD; a release, and breaking news that is material
# to the view (see material()), at once. Rollback to the pre-B44 behaviour: DAYVIEW_COOLDOWN_MINUTES=30 and
# DAYVIEW_MATERIAL_BYPASS=off.
REBUILD = timedelta(minutes=int(os.environ.get("DAYVIEW_COOLDOWN_MINUTES", "") or 120))
MATERIAL_BYPASS = os.environ.get("DAYVIEW_MATERIAL_BYPASS", "on").strip().lower() != "off"
MATERIAL_CHANGES = ("escalation", "de-escalation", "contradiction", "official", "figures", "policy")
LEVEL = {"slight": 1, "normal": 2, "strong": 3}
TOP_STORIES = 14                 # breaking stories listed in full, strongest first
IST = timezone(timedelta(hours=5, minutes=30))
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "US 10-year yield"}
# the followed markets, for the prompt (assets.py: Nasdaq only while TRACK_NASDAQ is on)
MARKETS = "Nasdaq 100 futures, gold,\nWTI oil and the US dollar index" if assets.NASDAQ else "gold, WTI oil and the US dollar index"
_LABELS7 = "<Slightly bearish|Bearish|Strongly bearish|Neutral|Slightly bullish|Bullish|Strongly bullish>"
_RESTS = [(key, rest) for key, rest in (("NASDAQ", "- <one sentence, 20 words at most: why, today>"),
                                        ("GOLD", "- <one sentence, 20 words at most>"),
                                        ("OIL", "- <one sentence, 20 words at most>"),
                                        ("DOLLAR", "- <one sentence, 20 words at most>")) if assets.on(key)]
VIEW_LINES = "\n".join(f"{key}: {_LABELS7 if i == 0 else '<one of the same seven>'} bias "
                       f"{'- <one sentence, 20 words at most: why, today>' if i == 0 else rest}"
                       for i, (key, rest) in enumerate(_RESTS))
_N = len(_RESTS) + 7 + (1 if gold_lens.LENS else 0)
N_LINES = {10: "ten", 11: "eleven", 12: "twelve"}.get(_N, str(_N))
# B49: for gold, which forces dominate and which pull against them; what would change the view stays in WATCH
DRIVERS_LINE = ("\nDRIVERS: <for gold: dominant - the force in charge now and the evidence it is; against - what pulls the "
                "other way, or 'none clear'>" if gold_lens.LENS else "")
N_ASSETS = {3: "three", 4: "four"}.get(len(_RESTS), str(len(_RESTS)))
FORCE = {"slight": "slightly ", "strong": "strongly ", "normal": ""}


def window(records, now):
    """Today's live calls, oldest first."""
    since = (now - timedelta(hours=DAY_HOURS)).isoformat()
    return sorted((r for r in records if not r.get("backfill") and r.get("t", "") >= since and r.get("bias")),
                  key=lambda r: r["t"])


def _calls(record):
    strength = record.get("strength") or {}
    return ", ".join(f"{SHORT.get(a, a)} {FORCE.get(strength.get(a), '')}{w}"
                     for a, w in (record.get("bias") or {}).items() if assets.on(a))


def _when(record, dated=False):
    return datetime.fromisoformat(record["t"]).astimezone(IST).strftime("%d %b %H:%M" if dated else "%H:%M")


def stories(records, dated=False):
    """
    The day's breaking alerts, one line per story, strongest first: [(score, line)].

    Alerts carrying a story id (from 14 Dec) are folded into one line with a count; older ones stand
    alone. The line keeps the story's strongest alert and its latest call, since a story's view moves on.
    """
    groups = {}
    for record in records:
        if record.get("kind") == "scheduled":
            continue
        key = record.get("story_id") or record["id"]
        groups.setdefault(key, []).append(record)
    out = []
    for members in groups.values():
        best = max(members, key=lambda r: (int(r.get("score") or 0), r["t"]))
        latest = members[-1]
        more = f" ({len(members)} alerts on this story, latest {_when(latest, dated)})" if len(members) > 1 else ""
        line = (f"{_when(best, dated)} IST [{best.get('score') or '?'}/10] {mem._clip(best['title'], 110)}{more}"
                f" - latest call: {_calls(latest)}")
        after = reaction(members)
        if after:
            line += f" | market after {'these headlines' if len(members) > 1 else 'it'}: {after}"
        story = latest.get("story") or ""
        if story:
            line += f". Read: {mem._clip(story, 160)}"
        out.append((int(best.get("score") or 0), line))
    return sorted(out, key=lambda pair: -pair[0])


def _summed(records):
    """Each asset's moves after these headlines, added up: {asset: (sum %, how many measured)}."""
    total = {}
    for record in records:
        for asset in GRADED:
            move = (record.get("reaction") or {}).get(asset)
            if isinstance(move, (int, float)):
                done = total.get(asset, (0.0, 0))
                total[asset] = (done[0] + move, done[1] + 1)
    return total


def reaction(records):
    """How each asset moved between each headline and its alert, summed: the market's own verdict on the story."""
    return ", ".join(f"{SHORT[a]} {v:+.2f}%" for a, (v, n) in _summed(records).items() if n)


def news_verdict(records):
    """The same, over every breaking headline today."""
    breaking = [r for r in records if r.get("kind") != "scheduled"]
    summed = _summed(breaking)
    if not summed:
        return ""
    return f"after all {len(breaking)} breaking headlines today, summed: " + ", ".join(
        f"{SHORT[a]} {v:+.2f}%" for a, (v, n) in summed.items() if n)


def releases(records):
    out = []
    for record in records:
        if record.get("kind") != "scheduled":
            continue
        figures = ""
        if record.get("actual") is not None:
            figures = f": actual {record['actual']} vs forecast {record.get('forecast') or 'n/a'}"
            if record.get("surprise"):
                figures += f" ({record['surprise']})"
        out.append(f"{_when(record, True)} IST {record['title']}{figures} - call: {_calls(record)}")
    return out


def tally(records):
    """How often each asset was called which way today, counting every alert once."""
    counts = {}
    for record in records:
        for asset, way in (record.get("bias") or {}).items():
            row = counts.setdefault(asset, {"up": 0, "down": 0, "flat": 0})
            row[way] = row.get(way, 0) + 1
    return "; ".join(f"{SHORT.get(a, a)} up {c['up']}, down {c['down']}, flat {c['flat']}"
                     for a, c in counts.items() if a in SHORT and assets.on(a))


def moves(snapshot):
    return ", ".join(f"{SHORT.get(name, name)} {v['chg_24h_pct']:+.2f}%"
                     for name, v in (snapshot or {}).items()
                     if name in SHORT and assets.on(name) and isinstance(v, dict) and v.get("chg_24h_pct") is not None)


def backdrop(all_records, now):
    """The last week's releases (the Fed, CPI, jobs) and the stored week/month verdicts: the setting the day happens in."""
    since = (now - timedelta(days=BACKDROP_DAYS)).isoformat()
    week = sorted((r for r in all_records if r.get("kind") == "scheduled" and not r.get("backfill")
                   and r.get("t", "") >= since), key=lambda r: r["t"])[-BACKDROP_MAX:]
    lines = releases(week)
    for name, path in (("Week", "weekly_recap.json"), ("Month", "monthly_recap.json")):
        try:
            recap = json.loads(Path(path).read_text())
        except Exception:
            continue
        verdict = ", ".join(f"{label.title()} {way}" for label, way in (recap.get("bias") or {}).items() if assets.on(label))
        data = " | ".join(recap.get("data") or [])[:400]
        lines.append(f"{name} in review ({recap.get('window', '')}, written {str(recap.get('built', ''))[:10]}): "
                     f"{data}" + (f" Verdict: {verdict}." if verdict else ""))
    return lines


def trend(fetch=None):
    """
    Each asset's 1, 5 and 20-day change from daily closes, with the yield in basis points.

    The futures are Yahoo's front-month series: a change whose span covers a contract switch is
    marked, because part of it may be the switch rather than the market.
    """
    fetch = fetch or (lambda symbol: yf.Ticker(symbol).history(period="3mo", interval="1d")["Close"].dropna())
    lines = []
    for name, symbol in TREND_SYMBOLS.items():
        try:
            close = fetch(symbol)
            if close is None or len(close) < 2:
                continue
            last, last_day = float(close.iloc[-1]), close.index[-1].date()
            parts = []
            for days in TREND_DAYS:
                if len(close) <= days:
                    continue
                then, then_day = float(close.iloc[-1 - days]), close.index[-1 - days].date()
                if name == "US10Y":
                    change = f"{(last - then) * 100:+.0f}bp"
                else:
                    change = f"{(last / then - 1) * 100:+.2f}%"
                spans = symbol in rolls.ROLLING and any(
                    start <= last_day and end >= then_day
                    for day in (last_day, then_day) for start, end, _, _ in rolls.windows(symbol, day))
                parts.append(f"{days} day{'s' if days > 1 else ''} {change}" + (" (spans a contract switch)" if spans else ""))
            level = f"{last:.3f}%" if name == "US10Y" else f"{last:,.2f}"
            lines.append(f"{SHORT[name]} {level}: " + ", ".join(parts))
        except Exception as error:
            log.info("no trend for %s: %s", name, str(error)[:80])
    return lines


APP_DATA = Path("docs/data/app.json")
AHEAD = timedelta(hours=24)


def still_to_come(now):
    """
    The high-impact releases due in the next 24 hours, from the calendar the app already publishes.

    Read from the app's data file rather than fetched again: ForexFactory limits how often its feed
    may be read, and the app job already reads it every run. None when the calendar is unknown, so
    the prompt can say so instead of letting the model claim a quiet day - on 15 Dec the first view
    said "no economic releases scheduled today" with US PPI due at 19:00 IST, because it was never told.
    """
    try:
        items = json.loads(APP_DATA.read_text()).get("upcoming")
    except Exception:
        return None
    if not isinstance(items, list):
        return None
    lines = []
    for item in items:
        try:
            when = datetime.fromisoformat(item["t"])
        except Exception:
            continue
        if now < when <= now + AHEAD:
            figures = ", ".join(f"{k} {item[k]}" for k in ("forecast", "previous") if item.get(k))
            lines.append(f"{when.astimezone(IST):%d %b %H:%M} IST {item.get('title', '')} ({item.get('country', '')})"
                         + (f": {figures}" if figures else ""))
    return lines


REVIEW_HORIZON = "4h"          # judged on the move 4 hours after each view: long enough to mean something
REVIEW_MIN = 3                 # at least this many graded views on an asset before it is ever raised
REVIEW_AGAINST = 2 / 3         # and the market went the other way after at least this share of them


def review(now, bands=None):
    """
    Calls the market has kept going against: the day view's own results, fed back to it.

    Deliberately narrow, so a call that is working is never touched: an asset is raised only when
    at least REVIEW_MIN of today's views on it have been graded at REVIEW_HORIZON and the market
    moved clearly the other way (beyond its flat band) after at least two thirds of them. Every
    other asset gets no line at all, so its prompt is exactly what it was. The line asks for the
    reason to be re-checked against the data, not for the call to be flipped.
    """
    since = (now - timedelta(hours=DAY_HOURS)).isoformat()
    bands = bands or {}
    lines = []
    for asset in GRADED:
        graded, against, moves = 0, 0, []
        called = None
        for entry in _load_log():
            if entry.get("t", "") < since:
                continue
            way = (entry.get("bias") or {}).get(asset)
            move = ((entry.get("out") or {}).get(REVIEW_HORIZON) or {}).get(asset)
            if way not in ("up", "down") or not isinstance(move, (int, float)):
                continue
            graded += 1
            band = bands.get(asset, mem.FLAT_BAND)
            if (way == "up" and move < -band) or (way == "down" and move > band):
                against += 1
            called = way
            moves.append(f"{move:+.2f}%")
        if graded >= REVIEW_MIN and against / graded >= REVIEW_AGAINST:
            lines.append(f"- {SHORT[asset]}: you called it {called} in {graded} views today; {REVIEW_HORIZON} later it had "
                         f"moved the other way after {against} of them ({', '.join(moves[-6:])}).")
    if not lines:
        return ""
    return ("\nYOUR CALLS THE MARKET HAS KEPT GOING AGAINST TODAY:\n" + "\n".join(lines) +
            "\nRe-check the reason for these calls against the data above. Keep a call if the data still supports it; "
            "change it if not. This says nothing about your other calls.\n")


def prompt(records, snapshot, previous, setting=(), trend_lines=(), coming=None, feedback=""):
    news = stories(records, dated=True)       # the window runs back into yesterday evening
    listed = [line for _, line in news[:TOP_STORIES]]
    left = len(news) - len(listed)
    data = releases(records)
    before = ""
    if previous and previous.get("text"):
        before = (f"\nYOUR DAY VIEW AT {datetime.fromisoformat(previous['built']).astimezone(IST):%H:%M} IST:\n"
                  + "\n".join(line for line in previous["text"].splitlines()
                              if line.split(":")[0].strip().upper() in assets.keep(["NASDAQ", "GOLD", "OIL", "DOLLAR"]) + ["STORY"]) + "\n")
    return f"""You are the desk's senior cross-asset strategist. Write TODAY'S overall bias for {MARKETS}, from everything below.

THE BACKDROP (last {BACKDROP_DAYS} days of releases with the bot's call on each, then the stored week and month reviews):
{chr(10).join(setting) or "none logged"}

THE TREND (daily closes; the latest day is still trading):
{chr(10).join(trend_lines) or "unavailable"}
PRICES, 24-HOUR CHANGE NOW: {moves(snapshot) or "unavailable"}

RELEASES TODAY:
{chr(10).join(data) or "none"}

STILL TO COME, NEXT 24 HOURS (high impact):
{chr(10).join(coming) if coming else "none scheduled" if coming is not None else "calendar unavailable - do not say there are no releases"}

BREAKING STORIES TODAY, strongest first{f" ({left} smaller ones not listed)" if left > 0 else ""}. "market after" is how each
asset moved between each headline and the bot's alert on it, summed over the story - the market's own verdict:
{chr(10).join(listed) or "none"}
THE MARKET'S VERDICT ON ALL TODAY'S NEWS: {news_verdict(records) or "not measured"}
HOW OFTEN EACH ASSET WAS CALLED WHICH WAY TODAY (every alert counted once): {tally(records) or "none"}
{before}{feedback}
{gold_lens.lens("day") + chr(10) if gold_lens.LENS else ""}HOW TO JUDGE (rules about evidence, not about markets: they hold whatever is driving the day):
- Find the driver from what moved. Line up each asset's moves (24 hours, the trend, after each story) with the
  dollar, the 10-year yield, the releases and the stories. The driver is whatever lines up with the moves today -
  it can be rates, the dollar, war, oil supply, growth or trade, and it can change from day to day.
- Every reason you give must be shown by the data above. Name a yield, dollar, supply or inventory effect only if
  the data shows it, and in the direction it shows (say "yields fell" if they fell). If the data does not cover a
  factor, do not use it as a reason.
- Prices outrank headlines. If an asset barely moved, or moved the other way, after a theme's headlines, that theme
  is not today's driver for that asset.
- New or continuation? Something already reported in earlier days or already in the trend is largely priced; only a
  genuinely new step (a new target, a confirmed supply loss, a ceasefire, a policy change) moves the day.
- Weigh by importance, never by count or by what came last. A headline that does not touch an asset says nothing
  about it: its "flat" call means "no effect", not "the day is flat".
- Strength and confidence: "strongly" and High confidence only when the moves, the trend and the driver all agree
  AND no high-impact release in the next 12 hours could reverse it. With such a release ahead, name it in WATCH and
  keep the strength at most "normal" for the assets it moves.
- Use only the information above; invent no facts, numbers or events. Say where the news is unverified.

OUTPUT FORMAT. Reply with ONLY these {N_LINES} lines, plain text, no markdown, nothing before or after:
THEME: <the day's main driver in 8 words at most, written as a headline>
{VIEW_LINES}
STORY: <2 short sentences: what today is really about, and why it matters for these {N_ASSETS}>{DRIVERS_LINE}
OUTLOOK: <one sentence: how the rest of the day leans, naming the release still to come that matters most, if any>
CHANGED: <one short sentence against your earlier day view above, or 'First view today'>
CONFIDENCE: <Low|Medium|High> - <10 words at most>
WATCH: <one short line: the one development that would flip today's view>
CHECK: <one sentence with numbers: do today's prices confirm or contradict the headlines?>
Pick the strength honestly: 'strongly' only when the day, the trend and the prices all point one way. Neutral means
genuinely two-sided."""


def load():
    try:
        stored = json.loads(STORE.read_text())
        return stored if isinstance(stored, dict) else None
    except Exception:
        return None


def _lean(record, asset):
    """A call as a signed strength: +3 strongly bullish ... -3 strongly bearish, 0 flat or no call."""
    way = ((record or {}).get("bias") or {}).get(asset)
    if way not in ("up", "down"):
        return 0
    return (1 if way == "up" else -1) * LEVEL.get(((record or {}).get("strength") or {}).get(asset), 2)


def material(newer, stored, records):
    """
    Why the breaking news since the stored view cannot wait for the cooldown (B44); [] when it can.

    Read from what the new alerts already say - their calls and the scorer's change class - so deciding
    costs no AI call. Material:
      - an escalation, de-escalation, contradiction, official confirmation, new figures or a policy change;
      - a call against the day view on an asset (bullish against bearish), unless the view has already read
        that same call from that story and kept its own (a long story repeating itself is not news to it);
      - a strong call on an asset the view has as neutral, or a call two steps stronger than the view's own,
        new from that story;
      - a 10, or a 9 on a story the view has not yet seen at 9.
    "If unsure, reassess": an alert with no story to compare with counts as new, and a view with no call on
    an asset is treated as neutral there.
    """
    reasons = []
    covered = [r for r in records if r["t"] <= stored.get("covers", "")]
    for record in newer:
        if record.get("kind") == "scheduled":
            continue
        what = mem._clip(record.get("title") or "", 60)
        if record.get("change") in MATERIAL_CHANGES:
            reasons.append(f"{record['change']}: {what}")
        story = record.get("story_id")
        before = [r for r in covered if story and r.get("story_id") == story]
        prev = before[-1] if before else None
        for asset in GRADED:
            mine, view = _lean(record, asset), _lean(stored, asset)
            theirs = _lean(prev, asset) if prev else None
            new_from_story = theirs is None or abs(mine) > abs(theirs) or mine * theirs <= 0
            if mine * view < 0 and new_from_story:
                reasons.append(f"against the day view on {SHORT[asset]}: {what}")
            elif view == 0 and abs(mine) == 3 and new_from_story:
                reasons.append(f"strong call on {SHORT[asset]}, neutral in the day view: {what}")
            elif mine * view > 0 and abs(mine) - abs(view) >= 2 and new_from_story:
                reasons.append(f"much stronger on {SHORT[asset]} than the day view: {what}")
        score = _score(record)
        if score >= 10 or (score >= 9 and not any(_score(r) >= 9 for r in before)):
            reasons.append(f"{score}/10 headline: {what}")
    return reasons


def _score(record):
    try:
        return int(record.get("score") or 0)
    except (TypeError, ValueError):
        return 0


def due(records, stored, now, why=None):
    """
    True when something new has landed since the stored view, and it is time to read the day again.
    `why`, when given, is filled with the reasons (for the B44 counters and the review).
    """
    why = [] if why is None else why
    if not records:
        return False
    if not stored or stored.get("built", "") < (now - timedelta(hours=DAY_HOURS)).isoformat() \
            or stored.get("version") != VERSION:
        why.append("new day view")
        return True
    newer = [r for r in records if r["t"] > stored.get("covers", "")]
    if not newer:
        return False
    if any(r.get("kind") == "scheduled" for r in newer):
        why.append("release")
        return True                       # a release changes the day: no waiting
    if now - datetime.fromisoformat(stored["built"]) >= REBUILD:
        why.append("cooldown over")
        return True
    if MATERIAL_BYPASS:
        found = material(newer, stored, records)
        if found:
            why.extend(["material"] + found)
            return True
    why.append(f"waiting: {len(newer)} alert{'s' if len(newer) > 1 else ''} for the next view")
    return False


def line(text, label):
    """One labelled line of the answer that the alert parser does not read (THEME, CHECK)."""
    for row in (text or "").splitlines():
        row = row.strip().lstrip("*").strip()
        if row.upper().startswith(label + ":"):
            return row.split(":", 1)[1].strip().strip("*").strip() or None
    return None


def theme(text):
    return line(text, "THEME")


def refresh(records, ask, snapshot_fn, now=None, trend_fn=None, report=None):
    """
    Rebuild the day's bias when due. Returns True if the file changed. Never raises.
    `report`, when given (a list), gets the reasons it was or was not rebuilt, for the B44 counters.
    """
    now = now or datetime.now(timezone.utc)
    try:
        today = window(records, now)
        stored = load()
        why = report if report is not None else []
        if not due(today, stored, now, why):
            return False
        try:
            snapshot = snapshot_fn(now)
        except Exception as error:
            log.warning("no prices for the day view: %s", str(error)[:80])
            snapshot = {}
        previous = stored if stored and stored.get("built", "") >= (now - timedelta(hours=DAY_HOURS)).isoformat() \
            and stored.get("version") == VERSION else None
        try:
            bands = mem.flat_bands(mem._load(mem.OUTCOMES, {})).get(REVIEW_HORIZON) or {}
        except Exception:
            bands = {}
        text = mem.ensure_format(ask(prompt(today, snapshot, previous, backdrop(records, now), (trend_fn or trend)(),
                                            still_to_come(now), review(now, bands))), ask)
        bias = mem.parse_bias(text)
        if len(bias) < len(GRADED):
            log.warning("day view unreadable (%s); keeping the last one", ", ".join(mem.unreadable(text)) or "empty")
            return False
        said = mem.parse_conclusion(text)
        payload = {
            "version": VERSION,
            "built": now.isoformat(timespec="seconds"),
            "covers": today[-1]["t"],                 # the newest alert this view has read
            "alerts": sum(r.get("kind") != "scheduled" for r in today),
            "releases": sum(r.get("kind") == "scheduled" for r in today),
            "theme": theme(text),
            "bias": bias,
            "strength": mem.parse_strength(text),
            "views": {asset: mem._split_label(said.get(key, ""))[1] for key, _, asset in mem.CARDS if key in said},
            "story": said.get("STORY"),
            "confidence": mem.confidence(text),
            "check": line(text, "CHECK"),
            "drivers": line(text, "DRIVERS") if gold_lens.LENS else None,   # B49: gold's dominant and opposing forces
            "why": [w for w in why if not w.startswith("waiting")][:6],   # B44: what prompted this rebuild
            "text": text,
        }
        STORE.write_text(json.dumps(payload, indent=1))
        _log_view(payload, snapshot)
        log.info("day view rebuilt from %d alerts and %d releases: %s", payload["alerts"], payload["releases"],
                 ", ".join(f"{SHORT[a]} {w}" for a, w in bias.items()))
        return True
    except Exception as error:
        log.warning("day view not rebuilt: %s", str(error)[:200])
        return False


# ---------------------------------------------------------------- the track record
def _load_log(path=None):
    try:
        stored = json.loads((path or LOG).read_text())
        return stored if isinstance(stored, list) else []
    except Exception:
        return []


def _log_view(payload, snapshot):
    """Keep the view with the prices it was written at, so it can be graded like an alert."""
    ref = {a: snapshot[a]["now"] for a in GRADED
           if isinstance(snapshot.get(a), dict) and isinstance(snapshot[a].get("now"), (int, float))}
    entry = {"id": f"day|{payload['built']}", "t": payload["built"], "title": payload.get("theme") or "Day view",
             "bias": payload["bias"], "strength": payload.get("strength") or {},
             "confidence": payload.get("confidence"), "ref": ref, "out": {}}
    if payload.get("mode"):
        entry["mode"] = payload["mode"]          # hourly mode only (macro_hourly.py): the recaps read these entries
    cutoff = (datetime.fromisoformat(payload["built"]) - timedelta(days=LOG_DAYS)).isoformat()
    kept = [e for e in _load_log() if e.get("t", "") >= cutoff and e.get("id") != entry["id"]]
    LOG.write_text(json.dumps(kept + [entry], indent=1))


def fill_grades(now=None, reader=None, path=None):
    """
    Measure what each asset did 1h, 4h and 24h after each day view, as the alerts are measured
    (contract switches taken out). Grades are worked out when read (app_data), against the same
    flat bands as the alerts. `path` grades another log of the same shape (the chart-read trial's).
    Returns True if the log changed. Never raises.
    """
    now = now or datetime.now(timezone.utc)
    path = path or LOG
    try:
        entries = _load_log(path)
        todo = [e for e in entries if e.get("ref") and any(
            h not in (e.get("out") or {}) and datetime.fromisoformat(e["t"]) + timedelta(minutes=m) <= now
            for h, m in mem.HORIZONS.items())]
        if not todo:
            return False
        px_at, rolled = reader or mem.price_reader()
        changed = False
        for entry in todo:
            t = datetime.fromisoformat(entry["t"])
            out = entry.setdefault("out", {})
            for h, minutes in mem.HORIZONS.items():
                due_at = t + timedelta(minutes=minutes)
                if h in out or now < due_at:
                    continue
                res = {}
                for asset, ref in entry["ref"].items():
                    symbol = mem.TRACKED.get(asset)
                    if not symbol:            # a market no longer followed (Nasdaq since b45): skip it, grade the rest
                        continue
                    price = px_at(symbol, due_at)
                    if ref and price:
                        res[asset] = round((price / rolled(symbol, t, due_at) / ref - 1) * 100, 2)
                if res:
                    out[h], changed = res, True
                elif now > due_at + timedelta(days=2):
                    out[h], changed = {"na": True}, True   # market shut or no data: stop retrying
        if changed:
            path.write_text(json.dumps(entries, indent=1))
        return changed
    except Exception as error:
        log.warning("day view grading skipped: %s", str(error)[:200])
        return False
