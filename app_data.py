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

import assets
import bot_memory as mem
import chart_read
import daily_bias
import formatting as fmt
import gemini_usage
import macro_hourly
from botlog import get_logger

log = get_logger("appdata")

OUT = Path("docs/data/app.json")
RECENT_ALERTS = 60          # alerts the app can scroll back through and search
BRIEFS_SHOWN = 25           # pre-release briefs kept in the feed
IST = timezone(timedelta(hours=5, minutes=30))
UPCOMING = 12               # releases shown on the calendar screen
RECORD_DAYS = 90            # window for the headline hit rate
ROLLING = 10                # alerts per point on the accuracy trend
FEW_CALLS = 10              # below this an asset's hit rate is shown, but greyed out as too few to judge
CALLS_LISTED = 400          # newest calls per horizon kept for the tap-through list
KINDS = {"scheduled": "Releases", "breaking": "Breaking"}   # anything else (price shocks) counts as breaking
SCREENER = Path("screener_state.json")   # written by the screener bot, if it is in this repo


# ---------------------------------------------------------------- markets no longer followed
followed = assets.strip     # what the app is shown, without Nasdaq while TRACK_NASDAQ is off (assets.py)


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
                     "pct": item.get("chg_24h_pct"), "unit": "bp" if name == "US10Y" else "%"}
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
        "country": record.get("country") or None,  # releases only: with the title it finds the release's impact
        "score": record.get("score"),            # breaking news only: how market-moving the headline was judged
        "story_id": record.get("story_id"),      # alerts on the same story share it; the Today list folds them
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
        # later headlines on this story that got no analysis of their own, and the market move that confirmed it
        "updates": [{k: u.get(k) for k in ("t", "title", "source", "score", "note") if u.get(k) is not None}
                    for u in record.get("updates") or []] or None,
        "confirmed": record.get("confirmed") or None,
        "follows": record.get("follows") or None,     # the earlier alert on the same story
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
    return mem.same_story(record, earlier)


# short enough for the app's narrow label column, where "Dollar (DXY)" would wrap onto two lines
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "10Y"}

def _family(title):
    """Group similar releases so the record screen reads by event type, not by exact wording."""
    return mem.family(title)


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
    # the day view is scored on its own: it is a reading of the whole day, not an alert, so it stays
    # out of "all" and gets its own pill
    days = {h: day_calls(window, h, bands.get(h)) for h in mem.HORIZONS}
    kinds = dict(KINDS)
    if any(days.values()):
        views["day"] = {h: _summary(c) for h, c in days.items()}
        kinds["day"] = "Day view"
    return {
        "days": RECORD_DAYS, "default": "4h", "kinds": kinds, "few": FEW_CALLS,
        "bands": {h: {SHORT.get(a, a): v for a, v in b.items()} for h, b in bands.items()},
        "views": views,
        "horizons": views["all"],          # what a page from before the split reads
        **_listed({h: sorted(calls[h] + days[h], key=lambda call: call["t"]) for h in calls}),
    }


REPEAT_GAP = timedelta(hours=4)   # a day view repeating the last one within this long is not a new call


