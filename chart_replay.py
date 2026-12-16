"""
Replay of the technical event engine over past gold candles: what it would have flagged, when, and how
often the flagged direction followed - with no Gemini calls and no future candles at any step.

At each 15-minute step the engine sees only candles that existed at that moment (the same fetch and
completed-candle rules as live), decides whether it would have started a read, and remembers what it
saw, exactly as chart_read.watch() does. Only afterwards are the flags scored against what price did:
  - direction: did price move 1 x the 1H ATR the flagged way before it moved 1 ATR the other way, within
    4 hours? (hit / false warning / no clear move)
  - lag: for each turning point found in hindsight (a 1H swing followed by at least 2 ATR the other way),
    how many minutes until the engine flagged that direction - or whether it missed it.
Three engines are compared on the same candles: "b37" (the earlier rules: a sweep of yesterday's high or
low, a 15m BOS/CHoCH, a displacement on 1.5x volume, 20 minutes apart; hourly routine), "b38" (the tiered
engine: detect() with B38's decision rules, kept below unchanged) and "live" (the current engine, B41: detect() and
plan() - carried developments (early ones too), repeats judged by identity, material-change and heartbeat reads
ones, early reads at key areas). Each reports reads per day, requests avoided by reason, how often the
flagged direction followed, and how soon each turning point was flagged.

This measures the event engine only - when the technical view would have been asked for and what it
was told - not Gemini's answers, which would cost a call per flag to replay.

Run: python chart_replay.py --days 20   (fetches Yahoo; writes replay_report.json, prints a summary)
"""
import argparse
import json
import statistics
from datetime import datetime, timedelta, timezone

import chart_read as cr

STEP = timedelta(minutes=15)
HORIZON = timedelta(hours=4)          # a flag is judged on the 4 hours after it
MOVE_ATR = 1.0                        # the move that counts, in 1H ATRs
TURN_ATR = 2.0                        # a 1H swing followed by this many ATRs the other way is a turning point
TURN_WINDOW = timedelta(hours=12)
LAG_WINDOW = timedelta(hours=8)       # a turning point flagged later than this counts as missed
WINDOWS = {"1h": timedelta(days=30), "15m": timedelta(days=5)}   # what a live fetch returns ("1mo", "5d")


def _fetcher(frames, T):
    """A fetch that returns only candles that had started before T, over the window a live fetch covers."""
    def fetch(symbol, interval, period):
        frame = frames.get((symbol, interval))
        if frame is None:
            return None
        window = WINDOWS.get(interval, timedelta(days=30))
        return frame[(frame.index < T) & (frame.index >= T - window)]
    return fetch


def _b37(r, mem, T):
    """The earlier trigger rules, kept here so both engines can be compared on the same candles."""
    checked, built = mem.get("checked"), mem.get("built")
    new = checked is None or r["t"] > checked
    since = T - built if built else timedelta(days=9)
    fresh = lambda t: checked is None or t > checked
    flags = []
    for s in r["sweeps"]:
        if s["name"] in ("yesterday's high", "yesterday's low") and fresh(s["t"]):
            flags.append(("sweep", "down" if s["kind"] == "high" else "up"))
    for e in r["s15"]["events"]:
        if fresh(e["t"]):
            flags.append((f"15m {e['kind']}", e["dir"]))
    for t, side, vol in r.get("disp_bars") or []:
        if fresh(t) and (vol or 0) >= cr.ELEVATED:
            flags.append(("displacement", "up" if side == "bull" else "down"))
    mem["checked"] = max(checked, r["t"]) if checked else r["t"]
    if flags and since >= timedelta(minutes=20):
        mem["built"] = T
        return "event", flags
    if new and since >= timedelta(minutes=60):
        mem["built"] = T
        return "routine", []
    return None, []


