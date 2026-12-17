"""
B49 validation reports. Two modes (Actions -> B49 gold replay, input "mode"):

replay (paid, about Rs 20-30): the B49.2 four-arm replay on a FROZEN set of past headlines - the breaking-news
  headlines analysed (history_breaking.json) and noted (news_log.json) from REPLAY_SINCE up to REPLAY_UNTIL
  (default 2026-12-17T01:00Z, the set the B49.1 replay used). Every arm sees the same headlines in the same order
  and the same batches of 25, the same empty story context, the same model choice and the same generation settings
  (the scoring model's defaults; none is set by the bot):
    a  the B48 scoring prompt (production)          b  the B48 scoring prompt again: Gemini's own variability
    c  the B49.1 combined prompt ("!" marks too)     d  the B49.2 gold-only shadow prompt
  Reported apart, never mixed:
    variability   a vs b (and the historical B48 score vs a and b: time and context)
    drift         c vs a and c vs b, MINUS the a-vs-b variability: what the combined prompt itself did
    gold quality  d judged with gold_lens.decide against arm a's B48 score: exclusions, overrides, downgrades,
                  rescues, uncertain, malformed, omitted, and protected-category misses (B48 7+, gold says low)
    cost          calls, tokens, model and rupees per arm, from the usage ledger of this run
  Uncontrolled variables are listed in the report ("uncontrolled").

shadow (free, no AI call): the live picture - gold_shadow.jsonl and the B49 counters in news_seen.json: gold
  verdict categories, production isolation facts, the discovery and budget coverage audit, and latency.

The full report is printed to the log (the artifact store may be out of reach) and written to a JSON file.
"""
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

import gold_lens

BATCH = 25
SINCE = os.environ.get("REPLAY_SINCE") or "2026-12-10"
UNTIL = os.environ.get("REPLAY_UNTIL") or "2026-12-17T01:00"
MODE = (os.environ.get("REPLAY_MODE") or "replay").strip().lower()
SAMPLE = 30            # rows kept per list in the report (counts are always complete)
USD_INR = 86

CATEGORY = {           # gold_lens.decide verdict (and shadow log verdicts) -> report category
    "exclude": "confirmed_irrelevant_exclusions", "downgraded": "relevant_but_downgraded",
    "override": "protected_overrides", "uncertain": "uncertain", "missing": "malformed", "malformed": "malformed",
    "contradictory": "malformed", "rescue": "potential_rescues", "omitted": "omitted_by_new_scorer",
    "omitted_twice": "omitted_by_new_scorer", "unlisted": "omitted_by_new_scorer", "failed": "failed_requests",
    "aged_out": "never_scored_at_the_cap", "baseline": "b48_baseline_differences",
}


def _empty():
    return {name: {"n": 0, "rows": []} for name in sorted(set(CATEGORY.values()))}


def _add(report, verdict, row):
    name = CATEGORY.get(verdict)
    if not name:
        return
    block = report["categories"][name]
    block["n"] += 1
    if len(block["rows"]) < SAMPLE:
        block["rows"].append(row)


def _latency(report, path_old, path_new):
    if path_old and path_new and path_old != path_new:
        report["latency"][f"{path_old}->{path_new}"] += 1


# ---------------------------------------------------------------- replay: the frozen set
def frozen_set(history, news_log):
    """The headlines, in a fixed order (time, then title), each with its historical B48 score."""
    rows = [dict(r, _set="analysed") for r in history if not r.get("backfill") and r.get("source") != "price"
            and SINCE <= r.get("t", "") < UNTIL and r.get("title")]
    rows += [dict(r, _set="noted") for r in news_log if SINCE <= r.get("t", "") < UNTIL and r.get("title")]
    rows.sort(key=lambda r: (r["t"], r["title"]))
    return [{"title": r["title"], "source": r.get("source") or "", "pub": datetime.fromisoformat(r["t"]),
             "h": str(n), "_old": int(r.get("score") or 0), "_set": r["_set"]} for n, r in enumerate(rows)]


def _parse(text, size):
    if "[" not in (text or ""):
        raise ValueError("no JSON array")
    rows = json.loads(text[text.index("["): text.rindex("]") + 1])
    return {row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), int)
            and 0 <= row["id"] < size}


