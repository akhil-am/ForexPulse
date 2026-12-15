"""ForexFactory daily alert bot.

Fetches this week's ForexFactory calendar (free public feed) and sends a
Telegram message with today's (IST) High (red) + Medium (orange) impact
events and bank holidays. Standard library only - nothing to install.
"""
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# Telegram is a backup channel, off unless the repo variable TELEGRAM is "on" (or 1/true/yes).
TELEGRAM_ON = (os.environ.get("TELEGRAM") or "").strip().lower() in ("on", "1", "true", "yes")


def fetch_events():
    last_err = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(FEED_URL, headers={"User-Agent": "Mozilla/5.0 ff-alert-bot"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # rate limit (429) or network hiccup
            last_err = e
            time.sleep(30 * (attempt + 1))
    raise RuntimeError(f"Could not fetch ForexFactory feed: {last_err}")


def collect(events, today):
    holidays, high, medium = [], [], []
    for e in events:
        impact = e.get("impact")
        raw = e.get("date", "")
        try:
            if impact == "Holiday":
                if raw[:10] == today.isoformat():
                    holidays.append((None, e))
            elif impact in ("High", "Medium"):
                dt = datetime.fromisoformat(raw).astimezone(IST)
                if dt.date() == today:
                    (high if impact == "High" else medium).append((dt, e))
        except ValueError:
            continue
    high.sort(key=lambda x: x[0])
    medium.sort(key=lambda x: x[0])
    return holidays, high, medium


# Pick a look: card | compact | grouped | quote
STYLE = os.environ.get("FF_STYLE", "card")

FLAGS = {"USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵", "AUD": "🇦🇺",
         "NZD": "🇳🇿", "CAD": "🇨🇦", "CHF": "🇨🇭", "CNY": "🇨🇳"}
DOT = {"High": "🔴", "Medium": "🟠", "Holiday": "🏦"}
LINE = "━━━━━━━━━━━━━━━━━━"


def esc(x):
    return html.escape(x or "")


def tstr(dt):
    return dt.strftime("%I:%M %p") if dt else "All day"


def flag(e):
    return FLAGS.get(e.get("country", ""), "🌐")


def details(e, short=False):
    f, p = e.get("forecast"), e.get("previous")
    parts = []
    if short:
        if f:
            parts.append(f"F {esc(f)}")
        if p:
            parts.append(f"P {esc(p)}")
        return " · ".join(parts)
    if f:
        parts.append(f"Forecast: <b>{esc(f)}</b>")
    if p:
        parts.append(f"Previous: {esc(p)}")
    return "  ·  ".join(parts)


def all_items(holidays, high, medium):
    """Everything in one chronological list: holidays first, then by time."""
    items = [(d, e, "Holiday") for d, e in holidays]
    items += sorted([(d, e, "High") for d, e in high] + [(d, e, "Medium") for d, e in medium],
                    key=lambda x: x[0])
    return items


def fmt_card(holidays, high, medium):
    blocks = []
    for dt, e, imp in all_items(holidays, high, medium):
        b = f"{DOT[imp]} <b>{tstr(dt)}</b> · {flag(e)} {esc(e.get('country'))}\n<b>{esc(e.get('title'))}</b>"
        d = details(e)
        if d:
            b += "\n" + d
        blocks.append(b)
    return "\n\n".join(blocks)


def fmt_compact(holidays, high, medium):
    rows = []
    for dt, e, imp in all_items(holidays, high, medium):
        r = f"{DOT[imp]} <b>{tstr(dt)}</b> {flag(e)} {esc(e.get('country'))} · {esc(e.get('title'))}"
        d = details(e, short=True)
        if d:
            r += f"  <i>({d})</i>"
        rows.append(r)
    return "\n".join(rows)


def fmt_grouped(holidays, high, medium):
    sections = []
    for title, dot, rows in (("BANK HOLIDAYS", "🏦", holidays), ("HIGH IMPACT", "🔴", high),
                             ("MEDIUM IMPACT", "🟠", medium)):
        if not rows:
            continue
        blocks = []
        for dt, e in rows:
            b = f"🕐 <b>{tstr(dt)}</b> · {flag(e)} {esc(e.get('country'))}\n{esc(e.get('title'))}"
            d = details(e)
            if d:
                b += "\n<i>" + d + "</i>"
            blocks.append(b)
        sections.append(f"{dot} <b>{title}</b>\n\n" + "\n\n".join(blocks))
    return "\n\n".join(sections)


def fmt_quote(holidays, high, medium):
    sections = []
    for title, dot, rows in (("BANK HOLIDAYS", "🏦", holidays), ("HIGH IMPACT", "🔴", high),
                             ("MEDIUM IMPACT", "🟠", medium)):
        if not rows:
            continue
        lines = []
        for dt, e in rows:
            l = f"<b>{tstr(dt)}</b> · {flag(e)} {esc(e.get('country'))} · {esc(e.get('title'))}"
            d = details(e, short=True)
            if d:
                l += f"\n{d}"
            lines.append(l)
        sections.append(f"{dot} <b>{title}</b>\n<blockquote>" + "\n\n".join(lines) + "</blockquote>")
    return "\n".join(sections)


FORMATS = {"card": fmt_card, "compact": fmt_compact, "grouped": fmt_grouped, "quote": fmt_quote}


def build_message(today, holidays, high, medium):
    counts = []
    if high:
        counts.append(f"🔴 {len(high)}")
    if medium:
        counts.append(f"🟠 {len(medium)}")
    if holidays:
        counts.append(f"🏦 {len(holidays)}")
    body = FORMATS.get(STYLE, fmt_card)(holidays, high, medium)
    return "\n".join([
        f"📅 <b>{today.strftime('%A · %d %b %Y').upper()}</b>",
        "<i>ForexFactory · all times IST</i>",
        "   ".join(counts),
        LINE,
        "",
        body,
        "",
        LINE,
    ])


def send(text):
    if DRY_RUN:
        print(text)
        return
    if not TELEGRAM_ON:
        print("Telegram is switched off: not sent (the calendar is in the app)")
        return
    if not TOKEN or not CHAT_ID:
        sys.exit("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    for c in chunks:
        data = urllib.parse.urlencode(
            {"chat_id": CHAT_ID, "text": c, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        ).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data, timeout=30)


def main():
    today = datetime.now(IST).date()
    try:
        events = fetch_events()
    except Exception as e:
        send(f"⚠️ ForexFactory bot error: {html.escape(str(e))}")
        raise
    holidays, high, medium = collect(events, today)
    if not (holidays or high or medium):
        if today.weekday() >= 5:  # stay quiet on weekends
            return
        send(f"📅 <b>{today.strftime('%a, %d %b')}</b>: no high/medium impact events or bank holidays today.")
        return
    send(build_message(today, holidays, high, medium))


if __name__ == "__main__":
    main()