# ---------------------------------------------------------------- B38's decision rules, frozen for comparison
def _decide_b38(events, watch_state, stored, now, new_candles):
    """
    Whether to read now, and why: (tier, events) or (None, []). Higher tiers may come sooner after the
    last read; early-warning signs need two kinds at once or one kind seen on two checks in a row, so a
    single wobble does not start a read; routine reads need a new candle and an hour since the last read.
    """
    seen = set(watch_state.get("seen") or [])
    lately = {k for k, t in (watch_state.get("kinds_read") or {}).items()
              if now - datetime.fromisoformat(t) < cr.TRIGGERS["early_repeat"]}
    # an early sign of a kind that has just led to a read waits: the same wobble does not start read after read
    unseen = [e for e in events if e["key"] not in seen and not (e["tier"] == "early" and e["kind"] in lately)]
    since = now - datetime.fromisoformat(stored["built"]) if stored else timedelta(days=9)
    by = {tier: [e for e in unseen if e["tier"] == tier] for tier in cr.TIER_ORDER}
    if by["confirmed"] and since >= cr.TRIGGERS["confirmed_gap"]:
        return "confirmed structural event", by["confirmed"] + by["significant"] + by["early"]
    if by["significant"] and since >= cr.TRIGGERS["significant_gap"]:
        return "significant technical event", by["significant"] + by["early"]
    kinds = {e["kind"] for e in by["early"]}
    persistent = kinds & set(watch_state.get("early_kinds") or [])
    if by["early"] and (len(kinds) >= cr.TRIGGERS["early_needs"] or persistent) and since >= cr.TRIGGERS["early_gap"]:
        return "early warning", by["early"]
    if by["provisional"] and since >= cr.TRIGGERS["provisional_gap"]:
        return "provisional early warning", by["provisional"] + by["early"]
    if new_candles and since >= cr.TRIGGERS["routine_gap"]:
        return "routine", []
    return None, []


def _after_check_b38(watch_state, events, newest):
    """The watch's memory after a check with no read: the candle checked and the early signs seen."""
    seen = set(watch_state.get("seen") or [])
    watch_state.update(checked=newest.isoformat(),
                       early_kinds=sorted({e["kind"] for e in events if e["tier"] == "early" and e["key"] not in seen}))
    return watch_state


def _after_read_b38(watch_state, events, chosen, now):
    """The watch's memory after a read: every event it was given is seen, and the kinds that led are noted."""
    watch_state["seen"] = ((watch_state.get("seen") or []) + [e["key"] for e in events])[-cr.SEEN_KEPT:]
    watch_state["early_kinds"] = []
    kinds = dict(watch_state.get("kinds_read") or {})
    for e in chosen:
        kinds[e["kind"]] = now.isoformat(timespec="seconds")
    watch_state["kinds_read"] = {k: t for k, t in kinds.items() if now - datetime.fromisoformat(t) < timedelta(days=1)}
    watch_state.pop("quota_until", None)
    return watch_state


def _b38(r, mem, T):
    """The tiered engine, with its memory kept in this dict instead of files."""
    checked = mem.get("checked")
    new = checked is None or r["t"] > checked
    events = cr.detect(r, mem.setdefault("state", {}), checked, T)
    if not new and not any(e["tier"] == "provisional" for e in events):
        return None, []
    watch = mem.setdefault("watch", {})
    tier, chosen = _decide_b38(events, watch, {"built": mem["built"].isoformat()} if mem.get("built") else None, T, new)
    _after_check_b38(watch, events, r["t"])         # the same bookkeeping as the B38 live watch
    mem["checked"] = r["t"]
    if not tier:
        return None, []
    mem["built"] = T
    _after_read_b38(watch, events, chosen, T)
    mem["state"] = cr.state_after("Gold", r, None, mem["state"], T, tier, "replay")
    return tier, [(e["kind"], e["dir"]) for e in chosen]


def _live(r, mem, T):
    """The live engine, step for step as chart_read.watch() runs it, with memory in this dict instead of files.
    The view's direction (which Gemini would give) is not known in a replay, so early reads at key areas
    against the view are not counted here: a conservative replay of the live engine."""
    checked = mem.get("checked")
    new = checked is None or r["t"] > checked
    state = mem.setdefault("state", {})
    events = cr.detect(r, state, checked, T)
    avoided = mem.setdefault("avoided", {})
    if not new and not any(e["tier"] == "provisional" for e in events):
        avoided["no new candle since the last check"] = avoided.get("no new candle since the last check", 0) + 1
        return None, []
    ws = mem.setdefault("watch", {})
    tier, chosen, skipped, events = cr.plan(events, ws, {"built": mem["built"].isoformat()} if mem.get("built") else None,
                                            T, new, r, "ok", None)
    for why, n in skipped.items():
        avoided[why] = avoided.get(why, 0) + n
    cr.after_check(ws, events, r["t"], T)
    mem["state"] = cr.state_after("Gold", r, None, state, T, "check", None, read=False)   # facts kept current every check
    mem["checked"] = r["t"]
    if not tier:
        return None, []
    mem["built"] = T
    cr.after_read(ws, events, chosen, T, r)
    mem["state"] = cr.state_after("Gold", r, None, mem["state"], T, tier, "replay", read=True)
    return tier, [(e["kind"], e["dir"]) for e in chosen]


ENGINES = {"b37": _b37, "b38": _b38, "live": _live}


