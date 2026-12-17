"""
Gemini usage and estimated cost: one record per call, kept per job, so ForexPulse can show what costs what.

Every call through gemini_client.generate() is recorded with: when, purpose (found from the code that
asked - no caller has to say), model, input tokens, how many of them came from Gemini's cache, answer
tokens, thinking tokens, Google Search queries, attempts (retries and model fallbacks), response time,
and the ESTIMATED cost from gemini_prices.json. Cached input is priced at the cached rate and thinking
at the output rate, each counted once. Actual billing is in Google AI Studio; these are estimates.

Each job writes its own file, usage/<script>.json (news_monitor.json, news_analysis.json), when it ends:
one writer per file. Totals across jobs come from reading all of them.

Budgets are optional and off unless set as repo variables (all in rupees):
  GEMINI_BUDGET_DAY, GEMINI_BUDGET_MONTH   the daily and monthly budget
  GEMINI_BUDGET_WARN                       share of a budget that counts as "warning" (default 0.8)
  GEMINI_BUDGET_HARD                       "on": no Gemini call once a budget is used up (default off)
Reaching a budget, or its warning level, is information only (shown on the Record tab): nothing is held
back. Only a hard limit stops Gemini calls - every one - and says so in the log; never silently.

Run "python gemini_usage.py" for a cost report by purpose.
"""
import atexit
import inspect
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botlog import get_logger

log = get_logger("usage")

IST = timezone(timedelta(hours=5, minutes=30))   # days and months are counted in Indian time (the budget's day)
DIR = Path("usage")
PRICES = Path(__file__).with_name("gemini_prices.json")    # found wherever the job runs from
DAYS_KEPT = 92
CALLS_KEPT = 300
SKIP_FRAMES = {"gemini", "gemini_view", "<lambda>", "ensure_format", "_try_ai", "generate", "ask", "analyse", "technical"}
PURPOSES = {                         # code location -> plain name; anything else keeps its code location
    "news_monitor.score": "headline scoring", "news_monitor._analyse": "breaking news analysis",
    "news_monitor.scan_price_shocks": "price shock analysis", "news_analysis.get_actual": "actual value lookup",
    "news_analysis.web_actuals": "actual value lookup",
    "gold_shadow.judge": "gold shadow verdicts (B49.2)",
    "gold_replay.run_arm": "B49 replay (one-off)",
    "news_analysis._reassess_late": "post-release reassessment (late figures)",
    "news_analysis._send_pre_release": "pre-release analysis", "news_analysis._post_release_step": "post-release analysis",
    "macro_hourly._hourly_call": "hourly macro", "macro_hourly._release_call": "release macro",
    "macro_hourly._retry_call": "macro retry",
    "chart_read": "technical view", "daily_bias": "day view", "weekly_preview": "week ahead",
    "healthcheck": "health check", "backfill_history": "backfill", "chart_bench": "technical benchmark (paid test)",
}
_calls = []
_flushing = False


def job():
    return Path(sys.argv[0] or "python").stem or "python"


def _path(name=None):
    return DIR / f"{name or job()}.json"


def prices():
    try:
        return json.loads(PRICES.read_text())
    except Exception:
        return {"usd_inr": 86.0, "cached_share": 0.10, "models": []}


def price_for(model, when):
    """(input, output) dollars per million tokens for this model on this date, or None if not in the table."""
    rows = [m for m in prices().get("models", []) if m["match"] in (model or "") and m["from"] <= when.date().isoformat()]
    if not rows:
        return None
    best = max(rows, key=lambda m: (len(m["match"]), m["from"]))
    return best["input"], best["output"]


def estimate(model, used, when):
    """Estimated dollars for one call. Cached tokens are part of the input count, billed at the cached share."""
    price = price_for(model, when)
    if not price:
        return None
    share = prices().get("cached_share", 0.10)
    prompt, cached = int(used.get("prompt") or 0), int(used.get("cached") or 0)
    cached = min(cached, prompt)
    out = int(used.get("answer") or 0) + int(used.get("thinking") or 0)
    return round(((prompt - cached) * price[0] + cached * price[0] * share + out * price[1]) / 1e6, 6)


