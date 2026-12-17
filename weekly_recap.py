"""
Week in review: what this week's releases and news, taken together, mean for Gold, Oil and the Dollar (and
Nasdaq while TRACK_NASDAQ is on).

The middle slide of the app's bias block, and a Friday-evening Telegram alert. The month has CPI as
a natural marker; a week has none, so the window is simply the seven days behind the run.

Everything here is built on monthly_recap's parts - the same prompt shape, the same verdict parser,
the same renderer - so a change to how a verdict is worded lands in both at once and the two recaps
can never drift into disagreeing about what BEARISH means.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot_memory as mem
import formatting as fmt
import monthly_recap as monthly
from botlog import get_logger

log = get_logger("weekly")

STORE = Path("weekly_recap.json")   # the recap, kept so the app can show it as the week slide
WINDOW_DAYS = 7
MIN_EVENTS = 2                      # below this a week has nothing worth summarising
MAX_FACTS = 16


def _window(now=None):
    """The seven days behind this run."""
    end = now or datetime.now(timezone.utc)
    return end - timedelta(days=WINDOW_DAYS), end


def _prompt(start, end, facts, news=(), total=0):
    return (f"US releases logged between {start:%d %b} and {end:%d %b %Y}:\n"
            + ("\n".join(f"- {fact}" for fact in facts) or "- none") + "\n" + monthly._news_block(news, total) +
            "\nSummarise what this week adds up to. Reply with ONLY these lines, plain text, no markdown:\n"
            "DATA\n"
            "<2 to 4 lines, one per theme that actually had something this week, in this order where present: "
            "jobs, inflation, the Fed, energy, geopolitics (only if the breaking news moved these markets). "
            "Each line names the theme, its key numbers or events, and what it says, "
            "in 15 words at most. Format each as 'Jobs: claims 241K, third rise - hiring cooling'.>\n"
            "GOLD: <Slightly bullish|Bullish|Strongly bullish|Neutral|Slightly bearish|Bearish|Strongly bearish> "
            "- <one sentence, 20 words at most: what this week together means for gold>\n"
            + monthly.NASDAQ_LINE +
            "OIL: <one of the same seven> - <one sentence, 20 words at most>\n"
            "DOLLAR: <one of the same seven> - <one sentence, 20 words at most, on the US dollar index>\n"
            "The verdict word describes what the week adds up to for that asset, not a price forecast. "
            "Use NEUTRAL only when it really does pull both ways; say which way it leans otherwise.\n"
            + monthly.WEIGH +
            "A quiet week is a finding: say so plainly rather than inflating a thin week into a trend.\n"
            "Use only the releases and news above; invent nothing. No filler, no hedging, no preamble. Under 110 words in total.")


def _store(start, end, events, parsed, facts, news_total=0):
    """Keep the week where the app can read it, whether or not the AI answered."""
    payload = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "from": start.isoformat(timespec="seconds"),
        "to": end.isoformat(timespec="seconds"),
        "window": f"{start:%d %b} → {end:%d %b %Y}",
        "releases": sum(r.get("kind") == "scheduled" for r in events),
        "news": news_total,
        "data": parsed["data"] or list(reversed(facts)),
        "views": parsed["views"],
        "bias": parsed.get("bias") or {},
        "strength": parsed.get("strength") or {},
    }
    try:
        STORE.write_text(json.dumps(payload, indent=1))
        log.info("wrote %s", STORE)
    except Exception as error:
        log.warning("could not write %s: %s", STORE, str(error)[:100])


def message(ask=None, now=None):
    """
    The week-in-review alert as Telegram HTML, or None when the week is too thin to be worth one.

    `ask` is the AI call. Without it the alert falls back to listing the week's releases.
    Never raises: like the monthly one, a recap must not disturb the alert it follows.
    """
    try:
        start, end = _window(now)
        records = [r for r in mem._records() if not r.get("backfill")]
        events = monthly._events_in(records, start, end)
        facts = monthly._facts(events)[:MAX_FACTS]
        news, total = monthly._news(events, start=start, end=end)
        if len(facts) + len(news) < MIN_EVENTS:
            log.info("only %d releases and %d news stories logged this week; skipping the recap", len(facts), len(news))
            return None

        body, answer = "", ""
        if ask:
            try:
                answer = ask(_prompt(start, end, facts, news, total)) or ""
                body = monthly._render(answer)
            except Exception as error:
                log.info("weekly summary unavailable: %s", str(error)[:120])
        _store(start, end, events, monthly._parse(answer), facts, total)
        counted = (f"{len(facts)} release{'' if len(facts) == 1 else 's'}"
                   + (f" and {total} breaking alert{'' if total == 1 else 's'}" if total else "") + " this week")
        return fmt.compose(
            f"<b>📅 WEEK IN REVIEW</b>\n{fmt.esc(f'{start:%d %b} → {end:%d %b %Y}')}",
            body or monthly._plain_data(facts),
            f"<i>{fmt.esc(counted)}</i>")
    except Exception as error:
        log.warning("weekly recap unavailable: %s", str(error)[:200])
        return None
