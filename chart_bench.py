"""
Paid benchmark of the technical view: the same past gold snapshots read by Gemini twice - from the chart
alone ("blind") and with the Market Bias view that was in force at that moment ("with macro") - and graded
on what price did next. It answers one question: does showing Gemini the macro view change the technical
reading, and does it help or hurt?

Nothing is invented and nothing is seen from the future:
  - snapshots are real past moments; candles after each moment are cut off (chart_replay._fetcher);
  - the macro view is the one daily_bias.json held at that moment, taken from this repo's git history;
  - each read has no memory of earlier reads (both variants alike), and the live prompt, strategy,
    schema, model choice and thinking are used unchanged.

Grading is the app's own rule (bot_memory._grade): a view is a hit if gold moved more than 0.15% its way
within the horizon (1h, 4h), or stayed inside 0.15% for a neutral view. Analytical quality is graded apart
from direction, by the live code's own checks 12 hours on (chart_read.track_expectations): what became of
each scenario (fulfilled, invalidated, expired), how its area reacted against the reaction it expected, and
whether an early-warning stage was followed by a 1H structure change.

It costs money. Run it by hand (Actions -> Technical benchmark). It stops before the estimated spend
would pass --max-rupees, commits nothing, and writes bench_report.json. The estimate uses
gemini_prices.json; Google AI Studio has the real bill.
"""
import argparse
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot_memory as mem
import chart_read as cr
import chart_replay as rp
import gemini_client
import gemini_usage

HORIZONS = {"1h": timedelta(hours=1), "4h": timedelta(hours=4)}
LATER = timedelta(hours=12)                    # scenarios and stages are judged on the 12 hours after each moment
VARIANTS = ("blind", "with macro")


def macro_history():
    """Every saved version of the macro view, oldest first: [(built, payload)], from git history."""
    commits = subprocess.run(["git", "log", "--format=%H", "--", "daily_bias.json"], capture_output=True,
                             text=True, check=True).stdout.split()
    seen = {}
    for commit in commits:
        try:
            payload = json.loads(subprocess.run(["git", "show", f"{commit}:daily_bias.json"], capture_output=True,
                                                text=True, check=True).stdout)
            seen[payload["built"]] = payload
        except Exception:
            continue
    return sorted((datetime.fromisoformat(b), p) for b, p in seen.items())


def in_force(history, T):
    """The macro view daily_bias.json held at T (the newest built at or before T)."""
    last = None
    for built, payload in history:
        if built > T:
            break
        last = payload
    return cr.macro_view(T, stored=last) if last else None


QUARTER = timedelta(minutes=15)


def close_at(frame, T):
    """The close of the last 15m candle COMPLETED by T (its start + 15 minutes <= T), or None. A candle that
    started before T but closes after it is not used: its close was not known at T."""
    part = frame[frame.index + QUARTER <= T]
    return float(part["Close"].iloc[-1]) if len(part) else None


