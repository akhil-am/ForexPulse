"""
B49 validation reports. Two modes (Actions -> B49 gold replay, input "mode"):

replay (default, about Rs 2-8): re-score past headlines with the gold-first scorer and report what it would do.
  Two sets, both from the repo's own records:
    1. the breaking-news headlines that WERE analysed (history_breaking.json);
    2. the headlines that were noted but NOT analysed (news_log.json).
  Each headline is scored by the production scorer (news_monitor.score: the same prompt, the same flash-lite call,
  "!" marks included), in batches, with no open stories (so "story", "new_fact" and "change" are not judged here -
  the B44 rules are replayed separately). The "old" score is the one the headline had AT THE TIME: a genuine B48
  score from the B48 prompt. The rescored any-market score from the B49 prompt is reported against it as "drift",
  which measures how much the gold instructions move the any-market score itself (shadow mode compares two scores
  from ONE B49 call, so both can be influenced; the live hourly B48 baseline sample measures the same thing).

shadow (free, no AI call): summarise gold_shadow.jsonl and the B49 counters in news_seen.json, and join the shadow
  log with history_breaking.json for the real analysis latency (publication -> analysis).

Both write one report with the same categories (gold_replay_report.json / gold_shadow_report.json):
  confirmed_irrelevant_exclusions, relevant_but_downgraded, protected_overrides, uncertain, malformed (missing,
  malformed, contradictory), potential_rescues (uncertain ones marked), omitted_by_new_scorer, failed_requests,
  and the latency side: how many would move from "now" to "watch" (up to an hour later) or out of analysis.
Unlisted headlines are never counted as irrelevant: they are "omitted", reported apart.

What the replay cannot show: recall on headlines the old scorer rejected outright - they were never stored (the
shadow log and the baseline sample collect those from now on). Prices after the headline are not used.
"""
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

import gold_lens

BATCH = 25
SINCE = os.environ.get("REPLAY_SINCE") or "2026-12-10"
MODE = (os.environ.get("REPLAY_MODE") or "replay").strip().lower()
SAMPLE = 25            # rows kept per category in the report (counts are always complete)

