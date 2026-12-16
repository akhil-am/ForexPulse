"""
Central data hub: owns the provider registry, builds the verified data block used in AI prompts,
cross-validates sources, writes the source-status file and the (public-domain only) snapshot.

Rules enforced here:
  * a failed provider contributes nothing; it is listed as unavailable, never replaced by made-up data
  * commercial providers (Twelve Data, Finnhub, FMP) are only ever held in memory for one run
  * only public-domain / open data (FRED, CFTC, EIA, GDELT trends) is cached in the repo snapshot
"""
import json
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from html import escape
from pathlib import Path

import assets
from botlog import get_logger

from .base import KEY_REQUIRED, now, redact
from .cftc import Cftc
from .eia import Eia
from .finnhub import Finnhub
from .fmp import Fmp
from .fred import Fred
from .gdelt import Gdelt, classify, dedupe_key
from .twelvedata import TwelveData
from .yahoo import Yahoo

log = get_logger("hub")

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


BASIS = Path("gold_basis.json")     # the recent futures-over-spot gap, to judge today's against
BASIS_KEEP = 40                     # observations retained, roughly two months of runs
BASIS_MIN = 8                       # below this there is no usable normal to compare against
BASIS_JUMP = 0.15                   # percentage points away from the usual gap that counts as wrong