def day_calls(since, horizon="4h", bands=None):
    """
    Every graded day-view call in the window, oldest first, in the same shape as an alert's.

    The view is rebuilt whenever news lands, often with the same calls. Counting each rebuild would
    score one opinion many times over, so a view that repeats the last counted one within REPEAT_GAP
    is left out; a change of any call, or a view standing for more than REPEAT_GAP, counts again.
    """
    calls, last = [], None
    for entry in sorted(followed(daily_bias._load_log()), key=lambda e: e["t"]):
        if entry["t"] < since:
            continue
        when = datetime.fromisoformat(entry["t"])
        if last and entry.get("bias") == last.get("bias") and when - datetime.fromisoformat(last["t"]) < REPEAT_GAP:
            continue
        last = entry
        moved = (entry.get("out") or {}).get(horizon) or {}
        if moved.get("na"):
            continue
        for asset, grade in mem._grade(entry.get("bias") or {}, moved, bands).items():
            calls.append({"id": entry["id"], "t": entry["t"], "kind": "day", "asset": asset,
                          "title": "Day view: " + (entry.get("title") or ""), "grade": grade, "move": moved.get(asset),
                          "bias": (entry.get("bias") or {}).get(asset),
                          "strength": (entry.get("strength") or {}).get(asset) or "normal",
                          "band": (bands or {}).get(asset, mem.FLAT_BAND), "confidence": entry.get("confidence")})
    return calls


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
def noted(now=None, hours=24, limit=12):
    """Headlines that mattered but got no alert of their own, newest first: the app lists them on Today.
    Hourly mode: the collected headlines with their status (waiting, weighed in a read, read) - never a bias."""
    if macro_hourly.MODE == "hourly":
        try:
            return macro_hourly.feed(macro_hourly.load(), now, limit)
        except Exception as error:
            log.warning("hourly news feed unavailable: %s", str(error)[:100])
            return []
    since = ((now or datetime.now(timezone.utc)) - timedelta(hours=hours)).isoformat()
    stored = mem._load(mem.NEWS_LOG, [])
    kept = [e for e in (stored if isinstance(stored, list) else []) if e.get("t", "") >= since and e.get("title")]
    return [{k: e.get(k) for k in ("t", "title", "source", "score", "note") if e.get(k) is not None}
            for e in sorted(kept, key=lambda e: e["t"], reverse=True)[:limit]]


def macro_status():
    """The hourly engine's freshness for the app (None in legacy mode)."""
    if macro_hourly.MODE != "hourly":
        return None
    try:
        return macro_hourly.status(macro_hourly.load())
    except Exception as error:
        log.warning("hourly status unavailable: %s", str(error)[:100])
        return None


def calendar():
    """This week's and next week's releases the bot follows (red events plus the keyword ones), read once per build."""
    try:
        from news_analysis import FEED, FEED_NEXT, load_events
        return load_events([FEED, FEED_NEXT])
    except Exception as error:
        log.info("calendar unavailable: %s", str(error)[:100])
        return None


def upcoming(events="read"):
    """The next high-impact releases, so the app can show a countdown."""
    events = calendar() if events == "read" else events
    if events is None:
        return []
    now = datetime.now(timezone.utc)
    ahead = sorted((e for e in events if e["_when"] > now), key=lambda e: e["_when"])[:UPCOMING]
    return [{"t": e["_when"].isoformat(), "title": e.get("title", ""), "country": e.get("country", ""),
             "impact": e.get("impact", ""), "forecast": e.get("forecast") or None,
             "previous": e.get("previous") or None} for e in ahead]


def impact_today(events, now=None):
    """
    {"country|title": impact} for today's releases (IST), past and still to come, so the Today tab can show only
    the High and Medium ones - including the releases already out, whose alerts carry no impact of their own.
    Keyed by country too: "Flash Manufacturing PMI" is Low for the US and High for the UK on the same day.
    """
    today = (now or datetime.now(timezone.utc)).astimezone(IST).date()
    return {f"{e.get('country', '')}|{e['title']}": e.get("impact", "") for e in events or []
            if e["_when"].astimezone(IST).date() == today and e.get("title")}


# ---------------------------------------------------------------- the screener bot
def briefs():
    """The pre-release briefs, newest first: what was expected before each release."""
    rows = sorted(mem._load(mem.BRIEFS, []), key=lambda b: b["t"], reverse=True)[:BRIEFS_SHOWN]
    return [{"id": b.get("id"), "t": b.get("t"), "title": b.get("title", ""),
             "events": b.get("events") or [], "text": b.get("text") or ""} for b in rows if b.get("t")]


def recap(path="monthly_recap.json"):
    """A stored recap, if one has been written. Absent is normal until the first run."""
    try:
        return followed(json.loads(Path(path).read_text()))
    except Exception:
        return None


