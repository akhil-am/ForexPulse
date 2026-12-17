"""
B49.2 gold shadow: gold relevance judged APART from production, so it can never change a production decision.

Production scores headlines with the B48 prompt exactly (news_monitor.score) and acts on that alone. This module
only copies what production scored into a small buffer kept in news_seen.json, and about once an hour sends ONE
gold-only call (no any-market score is asked, so none can drift) on the buffered headlines:
  - every headline the B48 scorer listed (score 4+), with its B48 score as the "old" score;
  - every headline that names a gold driver (gold_lens.driver_hit), listed or not;
  - a reproducible sample of the rest: SAMPLE_METHOD below (the same headline always gets the same answer).
The verdicts go through gold_lens.decide() against the B48 score and are logged in gold_shadow.jsonl. Nothing here
writes to the scorer items, stories, watch list, rings or "seen" - it reads copies only.

Never blocks production: the call runs after everything else in the run, only with time to spare (TIME_NEEDED),
under its own daily budget (GOLD_SHADOW_BUDGET, apart from the production MONITOR_AI_BUDGET), and every failure is
caught. A failed batch stays in the buffer and is retried at the next due time; after MAX_TRIES it is dropped and
counted. The buffer is deduplicated by headline, capped at MAX_BUFFER and KEEP_MIN minutes.

Switch: GOLD_SCORING=off stops the shadow (buffering and the call). Production is the same either way.
"""
import hashlib
import json
import os
from datetime import datetime, timedelta

import gemini_client
import gold_lens
from botlog import get_logger

log = get_logger("gold_shadow")

BUDGET = int(os.environ.get("GOLD_SHADOW_BUDGET", "") or 30)     # shadow calls a day (UTC), apart from production
EVERY_MIN = 60              # one call an hour...
BATCH = 100                 # ...of at most this many headlines (sooner when the buffer holds a full batch)
KEEP_MIN = 360              # a headline older than this in the buffer is dropped unjudged (counted)
MAX_BUFFER = 300
MAX_TRIES = 3
TIME_NEEDED = 75            # seconds the run must still have, or the call waits for the next run
SAMPLE_MOD = 12
SAMPLE_METHOD = ("unlisted, non-driver headline kept when int(md5(headline hash)[:8], 16) % 12 == 0 "
                 "(about 1 in 12; deterministic: the same headline is always in or always out)")
LOW_SAMPLE = 60             # low-on-both verdicts on driver/sample headlines logged a day; the rest are counted


def enabled():
    return gold_lens.SCORING


def sampled(h):
    """Reproducible sample of unlisted headlines (SAMPLE_METHOD)."""
    return int(hashlib.md5(str(h).encode()).hexdigest()[:8], 16) % SAMPLE_MOD == 0


def _iso(moment):
    return moment.isoformat(timespec="minutes")


def enqueue(state, items, scored, now, count):
    """
    Copy this run's headlines into the buffer: those the B48 scorer listed (`scored`: {index: scorer item}), the
    gold-driver ones and the sample. Plain values only - nothing that production holds is kept or changed.
    Returns how many were added.
    """
    if not enabled() or not items:
        return 0
    buffer = state.setdefault("gold_buffer", [])
    have = {entry["h"] for entry in buffer}
    added = 0
    for n, item in enumerate(items):
        info = scored.get(n)
        h = item.get("h")
        if not h or h in have:
            continue
        why = "listed" if info is not None else "driver" if gold_lens.driver_hit(item["title"]) else \
            "sample" if sampled(h) else None
        if why is None:
            continue
        try:
            old = int(info.get("score") or 0) if info is not None else 0
        except (TypeError, ValueError):
            old = 0
        buffer.append({"h": h, "title": str(item["title"])[:200], "src": item.get("source"),
                       "pub": _iso(item["pub"]), "t": _iso(now), "old": old, "why": why,
                       "origin": item.get("_origin", "b48"),
                       "change": info.get("change") if info is not None else None,
                       "story": info.get("story") if info is not None else None,
                       "nf": info.get("new_fact") if info is not None else None, "tries": 0})
        have.add(h)
        added += 1
        count(state, f"shadow.queued_{why}")
    _trim(state, now, count)
    return added


