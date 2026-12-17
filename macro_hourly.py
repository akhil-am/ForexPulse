"""
Hourly macro engine: NEWS_ANALYSIS_MODE=hourly (default "legacy" = the B49.2 pipeline, unchanged).

    Collect continuously. Analyse collectively. Reason once per hour.

Every monitor run (about every 10 minutes) collects the same RSS feeds and Google News queries as the legacy
pipeline, with NO AI: exact, URL and near-duplicate headlines are merged, related ones are grouped into stories,
and everything else is kept in a persistent buffer (macro_state.json). Once per completed UTC hour ONE Gemini call
reads the whole buffer together with the previous view, its memory of ongoing stories, the market evidence and the
economic calendar, and writes the macro view (daily_bias.json, the same file and fields the app, the Record tab and
the technical view already read). Headlines are marked processed only after a validated view has been written.

The one exception to the hour is a scheduled release (news_analysis.py logs it): the next run reassesses at once,
once per release group, together with whatever news is waiting. Breaking news, wars, sanctions, unscheduled central
bank news and price shocks all wait for the hour (up to about 70 minutes from collection, see the migration guide).

Not used in hourly mode: headline scoring, the standalone breaking analysis, AI story classification, the gold shadow,
the B48 baseline sample, breaking- and shock-triggered rebuilds, and shock analysis (shocks are still detected, without
AI, and go into the buffer as market evidence). The technical view (chart_read.py) is untouched and runs as before.

Exactly-once: the monitor workflow runs one job at a time (concurrency group "news-monitor"), so two runs never hold
the same slot at once. The state is saved by the job's commit at the end; if a run calls Gemini and then dies before
that commit, the next run repeats the call (at least once, never silently lost). guides/HOURLY_MACRO_MIGRATION.md.

Written by news_monitor.py only (one writer per state file): macro_state.json, and in hourly mode daily_bias.json,
daily_bias_log.json and news_log.json, which the legacy path writes from the same job.
"""
import hashlib
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import assets
import bot_memory as mem
import daily_bias
import gold_lens
from botlog import get_logger

log = get_logger("macro")

ENGINE = "hourly-1"
STATE = Path("macro_state.json")
IST = timezone(timedelta(hours=5, minutes=30))
NY = ZoneInfo("America/New_York")


def _mode():
    raw = (os.environ.get("NEWS_ANALYSIS_MODE") or "legacy").strip().lower()
    if raw not in ("legacy", "hourly"):
        log.warning("NEWS_ANALYSIS_MODE=%r is not legacy or hourly: using legacy", raw[:20])
        return "legacy"
    return raw


MODE = _mode()


def _int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        log.warning("%s is not a number: using %s", name, default)
        return default


MAX_LINES = _int("MACRO_MAX_HEADLINES", 300)     # headlines one call reads; the rest wait for the next read (recorded)
DAY_CAP = _int("MACRO_DAY_CAP", 40)              # macro Gemini calls a day (IST), all triggers and retries together
QUIET = timedelta(minutes=_int("MACRO_QUIET_MINUTES", 55))   # a quiet hour (no news, no release) is read again only after this
RETRY_GAP = timedelta(minutes=_int("MACRO_RETRY_MINUTES", 20))
TRIES = 2                                        # attempts per hour slot or release group (the first and one retry)
RELEASE_LOOKBACK = timedelta(hours=3)            # a release logged longer ago than this no longer triggers a read
SEEN_HOURS = 36                                  # fingerprints and URLs remembered for cross-run dedup
KEEP_HOURS = 6                                   # processed headlines kept for near-duplicate checks and the app feed
KEEP_WEIGHED_HOURS = 24                          # ... and those the read weighed, for the app feed
SIMILAR_HOURS = 6
AGE_FIRST = timedelta(hours=3)                   # a headline waiting this long is read first, whatever its subject
MAX_AGE = timedelta(hours=6)                     # collection: older publications are not new news
NEAR_DUP = 0.85                                  # word overlap at or above which two headlines may be the same report
SAME_STORY = 0.34                                # word overlap that puts two headlines in one story group
MEMORY_STORIES = 12
MEMORY_FACTS = 4
RESOLVED_KEEP = timedelta(hours=24)
FAILURES_KEPT = 30
BATCHES_KEPT = 48

LABELS = ["Strongly bearish", "Bearish", "Slightly bearish", "Neutral", "Slightly bullish", "Bullish", "Strongly bullish"]
VIEW_KEYS = [(key, name) for key, _, name in mem.CARDS]          # [("GOLD", "Gold"), ("OIL", "Oil (WTI)"), ...]

# ---------------------------------------------------------------- state


def blank():
    return {"engine": ENGINE, "buffer": [], "seen": {}, "urls": {}, "n": 0, "clusters": 0, "batches": [],
            "slot": {"done": None, "tries": {}, "failed": []}, "releases": {}, "memory": {"stories": [], "n": 0},
            "failures": [], "calls": {}, "last_ok": None, "watermark": None, "counts": {}}


def load():
    try:
        stored = json.loads(STATE.read_text())
        if isinstance(stored, dict):
            base = blank()
            base.update(stored)
            return base
    except FileNotFoundError:
        pass
    except Exception as error:
        log.warning("macro_state.json unreadable (%s): starting a new one beside it", str(error)[:80])
        try:
            STATE.rename(STATE.with_suffix(".json.bad"))      # kept, never overwritten blindly
        except Exception:
            pass
    return blank()


