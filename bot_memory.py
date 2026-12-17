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

import assets
import rolls

from botlog import get_logger
from formatting import esc

log = get_logger("memory")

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

# Shown in alerts and graded; US10Y moves are in basis points. Nasdaq only while TRACK_NASDAQ is on (assets.py).
CORE = assets.keep(["Gold", "Nasdaq", "Oil (WTI)", "DXY", "US10Y"])
TRACKED = {name: symbol for name, symbol in {
    "Gold": "GC=F", "Nasdaq": "NQ=F", "Oil (WTI)": "CL=F", "DXY": "DX-Y.NYB", "US10Y": "^TNX",
    # extra context, stored but not graded
    "S&P 500": "ES=F", "Dow": "YM=F", "Silver": "SI=F", "Copper": "HG=F", "Nat Gas": "NG=F",
    "Bitcoin": "BTC-USD", "USDJPY": "JPY=X", "EURUSD": "EURUSD=X", "VIX": "^VIX",
}.items() if assets.on(name)}
ASSET_ORDER = CORE

# the asset lines of the answer, in order; the first carries the full list of the seven labels
_VIEW_LINES = [(key, rest) for key, rest in (
    ("NASDAQ", "- <one sentence, 20 words at most: the single driver>"),
    ("GOLD", "- <one sentence, 20 words at most>"),
    ("OIL", "- <one sentence, 20 words at most>"),
    ("DOLLAR", "- <one sentence, 20 words at most, on the US dollar index (DXY)>"),
) if assets.on(key)]
_LABELS7 = "<Slightly bearish|Bearish|Strongly bearish|Neutral|Slightly bullish|Bullish|Strongly bullish>"
_FIRST_RESTS = {"GOLD": "- <one sentence, 20 words at most: the single driver>"}
_N_LINES = {8: "eight", 9: "nine"}.get(len(_VIEW_LINES) + 5, str(len(_VIEW_LINES) + 5))

