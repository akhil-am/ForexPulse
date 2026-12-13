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
RECENT_ALERTS = 60          # alerts the app can scroll back through and search
BRIEFS_SHOWN = 25           # pre-release briefs kept in the feed
UPCOMING = 12               # releases shown on the calendar screen
RECORD_DAYS = 90            # window for the headline hit rate
SAME_STORY = timedelta(minutes=30)   # a second headline this soon, with the same call, is the same story
ROLLING = 10                # alerts per point on the accuracy trend
FEW_CALLS = 10              # below this an asset's hit rate is shown, but greyed out as too few to judge
CALLS_LISTED = 400          # newest calls per horizon kept for the tap-through list
KINDS = {"scheduled": "Releases", "breaking": "Breaking"}   # anything else (price shocks) counts as breaking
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
        "strength": record.get("strength") or {},
        "confidence": record.get("confidence"),
        "late": record.get("late") or None,   # an analysis that arrived after the move began
        "view": record.get("view") or "",
        "reaction": {k: v for k, v in (record.get("reaction") or {}).items() if v is not None},
        "outcome": {h: graded[h] for h in mem.HORIZONS if h in graded and not graded[h].get("na")},
    }


def alerts(records, outcomes):
    live = [r for r in records if not r.get("backfill")]
    return [one_alert(r, outcomes) for r in sorted(live, key=lambda r: r["t"], reverse=True)[:RECENT_ALERTS]]


# ---------------------------------------------------------------- track record
def _calls(records, outcomes, since, horizon="4h", bands=None):
    """
    Every graded call in the window, oldest first: one per asset per alert.

    Each carries what the bot said, what happened, how sure it claimed to be and the flat band it
    was judged against, which is what the quality figures are worked out from.
    """
    calls, last_story = [], None
    for record in sorted(records, key=lambda r: r["t"]):
        if record["t"] < since or record.get("backfill"):
            continue
        if _same_story(record, last_story):
            continue
        if record.get("kind") != "scheduled":
            last_story = record
        graded = (outcomes.get(record["id"], {}) or {}).get(horizon) or {}
        confidence = record.get("confidence") or mem.confidence(record.get("view"))
        kind = "scheduled" if record.get("kind", "scheduled") == "scheduled" else "breaking"
        for asset, grade in (graded.get("grades") or {}).items():
            calls.append({"id": record["id"], "t": record["t"], "kind": kind, "asset": asset,
                          "title": record.get("title", ""), "grade": grade, "move": graded.get(asset),
                          "bias": (record.get("bias") or {}).get(asset),
                          "strength": (record.get("strength") or {}).get(asset) or "normal",
                          "band": (bands or {}).get(asset, mem.FLAT_BAND), "confidence": confidence})
    return calls


def _same_story(record, earlier):
    """
    Is this breaking alert a repeat of the one just before it?

    One event often arrives as two headlines a minute apart - "Fed raises rates" and "Trump hits out
    at the Fed after rate rise" - and the bot gives both the same call. Scoring both counted the
    same market move twice, so a single right or wrong read moved the record twice as far.
    """
    if earlier is None or record.get("kind") == "scheduled":
        return False
    gap = datetime.fromisoformat(record["t"]) - datetime.fromisoformat(earlier["t"])
    return gap <= SAME_STORY and (record.get("bias") or {}) == (earlier.get("bias") or {})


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


def _baseline(calls):
    """
    What a bot with no opinion would have scored on exactly these releases.

    The dull strategy is to call everything flat, and it wins whenever the move stays inside the
    asset's flat band. With each asset's band set to its quietest third of moves, this sits near a
    third - and a hit rate only means something held up against it.
    """
    scored = [call for call in calls if call["move"] is not None]
    if not scored:
        return None
    hits = sum(1 for call in scored if abs(call["move"]) <= call["band"])
    return {"hits": hits, "total": len(scored), "pct": int(100 * hits / len(scored) + 0.5)}


def _captured(calls):
    """
    What following the directional calls would have earned, on average, per call, in % of price.

    A hit rate treats being right on a 0.16% move the same as being right on a 2% one; this does
    not. Neutral calls are left out: they take no position, so they capture nothing either way.
    """
    taken = [call["move"] if call["bias"] == "up" else -call["move"]
             for call in calls if call["bias"] in ("up", "down") and call["move"] is not None]
    if not taken:
        return None
    return {"avg": round(sum(taken) / len(taken), 2), "calls": len(taken)}


def _by_strength(calls):
    """Directional calls by how strongly they were put. If "Strongly" is no better than "Slightly", the
    wording carries no information."""
    order = (("strong", "Strongly"), ("normal", "Plainly"), ("slight", "Slightly"))
    rows = []
    for key, name in order:
        grades = [call["grade"] for call in calls if call["bias"] in ("up", "down") and call["strength"] == key]
        if len(grades) >= 2:
            rows.append({"name": name, **_rate(grades)})
    return rows