def save(state, now):
    """Prune what is safe to prune (never a pending headline) and write the state."""
    seen_cut = _iso(now - timedelta(hours=SEEN_HOURS))
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= seen_cut}
    state["urls"] = {k: v for k, v in state["urls"].items() if v >= seen_cut}
    keep_cut = _iso(now - timedelta(hours=KEEP_HOURS))
    weighed_cut = _iso(now - timedelta(hours=KEEP_WEIGHED_HOURS))
    state["buffer"] = [i for i in state["buffer"] if i["status"] == "pending" or i["collected"] >= keep_cut
                       or (i.get("score") and i["collected"] >= weighed_cut)]
    state["batches"] = state["batches"][-BATCHES_KEPT:]
    state["failures"] = state["failures"][-FAILURES_KEPT:]
    rel_cut = _iso(now - timedelta(days=3))
    state["releases"] = {k: v for k, v in state["releases"].items() if v.get("t", "") >= rel_cut}
    day_cut = (now - timedelta(days=14)).astimezone(IST).strftime("%Y-%m-%d")
    state["calls"] = {d: n for d, n in state["calls"].items() if d >= day_cut}
    state["counts"] = {d: n for d, n in state["counts"].items() if d >= day_cut}
    tries = state["slot"].get("tries") or {}
    day_ago = _iso(now - timedelta(days=1))
    state["slot"]["tries"] = {k: v for k, v in tries.items() if (v.get("last") or "") >= day_ago}
    state["slot"]["failed"] = (state["slot"].get("failed") or [])[-24:]
    STATE.write_text(json.dumps(state, separators=(",", ":"), ensure_ascii=False))


def _iso(when):
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _when(text):
    return datetime.fromisoformat(text)


def _ist(text, fmt="%H:%M"):
    return _when(text).astimezone(IST).strftime(fmt)


def _day(now):
    return now.astimezone(IST).strftime("%Y-%m-%d")


def count(state, key, now, n=1):
    day = state["counts"].setdefault(_day(now), {})
    day[key] = day.get(key, 0) + n


# ---------------------------------------------------------------- normalising and deduplicating (no AI)
_SUFFIX = re.compile(r"\s+[-\u2013\u2014|]\s+[^-\u2013\u2014|]{2,60}$")
_STOP = set("a an the of to in on for at by with from and or as is are was were be been it its this that these those "
            "after over amid into than about says said say new more up down out off he she they his her their we our "
            "you your will would could may might can has have had not no but if so us".split())
_NEG = re.compile(r"\b(not|no|denies|denied|deny|rejects?|rejected|refuses?|refused|without|never|false|fake|"
                  r"debunk\w*)\b", re.I)
# a difference in any of these word families means the two headlines carry different information: never merged
MARKERS = {
    "escalation": r"\b(strikes?|struck|attacks?|attacked|launch\w*|fires?|fired|bomb\w*|invad\w*|seiz\w*|captur\w*|"
                  r"escalat\w*|clos(e|es|ed|ure|ing)|block\w*|kill\w*|dead|deaths?|casualt\w*|explo\w*|retaliat\w*)\b",
    "de-escalation": r"\b(ceasefire|truce|talks?|negotiat\w*|deal|agreement|accord|peace|reopen\w*|resum\w*|"
                     r"de-?escalat\w*|withdraw\w*|pause\w*|lift\w*|eas(e|es|ed|ing))\b",
    "official": r"\b(confirm\w*|officially|official|announc\w*|statement|deni\w*|deny|rejects?|spokes\w*)\b",
    "policy": r"\b(hikes?|hiked|cuts?|holds?|held|raises?|raised|lowers?|lowered|decision|vote[sd]?|approv\w*|"
              r"sign(s|ed)?|order(s|ed)?|ban(s|ned)?|bill|law|rule)\b",
    "sanctions": r"\b(sanction\w*|tariffs?|duties|duty|embargo\w*|export controls?|blacklist\w*)\b",
    "supply": r"\b(halt\w*|outage\w*|disrupt\w*|shut\w*|stoppage|curtail\w*|output|production|exports?|imports?|"
              r"supply|supplies|shortage\w*|force majeure)\b",
    "revision": r"\b(revis\w*|upgrade\w*|downgrade\w*|beats?|miss(es|ed)?|surpris\w*|unexpected\w*)\b",
}
_MARKERS = {name: re.compile(pattern, re.I) for name, pattern in MARKERS.items()}
_NUM = re.compile(r"(?<![a-z])[$\u20ac\u00a3]?\d[\d,.]*\s?(%|bp|bps|percent|billion|million|trillion|bn|mn|k)?", re.I)
_WORD = re.compile(r"[a-z][a-z'\-]+")


def outlet(title, source):
    """The publisher: Google News names it only in the headline's suffix (" - Reuters")."""
    if source != "Google News":
        return source
    found = _SUFFIX.search(html.unescape(title or ""))
    return re.sub(r"^\s*[-\u2013\u2014|]\s*", "", found.group(0)).strip()[:40] if found else source


def clean(title):
    """The headline without the publisher's suffix, entities and extra spaces."""
    text = html.unescape(title or "").replace("\u2019", "'").replace("\u2018", "'")
    text = re.sub(r"\s+", " ", text).strip()
    stripped = _SUFFIX.sub("", text)
    return stripped if len(stripped) >= 12 else text


def fingerprint(title):
    """The legacy monitor's headline hash (news_monitor.norm + md5), first 16 characters (kept small in the repo)."""
    t = re.sub(r"\s+-\s+[^-]{2,40}$", "", title or "")
    return hashlib.md5(re.sub(r"[^a-z0-9 ]", "", t.lower()).strip().encode()).hexdigest()[:16]


def url_key(url):
    """A short key for a canonical URL ("" for none): Google News links are long."""
    url = canonical_url(url)
    return hashlib.md5(url.encode()).hexdigest()[:16] if url else ""


def canonical_url(url):
    """Lower-case host and path, without tracking parameters or fragments. Empty for no URL."""
    url = (url or "").strip()
    if not url:
        return ""
    url = url.split("#", 1)[0]
    base, _, query = url.partition("?")
    keep = [p for p in query.split("&") if p and not p.lower().startswith(("utm_", "oc=", "ref=", "cmp", "ncid"))]
    return (base.lower().rstrip("/") + ("?" + "&".join(sorted(keep)) if keep else ""))


def words(title):
    return {w for w in _WORD.findall(clean(title).lower()) if w not in _STOP and len(w) > 2}


def numbers(title):
    return {re.sub(r"[\s,]", "", m.group(0)).lower() for m in _NUM.finditer(clean(title))}


