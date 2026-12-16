"""
Live futures candles for the technical view, from a NinjaTrader candle bridge.

The technical engine (chart_read.py) takes its candles from a provider chosen by the repo variable
MARKET_DATA. This module adds the provider "bridge" without touching the engine: news_monitor registers
it before the technical step, and MARKET_DATA=bridge selects it. Unset (or "yahoo") is the engine as before.

What it does: Yahoo's candles (about 10 minutes behind) give the depth the engine needs - a month of 1H,
five days of 15m - and the newest stretch is replaced by the bridge's real-time 1-minute bars, built up into
15m and 1H candles. The forming candle comes from the bridge too, so the engine sees the market as it is.

It only ever falls back, never guesses (AGENTS.md rule 1). Yahoo's candles are returned unchanged when:
  - no BRIDGE_READ_KEY, or the bridge is unreachable, refuses the key, or reports its feed not live;
  - its bars are too old (the PC or NinjaTrader stopped);
  - its prices do not match Yahoo's on the candles both have (another contract month, around a roll).
Each fallback is logged with its reason. The key is sent in a header only, and never logged.
Only the root the engine reads (gold) is spliced; contract codes asked for during roll checks go to Yahoo.
"""
import os
from datetime import datetime, timedelta, timezone

import requests

from botlog import get_logger

log = get_logger("market_bridge")

BASE = "https://ninjaapi.shanslab.online"
ROOTS = {"GC=F": "GC"}            # the engine's symbol -> the bridge's series name (gold only, as the engine)
TIMEFRAME = "1 Minute"
LIMIT = 1500                      # one-minute bars asked for (about a day); the bridge caps it at its own history
TIMEOUT = 8                       # seconds per request: the monitor run has a budget
STALE = timedelta(minutes=5)      # newest bridge bar older than this: the feed is not live, use Yahoo
MATCH = 0.0008                    # median close difference allowed on shared candles (0.08%): same contract
MIN_SHARED = 3                    # shared completed candles needed to trust the comparison
VOLUME_BAND = (0.5, 2.0)          # bridge/Yahoo volume ratio within this: keep the bridge's own volume
RULE = {"15m": "15min", "1h": "60min"}

_RUN = {}                         # one fetch of the bridge per run, shared by the 1H and 15m requests
STATUS = {}                       # the last outcome, for the log and the review: {"used": bool, "why": str}


def register(chart_read):
    """Add the "bridge" provider to the engine's registry (chart_read.PROVIDERS)."""
    chart_read.PROVIDERS["bridge"] = lambda symbol, interval, period: fetch(symbol, interval, period, chart_read._yahoo)


def _get(path, params=None):
    key = (os.environ.get("BRIDGE_READ_KEY") or "").strip()
    if not key:
        raise LookupError("no BRIDGE_READ_KEY")
    response = requests.get(BASE + path, params=params, timeout=TIMEOUT,
                            headers={"X-API-Key": key, "Accept": "application/json"})
    if response.status_code in (401, 403):
        raise PermissionError(f"key refused (HTTP {response.status_code})")
    return response