def purpose():
    """Who asked: the first frame outside the Gemini plumbing, with "reformat" when it was a format retry."""
    reformat, found = False, None
    for frame in inspect.stack(0)[2:]:
        module = Path(frame.filename).stem
        if frame.function == "ensure_format":
            reformat = True
        if module in ("gemini_client", "gemini_usage") or frame.function in SKIP_FRAMES:
            continue
        found = f"{module}.{frame.function}"
        break
    found = found or "unknown"
    name = PURPOSES.get(found) or PURPOSES.get(found.split(".")[0]) or found
    return name + (" (reformat)" if reformat else "")


def record(model, used, grounded, attempts, ok=True, searches=0, why=None):
    """Note one call (kept in memory, written when the job ends)."""
    global _flushing
    now = datetime.now(timezone.utc)
    entry = {"t": now.isoformat(timespec="seconds"), "day": now.astimezone(IST).date().isoformat(), "purpose": why or purpose(), "model": model, "ok": ok,
             "prompt": int(used.get("prompt") or 0), "cached": int(used.get("cached") or 0),
             "answer": int(used.get("answer") or 0), "thinking": int(used.get("thinking") or 0),
             "seconds": used.get("seconds"), "grounded": bool(grounded), "searches": int(searches or 0),
             "attempts": attempts, "usd": estimate(model, used, now) if ok else 0.0}
    _calls.append(entry)
    if not _flushing:
        _flushing = True
        atexit.register(flush)
    return entry


def flush():
    """Add this run's calls to the job's file: daily totals by purpose, and the latest calls in detail."""
    if not _calls:
        return
    try:
        DIR.mkdir(exist_ok=True)
        try:
            stored = json.loads(_path().read_text())
        except Exception:
            stored = {}
        days = stored.get("days", {})
        for c in _calls:
            day = days.setdefault(c["day"], {}).setdefault(c["purpose"], {
                "calls": 0, "failed": 0, "prompt": 0, "cached": 0, "answer": 0, "thinking": 0, "searches": 0,
                "retries": 0, "usd": 0.0, "seconds": 0.0})
            day["calls"] += 1
            day["failed"] += 0 if c["ok"] else 1
            for k in ("prompt", "cached", "answer", "thinking", "searches"):
                day[k] += c[k]
            day["retries"] += max(0, int(c["attempts"] or 1) - 1)
            day["usd"] = round(day["usd"] + (c["usd"] or 0.0), 6)
            day["seconds"] = round(day["seconds"] + float(c["seconds"] or 0.0), 1)
        cutoff = (datetime.now(IST) - timedelta(days=DAYS_KEPT)).date().isoformat()
        stored = {"job": job(), "days": {d: v for d, v in sorted(days.items()) if d >= cutoff},
                  "calls": (stored.get("calls", []) + _calls)[-CALLS_KEPT:]}
        tmp = _path().with_name(_path().name + ".tmp")      # whole or not at all
        tmp.write_text(json.dumps(stored, indent=1))
        tmp.replace(_path())
        _calls.clear()
    except Exception as error:
        log.warning("usage not saved: %s", str(error)[:120])


def _all_days():
    """Daily totals by purpose across every job's file, with this run's unsaved calls added."""
    merged = {}
    for f in sorted(DIR.glob("*.json")) if DIR.exists() else []:
        if f.stem == job():
            continue
        try:
            for day, purposes in json.loads(f.read_text()).get("days", {}).items():
                for name, v in purposes.items():
                    merged.setdefault(day, {}).setdefault(name, []).append(v)
        except Exception:
            continue
    own = {}
    try:
        own = json.loads(_path().read_text()).get("days", {})
    except Exception:
        pass
    for day, purposes in own.items():
        for name, v in purposes.items():
            merged.setdefault(day, {}).setdefault(name, []).append(v)
    for c in _calls:
        merged.setdefault(c["day"], {}).setdefault(c["purpose"], []).append(
            {"calls": 1, "usd": c["usd"] or 0.0, "prompt": c["prompt"], "cached": c["cached"], "answer": c["answer"],
             "thinking": c["thinking"], "failed": 0 if c["ok"] else 1, "retries": max(0, int(c["attempts"] or 1) - 1),
             "searches": c["searches"], "seconds": float(c["seconds"] or 0.0)})
    return merged