def _by_confidence(calls):
    """Accuracy against the confidence the bot claimed. If High is no better than Low, it is guessing."""
    buckets = {}
    for call in calls:
        if call["confidence"]:
            buckets.setdefault(call["confidence"], []).append(call["grade"])
    order = {"High": 0, "Medium": 1, "Low": 2}
    return [{"name": name, **_rate(grades)} for name, grades in
            sorted(buckets.items(), key=lambda row: order.get(row[0], 9)) if len(grades) >= 2]


def record(records, outcomes, bands=None):
    """
    The track record at each horizon the bot grades, for all alerts and for each kind on its own.

    A call can look right after an hour and wrong by the close, so all three horizons are worked out
    and the app lets you switch between them instead of picking one and hiding the rest. Releases
    and breaking news are split because they are different problems: a CPI print has a forecast to
    beat, a headline about a tanker does not.
    """
    bands = bands or {}
    window = (datetime.now(timezone.utc) - timedelta(days=RECORD_DAYS)).isoformat()
    calls = {h: _calls(records, outcomes, window, h, bands.get(h)) for h in mem.HORIZONS}
    views = {"all": {h: _summary(c) for h, c in calls.items()}}
    for kind in KINDS:
        views[kind] = {h: _summary([call for call in c if call["kind"] == kind]) for h, c in calls.items()}
    return {
        "days": RECORD_DAYS, "default": "4h", "kinds": KINDS, "few": FEW_CALLS,
        "bands": {h: {SHORT.get(a, a): v for a, v in b.items()} for h, b in bands.items()},
        "views": views,
        "horizons": views["all"],          # what a page from before the split reads
        **_listed(calls),
    }


def _listed(calls):
    """
    The individual calls, for tapping into an asset, newest first and filtered on the phone.

    Each alert is written once under "called", and each call is a short row pointing at it:
    [alert index, asset, move %, "hit" or "miss"]. Writing the alert out again for every asset and
    horizon made this the largest part of the data file.
    """
    called, index, rows = [], {}, {}
    for h, c in calls.items():
        rows[h] = []
        for call in reversed(c):
            if call["id"] not in index:
                index[call["id"]] = len(called)
                called.append({"id": call["id"], "t": call["t"], "kind": call["kind"], "title": call["title"][:90],
                               "bias": {}, "strength": {}})
            alert = called[index[call["id"]]]
            name = SHORT.get(call["asset"], call["asset"])
            alert["bias"][name], alert["strength"][name] = call["bias"], call["strength"]
            rows[h].append([index[call["id"]], name, call["move"], call["grade"]])
        rows[h] = rows[h][:CALLS_LISTED]
    return {"called": called, "calls": rows}


def _summary(calls):
    """One horizon's figures: accuracy, what it was worth against a baseline, and where it came from."""
    if not calls:
        return {"overall": _rate([]), "by_asset": [], "by_event": [], "by_confidence": [], "by_strength": [],
                "rolling": [], "baseline": None, "neutral": None}

    by_asset, by_event = {}, {}
    for call in calls:
        by_asset.setdefault(call["asset"], []).append(call)
        by_event.setdefault(_family(call["title"]), []).append(call["grade"])

    grades = [call["grade"] for call in calls]
    rolling = [_rate(grades[i:i + ROLLING])["pct"] for i in range(0, max(1, len(grades) - ROLLING + 1))][-12:]
    flat = sum(1 for call in calls if call["bias"] == "flat")
    assets = [{"name": SHORT.get(a, a), **_rate([call["grade"] for call in c]), "captured": _captured(c)}
              for a, c in by_asset.items()]
    # the ones with enough calls to judge first, best first; the thin ones after them
    assets.sort(key=lambda row: (row["total"] < FEW_CALLS, -(row["pct"] or 0)))

    return {
        "overall": _rate(grades),
        "rolling": [p for p in rolling if p is not None],
        "baseline": _baseline(calls),
        # how often the bot declined to pick a side: a high share inflates the headline hit rate
        "neutral": {"count": flat, "total": len(calls), "pct": int(100 * flat / len(calls) + 0.5)},
        "by_asset": assets,
        "by_event": sorted(({"name": name, **_rate(g)} for name, g in by_event.items() if len(g) >= 3),
                           key=lambda row: row["total"], reverse=True)[:8],
        "by_confidence": _by_confidence(calls),
        "by_strength": _by_strength(calls),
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
def briefs():
    """The pre-release briefs, newest first: what was expected before each release."""
    rows = sorted(mem._load(mem.BRIEFS, []), key=lambda b: b["t"], reverse=True)[:BRIEFS_SHOWN]
    return [{"id": b.get("id"), "t": b.get("t"), "title": b.get("title", ""),
             "events": b.get("events") or [], "text": b.get("text") or ""} for b in rows if b.get("t")]


def recap(path="monthly_recap.json"):
    """A stored recap, if one has been written. Absent is normal until the first run."""
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return None


# ---------------------------------------------------------------- the three views
# Where the bias block's slides come from. Day is assembled here out of the day's own alerts;
# week and month are written by their recap jobs and only read here.
DAY_HOURS = 20          # how far back "today" reaches, so an overnight release still counts


def day_view(records, now=None):
    """
    Today's view per asset: the most recent thing the bot said about it, and what set that.

    Not an average of the day's alerts. A view is a reading of everything known so far, so the
    newest one already answers the older ones - averaging a morning call against the afternoon's
    revision of it would bury exactly the change the reader wants to see. Each asset keeps its own
    latest, because one release can speak to gold and say nothing about oil.
    """
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=DAY_HOURS)
    views, newest = {}, None
    for record in sorted(records, key=lambda r: r["t"]):
        if record.get("backfill") or datetime.fromisoformat(record["t"]) < since:
            continue
        said = mem.parse_conclusion(record.get("view") or "")
        bias = record.get("bias") or {}
        for key, _, asset in mem.CARDS:
            if asset not in bias:
                continue
            views[asset] = {
                "bias": bias[asset],
                "strength": (record.get("strength") or {}).get(asset, "normal"),
                "text": mem._split_label(said.get(key, ""))[1],
                "from": record.get("title", ""),
                "t": record["t"],
            }
            newest = record
    if not views:
        return None
    return {"window": "today", "set_by": (newest or {}).get("title"), "t": (newest or {}).get("t"),
            "views": views, "driver": driver(newest)}


