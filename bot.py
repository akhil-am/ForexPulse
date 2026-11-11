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

FLAGS = {"USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵", "AUD": "🇦🇺",
         "NZD": "🇳🇿", "CAD": "🇨🇦", "CHF": "🇨🇭", "CNY": "🇨🇳"}
LINE = "━━━━━━━━━━━━━━━━━━"


def fetch_events():
    last_err = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(FEED_URL, headers={"User-Agent": "Mozilla/5.0 ff-alert-bot"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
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
    cur = e.get("country", "")
    flag = FLAGS.get(cur, "🌐")
    t = dt.strftime("%I:%M %p") if dt else "All day "
    out = f"<code>{html.escape(t)}</code>  {flag} <b>{html.escape(cur)}</b> · {html.escape(e.get('title', ''))}"
    extra = []
    if e.get("forecast"):
        extra.append(f"Forecast <b>{html.escape(e['forecast'])}</b>")
    if e.get("previous"):
        extra.append(f"Previous {html.escape(e['previous'])}")
    if extra:
        out += "\n          <i>↳ " + "  ·  ".join(extra) + "</i>"
    return out


def build_message(today, holidays, high, medium):
    counts = []
    if high:
        counts.append(f"🔴 {len(high)}")
    if medium:
        counts.append(f"🟠 {len(medium)}")
    if holidays:
        counts.append(f"🏦 {len(holidays)}")
    out = [
        f"📅 <b>{today.strftime('%A · %d %b %Y').upper()}</b>",
        "<i>ForexFactory · all times IST</i>",
        "   ".join(counts),
        LINE,
    ]
    if holidays:
        out.append("\n🏦 <b>BANK HOLIDAYS</b>")
        out += [line(d, e) for d, e in holidays]
    if high:
        out.append("\n🔴 <b>HIGH IMPACT</b>")
        out += [line(d, e) for d, e in high]
    if medium:
        out.append("\n🟠 <b>MEDIUM IMPACT</b>")
        out += [line(d, e) for d, e in medium]
    out.append("\n" + LINE)
    out.append("<i>Trade safe 📈</i>")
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
        if today.weekday() >= 5:
            return
        send(f"📅 <b>{today.strftime('%a, %d %b')}</b>: no high/medium impact events or bank holidays today.")
        return
    send(build_message(today, holidays, high, medium))


if __name__ == "__main__":
    main()
