"""
Memory for the news bots.

- Every alert is logged (event, actual vs forecast, prices at alert, the view given).
- Later runs fill in what the assets actually did 1h, 4h and 24h after the alert and grade the stated views.
- ~3 years of backfilled history (backfill_history.py) gives average reactions by surprise bucket.
- New analyses get the most similar past events, those averages and the bot's own track record as context.

Files (each has one writer workflow, so git pushes don't collide):
  history_scheduled.json  <- news_analysis.py, backfill_history.py
  history_breaking.json   <- news_monitor.py,  backfill_history.py
  outcomes.json           <- news_monitor.py
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yfinance as yf

from formatting import esc

FILES = {"scheduled": Path("history_scheduled.json"), "breaking": Path("history_breaking.json")}
OUTCOMES = Path("outcomes.json")
BRIEFS = Path("briefs.json")        # pre-release briefs, kept so the app can show them too
KEEP_BRIEFS = 40
HORIZONS = {"1h": 60, "4h": 240, "24h": 1440}
FLAT_BAND = 0.15  # % move treated as "flat" when grading, until an asset has enough history for its own
FLAT_SHARE = 1 / 3   # "flat" = a move smaller than two thirds of the asset's post-release moves
FLAT_FLOOR = 0.03    # never narrower than this, so a dead-quiet spell cannot make "flat" unreachable
BAND_SAMPLES = 40    # moves needed before an asset gets its own band. 12 was far too few: a single
                     # volatile Fed week set gold's 4h band at 1.1% and every correct call missed

CORE = ["Gold", "Nasdaq", "Oil (WTI)", "DXY", "US10Y"]  # shown in alerts and graded; US10Y moves are in basis points
TRACKED = {
    "Gold": "GC=F", "Nasdaq": "NQ=F", "Oil (WTI)": "CL=F", "DXY": "DX-Y.NYB", "US10Y": "^TNX",
    # extra context, stored but not graded
    "S&P 500": "ES=F", "Dow": "YM=F", "Silver": "SI=F", "Copper": "HG=F", "Nat Gas": "NG=F",
    "Bitcoin": "BTC-USD", "USDJPY": "JPY=X", "EURUSD": "EURUSD=X", "VIX": "^VIX",
}
ASSET_ORDER = CORE

BIAS_INSTR = (
    "OUTPUT FORMAT. Reply with ONLY these nine lines, plain text, no markdown, nothing before or after:\n"
    "NASDAQ: <Slightly bearish|Bearish|Strongly bearish|Neutral|Slightly bullish|Bullish|Strongly bullish> bias "
    "- <one sentence, 20 words at most: the single driver>\n"
    "GOLD: <one of the same seven> bias - <one sentence, 20 words at most>\n"
    "OIL: <one of the same seven> bias - <one sentence, 20 words at most>\n"
    "DOLLAR: <one of the same seven> bias - <one sentence, 20 words at most, on the US dollar index (DXY)>\n"
    "STORY: <2 short sentences: what happened, and why it matters now>\n"
    "OUTLOOK: <one sentence: the 1-7 day lean>\n"
    "CHANGED: <one short sentence against the last similar alert, or 'First alert on this topic'>\n"
    "CONFIDENCE: <Low|Medium|High> - <10 words at most>\n"
    "WATCH: <one short line: the one trigger that would flip the view>\n"
    "WRITE TIGHT. Short sentences, plain words, one idea per line. Do not repeat prices or figures already shown in the "
    "alert above, do not restate the same point in two lines, and cut every phrase that adds no information "
    "(no 'it is worth noting', 'market participants', 'amid ongoing'). "
    "Pick the strength honestly: 'strongly' only when the data points one way with little to argue against it, "
    "'slightly' when it leans but the case is mixed. Neutral means genuinely two-sided, not undecided. "
    "Be decisive but honest about uncertainty. Bias = your expected direction over the next few hours."
)


# ---------------------------------------------------------------- io
def _load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _save(path, data):
    Path(path).write_text(json.dumps(data, indent=1))


def _records():
    recs = []
    for p in FILES.values():
        recs += _load(p, [])
    return recs


# ---------------------------------------------------------------- parsing helpers
def _num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s or "").replace(",", ""))
    return float(m.group()) if m else None


def surprise(actual, forecast):
    a, f = _num(actual), _num(forecast)
    if a is None or f is None:
        return None
    if abs(a - f) < 1e-9:
        return "in line"
    return "above forecast" if a > f else "below forecast"


def vs_previous(actual, previous):
    a, p = _num(actual), _num(previous)
    if a is None or p is None:
        return None
    return "unchanged" if abs(a - p) < 1e-9 else "higher" if a > p else "lower"


def _v(k, v):
    return f"{k} {v:+.1f}bp" if k == "US10Y" else f"{k} {v:+.2f}%"


CONC_KEYS = ["NASDAQ", "GOLD", "OIL", "DOLLAR", "STORY", "OUTLOOK", "CHANGED", "CONFIDENCE", "WATCH"]
CARDS = [("NASDAQ", "Nasdaq", "Nasdaq"), ("GOLD", "Gold", "Gold"), ("OIL", "Oil", "Oil (WTI)"), ("DOLLAR", "Dollar (DXY)", "DXY")]
SECTIONS = [("STORY", "Story"), ("OUTLOOK", "Outlook (1-7 days)"), ("CHANGED", "What changed"), ("CONFIDENCE", "Confidence"), ("WATCH", "Watch")]


def parse_conclusion(text):
    """Split the structured answer into {NASDAQ, GOLD, OIL, DOLLAR, STORY, OUTLOOK, CHANGED, CONFIDENCE, WATCH}."""
    out = {}
    alt = "|".join(CONC_KEYS + ["BIAS"])
    for key in CONC_KEYS:
        m = re.search(rf"^\s*\**{key}\**\s*:\s*(.+?)(?=^\s*\**(?:{alt})\**\s*:|\Z)", text or "", re.I | re.S | re.M)
        if m:
            out[key] = " ".join(m.group(1).split())
    return out


def _split_label(s):
    parts = re.split(r"\s+[-\u2013\u2014]\s+", s, maxsplit=1)
    return (parts[0].strip(), parts[1].strip() if len(parts) > 1 else "")


def parse_bias(text):
    """Direction per asset, derived from the bias labels (bullish=up, bearish=down, else flat)."""
    c = parse_conclusion(text)
    out = {}
    for key, _, name in CARDS:
        if key in c:
            label = _split_label(c[key])[0].lower()
            out[name] = "up" if "bullish" in label else "down" if "bearish" in label else "flat"
    if out:
        return out
    line = re.search(r"BIAS:\s*(.*)", text or "", re.I)  # legacy single-line format
    if line:
        names = {"gold": "Gold", "nasdaq": "Nasdaq", "oil": "Oil (WTI)", "dollar": "DXY"}
        return {names[a.lower()]: d.lower() for a, d in re.findall(r"(gold|nasdaq|oil|dollar)\s*[=:]\s*(up|down|flat)", line.group(1), re.I)}
    return {}


def render_conclusion(text):
    """Telegram HTML block: one card per asset, then story, outlook, what changed, confidence and what to watch.
    If the AI ignored the format, its raw text is sent (escaped) instead, so an alert is never blank."""
    c = parse_conclusion(text)
    if not any(k in c for k, _, _ in CARDS):
        return esc((text or "").strip())
    lines = ["<b>CONCLUSION</b>", ""]
    for key, shown, _ in CARDS:
        if key not in c:
            continue
        label, reason = _split_label(c[key])
        low = label.lower()
        icon = "\U0001F7E2" if "bullish" in low else "\U0001F534" if "bearish" in low else "\U0001F7E1"
        label = re.sub(r"\s*bias\s*$", "", label, flags=re.I)
        lines += [f"{icon} <b>{esc(shown)}</b> \u2014 {esc(label)}", esc(reason), ""]
    for key, title in SECTIONS:
        if c.get(key):
            lines += [f"<b>{esc(title)}</b>", esc(c[key]), ""]
    lines.append("<i>Macro interpretation, not financial advice.</i>")
    return "\n".join(lines)


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


_STOP = {"that", "with", "from", "this", "have", "will", "after", "over", "into", "amid", "says", "price", "shock"}


def _tok(s):
    return {w for w in re.findall(r"[a-z]{4,}", (s or "").lower()) if w not in _STOP}


# ---------------------------------------------------------------- logging
_CONFIDENCE = re.compile(r"CONFIDENCE:\s*(High|Medium|Low)", re.I)


def parse_strength(text):
    """
    How hard each bias was pressed: slight, normal or strong.

    Kept apart from the direction on purpose. Grading stays a three-way question - did it go up,
    down or nowhere - so the track record built on the old three labels remains comparable. The
    strength is for reading: "slightly bullish, and gold did nothing" is a fair call, while
    "strongly bullish, and gold did nothing" is not, and only the wording tells them apart.
    """
    out = {}
    for key, _, name in CARDS:
        label = _split_label(parse_conclusion(text).get(key, ""))[0].lower()
        if not label or ("bullish" not in label and "bearish" not in label):
            continue
        out[name] = ("slight" if re.search(r"\b(slight|slightly|mild|mildly|modest|modestly)\b", label)
                     else "strong" if re.search(r"\b(strong|strongly|sharp|sharply|heavy|heavily)\b", label)
                     else "normal")
    return out


def confidence(text):
    """How sure the conclusion claimed to be, so the record can check whether that claim holds up."""
    found = _CONFIDENCE.search(text or "")
    return found.group(1).capitalize() if found else None


def make_record(kind, title, t, snap, text, **extra):
    rec = {
        "id": f"{kind}|{t.isoformat()}|{title[:40]}",
        "kind": kind,
        "t": t.isoformat(),
        "title": title,
        "ref": {n: snap[n]["now"] for n in TRACKED if n in snap and "now" in snap[n]},
        "reaction": {n: snap[n].get("since_event_pct") for n in TRACKED if n in snap and not snap[n].get("backup")},
        "bias": parse_bias(text),
        "strength": parse_strength(text),   # slight / normal / strong, for reading; grading stays three-way
        "confidence": confidence(text),     # kept separately: the view below is clipped and may lose it
        # the model's own synthesis across all four assets, kept whole for the same reason - it is
        # the last section of the answer and the first thing the clip below would eat
        "story": (parse_conclusion(text).get("STORY") or "")[:300] or None,
        "view": (text or "")[:500],
    }
    rec.update(extra)
    if rec.get("actual") is not None:
        rec["surprise"] = surprise(rec.get("actual"), rec.get("forecast"))
        rec["vs_previous"] = vs_previous(rec.get("actual"), rec.get("previous"))
    return rec


def log_brief(brief):
    """
    Keep the pre-release brief.

    It is the most forward-looking thing the bot writes, and it used to live only in Telegram:
    nothing stored it, so the app could never show what was expected before a release.
    """
    kept = [b for b in _load(BRIEFS, []) if b.get("id") != brief.get("id")]
    _save(BRIEFS, sorted(kept + [brief], key=lambda b: b["t"])[-KEEP_BRIEFS:])


def log_alert(kind, rec):
    path = FILES["scheduled" if kind == "scheduled" else "breaking"]
    data = _load(path, [])
    data.append(rec)
    seeded = [r for r in data if r.get("backfill")]
    live = [r for r in data if not r.get("backfill")][-300:]  # never trim the backfilled history
    _save(path, sorted(seeded + live, key=lambda r: r["t"]))


def attach_view(record_id, text):
    """
    Give an alert the analysis it went out without. True if the alert was found.

    When the AI is down at release time the numbers go out bare and the analysis follows up to
    90 minutes later. That late analysis used to reach Telegram only: log_alert only ever appends,
    so the record kept its empty view, and in the app the release had no bias, no story and never
    reached the Day slide.

    It is marked late, and the track record leaves it out. A view written an hour after the release
    has already watched the first hour of the move, so grading it from the release would reward
    hindsight as if it were a forecast.
    """
    path = FILES["scheduled"]
    data = _load(path, [])
    for rec in data:
        if rec.get("id") == record_id:
            rec.update({
                "bias": parse_bias(text),
                "strength": parse_strength(text),
                "confidence": confidence(text),
                "story": (parse_conclusion(text).get("STORY") or "")[:300] or None,
                "view": (text or "")[:500],
                "late": True,
            })
            _save(path, data)
            return True
    return False


# ---------------------------------------------------------------- outcome tracking
def _grade(bias, res, bands=None):
    """Hit or miss per asset. `bands` holds each asset's flat band at this horizon; FLAT_BAND otherwise."""
    g = {}
    for asset, b in bias.items():
        pct = res.get(asset)
        if pct is None:
            continue
        band = (bands or {}).get(asset, FLAT_BAND)
        ok = (b == "up" and pct > band) or (b == "down" and pct < -band) or (b == "flat" and abs(pct) <= band)
        g[asset] = "hit" if ok else "miss"
    return g


