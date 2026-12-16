"""
Weekly digest with the bot's own track record (always), plus an optional week-ahead preview (events + AI outlook for
Nasdaq, Gold, Oil, Dollar) when SEND_WEEK_AHEAD=1. Run by weekly.yml. week_text() is also used by the /week command.
"""
import os
from datetime import timedelta

import assets
import bot_memory as mem
import formatting as fmt
from botlog import get_logger
from providers import hub as data_hub
from news_analysis import (FEED, FEED_NEXT, IST, SYSTEM_RULES, fmt_prices, gemini, load_events, now_utc,
                           price_snapshot, telegram)

log = get_logger("weekly")


def week_events(days=7):
    now = now_utc()
    evs = [e for e in load_events([FEED, FEED_NEXT]) if now <= e["_when"] <= now + timedelta(days=days)]
    return sorted(evs, key=lambda e: e["_when"])


def week_text(days=7):
    evs = week_events(days)
    if not evs:
        return "No high-impact events in the next 7 days."
    lines, day = [], None
    for e in evs:
        w = e["_when"].astimezone(IST)
        if w.date() != day:
            day = w.date()
            lines.append(f"\n{w:%a %d %b}")
        lines.append(f"{w:%H:%M} {e['title']} ({e['country']}) | fc {e.get('forecast') or 'n/a'} | prev {e.get('previous') or 'n/a'}")
    return "\n".join(lines).strip()


def send_week_ahead():
    evs = week_events()
    text = week_text()
    telegram("WEEK AHEAD (times in IST)\n\n" + text)
    if evs:
        titles = list(dict.fromkeys(e["title"] for e in evs))[:8]
        typical = "\n".join(f"{t}: " + " | ".join(mem.typical_reaction(t)) for t in titles if mem.typical_reaction(t))
        snap = price_snapshot(now_utc())
        ctx, used, _ = data_hub.context()
        prompt = f"""{SYSTEM_RULES}

Week-ahead outlook for a trader of {assets.listing(('Nasdaq', 'Gold', 'Oil', 'the Dollar'))}. Events in the next 7 days (IST):
{text}

Current market:
{fmt_prices(snap, False)}

Typical past reactions to these events (from the bot's own history):
{typical or 'none logged yet'}

{ctx}

Use live search for the current backdrop (Fed path, inflation and growth data, geopolitics, oil supply). Decide which events
matter most this week and the likely bias into and through the week. In STORY name the 2-3 events that matter most, in CHANGED
say what changed versus last week, and in OUTLOOK give the bias for the week.
{mem.BIAS_INSTR}"""
        try:
            telegram(fmt.compose("<b>WEEK AHEAD OUTLOOK</b>", mem.render_conclusion(gemini(prompt)), data_hub.attribution(used)), html=True)
        except Exception as ex:   # quota or model trouble must not stop the digest
            log.warning("AI step failed: %s", str(ex)[:300])
            telegram(f"Week-ahead outlook: AI analysis is unavailable right now ({str(ex)[:140]}). The event list above and the digest below still apply.")


def main():
    # The week ahead is OFF by default (ForexFactory already sends it). Set the repo variable SEND_WEEK_AHEAD=1 to turn it on.
    if os.environ.get("SEND_WEEK_AHEAD", "").strip() == "1":
        send_week_ahead()
    telegram(mem.weekly_digest())   # the weekly track-record digest needs no AI, so it uses no Gemini quota


if __name__ == "__main__":
    main()