def _trim(state, now, count):
    """Bounded retention: drop headlines older than KEEP_MIN, then the oldest beyond MAX_BUFFER (counted)."""
    buffer = state.get("gold_buffer") or []
    limit = _iso(now - timedelta(minutes=KEEP_MIN))
    kept = [entry for entry in buffer if entry["t"] >= limit]
    if len(kept) > MAX_BUFFER:
        kept = kept[-MAX_BUFFER:]
    if len(kept) < len(buffer):
        count(state, "shadow.dropped_old", len(buffer) - len(kept))
    state["gold_buffer"] = kept


def prompt(batch):
    """The gold-only prompt: no any-market score is asked, so it cannot drift one."""
    lines = "\n".join(f"{n}. [{entry.get('src') or ''}] {entry['title']}" for n, entry in enumerate(batch))
    return f"""You judge news headlines for a trader of GOLD only. For EACH headline, say how much it can matter for gold's
outlook over the next hours to days. A headline need not mention gold to matter: oil, rates, the dollar, bonds,
equities, credit, foreign central banks and geopolitics all reach gold through channels - and the same news can push
it both ways (an oil shock: inflation and higher real yields against haven demand and weaker growth). Judge which
channels are credible now; do not assume a fixed direction, and do not treat "the effects may cancel" as "irrelevant".
"g": "A" direct channel to gold, "B" indirect channel, "C" no credible material channel (routine company news, local
incidents without wider effect, recycled commentary), "U" unsure. When unsure, use "U", never "C".
"gs": 1-10, how much it can matter for gold (10 = a shock that moves gold at once; 7 = worth an analysis; 4 = minor;
1 = nothing) - including when the channels pull both ways (that is uncertain, not small).
"ch": up to 3 of {",".join(gold_lens.CHANNELS)} (ry = real yields, inf = inflation expectations, haven = safe-haven
demand, liq = liquidity, stress = financial stress, cb = central-bank gold/reserves, flows = ETF and positioning,
phys = physical supply and demand), space-separated.
"p": only when it is one of these: mon (central banks), macro (inflation, jobs, growth, fiscal), fx (bonds, yields,
currencies, sovereign debt), energy (oil and gas supply, routes, OPEC+), geo (wars, sanctions, tariffs, ceasefires),
fin (banking, credit, liquidity, market crashes), gold (central-bank buying, ETF flows, physical demand, gold import or
tax policy).
"x": only when "g" is "C": why it cannot matter for gold, at most 6 words.
Give "ch" and "p" only when "gs" is 5 or more (fewer words: output is the expensive part).

Headlines:
{lines}

Return ONLY a JSON array with ONE object for EVERY headline above, in order, e.g.
[{{"id":0,"g":"B","gs":8,"ch":"oil inf haven","p":"energy"}},{{"id":1,"g":"C","gs":1,"x":"local crime"}}]"""


def judge(batch):
    """{id: verdict item} from one gold-only call. Raises when the answer is unusable (the batch is retried)."""
    text = gemini_client.generate(prompt(batch), role="score", grounded=False, timeout=45)
    if "[" not in (text or ""):
        raise ValueError("no JSON array in the gold shadow answer")
    rows = json.loads(text[text.index("["): text.rindex("]") + 1])
    return {row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), int)
            and 0 <= row["id"] < len(batch)}


def run_if_due(state, now, count, time_left, threshold, at_once):
    """
    The hourly gold-only call, when due and affordable. Every failure is caught and counted; production has already
    finished its decisions for this run when this is called. Returns True when the saved state changed.
    """
    if not enabled():
        return False
    try:
        return _run(state, now, count, time_left, threshold, at_once)
    except Exception as error:                     # never let the shadow touch the run
        log.warning("gold shadow step failed: %s", str(error)[:160])
        try:
            count(state, "shadow.error")
        except Exception:
            pass
        return True