CATEGORY = {           # gold_lens.decide verdict -> report category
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
    """The latency side: what the new value does to the time to analysis."""
    if path_old and path_new and path_old != path_new:
        report["latency"][f"{path_old}->{path_new}"] += 1


# ---------------------------------------------------------------- replay
def _items(rows):
    out = []
    for row in rows:
        pub = datetime.fromisoformat(row["t"]) if row.get("t") else datetime.now(timezone.utc)
        out.append({"title": row["title"], "source": row.get("source") or "", "pub": pub, "_old": int(row.get("score") or 0),
                    "_gold_call": (row.get("bias") or {}).get("Gold"), "_set": row["_set"]})
    return out


def rescore(items):
    """[(item, scorer info or None)] in BATCH-sized calls of the production scorer."""
    import news_monitor as nm
    out = []
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        try:
            scored = nm.score(batch, {"stories": []})
        except Exception as error:                 # a failed batch is reported, never filled in
            print(f"batch {start // BATCH + 1} failed: {str(error)[:120]}", file=sys.stderr)
            scored = None
            for item in batch:
                item["_failed"] = True
        by_id = {s["id"]: s for s in scored or [] if isinstance(s, dict) and isinstance(s.get("id"), int)}
        out += [(item, by_id.get(i) if scored is not None else None) for i, item in enumerate(batch)]
    return out


def replay_report(rows):
    """The report for [(item, scorer info or None)]; separate from the calls so it can be tested."""
    import news_monitor as nm
    report = {"mode": "replay", "since": SINCE, "batch": BATCH, "scored": len(rows), "sets": {},
              "categories": _empty(), "latency": Counter(), "neutral_gold_calls": Counter(),
              "drift": {"n": 0, "abs_sum": 0, "same": 0, "crossed_up": 0, "crossed_down": 0, "rows": []}}
    for item, info in rows:
        name = item["_set"]
        sets = report["sets"].setdefault(name, Counter())
        sets["n"] += 1
        old = item["_old"]
        base = {"set": name, "title": item["title"], "old": old}
        if info is None:
            if item.get("_failed"):
                _add(report, "failed", dict(base, why="scoring call failed"))
                sets["failed"] += 1
            else:          # not listed now: under 4 on both scores, NOT a confirmed "irrelevant"
                _add(report, "omitted", dict(base, why="not listed by the B49 scorer", must=bool(item.get("_must"))))
                sets["omitted"] += 1
                _latency(report, gold_lens.path(old, nm.THRESHOLD, nm.NEW_STORY_ALERT), "none")
            continue
        value, verdict, why = gold_lens.decide(old, info, item["title"], nm.THRESHOLD)
        g, status, problem = gold_lens.check(info)
        g = g or {}
        sets[verdict] += 1
        sets["rel_" + (g.get("g") or status)] += 1
        row = dict(base, rescored=info.get("score"), g=g.get("g"), gs=g.get("gs"), ch=g.get("ch"), p=g.get("p"),
                   x=g.get("x"), why=why, problem=problem, gold_call_then=item["_gold_call"])
        if verdict == "rescue" and g.get("g") == "U":
            row["uncertain_rescue"] = True
        _add(report, verdict, row)
        _latency(report, gold_lens.path(old, nm.THRESHOLD, nm.NEW_STORY_ALERT),
                 gold_lens.path(value, nm.THRESHOLD, nm.NEW_STORY_ALERT))
        if name == "analysed" and item["_gold_call"] in (None, "flat"):
            report["neutral_gold_calls"][f"{g.get('g') or status}:{verdict}"] += 1
        try:                                        # prompt drift: B49-prompt any-market score vs the B48 one
            new = int(info.get("score") or 0)
        except (TypeError, ValueError):
            continue
        drift = report["drift"]
        drift["n"] += 1
        drift["abs_sum"] += abs(new - old)
        drift["same"] += new == old
        if (old >= nm.THRESHOLD) != (new >= nm.THRESHOLD):
            drift["crossed_up" if new > old else "crossed_down"] += 1
            if len(drift["rows"]) < SAMPLE:
                drift["rows"].append({"title": item["title"], "b48": old, "b49_prompt": new})
    drift = report["drift"]
    drift["mean_abs"] = round(drift.pop("abs_sum") / drift["n"], 2) if drift["n"] else None
    return report


def replay():
    if not gold_lens.SCORING:
        sys.exit("GOLD_SCORING is off: there is no gold verdict to replay")
    analysed = [dict(r, _set="analysed") for r in json.load(open("history_breaking.json"))
                if not r.get("backfill") and r.get("t", "") >= SINCE and r.get("source") != "price"]
    noted = [dict(r, _set="noted") for r in json.load(open("news_log.json")) if r.get("t", "") >= SINCE]
    report = replay_report(rescore(_items(analysed + noted)))
    usage = {}
    try:                                            # this run's own calls, from the usage ledger in memory
        import gemini_usage
        mine = [c for c in gemini_usage._calls if c.get("purpose") == "headline scoring"]
        usage = {"calls": len(mine), "prompt": sum(c.get("prompt", 0) for c in mine),
                 "answer": sum(c.get("answer", 0) for c in mine), "usd": round(sum(c.get("usd", 0) for c in mine), 4)}
    except Exception as error:
        usage = {"unavailable": str(error)[:80]}
    report["cost_of_this_replay"] = usage
    _write(report, "gold_replay_report.json")


# ---------------------------------------------------------------- shadow summary
def shadow_report(entries, counters, history):
    """The shadow log, the day counters and the analysed headlines -> the same categories, plus real latency."""
    report = {"mode": "shadow", "entries": len(entries), "categories": _empty(), "latency": Counter(),
              "lag_at_scoring": Counter(), "analysis_latency_min": {}, "counters": counters}
    first_pub = {}
    for entry in entries:
        verdict = entry.get("verdict")
        row = {k: entry.get(k) for k in ("t", "title", "old", "gs", "g", "p", "x", "why", "lag", "status", "problem")
               if entry.get(k) is not None}
        if verdict == "rescue" and entry.get("g") == "U":
            row["uncertain_rescue"] = True
        _add(report, verdict, row)
        _latency(report, entry.get("path_old"), entry.get("path_new"))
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
    report["categories"]["failed_requests"]["n"] = sum(n for day in counters.values() for k, n in day.items()
                                                       if k == "score.failed")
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
    counters = {day: {k: n for k, n in values.items() if k.split(".")[0] in ("gold", "discovery", "baseline", "score")}
                for day, values in (state.get("b44") or {}).get("days", {}).items()}
    history = json.load(open("history_breaking.json")) if os.path.exists("history_breaking.json") else []
    report = shadow_report(entries, counters, history)
    report["b49"] = state.get("b49")
    _write(report, "gold_shadow_report.json")


def _write(report, path):
    report["latency"] = dict(report["latency"])
    for key in ("neutral_gold_calls", "lag_at_scoring"):
        if key in report:
            report[key] = dict(report[key])
    report["sets"] = {name: dict(values) for name, values in report.get("sets", {}).items()}
    json.dump(report, open(path, "w"), indent=1)
    print(json.dumps({name: block["n"] for name, block in report["categories"].items()}, indent=1))
    print(json.dumps({k: report[k] for k in ("latency", "drift", "analysis_latency_min", "lag_at_scoring",
                                             "cost_of_this_replay") if k in report}, indent=1, default=str))


if __name__ == "__main__":
    shadow() if MODE == "shadow" else replay()
