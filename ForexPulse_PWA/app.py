import os, json, sqlite3, hashlib, logging, threading
from contextlib import contextmanager
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

import requests
from flask import Flask, jsonify, request, send_from_directory
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from pywebpush import webpush, WebPushException

load_dotenv()
BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.getenv("DB_PATH", os.path.join(BASE, "forexpulse.sqlite3"))
FEED_URL = os.getenv("FF_FEED_URL", "https://nfs.faireconomy.media/ff_calendar_thisweek.xml")
SOURCE_TZ = ZoneInfo(os.getenv("SOURCE_TZ", "America/New_York"))
LOCAL_TZ = ZoneInfo(os.getenv("LOCAL_TZ", "Asia/Kolkata"))
VAPID_PUBLIC = os.getenv("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE = os.getenv("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "mailto:admin@example.com")
BRIEFING_HOUR = int(os.getenv("BRIEFING_HOUR", "8"))
BRIEFING_MINUTE = int(os.getenv("BRIEFING_MINUTE", "0"))
FETCH_MINUTES = int(os.getenv("FETCH_MINUTES", "60"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("forexpulse")

app = Flask(__name__, static_folder="static")
scheduler = BackgroundScheduler(timezone=LOCAL_TZ)
_cache = {"events": [], "fetched_at": None}
_lock = threading.Lock()


@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
            endpoint TEXT PRIMARY KEY, subscription_json TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS sent (
            event_id TEXT NOT NULL, lead INTEGER NOT NULL, sent_at TEXT NOT NULL,
            PRIMARY KEY(event_id, lead))""")
        con.execute("""CREATE TABLE IF NOT EXISTS briefings (
            day TEXT PRIMARY KEY, sent_at TEXT NOT NULL)""")


def tag_name(tag):
    return tag.rsplit("}", 1)[-1].lower()


def child(node, name):
    for c in node:
        if tag_name(c.tag) == name:
            return (c.text or "").strip()
    return ""


def parse_date(value):
    for fmt in ("%m-%d-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def parse_datetime(date_s, time_s):
    day = parse_date(date_s)
    if not day or not time_s or time_s.lower() in {"all day", "tentative", "day"}:
        return None
    value = time_s.strip().lower().replace(" ", "")
    parsed = None
    for fmt in ("%I:%M%p", "%I%p", "%H:%M", "%H:%M:%S"):
        try:
            parsed = datetime.strptime(value, fmt).time()
            break
        except ValueError:
            continue
    if parsed is None:
        return None
    return datetime.combine(day, parsed, tzinfo=SOURCE_TZ)


def load_events():
    r = requests.get(FEED_URL, headers={"User-Agent": "ForexPulsePersonalPWA/1.0"}, timeout=25)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for node in root.iter():
        if tag_name(node.tag) != "event":
            continue
        title = child(node, "title")
        currency = child(node, "country").upper()
        impact_raw = child(node, "impact").lower()
        date_s, time_s = child(node, "date"), child(node, "time")
        holiday = "holiday" in title.lower() or "holiday" in impact_raw
        impact = "high" if "high" in impact_raw else ("medium" if "medium" in impact_raw else "low")
        if not title or not currency or (impact not in ("high", "medium") and not holiday):
            continue
        feed_day = parse_date(date_s)
        if not feed_day:
            continue
        dt = parse_datetime(date_s, time_s)
        if not dt and not holiday:
            continue
        # Group timed releases by the date they occur in the user's IST clock.
        # All-day holiday entries retain the date supplied by the calendar.
        event_day = dt.astimezone(LOCAL_TZ).date() if dt else feed_day
        stable = f"{currency}|{title}|{feed_day.isoformat()}|{dt.isoformat() if dt else 'ALL_DAY'}"
        eid = hashlib.sha256(stable.encode()).hexdigest()
        out.append({
            "id": eid, "title": title, "currency": currency,
            "impact": impact, "holiday": holiday,
            "date": event_day.isoformat(),
            "datetime": dt.isoformat() if dt else None,
            "forecast": child(node, "forecast") or "—",
            "previous": child(node, "previous") or "—",
            "actual": child(node, "actual") or "—",
            "time_label": dt.astimezone(LOCAL_TZ).strftime("%I:%M %p") if dt else "All day / time TBA"
        })
    return out


def refresh():
    try:
        events = load_events()
        with _lock:
            _cache["events"] = events
            _cache["fetched_at"] = datetime.now(LOCAL_TZ).isoformat()
        log.info("Loaded %d calendar entries", len(events))
    except Exception:
        log.exception("Calendar refresh failed; retaining last good cache")


def send_push(subscription, payload):
    if not (VAPID_PUBLIC and VAPID_PRIVATE):
        raise RuntimeError("VAPID keys are not configured")
    webpush(
        subscription_info=subscription,
        data=json.dumps(payload),
        vapid_private_key=VAPID_PRIVATE,
        vapid_claims={"sub": VAPID_SUBJECT},
    )


def push_all(payload):
    with db() as con:
        rows = con.execute("SELECT endpoint, subscription_json FROM subscriptions").fetchall()
    for row in rows:
        try:
            send_push(json.loads(row["subscription_json"]), payload)
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            log.warning("Push failed (%s): %s", status, exc)
            if status in (404, 410):
                with db() as con:
                    con.execute("DELETE FROM subscriptions WHERE endpoint=?", (row["endpoint"],))
        except Exception:
            log.exception("Push delivery failed")


def already_sent(event_id, lead):
    with db() as con:
        return con.execute("SELECT 1 FROM sent WHERE event_id=? AND lead=?", (event_id, lead)).fetchone() is not None


def mark_sent(event_id, lead):
    with db() as con:
        con.execute("INSERT OR IGNORE INTO sent VALUES (?, ?, ?)",
                    (event_id, lead, datetime.now(LOCAL_TZ).isoformat()))


def briefing_sent(day):
    with db() as con:
        return con.execute("SELECT 1 FROM briefings WHERE day=?", (day,)).fetchone() is not None


def mark_briefing(day):
    with db() as con:
        con.execute("INSERT OR IGNORE INTO briefings VALUES (?, ?)",
                    (day, datetime.now(LOCAL_TZ).isoformat()))


def event_datetime(event):
    raw = event.get("datetime")
    if not raw:
        return None
    return datetime.fromisoformat(raw).astimezone(LOCAL_TZ)


def build_briefing(today):
    with _lock:
        todays = [e.copy() for e in _cache["events"] if e["date"] == today.isoformat()]
    timed = [e for e in todays if not e["holiday"] and e["impact"] in ("high", "medium")]
    holidays = [e for e in todays if e["holiday"]]
    timed.sort(key=lambda e: event_datetime(e) or datetime.max.replace(tzinfo=LOCAL_TZ))
    lines = [f"ForexPulse · Daily briefing", today.strftime("%A, %d %B %Y") + " · IST", ""]
    if timed:
        lines.append("ECONOMIC EVENTS")
        for e in timed:
            marker = "🔴" if e["impact"] == "high" else "🟠"
            lines.append(f"{marker} {e['currency']} · {e['title']} · {e['time_label']}")
            lines.append(f"   Forecast {e['forecast']} | Previous {e['previous']}")
    else:
        lines.append("No timed high/medium impact events listed for today.")
    lines.append("")
    lines.append("BANK HOLIDAYS")
    if holidays:
        lines.extend([f"🏦 {e['currency']} · {e['title']}" for e in holidays])
    else:
        lines.append("No bank-holiday entries listed in the Forex Factory feed today.")
    lines.append("")
    lines.append("Calendar data is feed-dependent. Verify event details before trading.")
    return "\n".join(lines), len(timed), len(holidays)


def scheduled_jobs():
    now = datetime.now(LOCAL_TZ)
    today = now.date()
    # Once per date; if server starts after 08:00, send today's digest on startup.
    scheduled = datetime.combine(today, dtime(BRIEFING_HOUR, BRIEFING_MINUTE), tzinfo=LOCAL_TZ)
    if now >= scheduled and not briefing_sent(today.isoformat()):
        text, count, holiday_count = build_briefing(today)
        push_all({"title": "ForexPulse · Today's calendar", "body": text, "url": "/", "tag": "daily-" + today.isoformat()})
        mark_briefing(today.isoformat())
        log.info("Daily briefing pushed (%d events, %d holidays)", count, holiday_count)

    with _lock:
        events = [e.copy() for e in _cache["events"]]
    for e in events:
        if e["holiday"] or e["impact"] not in ("high", "medium"):
            continue
        dt = event_datetime(e)
        if not dt:
            continue
        seconds = (dt - now).total_seconds()
        for lead in (30, 5):
            if lead * 60 - 18 < seconds <= lead * 60:
                if not already_sent(e["id"], lead):
                    label = "HIGH 🔴" if e["impact"] == "high" else "MEDIUM 🟠"
                    body = (f"{e['currency']} · {e['title']}\\n{label} impact · {lead} minutes\\n"
                            f"Time: {dt.strftime('%I:%M %p')} IST\\n"
                            f"Forecast: {e['forecast']} · Previous: {e['previous']}")
                    push_all({"title": f"ForexPulse · {e['currency']} news in {lead} min",
                              "body": body, "url": "/", "tag": f"{e['id']}-{lead}"})
                    mark_sent(e["id"], lead)


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/<path:path>")
def static_files(path):
    return send_from_directory("static", path)


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "fetched_at": _cache["fetched_at"], "push_configured": bool(VAPID_PUBLIC and VAPID_PRIVATE)})


@app.get("/api/config")
def config():
    return jsonify({"vapid_public_key": VAPID_PUBLIC, "timezone": "Asia/Kolkata"})


@app.get("/api/events")
def events():
    day = request.args.get("date") or datetime.now(LOCAL_TZ).date().isoformat()
    with _lock:
        result = [e.copy() for e in _cache["events"] if e["date"] == day]
        fetched = _cache["fetched_at"]
    return jsonify({"date": day, "events": result, "fetched_at": fetched})


@app.post("/api/subscribe")
def subscribe():
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription")
    if not sub or not sub.get("endpoint") or not sub.get("keys"):
        return jsonify({"error": "Invalid push subscription"}), 400
    with db() as con:
        con.execute("INSERT OR REPLACE INTO subscriptions VALUES (?, ?, ?)",
                    (sub["endpoint"], json.dumps(sub), datetime.now(LOCAL_TZ).isoformat()))
    return jsonify({"ok": True})


@app.post("/api/test-push")
def test_push():
    push_all({"title": "ForexPulse test", "body": "Your push notifications are connected.", "url": "/", "tag": "test"})
    return jsonify({"ok": True})


@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory("static", "manifest.webmanifest")


@app.get("/sw.js")
def service_worker():
    response = send_from_directory("static", "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


def start_scheduler():
    init_db()
    refresh()
    scheduler.add_job(refresh, "interval", minutes=FETCH_MINUTES, id="refresh", max_instances=1, coalesce=True)
    scheduler.add_job(scheduled_jobs, "interval", seconds=15, id="alerts", max_instances=1, coalesce=True)
    scheduler.start()


# Start the single scheduler when the WSGI app is imported. Deploy with one
# worker so only one scheduler loop runs.
start_scheduler()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