def run_arm(arm, batch):
    """One call of one arm on one batch: {id: item}, or None when the call failed."""
    import gemini_client
    import gold_shadow
    import news_monitor as nm
    items = [dict(item) for item in batch]
    if arm in ("a", "b"):
        prompt = nm._score_prompt(items, {"stories": []}, gold=False)
    elif arm == "c":
        for n in gold_lens.must_list(items):
            items[n]["_must"] = True
        prompt = nm._score_prompt(items, {"stories": []}, gold=True)
    else:
        prompt = gold_shadow.prompt([{"title": item["title"], "src": item["source"]} for item in items])
    try:
        return _parse(gemini_client.generate(prompt, role="score", grounded=False, timeout=90), len(items))
    except Exception as error:
        print(f"arm {arm} batch failed: {str(error)[:120]}", file=sys.stderr)
        return None


def replay_arms(items, call=run_arm):
    """{arm: [item or None per headline, or "failed"]}, same batches for every arm. Arms run batch by batch."""
    out = {arm: [] for arm in "abcd"}
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        for arm in "abcd":
            got = call(arm, batch)
            out[arm] += ["failed"] * len(batch) if got is None else [got.get(n) for n in range(len(batch))]
    return out


def _score(entry):
    if entry in (None, "failed"):
        return 0                      # not listed: under 4
    try:
        return int(entry.get("score") or 0)
    except (TypeError, ValueError):
        return 0


def compare(items, left, right, name_left, name_right, threshold):
    """Variability or drift between two score lists: same, mean difference, alert-bar crossings, listing changes."""
    pairs = [(item, l, r) for item, l, r in zip(items, left, right) if l is not None and r is not None]
    crossed = [(item, l, r) for item, l, r in pairs if (l >= threshold) != (r >= threshold)]
    listing = sum(1 for _, l, r in pairs if (l >= 4) != (r >= 4))
    both = [(l, r) for _, l, r in pairs if l >= 4 or r >= 4]
    return {"pair": f"{name_left} vs {name_right}", "n": len(pairs), "same": sum(1 for _, l, r in pairs if l == r),
            "mean_abs": round(sum(abs(l - r) for l, r in both) / len(both), 2) if both else None,
            "crossed": len(crossed), f"crossed_down_{name_right}": sum(1 for _, l, r in crossed if r < l),
            f"crossed_up_{name_right}": sum(1 for _, l, r in crossed if r > l),
            "crossed_rate": round(len(crossed) / len(pairs), 4) if pairs else None, "listing_changed": listing,
            "rows": [{"title": item["title"][:100], name_left: l, name_right: r} for item, l, r in crossed[:SAMPLE]]}