def summary(now=None):
    """Spend today and this month (estimated), by purpose, in dollars and rupees, with cache and thinking shares."""
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    rate = prices().get("usd_inr", 86.0)
    days = _all_days()
    today, month = now.date().isoformat(), now.strftime("%Y-%m")

    def total(keep):
        by = {}
        for day, purposes in days.items():
            if keep(day):
                for name, rows in purposes.items():
                    t = by.setdefault(name, {"calls": 0, "usd": 0.0, "prompt": 0, "cached": 0, "answer": 0, "thinking": 0,
                                             "failed": 0, "retries": 0, "searches": 0})
                    for v in rows:
                        for k in t:
                            t[k] += v.get(k, 0) or 0
        usd = sum(v["usd"] for v in by.values())
        prompt = sum(v["prompt"] for v in by.values())
        return {"usd": round(usd, 4), "inr": round(usd * rate, 2), "calls": sum(v["calls"] for v in by.values()),
                "cache_share": round(sum(v["cached"] for v in by.values()) / prompt, 2) if prompt else None,
                "by_purpose": {k: {**v, "usd": round(v["usd"], 4), "inr": round(v["usd"] * rate, 2)}
                               for k, v in sorted(by.items(), key=lambda kv: -kv[1]["usd"])}}

    return {"today": total(lambda d: d == today), "month": total(lambda d: d.startswith(month)), "usd_inr": rate,
            "budget": budget(now)}


def _rupees(name):
    try:
        value = float(os.environ.get(name, "") or 0)
        return value if value > 0 else None
    except ValueError:
        return None


def budget(now=None):
    """The configured budgets and where spending stands against them. Without budgets: tracking only."""
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    rate = prices().get("usd_inr", 86.0)
    day_limit, month_limit = _rupees("GEMINI_BUDGET_DAY"), _rupees("GEMINI_BUDGET_MONTH")
    try:
        warn = float(os.environ.get("GEMINI_BUDGET_WARN", "") or 0.8)
    except ValueError:
        warn = 0.8
    hard = (os.environ.get("GEMINI_BUDGET_HARD") or "").strip().lower() in ("on", "1", "true", "yes")
    if not day_limit and not month_limit:
        return {"set": False, "state": "tracking only", "hard": hard}
    days = _all_days()
    spent = lambda keep: sum(v.get("usd", 0) or 0 for d, p in days.items() if keep(d) for rows in p.values() for v in rows) * rate
    day_inr, month_inr = spent(lambda d: d == now.date().isoformat()), spent(lambda d: d.startswith(now.strftime("%Y-%m")))
    shares = [s for s in ((day_inr / day_limit) if day_limit else None, (month_inr / month_limit) if month_limit else None)
              if s is not None]
    worst = max(shares) if shares else 0
    state = "over" if worst >= 1 else "warning" if worst >= warn else "ok"
    return {"set": True, "state": state, "hard": hard, "day_inr": round(day_inr, 2), "day_limit": day_limit,
            "month_inr": round(month_inr, 2), "month_limit": month_limit, "warn": warn}


def check_hard():
    """Raise before a call when a hard budget is configured and used up. Says so; never skips silently."""
    b = budget()
    if b.get("hard") and b.get("state") == "over":
        message = (f"Gemini hard budget reached: today Rs {b.get('day_inr')} of {b.get('day_limit')}, "
                   f"month Rs {b.get('month_inr')} of {b.get('month_limit')} - no call made")
        log.warning(message)
        raise RuntimeError(message)


def report(now=None):
    s = summary(now)
    lines = [f"Gemini usage (ESTIMATED from gemini_prices.json; billing is in AI Studio), Rs {s['usd_inr']}/USD"]
    for label in ("today", "month"):
        t = s[label]
        lines.append(f"\n{label.upper()}: Rs {t['inr']} (${t['usd']}), {t['calls']} calls, "
                     f"cached share of input {t['cache_share'] if t['cache_share'] is not None else 'n/a'}")
        for name, v in t["by_purpose"].items():
            lines.append(f"  {name:32} {v['calls']:4} calls  Rs {v['inr']:8.2f}  in {v['prompt']:>9,} (cached {v['cached']:>9,})"
                         f"  out {v['answer']:>7,} + thinking {v['thinking']:>7,}  retries {v['retries']}  failed {v['failed']}"
                         f"  searches {v['searches']}")
    b = s["budget"]
    lines.append(f"\nBudget: {b['state']}" + (f" (today Rs {b['day_inr']} / {b['day_limit']}, month Rs {b['month_inr']} / "
                                               f"{b['month_limit']}, hard {'on' if b['hard'] else 'off'})" if b.get("set") else ""))
    return "\n".join(lines)


if __name__ == "__main__":
    print(report())