def flat_bands(outs):
    """
    How small a move counts as "flat", per horizon and asset: {"1h": {"Gold": 0.21, ...}, ...}.

    One band for every asset was unfair. Oil routinely moves three times as far as the dollar, so a
    flat call on oil almost never came true while one on the dollar almost always did. Each asset
    now gets the size of its own quietest third of post-release moves at that horizon, which makes
    up, down and flat roughly equally likely for every asset - so a hit rate means the same thing
    on each, and guessing at random scores about a third everywhere. Assets with too little
    history keep the old fixed band.
    """
    bands = {}
    for h in HORIZONS:
        for asset in CORE:
            if asset == "US10Y":           # in basis points and never graded
                continue
            moves = sorted(abs(o[h][asset]) for o in outs.values()
                           if isinstance(o.get(h), dict) and isinstance(o[h].get(asset), (int, float)))
            band = FLAT_BAND
            if len(moves) >= BAND_SAMPLES:
                band = max(FLAT_FLOOR, round(moves[int(len(moves) * FLAT_SHARE)], 2))
            bands.setdefault(h, {})[asset] = band
    return bands


def regraded(records, outs):
    """
    The outcomes with every call graded against today's flat bands, and the bands themselves.

    Grades are worked out again from the stored moves on every read rather than trusted from disk,
    so every screen and every prompt scores a call the same way, however long ago it was saved.
    A late analysis stays measured but ungraded.
    """
    bands = flat_bands(outs)
    by_id = {r["id"]: r for r in records}
    fresh = {}
    for rid, o in outs.items():
        record = by_id.get(rid)
        kept = {}
        for h, res in o.items():
            if isinstance(res, dict) and not res.get("na") and record is not None and h in bands:
                res = dict(res)
                res["grades"] = {} if record.get("late") else _grade(record.get("bias") or {}, res, bands[h])
            kept[h] = res
        fresh[rid] = kept
    return fresh, bands


