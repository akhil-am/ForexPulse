"""
Live futures candles for the technical view, from a NinjaTrader candle bridge.

The technical engine (chart_read.py) takes its candles from a provider chosen by the repo variable
MARKET_DATA. This module adds the provider "bridge" without touching the engine: news_monitor registers
it before the technical step, and MARKET_DATA=bridge selects it. Unset (or "yahoo") is the engine as before.

What it does: Yahoo's candles (about 10 minutes behind) give the depth the engine needs - a month of 1H,
five days of 15m - and the newest stretch is replaced by the bridge's real-time 1-minute bars, built up into
15m and 1H candles. The forming candle comes from the bridge too, so the engine sees the market as it is.

It only ever falls back, never guesses (AGENTS.md rule 1). Yahoo's candles are used alone when:
  - no BRIDGE_READ_KEY, or the bridge is unreachable, refuses the key or the request, or does not report its feed ok;
  - its bars are too old (the PC or NinjaTrader stopped), or stamped in the future;
  - its prices do not match Yahoo's on the candles both have (another contract month, around a roll).
Every frame says where it came from (frame.attrs["source"]: live or delayed, why, from when, which contract) and up
to what time its candles are final (frame.attrs["as_of"]). chart_read.py carries both into the facts, the stored
market state, the log and the app, so delayed Yahoo candles are never shown as the live feed.

A bridge candle is used only when every one of its minutes is there. An absent minute is NOT taken as "no trades":
Yahoo's settled candle is used instead, and until Yahoo has it the series simply ends before that candle.

The key is sent in a header only, and never logged. Only the root the engine reads (gold) is spliced; contract codes
asked for during roll checks go to Yahoo.
"""
import os
from datetime import datetime, timedelta, timezone

import requests

from botlog import get_logger

log = get_logger("market_bridge")

BASE = "https://ninjaapi.shanslab.online"
ROOTS = {"GC=F": "GC"}            # the engine's symbol -> the bridge's series name (gold only, as the engine)
TIMEFRAME = "1 Minute"
# One-minute bars asked for, largest first. The bridge answers HTTP 422 above its cap (seen on 21-22 Dec 2026: 500
# served; 543 and more refused, which left this view on Yahoo alone). 500 bars are 8 trading hours: 32+ whole 15m and
# 7+ whole 1H candles. That is enough here because Yahoo gives the depth (a month of 1H, five days of 15m) and the
# bridge only has to cover Yahoo's delay; MIN_SHARED candles are needed to compare the two.
LIMITS = (500, 330)
TIMEOUT = 8                       # seconds per request: the monitor run has a budget
STALE = timedelta(minutes=5)      # newest closed bridge bar older than this: the feed is not live, use Yahoo
AHEAD = timedelta(minutes=2)      # a closed bar stamped later than this from now: the clocks disagree, use Yahoo
MATCH = 0.0008                    # median close difference allowed on shared candles (0.08%): same contract
MIN_SHARED = 3                    # shared completed candles needed to trust the comparison
VOLUME_BAND = (0.5, 2.0)          # bridge/Yahoo volume ratio within this: keep the bridge's own volume
RULE = {"15m": "15min", "1h": "60min"}

STEP = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1)}
MINUTE = timedelta(minutes=1)

_RUN = {}                         # one fetch of the bridge per run, shared by the 1H and 15m requests
STATUS = {}                       # the last outcome per interval: {"1h": {"live": bool, "why": str}, ...}


def register(chart_read):
    """Add the "bridge" provider to the engine's registry (chart_read.PROVIDERS)."""
    chart_read.PROVIDERS["bridge"] = lambda symbol, interval, period: fetch(symbol, interval, period, chart_read._yahoo)


def _now():
    return datetime.now(timezone.utc)


def _get(path, params=None):
    key = (os.environ.get("BRIDGE_READ_KEY") or "").strip()
    if not key:
        raise LookupError("no BRIDGE_READ_KEY")
    response = requests.get(BASE + path, params=params, timeout=TIMEOUT,
                            headers={"X-API-Key": key, "Accept": "application/json"})
    if response.status_code in (401, 403):
        raise PermissionError(f"key refused (HTTP {response.status_code})")
    return response