def entities(title):
    """Capitalised words after the first: places, people, organisations (approximate)."""
    found = re.findall(r"\b([A-Z][a-zA-Z]{2,}|[A-Z]{2,})\b", clean(title))
    return {w.lower() for w in found[1:]} - _STOP


def markers(title):
    text = clean(title)
    out = {name for name, pattern in _MARKERS.items() if pattern.search(text)}
    if _NEG.search(text):
        out.add("negation")
    return out


def overlap(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def material_difference(a, b):
    """Why two headlines must not be merged, or None. "If unsure, keep both": any difference in figures, the
    escalation, de-escalation, confirmation, policy, sanction, supply or revision words, negation, or the places
    and names counts."""
    if numbers(a) != numbers(b):
        return "different figures"
    ma, mb = markers(a), markers(b)
    if ma != mb:
        return "different " + ", ".join(sorted(ma ^ mb))
    if entities(a) != entities(b):
        return "different places or names"
    return None


def protected(title):
    """The protected subject of a headline (gold_lens categories), or None. Protection means it is kept, never an
    immediate call."""
    return gold_lens.protected_hit(clean(title))


# ---------------------------------------------------------------- collection
def collect(state, raw, now):
    """
    Add this run's headlines to the buffer, without AI. raw: [{source, title, link, pub (datetime)}].
    Returns the counts for the log. Nothing already pending is ever removed here.
    """
    stats = {"fetched": len(raw), "old": 0, "exact": 0, "url": 0, "near": 0, "kept": 0, "protected": 0}
    cutoff = now - MAX_AGE
    recent = [(words(i["title"]), i) for i in state["buffer"] if i["collected"] >= _iso(now - timedelta(hours=SIMILAR_HOURS))]
    ordered = sorted(raw, key=lambda r: r.get("pub") or now)
    for item in ordered:
        title = clean(item.get("title"))
        pub = item.get("pub") or now
        if not title:
            continue
        if pub < cutoff:
            stats["old"] += 1
            continue
        fp = fingerprint(item.get("title"))
        url = url_key(item.get("link"))
        if fp in state["seen"]:
            stats["exact"] += 1
            _also(state, fp, item, recent)
            continue
        if url and url in state["urls"]:
            stats["url"] += 1
            continue
        mine = words(title)
        twin, cluster = None, None
        best = 0.0
        for theirs, other in reversed(recent):
            score = overlap(mine, theirs)
            if score >= NEAR_DUP and not material_difference(title, other["title"]):
                twin = other
                break
            if score >= SAME_STORY and len(mine & theirs) >= 3 and score > best:
                best, cluster = score, other["cluster"]
        state["seen"][fp] = _iso(now)
        if url:
            state["urls"][url] = _iso(now)
        if twin is not None:
            stats["near"] += 1
            twin["dups"] = twin.get("dups", 0) + 1
            src = outlet(item.get("title"), item.get("source"))
            if src and src not in twin.setdefault("srcs", []):
                twin["srcs"] = (twin["srcs"] + [src])[:6]
            continue
        if cluster is None:
            state["clusters"] += 1
            cluster = f"C{state['clusters']}"
        state["n"] += 1
        entry = {"id": f"N{state['n']}", "title": title, "source": outlet(item.get("title"), item.get("source")), "url": item.get("link") or "",
                 "pub": _iso(pub), "collected": _iso(now), "fp": fp, "cluster": cluster, "status": "pending",
                 "batch": None, "dups": 0, "srcs": [], "protect": protected(title), "carried": 0}
        if entry["protect"]:
            stats["protected"] += 1
        state["buffer"].append(entry)
        recent.append((mine, entry))
        stats["kept"] += 1
    for key in ("kept", "near", "exact", "url"):
        if stats[key]:
            count(state, "collect." + key, now, stats[key])
    return stats


def _also(state, fp, item, recent):
    """The same headline again (another feed or query): note the extra outlet on the kept copy."""
    src = outlet(item.get("title"), item.get("source"))
    for _, other in recent:
        if other.get("fp") == fp:
            if src and src != other.get("source") and src not in other.setdefault("srcs", []):
                other["srcs"] = (other["srcs"] + [src])[:6]
            return


def add_evidence(state, title, now, source="price"):
    """A deterministic market fact (a price shock) for the next read. Kept like a headline, never a call."""
    return collect(state, [{"source": source, "title": title, "link": "", "pub": now}], now)


# ---------------------------------------------------------------- scheduling
def _slot(when):
    """The UTC hour a time falls in, as an id: 2026-12-17T14."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _slot_start(slot_id):
    return datetime.strptime(slot_id, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)


def market_open(now):
    """COMEX gold's hours: Sunday 18:00 to Friday 17:00 New York time, with the daily 17:00-18:00 break."""
    ny = now.astimezone(NY)
    wd, hour = ny.weekday(), ny.hour
    if wd == 5 or (wd == 4 and hour >= 17) or (wd == 6 and hour < 18):
        return False
    return hour != 17


def new_releases(state, records, now):
    """Scheduled release records logged in the last RELEASE_LOOKBACK that no read has taken in yet, by group."""
    since = _iso(now - RELEASE_LOOKBACK)
    groups = {}
    for record in records:
        if record.get("kind") != "scheduled" or record.get("backfill") or record.get("t", "") < since:
            continue
        key = str(record.get("group") or record["id"])
        done = state["releases"].get(key) or {}
        if record["id"] in (done.get("ids") or []) or done.get("status") == "failed":
            continue
        groups.setdefault(key, []).append(record)
    return groups


def due(state, records, now):
    """
    (trigger, reasons, releases). trigger: "release", "hourly", "release+hourly" or None.
    The hour slot due is the last completed UTC hour; a run late by several hours reads them all in ONE call.
    """
    reasons = []
    releases = new_releases(state, records, now)
    done = state["slot"].get("done")
    slot = _slot(now - timedelta(hours=1))
    if done is None:
        # the first run in hourly mode: nothing has been collected yet, so the first read is after this hour. The
        # view in force (legacy) stays until then; a release still reads at once
        state["slot"]["done"] = done = slot
        reasons.append("first run in hourly mode: collecting; the first read follows the hour")
    hour_due = done < slot
    if hour_due and done is not None:
        missed = int((_slot_start(slot) - _slot_start(done)).total_seconds() // 3600)
        if missed > 1:
            reasons.append(f"{missed} hour slots in one read (late run)")
    tries = (state["slot"].get("tries") or {}).get(slot) or {}
    if hour_due and tries.get("n", 0) >= TRIES:
        reasons.append(f"slot {slot} failed {tries['n']} times: its headlines wait for the next hour")
        state["slot"].setdefault("failed", []).append(slot)
        state["slot"]["done"] = slot
        hour_due = False
    if hour_due and tries.get("last") and now - _when(tries["last"]) < RETRY_GAP:
        reasons.append("waiting before the retry")
        hour_due = False
    if releases:
        reasons.append("release: " + "; ".join(sorted({r["title"][:40] for rs in releases.values() for r in rs})))
    pending = [i for i in state["buffer"] if i["status"] == "pending" and i["collected"] < _iso(_slot_start(_slot(now)))]
    if hour_due and not releases and not pending:
        last = state.get("last_ok")
        if last and now - _when(last) < QUIET:
            state["slot"]["done"] = slot
            state["slot"].setdefault("reused", []).append(slot)
            state["slot"]["reused"] = state["slot"]["reused"][-24:]
            reasons.append(f"quiet hour: the read of {_ist(last)} IST stands (no new headline or release)")
            hour_due = False
        elif not market_open(now):
            state["slot"]["done"] = slot
            reasons.append("quiet hour with the market shut: no read")
            hour_due = False
        else:
            reasons.append("quiet hour: markets re-read without news")
    calls_today = state["calls"].get(_day(now), 0)
    if (hour_due or releases) and calls_today >= DAY_CAP:
        reasons.append(f"daily cap of {DAY_CAP} macro calls reached: nothing read until tomorrow (IST)")
        count(state, "cap.blocked", now)
        return None, reasons, {}
    if releases and hour_due:
        return "release+hourly", reasons, releases
    if releases:
        return "release", reasons, releases
    if hour_due:
        return "hourly", reasons, {}
    return None, reasons, {}


# ---------------------------------------------------------------- the batch
def batch_items(state, now, trigger):
    """
    (taken, held): the headlines this read covers, and those that wait for the next one (over capacity).
    An hourly read takes what was collected before the current hour began; a release read takes everything
    waiting. Order: anything waiting AGE_FIRST or longer, then protected subjects, then the rest, oldest first.
    """
    release = trigger.startswith("release")
    end = _iso(now) if release else _iso(_slot_start(_slot(now)))
    waiting = [i for i in state["buffer"] if i["status"] == "pending" and (i["collected"] <= end if release else i["collected"] < end)]
    old = _iso(now - AGE_FIRST)
    waiting.sort(key=lambda i: (0 if i["collected"] < old else 1 if i.get("protect") else 2, i["collected"], i["id"]))
    return waiting[:MAX_LINES], waiting[MAX_LINES:], end


def _headline_lines(taken, now=None):
    """The batch grouped by story group, oldest group first; one line per headline, IST times (with the date only
    when it is not today's)."""
    today = (now or datetime.now(timezone.utc)).astimezone(IST).date()
    groups = {}
    for item in sorted(taken, key=lambda i: (i["pub"], i["id"])):
        groups.setdefault(item["cluster"], []).append(item)
    lines = []
    for cluster, items in groups.items():
        lines.append(f"{cluster} ({len(items)} headline{'s' if len(items) > 1 else ''}):")
        for item in items:
            extra = []
            if item.get("dups"):
                outlets = ", ".join(item.get("srcs") or [])
                extra.append(f"also {item['dups']}x elsewhere" + (f": {outlets}" if outlets else ""))
            if item.get("protect"):
                extra.append(item["protect"])
            if item.get("carried"):
                extra.append(f"held over {item['carried']}x")
            note = f" [{'; '.join(extra)}]" if extra else ""
            when = _when(item["pub"]).astimezone(IST)
            stamp = when.strftime("%H:%M" if when.date() == today else "%d %b %H:%M")
            lines.append(f"  {stamp} {item.get('source') or '?'}: {item['title'][:200]}{note}")
    return lines, list(groups)


# ---------------------------------------------------------------- the prompt
QUESTIONS = """ANSWER THESE TEN QUESTIONS IN YOUR REASONING, IN ORDER (the answers shape the JSON; do not write them out):
1. What is genuinely NEW since your previous read - a new fact, figure, decision or escalation - and what only
   repeats or re-words what your ongoing stories already hold?
2. Which new items are confirmed by an official source, which are unverified, and which contradict each other?
3. Did prices confirm it? Over THIS window, how did gold, the dollar, the 10-year yield and oil move, and does the
   move fit the news, the releases, or neither?
4. Which force is in charge of gold now (rates and the dollar, real yields, safe-haven demand, oil and inflation,
   risk appetite, central-bank buying) and what pulls against it?
5. Did a release change the path of rates or the dollar (actual against forecast and previous)?
6. Is this new, or a continuation the trend already prices? Only a genuinely new step moves the view.
7. Did anything confirm or break the invalidation conditions of your previous view?
8. Which stories are still unresolved, and what would resolve them?
9. What is scheduled ahead that could reverse the view, and how soon?
10. Is the evidence strong enough for the strength and confidence you give - or is Neutral, or a smaller change,
    the honest answer?"""

RULES = """RULES:
- Weigh importance, never the number of headlines. Twenty headlines on one story are one story; "also Nx elsewhere"
  means more outlets carried it, not that more happened.
- Prices outrank narratives. If gold did not move, or moved the other way, a story is not driving it.
- Change the view only for new information. Do not force a direction: Neutral is a valid answer, and an unchanged
  view is a valid answer.
- Use only what is given here. Invent no facts, figures or events. Say when news is unverified. Data marked
  unavailable or delayed is not evidence.
- A headline that does not touch these markets says nothing about them: leave it out of "relevant".
- Facts are what was reported; your reading of them is interpretation. Keep them apart in the stories."""


def _previous_block(stored, now):
    if not stored or not stored.get("bias"):
        return "YOUR PREVIOUS VIEW: none in force - this is the first read."
    built = stored.get("built") or ""
    age = int((now - _when(built)).total_seconds() // 60) if built else None
    lines = [f"YOUR PREVIOUS VIEW (made {_ist(built)} IST, {age} min ago, "
             f"{'hourly' if stored.get('mode') == 'hourly' else 'legacy'} read):"]
    for key, name in VIEW_KEYS:
        way = (stored.get("bias") or {}).get(name)
        strength = (stored.get("strength") or {}).get(name) or "normal"
        why = (stored.get("views") or {}).get(name) or ""
        word = {"up": "bullish", "down": "bearish", "flat": "neutral"}.get(way, way)
        force = daily_bias.FORCE.get(strength, "") if way in ("up", "down") else ""
        lines.append(f"  {key}: {force}{word}" + (f" - {why}" if why else ""))
    for label, key in (("THEME", "theme"), ("CONFIDENCE", "confidence"), ("DRIVERS", "drivers"),
                       ("INVALIDATION", "invalidation")):
        if stored.get(key):
            lines.append(f"  {label}: {stored[key]}")
    watch = daily_bias.line(stored.get("text"), "WATCH")
    if watch:
        lines.append(f"  WATCH: {watch}")
    return "\n".join(lines)


def _memory_block(memory):
    stories = memory.get("stories") or []
    if not stories:
        return "ONGOING STORIES (your memory): none yet."
    out = ["ONGOING STORIES (your memory; FACTS = what was reported, READ = your earlier interpretation):"]
    for story in stories:
        facts = " | ".join(f"{_ist(f['t'], '%d %b %H:%M')} {f['fact']}" for f in story.get("facts") or [])
        out.append(f"  {story['id']} {story['title']} [{story['status']}, since {_ist(story['first'], '%d %b %H:%M')} IST]"
                   f"\n     FACTS: {facts or 'none recorded'}\n     READ: {story.get('read') or 'none'}")
    return "\n".join(out)


def _market_block(snapshot, window_start):
    lines = [f"MARKET EVIDENCE - one window from {_ist(_iso(window_start))} IST to now, not per headline:"]
    for name in list(daily_bias.GRADED) + ["US10Y"]:
        d = (snapshot or {}).get(name)
        label = daily_bias.SHORT.get(name, name)
        if not isinstance(d, dict) or "error" in d or d.get("now") is None:
            lines.append(f"  {label}: unavailable")
            continue
        unit = d.get("unit", "%")
        if d.get("backup"):
            lines.append(f"  {label}: {d['now']} (backup quote, may be delayed; no change data)")
            continue
        window, day = d.get("since_event_pct"), d.get("chg_24h_pct")
        moved = "n/a" if window is None else f"{window:+}{unit}"
        lines.append(f"  {label}: {d['now']}, this window {moved}" + ("" if day is None else f", 24h {day:+}{unit}"))
    return "\n".join(lines)


def _release_lines(records, now, hours=daily_bias.DAY_HOURS):
    """Every release logged in the window, with or without an AI call (a release without one still has figures)."""
    since = _iso(now - timedelta(hours=hours))
    out = []
    for record in sorted((r for r in records if r.get("kind") == "scheduled" and not r.get("backfill")
                          and r.get("t", "") >= since), key=lambda r: r["t"]):
        figures = ""
        if record.get("actual") is not None:
            figures = (f": actual {record['actual']} vs forecast {record.get('forecast') or 'n/a'}, "
                       f"previous {record.get('previous') or 'n/a'}")
            if record.get("surprise"):
                figures += f" ({record['surprise']})"
        call = daily_bias._calls(record) if record.get("bias") else ""
        out.append(f"{_ist(record['t'], '%d %b %H:%M')} IST {record['title']}{figures}"
                   f" - the bot's call: {call or 'none (no AI view on this release)'}")
    return out


def prompt(trigger, taken, held, stored, memory, snapshot, window_start, records, releases, now,
           setting=(), trend_lines=(), coming=None, feedback=""):
    lines, clusters = _headline_lines(taken, now)
    news = "\n".join(lines) if lines else "none - a quiet hour: read the markets, do not invent news"
    fresh = [r for rs in releases.values() for r in rs]
    release_now = "\n".join(f"  {_ist(r['t'])} IST {r['title']}" + (
        f": actual {r['actual']} vs forecast {r.get('forecast') or 'n/a'}, previous {r.get('previous') or 'n/a'}"
        if r.get("actual") is not None else ": no figure logged") for r in fresh)
    earlier = [line for _, line in daily_bias.stories(daily_bias.window(records, now), dated=True)][:8]
    what = {"hourly": "the hourly read", "release": "a release reassessment",
            "release+hourly": "a release reassessment, also the hourly read"}[trigger]
    return f"""You are the desk's senior cross-asset macro strategist. The desk trades gold only; you also read WTI oil and
the US dollar index because they drive gold. This is {what} at {now.astimezone(IST):%d %b %H:%M} IST. News is
collected all the time without analysis and given to you once an hour, grouped into stories; scheduled releases
are the only thing read at once. Update the macro view from everything below.

{_previous_block(stored, now)}

{_memory_block(memory)}

{"RELEASES JUST OUT - reassess these first:" + chr(10) + release_now + chr(10) if fresh else ""}
NEW HEADLINES since your last read ({len(taken)} headlines in {len(clusters)} story groups; times IST, outlet; tags in
brackets: other outlets that carried the same report, the protected subject, how often it was held over).
{f"{len(held)} more headlines are held for the next read (capacity) - do not assume they say nothing." if held else ""}
{news}

{_market_block(snapshot, window_start)}

THE TREND (daily closes; the latest day is still trading):
{chr(10).join(trend_lines) or "unavailable"}

RELEASES, LAST {daily_bias.DAY_HOURS} HOURS:
{chr(10).join(_release_lines(records, now)) or "none"}

THE BACKDROP (last {daily_bias.BACKDROP_DAYS} days of releases, then the stored week and month reviews):
{chr(10).join(setting) or "none logged"}

STILL TO COME, NEXT 24 HOURS (high impact):
{chr(10).join(coming) if coming else "none scheduled" if coming is not None else "calendar unavailable - do not say there are no releases"}
{("EARLIER ANALYSED ALERTS still in today's window (made before hourly reads began):" + chr(10) + chr(10).join(earlier) + chr(10)) if earlier else ""}{feedback}
{gold_lens.lens("day") + chr(10) if gold_lens.LENS else ""}{QUESTIONS}

{RULES}

ANSWER as JSON in the given schema:
- theme: the main driver now, 8 words at most, as a headline.
- {", ".join(k.lower() for k, _ in VIEW_KEYS)}: label (one of the seven) and why (one sentence, 20 words at most).
- story: 2 short sentences - what the market is really about now, and why it matters for these markets.
- drivers: for gold, the dominant force and its evidence; against: what pulls the other way, or "none clear".
- outlook: how the rest of the day leans, naming the release still to come that matters most, if any.
- changed: one short sentence against your previous view, or "First read".
- confidence: Low, Medium or High; confidence_why: 10 words at most.
- watch: the one development that would flip the view. invalidation: the price or event that proves it wrong.
- check: one sentence with numbers - do prices confirm or contradict the news?
- stories: the ongoing stories after this read, at most {MEMORY_STORIES}. Keep an existing id (M..) for a story
  you continue; id "new" for a new one. new_fact: what THIS batch added (empty if nothing new); read: your current
  interpretation in 20 words; status open or resolved; groups: the story groups (C..) of this batch it covers.
- relevant: the story groups of this batch that matter for these markets, with score 1-10 (how market-moving,
  10 = historic) and a note of 12 words at most. Leave the rest out."""


def schema():
    view = {"type": "OBJECT", "properties": {"label": {"type": "STRING", "enum": LABELS}, "why": {"type": "STRING"}},
            "required": ["label", "why"]}
    props = {"theme": {"type": "STRING"}}
    for key, _ in VIEW_KEYS:
        props[key.lower()] = view
    props.update({
        "story": {"type": "STRING"}, "drivers": {"type": "STRING"}, "outlook": {"type": "STRING"},
        "changed": {"type": "STRING"}, "confidence": {"type": "STRING", "enum": ["Low", "Medium", "High"]},
        "confidence_why": {"type": "STRING"}, "watch": {"type": "STRING"}, "invalidation": {"type": "STRING"},
        "check": {"type": "STRING"},
        "stories": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "id": {"type": "STRING"}, "title": {"type": "STRING"}, "status": {"type": "STRING", "enum": ["open", "resolved"]},
            "new_fact": {"type": "STRING"}, "read": {"type": "STRING"}, "groups": {"type": "ARRAY", "items": {"type": "STRING"}}},
            "required": ["id", "title", "status", "new_fact", "read"]}},
        "relevant": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "c": {"type": "STRING"}, "score": {"type": "INTEGER"}, "note": {"type": "STRING"}}, "required": ["c", "score"]}},
    })
    required = ["theme"] + [k.lower() for k, _ in VIEW_KEYS] + ["story", "drivers", "outlook", "changed", "confidence",
                                                                 "watch", "invalidation", "check", "stories", "relevant"]
    return {"type": "OBJECT", "properties": props, "required": required}