BIAS_INSTR = (
    f"OUTPUT FORMAT. Reply with ONLY these {_N_LINES} lines, plain text, no markdown, nothing before or after:\n"
    + "".join(f"{key}: {_LABELS7 if i == 0 else '<one of the same seven>'} bias "
              f"{_FIRST_RESTS.get(key, rest) if i == 0 else rest}\n" for i, (key, rest) in enumerate(_VIEW_LINES)) +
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
    """Every logged alert, for reading. Without Nasdaq's calls while it is switched off (assets.strip): the
    files keep them, and every write here loads the file itself, never this."""
    recs = []
    for p in FILES.values():
        recs += _load(p, [])
    return assets.strip(recs)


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


CONC_KEYS = assets.keep(["NASDAQ", "GOLD", "OIL", "DOLLAR"]) + ["STORY", "OUTLOOK", "CHANGED", "CONFIDENCE", "WATCH"]
CARDS = [card for card in (("NASDAQ", "Nasdaq", "Nasdaq"), ("GOLD", "Gold", "Gold"), ("OIL", "Oil", "Oil (WTI)"),
                           ("DOLLAR", "Dollar (DXY)", "DXY")) if assets.on(card[0])]
SECTIONS = [("STORY", "Story"), ("OUTLOOK", "Outlook (1-7 days)"), ("CHANGED", "What changed"), ("CONFIDENCE", "Confidence"), ("WATCH", "Watch")]


def parse_conclusion(text):
    """Split the structured answer into {NASDAQ, GOLD, OIL, DOLLAR, STORY, OUTLOOK, CHANGED, CONFIDENCE, WATCH}."""
    out = {}
    # a stray NASDAQ line never runs into the line above it; nor do the day view's own THEME, DRIVERS and CHECK
    # lines (before B49 its CHECK line ran into WATCH)
    alt = "|".join(CONC_KEYS + ["BIAS", "NASDAQ", "THEME", "DRIVERS", "CHECK"])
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
        return {names[a.lower()]: d.lower() for a, d in re.findall(r"(gold|nasdaq|oil|dollar)\s*[=:]\s*(up|down|flat)", line.group(1), re.I)
                if assets.on(names[a.lower()])}
    return {}


VIEW_KEYS = assets.keep(["NASDAQ", "GOLD", "OIL", "DOLLAR"])
REFORMAT = ("The market analysis below did not follow the required format, so its calls cannot be read. Rewrite it "
            "into the format exactly. Keep its views, strengths and reasons word for word where you can; add no new "
            "facts or views. Leave out any line the analysis gives you nothing for, rather than inventing it.\n\n"
            "{format}\n\nANALYSIS TO REWRITE:\n{text}")


def unreadable(text):
    """The parts of a reply the bot cannot read: missing asset calls, and a missing STORY."""
    found = parse_conclusion(text)
    missing = [key for key in VIEW_KEYS if key not in found]
    if "STORY" not in found:
        missing.append("STORY")
    return missing


def ensure_format(text, ask):
    """
    A reply the bot can read and save, or the original if it cannot be helped.

    Every call is saved from this reply, graded later and fed back into the memory. A reply that
    drifted from the format - a missing GOLD line, say - still went out to the phone, but its calls
    were silently missing from the record. Now it is checked first, and if anything cannot be read
    the model is asked once to reformat it. The rewrite is used only if it reads better.
    """
    missing = unreadable(text)
    if not text or not missing:
        return text
    log.warning("AI reply is missing %s - asking for a reformat", ", ".join(missing))
    try:
        fixed = ask(REFORMAT.format(format=BIAS_INSTR, text=text))
    except Exception as error:
        log.warning("reformat failed (%s); keeping the reply as it came", str(error)[:100])
        return text
    still = unreadable(fixed)
    if len(still) < len(missing):
        log.info("reformat recovered %s", ", ".join(m for m in missing if m not in still))
        return fixed
    log.warning("reformat did not help; keeping the reply as it came")
    return text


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


def find(record_id):
    """One logged alert by its id, or None."""
    return next((r for r in _records() if r["id"] == record_id), None)


def card(record):
    """
    An alert in the shape the app shows it, to travel inside the web push notification.

    The app's data file is published a minute or two after an alert goes out, so a tapped
    notification used to open on "Just released, fills in by itself". With the alert inside the
    notification, the phone already has it: the app shows it at once, and the published copy (with
    prices and, later, how it turned out) replaces it when it lands.
    """
    if not record:
        return None
    keep = ("id", "t", "kind", "title", "actual", "forecast", "previous", "surprise", "confidence", "late",
            "follows", "confirmed")
    out = {k: record.get(k) for k in keep if record.get(k) not in (None, "")}
    out.update({"bias": record.get("bias") or {}, "strength": record.get("strength") or {},
                "view": record.get("view") or ""})
    return out


def add_update(record_id, update):
    """
    A later headline on a breaking story, kept under the alert it follows (it got no analysis of its
    own). The app lists these under the alert, and the next analysis of the story is given them.
    update: {t, title, source, score, note?}. True if the alert was found.
    """
    path = FILES["breaking"]
    data = _load(path, [])
    for rec in data:
        if rec.get("id") == record_id:
            if any(u.get("title") == update.get("title") for u in rec.get("updates") or []):
                return True
            rec["updates"] = ((rec.get("updates") or []) + [update])[-12:]
            _save(path, data)
            return True
    return False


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


def price_reader():
    """
    (px_at, rolled): the price of a symbol at a moment (None if no trade within 45 minutes before),
    and the contract-switch factor between two moments (1.0 when none). Prices are read once per
    symbol per run. Shared by the alert grading here and the day-view grading in daily_bias.
    """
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

    switches = {}

    def rolled(sym, start, end):
        """How much of a move from start to end was a futures contract switch (1.0 = none)."""
        if sym not in switches:
            switches[sym] = rolls.jumps(sym, series(sym)) if sym in rolls.ROLLING else []
        return rolls.factor(sym, None, start, end, found=switches[sym]) if switches[sym] else 1.0

    return px_at, rolled


def fill_outcomes():
    """Record what the assets did 1h/4h/24h after each alert. Returns True if anything was saved."""
    now = datetime.now(timezone.utc)
    outs = _load(OUTCOMES, {})
    bands = flat_bands(outs)
    cutoff = (now - timedelta(days=7)).isoformat()
    recs = [r for r in _records() if r["t"] >= cutoff and not r.get("backfill")]
    px_at, rolled = price_reader()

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
                    switch = rolled(sym, t, due)
                    if switch != 1.0:
                        p /= switch
                        res.setdefault("rolled", []).append(name)
                        log.info("%s %s: contract switch of %+.2f%% taken out of the move", r["title"][:30], name,
                                 (switch - 1) * 100)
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


# ---------------------------------------------------------------- memory for the AI prompt
# The model is called fresh every time and remembers nothing, so this block is its whole memory. It is
# written to be read in seconds: a fixed order, one fact per line, a count on every pattern, no number
# it cannot use, nothing said twice, and a size budget that drops the least useful lines first.
#
#   THE STORY SO FAR - where the economy and markets stand: the month and week in review, every
#      release of the last three weeks against its forecast, and the story lines of the latest alerts.
#      Without it each analysis starts from scratch and can tell a different story every time.
#   HOW THIS HAS MOVED MARKETS - averages from about three years of daily closes, split by the
#      surprise that matters. The most reliable evidence here.
#   YOUR PAST CALLS ON THIS - the bot's own calls on this kind of release, and what followed.
#   YOUR TRACK RECORD - how often right, and the patterns behind the misses.
#   Then one short instruction on how to use it, consistent with the output format.
MEMORY_BUDGET = 5000        # characters, about 1,250 tokens; past this the lowest-priority lines go
STORY_FILES = {"month": Path("monthly_recap.json"), "week": Path("weekly_recap.json")}
MONTH_FRESH = timedelta(days=35)    # a month in review older than this no longer describes "now"
WEEK_FRESH = timedelta(days=8)
LEDGER_DAYS = 30            # releases listed with their actual against forecast
LEDGER_MAX = 18
STORIES = 6                 # latest alert story lines carried forward
STORY_DAYS = 7
STORY_CHARS = 240
NEWS_LOG = Path("news_log.json")   # headlines that mattered but did not reach the alert threshold
NEWS_KEEP = timedelta(days=3)
NEWS_MAX = 80
NEWS_HOURS = 24             # how far back "also in the news" looks
NEWS_SHOWN = 6
MIN_CASES = 3               # fewer past cases than this and a pattern is not stated
MATCH_WORDS = 2             # a past headline must share this many words with the new one to count as similar
RECORD_DAYS = 90
ANCHOR_RUN = 4              # this many same-way calls in a row on one asset earns a warning
CALL_ASSETS = assets.keep(["Gold", "Nasdaq", "Oil (WTI)", "DXY"])
_SHORT = {"Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "10Y"}
_BUCKETS = (("above forecast", "ABOVE forecast"), ("in line", "IN LINE"), ("below forecast", "BELOW forecast"))
_VS_PREV = {"higher": "HIGHER than previous", "lower": "LOWER than previous", "unchanged": "UNCHANGED from previous"}


def _short(asset):
    return _SHORT.get(asset, asset)


def _move(asset, value):
    return f"{value:+.0f}bp" if asset == "US10Y" else f"{value:+.1f}%"


def _lean(recs, key):
    """'Gold -0.4% (down 10/14) · Oil ...' - average daily-close move and how often it went that way."""
    rows = [(r.get("daily") or {}).get(key) for r in recs]
    rows = [row for row in rows if row]
    parts = []
    for asset in CORE:
        values = [row[asset] for row in rows if isinstance(row.get(asset), (int, float))]
        if len(values) < MIN_CASES:
            continue
        average, ups = sum(values) / len(values), sum(v > 0 for v in values)
        if abs(average) < (0.5 if asset == "US10Y" else 0.05):
            parts.append(f"{_short(asset)} flat (up {ups}/{len(values)})")
            continue
        way, count = ("up", ups) if average > 0 else ("down", len(values) - ups)
        parts.append(f"{_short(asset)} {_move(asset, average)} ({way} {count}/{len(values)})")
    return " · ".join(parts)


def _release_lines(title, surprise=None, vs_prev=None):
    """Section A for one scheduled release: what followed each kind of result, or the one that just happened."""
    past = [r for r in _scheduled_match(title) if (r.get("daily") or {}).get("day0")]
    if len(past) < MIN_CASES:
        return [(1, f"{title}: under {MIN_CASES} logged releases - search how the last 3 moved {assets.listing(('Gold', 'Nasdaq', 'Oil'))}.")]
    lines = []
    if surprise is None and vs_prev is None:                 # before the release: every outcome, so the brief can map each
        for key, label in _BUCKETS:
            group = [r for r in past if r.get("surprise") == key]
            if len(group) >= MIN_CASES:
                lines.append((1, f"{title} {label} (n={len(group)}), move on the day: {_lean(group, 'day0')}"))
        if not lines:
            for key, label in _VS_PREV.items():
                group = [r for r in past if r.get("vs_previous") == key]
                if len(group) >= MIN_CASES:
                    lines.append((1, f"{title} {label} (n={len(group)}), move on the day: {_lean(group, 'day0')}"))
        return lines or [(1, f"{title} (n={len(past)}), move on the day: {_lean(past, 'day0')}")]

    group, label = [r for r in past if surprise and r.get("surprise") == surprise], dict(_BUCKETS).get(surprise)
    if len(group) < MIN_CASES and vs_prev:
        group, label = [r for r in past if r.get("vs_previous") == vs_prev], _VS_PREV.get(vs_prev)
    if len(group) < MIN_CASES:
        group, label = past, "any result"
    lines.append((1, f"{title}, past releases {label} (n={len(group)}), move on the day: {_lean(group, 'day0')}"))
    five = _lean(group, "d5")
    if five:
        lines.append((3, f"  ...and 5 trading days later: {five}"))   # what the OUTLOOK line is about
    return lines


def _similar_headlines(text):
    """Past breaking events that share at least MATCH_WORDS words with this one - not just "Iran" or "Fed"."""
    words = {w.rstrip("s") for w in _tok(text)}
    need = min(MATCH_WORDS, len(words)) or 1
    scored = []
    for r in _records():
        if r["kind"] != "breaking":
            continue
        shared = len(words & {w.rstrip("s") for w in _tok(r["title"])})
        if shared >= need:
            scored.append((shared, r["t"], r))
    return [r for _, _, r in sorted(scored, key=lambda x: (x[0], x[1]), reverse=True)]


def _headline_lines(text):
    """Section A for a headline: how similar past events moved markets on the day."""
    similar = [r for r in _similar_headlines(text) if (r.get("daily") or {}).get("day0")]
    if len(similar) < MIN_CASES:
        return [(1, "Similar past headlines: under 3 logged - search how markets reacted to the last comparable events.")]
    examples = "; ".join(dict.fromkeys(r["title"][:50] for r in similar[:3]))
    return [(1, f"Similar past headlines (n={len(similar)}, e.g. {examples}), move on the day: {_lean(similar, 'day0')}")]


def log_news(entries):
    """
    Keep headlines the monitor scored as notable but not alert-worthy (5-6 out of 10).

    They never became alerts, so until now they vanished - and the memory saw only the biggest
    events. One story is kept once, at its highest score. entries: [{t, title, source, score, topic}]
    """
    if not entries:
        return
    cutoff = (datetime.now(timezone.utc) - NEWS_KEEP).isoformat()
    kept = {}
    stored = _load(NEWS_LOG, [])
    for entry in [e for e in (stored if isinstance(stored, list) else []) + list(entries) if e.get("t", "") >= cutoff]:
        key = (entry.get("topic") or entry["title"]).lower()[:60]
        if key not in kept or entry.get("score", 0) > kept[key].get("score", 0):
            kept[key] = entry
    _save(NEWS_LOG, sorted(kept.values(), key=lambda e: e["t"], reverse=True)[:NEWS_MAX])


def _news_lines(now):
    """'Also in the news': the day's notable headlines that did not become alerts, strongest first."""
    since = (now - timedelta(hours=NEWS_HOURS)).isoformat()
    stored = _load(NEWS_LOG, [])
    recent = [e for e in (stored if isinstance(stored, list) else []) if e.get("t", "") >= since and e.get("title")]
    recent.sort(key=lambda e: (e.get("score", 0), e["t"]), reverse=True)
    if not recent:
        return []
    items = [f"{datetime.fromisoformat(e['t']):%d %b %H:%M} {_clip(e['title'], 90)} ({e.get('score')}/10"
             + (f", {e['note']})" if e.get("note") else ")")
             for e in recent[:NEWS_SHOWN]]
    return [(3, f"Also in the news, last {NEWS_HOURS}h, times UTC (scored below the alert line): " + " · ".join(items))]


def _clip(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def _whole_sentences(text):
    """
    A story taken from an older alert's stored view, which was clipped at 500 characters and can end
    mid-word. Keep the complete sentences; nothing at all if not one survived.
    """
    text = " ".join((text or "").split())
    if not text or text.endswith((".", "!", "?")):
        return text
    end = max(text.rfind(". "), text.rfind("! "), text.rfind("? "))
    return text[:end + 1] if end > 0 else ""


def _recap(which, now):
    """The stored month or week in review, if it is recent enough to describe the present."""
    try:
        data = json.loads(STORY_FILES[which].read_text())
        built = datetime.fromisoformat(data["built"])
    except Exception:
        return None
    return assets.strip(data) if now - built <= (MONTH_FRESH if which == "month" else WEEK_FRESH) else None


def _story_lines(now=None):
    """
    THE STORY SO FAR: the big picture first, then what each recent release and alert added to it.
    Every line is dated, so the model can tell a settled theme from yesterday's headline.
    """
    now = now or datetime.now(timezone.utc)
    lines, newest = [], None
    month, week = _recap("month", now), _recap("week", now)
    if month:
        lines.append((1, f"Month in review ({month.get('window', '')}): " + " | ".join(month.get("data") or [])))
        newest = month["built"]
    if week and (not month or week["built"] > month["built"]):
        force = {"slight": "slightly ", "strong": "strongly "}
        verdicts = ", ".join(f"{asset.title()} {force.get((week.get('strength') or {}).get(asset), '')}{way}"
                             for asset, way in (week.get("bias") or {}).items())
        lines.append((2, f"Week in review ({week.get('window', '')}): " + " | ".join(week.get("data") or [])
                      + (f" Verdict: {verdicts}." if verdicts else "")))
        newest = week["built"]

    since = (now - timedelta(days=LEDGER_DAYS)).isoformat()
    released = sorted((r for r in _records() if r["kind"] == "scheduled" and not r.get("backfill") and r["t"] >= since),
                      key=lambda r: r["t"], reverse=True)[:LEDGER_MAX]
    if released:
        def result(r):
            # the country matters: UK GDP read as US growth would turn the whole story
            name = r["title"] + (f" ({r['country']})" if r.get("country") and r["country"] != "USD" else "")
            if r.get("actual") is None:
                return f"{name} (no number)"
            forecast = f" vs {r['forecast']} f" if r.get("forecast") else ""
            return f"{name} {r['actual']}{forecast}"
        days = {}
        for r in reversed(released):
            days.setdefault(datetime.fromisoformat(r["t"]).strftime("%d %b"), []).append(result(r))
        lines.append((2, f"Releases, last {LEDGER_DAYS} days: " + " · ".join(f"{day}: " + ", ".join(items)
                                                                          for day, items in days.items())))

    since = (now - timedelta(days=STORY_DAYS)).isoformat()
    told = []
    for r in sorted(live_calls(_records(), STORY_DAYS + 1), key=lambda r: r["t"], reverse=True):
        story = r.get("story") or _whole_sentences(parse_conclusion(r.get("view") or "").get("STORY"))
        if r["t"] < since or not story:
            continue
        kind = "news" if r.get("kind") != "scheduled" else "release"
        # news stories give way before the bot's own calls on this release do
        later = (r.get("updates") or [])[-1:]     # the newest headline on this story since the alert
        later = f" Later ({datetime.fromisoformat(later[0]['t']):%H:%M}): {_clip(later[0]['title'], 70)}" if later else ""
        told.append((3, f"{datetime.fromisoformat(r['t']):%d %b} ({kind}) {_clip(r.get('title'), 50)}: {_clip(story, STORY_CHARS)}{later}"))
        newest = max(newest or "", r["t"])
        if len(told) == STORIES:
            break
    if told:
        lines.append((3, "Latest alerts, newest first:"))
        lines += told
    lines += _news_lines(now)
    return lines, (datetime.fromisoformat(newest).strftime("%d %b") if newest else None)


def _graded_calls():
    """The bot's live calls in the record window, repeats of one story dropped, each with its regraded outcome."""
    outs, bands = regraded(_records(), _load(OUTCOMES, {}))
    calls = [(r, outs.get(r["id"]) or {}) for r in live_calls(_records(), RECORD_DAYS)]
    return [(r, o) for r, o in calls if any((o.get(h) or {}).get("grades") for h in HORIZONS)], bands


def _call_line(record, outcome):
    """'10 Dec Core CPI m/m (in line): Gold up -> -2.0% 4h, -1.9% 24h ✗ · ...' - one past call and what followed."""
    bits = []
    for asset in CALL_ASSETS:
        way = (record.get("bias") or {}).get(asset)
        if way is None:
            continue
        moves = [f"{_move(asset, (outcome.get(h) or {})[asset])} {h}" for h in ("4h", "24h")
                 if isinstance((outcome.get(h) or {}).get(asset), (int, float))]
        mark = {"hit": " ✓", "miss": " ✗"}.get((outcome.get("4h") or {}).get("grades", {}).get(asset), "")
        if moves:
            bits.append(f"{_short(asset)} {way} → " + ", ".join(moves) + mark)
    when = datetime.fromisoformat(record["t"]).strftime("%d %b")
    note = f" ({record['surprise']})" if record.get("surprise") else ""
    return f"{when} {record.get('title', '')[:45]}{note}: " + " · ".join(bits)


def _calls_lines(graded, families=(), headline=None):
    """Section B: the bot's own past calls on this kind of release, or on similar headlines."""
    if headline is not None:
        ids = {r["id"] for r in _similar_headlines(headline)}
        past = [(r, o) for r, o in graded if r["id"] in ids]
    else:
        wanted = {f for f in families if f and f != "Other"}
        past = [(r, o) for r, o in graded if r.get("kind") == "scheduled" and family(r.get("title")) in wanted]
    return [(2, _call_line(r, o)) for r, o in past[-2:][::-1]]


def _record_lines(graded, bands):
    """Section C: how often right at each horizon, and the patterns behind the misses. Returns (lines, early_miss)."""
    if len(graded) < MIN_CASES:
        return [(2, f"Your live record: {len(graded)} graded alert(s) so far - too few to judge.")], False
    lines, rate = [], {}
    flat = {}
    for h in HORIZONS:
        hits = total = still = 0
        for r, o in graded:
            res = o.get(h) or {}
            for asset, grade in (res.get("grades") or {}).items():
                total += 1
                hits += grade == "hit"
                still += abs(res.get(asset) or 0) <= (bands.get(h) or {}).get(asset, FLAT_BAND)
        if total:
            rate[h], flat[h] = (hits, total), round(100 * still / total)
    per_asset = []
    for asset in CALL_ASSETS:
        cells = []
        for h in HORIZONS:
            grades = [g for g in ((o.get(h) or {}).get("grades", {}).get(asset) for _, o in graded) if g]
            cells.append(f"{sum(g == 'hit' for g in grades)}/{len(grades)}" if grades else "-")
        per_asset.append(f"{_short(asset)} " + " ".join(cells))
    lines.append((1, f"Your record, last {RECORD_DAYS} days ({len(graded)} alerts), right at 1h 4h 24h: " + " · ".join(per_asset)
                  + " (calling flat would score " + "/".join(f"{flat[h]}%" for h in HORIZONS if h in flat) + ")"))

    reversed_assets = []
    for asset in CALL_ASSETS:
        pairs = []
        for _, o in graded:
            early, late = (o.get("4h") or {}).get(asset), (o.get("24h") or {}).get(asset)
            band = (bands.get("24h") or {}).get(asset, FLAT_BAND)
            if isinstance(early, (int, float)) and isinstance(late, (int, float)) and min(abs(early), abs(late)) > band:
                pairs.append((early > 0) != (late > 0))
        if len(pairs) >= MIN_CASES and sum(pairs) * 2 > len(pairs):
            reversed_assets.append(f"{_short(asset)} {sum(pairs)}/{len(pairs)}")
    if reversed_assets:
        lines.append((2, "The first 4 hours ran opposite to the 24h move: " + ", ".join(reversed_assets) + "."))

    for asset in CALL_ASSETS:
        run = []
        for r, _ in reversed(graded):
            way = (r.get("bias") or {}).get(asset)
            if way is None:
                continue
            if run and way != run[0]:
                break
            run.append(way)
        if len(run) >= ANCHOR_RUN and run[0] != "flat":
            lines.append((2, f"Your last {len(run)} {_short(asset)} calls were all {run[0]} - read this one on its own terms."))

    four, day = rate.get("4h"), rate.get("24h")
    early_miss = bool(four and day and day[1] >= 8 and day[0] / day[1] - four[0] / four[1] >= 0.15)
    return lines, early_miss


def _memory(sections_a, families=(), headline=None, before=False):
    """`before` is the pre-release brief, which has its own headings rather than the bias format."""
    graded, bands = _graded_calls()
    record, early_miss = _record_lines(graded, bands)
    calls = _calls_lines(graded, families, headline)
    head = (0, "MEMORY - this bot's own logged records. Evidence, not rules; n = number of cases. "
               "Moves are daily closes unless a horizon is shown; % for prices, bp for the 10Y.")
    story, as_of = _story_lines()
    sections = [("THE STORY SO FAR:", story),
                ("HOW THIS HAS MOVED MARKETS BEFORE:", sections_a),
                ("YOUR PAST CALLS ON THIS, AND WHAT FOLLOWED (✓/✗ = right/wrong at 4h):", calls),
                ("YOUR TRACK RECORD:", record)]
    lines = [head]
    for title, body in sections:
        if body:
            lines += [(0, title)] + [(rank, text) for rank, text in body]

    # over budget: drop the least useful lines first (highest number), keeping the order of what remains.
    # The instruction is written afterwards, from what survived, so it never points at a dropped line.
    room = MEMORY_BUDGET - 560
    while sum(len(text) + 1 for _, text in lines) > room and any(rank for rank, _ in lines):
        worst = max(rank for rank, _ in lines)
        lines.pop(max(i for i, (rank, _) in enumerate(lines) if rank == worst))
    titles = {title for title, _ in sections}
    stories = {text for _, text in story} - {"Latest alerts, newest first:"}
    lines = [line for i, line in enumerate(lines)         # the stories' own heading goes if every story did
             if line[1] != "Latest alerts, newest first:" or (i + 1 < len(lines) and lines[i + 1][1] in stories)]
    lines = [line for i, line in enumerate(lines)          # a heading whose lines all went goes too
             if line[1] not in titles or (i + 1 < len(lines) and lines[i + 1][1] not in titles)]
    kept_calls = bool({text for _, text in calls} & {text for _, text in lines})
    kept_story = bool({text for _, text in story} & {text for _, text in lines})
    continuity = (f" THE STORY SO FAR is the picture as of {as_of}: say whether today confirms it or changes it, "
                  "and keep the parts it does not touch." if kept_story and as_of else "")

    if before:
        use = ("USE IT: frame EXPECTATIONS with THE STORY SO FAR; base HOT, IN LINE and COOL on the matching lines of "
               "HOW THIS HAS MOVED MARKETS, and HISTORY on that section as a whole. Where the data is thin, say so rather "
               "than guess.")
        if kept_calls:
            use += " If one of your past calls was wrong, name the trap under RISK."
        if early_miss:
            use += " The first hours have often reversed by the next day: say so under RISK if it applies."
        use += continuity
    else:
        use = ("USE IT: your bias is for the next few hours (graded at 1h and 4h); OUTLOOK is the 1-7 day lean."
               + continuity.replace(" say whether", " in STORY, say whether") +
               " Say in one clause whether the market reaction fits HOW THIS HAS MOVED MARKETS or breaks it.")
        if early_miss:
            use += (" Your calls have been right a day later more often than in the first hours: weigh the likely first "
                    "reaction in the bias, and put the trend in OUTLOOK.")
        if kept_calls:
            use += " If one of your past calls here was wrong, say in CHANGED what is different now - or make a different call."
    return "\n".join(text for _, text in lines) + "\n" + use + "\n"


def history_block(kind, key, n=5, surprise=None, vs_prev=None):
    """The memory block for one release or one headline. (n is kept for older callers; the budget decides now.)"""
    if kind == "scheduled":
        return _memory(_release_lines(key, surprise, vs_prev), families=[family(key)])
    return _memory(_headline_lines(key), headline=key)


def history_block_multi(items, per=3):
    """The memory block for several releases at the same time. items: [(title, surprise, vs_prev)]."""
    section = []
    for i, (title, sp, vp) in enumerate(items[:per]):
        # the lead release keeps its lines longest; the others give way to the bot's own calls first
        section += [(rank if i == 0 else max(rank, 2), text) for rank, text in _release_lines(title, sp, vp)]
    if len(items) > per:
        section.append((1, f"({len(items) - per} more releases at the same time not shown)"))
    before = all(sp is None and vp is None for _, sp, vp in items)
    return _memory(section, families=[family(title) for title, _, _ in items], before=before)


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