def minutes(root):
    """The bridge's one-minute bars for `root` as a DataFrame indexed by START time (UTC), forming bar last.
    Raises with the reason when they cannot be used."""
    import pandas as pd
    if root in _RUN:
        if isinstance(_RUN[root], Exception):
            raise _RUN[root]
        return _RUN[root]
    try:
        reply = _get("/candles", {"instrument": root, "timeframe": TIMEFRAME, "limit": LIMIT})
        if reply.status_code == 404:
            raise LookupError(f"the bridge has no {root} {TIMEFRAME} series")
        reply.raise_for_status()
        status = (reply.headers.get("X-Feed-Status") or "").lower()
        if status and status != "ok":
            raise ConnectionError(f"feed {status}")
        body = reply.json()
        bars = body if isinstance(body, list) else body.get("data", [])
        try:                                         # the forming bar, which /candles (closed bars) leaves out
            snap = _get("/snapshot")
            if snap.status_code == 200:
                data = snap.json()
                for bar in (data if isinstance(data, list) else data.get("data", [])):
                    if bar.get("instrument") == root and bar.get("timeframe") == TIMEFRAME:
                        bars.append(bar)
        except (requests.RequestException, ValueError, PermissionError) as error:
            log.info("bridge snapshot not read (%s); closed bars only", str(error)[:60])
        rows = {}
        for bar in bars:
            if bar.get("instrument") != root or not all(isinstance(bar.get(k), (int, float))
                                                        for k in ("timestamp", "open", "high", "low", "close")):
                continue
            start = pd.Timestamp(int(bar["timestamp"]) - 60_000, unit="ms", tz="UTC")   # timestamp is the bar's END
            rows[start] = {"Open": bar["open"], "High": bar["high"], "Low": bar["low"], "Close": bar["close"],
                           "Volume": bar.get("volume") or 0, "contract": bar.get("contract")}
        if not rows:
            raise LookupError("no bars")
        frame = pd.DataFrame.from_dict(rows, orient="index").sort_index()
        newest_end = frame.index[-1] + timedelta(minutes=1)
        if datetime.now(timezone.utc) - newest_end.to_pydatetime() > STALE:
            raise ConnectionError(f"newest bar ended {newest_end:%H:%M} UTC: not live")
        _RUN[root] = frame
        return frame
    except Exception as error:
        _RUN[root] = error
        raise


def resample(frame, interval):
    """One-minute bars built up into `interval` candles, keyed by start time; the first, partly covered candle
    is dropped (it would be missing its start)."""
    out = frame.resample(RULE[interval], label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])
    first_full = frame.index[0].ceil(RULE[interval])
    return out[out.index >= first_full]


def fetch(symbol, interval, period, yahoo):
    """The engine's provider call: Yahoo for depth, the bridge for the newest stretch (see the module notes)."""
    import pandas as pd
    base = yahoo(symbol, interval, period)
    root = ROOTS.get(symbol)
    if root is None or interval not in RULE or base is None or not len(base):
        return base
    try:
        live = resample(minutes(root), interval)
    except Exception as error:
        STATUS.update(used=False, why=str(error)[:120])
        log.info("bridge not used for %s %s, Yahoo as before: %s", symbol, interval, str(error)[:120])
        return base
    base = base.copy()
    base.index = base.index.tz_convert("UTC") if base.index.tz is not None else base.index.tz_localize("UTC")
    shared = base.index.intersection(live.index)
    now = pd.Timestamp.now(tz="UTC")
    step = pd.Timedelta(RULE[interval])
    closed = [t for t in shared if t + step <= now - pd.Timedelta(minutes=20)]   # both sides final, not Yahoo's lag
    if len(closed) < MIN_SHARED:
        STATUS.update(used=False, why=f"only {len(closed)} shared {interval} candles to compare")
        log.info("bridge not used for %s %s: %s", symbol, interval, STATUS["why"])
        return base
    gap = ((live.loc[closed, "Close"] - base.loc[closed, "Close"]).abs() / base.loc[closed, "Close"]).median()
    if gap > MATCH:
        STATUS.update(used=False, why=f"prices differ from Yahoo by {gap:.2%} (another contract?)")
        log.info("bridge not used for %s %s: %s", symbol, interval, STATUS["why"])
        return base
    ours, theirs = live.loc[closed, "Volume"].sum(), base.loc[closed, "Volume"].sum()
    ratio = (ours / theirs) if theirs else None
    if ratio and not (VOLUME_BAND[0] <= ratio <= VOLUME_BAND[1]):
        # a different way of counting volume: scale it, so relative-volume measures do not jump at the join
        live = live.assign(Volume=live["Volume"] / ratio)
    joined = pd.concat([base[base.index < live.index[0]], live[base.columns.intersection(live.columns)]])
    STATUS.update(used=True, why=f"live from {live.index[0]:%d %b %H:%M} UTC, {len(live)} {interval} candles, "
                                 f"gap {gap:.3%}" + (f", volume x{1 / ratio:.2f}" if ratio and not
                                                      (VOLUME_BAND[0] <= ratio <= VOLUME_BAND[1]) else ""))
    log.info("bridge used for %s %s: %s", symbol, interval, STATUS["why"])
    return joined


def reset():
    """Forget this run's bridge fetch (tests, or a second read in one run)."""
    _RUN.clear()
