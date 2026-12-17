"""
Month in review: what the month's data and news, taken together, mean for Gold, Oil and the Dollar (and Nasdaq
while TRACK_NASDAQ is on).

CPI is the natural month marker, so once the CPI analysis has gone out this sends one short alert
covering everything released since the previous CPI: the jobs numbers, the Fed, inflation, energy.
Not price history - the charts already show that - but what the run of data adds up to.

Everything fed to the AI comes from the bot's own logged releases (actual against forecast), so the
summary can only draw on numbers the bot actually saw.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import assets
import bot_memory as mem
import daily_bias
import formatting as fmt
from botlog import get_logger

log = get_logger("recap")

CPI_TITLE = re.compile(r"\bcpi\b|consumer price index", re.I)
STORE = Path("monthly_recap.json")   # the recap, kept so the app can show it on the home screen
MAX_WINDOW_DAYS = 70          # guard against a gap in the history making a silly window
MAX_FACTS = 28                # releases sent to the AI, newest first
LABELS = ("DATA", "GOLD", "NASDAQ", "OIL", "DOLLAR")
# the NASDAQ line of the answer, only while Nasdaq is followed (assets.py); weekly_recap uses it too
NASDAQ_LINE = "NASDAQ: <one of the same seven> - <one sentence, 20 words at most>\n" if assets.NASDAQ else ""


# ---------------------------------------------------------------- finding the month
def _cpi_times(records):
    """Release times of the logged CPI alerts, oldest first, one per day."""
    days = {}
    for record in records:
        if record.get("kind") == "scheduled" and CPI_TITLE.search(record.get("title", "")):
            days[record["t"][:10]] = record["t"]
    return [days[day] for day in sorted(days)]


def _window(records):
    """(start, end) of the month just measured, or None when there is no earlier CPI to measure from."""
    times = _cpi_times(records)
    if len(times) < 2:
        log.info("only %d CPI release(s) logged; the recap needs two", len(times))
        return None
    start, end = datetime.fromisoformat(times[-2]), datetime.fromisoformat(times[-1])
    if not timedelta(days=1) < end - start < timedelta(days=MAX_WINDOW_DAYS):
        log.info("CPI gap of %s is not a sensible month; skipping the recap", end - start)
        return None
    return start, end


def _events_in(records, start, end):
    """Alerts logged inside the window, newest first, one per release (a repeat title on a day is dropped)."""
    seen, out = set(), []
    for record in sorted(records, key=lambda r: r["t"], reverse=True):
        if not start < datetime.fromisoformat(record["t"]) <= end:
            continue
        key = (record["t"][:10], mem._norm(record.get("title", ""))[:40])
        if key not in seen:
            seen.add(key)
            out.append(record)
    return out


# ---------------------------------------------------------------- the data itself
def _fact(record):
    """One release as a line of data: what came out against what was expected."""
    line = f"{datetime.fromisoformat(record['t']):%d %b} {record['title'][:50]}"
    if record.get("actual") is not None:
        line += f": actual {record['actual']} vs forecast {record.get('forecast') or 'n/a'}"
        verdict = record.get("surprise") or record.get("vs_previous")
        if verdict:
            line += f" ({verdict})"
    elif record.get("kind") != "scheduled":
        line += " (breaking news)"
    return line


def _facts(events):
    """
    The window's releases, newest first. Releases only: breaking news goes in its own section (_news).

    Both used to share one newest-first list capped at MAX_FACTS, so on a busy news week the cap was
    filled by the latest headlines and the releases - the data the recap is about - never reached the
    AI. On 14 Dec the week's sixteen lines were all that morning's breaking news and none of its ten releases.
    """
    return [_fact(record) for record in events if record.get("kind") == "scheduled"][:MAX_FACTS]


MAX_NEWS = 12                 # breaking stories sent to the AI, strongest first


def _news(events, limit=MAX_NEWS, start=None, end=None):
    """
    The window's breaking news as stories, strongest first, each with the bot's call on it:
    (lines, alert count). One line per story, however many headlines it had, so a busy war morning
    is one story with a count rather than sixteen lines that push everything else out.
    In hourly mode (macro_hourly.py) there are no breaking alerts: the news is read once an hour, so the hourly
    reads in the window are added, one line per theme. Legacy windows have none and are unchanged.
    """
    breaking = sorted((r for r in events if r.get("kind") != "scheduled" and r.get("bias")), key=lambda r: r["t"])
    lines = [line for _, line in daily_bias.stories(breaking, dated=True)][:limit]
    if start is not None and end is not None and len(lines) < limit:
        lines += _hourly_reads(start, end, limit - len(lines))
    return lines, len(breaking)


def _hourly_reads(start, end, limit):
    """The hourly macro reads in the window, one line per theme (its latest read, with how many reads had it)."""
    themes = {}
    for entry in daily_bias._load_log():
        try:
            when = datetime.fromisoformat(entry["t"])
        except (KeyError, ValueError):
            continue
        if entry.get("mode") != "hourly" or not start < when <= end or not entry.get("bias"):
            continue
        key = mem._norm(entry.get("title") or "")[:40]
        count = themes.get(key, (None, 0))[1] + 1
        themes[key] = (entry, count)
    picked = sorted(themes.values(), key=lambda pair: pair[0]["t"])[-limit:] if limit > 0 else []
    return [f"{datetime.fromisoformat(e['t']).astimezone(daily_bias.IST):%d %b %H:%M} IST hourly macro read: "
            f"{mem._clip(e.get('title') or 'no theme', 90)} - view: {daily_bias._calls(e)}"
            + (f" ({n} hourly reads with this theme)" if n > 1 else "") for e, n in picked]


def _news_block(news, total):
    if not news:
        return ""
    more = f" ({total} breaking alerts in all; smaller stories not listed)" if total > len(news) else ""
    return ("\nBreaking news in the same period, strongest stories first, with the bot's call on each" + more + ":\n"
            + "\n".join(f"- {line}" for line in news) + "\n")


# ---------------------------------------------------------------- the message
WEIGH = ("Weigh the data and the news by what they mean for each asset, not by how many lines there are or which came "
         "last: one strong story or release can outweigh many small ones, and a story that does not touch an asset "
         "says nothing about it (its 'flat' call means no effect).\n")


def _prompt(start, end, facts, news="", total=0):
    return (f"US releases logged between the CPI on {start:%d %b} and the CPI on {end:%d %b %Y}:\n"
            + ("\n".join(f"- {fact}" for fact in facts) or "- none") + "\n" + _news_block(news, total) +
            "\nSummarise what this month adds up to. Reply with ONLY these lines, plain text, no markdown:\n"
            "DATA\n"
            "<3 to 5 lines, one per theme in this order where there is something: jobs, inflation, the Fed, energy, "
            "geopolitics (only if the breaking news moved these markets). "
            "Each line names the theme, its key numbers or events, and what it says, in 15 words at most. "
            "Format each as 'Jobs: NFP -6K, claims rising - labour market cooling'.>\n"
            "GOLD: <Slightly bullish|Bullish|Strongly bullish|Neutral|Slightly bearish|Bearish|Strongly bearish> "
            "- <one sentence, 20 words at most: what this month together means for gold>\n"
            + NASDAQ_LINE +
            "OIL: <one of the same seven> - <one sentence, 20 words at most>\n"
            "DOLLAR: <one of the same seven> - <one sentence, 20 words at most, on the US dollar index>\n"
            "The verdict word describes what the month adds up to for that asset, not a price forecast. "
            "Use NEUTRAL only when it really does pull both ways; say which way it leans otherwise.\n"
            + WEIGH +
            "Use only the releases and news above; invent nothing. No filler, no hedging, no preamble. Under 130 words in total.")


VERDICTS = {"bullish": "up", "bearish": "down", "neutral": "flat", "mixed": "flat", "flat": "flat"}
ARROWS = {"up": "▲", "down": "▼", "flat": "▬"}


QUALIFIERS = {"slightly": "slight", "slight": "slight", "mildly": "slight", "mild": "slight",
              "modestly": "slight", "modest": "slight",
              "strongly": "strong", "strong": "strong", "sharply": "strong", "heavily": "strong"}
VERDICT_LINE = re.compile(
    r"^(?:(" + "|".join(QUALIFIERS) + r")\s+)?(bullish|bearish|neutral|mixed|flat)\b[\s:\-–—]*(.*)$", re.I)


def _verdict(rest):
    """
    Split 'Slightly bullish - dips keep being bought' into direction, strength and the sentence.

    The same seven-way reading the release alerts use, so a month is coloured the way a day is and
    one change to the vocabulary lands in both. A model that ignores the format leaves the sentence
    untouched and the period reads flat, which is honest: no verdict was given.
    """
    found = VERDICT_LINE.match(rest)
    if not found:
        return "flat", "normal", rest
    way = VERDICTS[found.group(2).lower()]
    force = "normal" if way == "flat" else QUALIFIERS.get((found.group(1) or "").lower(), "normal")
    return way, force, (found.group(3).strip() or rest)


def _render(text):
    """Bold the four labels, escape everything else, drop anything the model added around them."""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("-•* ").strip()
        if not line:
            continue
        found = re.match(r"^(DATA|GOLD|NASDAQ|OIL|DOLLAR)\b[:\-\s]*(.*)$", line, re.I)
        if not found:
            rows.append(fmt.esc(line))
            continue
        label, rest = found.group(1).upper(), found.group(2).strip()
        if not assets.on(label):
            continue                                     # a market no longer followed
        if label == "DATA":
            rows.append("<b>DATA</b>")
            if rest:
                rows.append(fmt.esc(rest))
            continue
        if label == "GOLD":
            rows.append("")                              # a blank line between the data and the views
        way, force, sentence = _verdict(rest)
        mark = ARROWS[way] * (2 if force == "strong" else 1)
        rows.append(f"<b>{label}</b> {mark} — {fmt.esc(sentence)}")
    return "\n".join(rows)


def _plain_data(facts):
    """Fallback when the AI is unavailable: the month's releases as they were logged."""
    return "<b>DATA</b>\n" + "\n".join(fmt.esc(fact) for fact in reversed(facts))