def _basis_history(today):
    """
    The gold futures-over-spot gap, kept across runs so a change in it can be noticed.

    The gap itself is dull: it is carry, a few tenths of a percent, drifting with rates and the time
    left on the contract. What matters is that it is *stable*. A fixed tolerance has to be wide
    enough to allow the carry and is then far too wide to catch a bad price - the stuffed Yahoo
    close that read ten dollars low in December 2026 was a 0.26% error sitting comfortably inside a
    2% band. Against its own recent level it would have stood out at once.

    Returns the usual gap, or None while there is too little history to have one.
    """
    try:
        kept = [b for b in json.loads(BASIS.read_text()) if isinstance(b, (int, float))]
    except Exception:
        kept = []
    kept = kept[-(BASIS_KEEP - 1):] + [round(today, 4)]
    try:
        BASIS.write_text(json.dumps(kept))
    except Exception as error:
        log.info("could not keep the gold basis: %s", str(error)[:80])
    if len(kept) < BASIS_MIN:
        return None
    earlier = sorted(kept[:-1])
    return earlier[len(earlier) // 2]            # the median, so one bad run cannot move the bar


def validate_markets(results):
    """Cross-check independent market sources. Returns (lines, warnings)."""
    lines, warns = [], []
    y, t, fh = results.get("Yahoo Finance", {}), results.get("Twelve Data", {}), results.get("Finnhub", {}).get("quotes", {})
    yg, tg = (y.get("Gold") or {}).get("price"), (t.get("Gold spot (XAU/USD)") or {}).get("price")
    if yg and tg:
        d = (yg / tg - 1) * 100
        usual = _basis_history(d)
        when = f" [{_ago((y.get('Gold') or {}).get('ts'))} vs {_ago((t.get('Gold spot (XAU/USD)') or {}).get('ts'))}]"
        if abs(d) > 2.0:
            warns.append(f"Gold price sources disagree by {abs(d):.1f}% (Yahoo futures {n(yg)} vs Twelve Data spot {n(tg)}); "
                         "treat the gold level with caution")
        elif usual is not None and abs(d - usual) > BASIS_JUMP:
            warns.append(f"Gold futures-spot gap is {d:+.2f}% against a usual {usual:+.2f}% "
                         f"(Yahoo futures {n(yg)} vs Twelve Data spot {n(tg)}{when}); one of the two prices looks wrong")
        else:
            against = f", in line with its usual {usual:+.2f}%" if usual is not None else " (still building a baseline)"
            lines.append(f"Gold: Yahoo futures {n(yg)} vs Twelve Data spot {n(tg)}, gap {d:+.2f}%{against}{when}")
    elif yg:
        lines.append(f"Gold: Yahoo futures {n(yg)} (single source, no cross-check available)")
    if not assets.NASDAQ:
        return lines, warns                     # Nasdaq switched off (assets.py): nothing to cross-check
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


_BLOCK_HEADER = ("VERIFIED DATA BLOCK (fetched {when:%Y-%m-%d %H:%M} UTC). Every line names its source and as-of date. Use these "
                 "figures for the facts they cover; use web search only for what is missing; never invent numbers for sources "
                 "listed as unavailable.")

_MACRO_GROUPS = (
    ("US 2Y Treasury yield", "US 10Y Treasury yield", "10Y real yield (TIPS)", "2s10s curve", "Fed funds target (upper)"),
    ("CPI YoY", "Core CPI YoY", "PCE YoY", "Core PCE YoY"),
    ("Unemployment rate", "Nonfarm payrolls m/m", "Initial jobless claims", "Real GDP growth q/q SAAR",
     "St. Louis Fed financial stress index", "Chicago Fed NFCI"),
)
_POSITION_MARKETS = (("gold", "Gold"), ("nasdaq", "Nasdaq-100 mini"), ("oil", "WTI crude"))
_POSITION_GROUPS = (("managed money", "managed_money"), ("leveraged funds", "leveraged_funds"),
                    ("asset managers", "asset_managers"), ("commercial", "commercial"), ("non-commercial", "noncommercial"))
# label, divisor, unit, decimals
_ENERGY_ITEMS = (
    ("US crude oil stocks (ex-SPR)", 1000, "M bbl", 1), ("Cushing crude stocks", 1000, "M bbl", 1),
    ("US gasoline stocks", 1000, "M bbl", 1), ("US distillate stocks", 1000, "M bbl", 1),
    ("US crude production", 1000, "M b/d", 2), ("Refinery utilization", 1, "%", 1),
)


def _macro_section(fred, from_snapshot):
    """Rates, inflation, jobs and growth from FRED. Returns (lines, used)."""
    if not fred:
        return [], []

    def describe(label):
        item = fred.get(label)
        if not item:
            return None
        return f"{label} {n(item['value'], 2)}{item['unit']} (prev {n(item['prev'], 2)}; {item['date']})"

    lines = ["Rates and macro (FRED, official releases" + (", cached snapshot" if from_snapshot else "") + "):"]
    for group in _MACRO_GROUPS:
        described = [text for text in map(describe, group) if text]
        if described:
            lines.append("- " + "; ".join(described))
    return lines, [("FRED", max(item["date"] for item in fred.values()), "historical")]


def _describe_positions(label, group):
    if not group:
        return None
    trend = group["trend_12w"]
    rank = group["pct_rank_52w"] if group["pct_rank_52w"] is not None else "n/a"
    return (f"{label} net {n(group['net'], 0)} (long {n(group['long'], 0)}/short {n(group['short'], 0)}; "
            f"1w {sg(group['net_chg_1w'], 0)}, 4w {sg(group['net_chg_4w'], 0)}, 52w rank {rank}%, "
            f"12w {n(trend[0], 0)} to {n(trend[-1], 0)})")


def _positioning_section(cftc, focus):
    """CFTC weekly positioning for the markets in focus. Returns (lines, used)."""
    if not cftc:
        return [], []
    lines = ["Positioning (CFTC Commitments of Traders, weekly, futures only):"]
    for focus_name, market in _POSITION_MARKETS:
        data = cftc.get(market)
        if focus_name not in focus or not data:
            continue
        described = [_describe_positions(label, data.get(key)) for label, key in _POSITION_GROUPS]
        lines.append(f"- {market} (report {data.get('report_date', 'n/a')}, open interest {n(data.get('open_interest'), 0)}): "
                     + "; ".join(text for text in described if text))
    dates = [data["report_date"] for data in cftc.values() if data.get("report_date")]
    return lines, ([("CFTC COT", max(dates), "historical")] if dates else [])


def _energy_section(eia):
    """EIA weekly petroleum data. Returns (lines, used)."""
    if not eia:
        return [], []
    described = []
    for label, divisor, unit, decimals in _ENERGY_ITEMS:
        item = eia.get(label)
        if not item:
            continue
        weekly = sg((item["chg_1w"] or 0) / divisor, decimals) if item["chg_1w"] is not None else "n/a"
        described.append(f"{label} {n(item['value'] / divisor, decimals)}{unit} (w/w {weekly}, week ending {item['period']})")
    if not described:
        return [], []
    return (["Energy (EIA weekly petroleum data):", "- " + "; ".join(described)],
            [("EIA", max(item["period"] for item in eia.values()), "historical")])


def _market_section(results):
    """Price-source cross-checks. Returns (lines, used)."""
    used = []
    if results.get("Yahoo Finance"):
        used.append(("Yahoo Finance", "live", "live"))
    if results.get("Twelve Data"):
        used.append(("Twelve Data", "validation", "live"))
    checks, warnings = validate_markets(results)
    lines = []
    if checks or warnings:
        lines = ["Market data validation:"] + ["- " + text for text in checks] + ["- WARNING: " + text for text in warnings]
    return lines, used


def _news_section(results):
    """Deduplicated, classified headlines from GDELT and Finnhub. Returns (lines, used)."""
    articles, seen = [], set()
    for article in (results.get("GDELT", {}).get("articles") or []) + (results.get("Finnhub", {}).get("news") or []):
        key = dedupe_key(article["title"])
        if key in seen:
            continue
        seen.add(key)
        article["tags"] = article.get("tags") or classify(article["title"])
        articles.append(article)
    if not articles:
        return [], []
    articles.sort(key=lambda article: article["seen"], reverse=True)
    lines = ["Recent news (GDELT + Finnhub, deduplicated, newest first):"]
    for article in articles[:8]:
        tags = ", ".join(article["tags"]) or "general"
        lines.append(f"- [{tags}] {article['title'][:140]} ({article['domain']}, {_ago(article['seen'])})")
    used = [(name, "news", "live") for name in ("GDELT", "Finnhub") if results.get(name)]
    return lines, used


def _news_tone_section(results, snapshot):
    """GDELT tone and volume trends (live if fetched this run, otherwise from the snapshot)."""
    trend = (results.get("GDELT") or {}).get("trend") or (snapshot.get("GDELT") or {}).get("trend") or {}
    parts = []
    for topic, series in trend.items():
        tone, volume = series.get("tone"), series.get("volume")
        if not tone:
            continue
        text = f"{topic} tone {sg(tone['now'], 2)} vs {sg(tone['prior'], 2)} prior"
        if volume:
            text += f", volume {sg(volume['now'], 3)} vs {sg(volume['prior'], 3)}"
        parts.append(text)
    if not parts:
        return [], []
    return ["News tone and volume, last 24h vs prior 3 days (GDELT): " + "; ".join(parts)], []


def _earnings_section(results, focus):
    """Big-tech earnings in the next week (only when Nasdaq is in focus). Returns (lines, used)."""
    if "nasdaq" not in focus:
        return [], []
    sources = (("Finnhub", (results.get("Finnhub") or {}).get("earnings") or []),
               ("FMP", (results.get("Financial Modeling Prep") or {}).get("earnings") or []))
    entries, seen = [], set()
    for source, rows in sources:
        for row in rows:
            if (row["symbol"], row["date"]) not in seen:
                seen.add((row["symbol"], row["date"]))
                entries.append(f"{row['symbol']} {row['date']} (est EPS {n(row.get('eps_est'), 2)}, {source})")
    if not entries:
        return [], []
    return ["Big-tech earnings in the next 7 days: " + "; ".join(sorted(entries)[:8])], [("Earnings calendar", "7d", "live")]


def build_text(results, cached, focus, unavailable, snap):
    """Assemble the VERIFIED DATA BLOCK for the AI prompt. Returns (text, used), where used lists (source, as_of, mode)."""
    lines, used = [_BLOCK_HEADER.format(when=now())], []
    sections = (
        _macro_section(results.get("FRED"), "FRED" in cached),
        _positioning_section(results.get("CFTC COT"), focus),
        _energy_section(results.get("EIA")),
        _market_section(results),
        _news_section(results),
        _news_tone_section(results, snap),
        _earnings_section(results, focus),
    )
    for section_lines, section_used in sections:
        lines += section_lines
        used += section_used
    if unavailable:
        lines.append("UNAVAILABLE SOURCES (no data was received from these; do not guess their values): " + "; ".join(unavailable))
    return "\n".join(lines), used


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
        focus = assets.keep(list(focus))          # "nasdaq" only while it is followed
        results, cached, snap = gather(focus, timeout)
        unavail = unavailable_list(results, snap)
        text, used = build_text(results, cached, focus, unavail, snap)
        return text, used, unavail
    except Exception as ex:
        log.warning("data hub failed: %s", redact(ex)[:150])
        return "", [], []


def attribution(used):
    """One italic line naming the sources actually used (Telegram HTML), or '' when none."""
    if not used:
        return ""
    bits = [f"{name} ({asof})" for name, asof, _mode in used]
    return "<i>" + escape("Data: " + ", ".join(bits), quote=False) + "</i>"


# ---------------------------------------------------------------- full check (workflow) + status file
def check_all(write=True, timeout=300):
    """Really call every provider (full mode), then write source_status.json and the public-domain snapshot."""
    reg = registry()
    focus = assets.keep(["gold", "nasdaq", "oil"])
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