# ---------------------------------------------------------------- the three views
# Where the bias block's slides come from. Day is assembled here out of the day's own alerts;
# week and month are written by their recap jobs and only read here.
DAY_HOURS = 20          # how far back "today" reaches, so an overnight release still counts


def day_view(records, now=None):
    """
    Today's view per asset, read from the whole day.

    The AI's reading of the day (daily_bias.py) when there is one for today: it weighs every release
    and breaking story, so a minor headline landing last cannot overwrite the day's main driver -
    which is what "newest alert wins" did on 14 Dec, when a Gaza alert's "oil flat" replaced twenty
    Iran-Hormuz calls of "oil up". Without one (no AI, or nothing written yet today) the same calls
    are tallied instead (tally_view), so the slide is never set by a single side story.
    """
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=DAY_HOURS)).isoformat()
    today = [r for r in records if not r.get("backfill") and r.get("t", "") >= since and r.get("bias")]
    ai = followed(daily_bias.load())
    hourly = bool(ai) and ai.get("mode") == "hourly"
    if not today and not hourly:
        return None
    if ai and ai.get("built", "") >= since and len(ai.get("bias") or {}) == len(daily_bias.GRADED):
        made = f"today's {_count(ai.get('alerts'), 'alert')}" + (
            f" and {_count(ai.get('releases'), 'release')}" if ai.get("releases") else "")
        if hourly:      # NEWS_ANALYSIS_MODE=hourly: one read of the collected news an hour, or at once after a release
            batch = ai.get("batch") or {}
            made = ("the release read" if str(ai.get("trigger", "")).startswith("release") else "the hourly read") + (
                f" of {_count(batch.get('news'), 'headline')}" if batch.get("news") else " (no new headlines)")
        paths = day_paths(ai, since)
        views = {asset: {"bias": way, "strength": (ai.get("strength") or {}).get(asset, "normal"),
                         "text": (ai.get("views") or {}).get(asset, ""), "from": made, "t": ai["built"],
                         "path": paths.get(asset, [])}
                 for asset, way in ai["bias"].items()}
        return {"window": "today", "set_by": made, "t": ai["built"], "views": views, "source": "ai",
                "check": ai.get("check"), "confidence": ai.get("confidence"),
                "drivers": ai.get("drivers"),        # B49: gold's dominant and opposing forces (absent before)
                "mode": ai.get("mode") or "legacy",  # hourly: when and why it was read (absent in legacy mode)
                "trigger": ai.get("trigger"), "stale": _stale(ai, now) if hourly else None,
                "driver": {"title": ai.get("theme") or "Today so far", "kind": "day",
                           "surprise": None, "story": ai.get("story") or "", "t": ai["built"]}}
    return tally_view(today) if today else None


def _stale(view, now):
    """An hourly view older than two hours: a read failed or was skipped, and the app says so."""
    try:
        return now - datetime.fromisoformat(view["built"]) > timedelta(hours=2)
    except Exception:
        return True


def day_paths(ai, since):
    """
    How each asset's day call got to where it is: every logged day view inside today's window,
    oldest first, kept only where the call changed (direction or strength). The app reads it to say
    "was Neutral, turned 7:11 pm" and to draw the day as a strip. The current view closes the path
    even if logging it failed, so the path always ends on what the slide shows.
    """
    built = ai["built"]
    entries = sorted((e for e in followed(daily_bias._load_log()) if since <= e.get("t", "") <= built),
                     key=lambda e: e["t"])
    entries.append({"t": built, "bias": ai["bias"], "strength": ai.get("strength") or {}})
    paths = {}
    for asset in ai["bias"]:
        steps = []
        for entry in entries:
            way = (entry.get("bias") or {}).get(asset)
            if not way:
                continue
            force = "normal" if way == "flat" else (entry.get("strength") or {}).get(asset, "normal")
            if steps and steps[-1]["bias"] == way and steps[-1]["strength"] == force:
                continue
            steps.append({"t": entry["t"], "bias": way, "strength": force})
        paths[asset] = steps
    return paths


