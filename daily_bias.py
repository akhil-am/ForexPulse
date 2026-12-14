"""
The day's bias: what everything that happened today adds up to for Nasdaq, Gold, Oil and the Dollar.

The app's DAY slide and market tile used to show whatever the latest alert said. A view on a data
release is a reading of everything known so far, so for releases "newest wins" was sound. Breaking
news is not like that: an alert on a side story ("Israeli strikes in Gaza") says "Oil flat" because
that headline does not move oil, and on 14 Dec it overwrote twenty Iran-Hormuz calls that all said
oil up. The day's picture was decided by whichever minor headline landed last.

Now the day is read as a whole: the day's releases, the strongest breaking stories with the calls
the bot made on each, how often each asset was called which way, and how prices actually moved, go
to one short AI call that writes the day's bias in the alert format. It is rebuilt only when
something new has landed, at most every REBUILD minutes (a release rebuilds it at once), on the
cheaper scoring model and without web search: it reasons over the bot's own record, so it has
nothing to look up and nothing to invent.

Written by news_monitor.py only (one writer per state file). Read by app_data.py. When the AI is
unavailable the app falls back to a weighted tally of the same calls (app_data.tally_view).
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot_memory as mem
from botlog import get_logger

log = get_logger("daybias")

STORE = Path("daily_bias.json")
DAY_HOURS = 20                   # the same "today" the app uses, so an overnight release still counts
REBUILD = timedelta(minutes=30)  # breaking news rebuilds the day at most this often; a release, at once
TOP_STORIES = 14                 # breaking stories listed in full, strongest first
IST = timezone(timedelta(hours=5, minutes=30))
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar"}
FORCE = {"slight": "slightly ", "strong": "strongly ", "normal": ""}


def window(records, now):
    """Today's live calls, oldest first."""
    since = (now - timedelta(hours=DAY_HOURS)).isoformat()
    return sorted((r for r in records if not r.get("backfill") and r.get("t", "") >= since and r.get("bias")),
                  key=lambda r: r["t"])


def _calls(record):
    strength = record.get("strength") or {}
    return ", ".join(f"{SHORT.get(a, a)} {FORCE.get(strength.get(a), '')}{w}"
                     for a, w in (record.get("bias") or {}).items())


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
        story = latest.get("story") or ""
        if story:
            line += f". Read: {mem._clip(story, 160)}"
        out.append((int(best.get("score") or 0), line))
    return sorted(out, key=lambda pair: -pair[0])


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
                     for a, c in counts.items() if a in SHORT)


def moves(snapshot):
    return ", ".join(f"{SHORT.get(name, name)} {v['chg_24h_pct']:+.2f}%"
                     for name, v in (snapshot or {}).items()
                     if name in SHORT and isinstance(v, dict) and v.get("chg_24h_pct") is not None)


def prompt(records, snapshot, previous):
    news = stories(records, dated=True)       # the window runs back into yesterday evening
    listed = [line for _, line in news[:TOP_STORIES]]
    left = len(news) - len(listed)
    data = releases(records)
    before = ""
    if previous and previous.get("text"):
        before = (f"\nYOUR DAY VIEW AT {datetime.fromisoformat(previous['built']).astimezone(IST):%H:%M} IST:\n"
                  + "\n".join(line for line in previous["text"].splitlines()
                              if line.split(":")[0].strip().upper() in ("NASDAQ", "GOLD", "OIL", "DOLLAR", "STORY")) + "\n")
    return f"""You are the desk's senior market strategist. Write TODAY'S overall bias for Nasdaq 100 futures, gold, WTI oil
and the US dollar index, from everything below: the bot's alerts of the last {DAY_HOURS} hours and the calls it made.

RELEASES TODAY:
{chr(10).join(data) or "none"}

BREAKING STORIES TODAY, strongest first{f" ({left} smaller ones not listed)" if left > 0 else ""}:
{chr(10).join(listed) or "none"}

HOW OFTEN EACH ASSET WAS CALLED WHICH WAY TODAY (every alert counted once): {tally(records) or "none"}
PRICES, 24-HOUR CHANGE NOW: {moves(snapshot) or "unavailable"}
{before}
HOW TO JUDGE:
- Weigh by importance, not by count or by what came last. A headline that does not touch an asset says nothing
  about it: its "flat" means "no effect", not "the day is flat". A later minor story never overrides the day's main driver.
- The day's main driver (the story or release that matters most for these four) sets the tone; say what it is.
- If the prices disagree with the calls, say so in CONFIDENCE and lean on what is confirmed.
- Use only the information above; invent no facts, numbers or events.

OUTPUT FORMAT. Reply with ONLY these ten lines, plain text, no markdown, nothing before or after:
THEME: <the day's main driver in 8 words at most, written as a headline>
NASDAQ: <Slightly bearish|Bearish|Strongly bearish|Neutral|Slightly bullish|Bullish|Strongly bullish> bias - <one sentence, 20 words at most: why, today>
GOLD: <one of the same seven> bias - <one sentence, 20 words at most>
OIL: <one of the same seven> bias - <one sentence, 20 words at most>
DOLLAR: <one of the same seven> bias - <one sentence, 20 words at most>
STORY: <2 short sentences: what today has been about, and why it matters for these four>
OUTLOOK: <one sentence: how the rest of the day leans>
CHANGED: <one short sentence against your earlier day view above, or 'First view today'>
CONFIDENCE: <Low|Medium|High> - <10 words at most>
WATCH: <one short line: the one development that would flip today's view>
Pick the strength honestly: 'strongly' only when the day points one way with little against it. Neutral means
genuinely two-sided."""


def load():
    try:
        stored = json.loads(STORE.read_text())
        return stored if isinstance(stored, dict) else None
    except Exception:
        return None


def due(records, stored, now):
    """True when something new has landed since the stored view, and it is time to read the day again."""
    if not records:
        return False
    if not stored or stored.get("built", "") < (now - timedelta(hours=DAY_HOURS)).isoformat():
        return True
    newer = [r for r in records if r["t"] > stored.get("covers", "")]
    if not newer:
        return False
    if any(r.get("kind") == "scheduled" for r in newer):
        return True                       # a release changes the day: no waiting
    return now - datetime.fromisoformat(stored["built"]) >= REBUILD


def theme(text):
    for line in (text or "").splitlines():
        if line.strip().upper().startswith("THEME:"):
            return line.split(":", 1)[1].strip().strip("*").strip() or None
    return None


def refresh(records, ask, snapshot_fn, now=None):
    """Rebuild the day's bias when due. Returns True if the file changed. Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        today = window(records, now)
        stored = load()
        if not due(today, stored, now):
            return False
        try:
            snapshot = snapshot_fn(now)
        except Exception as error:
            log.warning("no prices for the day view: %s", str(error)[:80])
            snapshot = {}
        previous = stored if stored and stored.get("built", "") >= (now - timedelta(hours=DAY_HOURS)).isoformat() else None
        text = mem.ensure_format(ask(prompt(today, snapshot, previous)), ask)
        bias = mem.parse_bias(text)
        if len(bias) < 4:
            log.warning("day view unreadable (%s); keeping the last one", ", ".join(mem.unreadable(text)) or "empty")
            return False
        said = mem.parse_conclusion(text)
        payload = {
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
            "text": text,
        }
        STORE.write_text(json.dumps(payload, indent=1))
        log.info("day view rebuilt from %d alerts and %d releases: %s", payload["alerts"], payload["releases"],
                 ", ".join(f"{SHORT[a]} {w}" for a, w in bias.items()))
        return True
    except Exception as error:
        log.warning("day view not rebuilt: %s", str(error)[:200])
        return False
