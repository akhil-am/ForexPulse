"""
Sunday message set: week-ahead preview (events + AI outlook for Nasdaq, Gold, Oil, Dollar) and the weekly digest
with the bot's own track record. Run by weekly.yml. week_text() is also used by the /week command.
"""
from datetime import timedelta

import bot_memory as mem
from providers import hub as data_hub
from news_analysis import (FEED, FEED_NEXT, IST, SYSTEM_RULES, fmt_prices, gemini, load_events, now_utc,
                           price_snapshot, telegram)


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


def main():
    evs = week_events()
    text = week_text()
    telegram("WEEK AHEAD (times in IST)\n\n" + text)
    if evs:
        titles = list(dict.fromkeys(e["title"] for e in evs))[:8]
        typical = "\n".join(f"{t}: " + " | ".join(mem.typical_reaction(t)) for t in titles if mem.typical_reaction(t))
        snap = price_snapshot(now_utc())
        ctx, used, _ = data_hub.context()
        prompt = f"""{SYSTEM_RULES}

Week-ahead outlook for a trader of Nasdaq, Gold, Oil and the Dollar. Events in the next 7 days (IST):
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
        telegram(mem.render_conclusion(gemini(prompt)) + data_hub.attribution(used))
    telegram(mem.weekly_digest())


if __name__ == "__main__":
    main()