def _count(n, word):
    n = int(n or 0)
    return f"{n} {word}{'' if n == 1 else 's'}"


SCORE_WEIGHT = 7            # a release (no score) counts like a strong headline
FORCE_WEIGHT = {"slight": 0.5, "normal": 1.0, "strong": 1.5}
HALF_LIFE = 6               # hours: a call this old counts half


def tally_view(today, now=None):
    """
    The fallback day view: every call today weighed by score, how strongly it was put and how recent
    it is. A breaking alert's "flat" on an asset is left out - it means the headline does not touch
    that asset, not that the day is flat; a release's "flat" is a real reading and counts against both ways.
    """
    now = now or datetime.now(timezone.utc)
    views = {}
    for _, _, asset in mem.CARDS:
        up = down = total = 0.0
        votes, best = 0, None
        for record in today:
            way = (record.get("bias") or {}).get(asset)
            if way is None or (way == "flat" and record.get("kind") != "scheduled"):
                continue
            age = (now - datetime.fromisoformat(record["t"])).total_seconds() / 3600
            weight = (int(record.get("score") or SCORE_WEIGHT) / 10) \
                * FORCE_WEIGHT.get((record.get("strength") or {}).get(asset), 1.0) * 0.5 ** (age / HALF_LIFE)
            total += weight
            votes += 1
            if way == "up":
                up += weight
            elif way == "down":
                down += weight
            if way != "flat" and (best is None or weight > best[0]):
                best = (weight, record)
        if not votes:
            continue
        lean = (up - down) / total
        bias = "up" if lean >= 0.25 else "down" if lean <= -0.25 else "flat"
        strength = "strong" if abs(lean) >= 0.7 else "normal" if abs(lean) >= 0.45 else "slight"
        text = f"{votes} calls today, weighted {'mostly up' if bias == 'up' else 'mostly down' if bias == 'down' else 'mixed'}"
        if best and bias != "flat":
            text += f"; strongest: {mem._clip(best[1]['title'], 60)}"
        views[asset] = {"bias": bias, "strength": strength if bias != "flat" else "normal", "text": text,
                        "from": f"today's {_count(len(today), 'call')}", "t": today[-1]["t"]}
    if not views:
        return None
    lead = max(today, key=lambda r: (int(r.get("score") or SCORE_WEIGHT), r["t"]))
    return {"window": "today", "set_by": f"today's {_count(len(today), 'call')}", "t": today[-1]["t"],
            "views": views, "driver": driver(lead), "source": "tally"}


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


WORD = {"up": "Bullish", "down": "Bearish", "flat": "Neutral"}
FLIP = {"Bullish": "Bearish", "Bearish": "Bullish"}


def combined(macro, tech):
    """
    How the technical evidence bears on the macro view, worked out from the two stored views - no extra AI
    call. The views stay independent; this only says whether the chart strengthens, partly supports,
    temporarily contradicts or contradicts the macro direction, and lists what conflicts.
    """
    if not tech:
        return None
    way = WORD.get((macro or {}).get("bias"))
    structure, pressure, stage = tech.get("structure"), tech.get("pressure"), tech.get("stage") or ""
    against = tech.get("evidence_against") or []
    if not way:
        verdict, text = "technical only", "No macro view today: the chart stands alone."
    elif way == "Neutral":
        call = WORD.get(tech.get("bias"), "Neutral")
        verdict = "technical leads" if call != "Neutral" else "no direction"
        text = ("The macro view is neutral; the chart leans " + call.lower() + "." if call != "Neutral"
                else "Neither view has a direction.")
    elif structure == way and pressure == way:
        verdict, text = "strengthens", f"The chart supports the {way.lower()} macro view: 1H structure and 15M pressure agree."
    elif structure == way and pressure == FLIP[way]:
        verdict = "contradicts" if stage in ("potential transition", "confirmed transition") else "temporarily contradicts"
        text = (f"1H structure still agrees with the {way.lower()} macro view, but 15M pressure is {pressure.lower()} "
                f"({stage}) - " + ("the structure is at risk." if verdict == "contradicts" else "a pullback against it so far."))
    elif structure == FLIP[way] and pressure == way:
        verdict, text = "partly supports", (f"1H structure is against the {way.lower()} macro view, but 15M pressure is turning "
                                            f"its way ({stage}).")
    elif structure == FLIP[way]:
        verdict, text = "contradicts", (f"The chart contradicts the {way.lower()} macro view: 1H structure is "
                                        f"{structure.lower()} and 15M pressure is {(pressure or 'neutral').lower()}.")
    else:
        verdict, text = "no technical confirmation", (f"1H structure is {(structure or 'unclear').lower()} and 15M pressure "
                                                      f"{(pressure or 'neutral').lower()}: no technical confirmation of the "
                                                      f"{way.lower()} macro view yet.")
    return {"macro": way, "verdict": verdict, "text": text, "conflicts": against[:3]}