def _run(state, now, count, time_left, threshold, at_once):
    _trim(state, now, count)
    buffer = state.get("gold_buffer") or []
    meta = state.setdefault("gold_shadow", {"sample": SAMPLE_METHOD})
    meta["sample"] = SAMPLE_METHOD
    if not buffer:
        return False
    last = meta.get("last_t")
    due = len(buffer) >= BATCH or not last or now - datetime.fromisoformat(last) >= timedelta(minutes=EVERY_MIN)
    if not due:
        return False
    if time_left < TIME_NEEDED:
        count(state, "shadow.waited_for_time")
        return False
    day = now.date().isoformat()
    if meta.get("day") != day:
        meta["day"], meta["calls"] = day, 0
    meta["last_t"] = _iso(now)
    if meta["calls"] >= BUDGET:
        count(state, "shadow.budget_exhausted")
        log.info("gold shadow budget (%d calls a day) used up; headlines wait or age out", BUDGET)
        return True
    batch = buffer[:BATCH]
    meta["calls"] += 1
    count(state, "shadow.calls")
    try:
        verdicts = judge(batch)
    except Exception as error:
        count(state, "shadow.failed")
        log.warning("gold shadow call failed (%d headlines kept for a retry): %s", len(batch), str(error)[:120])
        for entry in batch:
            entry["tries"] = entry.get("tries", 0) + 1
        dropped = [entry for entry in batch if entry["tries"] >= MAX_TRIES]
        if dropped:
            count(state, "shadow.failed_dropped", len(dropped))
            state["gold_buffer"] = [entry for entry in buffer if entry not in dropped]
        return True
    state["gold_buffer"] = buffer[len(batch):]
    gold_lens.record(_decisions(state, batch, verdicts, now, count, threshold, at_once))
    log.info("gold shadow: %d headlines judged, %d left in the buffer", len(batch), len(state["gold_buffer"]))
    return True


def _decisions(state, batch, verdicts, now, count, threshold, at_once):
    """The shadow log entries: decide() on the B48 score, never applied."""
    entries = []
    days = (state.get("b44") or {}).get("days", {})
    today = days.get(max(days), {}) if days else {}
    for n, entry in enumerate(batch):
        title, old = entry["title"], entry["old"]
        info = verdicts.get(n)
        base = {"t": _iso(now), "scored_t": entry["t"], "pub": entry["pub"], "title": title[:160],
                "src": entry.get("src"), "old": old, "why_in": entry["why"], "origin": entry.get("origin"),
                "tier": gold_lens.priority(title), "kw": gold_lens.protected_hit(title),
                "lag": _minutes(entry["pub"], entry["t"]), "judge_delay": _minutes(entry["t"], _iso(now)),
                "mode": gold_lens.FILTER}
        if info is None:
            count(state, "shadow.omitted")
            entries.append(dict(base, verdict="omitted", why="no verdict for this headline in the answer"))
            continue
        item = dict(info, change=entry.get("change"))
        value, verdict, why = gold_lens.decide(old, item, title, threshold)
        g, status, problem = gold_lens.check(info)
        g = g or {}
        count(state, f"shadow.{verdict}")
        count(state, f"shadow.rel:{g.get('g') or status}")
        low = old < 5 and (g.get("gs") or 0) < 5 and verdict in ("same", "irrelevant")
        if low and entry["why"] == "listed":
            continue                                   # low on both and no difference: counted only
        if low:
            key = "shadow.low_logged"
            if today.get(key, 0) >= LOW_SAMPLE:
                continue
            count(state, key)
        entries.append(dict(base, gs=g.get("gs"), g=g.get("g"), ch=g.get("ch"), p=g.get("p"), x=g.get("x"),
                            status=status, problem=problem, raw=None if g else {k: info.get(k) for k in ("g", "gs")},
                            story=entry.get("story"), nf=entry.get("nf"), chg=entry.get("change"), verdict=verdict,
                            why=why, value=value, path_old=gold_lens.path(old, threshold, at_once),
                            path_new=gold_lens.path(value, threshold, at_once), used=old))
    return entries


def _minutes(start, end):
    try:
        return max(0, round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60))
    except (TypeError, ValueError):
        return None