def graded_outcomes():
    """Outcomes as every reader should see them: graded against the current bands."""
    return regraded(_records(), _load(OUTCOMES, {}))[0]


def fill_outcomes():
    """Record what the assets did 1h/4h/24h after each alert. Returns True if anything was saved."""
    now = datetime.now(timezone.utc)
    outs = _load(OUTCOMES, {})
    bands = flat_bands(outs)
    cutoff = (now - timedelta(days=7)).isoformat()
    recs = [r for r in _records() if r["t"] >= cutoff and not r.get("backfill")]
    cache = {}

    def series(sym):
        if sym not in cache:
            try:
                cache[sym] = yf.Ticker(sym).history(period="7d", interval="1m")["Close"].dropna()
            except Exception:
                cache[sym] = None
        return cache[sym]

    def px_at(sym, ts):
        s = series(sym)
        if s is None or s.empty:
            return None
        before = s[s.index <= ts]
        if before.empty or ts - before.index[-1] > timedelta(minutes=45):
            return None
        return float(before.iloc[-1])

    changed = False
    for r in recs:
        t = datetime.fromisoformat(r["t"])
        o = outs.get(r["id"], {})
        for h, mins in HORIZONS.items():
            if h in o:
                continue
            due = t + timedelta(minutes=mins)
            if now < due:
                continue
            res = {}
            for name, sym in TRACKED.items():
                ref, p = (r.get("ref") or {}).get(name), px_at(sym, due)
                if ref and p:
                    res[name] = round((p - ref) * 100, 1) if name == "US10Y" else round((p / ref - 1) * 100, 2)
            if res:
                # a late view saw part of the move before it was written, so it is measured but not graded
                res["grades"] = {} if r.get("late") else _grade(r.get("bias") or {}, res, bands.get(h))
                o[h] = res
                changed = True
            elif now > due + timedelta(days=2):
                o[h] = {"na": True}  # market was closed / no data; stop retrying
                changed = True
        if o:
            outs[r["id"]] = o
    if changed:
        _save(OUTCOMES, outs)
    return changed