def technical(day=None, now=None):
    """
    The technical view (chart_read.py): its own call per market, kept apart from the macro view, with the
    combined reading of the two. A market left out was shut or unreadable at the last read. None when
    there has been no read in the last day.
    """
    now = now or datetime.now(timezone.utc)
    stored = chart_read.load()
    if not stored or stored.get("built", "") < (now - timedelta(hours=DAY_HOURS)).isoformat():
        return None
    views = stored.get("calls") or {}
    macro = (day or {}).get("views") or {}
    watch = chart_read.load_watch()
    down = watch.get("ai_down") or {}
    return {"t": stored["built"], "trigger": stored.get("trigger"), "tier": stored.get("tier"),
            "strategy": stored.get("strategy"), "freshness": stored.get("freshness") or {},
            "views": views, "combined": {a: combined(macro.get(a), v) for a, v in views.items()},
            # what the chart check has seen since that AI read (code observations, not an AI view)
            "checked": watch.get("last_check"), "since": watch.get("open") or [],
            "ai_down": down.get("since"), "timing": stored.get("timing"),
            "expectations": expectations(stored["built"]), "self_check": self_check(), "thesis": thesis()}


def thesis():
    """The active market theses (at most one per horizon), or the latest one if none is active."""
    theses = chart_read.load_state("Gold").get("theses") or []
    if not theses:
        return []
    active = [t for t in theses if t["status"] == "active"] or theses[-1:]
    out = []
    for t in sorted(active, key=lambda t: ["15m", "1H", "4H"].index(t.get("horizon")) if t.get("horizon") in ("15m", "1H", "4H") else 9):
        last = (t.get("revisions") or [{}])[-1]
        out.append({"id": t["id"], "dir": t["dir"], "horizon": t.get("horizon"), "origin": t["origin"], "status": t["status"],
                    "verdict": last.get("verdict"), "reason": last.get("reason"), "revisions": len(t.get("revisions") or []),
                    "changes": last.get("changes") or [], "outcome": t.get("outcome"),
                    "original": (t.get("original_outcome") or {}).get("status") or "open"})
    return out


def expectations(built):
    """What code found when it checked the scenarios of the reads against price: the view in force first,
    then the latest resolved ones from earlier reads."""
    state = chart_read.load_state("Gold")
    rows = []
    for x in state.get("expectations") or []:
        if x.get("status") == "updated" and not x.get("area_result"):
            continue
        rows.append({"made": x["made"], "current": x["made"] == built, "role": x["role"], "dir": x["dir"],
                     "path": x["path"], "status": "stalled" if x.get("stalled") and x.get("status") == "open" else x.get("status"),
                     "text": chart_read.expectation_line(x)})
    return sorted(rows, key=lambda x: (not x["current"], x["made"]), reverse=False)[:6]