# ---------------------------------------------------------------- reading the answer
def parse(text):
    """The answer as a dict, or raise ValueError with what is wrong. Never repaired by another call."""
    try:
        answer = json.loads(text or "")
    except (TypeError, ValueError):
        found = re.search(r"\{.*\}", text or "", re.S)
        if not found:
            raise ValueError("not JSON")
        try:
            answer = json.loads(found.group(0))
        except ValueError:
            raise ValueError("not JSON")
    if not isinstance(answer, dict):
        raise ValueError("not a JSON object")
    problems = []
    for key, _ in VIEW_KEYS:
        view = answer.get(key.lower())
        if not isinstance(view, dict) or view.get("label") not in LABELS:
            problems.append(f"{key} label")
    for key in ("theme", "story"):
        if not str(answer.get(key) or "").strip():
            problems.append(key)
    if answer.get("confidence") not in ("Low", "Medium", "High"):
        problems.append("confidence")
    if problems:
        raise ValueError("missing or invalid: " + ", ".join(problems))
    return answer


def _one_line(value, limit=400):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def render(answer):
    """The answer in the day view's text format, so the existing parsers, cards and app read it unchanged."""
    lines = [f"THEME: {_one_line(answer.get('theme'), 120)}"]
    for key, _ in VIEW_KEYS:
        view = answer[key.lower()]
        lines.append(f"{key}: {view['label']} bias - {_one_line(view.get('why'), 220)}")
    lines.append(f"STORY: {_one_line(answer.get('story'))}")
    if gold_lens.LENS:
        lines.append(f"DRIVERS: {_one_line(answer.get('drivers'))}")
    lines.append(f"OUTLOOK: {_one_line(answer.get('outlook'))}")
    lines.append(f"CHANGED: {_one_line(answer.get('changed'), 240) or 'First read'}")
    lines.append(f"CONFIDENCE: {answer['confidence']} - {_one_line(answer.get('confidence_why'), 120)}")
    lines.append(f"WATCH: {_one_line(answer.get('watch'), 240)}")
    lines.append(f"CHECK: {_one_line(answer.get('check'), 300)}")
    return "\n".join(lines)