# ---------------------------------------------------------------- grouping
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
SAME_STORY = timedelta(minutes=30)   # a second headline this soon, with the same call, is the same story


def family(title):
    """The kind of release, so CPI m/m and Core CPI y/y are read together. "Other" if none fits."""
    low = (title or "").lower()
    for name, words in FAMILIES:
        if any(word in low for word in words):
            return name
    return "Other"


def same_story(record, earlier):
    """
    Is this breaking alert a repeat of the one just before it?

    One event often arrives as two headlines a minute apart - "Fed raises rates" and "Trump hits out
    at the Fed after rate rise" - and the bot gives both the same call. Counting both would score
    the same market move twice.
    """
    if earlier is None or record.get("kind") == "scheduled":
        return False
    gap = datetime.fromisoformat(record["t"]) - datetime.fromisoformat(earlier["t"])
    return gap <= SAME_STORY and (record.get("bias") or {}) == (earlier.get("bias") or {})


def live_calls(records, days=90):
    """Live alerts with a view, oldest first, with repeats of one story dropped."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    kept, last = [], None
    for record in sorted(records, key=lambda r: r["t"]):
        if record["t"] < since or record.get("backfill") or not record.get("bias") or record.get("late"):
            continue
        if same_story(record, last):
            continue
        if record.get("kind") != "scheduled":
            last = record
        kept.append(record)
    return kept


# ---------------------------------------------------------------- what the bot's own calls teach it
LESSON_DAYS = 90
LESSON_MIN = 3        # alerts needed before a pattern is stated at all
ANCHOR_RUN = 4        # this many same-way calls in a row on one asset is worth a warning
LESSON_ASSETS = ["Gold", "Nasdaq", "Oil (WTI)", "DXY"]
_NAMES = {"Oil (WTI)": "Oil", "DXY": "Dollar"}


def _name(asset):
    return _NAMES.get(asset, asset)


def lessons(families=()):
    """
    What the bot's own live calls show, measured, for the analysis prompt.

    The old line ("Gold 4h 1/7") said how often the bot was right and nothing about why, so it
    changed nothing. These lines give the model the patterns behind the misses: which horizon its
    calls actually work at, whether the first hours tend to run against the next day, whether it
    has been making the same call over and over, and how it did on this kind of release before.
    Counts are always shown, because a pattern on four alerts is a hint, not a rule.
    """
    outs, bands = regraded(_records(), _load(OUTCOMES, {}))
    calls = live_calls(_records(), LESSON_DAYS)
    graded = [(r, outs.get(r["id"]) or {}) for r in calls]
    graded = [(r, o) for r, o in graded if any((o.get(h) or {}).get("grades") for h in HORIZONS)]
    if len(graded) < LESSON_MIN:
        return (f"YOUR OWN LIVE CALLS: only {len(graded)} graded so far - too few to learn from yet. "
                "Lean on the logged history above.\n")

    lines = [f"YOUR OWN LIVE CALLS, MEASURED (last {LESSON_DAYS} days, {len(graded)} alerts, repeats of one "
             f"story counted once; small samples, so treat these as hints):"]

    # 1. how often right at each horizon, against calling everything flat
    by_h = []
    for h in HORIZONS:
        hit = tot = flat = 0
        for r, o in graded:
            res = o.get(h) or {}
            for asset, g in (res.get("grades") or {}).items():
                tot += 1
                hit += g == "hit"
                flat += abs(res.get(asset) or 0) <= (bands.get(h) or {}).get(asset, FLAT_BAND)
        if tot:
            by_h.append(f"{h} {hit}/{tot} (calling flat would have scored {round(100 * flat / tot)}%)")
    lines.append("- Right by horizon: " + " · ".join(by_h) + ".")

    # 2. per asset, every horizon on one line
    for asset in LESSON_ASSETS:
        parts = []
        for h in HORIZONS:
            gs = [(o.get(h) or {}).get("grades", {}).get(asset) for r, o in graded]
            gs = [g for g in gs if g]
            if gs:
                parts.append(f"{sum(g == 'hit' for g in gs)}/{len(gs)} at {h}")
        if parts:
            lines.append(f"- {_name(asset)}: " + ", ".join(parts) + ".")

    # 3. does the first session run against the next day? A market fact, not a grade
    for asset in LESSON_ASSETS:
        pairs = []
        for r, o in graded:
            early, late = (o.get("4h") or {}).get(asset), (o.get("24h") or {}).get(asset)
            band = (bands.get("24h") or {}).get(asset, FLAT_BAND)
            if isinstance(early, (int, float)) and isinstance(late, (int, float)) and abs(early) > band and abs(late) > band:
                pairs.append((early > 0) != (late > 0))
        if len(pairs) >= LESSON_MIN and sum(pairs) * 2 >= len(pairs):
            lines.append(f"- {_name(asset)}'s move in the first 4 hours ran the opposite way to its 24h move after "
                         f"{sum(pairs)} of {len(pairs)} alerts: the first reaction has often reversed.")

    # 4. the same call again and again is a sign of anchoring on one story
    for asset in LESSON_ASSETS:
        run = []
        for r, o in reversed(graded):
            way = (r.get("bias") or {}).get(asset)
            if way is None:
                continue
            if run and way != run[0][0]:
                break
            run.append((way, o))
        if len(run) >= ANCHOR_RUN and run[0][0] != "flat":
            right = {h: sum((o.get(h) or {}).get("grades", {}).get(asset) == "hit" for _, o in run) for h in ("4h", "24h")}
            seen = {h: sum(bool((o.get(h) or {}).get("grades", {}).get(asset)) for _, o in run) for h in ("4h", "24h")}
            lines.append(f"- Your last {len(run)} {_name(asset)} calls were all \"{run[0][0]}\" "
                         f"(right {right['4h']}/{seen['4h']} at 4h, {right['24h']}/{seen['24h']} at 24h). "
                         "Check you are reading this release on its own terms, not repeating the last story.")

    # 5. this kind of release before: each past live call and what followed
    for name in dict.fromkeys(f for f in families if f and f != "Other"):
        past = [(r, o) for r, o in graded if r.get("kind") == "scheduled" and family(r.get("title")) == name][-3:]
        for r, o in past:
            moves = []
            for asset in LESSON_ASSETS:
                way = (r.get("bias") or {}).get(asset)
                if way is None:
                    continue
                after = [f"{(o.get(h) or {}).get(asset):+.2f}% {h}" for h in ("4h", "24h")
                         if isinstance((o.get(h) or {}).get(asset), (int, float))]
                if after:
                    moves.append(f"{_name(asset)} called {way}, then " + ", ".join(after))
            if moves:
                surprise_note = f" ({r['surprise']})" if r.get("surprise") else ""
                lines.append(f"- Last {name}, {r['t'][:10]} {r.get('title', '')}{surprise_note}: " + "; ".join(moves) + ".")

    lines.append("Use this: if your calls have been right a day later but wrong in the first hours, say which horizon "
                 "your view is for and what would make the first reaction run the other way. Where a past call on this "
                 "kind of release missed, say what is different this time - or change the call.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- context for prompts
def _core(d):
    return {k: v for k, v in (d or {}).items() if k in CORE and v is not None}


def _fmt(r, outs):
    parts = [f"{r['t'][:10]} {r['title']}"]
    if r.get("actual") is not None:
        parts.append(f"actual {r['actual']} vs forecast {r.get('forecast') or 'n/a'} ({r.get('surprise') or r.get('vs_previous') or 'n/a'})")
    react = ", ".join(_v(k, v) for k, v in _core(r.get("reaction")).items())
    if react:
        parts.append(f"move at alert: {react}")
    daily = r.get("daily") or {}
    if daily.get("day0"):
        parts.append("event-day move: " + ", ".join(_v(k, v) for k, v in _core(daily["day0"]).items()))
    if daily.get("d5"):
        parts.append("5 trading days after: " + ", ".join(_v(k, v) for k, v in _core(daily["d5"]).items()))
    o = outs.get(r["id"], {})
    for h in HORIZONS:
        d = o.get(h)
        if d and not d.get("na"):
            parts.append(f"after {h}: " + ", ".join(_v(k, v) for k, v in _core(d).items()))
    if r.get("bias"):
        parts.append("view given: " + ", ".join(f"{k} {v}" for k, v in r["bias"].items()))
        for h in ("4h", "24h"):
            g = (o.get(h) or {}).get("grades")
            if g:
                parts.append(f"{h} result: " + ", ".join(f"{k} {v}" for k, v in g.items()))
    return " | ".join(parts)


def track_record():
    outs = graded_outcomes()
    stats = {}
    for h in ("1h", "4h"):
        for o in outs.values():
            for asset, v in ((o.get(h) or {}).get("grades") or {}).items():
                s = stats.setdefault((asset, h), [0, 0])
                s[1] += 1
                s[0] += v == "hit"
    if not stats:
        return "No graded views yet."
    return "Track record of this bot's own past views (small samples): " + "; ".join(
        f"{a} {h} {hit}/{tot}" for (a, h), (hit, tot) in sorted(stats.items()))


def _bucket_stats(recs):
    """Average event-day reaction (daily closes) across records that have it."""
    rows = [r["daily"]["day0"] for r in recs if (r.get("daily") or {}).get("day0")]
    if not rows:
        return None
    parts = []
    for a in ASSET_ORDER:
        vals = [x[a] for x in rows if x.get(a) is not None]
        if len(vals) >= 2:
            unit = "bp" if a == "US10Y" else "%"
            parts.append(f"{a} avg {sum(vals) / len(vals):+.2f}{unit} (up {sum(v > 0 for v in vals)}/{len(vals)})")
    return ", ".join(parts) or None


def _scheduled_match(title):
    recs = [r for r in _records() if r["kind"] == "scheduled" and _norm(r["title"]) == _norm(title)]
    return sorted(recs, key=lambda r: r["t"], reverse=True)


def scenario_stats(match, surprise=None, vs_prev=None):
    """Average reactions by surprise bucket (or for the bucket that just happened)."""
    stats = []
    if surprise is not None or vs_prev is not None:
        grp = [r for r in match if surprise is not None and r.get("surprise") == surprise]
        basis = surprise
        if len(grp) < 3 and vs_prev is not None:
            grp = [r for r in match if r.get("vs_previous") == vs_prev]
            basis = "unchanged" if vs_prev == "unchanged" else f"{vs_prev} than previous"
        st = _bucket_stats(grp)
        if st:
            stats.append(f"When this came in {basis} ({len(grp)} past releases), event-day moves: {st}")
        return stats
    for b in ("above forecast", "in line", "below forecast"):
        grp = [r for r in match if r.get("surprise") == b]
        st = _bucket_stats(grp)
        if st:
            stats.append(f"If {b} ({len(grp)} past releases): {st}")
    if not stats:
        for b, lab in (("higher", "higher than previous"), ("lower", "lower than previous"), ("unchanged", "unchanged")):
            grp = [r for r in match if r.get("vs_previous") == b]
            st = _bucket_stats(grp)
            if st:
                stats.append(f"If {lab} ({len(grp)} past releases): {st}")
    return stats


def history_block(kind, key, n=5, surprise=None, vs_prev=None):
    """Prompt section: similar past events, average reactions by surprise bucket, and the bot's track record."""
    outs = graded_outcomes()
    stats = []
    if kind == "scheduled":
        match = _scheduled_match(key)
        if match:
            stats = scenario_stats(match, surprise, vs_prev)
    else:
        toks = _tok(key)
        match = sorted([r for r in _records() if r["kind"] == "breaking" and toks & _tok(r["title"] + " " + r.get("view", "")[:80])],
                       key=lambda r: r["t"], reverse=True)
        st = _bucket_stats(match)
        if st:
            stats.append(f"Event-day moves across {len(match)} similar past events: {st}")
    recent = "\n".join("- " + _fmt(r, outs) for r in match[:n]) or "No similar logged events yet."
    return _hist_wrap(("\n".join(stats) + "\n" if stats else "") + f"Most recent similar events:\n{recent}\n"
                      + lessons([family(key)] if kind == "scheduled" else []))


