"""
Offline comparison (free, no AI): replay recent headlines through the hourly engine's collector and scheduler and
compare with what the legacy pipeline did with the same headlines.

    python macro_compare.py [gold_shadow.jsonl]

Source: gold_shadow.jsonl (B49.2), which holds every headline the legacy scorer listed (score 4+), every gold-driver
headline and a reproducible 1-in-12 sample of the rest, with the legacy score ("old") and path ("path_old": now =
analysed at once, watch = waited for the market, note = kept as an update, none = dropped). It is a sample of the
feed, not all of it: counts are for these headlines only. Accuracy is not measured here: that needs the live trial.
"""
import json
import statistics
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import macro_hourly as mh

RUN_EVERY = timedelta(minutes=10)
READ_LAG = timedelta(minutes=5)       # the first monitor run after the hour (runs every 10 min): about 5 min on average


def _t(text):
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def replay(rows):
    rows = sorted(rows, key=lambda r: r["t"])
    state = mh.blank()
    by_run = {}
    for row in rows:
        by_run.setdefault(row["t"], []).append(row)
    meta = {}
    for when in sorted(by_run):
        now = _t(when)
        before = {i["id"] for i in state["buffer"]}
        raw = [{"source": r.get("src"), "title": r["title"], "link": "", "pub": _t(r["pub"])} for r in by_run[when]]
        mh.collect(state, raw, now)
        for item in state["buffer"]:
            if item["id"] not in before:
                meta[item["fp"]] = item
    return state, meta


def main(path="gold_shadow.jsonl"):
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    rows = [r for r in rows if r.get("title") and r.get("pub") and r.get("t")]
    state, meta = replay(rows)
    kept = {i["fp"]: i for i in state["buffer"]}
    counts = Counter()
    merged_examples, delay_new, delay_old, split = [], [], [], Counter()
    delay_now, added = [], []
    for row in rows:
        fp = mh.fingerprint(row["title"])
        legacy = row.get("path_old") or "unscored"
        pub, seen = _t(row["pub"]), _t(row["t"])
        if fp in kept:
            counts["retained"] += 1
            item = kept[fp]
            read = mh._slot_start(mh._slot(_t(item["collected"]))) + timedelta(hours=1) + READ_LAG
            delay_new.append((read - pub).total_seconds() / 60)
            split[legacy] += 1
            if legacy == "now":         # the same headlines, both ways: legacy analysed them about a minute after collection
                delay_old.append((seen - pub).total_seconds() / 60)
                delay_now.append((read - pub).total_seconds() / 60)
                added.append((read - seen).total_seconds() / 60)
        else:
            counts["merged (exact or near duplicate)"] += 1
            if (row.get("old") or 0) >= 7 and len(merged_examples) < 12:
                merged_examples.append(f"[{row.get('old')}/10, legacy {legacy}] {row['title'][:110]}")
    groups = Counter(i["cluster"] for i in state["buffer"])
    per_hour = Counter(mh._slot(_t(i["collected"])) for i in state["buffer"])
    out = {
        "headlines": len(rows), "window": [rows[0]["t"], rows[-1]["t"]] if rows else None,
        "retained": counts["retained"], "merged": counts["merged (exact or near duplicate)"],
        "excluded_by_hourly": 0,
        "story_groups": len(groups), "largest_group": groups.most_common(1)[0][1] if groups else 0,
        "protected": sum(1 for i in state["buffer"] if i.get("protect")),
        "per_hour_max": max(per_hour.values()) if per_hour else 0,
        "per_hour_median": statistics.median(per_hour.values()) if per_hour else 0,
        "legacy_paths_of_retained": dict(split),
        "legacy_dropped_or_noted": sum(1 for r in rows if (r.get("path_old") or "") in ("none", "note")),
        "delay_hourly_min": _spread(delay_new),
        "delay_legacy_now_min": _spread(delay_old),
        "delay_hourly_same_headlines_min": _spread(delay_now),
        "added_delay_same_headlines_min": _spread(added),
        "merged_high_score_examples": merged_examples,
    }
    print(json.dumps(out, indent=1))
    return out


def _spread(values):
    if not values:
        return None
    values = sorted(values)
    return {"median": round(statistics.median(values)), "p90": round(values[int(len(values) * 0.9) - 1]),
            "max": round(values[-1])}


if __name__ == "__main__":
    main(*sys.argv[1:])
