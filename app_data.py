"""
Builds the single file the web app reads: docs/data/app.json.

The bot already keeps everything the app needs, spread across its state files. This gathers it into
one small file shaped for the screens, so the app does no work beyond drawing it: no parsing of
internal formats, no second request, no stale guesses about what a field means.

Run it at the end of any workflow that changed the state, and commit docs/data/app.json with the rest.
Safe to run at any time: it only reads state and writes this one file.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot_memory as mem
import formatting as fmt
from botlog import get_logger

log = get_logger("appdata")

OUT = Path("docs/data/app.json")
RECENT_ALERTS = 40          # alerts the app can scroll back through
UPCOMING = 12               # releases shown on the calendar screen
RECORD_DAYS = 90            # window for the headline hit rate
ROLLING = 10                # alerts per point on the accuracy trend
SCREENER = Path("screener_state.json")   # written by the screener bot, if it is in this repo


# ---------------------------------------------------------------- prices
def prices():
    """Current level and 24h change per asset, from the same snapshot the alerts use."""
    from news_analysis import price_snapshot
    snap = price_snapshot(datetime.now(timezone.utc))
    out = {}
    for name in mem.CORE:
        item = snap.get(name) or {}
        if item.get("now") is None:
            continue
        out[name] = {"label": fmt.LABELS.get(name, name), "now": item["now"],
                     "pct": item.get("change_pct"), "unit": "bp" if name == "US10Y" else "%"}
    return out


# ---------------------------------------------------------------- alerts
def one_alert(record, outcomes):
    """An alert as the app shows it: what was released, the view taken, and how it turned out."""
    graded = outcomes.get(record["id"], {})
    return {
        "id": record["id"],
        "t": record["t"],
        "kind": record.get("kind", "scheduled"),
        "title": record.get("title", ""),
        "actual": record.get("actual"),
        "forecast": record.get("forecast"),
        "previous": record.get("previous"),
        "surprise": record.get("surprise"),
        "bias": record.get("bias") or {},
        "view": record.get("view") or "",
        "reaction": {k: v for k, v in (record.get("reaction") or {}).items() if v is not None},
        "outcome": {h: graded[h] for h in mem.HORIZONS if h in graded and not graded[h].get("na")},
    }


def alerts(records, outcomes):
    live = [r for r in records if not r.get("backfill")]
    return [one_alert(r, outcomes) for r in sorted(live, key=lambda r: r["t"], reverse=True)[:RECENT_ALERTS]]


# ---------------------------------------------------------------- track record
def _graded_pairs(records, outcomes, since):
    """(asset, event title, hit or miss) for every graded call in the window, oldest first."""
    pairs = []
    for record in sorted(records, key=lambda r: r["t"]):
        if record["t"] < since or record.get("backfill"):
            continue
        grades = ((outcomes.get(record["id"], {}).get("4h")) or {}).get("grades") or {}
        for asset, grade in grades.items():
            pairs.append((asset, record.get("title", ""), grade))
    return pairs


# short enough for the app's narrow label column, where "Dollar (DXY)" would wrap onto two lines
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "10Y"}

FAMILIES = [
    ("CPI", ("cpi", "consumer price")),
    ("PPI", ("ppi", "producer price")),
    ("PCE", ("pce",)),
    ("Payrolls", ("payroll", "employment change", "average hourly")),
    ("Jobless claims", ("claims",)),
    ("Unemployment rate", ("unemployment rate",)),
    ("FOMC", ("fomc", "federal funds", "rate statement", "press conference", "powell")),
    ("GDP", ("gdp",)),
    ("Retail sales", ("retail sales",)),
    ("ISM / PMI", ("ism", "pmi")),
    ("Oil inventories", ("crude", "oil invent")),
    ("Consumer sentiment", ("sentiment", "confidence")),
]


def _family(title):
    """Group similar releases so the record screen reads by event type, not by exact wording."""
    low = (title or "").lower()
    for name, words in FAMILIES:
        if any(word in low for word in words):
            return name
    return "Other"


def _rate(grades):
    """Hit rate as a whole percent. Rounded half up, because round() would turn 62.5% into 62."""
    hits = sum(1 for g in grades if g == "hit")
    return {"hits": hits, "total": len(grades),
            "pct": int(100 * hits / len(grades) + 0.5) if grades else None}


def record(records, outcomes):
    """Hit rate overall, per asset and per event type, plus the rolling trend."""
    now = datetime.now(timezone.utc)
    window = (now - timedelta(days=RECORD_DAYS)).isoformat()
    pairs = _graded_pairs(records, outcomes, window)
    if not pairs:
        return {"overall": _rate([]), "by_asset": [], "by_event": [], "rolling": [], "days": RECORD_DAYS}

    by_asset, by_event = {}, {}
    for asset, title, grade in pairs:
        by_asset.setdefault(asset, []).append(grade)
        by_event.setdefault(_family(title), []).append(grade)

    grades = [g for _, _, g in pairs]
    rolling = [_rate(grades[i:i + ROLLING])["pct"] for i in range(0, max(1, len(grades) - ROLLING + 1))][-12:]

    return {
        "days": RECORD_DAYS,
        "overall": _rate(grades),
        "rolling": [p for p in rolling if p is not None],
        "by_asset": sorted(({"name": SHORT.get(a, a), **_rate(g)} for a, g in by_asset.items()),
                           key=lambda row: row["pct"], reverse=True),
        "by_event": sorted(({"name": name, **_rate(g)} for name, g in by_event.items() if len(g) >= 3),
                           key=lambda row: row["total"], reverse=True)[:8],
    }


# ---------------------------------------------------------------- what is coming
def upcoming():
    """The next high-impact releases, so the app can show a countdown."""
    try:
        from news_analysis import FEED, FEED_NEXT, load_events
        events = load_events([FEED, FEED_NEXT])
    except Exception as error:
        log.info("calendar unavailable: %s", str(error)[:100])
        return []
    now = datetime.now(timezone.utc)
    ahead = sorted((e for e in events if e["_when"] > now), key=lambda e: e["_when"])[:UPCOMING]
    return [{"t": e["_when"].isoformat(), "title": e.get("title", ""), "country": e.get("country", ""),
             "impact": e.get("impact", ""), "forecast": e.get("forecast") or None,
             "previous": e.get("previous") or None} for e in ahead]


# ---------------------------------------------------------------- the screener bot
def screener():
    """Whatever the screener bot last found, if it shares this repo. Absent is normal."""
    try:
        return json.loads(SCREENER.read_text())
    except Exception:
        return None


# ---------------------------------------------------------------- sources
def sources():
    try:
        return json.loads(Path("source_status.json").read_text())
    except Exception:
        return {}


def build():
    records = mem._records()
    outcomes = mem._load(mem.OUTCOMES, {})
    data = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # the quote Worker, if one is deployed: the app polls it for near-live prices
        "live": (os.getenv("LIVE_QUOTES_URL") or "").strip() or None,
        "assets": [{"key": name, "label": fmt.LABELS.get(name, name)} for name in mem.CORE],
        "prices": prices(),
        "alerts": alerts(records, outcomes),
        "record": record(records, outcomes),
        "upcoming": upcoming(),
        "screener": screener(),
        "sources": sources(),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    log.info("wrote %s (%d alerts, %d upcoming, %.1f kB)",
             OUT, len(data["alerts"]), len(data["upcoming"]), OUT.stat().st_size / 1024)
    return data


if __name__ == "__main__":
    build()
