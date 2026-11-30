"""
One-time backfill of the bot's memory with ~3 years of history.

For each past high-impact USD release (CPI, Core CPI, NFP, unemployment, Core PCE, GDP, retail sales, FOMC)
and a list of major market shocks, it records the result and how Gold, Nasdaq, Oil, DXY and the US 10Y yield
reacted (daily closes: event day, next day, 5 trading days after).

Sources (all free):
  FRED/ALFRED  - release dates and first-release values   (FRED_API_KEY, free at fred.stlouisfed.org)
  Yahoo Finance - daily prices                             (yfinance)
  Gemini + search (optional) - consensus forecasts          (GEMINI_API_KEY); only kept when the
                              'actual' it reports matches FRED, otherwise the forecast is dropped.

Run it from the 'Backfill History' workflow. Safe to re-run: old backfilled rows are replaced, live rows kept.
"""
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

import bot_memory as mem

FRED_KEY = os.environ["FRED_API_KEY"]
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
YEARS = int(os.environ.get("BACKFILL_YEARS", "3"))
ET = ZoneInfo("America/New_York")
TODAY = date.today()
START = TODAY - timedelta(days=365 * YEARS)

# title = ForexFactory's event name (so live events match the stored history)
INDICATORS = [
    {"title": "CPI m/m", "series": "CPIAUCSL", "calc": "pct", "vintage": False, "desc": "percent month-on-month", "tol": 0.06},
    {"title": "Core CPI m/m", "series": "CPILFESL", "calc": "pct", "vintage": False, "desc": "percent month-on-month", "tol": 0.06},
    {"title": "Non-Farm Employment Change", "series": "PAYEMS", "calc": "chg", "vintage": True, "desc": "thousands of jobs added", "tol": 15},
    {"title": "Unemployment Rate", "series": "UNRATE", "calc": "lin", "vintage": False, "desc": "percent", "tol": 0.11},
    {"title": "Core PCE Price Index m/m", "series": "PCEPILFE", "calc": "pct", "vintage": True, "desc": "percent month-on-month", "tol": 0.06},
    {"title": "Advance GDP q/q", "series": "A191RL1Q225SBEA", "calc": "lin", "vintage": False, "desc": "percent, annualised quarterly growth", "tol": 0.15, "quarterly": True},
    {"title": "Retail Sales m/m", "series": "RSAFS", "calc": "pct", "vintage": True, "desc": "percent month-on-month", "tol": 0.11},
    {"title": "PPI m/m", "series": "PPIFIS", "calc": "pct", "vintage": True, "desc": "percent month-on-month", "tol": 0.11},
    {"title": "Core PPI m/m", "series": "PPICPE", "calc": "pct", "vintage": True, "desc": "percent month-on-month", "tol": 0.11},
    {"title": "Unemployment Claims", "series": "ICSA", "calc": "lin", "vintage": False, "scale": 0.001, "fmt": "K",
     "desc": "thousands", "tol": 5, "no_forecast": True},  # weekly: forecasts skipped (too many lookups)
]

# FOMC decision days (statement at 2pm ET). Dec 2026 is in the future, so it is skipped automatically.
FOMC = """2023-11-01 2023-12-13 2024-01-31 2024-03-20 2024-05-01 2024-06-12 2024-07-31 2024-09-18 2024-11-07 2024-12-18
2025-01-29 2025-03-19 2025-05-07 2025-06-18 2025-07-30 2025-09-17 2025-10-29 2025-12-10
2026-01-28 2026-03-18 2026-04-29 2026-06-17 2026-07-29 2026-09-16 2026-10-28 2026-12-09""".split()

# Major non-scheduled shocks (first trading day that priced the news). Extend this list freely.
SHOCKS = [
    ("2023-03-13", "Silicon Valley Bank collapse, US banking stress"),
    ("2023-10-09", "Hamas attack on Israel, Middle East war begins"),
    ("2024-04-15", "Iran drone and missile attack on Israel"),
    ("2024-08-05", "Global selloff, yen carry-trade unwind"),
    ("2024-10-01", "Iran missile attack on Israel, oil supply fears"),
    ("2024-11-06", "US election: Trump wins presidency"),
    ("2025-01-27", "DeepSeek AI model triggers tech selloff"),
    ("2025-04-03", "Trump reciprocal tariffs announced (Liberation Day)"),
    ("2025-04-09", "Trump announces 90-day tariff pause, markets rally"),
    ("2025-05-12", "US-China tariff truce announced"),
    ("2025-06-13", "Israel strikes Iran, oil and gold jump"),
    ("2025-06-23", "US strikes Iranian nuclear sites, then ceasefire"),
]