def replay_report(items, arms, threshold, at_once):
    """The four-arm report (no AI calls here, so it can be tested)."""
    report = {"mode": "replay", "since": SINCE, "until": UNTIL, "headlines": len(items), "batch": BATCH,
              "sets": dict(Counter(item["_set"] for item in items)), "failed_batches": {},
              "categories": _empty(), "latency": Counter(), "gold_relevance": Counter()}
    scores = {"hist": [item["_old"] for item in items]}
    for arm in "abc":
        report["failed_batches"][arm] = sum(1 for entry in arms[arm] if entry == "failed") // BATCH
        scores[arm] = [None if entry == "failed" else _score(entry) for entry in arms[arm]]
    report["listed"] = {arm: sum(1 for s in scores[arm] if s and s >= 4) for arm in "abc"}
    ab = compare(items, scores["a"], scores["b"], "a", "b", threshold)
    ac = compare(items, scores["a"], scores["c"], "a", "c", threshold)
    bc = compare(items, scores["b"], scores["c"], "b", "c", threshold)
    report["variability"] = {"a_vs_b": ab, "hist_vs_a": compare(items, scores["hist"], scores["a"], "hist", "a",
                                                                threshold),
                             "hist_vs_b": compare(items, scores["hist"], scores["b"], "hist", "b", threshold)}
    noise = ab["crossed_rate"] or 0
    drift_rate = ((ac["crossed_rate"] or 0) + (bc["crossed_rate"] or 0)) / 2
    report["drift"] = {"a_vs_c": ac, "b_vs_c": bc, "noise_crossed_rate": noise, "combined_crossed_rate":
                       round(drift_rate, 4), "excess_over_noise": round(drift_rate - noise, 4),
                       "excess_headlines": round((drift_rate - noise) * len(items), 1)}
    # gold verdict quality: arm d against the B48 score of arm a
    misses = []
    for item, entry, old in zip(items, arms["d"], scores["a"]):
        old = old or 0
        base = {"title": item["title"][:100], "b48": old, "hist": item["_old"]}
        if entry == "failed":
            _add(report, "failed", dict(base, why="gold-only call failed"))
            continue
        if entry is None:
            _add(report, "omitted", dict(base, why="no verdict in the gold-only answer"))
            continue
        value, verdict, why = gold_lens.decide(old, entry, item["title"], threshold)
        g, status, problem = gold_lens.check(entry)
        g = g or {}
        report["gold_relevance"][g.get("g") or status] += 1
        row = dict(base, g=g.get("g"), gs=g.get("gs"), p=g.get("p"), x=g.get("x"), why=why, problem=problem)
        if status in ("malformed", "missing"):
            row["raw"] = {k: entry.get(k) for k in ("g", "gs", "ch", "p", "x")}
        if verdict == "rescue" and g.get("g") == "U":
            row["uncertain_rescue"] = True
        _add(report, verdict, row)
        _latency(report, gold_lens.path(old, threshold, at_once), gold_lens.path(value, threshold, at_once))
        protected = gold_lens.protected_hit(item["title"]) or gold_lens.driver_hit(item["title"]) or g.get("p")
        if max(old, item["_old"]) >= threshold and protected and (g.get("g") == "C" or (g.get("gs") or 0) < 5):
            misses.append(row)
    report["protected_misses"] = {"n": len(misses), "rows": misses[:SAMPLE],
                                  "rule": "B48 (arm a or historical) 7+, protected or gold-driver subject, gold-only "
                                          "verdict C or gold score under 5 (shadow only: nothing was dropped)"}
    report["latency"] = dict(report["latency"])
    report["gold_relevance"] = dict(report["gold_relevance"])
    report["uncontrolled"] = [
        "sampling: the scoring model's default temperature (not set by the bot) - measured by arms a vs b",
        "story context: empty in every arm; the historical scores had the live open stories",
        "time: the model judged these headlines days later than they were first scored (hist vs a/b)",
        "batches: 25 headlines per call here; production calls held up to 40 different headlines",
        "model: the bot picks the scoring model at run time (listed per arm under cost); a mid-run model change "
        "would show there",
    ]
    return report


def replay():
    import gemini_usage
    import news_monitor as nm
    history = json.load(open("history_breaking.json"))
    news_log = json.load(open("news_log.json"))
    items = frozen_set(history, news_log)
    before = len(gemini_usage._calls)
    cost = {}
    arms = {arm: [] for arm in "abcd"}
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        for arm in "abcd":
            mark = len(gemini_usage._calls)
            got = run_arm(arm, batch)
            arms[arm] += ["failed"] * len(batch) if got is None else [got.get(n) for n in range(len(batch))]
            calls = gemini_usage._calls[mark:]
            block = cost.setdefault(arm, {"calls": 0, "prompt": 0, "answer": 0, "thinking": 0, "usd": 0.0,
                                          "models": Counter()})
            for c in calls:
                block["calls"] += 1
                for key in ("prompt", "answer", "thinking"):
                    block[key] += c.get(key) or 0
                block["usd"] += c.get("usd") or 0
                block["models"][c.get("model") or "?"] += 1
    report = replay_report(items, arms, nm.THRESHOLD, nm.NEW_STORY_ALERT)
    for block in cost.values():
        block["usd"] = round(block["usd"], 4)
        block["inr"] = round(block["usd"] * USD_INR, 2)
        block["models"] = dict(block["models"])
    report["cost"] = cost
    report["cost_total_inr"] = round(sum(b["inr"] for b in cost.values()), 2)
    report["ledger_calls"] = len(gemini_usage._calls) - before
    _write(report, "gold_replay_report.json")