def _candles(root):
    """/candles at the largest size the bridge accepts."""
    for limit in LIMITS:
        reply = _get("/candles", {"instrument": root, "timeframe": TIMEFRAME, "limit": limit})
        if reply.status_code != 422:
            break
        log.warning("the bridge refused a request for %d bars (HTTP 422)", limit)
    if reply.status_code == 404:
        raise LookupError(f"the bridge has no {root} {TIMEFRAME} series")
    if reply.status_code != 200:
        raise ConnectionError(f"the bridge answered HTTP {reply.status_code}")
    status = (reply.headers.get("X-Feed-Status") or "").lower()
    if status != "ok":
        raise ConnectionError(f"feed status {status or 'not given'}")
    return _list(reply.json())


def _list(body):
    data = body if isinstance(body, list) else (body or {}).get("data") if isinstance(body, dict) else None
    return [b for b in data or [] if isinstance(b, dict)]


def _valid(bar, root):
    """A whole one-minute bar of this root with sane prices."""
    if bar.get("instrument") != root:
        return False
    values = [bar.get(k) for k in ("timestamp", "open", "high", "low", "close")]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in values):
        return False
    stamp, o, h, l, c = values
    return stamp % 60_000 == 0 and l <= min(o, c) and h >= max(o, c)


def minutes(root):
    """The bridge's one-minute bars for `root`, one contract only, as a DataFrame indexed by START time (UTC) with a
    `closed` column; the forming bar is last. Raises with the reason when they cannot be used."""
    import pandas as pd
    if root in _RUN:
        if isinstance(_RUN[root], Exception):
            raise _RUN[root]
        return _RUN[root]
    try:
        bars = [dict(b, is_closed=True) for b in _candles(root)]
        try:                                         # the forming bar, which /candles (closed bars) leaves out
            snap = _get("/snapshot")
            if snap.status_code == 200:
                bars += [b for b in _list(snap.json()) if b.get("timeframe") == TIMEFRAME]
        except (requests.RequestException, ValueError, PermissionError) as error:
            log.info("bridge snapshot not read (%s); closed bars only", str(error)[:60])
        bars = sorted((b for b in bars if _valid(b, root)), key=lambda b: b["timestamp"])
        if not any(b.get("is_closed") is True for b in bars):
            raise LookupError("no usable bars")
        contract = bars[-1].get("contract")          # never two contract months in one stretch
        rows = {}
        for bar in bars:
            start = pd.Timestamp(int(bar["timestamp"]) - 60_000, unit="ms", tz="UTC")   # timestamp is the bar's END
            closed = bar.get("is_closed") is True
            if bar.get("contract") != contract or (start in rows and rows[start]["closed"] and not closed):
                continue
            rows[start] = {"Open": float(bar["open"]), "High": float(bar["high"]), "Low": float(bar["low"]),
                           "Close": float(bar["close"]), "Volume": float(bar.get("volume") or 0), "closed": closed}
        frame = pd.DataFrame.from_dict(rows, orient="index").sort_index()
        done = frame[frame["closed"]]
        if not len(done):
            raise LookupError(f"no closed bars of {contract} yet")
        newest = done.index[-1].to_pydatetime() + MINUTE
        if _now() - newest > STALE:
            raise ConnectionError(f"newest bar ended {newest:%d %b %H:%M} UTC: not live")
        if newest - _now() > AHEAD:
            raise ConnectionError(f"newest bar is stamped {newest:%d %b %H:%M} UTC, ahead of the clock")
        frame.attrs = {"contract": contract, "newest": newest.isoformat(timespec="minutes"), "bars": len(done)}
        _RUN[root] = frame
        return frame
    except Exception as error:
        _RUN[root] = error
        raise


def resample(frame, interval, now):
    """
    (candles, partial): one-minute bars built up into `interval` candles keyed by start time, and for each finished
    candle that lacks closed minutes, how many. The first, partly covered candle is dropped.
    """
    out = frame.resample(RULE[interval], label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])
    out = out[out.index >= frame.index[0].ceil(RULE[interval])]
    step, closed = STEP[interval], set(frame.index[frame["closed"]])
    partial = {}
    for start in out.index:
        if start + step <= now:
            absent = sum(1 for i in range(int(step / MINUTE)) if start + i * MINUTE not in closed)
            if absent:
                partial[start] = absent
    return out, partial


def _delayed(base, interval, why):
    """Yahoo's candles alone, saying so. (chart_read._yahoo set how far they are final.)"""
    STATUS[interval] = {"live": False, "why": why}
    log.warning("bridge not used for %s, delayed Yahoo candles instead: %s", interval, why)
    base.attrs["source"] = {"feed": "yahoo", "live": False, "configured": "bridge", "why": why}
    return base


