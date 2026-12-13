"""
Month in review: what the month's data, taken together, means for Gold, Nasdaq and Oil.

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

import bot_memory as mem
import formatting as fmt
from botlog import get_logger

log = get_logger("recap")

CPI_TITLE = re.compile(r"\bcpi\b|consumer price index", re.I)
STORE = Path("monthly_recap.json")   # the recap, kept so the app can show it on the home screen
MAX_WINDOW_DAYS = 70          # guard against a gap in the history making a silly window
MAX_FACTS = 28                # releases sent to the AI, newest first
LABELS = ("DATA", "GOLD", "NASDAQ", "OIL")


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
    return [_fact(record) for record in events[:MAX_FACTS]]


# ---------------------------------------------------------------- the message
def _prompt(start, end, facts):
    return (f"US releases logged between the CPI on {start:%d %b} and the CPI on {end:%d %b %Y}:\n"
            + "\n".join(f"- {fact}" for fact in facts) +
            "\n\nSummarise what this month of data adds up to. Reply with ONLY these lines, plain text, no markdown:\n"
            "DATA\n"
            "<3 or 4 lines, one per theme in this order where there is data: jobs, inflation, the Fed, energy. "
            "Each line names the theme, its key numbers, and what it says, in 15 words at most. "
            "Format each as 'Jobs: NFP -6K, claims rising - labour market cooling'.>\n"
            "GOLD: <Slightly bullish|Bullish|Strongly bullish|Neutral|Slightly bearish|Bearish|Strongly bearish> "
            "- <one sentence, 20 words at most: what this month's data together means for gold>\n"
            "NASDAQ: <one of the same seven> - <one sentence, 20 words at most>\n"
            "OIL: <one of the same seven> - <one sentence, 20 words at most>\n"
            "The verdict word describes what the month's data adds up to for that asset, not a price forecast. "
            "Use NEUTRAL only when the data really does pull both ways; say which way it leans otherwise.\n"
            "Use only the releases above; invent nothing. No filler, no hedging, no preamble. Under 110 words in total.")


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
        found = re.match(r"^(DATA|GOLD|NASDAQ|OIL)\b[:\-\s]*(.*)$", line, re.I)
        if not found:
            rows.append(fmt.esc(line))
            continue
        label, rest = found.group(1).upper(), found.group(2).strip()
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
        found = re.match(r"^(DATA|GOLD|NASDAQ|OIL)\b[:\-\s]*(.*)$", line, re.I)
        if not found:
            if in_data:
                data.append(line)
            continue
        label, rest = found.group(1).upper(), found.group(2).strip()
        in_data = label == "DATA"
        if in_data and rest:
            data.append(rest)
        elif not in_data and rest:
            bias[label], strength[label], views[label] = _verdict(rest)
    return {"data": data, "views": views, "bias": bias, "strength": strength}


def _store(start, end, events, parsed, facts):
    """
    Keep the recap for the app.

    Written whether or not the AI answered: with no answer the month's releases are kept as they were
    logged, which is still the useful half. Never fatal - the Telegram alert has already gone out.
    """
    payload = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "from": start.isoformat(), "to": end.isoformat(),
        "window": f"{start:%d %b} → {end:%d %b %Y}",
        "releases": len(events),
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
        if len(facts) < 3:
            log.info("only %d releases logged this month; skipping the recap", len(facts))
            return None

        body, answer = "", ""
        if ask:
            try:
                answer = ask(_prompt(start, end, facts)) or ""
                body = _render(answer)
            except Exception as error:
                log.info("recap summary unavailable: %s", str(error)[:120])
        _store(start, end, events, _parse(answer), facts)
        return fmt.compose(
            f"<b>🗓 MONTH IN REVIEW · CPI to CPI</b>\n{fmt.esc(f'{start:%d %b} → {end:%d %b %Y}')}",
            body or _plain_data(facts),
            f"<i>{fmt.esc(f'{len(events)} releases since the last CPI')}</i>")
    except Exception as error:
        log.warning("recap unavailable: %s", str(error)[:200])
        return None


def is_cpi_day(events):
    """True when this release group contains a CPI print, which is what the month is measured between."""
    return any(CPI_TITLE.search(event.get("title", "")) for event in events)