# ---------------------------------------------------------------- FRED
def fred(path, **params):
    params.update(api_key=FRED_KEY, file_type="json")
    for attempt in range(3):
        r = requests.get(f"https://api.stlouisfed.org/fred/{path}", params=params, timeout=40)
        if r.status_code == 429:
            time.sleep(10)
            continue
        r.raise_for_status()
        time.sleep(0.6)  # stay under FRED rate limits
        return r.json()
    raise RuntimeError("FRED rate limit")


def initial_releases(series, since):
    """[(obs_date, release_date, value)] using first-release values."""
    j = fred("series/observations", series_id=series, observation_start=(since - timedelta(days=130)).isoformat(),
             realtime_start=(since - timedelta(days=200)).isoformat(), realtime_end="9999-12-31", output_type=4)
    out = []
    for o in j.get("observations", []):
        try:
            out.append((date.fromisoformat(o["date"]), date.fromisoformat(o["realtime_start"]), float(o["value"])))
        except ValueError:
            continue  # "." = missing
    return sorted(out)


def levels_as_of(series, obs_date, release):
    j = fred("series/observations", series_id=series, observation_start=(obs_date - timedelta(days=110)).isoformat(),
             observation_end=obs_date.isoformat(), realtime_start=release.isoformat(), realtime_end=release.isoformat())
    vals = []
    for o in j.get("observations", []):
        try:
            vals.append(float(o["value"]))
        except ValueError:
            pass
    return vals


def calc(kind, cur, prev):
    if kind == "pct":
        return (cur / prev - 1) * 100
    if kind == "chg":
        return cur - prev
    return cur


def fmt_val(ind, v):
    return f"{v:.0f}K" if ind["calc"] == "chg" or ind.get("fmt") == "K" else f"{v:.1f}%"


def release_rows(ind):
    """Yield dicts with period key, release date, actual and previous (floats)."""
    kind = ind["calc"]
    init = initial_releases(ind["series"], START)
    rows = []
    for i, (obs, rel, val) in enumerate(init):
        if rel < START or rel > TODAY:
            continue
        if ind["vintage"]:
            lv = levels_as_of(ind["series"], obs, rel)
            if len(lv) < 3:
                continue
            act, prv = calc(kind, lv[-1], lv[-2]), calc(kind, lv[-2], lv[-3])
        elif kind == "lin":
            if i < 1:
                continue
            sc = ind.get("scale", 1)
            act, prv = val * sc, init[i - 1][2] * sc
        else:
            if i < 2:
                continue
            act, prv = calc(kind, val, init[i - 1][2]), calc(kind, init[i - 1][2], init[i - 2][2])
        period = f"{obs.year}-Q{(obs.month - 1) // 3 + 1}" if ind.get("quarterly") else f"{obs.year}-{obs.month:02d}"
        rows.append({"period": period, "release": rel, "actual": act, "previous": prv})
    return rows


# ---------------------------------------------------------------- prices
def load_prices():
    closes = {}
    for name, sym in mem.TRACKED.items():
        s = yf.Ticker(sym).history(start=(START - timedelta(days=20)).isoformat(), end=(TODAY + timedelta(days=1)).isoformat(),
                                   interval="1d")["Close"].dropna()
        s.index = [x.date() for x in s.index]
        closes[name] = s
        print(f"prices {name}: {len(s)} days")
    return closes


def reactions(closes, d):
    out = {"day0": {}, "d1": {}, "d5": {}}

    def chg(name, a, b):
        return round((b - a) * 100, 1) if name == "US10Y" else round((b / a - 1) * 100, 2)

    for name, s in closes.items():
        idx = list(s.index)
        if d not in idx:
            continue
        i = idx.index(d)
        if i == 0:
            continue
        out["day0"][name] = chg(name, s.iloc[i - 1], s.iloc[i])
        if i + 1 < len(s):
            out["d1"][name] = chg(name, s.iloc[i], s.iloc[i + 1])
        if i + 5 < len(s):
            out["d5"][name] = chg(name, s.iloc[i - 1], s.iloc[i + 5])
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- optional: consensus forecasts
def gemini_json(prompt):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        params={"key": GEMINI_KEY},
        json={"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}]},
        timeout=150,
    )
    r.raise_for_status()
    txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    return json.loads(txt[txt.index("["): txt.rindex("]") + 1])