def merge_memory(memory, answer, taken, now):
    """Rolling, bounded story memory: facts kept apart from interpretation, at most MEMORY_STORIES stories."""
    stories = {s["id"]: s for s in memory.get("stories") or []}
    batch_groups = {i["cluster"] for i in taken}
    seen_ids = set()
    for given in answer.get("stories") or []:
        if not isinstance(given, dict) or not str(given.get("title") or "").strip():
            continue
        sid = str(given.get("id") or "new").strip()
        story = stories.get(sid)
        if story is None:
            memory["n"] = memory.get("n", 0) + 1
            sid = f"M{memory['n']}"
            story = {"id": sid, "title": "", "first": _iso(now), "facts": []}
            stories[sid] = story
        seen_ids.add(sid)
        story["title"] = _one_line(given.get("title"), 80)
        story["status"] = "resolved" if given.get("status") == "resolved" else "open"
        story["read"] = _one_line(given.get("read"), 200)
        story["last"] = _iso(now)
        fact = _one_line(given.get("new_fact"), 200)
        if fact:
            story["facts"] = (story.get("facts") or [])[-(MEMORY_FACTS - 1):] + [{"t": _iso(now), "fact": fact}]
        groups = [g for g in (given.get("groups") or []) if g in batch_groups]
        if groups:
            story["groups"] = sorted(set(story.get("groups") or []) | set(groups))[-20:]
    cut = _iso(now - RESOLVED_KEEP)
    kept = [s for s in stories.values() if not (s.get("status") == "resolved" and s.get("last", "") < cut)]
    kept.sort(key=lambda s: (s.get("status") == "open", s.get("last", "")), reverse=True)
    memory["stories"] = kept[:MEMORY_STORIES]
    return memory