def _parse(text):
    """The same answer as structured parts, so the app can lay it out instead of showing a block of text."""
    data, views, bias, strength, in_data = [], {}, {}, {}, False
    for line in (text or "").splitlines():
        line = line.strip().lstrip("-•* ").strip()
        if not line:
            continue
        found = re.match(r"^(DATA|GOLD|NASDAQ|OIL|DOLLAR)\b[:\-\s]*(.*)$", line, re.I)
        if not found:
            if in_data:
                data.append(line)
            continue
        label, rest = found.group(1).upper(), found.group(2).strip()
        in_data = label == "DATA"
        if in_data and rest:
            data.append(rest)
        elif not in_data and rest and assets.on(label):
            bias[label], strength[label], views[label] = _verdict(rest)
    return {"data": data, "views": views, "bias": bias, "strength": strength}


def _store(start, end, events, parsed, facts, news_total=0):
    """
    Keep the recap for the app.

    Written whether or not the AI answered: with no answer the month's releases are kept as they were
    logged, which is still the useful half. Never fatal - the Telegram alert has already gone out.
    """
    payload = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "from": start.isoformat(), "to": end.isoformat(),
        "window": f"{start:%d %b} → {end:%d %b %Y}",
        "releases": sum(r.get("kind") == "scheduled" for r in events),
        "news": news_total,                           # breaking alerts the recap also weighed
        "data": parsed["data"] or list(reversed(facts)),
        "views": parsed["views"],
        "bias": parsed.get("bias") or {},             # up / down / flat per asset, for the app to colour
        "strength": parsed.get("strength") or {},     # slight / normal / strong, for how hard it is worded
    }
    try:
        STORE.write_text(json.dumps(payload, indent=1))
        log.info("wrote %s", STORE)
    except Exception as error:
        log.warning("could not write %s: %s", STORE, str(error)[:100])


