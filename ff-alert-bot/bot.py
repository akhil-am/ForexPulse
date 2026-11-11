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


def line(dt, e):
    t = dt.strftime("%I:%M %p") if dt else "All day"
    parts = [f"<b>{html.escape(t)}</b> {html.escape(e.get('country', ''))} - {html.escape(e.get('title', ''))}"]
    extra = []
    if e.get("forecast"):
        extra.append(f"F: {html.escape(e['forecast'])}")
    if e.get("previous"):
        extra.append(f"P: {html.escape(e['previous'])}")
    if extra:
        parts.append(" (" + " | ".join(extra) + ")")
    return "".join(parts)


def build_message(today, holidays, high, medium):
    out = [f"📅 <b>ForexFactory - {today.strftime('%a, %d %b %Y')} (IST)</b>"]
    if holidays:
        out.append("\n🏦 <b>Bank Holidays</b>")
        out += [line(d, e) for d, e in holidays]
    if high:
        out.append("\n🔴 <b>High Impact</b>")
        out += [line(d, e) for d, e in high]
    if medium:
        out.append("\n🟠 <b>Medium Impact</b>")
        out += [line(d, e) for d, e in medium]
    return "\n".join(out)


def send(text):
    if DRY_RUN:
        print(text)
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