# ---------------------------------------------------------------- shadow summary
def shadow_report(entries, counters, history, state=None):
    """The live picture from the shadow log and the counters (no AI call)."""
    report = {"mode": "shadow", "entries": len(entries), "categories": _empty(), "latency": Counter(),
              "lag_at_scoring": Counter(), "analysis_latency_min": {}, "gold_relevance": Counter()}
    first_pub = {}
    for entry in entries:
        verdict = entry.get("verdict")
        row = {k: entry.get(k) for k in ("t", "title", "old", "gs", "g", "p", "x", "why", "lag", "status", "problem",
                                         "why_in", "origin", "raw") if entry.get(k) is not None}
        if verdict == "rescue" and entry.get("g") == "U":
            row["uncertain_rescue"] = True
        _add(report, verdict, row)
        _latency(report, entry.get("path_old"), entry.get("path_new"))
        if entry.get("g"):
            report["gold_relevance"][entry["g"]] += 1
        if entry.get("lag") is not None:
            report["lag_at_scoring"][_bucket(entry["lag"])] += 1
        if entry.get("pub") and entry.get("title"):
            first_pub.setdefault(entry["title"], entry["pub"])
    since = min((entry["t"] for entry in entries if entry.get("t")), default=None)
    delays = []
    for record in history:
        if since and record.get("t", "") >= since and record.get("title", "")[:160] in first_pub:
            pub = datetime.fromisoformat(first_pub[record["title"][:160]])
            delays.append((datetime.fromisoformat(record["t"]) - pub).total_seconds() / 60)
    if delays:
        delays.sort()
        report["analysis_latency_min"] = {"n": len(delays), "median": round(delays[len(delays) // 2], 1),
                                          "p90": round(delays[int(len(delays) * 0.9)], 1), "max": round(delays[-1], 1)}
    total = Counter()
    for day in counters.values():
        total.update(day)
    report["categories"]["failed_requests"]["n"] = total.get("score.failed", 0) + total.get("shadow.failed", 0)
    report["production_isolation"] = {
        "note": "B49.2: production scores with the B48 prompt and B48 cap order; the shadow reads copies only",
        "shadow_calls": total.get("shadow.calls", 0), "shadow_failed": total.get("shadow.failed", 0),
        "shadow_failed_dropped": total.get("shadow.failed_dropped", 0),
        "shadow_budget_exhausted": total.get("shadow.budget_exhausted", 0),
        "shadow_waited_for_time": total.get("shadow.waited_for_time", 0), "shadow_error": total.get("shadow.error", 0),
        "buffer_dropped_old": total.get("shadow.dropped_old", 0),
        "queued": {k.split("_", 1)[1]: v for k, v in total.items() if k.startswith("shadow.queued_")},
        "sample_method": (state or {}).get("gold_shadow", {}).get("sample")}
    report["discovery_audit"] = {
        "b48_cut_at_cap": total.get("discovery.cut", 0), "b48_never_scored": total.get("discovery.aged_out", 0),
        "b48_never_scored_gold_drivers": total.get("discovery.aged_out_driver", 0),
        "gold_first_order_would_take": total.get("shadow.order_would_take", 0),
        "extra_candidates": total.get("discovery.extra_candidates", 0),
        "extra_scored": total.get("discovery.extra_scored", 0), "extra_waiting": total.get("discovery.extra_waiting", 0),
        "extra_listed": total.get("discovery.extra_listed", 0), "extra_alerts": total.get("discovery.extra_alerts", 0)}
    report["budget_audit"] = {k.split(".", 1)[1]: v for k, v in total.items() if k.startswith("budget.")}
    report["counters"] = counters
    report["latency"] = dict(report["latency"])
    report["lag_at_scoring"] = dict(report["lag_at_scoring"])
    report["gold_relevance"] = dict(report["gold_relevance"])
    return report


def _bucket(minutes):
    return "0-10" if minutes < 10 else "10-20" if minutes < 20 else "20-30" if minutes < 30 else "30+"


def shadow():
    entries = []
    if gold_lens.SHADOW.exists():
        for line in gold_lens.SHADOW.read_text().splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    state = json.load(open("news_seen.json")) if os.path.exists("news_seen.json") else {}
    counters = {day: {k: n for k, n in values.items()
                      if k.split(".")[0] in ("gold", "discovery", "baseline", "score", "shadow", "budget")}
                for day, values in (state.get("b44") or {}).get("days", {}).items()}
    history = json.load(open("history_breaking.json")) if os.path.exists("history_breaking.json") else []
    report = shadow_report(entries, counters, history, state)
    report["b49"] = state.get("b49")
    _write(report, "gold_shadow_report.json")


def _write(report, path):
    with open(path, "w") as handle:
        json.dump(report, handle, indent=1, default=str)
    print("B49_REPORT_BEGIN")
    print(json.dumps(report, default=str, separators=(",", ":")))
    print("B49_REPORT_END")


if __name__ == "__main__":
    shadow() if MODE == "shadow" else replay()