# ---------------------------------------------------------------- one read
def _hourly_call(ask, text):
    return ask(text, schema=schema())


def _release_call(ask, text):
    return ask(text, schema=schema())


def _retry_call(ask, text):
    return ask(text, schema=schema())


def step(state, records, ask, snapshot_fn, now=None, trend_fn=None, coming_fn=None, feedback_fn=None, setting_fn=None):
    """
    Read the buffer when a read is due. Returns a report dict (what was decided and why). Never raises.
    On any failure the previous view stays, the headlines stay pending, and the failure is recorded.
    """
    now = now or datetime.now(timezone.utc)
    report = {"read": False, "trigger": None, "reasons": []}
    try:
        trigger, reasons, releases = due(state, records, now)
        report.update(trigger=trigger, reasons=reasons)
        if not trigger:
            return report
        slot = _slot(now - timedelta(hours=1))
        taken, held, end = batch_items(state, now, trigger)
        stored = daily_bias.load()
        last = state.get("last_ok") or (stored or {}).get("built")
        window_start = _when(last) if last else now - timedelta(hours=1)
        window_start = max(window_start, now - timedelta(hours=6))
        try:
            snapshot = snapshot_fn(window_start)
        except Exception as error:
            log.warning("no prices for the macro read: %s", str(error)[:80])
            snapshot = {}
        try:
            bands = mem.flat_bands(mem._load(mem.OUTCOMES, {})).get(daily_bias.REVIEW_HORIZON) or {}
        except Exception:
            bands = {}
        text = prompt(trigger, taken, held, stored, state["memory"], snapshot, window_start, records, releases, now,
                      (setting_fn or daily_bias.backdrop)(records, now), (trend_fn or daily_bias.trend)(),
                      (coming_fn or daily_bias.still_to_come)(now), (feedback_fn or daily_bias.review)(now, bands))
        batch_id = f"B{now.astimezone(timezone.utc):%Y%m%dT%H%M}"
        key = slot if trigger != "release" else "release:" + ",".join(sorted(releases))
        tries = state["slot"].setdefault("tries", {}).setdefault(key, {"n": 0})
        retry = tries["n"] > 0
        tries["n"] += 1
        tries["last"] = _iso(now)
        state["calls"][_day(now)] = state["calls"].get(_day(now), 0) + 1
        count(state, f"call.{trigger}" + (".retry" if retry else ""), now)
        call = _retry_call if retry else _release_call if trigger.startswith("release") else _hourly_call
        try:
            answer = parse(call(ask, text))
        except Exception as error:
            return _failed(state, report, trigger, key, releases, taken, now, error)
        rendered = render(answer)
        bias = mem.parse_bias(rendered)
        if len(bias) < len(daily_bias.GRADED) or mem.unreadable(rendered):
            return _failed(state, report, trigger, key, releases, taken, now, ValueError("rendered view unreadable"))
        merge_memory(state["memory"], answer, taken, now)
        relevant = _relevant(answer, taken)
        payload = _payload(rendered, answer, bias, trigger, batch_id, taken, held, window_start, end, releases,
                           records, now)
        daily_bias.STORE.write_text(json.dumps(payload, indent=1))
        daily_bias._log_view(payload, snapshot)
        # only now, with the view written, are the headlines marked as read
        for item in taken:
            item.update(status="processed", batch=batch_id)
            score = relevant.get(item["cluster"])
            if score:
                item["score"], item["note"] = score
        for item in held:
            item["carried"] = item.get("carried", 0) + 1
        if held:
            count(state, "overflow.held", now, len(held))
        _log_news(taken, relevant)
        for key_, recs in releases.items():
            state["releases"][key_] = {"t": _iso(now), "batch": batch_id, "status": "read",
                                       "ids": sorted({r["id"] for r in recs} | set((state["releases"].get(key_) or {}).get("ids") or []))}
        if trigger != "release":
            state["slot"]["done"] = slot
        state["slot"]["tries"].pop(key, None)
        state["last_ok"] = payload["built"]
        state["watermark"] = end
        state["batches"].append({"id": batch_id, "t": payload["built"], "trigger": trigger, "slot": slot,
                                 "window": [_iso(window_start), end], "news": len(taken), "groups": len({i["cluster"] for i in taken}),
                                 "held": len(held), "releases": sorted(releases), "relevant": len(relevant)})
        report.update(read=True, batch=batch_id, news=len(taken), held=len(held))
        log.info("macro read %s (%s): %d headlines in %d groups, %d held; %s", batch_id, trigger, len(taken),
                 len({i["cluster"] for i in taken}), len(held),
                 ", ".join(f"{daily_bias.SHORT[a]} {w}" for a, w in bias.items()))
        return report
    except Exception as error:
        log.warning("macro read skipped: %s", str(error)[:200])
        report["reasons"].append("error: " + str(error)[:120])
        return report