_HIST_HEAD = ("LOGGED HISTORY (this bot's own records: ~3 years of backfilled daily-close reactions plus live alerts; "
              "small samples, evidence not certainty. Event-day move = close vs previous close.)\n")
_HIST_TAIL = ("Compare the current situation with this history (including DXY and US 10Y yield behaviour) and say whether the "
              "reaction fits or breaks the pattern. If the history is thin or empty, use live search to find how Gold, Nasdaq "
              "and Oil reacted to the last 3 releases of the same indicator or to similar past events, and say which you are "
              "relying on. Where past views missed, adjust and say why.")


def _hist_wrap(body):
    return _HIST_HEAD + body + _HIST_TAIL


def history_block_multi(items, per=4):
    """One history section for several releases at the same time. items: [(title, surprise, vs_prev)]."""
    outs = graded_outcomes()
    parts = []
    for title, sp, vp in items[:per]:
        match = _scheduled_match(title)
        if not match:
            parts.append(f"{title}: no logged history yet")
            continue
        stats = scenario_stats(match, sp, vp)
        recent = "\n".join("  - " + _fmt(r, outs) for r in match[:2])
        parts.append(f"{title}:\n" + ("\n".join("  " + x for x in stats) + "\n" if stats else "") + recent)
    if len(items) > per:
        parts.append(f"(history for {len(items) - per} more releases not shown)")
    return _hist_wrap("\n".join(parts) + "\n" + lessons([family(title) for title, _, _ in items]))