def self_check(days=30):
    """
    The technical view checked against itself, kept apart from direction hits, from the evaluation ledger
    (chart_read.read_ledger: every scenario and thesis in full, not just what memory keeps):
      - original thesis assessments and material revisions, each as right / wrong / unresolved / pending;
      - other scenarios (alternatives) - "not activated" when price never reached their area;
      - area reactions against the expected ones; theses by how they ended; invalidations moved further away;
      - early warnings confirmed by a 1H structure change within 12 hours, or not (from the read log);
      - reads with a flagged or rejected part.
    Unresolved and not activated are not counted as wrong. None until something has resolved.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    exps, theses = chart_read.read_ledger(since=cutoff)
    tally = lambda items, key: {k: sum(1 for i in items if key(i) == k) for k in sorted({key(i) for i in items})}
    rows = list(exps.values())
    originals = [exps[t["original_expectation"]] for t in theses.values() if t.get("original_expectation") in exps]
    revised = [x for x in rows if x.get("thesis") and (x.get("revision") or 0) > 0]
    stage, flagged, reads = {}, 0, 0
    for entry in chart_read._load_log():
        if entry.get("t", "") < cutoff:
            continue
        reads += 1
        flagged += bool(any((entry.get("flags") or {}).values()) or entry.get("rejected"))
        verdict = ((entry.get("review") or {}).get("stage") or {}).get("verdict")
        if verdict:
            stage[verdict] = stage.get(verdict, 0) + 1
    done = lambda xs: [x for x in xs if chart_read.assessment_result(x) != "pending"]
    out = {"days": days,
           "theses_original": tally(done(originals), chart_read.assessment_result),
           "theses_revised": tally(done(revised), chart_read.assessment_result),
           "other_scenarios": tally(done([x for x in rows if not x.get("thesis")]), chart_read.assessment_result),
           "areas": tally([x for x in rows if x.get("area_result")], lambda x: x["area_result"]["verdict"]),
           "theses": tally([t for t in theses.values() if t["status"] != "active"], lambda t: t["status"]),
           "loosened": {"invalidations moved further away": sum(1 for t in theses.values()
                                                                for u in t.get("revisions") or [] if u.get("loosened"))},
           "warnings": stage,
           "consistency": {"reads": reads, "with a flagged or rejected part": flagged}}
    if not any(out[k] for k in ("theses_original", "theses_revised", "other_scenarios", "areas", "theses", "warnings")):
        return None
    return out


def usage():
    """Estimated Gemini spend, today and this month, by purpose (gemini_usage.py). None before any is recorded."""
    try:
        s = gemini_usage.summary()
    except Exception as error:
        log.warning("usage summary failed: %s", str(error)[:120])
        return None
    if not s["month"]["calls"]:
        return None
    keep = lambda t: {"inr": t["inr"], "calls": t["calls"], "cache_share": t["cache_share"],
                      "by_purpose": [{"name": k, "calls": v["calls"], "inr": v["inr"]} for k, v in t["by_purpose"].items()]}
    return {"today": keep(s["today"]), "month": keep(s["month"]), "budget": s["budget"], "usd_inr": s["usd_inr"]}


def build():
    records = mem._records()             # already without the markets no longer followed
    # every call graded against each asset's own flat band, the same way the prompts see them
    outcomes, bands = mem.regraded(records, mem._load(mem.OUTCOMES, {}))
    outcomes, bands = followed(outcomes), followed(bands)
    events = calendar()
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
        "upcoming": upcoming(events),
        "impact_today": impact_today(events),
        "noted": noted(),
        "noted_mode": macro_hourly.MODE,           # hourly: the Today news list is collected headlines, read hourly
        "macro": macro_status(),
        "screener": screener(),
        "sources": sources(),
    }
    data["technical"] = technical((data["bias"] or {}).get("day"))
    data["usage"] = usage()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    log.info("wrote %s (%d alerts, %d upcoming, %.1f kB)",
             OUT, len(data["alerts"]), len(data["upcoming"]), OUT.stat().st_size / 1024)
    return data


if __name__ == "__main__":
    build()