def walk(frames, start, end, engine, symbol="GC=F"):
    """Every flag the engine would have raised between start and end: [{t, tier, kinds, dirs, price, atr}].
    Requests the engine chose not to make, by reason, are left in `avoided` (a dict, filled in place)."""
    out, mem, T = [], {}, start
    step_engine = ENGINES[engine]
    while T <= end:
        try:
            r = cr.read_asset(symbol, _fetcher(frames, T), T, {})
        except Exception:
            T += STEP
            continue
        if not r["stale"]:
            tier, flags = step_engine(r, mem, T)
            if tier:
                out.append({"t": T, "tier": tier, "kinds": [k for k, _ in flags], "dirs": [d for _, d in flags if d],
                            "price": r["price"], "atr": r["atr1h"], "trend": r["s1h"]["trend"],
                            "momentum": "up" if r["price"] > _close_before(frames, symbol, T - timedelta(hours=4), r["price"]) else "down",
                            "condition": condition(r)})
        T += STEP
    walk.avoided = mem.get("avoided", {})
    return out


def _path(closes, T):
    """Closes of the 15m candles that COMPLETED after T and by T + HORIZON (index = candle start)."""
    return [(t, c) for t, c in closes if T < t + QUARTER and t + QUARTER <= T + HORIZON]


QUARTER = timedelta(minutes=15)


def _close_before(frames, symbol, T, default):
    """The close of the last 15m candle completed by T (for the momentum baseline)."""
    q = frames[(symbol, "15m")]
    done = q[q.index + QUARTER <= T]
    return float(done["Close"].iloc[-1]) if len(done) else default


def score(flags, closes, way_of=None):
    """
    Each directional flag: hit (moved its way first), false (moved against it first) or unclear. A read
    whose developments point both ways is two-sided: it is counted apart, not scored by a majority vote.
    `way_of` scores another direction at the same moments (the baselines).
    """
    out = {"hit": 0, "false": 0, "unclear": 0, "two_sided": 0}
    for f in flags:
        if not f["atr"]:
            continue
        if way_of:
            way = way_of(f)
            if way not in ("up", "down"):
                continue
        else:
            if not f["dirs"]:
                continue
            if len(set(f["dirs"])) > 1:
                out["two_sided"] += 1
                f["result"] = "two-sided"
                continue
            way = f["dirs"][0]
        result = "unclear"
        for _, c in _path(closes, f["t"]):
            move = (c - f["price"]) / f["atr"] * (1 if way == "up" else -1)
            if move >= MOVE_ATR:
                result = "hit"
                break
            if move <= -MOVE_ATR:
                result = "false"
                break
        out[result] += 1
        if not way_of:
            f["result"] = result
    return out


def turning_points(hourly, start, end):
    """Turning points found with hindsight - for scoring only, never shown to the engine."""
    chart = cr.Chart(hourly, [0], "1H")
    highs, lows = chart.swings()
    out = []
    for points, kind in ((highs, "high"), (lows, "low")):
        for i in points:
            t = chart.t[i]
            if not start <= t <= end:
                continue
            level, atr = (chart.h[i] if kind == "high" else chart.l[i]), chart.atr_before[i]
            later = [j for j in range(i + 1, chart.n) if chart.t[j] <= t + TURN_WINDOW]
            if not later or not atr:
                continue
            reach = (level - min(chart.l[j] for j in later)) if kind == "high" else (max(chart.h[j] for j in later) - level)
            if reach >= TURN_ATR * atr:
                out.append({"t": t, "dir": "down" if kind == "high" else "up"})
    return sorted(out, key=lambda x: x["t"])