def attach_forecasts(ind, rows):
    if not GEMINI_KEY or ind.get("no_forecast"):
        return
    kept = 0
    for year in sorted({r["release"].year for r in rows}):
        per = "quarter as YYYY-Qn" if ind.get("quarterly") else "reference month as YYYY-MM"
        prompt = (
            f"List the consensus forecast (median economist expectation before the release) and the actual result for each "
            f"release of US '{ind['title']}' published during {year}. Units: {ind['desc']}. Use live search on reliable "
            f"sources (Investing.com, FXStreet, ForexFactory, Trading Economics). Return ONLY a JSON array like "
            f'[{{"period":"2024-03","forecast":0.3,"actual":0.4}}], where period is the {per} the data covers (not the '
            f"release date). Omit any release you are not sure about. No commentary."
        )
        try:
            data = gemini_json(prompt)
        except Exception as ex:
            print(f"forecast lookup failed {ind['title']} {year}: {str(ex)[:80]}")
            continue
        time.sleep(6)
        by_period = {str(d.get("period")): d for d in data if isinstance(d, dict)}
        for r in rows:
            d = by_period.get(r["period"])
            if not d or r["release"].year != year:
                continue
            try:
                g_act, g_fc = float(d["actual"]), float(d["forecast"])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(g_act - r["actual"]) <= ind["tol"]:  # sanity check against official data
                r["forecast"] = g_fc
                kept += 1
    print(f"forecasts kept for {ind['title']}: {kept}/{len(rows)}")


# ---------------------------------------------------------------- build records
def to_utc(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET).astimezone(timezone.utc)


def record(kind, title, t, extra, daily):
    rec = {"id": f"{kind}|{t.isoformat()}|{title[:40]}", "kind": kind, "t": t.isoformat(), "title": title,
           "ref": {}, "reaction": {}, "bias": {}, "view": "", "backfill": True, "daily": daily}
    rec.update(extra)
    return rec


def main():
    closes = load_prices()
    scheduled, breaking = [], []

    for ind in INDICATORS:
        try:
            rows = release_rows(ind)
        except Exception as ex:
            print(f"skipped {ind['title']}: {str(ex)[:100]}")
            continue
        attach_forecasts(ind, rows)
        for r in rows:
            daily = reactions(closes, r["release"])
            if not daily:
                continue
            act, prv = fmt_val(ind, r["actual"]), fmt_val(ind, r["previous"])
            fc = fmt_val(ind, r["forecast"]) if r.get("forecast") is not None else None
            extra = {"country": "USD", "actual": act, "previous": prv, "forecast": fc,
                     "surprise": mem.surprise(act, fc) if fc else None, "vs_previous": mem.vs_previous(act, prv)}
            scheduled.append(record("scheduled", ind["title"], to_utc(r["release"], 8, 30), extra, daily))
        print(f"{ind['title']}: {len(rows)} releases")

    # FOMC: rate change from the Fed's target (upper bound), compared 1 day before vs 3 days after the decision
    try:
        j = fred("series/observations", series_id="DFEDTARU", observation_start=(START - timedelta(days=10)).isoformat())
        rate = {date.fromisoformat(o["date"]): float(o["value"]) for o in j["observations"] if o["value"] != "."}

        def rate_on(d):
            while d not in rate and d > START - timedelta(days=10):
                d -= timedelta(days=1)
            return rate.get(d)

        for ds in FOMC:
            d = date.fromisoformat(ds)
            if d < START or d > TODAY - timedelta(days=1):
                continue
            before, after = rate_on(d - timedelta(days=1)), rate_on(min(d + timedelta(days=3), TODAY))
            daily = reactions(closes, d)
            if before is None or after is None or not daily:
                continue
            extra = {"country": "USD", "actual": f"{after:.2f}%", "previous": f"{before:.2f}%", "forecast": None,
                     "surprise": None, "vs_previous": mem.vs_previous(f"{after:.2f}", f"{before:.2f}")}
            scheduled.append(record("scheduled", "Federal Funds Rate", to_utc(d, 14, 0), extra, daily))
        print("FOMC done")
    except Exception as ex:
        print("FOMC skipped:", str(ex)[:100])

    for ds, title in SHOCKS:
        d = date.fromisoformat(ds)
        if d < START:
            continue
        daily = reactions(closes, d)
        if daily:
            breaking.append(record("breaking", title, to_utc(d, 9, 30), {"source": "curated"}, daily))

    # merge: replace old backfill rows, keep live rows
    for path, new in ((mem.FILES["scheduled"], scheduled), (mem.FILES["breaking"], breaking)):
        existing = [r for r in mem._load(path, []) if not r.get("backfill")]
        mem._save(path, sorted(existing + new, key=lambda r: r["t"]))
    print(f"saved {len(scheduled)} scheduled releases and {len(breaking)} shocks")


if __name__ == "__main__":
    main()