def driver(record):
    """
    What moved the day, for the big tile: the release itself and the model's reading of it.

    This replaced a score that summed the four verdicts into one "risk" number. That number was
    double-counting: gold is priced in dollars, so a bullish-gold view and a bearish-dollar view
    are usually one observation written twice, and Nasdaq sits on a different axis again. Adding
    correlated labels together produced something that looked measured and measured nothing.

    The model already does this job properly in its STORY line - it read all four assets and the
    data behind them before writing it - so the tile shows that instead of arithmetic.
    """
    if not record:
        return None
    return {
        "title": record.get("title", ""),
        "kind": record.get("kind"),
        "surprise": record.get("surprise") or record.get("vs_previous"),
        "story": record.get("story") or mem.parse_conclusion(record.get("view") or "").get("STORY") or "",
        "t": record.get("t"),
    }


def since_written(view, records):
    """
    How many releases have landed since a stored view was written.

    A recap is frozen at the moment it was made, which is right - it records a period, it is not a
    live reading. What is not right is letting it pass for current. The month's view is written on
    CPI day and a Fed decision three weeks later does not touch it, so the slide says how much has
    happened that it does not account for and the reader can weigh it accordingly.
    """
    built = view.get("built") if isinstance(view, dict) else None
    if not built:
        return view
    try:
        when = datetime.fromisoformat(built)
    except ValueError:
        return view
    view["since"] = sum(
        1 for r in records
        if not r.get("backfill") and r.get("kind") == "scheduled"
        and datetime.fromisoformat(r["t"]) > when)
    return view


def bias_slides(records):
    """The three slides: today assembled from its alerts, the week and month read from their recaps."""
    week, month = recap("weekly_recap.json"), recap("monthly_recap.json")
    return {"day": day_view(records),
            "week": since_written(week, records) if week else None,
            "month": since_written(month, records) if month else None}


def screener():
    """Whatever the screener bot last found, if it shares this repo. Absent is normal."""
    try:
        return json.loads(SCREENER.read_text())
    except Exception:
        return None


# ---------------------------------------------------------------- sources
def sources():
    """Which providers are working, trimmed to what the app shows: name, state, last success."""
    try:
        providers = json.loads(Path("source_status.json").read_text()).get("providers") or []
    except Exception:
        return []
    return [{"name": p.get("name", ""), "status": p.get("status", ""), "mode": p.get("mode", ""),
             "last_success": p.get("last_success"),
             "error": (p.get("errors") or [None])[-1]} for p in providers]


def build():
    records = mem._records()
    # every call graded against each asset's own flat band, the same way the prompts see them
    outcomes, bands = mem.regraded(records, mem._load(mem.OUTCOMES, {}))
    data = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # the quote Worker, if one is deployed: the app polls it for near-live prices
        "live": (os.getenv("LIVE_QUOTES_URL") or "").strip() or None,
        "assets": [{"key": name, "label": fmt.LABELS.get(name, name)} for name in mem.CORE],
        "prices": prices(),
        "alerts": alerts(records, outcomes),
        "briefs": briefs(),
        "recap": recap(),                     # kept for a page build that predates the bias block
        "bias": bias_slides(records),
        "record": record(records, outcomes, bands),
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