def fetch(symbol, interval, period, yahoo):
    """The engine's provider call: Yahoo for depth, the bridge for the newest stretch (see the module notes)."""
    import pandas as pd
    base = yahoo(symbol, interval, period)
    root = ROOTS.get(symbol)
    if root is None or interval not in RULE or base is None or not len(base):
        return base
    settles = base.attrs.get("as_of")
    base = base.copy()
    base.index = base.index.tz_convert("UTC") if base.index.tz is not None else base.index.tz_localize("UTC")
    base = base[~base.index.duplicated(keep="last")].sort_index()
    if settles is not None:
        base.attrs["as_of"] = settles
    now, step = pd.Timestamp(_now()), STEP[interval]
    try:
        raw = minutes(root)
        live, partial = resample(raw, interval, now)
    except Exception as error:
        return _delayed(base, interval, str(error)[:120])
    if not len(live):
        return _delayed(base, interval, f"no whole {interval} candle yet")
    final = pd.Timestamp(settles) if settles is not None else now - timedelta(minutes=20)
    closed = [t for t in base.index.intersection(live.index) if t + step <= final and t not in partial]
    if len(closed) < MIN_SHARED:
        return _delayed(base, interval, f"only {len(closed)} shared {interval} candles to compare")
    gap = ((live.loc[closed, "Close"] - base.loc[closed, "Close"]).abs() / base.loc[closed, "Close"]).median()
    if gap > MATCH:
        return _delayed(base, interval, f"prices differ from Yahoo by {gap:.2%} (another contract?)")
    ours, theirs = live.loc[closed, "Volume"].sum(), base.loc[closed, "Volume"].sum()
    ratio = (ours / theirs) if theirs else None
    scaled = bool(ratio) and not (VOLUME_BAND[0] <= ratio <= VOLUME_BAND[1])
    if scaled:
        # a different way of counting volume: scale it, so relative-volume measures do not jump at the join
        live = live.assign(Volume=live["Volume"] / ratio)

    # a finished candle with absent minutes: Yahoo's once settled; until then the series ends before it
    as_of, from_yahoo, kept_partial = now, [], []
    for start in live.index:
        if start not in partial:
            continue
        if start in base.index and start + step <= final:
            from_yahoo.append(start)
        elif start + step > final - timedelta(minutes=10):
            as_of = start
            break
        else:                                        # neither source has it whole: real minutes only, and recorded
            kept_partial.append(start)
    if as_of < now:
        live = live[live.index < as_of]
        if not len(live):
            return _delayed(base, interval, "the newest bridge candles lack minutes")
    inside = base[(base.index >= live.index[0]) & (base.index + step <= min(final, as_of)) & ~base.index.isin(live.index)]
    columns = base.columns.intersection(live.columns)
    joined = pd.concat([base.loc[base.index < live.index[0], columns], inside[columns], base.loc[from_yahoo, columns],
                        live.loc[~live.index.isin(from_yahoo), columns]]).sort_index()
    source = {"feed": "bridge", "live": True, "configured": "bridge", "contract": raw.attrs.get("contract"),
              "newest_bar": raw.attrs.get("newest"), "bars": raw.attrs.get("bars"),
              "live_from": live.index[0].isoformat(), "yahoo_filled": len(from_yahoo) + len(inside),
              "partial": len(kept_partial), "price_gap_pct": round(float(gap) * 100, 4), "volume_scaled": scaled,
              "why": "the newest candle lacks a minute: waiting for it" if as_of < now else None}
    joined.attrs = {"as_of": as_of.to_pydatetime(), "source": source}
    STATUS[interval] = {"live": True, "why": source["why"]}
    log.info("bridge used for %s %s: live from %s UTC, %d candles, %s, gap %.3f%%, %d from Yahoo for absent minutes, "
             "%d partial%s", symbol, interval, f"{live.index[0]:%d %b %H:%M}", len(live), source["contract"], gap * 100,
             source["yahoo_filled"], source["partial"], f", volume x{1 / ratio:.2f}" if scaled else "")
    return joined


def reset():
    """Forget this run's bridge fetch (tests, or a second read in one run)."""
    _RUN.clear()
    STATUS.clear()