def message(ask=None):
    """
    The month-in-review alert as Telegram HTML, or None when there is nothing to report.

    `ask` is the AI call. Without it the alert falls back to listing the month's releases.
    Never raises: a recap must not disturb the CPI alert that comes before it.
    """
    try:
        records = mem._records()
        window = _window(records)                    # backfilled CPI rows count here, so the first month works
        if not window:
            return None
        start, end = window
        events = _events_in([r for r in records if not r.get("backfill")], start, end)
        facts = _facts(events)
        news, total = _news(events, start=start, end=end)
        if len(facts) < 3:
            log.info("only %d releases logged this month; skipping the recap", len(facts))
            return None

        body, answer = "", ""
        if ask:
            try:
                answer = ask(_prompt(start, end, facts, news, total)) or ""
                body = _render(answer)
            except Exception as error:
                log.info("recap summary unavailable: %s", str(error)[:120])
        _store(start, end, events, _parse(answer), facts, total)
        counted = (f"{len(facts)} release{'' if len(facts) == 1 else 's'}"
                   + (f" and {total} breaking alert{'' if total == 1 else 's'}" if total else "") + " since the last CPI")
        return fmt.compose(
            f"<b>🗓 MONTH IN REVIEW · CPI to CPI</b>\n{fmt.esc(f'{start:%d %b} → {end:%d %b %Y}')}",
            body or _plain_data(facts),
            f"<i>{fmt.esc(counted)}</i>")
    except Exception as error:
        log.warning("recap unavailable: %s", str(error)[:200])
        return None


def is_cpi_day(events):
    """True when this release group contains a CPI print, which is what the month is measured between."""
    return any(CPI_TITLE.search(event.get("title", "")) for event in events)
