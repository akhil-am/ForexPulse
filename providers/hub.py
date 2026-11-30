"""
Central data hub: owns the provider registry, builds the verified data block used in AI prompts,
cross-validates sources, writes the source-status file and the (public-domain only) snapshot.

Rules enforced here:
  * a failed provider contributes nothing; it is listed as unavailable, never replaced by made-up data
  * commercial providers (Twelve Data, Finnhub, FMP) are only ever held in memory for one run
  * only public-domain / open data (FRED, CFTC, EIA, GDELT trends) is cached in the repo snapshot
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .base import CONNECTED, DELAYED, FAILED, KEY_REQUIRED, UNAVAILABLE, now, redact
from .cftc import Cftc
from .eia import Eia
from .finnhub import Finnhub
from .fmp import Fmp
from .fred import Fred
from .gdelt import Gdelt, classify, dedupe_key
from .twelvedata import TwelveData
from .yahoo import Yahoo

SNAPSHOT = Path("data_snapshot.json")
STATUS = Path("source_status.json")
SLOW = ("FRED", "CFTC COT", "EIA")                                   # official periodic data: served from the snapshot when fresh
FAST = ("Yahoo Finance", "Twelve Data", "Finnhub", "Financial Modeling Prep", "GDELT")   # fetched live at alert time
SNAPSHOT_MAX_AGE_H = 36
_REG = None


def registry():
    global _REG
    if _REG is None:
        _REG = [Yahoo(), Fred(), Cftc(), Gdelt(), TwelveData(), Finnhub(), Fmp(), Eia()]
    return _REG


def reset():
    global _REG
    _REG = None


def by_name():
    return {p.name: p for p in registry()}


def _load(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return {}


def load_snapshot():
    return _load(SNAPSHOT)


def has_data(data):
    """True only if a provider result holds at least one real value (an empty container is a failure, not data)."""
    if isinstance(data, dict):
        return any(has_data(v) for v in data.values())
    if isinstance(data, (list, tuple, set)):
        return len(data) > 0
    return data is not None


def _age_h(iso):
    try:
        return (now() - datetime.fromisoformat(iso)).total_seconds() / 3600
    except Exception:
        return 1e9


# ---------------------------------------------------------------- gathering
def _run(p, focus, full=False):
    try:
        return p.collect(focus=focus, full=full)
    except Exception as ex:
        p.record("collect", False, err=ex)
        return None


def gather(focus, timeout=25):
    """Fast providers live (in parallel), slow providers from a fresh snapshot or live. Returns (results, cached, snap)."""
    reg, snap = by_name(), load_snapshot()
    results, cached, jobs = {}, set(), {}
    fresh = bool(snap) and _age_h(snap.get("taken_at", "")) <= SNAPSHOT_MAX_AGE_H
    ex = ThreadPoolExecutor(max_workers=6)
    for n in FAST:
        if reg[n].has_key():
            jobs[n] = ex.submit(_run, reg[n], focus)
    for n in SLOW:
        if fresh and snap.get(n):
            results[n] = snap[n]
            cached.add(n)
        elif reg[n].has_key():
            jobs[n] = ex.submit(_run, reg[n], focus)
    done, _ = wait(list(jobs.values()), timeout=timeout)
    for n, f in jobs.items():
        if f in done:
            if has_data(f.result()):
                results[n] = f.result()
        else:
            reg[n].record("collect", False, err=TimeoutError(f"{n}: timed out after {timeout}s"))
    ex.shutdown(wait=False, cancel_futures=True)
    return results, cached, snap


# ---------------------------------------------------------------- formatting helpers
def n(x, d=1):
    return "n/a" if x is None else f"{x:,.{d}f}"


def sg(x, d=1):
    return "n/a" if x is None else f"{x:+,.{d}f}"


def _ago(iso):
    m = int(_age_h(iso) * 60)
    return f"{m}m ago" if m < 90 else f"{m // 60}h ago"


def validate_markets(results):
    """Cross-check independent market sources. Returns (lines, warnings)."""
    lines, warns = [], []
    y, t, fh = results.get("Yahoo Finance", {}), results.get("Twelve Data", {}), results.get("Finnhub", {}).get("quotes", {})
    yg, tg = (y.get("Gold") or {}).get("price"), (t.get("Gold spot (XAU/USD)") or {}).get("price")
    if yg and tg:
        d = abs(yg / tg - 1) * 100
        if d <= 2.0:
            lines.append(f"Gold: Yahoo futures {n(yg)} vs Twelve Data spot {n(tg)} differ {d:.2f}%, consistent (normal futures-spot basis)")
        else:
            warns.append(f"Gold price sources disagree by {d:.1f}% (Yahoo futures {n(yg)} vs Twelve Data spot {n(tg)}); treat the gold level with caution")
    elif yg:
        lines.append(f"Gold: Yahoo futures {n(yg)} (single source, no cross-check available)")
    yn = (y.get("Nasdaq") or {}).get("chg_24h_pct")
    qq = (t.get("Nasdaq-100 ETF (QQQ)") or {}).get("percent_change")
    qq = qq if qq is not None and qq == qq else (fh.get("QQQ") or {}).get("day_pct")
    if yn is not None and qq is not None:
        d = abs(yn - float(qq))
        if d <= 1.5:
            lines.append(f"Nasdaq: Yahoo NQ futures 24h {sg(yn, 2)}% vs QQQ session {sg(float(qq), 2)}%, consistent")
        else:
            warns.append(f"Nasdaq sources differ by {d:.1f} pts (NQ 24h {sg(yn, 2)}% vs QQQ {sg(float(qq), 2)}%); partly different time windows, check before relying on it")
    return lines, warns


def build_text(results, cached, focus, unavailable, snap):
    out, used = [], []
    head = (f"VERIFIED DATA BLOCK (fetched {now():%Y-%m-%d %H:%M} UTC). Every line names its source and as-of date. Use these figures for the facts they "
            "cover; use web search only for what is missing; never invent numbers for sources listed as unavailable.")
    out.append(head)

    fr = results.get("FRED")
    if fr:
        def it(label, d=2):
            x = fr.get(label)
            return None if not x else f"{label} {n(x['value'], d)}{x['unit']} (prev {n(x['prev'], d)}; {x['date']})"
        groups = [["US 2Y Treasury yield", "US 10Y Treasury yield", "10Y real yield (TIPS)", "2s10s curve", "Fed funds target (upper)"],
                  ["CPI YoY", "Core CPI YoY", "PCE YoY", "Core PCE YoY"],
                  ["Unemployment rate", "Nonfarm payrolls m/m", "Initial jobless claims", "Real GDP growth q/q SAAR",
                   "St. Louis Fed financial stress index", "Chicago Fed NFCI"]]
        out.append("Rates and macro (FRED, official releases" + (", cached snapshot" if "FRED" in cached else "") + "):")
        for g in groups:
            row = [s for s in (it(label) for label in g) if s]
            if row:
                out.append("- " + "; ".join(row))
        used.append(("FRED", max(x["date"] for x in fr.values()), "historical"))

    cf = results.get("CFTC COT")
    if cf:
        wanted = [m for f, m in (("gold", "Gold"), ("nasdaq", "Nasdaq-100 mini"), ("oil", "WTI crude")) if f in focus]
        out.append("Positioning (CFTC Commitments of Traders, weekly, futures only):")
        for m in wanted:
            d = cf.get(m)
            if not d:
                continue

            def g(label, k):
                x = d.get(k)
                if not x:
                    return None
                t12 = x["trend_12w"]
                return (f"{label} net {n(x['net'], 0)} (long {n(x['long'], 0)}/short {n(x['short'], 0)}; 1w {sg(x['net_chg_1w'], 0)}, "
                        f"4w {sg(x['net_chg_4w'], 0)}, 52w rank {x['pct_rank_52w'] if x['pct_rank_52w'] is not None else 'n/a'}%, "
                        f"12w {n(t12[0], 0)} to {n(t12[-1], 0)})")
            parts = [g("managed money", "managed_money"), g("leveraged funds", "leveraged_funds"), g("asset managers", "asset_managers"),
                     g("commercial", "commercial"), g("non-commercial", "noncommercial")]
            out.append(f"- {m} (report {d.get('report_date', 'n/a')}, open interest {n(d.get('open_interest'), 0)}): " + "; ".join(p for p in parts if p))
        dates = [x.get("report_date") for x in cf.values() if x.get("report_date")]
        if dates:
            used.append(("CFTC COT", max(dates), "historical"))

    ei = results.get("EIA")
    if ei:
        def e(label, scale=1000, unit="M bbl", d=1):
            x = ei.get(label)
            return None if not x else f"{label} {n(x['value'] / scale, d)}{unit} (w/w {sg((x['chg_1w'] or 0) / scale, d) if x['chg_1w'] is not None else 'n/a'}, week ending {x['period']})"
        row = [e("US crude oil stocks (ex-SPR)"), e("Cushing crude stocks"), e("US gasoline stocks"), e("US distillate stocks"),
               e("US crude production", 1000, "M b/d", 2), e("Refinery utilization", 1, "%", 1)]
        row = [r for r in row if r]
        if row:
            out.append("Energy (EIA weekly petroleum data):")
            out.append("- " + "; ".join(row))
            used.append(("EIA", max(x["period"] for x in ei.values()), "historical"))

    y = results.get("Yahoo Finance")
    if y:
        used.append(("Yahoo Finance", "live", "live"))
    t = results.get("Twelve Data")
    if t:
        used.append(("Twelve Data", "validation", "live"))
    vl, vw = validate_markets(results)
    if vl or vw:
        out.append("Market data validation:")
        out += ["- " + x for x in vl] + ["- WARNING: " + x for x in vw]

    arts, seen = [], set()
    for a in (results.get("GDELT", {}).get("articles") or []) + (results.get("Finnhub", {}).get("news") or []):
        k = dedupe_key(a["title"])
        if k in seen:
            continue
        seen.add(k)
        a["tags"] = a.get("tags") or classify(a["title"])
        arts.append(a)
    arts.sort(key=lambda a: a["seen"], reverse=True)
    if arts:
        out.append("Recent news (GDELT + Finnhub, deduplicated, newest first):")
        for a in arts[:8]:
            out.append(f"- [{', '.join(a['tags']) or 'general'}] {a['title'][:140]} ({a['domain']}, {_ago(a['seen'])})")
        if results.get("GDELT"):
            used.append(("GDELT", "news", "live"))
        if results.get("Finnhub"):
            used.append(("Finnhub", "news", "live"))
    trend = (results.get("GDELT") or {}).get("trend") or (snap.get("GDELT") or {}).get("trend") or {}
    tl = []
    for topic, tr in trend.items():
        tone, vol = tr.get("tone"), tr.get("volume")
        if tone:
            tl.append(f"{topic} tone {sg(tone['now'], 2)} vs {sg(tone['prior'], 2)} prior" + (f", volume {sg(vol['now'], 3)} vs {sg(vol['prior'], 3)}" if vol else ""))
    if tl:
        out.append("News tone and volume, last 24h vs prior 3 days (GDELT): " + "; ".join(tl))

    earn, seen_e = [], set()
    for src, lst in (("Finnhub", (results.get("Finnhub") or {}).get("earnings") or []), ("FMP", (results.get("Financial Modeling Prep") or {}).get("earnings") or [])):
        for r in lst:
            if (r["symbol"], r["date"]) not in seen_e:
                seen_e.add((r["symbol"], r["date"]))
                earn.append(f"{r['symbol']} {r['date']} (est EPS {n(r.get('eps_est'), 2)}, {src})")
    if earn and "nasdaq" in focus:
        out.append("Big-tech earnings in the next 7 days: " + "; ".join(sorted(earn)[:8]))
        used.append(("Earnings calendar", "7d", "live"))

    if unavailable:
        out.append("UNAVAILABLE SOURCES (no data was received from these; do not guess their values): " + "; ".join(unavailable))
    return "\n".join(out), used


def unavailable_list(results, snap):
    reg, last = by_name(), {p["name"]: p for p in (snap.get("providers") or [])}
    out = []
    for name, p in reg.items():
        if name in results and has_data(results[name]):
            partial = [f"{k}: {v['error']}" for k, v in p.endpoints.items() if not v["ok"] and v.get("error_kind") != "plan"]
            if partial and p.has_key():
                out.append(f"{name} (partial) - {redact(partial[0])[:100]}")
            continue
        if not p.has_key():
            out.append(f"{name} - API KEY REQUIRED ({p.env})")
            continue
        errs = [v["error"] for v in p.endpoints.values() if not v["ok"] and v.get("error")]
        if errs:
            out.append(f"{name} - {redact(errs[0])[:110]}")
        elif last.get(name):
            out.append(f"{name} - {last[name]['status']} at last check")
        else:
            out.append(f"{name} - no data")
    return out


def context(focus=("gold", "nasdaq", "oil"), timeout=25):
    """(text for the AI prompt, [(source, as_of, mode)], [unavailable]). Never raises; returns empty on failure."""
    try:
        focus = list(focus)
        results, cached, snap = gather(focus, timeout)
        unavail = unavailable_list(results, snap)
        text, used = build_text(results, cached, focus, unavail, snap)
        return text, used, unavail
    except Exception as ex:
        print("data hub failed:", redact(ex)[:150])
        return "", [], []


def attribution(used):
    if not used:
        return ""
    bits = []
    for name, asof, mode in used:
        bits.append(f"{name} ({asof})" if asof not in ("live", "news", "validation", "7d") else f"{name} ({asof if asof != 'live' else 'live'})")
    return "\n\nData: " + ", ".join(bits)


# ---------------------------------------------------------------- full check (workflow) + status file
def check_all(write=True, timeout=300):
    """Really call every provider (full mode), then write source_status.json and the public-domain snapshot."""
    reg = registry()
    focus = ["gold", "nasdaq", "oil"]
    ex = ThreadPoolExecutor(max_workers=8)
    jobs = {p.name: ex.submit(_run, p, focus, True) for p in reg if p.has_key()}
    done, _ = wait(list(jobs.values()), timeout=timeout)
    results = {nm: f.result() for nm, f in jobs.items() if f in done and has_data(f.result())}
    for nm, f in jobs.items():
        if f not in done:
            by_name()[nm].record("collect", False, err=TimeoutError(f"{nm}: check timed out"))
    ex.shutdown(wait=False, cancel_futures=True)
    status = {"generated_at": now().isoformat(), "providers": [p.to_dict() for p in reg]}
    if write:
        snap = {"taken_at": now().isoformat(), "providers": status["providers"]}
        for nm in SLOW:
            if results.get(nm):
                snap[nm] = results[nm]
        if results.get("GDELT"):
            snap["GDELT"] = {"trend": results["GDELT"].get("trend", {})}   # tone/volume only; articles are not stored
        SNAPSHOT.write_text(json.dumps(snap, indent=1))
        STATUS.write_text(json.dumps(status, indent=1))
    return results, status


def status_text():
    st = _load(STATUS)
    if not st:
        return "No source status yet. Run the Data Sources Check workflow."
    lines = [f"DATA SOURCES (checked {st['generated_at'][:16]} UTC)"]
    for p in st["providers"]:
        extra = f" | add secret {p['key_env']}" if p["status"] == KEY_REQUIRED else ""
        lines.append(f"{p['name']}: {p['status']} ({p['mode']}){extra}")
    return "\n".join(lines)