def typical_reaction(title):
    """Short lines for week-ahead previews and /history."""
    match = _scheduled_match(title)
    return scenario_stats(match) if match else []


def history_titles():
    return sorted({r["title"] for r in _records() if r["kind"] == "scheduled"})


def latest_view(asset):
    """Most recent live alert that gave a view on this asset: (record, direction) or None."""
    for r in sorted((r for r in _records() if not r.get("backfill") and r.get("bias")), key=lambda r: r["t"], reverse=True):
        if asset in r["bias"]:
            return r, r["bias"][asset]
    return None


def weekly_digest(days=7):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat()
    outs = graded_outcomes()
    recs = [r for r in _records() if r["t"] >= cutoff and not r.get("backfill")]
    if not recs:
        return "WEEKLY DIGEST\nNo alerts were sent in the last 7 days."
    sched = sum(r["kind"] == "scheduled" for r in recs)
    lines = ["WEEKLY DIGEST", f"Alerts: {len(recs)} ({sched} scheduled releases, {len(recs) - sched} breaking or price shocks)"]
    wk = {}
    for r in recs:
        for a, v in (((outs.get(r["id"]) or {}).get("4h") or {}).get("grades") or {}).items():
            s = wk.setdefault(a, [0, 0])
            s[1] += 1
            s[0] += v == "hit"
    if wk:
        lines.append("This week, 4h hit rate: " + ", ".join(f"{a} {h}/{t}" for a, (h, t) in sorted(wk.items())))
    lines.append(track_record())
    lines.append("Hit = the price moved the way the bias said, by more than that asset's flat band, four hours later. "
                 "Each asset's band is the size of its quietest third of post-release moves. Small samples.")
    return "\n".join(lines)