def snapshots(frames, history, count, end):
    """Up to `count` past moments, spread evenly, each with a macro view in force, an open market, and
    12 hours of later candles to grade against."""
    if not history:
        return []
    T = history[0][0].replace(minute=(history[0][0].minute // 15) * 15, second=0, microsecond=0) + timedelta(minutes=17)
    frame = frames[("GC=F", "15m")]
    eligible = []
    while T <= end:
        if in_force(history, T) and close_at(frame, T + LATER) is not None \
                and len(frame[(frame.index >= T) & (frame.index < T + HORIZONS["4h"])]) >= 12:
            eligible.append(T)
        T += timedelta(minutes=15)
    if len(eligible) <= count:
        return eligible
    return [eligible[round(i * (len(eligible) - 1) / (count - 1))] for i in range(count)] if count > 1 else eligible[:1]


def ask_gemini(text, system, usage):
    return gemini_client.generate(text, role="analysis", grounded=False, timeout=90, system=system, schema=cr.SCHEMA,
                                  usage=usage)


def run(count, max_rupees, now=None, frames=None, history=None, ask=ask_gemini):
    now = now or datetime.now(timezone.utc)
    history = history if history is not None else macro_history()
    if frames is None:
        start = history[0][0] if history else now - timedelta(days=5)
        frames = rp._yahoo_frames("GC=F", start)
    moments = snapshots(frames, history, count, now - LATER - timedelta(minutes=15))
    version, rules = cr.strategy()
    system = cr.system_text(version, rules)
    rate = gemini_usage.prices().get("usd_inr", 86.0)
    spent, worst, rows, stopped = 0.0, 0.0, [], None
    for T in moments:
        if spent + 2 * max(worst, 1.0) > max_rupees:       # room for two more calls at the costliest seen so far
            stopped = f"spend limit: Rs {spent:.2f} of {max_rupees} used before {T.isoformat()}"
            break
        r = cr.read_asset("GC=F", rp._fetcher(frames, T), T, {})
        if r["stale"]:
            continue
        m = in_force(history, T)
        base = [cr.facts("Gold", r) + "\n" + "\n".join(cr.memory_lines("Gold", r, {}, T))]
        before = close_at(frames[("GC=F", "15m")], T - HORIZONS["4h"])
        row = {"t": T.isoformat(), "price": r["price"],
               "macro": {k: m[k] for k in ("t", "bias", "strength")},
               "baselines": {"1H trend": r["s1h"]["trend"] if r["s1h"]["trend"] in ("up", "down") else "flat",
                             "last 4h": ("up" if r["price"] > before else "down") if before else "flat",
                             "always neutral": "flat", "macro view": m["bias"]},
               "moves": {}, "reads": {}}
        for h, span in HORIZONS.items():
            later = close_at(frames[("GC=F", "15m")], T + span)
            row["moves"][h] = round((later / r["price"] - 1) * 100, 3) if later else None
        try:
            future = cr.read_asset("GC=F", rp._fetcher(frames, T + LATER), T + LATER, {})   # only to judge afterwards
        except Exception:
            future = None
        for variant in VARIANTS:
            usage = {}
            text = cr.prompt(base + [cr.macro_block(m if variant == "with macro" else None, T)], T, "benchmark snapshot")
            try:
                answer = ask(text, system, usage)
            except Exception as error:
                row["reads"][variant] = {"error": str(error)[:160]}
                continue
            cost = (gemini_usage.estimate(usage.get("model"), usage, now) or 0.0) * rate
            spent += cost
            worst = max(worst, cost)
            calls, rejected = cr.validate(answer, {"Gold": r})
            call = calls.get("Gold")
            if not call:
                row["reads"][variant] = {"error": "unusable answer", "rejected": rejected[:3], "inr": round(cost, 3)}
                continue
            grades = {h: mem._grade({"Gold": call["bias"]}, {"Gold": mv}).get("Gold") for h, mv in row["moves"].items()}
            row["reads"][variant] = {k: call.get(k) for k in ("bias", "strength", "structure", "pressure", "stage", "regime",
                                                              "evidence", "macro_relation", "macro_note", "line")}
            row["reads"][variant].update(grades=grades, inr=round(cost, 3),
                                         usage={k: usage.get(k) for k in ("prompt", "cached", "answer", "thinking", "seconds")},
                                         **judge(call, r, future, T))
        row["baseline_grades"] = {name: {h: mem._grade({"Gold": way}, {"Gold": mv}).get("Gold") for h, mv in row["moves"].items()}
                                  for name, way in row["baselines"].items()}
        rows.append(row)
    return summarise(rows, spent, stopped, len(moments))


def judge(call, r, future, T):
    """What became of the read's scenarios and stage in the 12 hours after T, by the live code's own checks."""
    if future is None:
        return {"scenarios": [], "stage_check": None}
    exps = cr.track_expectations(cr.scenario_expectations(call, r, T.isoformat(timespec="seconds")), future,
                                 T + LATER + timedelta(minutes=1))
    scen = [{"role": x["role"], "dir": x["dir"], "status": x.get("status", "open"), "result": cr.assessment_result(x),
             "area": (x.get("area_result") or {}).get("verdict"), "stalled": bool(x.get("stalled"))} for x in exps]
    stage = None
    if call.get("stage") in cr.EARLY_STAGES:
        way = {"Bullish": "up", "Bearish": "down"}.get(call.get("pressure"))
        turned = any(e["dir"] == way and e["t"] > T for e in future["s1h"]["events"])
        stage = "confirmed: 1H structure turned" if way and turned else "not confirmed within 12h"
    return {"scenarios": scen, "stage_check": stage}


def summarise(rows, spent, stopped, planned):
    """Per variant: hit rates, how often the call matched the macro direction, tokens and cost; and how
    often the two variants read the same chart the same way."""
    matched = [r for r in rows if all("bias" in (r["reads"].get(v) or {}) for v in VARIANTS)]
    out = {"snapshots_planned": planned, "snapshots_read": len(rows), "matched_snapshots": len(matched),
           "unmatched_snapshots": len(rows) - len(matched), "complete": stopped is None and len(rows) == planned,
           "estimated_spend_inr": round(spent, 2), "stopped": stopped, "variants": {}, "same_snapshot": {}, "rows": rows}
    for variant in VARIANTS:
        failed = sum(1 for r in rows if "bias" not in (r["reads"].get(variant) or {}))
        reads = [r["reads"].get(variant) for r in matched]          # both variants compared on the same moments only
        good = [x for x in reads if x and "bias" in x]
        v = {"reads": len(good), "failed": failed}
        for h in HORIZONS:
            graded = [x["grades"][h] for x in good if x["grades"].get(h)]
            directional = [x["grades"][h] for x in good if x["grades"].get(h) and x["bias"] != "flat"]
            v[f"hit_rate_{h}"] = round(graded.count("hit") / len(graded), 2) if graded else None
            v[f"directional_hit_rate_{h}"] = round(directional.count("hit") / len(directional), 2) if directional else None
            v[f"directional_calls_{h}"] = len(directional)
        pairs = [(x, r["macro"]) for x, r in zip(reads, matched) if x and "bias" in x]
        v["call_matches_macro"] = round(sum(x["bias"] == m["bias"] for x, m in pairs) / len(pairs), 2) if pairs else None
        v["calls"] = {b: sum(x["bias"] == b for x in good) for b in ("up", "down", "flat")}
        v["relations"] = {}
        for x in good:
            v["relations"][x.get("macro_relation") or "none"] = v["relations"].get(x.get("macro_relation") or "none", 0) + 1
        tokens = [x["usage"] for x in good if x.get("usage")]
        for k in ("prompt", "cached", "answer", "thinking", "seconds"):
            vals = [t[k] for t in tokens if t.get(k) is not None]
            v[f"avg_{k}"] = round(sum(vals) / len(vals), 1) if vals else None
        v["estimated_inr"] = round(sum(x.get("inr", 0) for x in reads if x), 2)
        quality = {}
        for x in good:
            for sc in x.get("scenarios") or []:
                key = f"{sc['role']} {sc.get('result', sc['status'])}" + (" (stalled)" if sc["stalled"] and sc["status"] == "open" else "")
                quality[key] = quality.get(key, 0) + 1
                if sc["area"]:
                    quality[f"area {sc['area']}"] = quality.get(f"area {sc['area']}", 0) + 1
            if x.get("stage_check"):
                quality[f"warning {x['stage_check']}"] = quality.get(f"warning {x['stage_check']}", 0) + 1
        v["scenario_quality_12h"] = dict(sorted(quality.items()))
        out["variants"][variant] = v
    both = [(r["reads"]["blind"], r["reads"]["with macro"], r["macro"]["bias"]) for r in rows
            if "bias" in (r["reads"].get("blind") or {}) and "bias" in (r["reads"].get("with macro") or {})]
    for k in ("structure", "pressure", "stage", "regime", "bias", "evidence"):
        out["same_snapshot"][f"same_{k}"] = round(sum(a[k] == b[k] for a, b, _ in both) / len(both), 2) if both else None
    out["same_snapshot"]["pairs"] = len(both)
    moved = [(a, b, macro) for a, b, macro in both if a["bias"] != b["bias"]]
    out["same_snapshot"]["call_moved_toward_macro"] = sum(b["bias"] == macro for a, b, macro in moved)
    out["same_snapshot"]["call_moved_away_from_macro"] = sum(a["bias"] == macro for a, b, macro in moved)
    out["baselines"] = {}
    for name in ("1H trend", "last 4h", "always neutral", "macro view"):
        out["baselines"][name] = {}
        for h in HORIZONS:
            graded = [r["baseline_grades"][name][h] for r in matched if r.get("baseline_grades", {}).get(name, {}).get(h)]
            out["baselines"][name][f"hit_rate_{h}"] = round(graded.count("hit") / len(graded), 2) if graded else None
    out["note"] = ("Small samples from a few days of one market: read the counts, not only the rates. A higher "
                   "'call_matches_macro' with macro and no better hit rate means the macro view pulled the chart "
                   "reading toward itself (anchoring).")
    return out


# ---------------------------------------------------------------- stability: the same evidence twice
MATERIAL = ("bias", "strength", "stage", "structure", "pressure", "regime", "control", "control_trend")


def _primary(call):
    return next((sc for sc in call.get("scenarios") or [] if sc["role"] == "primary"), None)


def stability(count, max_rupees, now=None, frames=None, history=None, ask=ask_gemini):
    """
    Each snapshot read twice with the identical request (the live configuration: chart, empty memory, the
    macro view in force). Wording may differ; conclusions should not. Reports how often each material part
    was the same, and every snapshot where a conclusion changed with no change in evidence.
    """
    now = now or datetime.now(timezone.utc)
    history = history if history is not None else macro_history()
    if frames is None:
        frames = rp._yahoo_frames("GC=F", history[0][0] if history else now - timedelta(days=5))
    moments = snapshots(frames, history, count, now - LATER - QUARTER)
    version, rules = cr.strategy()
    system = cr.system_text(version, rules)
    rate = gemini_usage.prices().get("usd_inr", 86.0)
    spent, worst, pairs, stopped = 0.0, 0.0, [], None
    for T in moments:
        if spent + 2 * max(worst, 1.0) > max_rupees:
            stopped = f"spend limit: Rs {spent:.2f} of {max_rupees} used before {T.isoformat()}"
            break
        r = cr.read_asset("GC=F", rp._fetcher(frames, T), T, {})
        if r["stale"]:
            continue
        text = cr.prompt([cr.facts("Gold", r) + "\n" + "\n".join(cr.memory_lines("Gold", r, {}, T)),
                          cr.macro_block(in_force(history, T), T)], T, "benchmark stability")
        answers = []
        for _ in range(2):
            usage = {}
            try:
                answer = ask(text, system, usage)
            except Exception as error:
                answers.append({"error": str(error)[:120]})
                continue
            cost = (gemini_usage.estimate(usage.get("model"), usage, now) or 0.0) * rate
            spent, worst = spent + cost, max(worst, cost)
            answers.append(cr.validate(answer, {"Gold": r})[0].get("Gold") or {"error": "unusable answer"})
        if any("error" in a for a in answers):
            pairs.append({"t": T.isoformat(), "error": [a.get("error") for a in answers]})
            continue
        a, b = answers
        diff = {k: [a.get(k), b.get(k)] for k in MATERIAL if a.get(k) != b.get(k)}
        pa, pb = _primary(a), _primary(b)
        atr = r["atr1h"] or 1
        if bool(pa) != bool(pb):
            diff["primary"] = ["present" if pa else "none", "present" if pb else "none"]
        elif pa:
            for k in ("dir", "horizon", "area", "expected_reaction"):
                if pa.get(k) != pb.get(k):
                    diff[f"primary {k}"] = [pa.get(k), pb.get(k)]
            for k in ("objective", "invalidation"):
                x, y = pa.get(k), pb.get(k)
                if (x is None) != (y is None) or (x is not None and abs(x - y) > 0.3 * atr):
                    diff[f"primary {k}"] = [x, y]
        roles = lambda c: [(sc["role"], sc["dir"]) for sc in c.get("scenarios") or []]
        if roles(a) != roles(b):
            diff["scenario hierarchy"] = [roles(a), roles(b)]
        pairs.append({"t": T.isoformat(), "differences": diff})
    good = [p for p in pairs if "differences" in p]
    keys = list(MATERIAL) + ["primary", "primary dir", "primary horizon", "primary area", "primary expected_reaction",
                             "primary objective", "primary invalidation", "scenario hierarchy"]
    return {"mode": "stability", "pairs": len(good), "failed": len(pairs) - len(good), "estimated_spend_inr": round(spent, 2),
            "stopped": stopped,
            "same_rate": {k: round(sum(k not in p["differences"] for p in good) / len(good), 2) if good else None for k in keys},
            "materially_different": [p for p in good if any(k in p["differences"] for k in ("bias", "stage", "primary dir", "primary"))],
            "rows": pairs,
            "note": "Same request, same evidence, two answers. Differences in bias, stage or the primary's direction "
                    "with no change in evidence are inconsistencies to investigate; wording is ignored."}


# ---------------------------------------------------------------- stateful: the live engine, walked through time
STATEFUL_VARIANTS = {"memory + macro (live)": "1", "memory, chart only": "0"}


def stateful(days, max_rupees, now=None, frames=None, history=None, generate=None, step=timedelta(minutes=10)):
    """
    The actual live architecture replayed chronologically: chart_read.watch() itself runs every 10 minutes of
    past time, deciding when to read, carrying memory, theses, scenario tracking and the narrative forward
    as it does live. Each variant has its own folder and memory, and the variants advance in LOCKSTEP: at
    every step each one runs before time moves on, so both always cover the same period with the same
    information. The budget is split equally between them; when either reaches its share both stop at that
    moment, and the report says the run was cut short and where. At each step a variant sees only candles
    completed by then (chart_replay._fetcher) and only the macro view daily_bias.json held by then (git
    history). Results come from each variant's evaluation ledger (chart_ledger.jsonl), which keeps every
    scenario and thesis in full - memory limits do not cut the statistics.
    """
    now = now or datetime.now(timezone.utc)
    history = history if history is not None else macro_history()
    generate = generate or gemini_client.generate
    end = now - HORIZONS["4h"] - QUARTER
    start = end - timedelta(days=days)
    if history:
        start = max(start, history[0][0])
    if frames is None:
        frames = rp._yahoo_frames("GC=F", start)
    quarter = frames[("GC=F", "15m")]
    rate = gemini_usage.prices().get("usd_inr", 86.0)
    share = max_rupees / len(STATEFUL_VARIANTS)
    home = Path.cwd()
    strategy_dir = (home / "strategy").resolve()
    runs = {}
    for name, macro_flag in STATEFUL_VARIANTS.items():
        folder = home / ("bench_state_" + "".join(ch if ch.isalnum() else "_" for ch in name))
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        (folder / "strategy").symlink_to(strategy_dir)
        runs[name] = {"folder": folder, "macro": macro_flag, "inr": 0.0, "worst": 0.0, "calls": 0, "failed": 0}

    def asker(run):
        def ask(text, **extra):
            if run["inr"] + max(run["worst"], 1.0) > share:
                run["stop"] = True
                raise RuntimeError("benchmark spend share reached")
            usage = extra.get("usage") if extra.get("usage") is not None else {}
            extra["usage"] = usage
            try:
                answer = generate(text, role="analysis", grounded=False, timeout=90, **extra)
            except Exception:
                run["failed"] += 1
                raise
            cost = (gemini_usage.estimate(usage.get("model"), usage, now) or 0.0) * rate
            run["inr"] += cost
            run["worst"] = max(run["worst"], cost)
            run["calls"] += 1
            return answer
        return ask

    T, stopped_at = start, None
    try:
        while T <= end:
            payload = None
            for built, p in history:
                if built <= T:
                    payload = p
            price = close_at(quarter, T)
            for name, run in runs.items():
                os.chdir(run["folder"])
                os.environ["TECH_MACRO"] = run["macro"]
                if payload and run["macro"] == "1":
                    Path("daily_bias.json").write_text(json.dumps(payload))
                cr.watch(asker(run), lambda _now, px=price: {"Gold": {"now": px}}, {"id": None}, T, rp._fetcher(frames, T), None)
                os.chdir(home)
            if any(run.get("stop") for run in runs.values()):
                stopped_at = T
                break
            T += step
    finally:
        os.chdir(home)
        os.environ.pop("TECH_MACRO", None)
    last = stopped_at or end
    out = {"mode": "stateful", "from": start.isoformat(), "to": last.isoformat(), "planned_to": end.isoformat(),
           "complete": stopped_at is None,
           "stopped": (f"spend share of Rs {share:.0f} per variant reached at {stopped_at.isoformat()}: both variants "
                       f"stop there, so they still cover the same period") if stopped_at else None,
           "estimated_spend_inr": round(sum(run["inr"] for run in runs.values()), 2), "variants": {}}
    for name, run in runs.items():
        os.chdir(run["folder"])
        try:
            out["variants"][name] = dict(_grade_stateful(frames, quarter, last), calls=run["calls"],
                                         failed_calls=run["failed"], estimated_inr=round(run["inr"], 2))
        finally:
            os.chdir(home)
    out["note"] = ("One chronological path through a few days of one market: small samples. Both variants saw the "
                   "same candles and moments; only the macro view differs. Unresolved and not-activated scenarios are "
                   "not errors. A read is graded only where 4 hours of completed candles followed it.")
    return out


def _grade_stateful(frames, quarter, last):
    """One variant's reads, scenarios and theses after its walk, from its log and evaluation ledger."""
    entries = cr._load_log()
    exps, theses = cr.read_ledger()
    reads, base = [], {"1H trend": [], "last 4h": [], "always neutral": []}
    for e in entries:
        T = datetime.fromisoformat(e["t"])
        p0 = (e.get("ref") or {}).get("Gold")
        if not p0 or T + HORIZONS["4h"] > last + HORIZONS["4h"]:
            continue
        moves = {h: (round((close_at(quarter, T + span) / p0 - 1) * 100, 3) if close_at(quarter, T + span) else None)
                 for h, span in HORIZONS.items()}
        grade = {h: mem._grade({"Gold": e["bias"]["Gold"]}, {"Gold": mv}).get("Gold") for h, mv in moves.items()}
        reads.append({"t": e["t"], "bias": e["bias"]["Gold"], "grades": grade, "tier": e.get("tier"),
                      "thesis": (e.get("thesis") or {}).get("Gold"), "flags": (e.get("flags") or {}).get("Gold") or [],
                      "rejected": e.get("rejected") or [], "stage": ((e.get("assessment") or {}).get("Gold") or {}).get("stage"),
                      "stage_review": ((e.get("review") or {}).get("stage") or {}).get("verdict")})
        r = cr.read_asset("GC=F", rp._fetcher(frames, T), T, {})
        before = close_at(quarter, T - HORIZONS["4h"])
        ways = {"1H trend": r["s1h"]["trend"] if r["s1h"]["trend"] in ("up", "down") else "flat",
                "last 4h": ("up" if r["price"] > before else "down") if before else "flat", "always neutral": "flat"}
        for k, way in ways.items():
            base[k].append({h: mem._grade({"Gold": way}, {"Gold": mv}).get("Gold") for h, mv in moves.items()})
    rate_of = lambda rows, h: (round(sum(g[h] == "hit" for g in rows if g.get(h)) / max(1, sum(1 for g in rows if g.get(h))), 2)
                               if rows else None)
    count = lambda items, key: {v: sum(1 for i in items if key(i) == v) for v in sorted({key(i) for i in items})}
    rows = list(exps.values())
    thesis_rows = list(theses.values())
    originals = [exps[t["original_expectation"]] for t in thesis_rows if t.get("original_expectation") in exps]
    revisions = [x for x in rows if x.get("thesis") and (x.get("revision") or 0) > 0]
    usage = [e.get("usage") or {} for e in entries]
    return {
        "reads": len(reads), "by_tier": count(reads, lambda x: x["tier"]),
        "hit_rate_1h": rate_of([x["grades"] for x in reads], "1h"), "hit_rate_4h": rate_of([x["grades"] for x in reads], "4h"),
        "baselines": {k: {"hit_rate_1h": rate_of(v, "1h"), "hit_rate_4h": rate_of(v, "4h")} for k, v in base.items()},
        "original_thesis_assessments": count(originals, cr.assessment_result),
        "material_revisions": count(revisions, cr.assessment_result),
        "loosened_invalidations": sum(1 for t in thesis_rows for u in t.get("revisions") or [] if u.get("loosened")),
        "other_scenarios": count([x for x in rows if not x.get("thesis")], lambda x: f"{x['role']} {cr.assessment_result(x)}"),
        "restated_scenarios": sum(1 for x in rows if x.get("restated")),
        "area_reactions": count([x for x in rows if x.get("area_result")], lambda x: x["area_result"]["verdict"]),
        "ambiguous": sum(1 for x in rows if x.get("ambiguous")),
        "theses": {"count": len(thesis_rows), "ended": count(thesis_rows, lambda t: t["status"]),
                   "by_horizon": count(thesis_rows, lambda t: t.get("horizon")),
                   "verdicts": count([u for t in thesis_rows for u in t.get("revisions") or []], lambda u: u["verdict"]),
                   "after_replacement": count([t for t in thesis_rows if t.get("after_replaced")],
                                              lambda t: t["after_replaced"]["status"])},
        "early_warning_reviews": count([x for x in reads if x["stage_review"]], lambda x: x["stage_review"]),
        "reads_with_flags": sum(1 for x in reads if x["flags"]), "reads_with_rejections": sum(1 for x in reads if x["rejected"]),
        "flags": sorted({f for x in reads for f in x["flags"]})[:12],
        "avg_prompt_tokens": round(sum(u.get("prompt") or 0 for u in usage) / max(1, len(usage))),
        "avg_thinking_tokens": round(sum(u.get("thinking") or 0 for u in usage) / max(1, len(usage))),
        "rows": reads,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mode", choices=("snapshots", "stability", "stateful"), default="snapshots",
                        help="snapshots: chart only vs chart + macro on isolated moments; stability: the same request twice; "
                             "stateful: the live engine walked through past days with its memory")
    parser.add_argument("--snapshots", type=int, default=30, help="past moments to read (two Gemini calls each)")
    parser.add_argument("--days", type=float, default=2.0, help="stateful mode: past days to walk through")
    parser.add_argument("--max-rupees", type=float, default=100.0, help="stop before the estimated spend passes this")
    args = parser.parse_args()
    if args.mode == "stability":
        report = stability(max(1, min(args.snapshots, 40)), args.max_rupees)
    elif args.mode == "stateful":
        report = stateful(max(0.5, min(args.days, 5)), args.max_rupees)
    else:
        report = run(max(1, min(args.snapshots, 60)), args.max_rupees)
    with open("bench_report.json", "w") as out:
        json.dump(report, out, indent=1, default=str)
    print(json.dumps(summary(report), indent=1, default=str))


def summary(report):
    """The report without the per-read rows (for the run's summary page)."""
    if isinstance(report, dict):
        return {k: summary(v) for k, v in report.items() if k != "rows"}
    return report


if __name__ == "__main__":
    main()