def _failed(state, report, trigger, key, releases, taken, now, error):
    """Keep the previous view and every headline; record the failure. The next try waits RETRY_GAP."""
    reason = str(error)[:200]
    log.warning("macro read failed (%s): %s - the previous view stays, %d headlines carried", trigger, reason, len(taken))
    state["failures"].append({"t": _iso(now), "trigger": trigger, "key": key, "error": reason, "news": len(taken)})
    count(state, "call.failed", now)
    tries = state["slot"]["tries"].get(key) or {}
    if trigger == "release" and tries.get("n", 0) >= TRIES:
        for group in releases:
            state["releases"][group] = {"t": _iso(now), "status": "failed", "ids": [r["id"] for r in releases[group]]}
    report["reasons"].append("failed: " + reason)
    return report


def _relevant(answer, taken):
    """{cluster: (score, note)} for the groups the read judged relevant, only groups of this batch."""
    groups = {i["cluster"] for i in taken}
    out = {}
    for entry in answer.get("relevant") or []:
        if not isinstance(entry, dict) or entry.get("c") not in groups:
            continue
        try:
            score = max(1, min(10, int(entry.get("score"))))
        except (TypeError, ValueError):
            continue
        out[entry["c"]] = (score, _one_line(entry.get("note"), 100) or None)
    return out