def lags(flags, turns):
    """Minutes from each turning point to the first flag in its direction; None when missed."""
    out = []
    for turn in turns:
        first = next((f for f in flags if turn["t"] <= f["t"] <= turn["t"] + LAG_WINDOW and turn["dir"] in f["dirs"]), None)
        out.append(int((first["t"] - turn["t"]).total_seconds() // 60) if first else None)
    return out


def compare(frames, start, end, symbol="GC=F"):
    """Both engines on the same candles, with the same scoring. A plain dict, ready to print or save."""
    quarter = frames[(symbol, "15m")]
    closes = [(t.to_pydatetime(), float(c)) for t, c in quarter["Close"].items()]
    turns = turning_points(frames[(symbol, "1h")], start, end)
    days = max((end - start).total_seconds() / 86400, 1e-9)
    report = {"from": start.isoformat(), "to": end.isoformat(), "turning_points": len(turns), "engines": {}}
    for name in ENGINES:
        flags = walk(frames, start, end, name, symbol)
        directional = [f for f in flags if f["dirs"]]
        scored = score(directional, closes)
        found = lags(flags, turns)
        caught = [m for m in found if m is not None]
        report["engines"][name] = {
            "reads_per_day": round(len(flags) / days, 1),
            "event_reads_per_day": round(sum(f["tier"] != "routine" for f in flags) / days, 1),
            "by_tier": {tier: sum(f["tier"] == tier for f in flags) for tier in sorted({f["tier"] for f in flags})},
            "directional_flags": len(directional), **scored,
            "false_warning_rate": round(scored["false"] / max(1, scored["hit"] + scored["false"]), 2),
            # simple baselines at the same moments: does the engine beat following the 1H trend or the last 4 hours?
            "baseline_1h_trend": _rate(score(directional, closes, lambda f: f["trend"])),
            "baseline_4h_momentum": _rate(score(directional, closes, lambda f: f["momentum"])),
            "by_kind": _by_kind(directional),
            **({"segments": _segments(directional, closes, start + (end - start) / 2)} if name == "live" else {}),
            "turns_caught": len(caught), "turns_missed": len(found) - len(caught),
            "median_minutes_to_flag_a_turn": statistics.median(caught) if caught else None,
            "requests_avoided": dict(sorted(walk.avoided.items(), key=lambda kv: -kv[1])),
        }
    return report


def condition(r):
    """The market condition at a moment, from code's own 1H measures: volatile, ranging, trending, quiet
    directional (trending on below-normal volatility) or mixed."""
    g = (r.get("regime") or {}).get("1H") or {}
    reading = g.get("reading")
    if reading == "abnormal volatility":
        return "volatile"
    if reading in ("consolidating", "compressing") or (r.get("box") and not r["box"].get("accepted")):
        return "ranging"
    if reading == "trending":
        return "quiet directional" if (g.get("atr_x") or 1) < 0.9 else "trending"
    return "mixed"


CATEGORIES = {"liquidity sweeps": {"sweep"},
              "POI interactions": {"rejection", "acceptance", "unexpected reaction", "compression at area"},
              "failed continuation": {"failed break", "failed range breakout", "expectation failed", "objective not reached"},
              "failed transitions": {"failed transition"},
              "structure": {"1H break", "15m shift", "range acceptance"},
              "weakness only": {"momentum fading", "no new extreme", "effort without result"}}


def _segments(flags, closes, split):
    """Results by market condition, by kind of development, and for the two halves of the period (development
    before `split`, evaluation after): tune on the first, check on the second - never on both."""
    def table(group):
        out = {}
        for key, fl in group.items():
            sc = score([dict(f) for f in fl], closes)
            out[key] = {**sc, "false_warning_rate": round(sc["false"] / max(1, sc["hit"] + sc["false"]), 2)}
        return out
    by_cond, by_cat, halves = {}, {}, {"development": [], "evaluation": []}
    for f in flags:
        by_cond.setdefault(f.get("condition") or "unknown", []).append(f)
        for cat, kinds in CATEGORIES.items():
            if kinds & set(f["kinds"]):
                by_cat.setdefault(cat, []).append(f)
        halves["development" if f["t"] < split else "evaluation"].append(f)
    return {"by_condition": table(by_cond), "by_category": table(by_cat), "halves": table(halves)}


def _rate(scored):
    return {**scored, "false_warning_rate": round(scored["false"] / max(1, scored["hit"] + scored["false"]), 2)}


def _by_kind(flags):
    """Results by the kinds of development in each one-way read (a read with two kinds counts for both)."""
    out = {}
    for f in flags:
        if f.get("result") in ("hit", "false", "unclear"):
            for kind in set(f["kinds"]):
                row = out.setdefault(kind, {"hit": 0, "false": 0, "unclear": 0})
                row[f["result"]] += 1
    return dict(sorted(out.items()))


def _yahoo_frames(symbol, start):
    import yfinance as yf
    import rolls
    frames = {(symbol, "15m"): cr._bars(symbol, "15m", "60d", lambda s, i, p: yf.Ticker(s).history(period=p, interval=i)),
              (symbol, "1h"): cr._bars(symbol, "1h", "60d", lambda s, i, p: yf.Ticker(s).history(period=p, interval=i))}
    codes = set()
    for day in (start.date(), datetime.now(timezone.utc).date()):
        for _, _, old, new in rolls.windows(symbol, day):
            codes |= {old, new}
    for code in codes:
        try:
            frames[(code, "1h")] = cr._bars(code, "1h", "60d", lambda s, i, p: yf.Ticker(s).history(period=p, interval=i))
        except Exception:
            pass
    return frames


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=20, help="days to replay, ending now (at most 25: Yahoo keeps 60 days of 15m)")
    args = parser.parse_args()
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=min(args.days, 25))
    report = compare(_yahoo_frames("GC=F", start), start, end)
    with open("replay_report.json", "w") as out:
        json.dump(report, out, indent=1, default=str)
    print(json.dumps(report, indent=1, default=str))


if __name__ == "__main__":
    main()