def _log_news(taken, relevant):
    """The groups the read weighed at 5+ go to news_log.json, which the release analyses read as 'also in the news'."""
    entries = []
    for cluster, (score, note) in relevant.items():
        if score < 5:
            continue
        members = sorted((i for i in taken if i["cluster"] == cluster), key=lambda i: i["pub"])
        if members:
            head = members[-1]
            entries.append({"t": head["pub"], "title": head["title"], "source": head.get("source"), "score": score,
                            "topic": cluster, "note": (note or "") + " (hourly read)"})
    try:
        mem.log_news(entries)
    except Exception as error:
        log.warning("news log not updated: %s", str(error)[:100])


def _payload(rendered, answer, bias, trigger, batch_id, taken, held, window_start, end, releases, records, now):
    said = mem.parse_conclusion(rendered)
    window = daily_bias.window(records, now)
    built = _iso(now)
    return {
        "version": daily_bias.VERSION,
        "mode": "hourly",
        "engine": ENGINE,
        "built": built,
        "covers": end,
        "alerts": sum(r.get("kind") != "scheduled" for r in window),
        "releases": sum(1 for r in records if r.get("kind") == "scheduled" and not r.get("backfill")
                        and r.get("t", "") >= _iso(now - timedelta(hours=daily_bias.DAY_HOURS))),
        "theme": daily_bias.theme(rendered),
        "bias": bias,
        "strength": mem.parse_strength(rendered),
        "views": {asset: mem._split_label(said.get(key, ""))[1] for key, _, asset in mem.CARDS if key in said},
        "story": said.get("STORY"),
        "confidence": mem.confidence(rendered),
        "check": daily_bias.line(rendered, "CHECK"),
        "drivers": daily_bias.line(rendered, "DRIVERS") if gold_lens.LENS else None,
        "invalidation": _one_line(answer.get("invalidation"), 240) or None,
        "why": [trigger],
        "text": rendered,
        "batch": {"id": batch_id, "window": [_iso(window_start), end], "news": len(taken),
                  "stories": len({i["cluster"] for i in taken}), "held": len(held),
                  "releases": sorted(releases)},
        "trigger": trigger,
        "last_ok": built,
        "watermark": end,
        "release_exception": {"groups": sorted(releases)} if releases else None,
    }


# ---------------------------------------------------------------- the app
def feed(state, now=None, limit=12):
    """
    Headlines for the app's Today screen, newest first, each with its honest status: waiting for the next hourly
    read, read and weighed (with the read's own score for its story group), or read without weight. Never a bias.
    """
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(hours=24))
    nxt = _slot_start(_slot(now)) + timedelta(hours=1)
    out = []
    for item in sorted((i for i in state.get("buffer") or [] if i.get("pub", "") >= since),
                       key=lambda i: i["pub"], reverse=True):
        if item["status"] == "pending":
            note = f"waiting for the {nxt.astimezone(IST):%H:%M} read"
        elif item.get("score"):
            note = f"weighed in the {_ist(_batch_time(state, item['batch']))} read" + (f": {item['note']}" if item.get("note") else "")
        else:
            note = f"read at {_ist(_batch_time(state, item['batch']))}, no market weight"
        entry = {"t": item["pub"], "title": item["title"], "source": item.get("source"), "note": note,
                 "status": item["status"]}
        if item.get("score"):
            entry["score"] = item["score"]
        if item.get("dups"):
            entry["also"] = item["dups"]
        out.append(entry)
    weighed = [e for e in out if e.get("score")]
    rest = [e for e in out if not e.get("score")]
    return sorted((weighed + rest)[:limit], key=lambda e: e["t"], reverse=True)


def _batch_time(state, batch_id):
    for batch in reversed(state.get("batches") or []):
        if batch["id"] == batch_id:
            return batch["t"]
    return _iso(datetime.now(timezone.utc))


def status(state, now=None):
    """Freshness and health of the hourly engine, for the app and the health check."""
    now = now or datetime.now(timezone.utc)
    pending = [i for i in state.get("buffer") or [] if i["status"] == "pending"]
    last = state.get("last_ok")
    age = int((now - _when(last)).total_seconds() // 60) if last else None
    return {"mode": MODE, "engine": ENGINE, "last_ok": last, "age_min": age,
            "stale": age is None or age > 120, "pending": len(pending),
            "oldest_pending": min((i["collected"] for i in pending), default=None),
            "slot_done": (state.get("slot") or {}).get("done"),
            "last_failure": (state.get("failures") or [None])[-1],
            "calls_today": (state.get("calls") or {}).get(_day(now), 0)}
