"""
The technical view: smart-money structure, zones and liquidity on 4H and 1H, how 15-minute price behaves
at them, and the early signs of a change - the owner's method, put into facts by code and judged by Gemini.

ForexPulse keeps two views of each market. The macro view (daily_bias.py) reads releases, news and the
trend, and is rebuilt when news lands. This technical view reads the chart alone and never sees the macro
view, so neither is pulled towards the other; the app shows them side by side and where they disagree.
It runs whenever a newly completed 15-minute candle shows a structural event (a sweep of yesterday's
high or low, a 15m BOS or CHoCH, a displacement candle on elevated volume), and every hour while the
market is open. It covers gold only (COMEX gold futures); other markets can be added to SYMBOLS.

Gemini judges structure and developing pressure apart (five stages, from established to confirmed
transition), names the regime, and gives a primary and an alternative scenario, what would change the
view, the next draw and the quality of the evidence. Each view is logged and graded at 1h/4h/24h like
the macro view.

Code finds the facts by fixed rules (the same chart always gives the same facts); Gemini judges them
by the method in prompt(). The rules follow the user's smc-market-analyst skill:
  Candles:   completed only. An open candle is never read. Yahoo's prices are about 10 minutes late,
             so its newest candle is used only once final, 11-26 minutes old. The live bridge has no such wait.
  ATR:       Wilder's ATR(14), taken from the candles before the one being judged.
  RVOL:      a candle's volume / the median of the 20 completed candles before it, on the same
             contract. Fewer than 10 such candles, or no volume (the dollar index): none.
  FVG:       three candles whose wicks leave a gap: bullish when candle 3's low is above candle 1's
             high, bearish the mirror. Gaps under a tenth of the ATR are skipped. Tracked as fresh,
             touched (how often, how deep in %), and gone once traded through.
  OB:        the last opposite-colour candle (within 5) before a move that left an FVG, high to low.
             Tracked as fresh or touched; gone once a candle closes beyond its far edge. A wick beyond
             the far edge that closes back is reported as a sweep of the block.
  Displacement: body >= 1.2 x the ATR before it, body >= 65% of its range, close in the outer quarter.
  Swings:    a high (low) with two candles each side lower (higher); known only once both right-side
             candles have closed. BOS: a close beyond the last swing in the trend's direction. CHoCH:
             the first close through the opposing swing.
  Liquidity: yesterday's and last week's high and low (CME sessions, 6 pm to 5 pm New York), and
             equal highs or lows (two swings within a tenth of the ATR, not traded through since).
  Sweep:     a 15m candle that trades through a level and closes back on the other side.
  Consolidation: over the last 12 15m candles, range <= 3 ATR and efficiency ratio <= 0.30.
  4H candles are built from completed 1H ones on CME session hours (6 pm, 10 pm, 2 am ... New York).

Futures roll over to the next contract. A month of hourly data often spans a switch, so the switch is
found on the contracts' own hourly prices (the method of rolls.py, over the longer stretch this needs),
earlier prices are put on today's contract, and volume is never compared across a switch. If a switch
cannot be placed, the history before its window is dropped rather than risk zones at false prices.

Memory, because every Gemini call starts from nothing:
  - strategy/: the owner's method as numbered Markdown modules with a version. Sent unchanged as the
    fixed instruction on every call, so Gemini caches it. Only the owner edits it.
  - market_state/<MARKET>.json: each market's open zones under stable ids (timeframe, type, direction and
    the candle that made them), with their history (fresh, touched, how deep, gone and how), liquidity
    and whether it was swept, structure, and Gemini's last reads with the conditions it was waiting for.
    Code rebuilds the zones from fresh candles every time; the file adds history, never overrides the chart.
  - Pending conditions are checked by code against completed 15m closes, and the result is shown to the
    next call. Gemini's answer is JSON, checked before anything is saved: a zone that does not exist or a
    level outside real prices is rejected and logged.

Written by news_monitor.py only (one writer per state file). Read by app_data.py.
"""
import json
import os
import re
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gemini_usage
import rolls
from botlog import get_logger

log = get_logger("chart")

STORE = Path("chart_read.json")
LOG = Path("chart_read_log.json")       # every chart call, with prices at the time: graded like the day view
STRATEGY = Path("strategy")             # the owner's rules (permanent memory): read, never written, by code
STATE_DIR = Path("market_state")        # one file per market (dynamic memory): zones, liquidity, structure, reads
LOG_DAYS = 120
VERSION = 3
PENDING_LIFE = timedelta(hours=8)       # a pending condition not met in this long has expired
MAX_CHANGES = 8                         # zone and liquidity changes listed per market in the memory lines
ZONE_HISTORY, RETIRED_KEPT, READS_KEPT = 12, 40, 12
SYMBOLS = {"Gold": "GC=F"}               # the technical view covers gold only (COMEX gold futures)
LABEL = {"Gold": "GOLD", "Nasdaq": "NASDAQ", "Oil (WTI)": "OIL", "DXY": "DOLLAR"}
STEP = {"15m": timedelta(minutes=15), "1H": timedelta(hours=1), "4H": timedelta(hours=4)}
HTF_DAYS = {"1H": 10, "4H": 30}         # zones made longer ago than this are dropped
LTF_BARS = 32                           # the 15-minute read covers the last 8 hours
ATR_N = 14
VOL_BARS, VOL_MIN = 20, 10              # RVOL against the median of 20 candles; at least 10 needed
ELEVATED = 1.5                          # RVOL counted as elevated
MIN_GAP_ATR = 0.1                       # a gap under this share of the ATR is noise
EQUAL_ATR = 0.1                         # swing highs (lows) this close are "equal"
OB_LOOKBACK = 5
DISPLACE_ATR, DISPLACE_BODY = 1.2, 0.65
RANGE_BARS, RANGE_ATR, RANGE_ER = 12, 3.0, 0.30
STALE = timedelta(minutes=90)           # no completed 15m candle in this long: the market is shut
FAIL_BARS = 3                           # a break closed back within this many candles is a failed break
LEGS_SHOWN = 4                          # swing-to-swing legs listed per timeframe
LEVELS_SHOWN = 4                        # liquidity levels listed each side of price
EFFORT_BARS = 8                         # effort against result: the last 2h of 15m against the 2h before
REGIME_BARS = 20                        # efficiency and overlap measured over this many candles
ATR_NORMAL_BARS = 100                   # "normal" ATR: the median over this many candles
CLUSTER_ATR = 0.25                      # liquidity levels this close (in 1H ATRs) form a cluster
SESSIONS_UTC = {"Asia": (0, 7), "London": (7, 12)}   # today's session highs and lows, by UTC hour
LTF_ZONE_BARS = 96                      # 15m zones made in the last day can be listed and tracked
ZONES_PER_TF = 4                        # zones listed per timeframe after ranking (inside, significance, distance)

# What starts a technical read, and how soon after the last one. One table, so every threshold can be tuned.
TRIGGERS = {
    "confirmed_gap": timedelta(minutes=10),    # a 1H break, or acceptance through a 1H/4H area
    "significant_gap": timedelta(minutes=20),  # 15m CHoCH, a sweep, opposing displacement, rejection, expansion, pending met
    "early_gap": timedelta(minutes=30),        # early-warning signs (need two kinds together, or one seen twice)
    "provisional_gap": timedelta(minutes=30),  # the forming candle alone
    "routine_gap": timedelta(minutes=60),      # nothing happened, market open
    "early_needs": 2,                          # distinct early-warning signs needed at once
    "event_life": timedelta(minutes=60),       # an event older than this no longer starts a read
    "shrink": 0.7,                             # an impulse leg under 70% of the one before: momentum fading
    "efficiency_drop": 0.2,                    # or its efficiency 0.2 lower
    "deep_pullback": 62,                       # a pullback this % of the leg before or more: strong opposition
    "effort_vol": 1.3, "effort_body": 0.8, "effort_progress": 0.5,   # volume up, bodies down, progress halved
    "high_effort_rvol": 2.5, "high_effort_body": 0.35,               # a heavy candle that went nowhere
    "near_area_atr": 0.5,                      # compression within this many 1H ATRs of an area is "at" it
    "expansion_range": 1.5,                    # a candle this many ATRs wide out of a consolidation
    "pressure_tests": 3, "pressure_atr": 0.25, # 3+ of the last 8 candles testing the protected swing
    "rejection_atr": 1.0,                      # a departure of 1 ATR from a zone with no close beyond it
    "pending_near_atr": 0.25,                  # price this close to a pending level makes it relevant
    "provisional_minutes": 5, "provisional_range": 1.5, "provisional_vol": 2.0,
    "early_repeat": timedelta(hours=2),        # B38's rule (a kind just read waits 2 h), kept only for the replay comparison
    "carry_life": timedelta(hours=4),          # a significant development not yet read is kept this long (gap waits, Gemini down)
    "cluster_life": timedelta(hours=3),        # the same kind of development, same way, at an area read this recently...
    "cluster_atr": 0.5,                        # ...within this many 1H ATRs of it...
    "repeat_strength": 1.25,                   # ...and not this much stronger (volume or size) is a repeat, not news
    "drift_atr": 1.0,                          # price this many 1H ATRs from the last read is a material change by itself
    "heartbeat": timedelta(minutes=int(os.environ.get("TECH_HEARTBEAT_MINUTES") or 120)),   # a full reassessment at least this often
    "early_carry": timedelta(hours=2),         # an early sign not yet read is kept this long
    "rebuild_every": 6,                        # every 6th read (and each heartbeat) re-forms the view from the facts first
    "quota_backoff": timedelta(minutes=30),    # after Gemini says the quota is used up
    # B50: a decisive development - one that settles a condition the view in force published (a pending condition,
    # its primary scenario's invalidation or objective, a validated bias-change level) - waits only this floor
    "decisive_gap": timedelta(minutes=5),
    "decisive_per_hour": 3,                    # reads started by a decisive bypass per rolling hour (then normal gaps)
    "restated_level": 0.6,                     # a level within this many dollars, same side, is the same condition
    "time_needed": 150,                        # seconds the technical read needs left in the monitor run
}
NEAREST = 2                             # zones listed per side of price, per timeframe
REACTIONS = 3                           # zones whose 15m approach/interaction/departure is described
AFTER_DAY_GAP = timedelta(minutes=10)   # refresh(): a read requested this soon after another is not repeated
READS_FUSE = int(os.environ.get("TECH_READS_FUSE") or 96)   # safety fuse: technical reads per UTC day, whatever starts them.
                                        # Not a budget: what is read is decided by the evidence; budgets only inform
WATCH = Path("chart_watch.json")        # the event engine's own state: what it has seen, API use, back-off
TECH_BUILD = "b50.2"                      # recorded with its first run and commit in chart_watch.json -> "builds"
NY = "America/New_York"
IST = timezone(timedelta(hours=5, minutes=30))
OHLC = ["Open", "High", "Low", "Close"]


# ---------------------------------------------------------------- prices
# Market data is provider-independent. A provider is one function fetch(symbol, interval, period) returning
# a pandas DataFrame indexed by each candle's START time (time-zone aware, or UTC), with columns Open, High,
# Low, Close and Volume (exchange-traded futures volume; zeros or a missing column mean no volume). interval
# is "1h" or "15m"; period is how far back ("1mo", "5d", "60d"). The newest row may be the forming candle:
# code separates completed from forming candles by time alone, so a real-time feed that updates the open
# candle on every tick works as is. Contract months follow rolls.py; a provider whose continuous series
# switches contract must use the same contract codes (or none, and the roll is then found from the price gap).
# Choose the provider with the repo variable MARKET_DATA: "yahoo" (about 10 minutes behind) or "bridge"
# (market_bridge.py, live). A provider may say two things about its frame: attrs["as_of"], the time up to which
# its candles are final (a delayed feed's newest candle still changes after the clock says it has closed), and
# attrs["source"], where the candles came from. Without them a frame counts as final up to now, source unstated.
YAHOO_SETTLES = timedelta(minutes=11)     # COMEX futures reach Yahoo 10 minutes late


def _yahoo(symbol, interval, period):
    import yfinance as yf
    frame = yf.Ticker(symbol).history(period=period, interval=interval)
    if frame is not None:
        frame.attrs["as_of"] = datetime.now(timezone.utc) - YAHOO_SETTLES
        frame.attrs["source"] = {"feed": "yahoo", "live": False, "configured": "yahoo", "why": None}
    return frame


PROVIDERS = {"yahoo": _yahoo}


def provider():
    """(name, fetch) of the configured market-data provider."""
    name = (os.environ.get("MARKET_DATA") or "yahoo").strip().lower()
    if name not in PROVIDERS:
        raise ValueError(f"unknown market-data provider {name!r}; known: {', '.join(PROVIDERS)}")
    return name, PROVIDERS[name]


def _bars(symbol, interval, period, fetch):
    frame = fetch(symbol, interval, period)
    if frame is None or not len(frame):
        return None
    told = {k: frame.attrs[k] for k in ("as_of", "source") if frame.attrs.get(k) is not None}
    frame = frame[OHLC + ["Volume"]].dropna(subset=OHLC).copy()
    index = frame.index
    frame.index = index.tz_convert("UTC") if index.tz is not None else index.tz_localize("UTC")
    duplicates = int(frame.index.duplicated().sum())
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()     # Yahoo can repeat the newest candle
    frame.attrs = {**told, "duplicates": duplicates}
    return frame


def _final(frame, now):
    """The time up to which a frame's candles are final: now, or earlier for a delayed feed."""
    as_of = frame.attrs.get("as_of")
    return min(now, as_of) if as_of else now


def feed_state(hourly, quarter):
    """Where the candles came from, for the facts, the stored state, the log and the app. None when not stated."""
    parts = {"1H": hourly.attrs.get("source"), "15m": quarter.attrs.get("source")}
    if not all(parts.values()):
        return None
    live = [name for name, p in parts.items() if p["live"]]
    mode = "live" if len(live) == 2 else "partly live" if live else "delayed"
    lead = parts["15m"] if parts["15m"]["live"] or not live else parts["1H"]
    why = next((p["why"] for p in (parts["15m"], parts["1H"]) if p.get("why")), None)
    return {"mode": mode, "configured": lead.get("configured"), "why": why, "live": live,
            **{k: lead[k] for k in ("contract", "newest_bar", "live_from") if lead.get(k)},
            "yahoo_filled": sum(p.get("yahoo_filled") or 0 for p in parts.values()),
            "partial": sum(p.get("partial") or 0 for p in parts.values())}


def feed_text(feed, symbol):
    """One line naming the source. Yahoo's candles are always called delayed."""
    if not feed:
        return f"{provider()[0]} {symbol} 1h/15m, completed candles"
    if feed["mode"] == "delayed":
        return f"Yahoo {symbol} 1h/15m, delayed about 10 minutes, completed candles" + (
            f" (live bridge not used: {feed['why']})" if feed.get("configured") == "bridge" and feed.get("why") else "")
    return (f"NinjaTrader bridge {feed.get('contract') or ''} live {' and '.join(feed['live'])} candles from "
            f"{feed['live_from']}, Yahoo {symbol} (delayed) before that" + (" and for the other timeframe"
            if feed["mode"] == "partly live" else "") + ", completed candles")


def _completed(frame, step, now):
    """Only candles that have closed: a candle stamped t covers t to t + step."""
    return frame[frame.index + step <= now]


def _switches(symbol, hourly, fetch, cache, now):
    """
    Contract switches in an hourly series: [(first hour on the new contract, new / old)], and the
    earliest time from which the series can be trusted (an unplaced switch drops what came before it).
    """
    if symbol not in rolls.ROLLING:
        return [], None
    close = hourly["Close"]
    first, last = close.index[0].date(), close.index[-1].date()
    seen, found, trust_from = set(), [], None

    def contract(code):
        if code not in cache:
            try:
                frame = _bars(code, "1h", "1mo", fetch)
                cache[code] = frame["Close"] if frame is not None and len(frame) else None
            except Exception as error:
                log.info("could not fetch %s: %s", code, str(error)[:80])
                cache[code] = None
        return cache[code]

    for day in (first, last):
        for start, end, old_code, new_code in rolls.windows(symbol, day):
            if (start, end) in seen or end < first or start > last:
                continue
            seen.add((start, end))
            old, new = contract(old_code), contract(new_code)
            switch = rolls._from_contracts(close, old, new, start, end) if old is not None and new is not None else None
            how = "the contracts' hourly prices"
            if switch is None and (old is None or new is None):
                switch, how = rolls._from_gap(symbol, close, start, end), "the price gap"
            if switch:
                log.info("chart %s: switched %s -> %s at %s UTC, gap %+.2f%% (from %s)", symbol, old_code, new_code,
                         switch[0].strftime("%d %b %H:%M"), (switch[1] - 1) * 100, how)
                found.append(switch)
            elif old is None or new is None:
                # no contract prices and no clear gap: the switch may be in here unseen
                cut = datetime(end.year, end.month, end.day, tzinfo=timezone.utc) + timedelta(days=1)
                if cut <= now:
                    trust_from = max(trust_from or cut, cut)
                    log.info("chart %s: roll window to %s could not be read; history before %s dropped",
                             symbol, end, cut.date())
    return sorted(found), trust_from


def _on_today_contract(frame, found, trust_from):
    """Earlier prices put on today's contract, and where each contract's stretch begins (for volume)."""
    frame = frame.copy()
    for when, ratio in found:
        frame.loc[frame.index < when, OHLC] *= ratio
    if trust_from is not None:
        frame = frame[frame.index >= trust_from]
    starts = [0] + [int((frame.index < when).sum()) for when, _ in found]   # counted after any trim
    return frame, sorted(set(s for s in starts if 0 <= s < len(frame)))


def _four_hour(hourly):
    """4H candles on CME session hours: 6 pm, 10 pm, 2 am, 6 am, 10 am, 2 pm New York."""
    local = hourly.tz_convert(NY)
    out = local.resample("4h", offset="2h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=OHLC)
    out.index = out.index.tz_convert("UTC")
    return out


# ---------------------------------------------------------------- one timeframe
class Chart:
    """One timeframe's completed candles as plain lists, with every rule the method needs."""

    def __init__(self, frame, starts, name):
        self.name = name
        self.t = [ts.to_pydatetime() for ts in frame.index]
        self.o, self.h, self.l, self.c = (list(map(float, frame[k])) for k in OHLC)
        volume = [float(v) if v == v else 0.0 for v in frame["Volume"]]
        self.v = volume if sum(volume) > 0 else None    # the dollar index has none
        self.starts = starts
        self.n = len(self.c)
        self._last_atr = 0.0
        self._events = None
        self.atr_before = self._wilder()
        self.atr = self._last_atr                  # the latest ATR, for tolerances on the chart as it stands

    def _wilder(self):
        """atr_before[i]: Wilder's ATR(14) over the candles before i (so a candle never inflates its own test)."""
        if not self.n:
            return []
        ranges = [self.h[0] - self.l[0]] + [max(self.h[i] - self.l[i], abs(self.h[i] - self.c[i - 1]),
                                                abs(self.l[i] - self.c[i - 1])) for i in range(1, self.n)]
        atr = [None] * self.n                      # atr[i]: Wilder's ATR through candle i
        if self.n >= ATR_N:
            atr[ATR_N - 1] = sum(ranges[:ATR_N]) / ATR_N
            for i in range(ATR_N, self.n):
                atr[i] = (atr[i - 1] * (ATR_N - 1) + ranges[i]) / ATR_N
        before = []
        for i in range(self.n):
            if i and atr[i - 1]:
                before.append(atr[i - 1])
            else:                                  # too early for 14 candles: the plain average so far
                part = ranges[:i] or ranges[:1]
                before.append(sum(part) / len(part))
        self._last_atr = atr[-1] or sum(ranges) / len(ranges)
        return before

    def rvol(self, i):
        """Candle i's volume against the median of the 20 completed candles before it, same contract."""
        if self.v is None or not 0 <= i < self.n or self.v[i] <= 0:
            return None
        start = max([s for s in self.starts if s <= i] or [0])
        base = [v for v in self.v[max(start, i - VOL_BARS):i] if v > 0]
        if len(base) < VOL_MIN:
            return None
        return round(self.v[i] / statistics.median(base), 1)

    def rvol_session(self, i):
        """Candle i's volume against the median of the same 15m slot on earlier days: volume for this time of day."""
        if self.v is None or not 0 <= i < self.n or self.v[i] <= 0:
            return None
        slot, day = (self.t[i].hour, self.t[i].minute), self.t[i].date()
        start = max([s for s in self.starts if s <= i] or [0])
        same = [self.v[j] for j in range(start, i) if (self.t[j].hour, self.t[j].minute) == slot
                and self.t[j].date() != day and self.v[j] > 0]
        return round(self.v[i] / statistics.median(same), 1) if len(same) >= 3 else None

    def close_loc(self, i):
        span = self.h[i] - self.l[i]
        return (self.c[i] - self.l[i]) / span if span > 0 else 0.5

    def body_ratio(self, i):
        span = self.h[i] - self.l[i]
        return abs(self.c[i] - self.o[i]) / span if span > 0 else 0.0

    def displaced(self, i, side):
        body, atr = abs(self.c[i] - self.o[i]), self.atr_before[i]
        if not atr or body < DISPLACE_ATR * atr or self.body_ratio(i) < DISPLACE_BODY:
            return False
        return self.close_loc(i) >= 0.75 if side == "bull" else self.close_loc(i) <= 0.25

    def gaps(self, since=2):
        """Every FVG made from candle `since` on, filled or not: (i of candle 3, side, low, high)."""
        out = []
        for i in range(max(2, since), self.n):
            floor = MIN_GAP_ATR * (self.atr_before[i] or self.atr)
            if self.l[i] > self.h[i - 2] and self.l[i] - self.h[i - 2] >= floor:
                out.append((i, "bull", self.h[i - 2], self.l[i]))
            elif self.h[i] < self.l[i - 2] and self.l[i - 2] - self.h[i] >= floor:
                out.append((i, "bear", self.h[i], self.l[i - 2]))
        return out

    def _track(self, side, low, high, after, close_ends):
        """
        How price has treated a zone since candle `after`: (alive, touches, % mitigated, distal swept).
        An FVG ends when a wick trades through it; an OB when a candle closes beyond its far edge.
        """
        touches, inside, deepest, swept = 0, False, None, False
        for j in range(after + 1, self.n):
            if side == "bull":
                entered, reach = self.l[j] < high, self.l[j]
                through = self.c[j] < low if close_ends else reach <= low
                swept = swept or (close_ends and reach < low <= self.c[j])
            else:
                entered, reach = self.h[j] > low, self.h[j]
                through = self.c[j] > high if close_ends else reach >= high
                swept = swept or (close_ends and reach > high >= self.c[j])
            if through:
                return False, touches, 100, swept
            if entered:
                deepest = reach if deepest is None else (min(deepest, reach) if side == "bull" else max(deepest, reach))
                touches += 0 if inside else 1
            inside = entered
        if deepest is None:
            return True, 0, 0, False
        depth = (high - deepest) if side == "bull" else (deepest - low)
        return True, touches, max(0, min(100, round(depth / (high - low) * 100))), swept

    def _flags(self, side, move, k, low, high):
        """Why a zone may matter: the move from it broke structure, liquidity was taken just before it, or it
        formed inside a range; and its size against the ATR."""
        way = "up" if side == "bull" else "down"
        broke = any(e["dir"] == way and move <= e["i"] <= move + 3 for e in self.events())
        before = range(max(0, k - 22), max(0, k - 2))
        near = range(max(0, k - 2), k + 1)
        took = bool(before) and (min(self.l[j] for j in near) < min(self.l[j] for j in before) if side == "bull"
                                 else max(self.h[j] for j in near) > max(self.h[j] for j in before))
        flat = self.range_at(k)
        atr = self.atr_before[move] or self.atr
        return {"broke": broke, "took": took, "in_range": bool(flat and flat[2]), "size": round((high - low) / atr, 1) if atr else None}

    def fvgs(self, since=2):
        out = []
        for i, side, low, high in self.gaps(since):
            alive, touches, pct, _ = self._track(side, low, high, i, close_ends=False)
            if alive:
                out.append({"kind": "FVG", "side": side, "lo": low, "hi": high, "i": i - 1, "touches": touches,
                            "pct": pct, "vol": self.rvol(i - 1), "disp": self.displaced(i - 1, side),
                            **self._flags(side, i - 1, i - 2, low, high)})
        return out

    def failed_zones(self, since=2):
        """
        Blocks and gaps that failed - a completed close beyond the far edge - and are not yet broken back the
        other way: breaker candidates (blocks) and inverse-FVG candidates (gaps), now facing the other side,
        with whether price has come back to test them from that side.
        """
        out, used = [], set()
        candidates = [(i, side, low, high, "IFVG", i - 1) for i, side, low, high in self.gaps(since)]
        for i, side, _, _ in self.gaps(since):
            for k in range(i - 2, max(-1, i - 2 - OB_LOOKBACK), -1):
                if (side == "bull" and self.c[k] < self.o[k]) or (side == "bear" and self.c[k] > self.o[k]):
                    if k not in used:
                        used.add(k)
                        candidates.append((i, side, self.l[k], self.h[k], "breaker", k))
                    break
        for i, side, low, high, kind, k in candidates:
            fail = next((j for j in range(i + 1, self.n) if (self.c[j] < low if side == "bull" else self.c[j] > high)), None)
            if fail is None:
                continue
            later = range(fail + 1, self.n)
            if any((self.c[j] > high if side == "bull" else self.c[j] < low) for j in later):
                continue                                   # broken back through: no longer a candidate
            retested = any((self.h[j] >= low if side == "bull" else self.l[j] <= high) for j in later)
            out.append({"kind": kind, "side": "bear" if side == "bull" else "bull", "lo": low, "hi": high, "i": k,
                        "failed_t": self.t[fail], "retested": retested})
        return out

    def order_blocks(self, since=2):
        out, used = [], set()
        for i, side, _, _ in self.gaps(since):
            for k in range(i - 2, max(-1, i - 2 - OB_LOOKBACK), -1):
                if (side == "bull" and self.c[k] < self.o[k]) or (side == "bear" and self.c[k] > self.o[k]):
                    break
            else:
                continue
            if k in used:
                continue
            used.add(k)
            alive, touches, pct, swept = self._track(side, self.l[k], self.h[k], i, close_ends=True)
            if alive:
                out.append({"kind": "OB", "side": side, "lo": self.l[k], "hi": self.h[k], "i": k, "touches": touches,
                            "pct": pct, "swept": swept, "vol": self.rvol(i - 1), "disp": self.displaced(i - 1, side),
                            **self._flags(side, i - 1, k, self.l[k], self.h[k])})
        return out

    def events(self):
        if self._events is None:
            self._events = self.structure()["events"]
        return self._events

    def legs(self):
        """
        Swing-to-swing legs, the last one still open to the latest close: direction, size in ATR, candles,
        efficiency (net move over the path of closes), median RVOL, displacement candles, and its size as a
        share of the leg before (a pullback's depth).
        """
        highs, lows = self.swings()
        seq = []
        for i, kind in sorted([(i, "H") for i in highs] + [(i, "L") for i in lows]):
            if seq and seq[-1][1] == kind:
                prev = seq[-1][0]
                if (kind == "H" and self.h[i] > self.h[prev]) or (kind == "L" and self.l[i] < self.l[prev]):
                    seq[-1] = (i, kind)
            else:
                seq.append((i, kind))
        points = [(i, self.h[i] if kind == "H" else self.l[i]) for i, kind in seq] + [(self.n - 1, self.c[-1])]
        legs = []
        for (a, pa), (b, pb) in zip(points, points[1:]):
            if b <= a:
                continue
            move, atr = pb - pa, self.atr_before[a] or self.atr
            path = sum(abs(self.c[x] - self.c[x - 1]) for x in range(a + 1, b + 1)) or 1e-9
            vols = [v for v in (self.rvol(x) for x in range(a + 1, b + 1)) if v is not None]
            side = "bull" if move > 0 else "bear"
            legs.append({"dir": "up" if move > 0 else "down", "atr": round(abs(move) / atr, 1) if atr else None,
                         "bars": b - a, "eff": round(min(1.0, abs(self.c[b] - self.c[a]) / path), 2),   # closes at both ends
                         "vol": round(statistics.median(vols), 1) if vols else None,
                         "disp": sum(1 for x in range(a + 1, b + 1) if self.displaced(x, side)),
                         "t": self.t[b], "open": b == self.n - 1, "start": pa, "end": pb,
                         "pace": round(abs(move) / atr / (b - a), 2) if atr else None})      # ATR per candle
        for before, leg in zip(legs, legs[1:]):
            leg["share"] = round(leg["atr"] / before["atr"] * 100) if before["atr"] and leg["atr"] is not None else None
        for k, leg in enumerate(legs):        # did it reach beyond the last leg the same way (a new extreme)?
            prior = next((x for x in reversed(legs[:k]) if x["dir"] == leg["dir"]), None)
            leg["new_extreme"] = None if prior is None else (leg["end"] > prior["end"] if leg["dir"] == "up" else leg["end"] < prior["end"])
        return legs[-LEGS_SHOWN:]

    def effort(self):
        """The last 8 candles against the 8 before: volume, body size and net progress - effort against result."""
        n = EFFORT_BARS
        if self.n < 2 * n + 1:
            return None
        now, then = range(self.n - n, self.n), range(self.n - 2 * n, self.n - n)
        atr = self.atr_before[self.n - n] or self.atr
        body = lambda rows: sum(abs(self.c[j] - self.o[j]) for j in rows) / n
        vol = None
        if self.v is not None and not any(self.n - 2 * n < s for s in self.starts if s > 0):
            a, b = [self.v[j] for j in now if self.v[j] > 0], [self.v[j] for j in then if self.v[j] > 0]
            vol = round(statistics.median(a) / statistics.median(b), 1) if a and b else None
        progress = abs(self.c[-1] - self.c[-n - 1]) / atr if atr else None
        before = abs(self.c[-n - 1] - self.c[-2 * n - 1]) / atr if atr else None
        ranges = lambda rows: sum(self.h[j] - self.l[j] for j in rows) / n
        return {"vol": vol, "body": round(body(now) / body(then), 1) if body(then) else None,
                "range": round(ranges(now) / ranges(then), 1) if ranges(then) else None,
                "progress": round(progress, 1) if progress is not None else None,
                "before": round(before, 1) if before is not None else None,
                # progress bought per unit of volume, now against before: under 1 means the effort buys less
                "per_vol": round((progress / vol) / before, 2) if vol and before and before >= 0.5 and progress is not None
                else None}                       # only against a real earlier move: a near-zero one makes the ratio meaningless

    def expansion(self, last=4):
        """Compression turning into expansion: a candle at least 1.5 ATR wide straight after a consolidation."""
        out = []
        for j in range(max(RANGE_BARS + 1, self.n - last), self.n):
            flat = self.range_at(j - 1)
            if flat and flat[2] and self.atr_before[j] and self.h[j] - self.l[j] >= TRIGGERS["expansion_range"] * self.atr_before[j]:
                out.append({"t": self.t[j], "dir": "up" if self.c[j] > self.o[j] else "down", "vol": self.rvol(j)})
        return out

    def regime(self):
        """Measures for the regime: efficiency, ATR against its normal level, overlap - and the plain reading of them."""
        n = REGIME_BARS
        if self.n < n + 2:
            return None
        path = sum(abs(self.c[j] - self.c[j - 1]) for j in range(self.n - n, self.n))
        er = abs(self.c[-1] - self.c[-n - 1]) / path if path else 0.0
        normal = statistics.median([a for a in self.atr_before[-ATR_NORMAL_BARS:] if a]) or self.atr
        ratio = self.atr / normal if normal else 1.0
        laps = [max(0.0, min(self.h[j], self.h[j - 1]) - max(self.l[j], self.l[j - 1])) / max(self.h[j] - self.l[j], 1e-9)
                for j in range(self.n - 12, self.n)]
        overlap = sum(laps) / len(laps)
        reading = ("abnormal volatility" if ratio >= 2 else "trending" if er >= 0.5 else
                   "compressing" if ratio <= 0.7 and er <= 0.3 else "consolidating" if er <= 0.3 else "mixed")
        return {"er": round(er, 2), "atr_x": round(ratio, 1), "overlap": round(overlap, 2), "reading": reading}

    def swings(self):
        highs = [i for i in range(2, self.n - 2) if self.h[i] > max(self.h[i - 2], self.h[i - 1])
                 and self.h[i] >= max(self.h[i + 1], self.h[i + 2])]
        lows = [i for i in range(2, self.n - 2) if self.l[i] < min(self.l[i - 2], self.l[i - 1])
                and self.l[i] <= min(self.l[i + 1], self.l[i + 2])]
        return highs, lows

    def structure(self):
        """
        BOS and CHoCH by closes through confirmed swings, walking forward with no look-ahead: a swing
        counts only from the candle that confirms it. Returns the trend, the events, the last swings.
        """
        highs, lows = self.swings()
        trend, events, hi, lo, hi_done, lo_done, hp, lp = None, [], None, None, True, True, 0, 0
        for j in range(self.n):
            while hp < len(highs) and highs[hp] + 2 <= j:
                hi, hi_done, hp = highs[hp], False, hp + 1
            while lp < len(lows) and lows[lp] + 2 <= j:
                lo, lo_done, lp = lows[lp], False, lp + 1
            if hi is not None and not hi_done and self.c[j] > self.h[hi]:
                events.append({"kind": "CHoCH" if trend == "down" else "BOS", "dir": "up", "level": self.h[hi],
                               "i": j, "t": self.t[j], "vol": self.rvol(j), "disp": self.displaced(j, "bull")})
                trend, hi_done = "up", True
            if lo is not None and not lo_done and self.c[j] < self.l[lo]:
                events.append({"kind": "CHoCH" if trend == "up" else "BOS", "dir": "down", "level": self.l[lo],
                               "i": j, "t": self.t[j], "vol": self.rvol(j), "disp": self.displaced(j, "bear")})
                trend, lo_done = "down", True
        for e in events:                     # a break closed back within a few candles failed
            back = next((j for j in range(e["i"] + 1, min(self.n, e["i"] + 1 + FAIL_BARS))
                         if (self.c[j] < e["level"] if e["dir"] == "up" else self.c[j] > e["level"])), None)
            e["failed"] = self.t[back] if back is not None else None
        seq = []
        if len(highs) >= 2:
            seq.append("higher high" if self.h[highs[-1]] > self.h[highs[-2]] else "lower high")
        if len(lows) >= 2:
            seq.append("higher low" if self.l[lows[-1]] > self.l[lows[-2]] else "lower low")
        protected = None             # the swing whose holding keeps the structure: the one that launched the last break
        if events:
            last = events[-1]
            pool = [i for i in (lows if last["dir"] == "up" else highs) if i + 2 <= last["i"]]
            if pool:
                k = pool[-1]
                protected = {"kind": "low" if last["dir"] == "up" else "high",
                             "level": self.l[k] if last["dir"] == "up" else self.h[k], "t": self.t[k]}
        return {"trend": trend, "events": events, "seq": seq, "protected": protected,
                "swing_high": self.h[highs[-1]] if highs else None, "swing_low": self.l[lows[-1]] if lows else None,
                "swing_high_t": self.t[highs[-1] + 2] if highs else None,     # when each was confirmed
                "swing_low_t": self.t[lows[-1] + 2] if lows else None}

    def equal_levels(self):
        """Equal highs and lows that price has not traded through since: [(name, level, 'high'|'low', id)]."""
        out, tol = [], EQUAL_ATR * self.atr
        highs, lows = self.swings()
        for points, values, kind in ((highs, self.h, "high"), (lows, self.l, "low")):
            for a_pos, a in enumerate(points):
                for b in points[a_pos + 1:]:
                    if abs(values[a] - values[b]) > tol:
                        continue
                    level = max(values[a], values[b]) if kind == "high" else min(values[a], values[b])
                    after = range(b + 1, self.n)
                    taken = any(self.h[j] > level for j in after) if kind == "high" else any(self.l[j] < level for j in after)
                    if not taken:
                        out.append((f"equal {kind}s {self.name}", level, kind,
                                    f"EQ{kind[0].upper()}-{self.name}-{self.t[b]:%Y%m%dT%H%MZ}"))
        return out

    def range_at(self, end):
        """(range in ATRs, efficiency ratio, consolidating?) over the 12 candles ending at `end`."""
        start = end - RANGE_BARS + 1
        if start < 1 or not self.atr_before[start]:
            return None
        part = range(start, end + 1)
        span = max(self.h[j] for j in part) - min(self.l[j] for j in part)
        path = sum(abs(self.c[j] - self.c[j - 1]) for j in part)
        er = abs(self.c[end] - self.c[start - 1]) / path if path else 0.0
        in_atr = span / self.atr_before[start]
        return round(in_atr, 1), round(er, 2), in_atr <= RANGE_ATR and er <= RANGE_ER

    def consolidation(self):
        """(range in ATRs, efficiency ratio, consolidating?) over the last 12 candles."""
        return self.range_at(self.n - 1) if self.n else None


def _session_levels(hourly):
    """Yesterday's and last week's high and low, on CME sessions: (name, level, kind, taken today, id)."""
    local = hourly.tz_convert(NY)
    days = [(ts + timedelta(hours=6)).date() for ts in local.index]
    sessions = sorted(set(days))
    out = []
    if len(sessions) < 2:
        return out
    today, yesterday = sessions[-1], sessions[-2]
    high, low = list(hourly["High"]), list(hourly["Low"])
    pick = lambda keep: [i for i, d in enumerate(days) if keep(d)]
    now_rows = pick(lambda d: d == today)
    t_high, t_low = max(high[i] for i in now_rows), min(low[i] for i in now_rows)
    rows = pick(lambda d: d == yesterday)
    out += [("yesterday's high", max(high[i] for i in rows), "high", t_high > max(high[i] for i in rows), f"PDH-{yesterday}"),
            ("yesterday's low", min(low[i] for i in rows), "low", t_low < min(low[i] for i in rows), f"PDL-{yesterday}")]
    week = lambda d: d.isocalendar()[:2]
    weeks = sorted(set(week(d) for d in sessions))
    if len(weeks) >= 2 and weeks[-2] != week(today):
        rows = pick(lambda d: week(d) == weeks[-2])
        since = pick(lambda d: week(d) == weeks[-1])
        w_high, w_low = max(high[i] for i in rows), min(low[i] for i in rows)
        tag = f"{weeks[-2][0]}-W{weeks[-2][1]:02d}"
        out += [("last week's high", w_high, "high", max(high[i] for i in since) > w_high, f"PWH-{tag}"),
                ("last week's low", w_low, "low", min(low[i] for i in since) < w_low, f"PWL-{tag}")]
    return out


def _intraday_sessions(m15, label):
    """Today's Asia and London session highs and lows (UTC hours), from completed 15m candles."""
    out, today = [], m15.t[-1].date()
    for name, (first, last) in SESSIONS_UTC.items():
        rows = [j for j in range(m15.n) if m15.t[j].date() == today and first <= m15.t[j].hour < last]
        if not rows:
            continue
        done = m15.t[-1].hour >= last
        note = "" if done else " (session still open)"
        high, low = max(m15.h[j] for j in rows), min(m15.l[j] for j in rows)
        after = range(rows[-1] + 1, m15.n)
        out += [{"name": f"today's {name} high{note}", "level": high, "kind": "high",
                 "taken": any(m15.h[j] > high for j in after), "id": f"{label}-{name[:2].upper()}H-{today}"},
                {"name": f"today's {name} low{note}", "level": low, "kind": "low",
                 "taken": any(m15.l[j] < low for j in after), "id": f"{label}-{name[:2].upper()}L-{today}"}]
    return out


def _sweeps(m15, levels, start):
    """15m candles from `start` that traded through a level and closed back: the latest per level."""
    found = {}
    for x in levels:
        for j in range(start, m15.n):
            if x["kind"] == "high" and m15.h[j] > x["level"] > m15.c[j] or \
                    x["kind"] == "low" and m15.l[j] < x["level"] < m15.c[j]:
                found[x["name"]] = {"name": x["name"], "level": x["level"], "kind": x["kind"], "i": j,
                                    "t": m15.t[j], "vol": m15.rvol(j), "loc": m15.close_loc(j)}
    return sorted(found.values(), key=lambda s: s["t"])


def _reaction(m15, zone, start, events):
    """The 15m approach, interaction and departure at a higher-timeframe zone, or None if not reached."""
    touch = next((j for j in range(start, m15.n) if m15.l[j] <= zone["hi"] and m15.h[j] >= zone["lo"]), None)
    if touch is None:
        return None
    bull, height = zone["side"] == "bull", (zone["hi"] - zone["lo"]) or 1e-9
    before = list(range(max(0, touch - 4), touch))
    overlaps = [max(0.0, min(m15.h[j], m15.h[j - 1]) - max(m15.l[j], m15.l[j - 1])) / max(m15.h[j] - m15.l[j], 1e-9)
                for j in before if j > 0]
    vols = [v for v in (m15.rvol(j) for j in before) if v is not None]
    depth = (zone["hi"] - m15.l[touch]) if bull else (m15.h[touch] - zone["lo"])
    after = list(range(touch + 1, min(m15.n, touch + 5)))
    away = None
    if after and m15.atr_before[touch]:
        move = m15.c[after[-1]] - m15.c[touch]
        away = round((move if bull else -move) / m15.atr_before[touch], 1)
    beyond = [j for j in after if (m15.c[j] < zone["lo"] if bull else m15.c[j] > zone["hi"])]
    inside = sum(1 for j in [touch] + after if zone["lo"] <= m15.c[j] <= zone["hi"])     # time spent in the area
    shift = [e for e in events if e["i"] > touch]
    return {
        "t": m15.t[touch],
        "approach": {"overlap": round(sum(overlaps) / len(overlaps), 2) if overlaps else None,
                     "body": round(sum(m15.body_ratio(j) for j in before) / len(before), 2) if before else None,
                     "vol": round(statistics.median(vols), 1) if vols else None},
        "touch": {"depth": max(0, min(150, round(depth / height * 100))), "loc": round(m15.close_loc(touch), 2),
                  "vol": m15.rvol(touch)},
        "away": {"atr": away, "bars": len(after), "vol": max((v for v in (m15.rvol(j) for j in after) if v is not None),
                                                             default=None),
                 "closed_beyond": len(beyond), "inside": inside, "shift": shift[-1] if shift else None},
    }


def _interactions(m15, zone, start, events, limit=4):
    """
    Every separate visit to a zone since it formed (a visit ends when price has stayed out of it for two
    candles), each measured like _reaction: the oldest first, at most `limit` (the latest ones).
    """
    out, s = [], start
    while s < m15.n:
        seen = _reaction(m15, zone, s, events)
        if not seen:
            break
        out.append(seen)
        touch = m15.t.index(seen["t"])
        j, outside = touch + 1, 0
        while j < m15.n and outside < 2:
            outside = outside + 1 if (m15.h[j] < zone["lo"] or m15.l[j] > zone["hi"]) else 0
            j += 1
        if outside < 2:
            break
        s = j
    return out[-limit:]


def approach_kind(a):
    """How price came into an area: corrective (overlapping, small bodies) or aggressive (wide bodies, little overlap)."""
    if a.get("overlap") is None or a.get("body") is None:
        return "unclear"
    if a["overlap"] >= 0.5 and a["body"] < 0.5:
        return "corrective"
    if a["body"] >= 0.6 or a["overlap"] < 0.35:
        return "aggressive"
    return "mixed"


def reaction_word(d):
    """The departure in words: acceptance through the far edge, or a strong, modest or weak rejection."""
    if d["closed_beyond"] >= 2:
        return "accepted (closed through)"
    if d["atr"] is None:
        return "no departure yet"
    return "strong rejection" if d["atr"] >= 1.0 else "modest rejection" if d["atr"] >= 0.4 else "weak reaction"


def liquidity_outcomes(m15, levels, bars=96):
    """
    Each liquidity level taken in the last `bars` 15m candles: when, and what followed in the next four
    candles - rejection (closed back, how far away) or acceptance (two or more closes beyond).
    """
    out = []
    first = max(1, m15.n - bars)
    for x in levels:
        high = x["kind"] == "high"
        j = next((k for k in range(first, m15.n) if (m15.h[k] > x["level"] if high else m15.l[k] < x["level"])
                  and (m15.h[k - 1] <= x["level"] if high else m15.l[k - 1] >= x["level"])), None)
        if j is None:
            continue
        after = range(j, min(m15.n, j + 5))
        beyond = sum(1 for k in after if (m15.c[k] > x["level"] if high else m15.c[k] < x["level"]))
        atr = m15.atr_before[j] or m15.atr
        last = m15.c[min(m15.n - 1, j + 4)]
        away = round(((x["level"] - last) if high else (last - x["level"])) / atr, 1) if atr else None
        out.append({"name": x["name"], "level": x["level"], "kind": x["kind"], "t": m15.t[j],
                    "outcome": "accepted" if beyond >= 2 else "rejected" if j + 1 < m15.n else "just taken",
                    "away": away, "closes_beyond": beyond, "bars": len(after) - 1})
    return sorted(out, key=lambda o: o["t"])


RANGE_LOOKBACK = 6        # a 1H range ending up to 6 candles ago still frames price (for breakouts)
RANGE_MAX = 48            # ...and is followed back at most 48 hourly candles
EDGE_SHARE = 1 / 3        # the outer thirds of the box are its edges; the middle third is rotation


def range_map(h1, m15, liquidity, atr1h):
    """
    The 1H trading range, when there is one: its box (from the run of consolidating 1H windows), how long it
    has held, where price sits in it, how often each edge was tested, breakouts that failed (traded beyond,
    closed back inside within two 15m candles) and acceptance outside (two 1H closes beyond), with liquidity
    split into internal (inside the box) and external (outside). None when the 1H market is not ranging.
    """
    if not atr1h or h1.n < RANGE_BARS + 2:
        return None
    end = next((e for e in range(h1.n - 1, max(RANGE_BARS, h1.n - 1 - RANGE_LOOKBACK), -1)
                if (h1.range_at(e) or (0, 0, False))[2]), None)
    if end is None:
        return None
    start = end
    while start - 1 >= RANGE_BARS and end - start < RANGE_MAX and (h1.range_at(start - 1) or (0, 0, False))[2]:
        start -= 1
    first = start - RANGE_BARS + 1
    hi = max(h1.h[j] for j in range(first, end + 1))
    lo = min(h1.l[j] for j in range(first, end + 1))
    if hi <= lo:
        return None
    since = h1.t[first]
    price = m15.c[-1]
    pos = (price - lo) / (hi - lo)
    after = [j for j in range(m15.n) if m15.t[j] >= since]
    near = 0.15 * atr1h

    def touches(test):
        count, last = 0, -9
        for j in after:
            if test(j):
                if j - last > 2:
                    count += 1
                last = j
        return count

    failed = []
    for side, beyond, back in (("above", lambda j: m15.h[j] > hi + 0.05 * atr1h, lambda k: m15.c[k] < hi),
                               ("below", lambda j: m15.l[j] < lo - 0.05 * atr1h, lambda k: m15.c[k] > lo)):
        j = after[0] if after else m15.n
        while j < m15.n:
            if beyond(j):
                if any(back(k) for k in range(j, min(m15.n, j + 3))):
                    failed.append({"side": side, "t": m15.t[j]})
                    j += 3
                    continue
            j += 1
    accepted = None
    for j in range(end + 1, h1.n):
        for side, test in (("above", lambda k: h1.c[k] > hi), ("below", lambda k: h1.c[k] < lo)):
            if j >= 1 and test(j) and test(j - 1) and (j - 1) > end:
                accepted = accepted or {"side": side, "t": h1.t[j]}
    where = ("above the box" if price > hi else "below the box" if price < lo else
             "upper edge" if pos >= 1 - EDGE_SHARE else "lower edge" if pos <= EDGE_SHARE else "middle")
    return {"hi": hi, "lo": lo, "since": since, "hours": end - first + 1, "size_atr": round((hi - lo) / atr1h, 1),
            "pos": round(pos * 100), "where": where, "ended": end < h1.n - 1,
            "top_tests": touches(lambda j: m15.h[j] >= hi - near), "bottom_tests": touches(lambda j: m15.l[j] <= lo + near),
            "failed": failed[-4:], "accepted": accepted,
            "internal": [x["name"] for x in liquidity if lo < x["level"] < hi and not x["taken"]],
            "external": [x["name"] for x in liquidity if not lo <= x["level"] <= hi and not x["taken"]]}


def range_place(box, level):
    """Where a price sits in the range box: upper edge, middle, lower edge, or outside it."""
    if not box or level is None:
        return None
    if level > box["hi"]:
        return "above the box"
    if level < box["lo"]:
        return "below the box"
    pos = (level - box["lo"]) / (box["hi"] - box["lo"])
    return "upper edge" if pos >= 1 - EDGE_SHARE else "lower edge" if pos <= EDGE_SHARE else "middle"


# ---------------------------------------------------------------- one market
def read_asset(symbol, fetch=None, now=None, cache=None):
    """Everything the chart says about one market, as plain data. Raises if prices cannot be read."""
    fetch = fetch or provider()[1]
    now = now or datetime.now(timezone.utc)
    cache = {} if cache is None else cache
    hourly = _bars(symbol, "1h", "1mo", fetch)
    quarter = _bars(symbol, "15m", "5d", fetch)
    if hourly is None or quarter is None:
        raise ValueError("no candles")
    found, trust_from = _switches(symbol, hourly, fetch, cache, now)
    forming = quarter.iloc[-1] if quarter.index[-1] + STEP["15m"] > now else None   # the candle still open
    forming_t = quarter.index[-1].to_pydatetime() if forming is not None else None
    feed = feed_state(hourly, quarter)
    final_h, final_q = _final(hourly, now), _final(quarter, now)    # a delayed feed's newest candle is not final yet
    hourly = _completed(hourly, STEP["1H"], final_h)
    quarter = _completed(quarter, STEP["15m"], final_q)
    if len(hourly) < 30 or len(quarter) < LTF_BARS:
        raise ValueError("too few completed candles")
    hourly, h_starts = _on_today_contract(hourly, found, trust_from)
    quarter, q_starts = _on_today_contract(quarter, found, trust_from)
    four = _completed(_four_hour(hourly), STEP["4H"], final_h)
    f_starts = sorted(set([0] + [int((four.index < when).sum()) for when, _ in found]))
    charts = {"1H": Chart(hourly, h_starts, "1H"), "4H": Chart(four, f_starts, "4H")}
    m15 = Chart(quarter, q_starts, "15m")
    price, last_t = m15.c[-1], m15.t[-1]
    label = next((LABEL[a] for a, s in SYMBOLS.items() if s == symbol), symbol)

    zones = []
    for name, chart in charts.items():
        oldest = now - timedelta(days=HTF_DAYS[name])
        since = next((i for i, t in enumerate(chart.t) if t >= oldest), chart.n)
        for zone in chart.fvgs(since) + chart.order_blocks(since):
            zone.update(tf=name, t=chart.t[zone["i"]])
            zone["id"] = f"{label}-{name}-{zone['kind']}-{zone['side']}-{zone['t']:%Y%m%dT%H%MZ}"
            zones.append(zone)
    # 15m zones count only when structurally relevant: they broke structure, or the move was a displacement
    # on elevated volume, or liquidity was taken first
    for zone in m15.fvgs(max(2, m15.n - LTF_ZONE_BARS)) + m15.order_blocks(max(2, m15.n - LTF_ZONE_BARS)):
        if zone["broke"] or zone["took"] or (zone["disp"] and (zone["vol"] or 0) >= ELEVATED):
            zone.update(tf="15m", t=m15.t[zone["i"]])
            zone["id"] = f"{label}-15m-{zone['kind']}-{zone['side']}-{zone['t']:%Y%m%dT%H%MZ}"
            zones.append(zone)
    lows15, highs15 = [], []
    hs, ls = m15.swings()
    for i in ls:
        if not any(m15.l[j] < m15.l[i] for j in range(i + 1, m15.n)):
            lows15.append((m15.l[i], m15.t[i]))
    for i in hs:
        if not any(m15.h[j] > m15.h[i] for j in range(i + 1, m15.n)):
            highs15.append((m15.h[i], m15.t[i]))
    rank = lambda z: (-(2 * z["broke"] + z["disp"] + z["took"] + (not z["touches"]) + ((z["vol"] or 0) >= ELEVATED)
                        - 2 * z.get("in_range", False)), min(abs(z["lo"] - price), abs(z["hi"] - price)))
    picked = []
    for name in ("4H", "1H", "15m"):
        mine = [z for z in zones if z["tf"] == name]
        inside = [z for z in mine if z["lo"] <= price <= z["hi"]]
        below = sorted((z for z in mine if z["hi"] < price), key=lambda z: price - z["hi"])[:NEAREST + 1]
        above = sorted((z for z in mine if z["lo"] > price), key=lambda z: z["lo"] - price)[:NEAREST + 1]
        picked += (inside + sorted(below + above, key=rank))[:ZONES_PER_TF]

    liquidity = [{"name": n, "level": lv, "kind": k, "taken": t, "id": f"{label}-{i}"}
                 for n, lv, k, t, i in _session_levels(hourly)]
    for chart in charts.values():
        for n, lv, k, i in chart.equal_levels():
            liquidity.append({"name": n, "level": lv, "kind": k, "taken": False, "id": f"{label}-{i}"})
    liquidity += _intraday_sessions(m15, label)
    kept = [x for x in liquidity if not x["name"].startswith("equal")]
    for name in charts:
        for kind, side in (("high", lambda x: x["level"] > price), ("low", lambda x: x["level"] < price)):
            near = sorted((x for x in liquidity if x["name"] == f"equal {kind}s {name}" and side(x)),
                          key=lambda x: abs(x["level"] - price))
            kept += near[:1]

    start = m15.n - LTF_BARS
    s15 = m15.structure()
    fresh = []
    for zone in m15.fvgs(start) + m15.order_blocks(start):
        zone.update(tf="15m", t=m15.t[zone["i"]])
        fresh.append(zone)
    near_first = sorted(picked, key=lambda z: 0 if z["lo"] <= price <= z["hi"] else min(abs(z["lo"] - price), abs(z["hi"] - price)))
    inducement = []      # an untaken 15m swing between price and the nearest 1H/4H zone: liquidity price may take first
    for side, pool in (("bull", lows15), ("bear", highs15)):
        zone = next((z for z in near_first if z["side"] == side and z["tf"] in ("1H", "4H") and
                     (z["hi"] < price if side == "bull" else z["lo"] > price)), None)
        if zone:
            between = [(lv, t) for lv, t in pool if (zone["hi"] < lv < price if side == "bull" else price < lv < zone["lo"])]
            if between:
                lv, t = min(between, key=lambda x: abs(x[0] - price))
                inducement.append({"level": lv, "t": t, "zone": zone})
    reactions = []
    for zone in near_first:
        made = zone["t"] + STEP[zone["tf"]]     # a zone exists only once its candle has closed: no earlier touches
        visits = _interactions(m15, zone, next((j for j in range(m15.n) if m15.t[j] >= made), m15.n), s15["events"])
        recent_visits = [v for v in visits if v["t"] >= m15.t[start]]
        if recent_visits:
            seen = dict(recent_visits[-1])
            seen["history"] = [v for v in visits if v["t"] < seen["t"]]      # earlier visits, to compare with
            reactions.append((zone, seen))
        if len(reactions) >= REACTIONS:
            break
    recent = [v for v in (m15.rvol(j) for j in range(m15.n - 4, m15.n)) if v is not None]
    session_recent = [v for v in (m15.rvol_session(j) for j in range(m15.n - 4, m15.n)) if v is not None]
    atr1h = charts["1H"].atr
    for x in kept:                       # levels close together form a cluster: a stronger magnet and test
        x["cluster"] = sum(1 for y in kept if y is not x and abs(y["level"] - x["level"]) <= CLUSTER_ATR * atr1h)
    failed = []
    for name, chart in charts.items():
        oldest = now - timedelta(days=HTF_DAYS[name])
        since = next((i for i, t in enumerate(chart.t) if t >= oldest), chart.n)
        mine = chart.failed_zones(since)
        for z in mine:
            z.update(tf=name, t=chart.t[z["i"]])
        failed += sorted(mine, key=lambda z: min(abs(z["lo"] - price), abs(z["hi"] - price)))[:1]
    provisional = None
    if forming is not None:
        made = m15.v is not None and float(forming["Volume"] or 0) > 0
        base = [v for v in (m15.v or [])[-VOL_BARS:] if v > 0]
        minutes = max(0, int((final_q - forming_t).total_seconds() // 60))     # minutes of it the feed has shown
        share = max(1, min(15, minutes)) / 15         # how much of the candle has passed, so volume is compared fairly
        provisional = {"t": forming_t, "o": float(forming["Open"]), "h": float(forming["High"]),
                       "l": float(forming["Low"]), "c": float(forming["Close"]), "minutes": minutes,
                       "vol": round(float(forming["Volume"]) / statistics.median(base), 1) if made and base else None,
                       "projected": round(float(forming["Volume"]) / share / statistics.median(base), 1) if made and base else None,
                       "range_atr": round((float(forming["High"]) - float(forming["Low"])) / m15.atr, 1) if m15.atr else None}
    # data freshness: how old the newest completed candle is, and what is missing or repeated
    gaps = 0
    for j in range(max(1, m15.n - 96), m15.n):
        step = (m15.t[j] - m15.t[j - 1]) / STEP["15m"]
        daily_break = m15.t[j - 1].hour in (20, 21, 22) or m15.t[j - 1].weekday() >= 4
        if step > 1 and not daily_break:
            gaps += int(step) - 1
    freshness = {"last_candle_end": (last_t + STEP["15m"]).isoformat(timespec="minutes"),
                 "age_minutes": int((now - last_t - STEP["15m"]).total_seconds() // 60),
                 "missing_24h": gaps, "duplicates": quarter.attrs.get("duplicates", 0) + hourly.attrs.get("duplicates", 0),
                 "volume": m15.v is not None, "rolled": bool(found), "roll_window": rolls.in_window(symbol, now)
                 if symbol in rolls.ROLLING else False, "session": next((n for n, (a, b) in SESSIONS_UTC.items()
                                                                         if a <= now.hour < b), "New York" if 12 <= now.hour < 21 else "after hours")}
    if feed:
        freshness["feed"] = feed
    # repeated pressure on the 1H protected swing: 15m candles testing it in the last 2 hours
    s1h = charts["1H"].structure()
    tests = 0
    if s1h["protected"]:
        level, near = s1h["protected"]["level"], TRIGGERS["pressure_atr"] * atr1h
        tests = sum(1 for j in range(m15.n - 8, m15.n) if (m15.l[j] <= level + near and m15.c[j] > level
                    if s1h["protected"]["kind"] == "low" else m15.h[j] >= level - near and m15.c[j] < level))
    return {
        "symbol": symbol, "price": price, "t": last_t, "stale": now - last_t > STALE + STEP["15m"],
        "zones": picked, "liquidity": kept, "sweeps": _sweeps(m15, kept, start), "fresh": fresh,
        "reactions": reactions, "s4h": charts["4H"].structure(), "s1h": s1h, "s15": s15,
        "s15_start": m15.t[start], "range": m15.consolidation(),
        "flow": round(statistics.median(recent), 1) if recent else None,
        "move_2h": round((m15.c[-1] / m15.c[-9] - 1) * 100, 2) if m15.n > 9 else None,
        "volume": m15.v is not None, "history_from": hourly.index[0].to_pydatetime(), "switched": bool(found),
        "all_zones": zones, "span": (min(charts["1H"].l), max(charts["1H"].h), charts["1H"].atr),
        "recent": [(m15.t[j], m15.c[j]) for j in range(max(0, m15.n - 96), m15.n)],   # 24h of 15m closes
        "legs": {"1H": charts["1H"].legs(), "15m": m15.legs()}, "effort": m15.effort(),
        "regime": {"1H": charts["1H"].regime(), "15m": m15.regime()}, "failed": failed, "provisional": provisional,
        "box": range_map(charts["1H"], m15, kept, charts["1H"].atr),
        "liquidity_taken": liquidity_outcomes(m15, kept),
        "freshness": freshness, "pressure_tests": tests, "inducement": inducement, "expansion": m15.expansion(), "atr1h": atr1h, "atr15": m15.atr,
        "flow_session": round(statistics.median(session_recent), 1) if session_recent else None,
        "last_bar": {"rvol": m15.rvol(m15.n - 1), "body": round(m15.body_ratio(m15.n - 1), 2),
                     "disp": "bull" if m15.displaced(m15.n - 1, "bull") else "bear" if m15.displaced(m15.n - 1, "bear") else None},
        "bars_15m": [(m15.t[j], m15.h[j], m15.l[j], m15.c[j]) for j in range(max(0, m15.n - 96), m15.n)],
        "disp_bars": [(m15.t[j], side, m15.rvol(j)) for j in range(max(0, m15.n - 8), m15.n)
                      for side in ("bull", "bear") if m15.displaced(j, side)],
    }


# ---------------------------------------------------------------- facts for Gemini
def _px(value):
    return f"{value:,.1f}" if value >= 1000 else f"{value:,.2f}"


def _clock(t):
    return t.astimezone(IST).strftime("%I:%M %p").lstrip("0").lower()


def _rv(value):
    return f"RVOL {value:.1f}" if value is not None else "RVOL n/a"


def _zone(z, price):
    where = "price inside" if z["lo"] <= price <= z["hi"] else \
        f"{(z['hi'] / price - 1) * 100:+.2f}%" if z["hi"] < price else f"{(z['lo'] / price - 1) * 100:+.2f}%"
    state = "fresh" if not z["touches"] else f"touched {z['touches']}x, {z['pct']}% in"
    extra = [state, "disp" if z["disp"] else "no disp", _rv(z["vol"])]
    if z.get("size") is not None:
        extra.append(f"{z['size']} ATR tall")
    extra += [flag for key, flag in (("broke", "broke structure"), ("took", "took liquidity first"),
                                     ("in_range", "formed in a range")) if z.get(key)]
    if z.get("swept"):
        extra.append("far edge swept, closed back")
    return f"{z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} [{z['id']}] ({where}; {', '.join(extra)})"


def _structure(name, s):
    bits = [f"trend {s['trend'] or 'unclear'} (from the last break)"] + ([f"swings: {', '.join(s['seq'])}"] if s["seq"] else [])
    if s["swing_high"] is not None and s["swing_low"] is not None:
        bits.append(f"last swings {_px(s['swing_low'])} / {_px(s['swing_high'])}")
    if s.get("protected"):
        bits.append(f"protected {s['protected']['kind']} {_px(s['protected']['level'])}")
    last = s["events"][-2:]
    if last:
        bits.append("; ".join(f"{e['kind']} {e['dir']} through {_px(e['level'])} at {_clock(e['t'])}"
                              f" ({'disp' if e['disp'] else 'no disp'}, {_rv(e['vol'])}"
                              f"{', FAILED - closed back at ' + _clock(e['failed']) if e.get('failed') else ''})" for e in last))
    return f"  {name} structure: " + ", ".join(bits)


def _nearest_levels(levels, price):
    """The levels that matter now: the nearest few above and below price (the market state keeps them all)."""
    above = sorted((x for x in levels if x["level"] >= price), key=lambda x: x["level"] - price)[:LEVELS_SHOWN]
    below = sorted((x for x in levels if x["level"] < price), key=lambda x: price - x["level"])[:LEVELS_SHOWN]
    return above + below


def _legs(name, legs):
    if not legs:
        return f"  {name} legs: too few swings"
    parts = []
    for leg in legs:
        bits = [f"{leg['dir']} {leg['atr']} ATR in {leg['bars']} candles", f"efficiency {leg['eff']:.2f}", _rv(leg["vol"])]
        if leg["disp"]:
            bits.append(f"{leg['disp']} disp")
        if leg.get("share") is not None:
            bits.append(f"{leg['share']}% of the leg before")
        parts.append(("NOW " if leg["open"] else "") + ", ".join(bits))
    same = [l for l in legs if not l["open"]]
    trend = ""
    for direction in ("up", "down"):
        mine = [l for l in same if l["dir"] == direction and l["vol"] is not None]
        if len(mine) >= 2:
            change = "rising" if mine[-1]["vol"] > mine[-2]["vol"] else "falling" if mine[-1]["vol"] < mine[-2]["vol"] else "flat"
            trend += f"; volume on {direction} legs {change} ({mine[-2]['vol']} then {mine[-1]['vol']})"
    return f"  {name} legs, oldest first: " + " | ".join(parts) + trend


def leg_compare(legs, trend):
    """
    Successive legs compared, same direction against same direction: size, pace (ATR per candle), efficiency,
    volume, and whether each reached a new extreme; and the legs against the trend: are they getting deeper,
    faster, more efficient - corrective legs turning impulsive? Words only where the numbers say so.
    """
    done = [l for l in legs if l.get("atr") is not None]
    out = []
    for direction in ("up", "down"):
        mine = [l for l in done if l["dir"] == direction]
        if len(mine) < 2:
            continue
        a, b = mine[-2], mine[-1]
        signs = []
        for key, word in (("atr", "size"), ("pace", "pace"), ("eff", "efficiency"), ("vol", "volume")):
            if a.get(key) is not None and b.get(key) is not None and a[key] > 0:
                ratio = b[key] / a[key]
                if ratio >= 1.2:
                    signs.append(f"{word} up ({a[key]} -> {b[key]})")
                elif ratio <= 0.8:
                    signs.append(f"{word} down ({a[key]} -> {b[key]})")
        better = sum("up (" in x for x in signs if not x.startswith("volume"))
        worse = sum("down (" in x for x in signs if not x.startswith("volume"))
        verdict = "stronger" if better > worse else "weaker" if worse > better else "similar"
        extreme = {True: "made a new extreme", False: "no new extreme", None: ""}[b.get("new_extreme")]
        out.append(f"{direction} legs {verdict}" + (f" ({', '.join(signs)})" if signs else "")
                   + (f"; latest {extreme}" if extreme else "") + (" [still open]" if b["open"] else ""))
    if trend in ("up", "down"):
        against = [l for l in done if l["dir"] != trend and l.get("share") is not None]
        if len(against) >= 2:
            a, b = against[-2], against[-1]
            deeper = b["share"] > a["share"] + 10
            impulsive = (b["eff"] >= 0.7 and b["disp"] > 0) and not (a["eff"] >= 0.7 and a["disp"] > 0)
            words = []
            if deeper:
                words.append(f"deeper ({a['share']}% -> {b['share']}% of the leg before)")
            if b.get("pace") and a.get("pace") and b["pace"] >= 1.2 * a["pace"]:
                words.append(f"faster ({a['pace']} -> {b['pace']} ATR/candle)")
            if impulsive:
                words.append("turning impulsive (efficient, with displacement)")
            out.append(f"legs against the {trend} trend " + (", ".join(words) if words else "not strengthening"))
    return out


def _regime(r):
    out = []
    for tf in ("1H", "15m"):
        g = r["regime"].get(tf)
        if g:
            out.append(f"{tf} efficiency {g['er']:.2f}, ATR {g['atr_x']}x normal, overlap {g['overlap']:.0%} (code reads: {g['reading']})")
    return "  Regime measures: " + ("; ".join(out) or "n/a")


FEED_SAID = {"live": "live exchange feed", "partly live": "live feed on one timeframe, the other about 10 min delayed",
             "delayed": "delayed feed: price now may differ, about 10 min behind"}


def facts(asset, r):
    """One market's chart read as the lines Gemini is given (the memory lines are added by _run)."""
    price = r["price"]
    fr = r.get("freshness") or {}
    head = (f"{LABEL[asset]} ({r['symbol']}): last completed 15m close {_px(price)} at {_clock(r['t'])} IST"
            + (f" (that candle ended {fr['age_minutes']} min before this read; {fr['missing_24h']} candles missing and "
               f"{fr['duplicates']} repeated in the data; {fr['session']} session"
               f"{'; contract roll window' if fr.get('roll_window') else ''}"
               f"{'; ' + FEED_SAID[fr['feed']['mode']] if fr.get('feed') else ''})" if fr else ""))
    if r["stale"]:
        return head + " - no completed 15m candle in the last 90 minutes: market shut."
    lines = [head + ("" if r["volume"] else " - no volume data for this market")]
    if r["switched"]:
        lines.append("  (prices before the last contract switch are put on today's contract)")
    lines.append(_structure("4H", r["s4h"]))
    lines.append(_structure("1H", r["s1h"]))
    lines.append(_legs("1H", r["legs"]["1H"]))
    cmp1 = leg_compare(r["legs"]["1H"], r["s1h"]["trend"])
    if cmp1:
        lines.append("  1H leg comparison: " + "; ".join(cmp1))
    lines.append(_regime(r))
    box = r.get("box")
    if box:
        fails = ", ".join(f"{f['side']} at {_clock(f['t'])}" for f in box["failed"]) or "none"
        lines.append(
            f"  1H range{' (just ended)' if box['ended'] else ''}: {_px(box['lo'])}-{_px(box['hi'])} ({box['size_atr']} ATR) for "
            f"{box['hours']} hours since {_clock(box['since'])}; price {box['where']} ({box['pos']}% of the box); top tested "
            f"{box['top_tests']}x, bottom {box['bottom_tests']}x; failed breakouts: {fails}; acceptance outside: "
            + (f"{box['accepted']['side']} from {_clock(box['accepted']['t'])} (two 1H closes beyond)" if box["accepted"] else "none")
            + f"; internal liquidity: {', '.join(box['internal']) or 'none'}; external: {', '.join(box['external']) or 'none'}")
    if r.get("pressure_tests"):
        lines.append(f"  The 1H protected {r['s1h']['protected']['kind']} {_px(r['s1h']['protected']['level'])} was tested by "
                     f"{r['pressure_tests']} of the last 8 15m candles")
    s1 = r["s1h"]
    if s1["swing_high"] and s1["swing_low"] and s1["swing_high"] > s1["swing_low"]:
        pos = (price - s1["swing_low"]) / (s1["swing_high"] - s1["swing_low"])
        lines.append(f"  1H dealing range {_px(s1['swing_low'])}-{_px(s1['swing_high'])}: price at {pos:.0%} "
                     f"({'premium' if pos > 0.5 else 'discount'})")
    levels = " · ".join(
        f"{x['name']} {_px(x['level'])} ({(x['level'] / price - 1) * 100:+.2f}%{', taken today' if x['taken'] else ''}"
        f"{', cluster with ' + str(x['cluster']) + ' more' if x.get('cluster') else ''})"
        for x in sorted(_nearest_levels(r["liquidity"], price), key=lambda x: -x["level"]))
    lines.append("  Liquidity: " + (levels or "none found"))
    taken = r.get("liquidity_taken") or []
    if taken:
        lines.append("  Liquidity taken in the last 24h, and what followed: " + "; ".join(
            f"{o['name']} {_px(o['level'])} at {_clock(o['t'])} -> {o['outcome']}"
            + (f" ({o['closes_beyond']} of {o['bars'] + 1} closes beyond)" if o["outcome"] == "accepted" else
               f" ({o['away']:+.1f} ATR back)" if o["outcome"] == "rejected" and o["away"] is not None else "")
            for o in taken[-6:]))
    for tf in ("4H", "1H", "15m"):
        mine = sorted((z for z in r["zones"] if z["tf"] == tf), key=lambda z: -z["hi"])
        if tf == "15m" and not mine:
            continue
        lines.append(f"  {tf} zones: " + (" · ".join(_zone(z, price) for z in mine) or "none open nearby"))
    for x in r.get("inducement") or []:
        z = x["zone"]
        lines.append(f"  Inducement candidate (hypothesis): untaken 15m swing {'low' if z['side'] == 'bull' else 'high'} "
                     f"{_px(x['level'])} sits between price and the {z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])}")
    if r["failed"]:
        lines.append("  Failed areas: " + " · ".join(
            f"{z['tf']} {'block' if z['kind'] == 'breaker' else 'gap'} {_px(z['lo'])}-{_px(z['hi'])} closed through at "
            f"{_clock(z['failed_t'])}, now a {z['side']} {'breaker' if z['kind'] == 'breaker' else 'inverse FVG'} candidate, "
            f"{'retested from the other side' if z['retested'] else 'not retested yet'}" for z in r["failed"]))
    since = [e for e in r["s15"]["events"] if e["t"] >= r["s15_start"]]
    s15 = dict(r["s15"], events=since)
    lines.append(_structure("15m (last 8h)", s15))
    lines.append(_legs("15m", r["legs"]["15m"]))
    cmp15 = leg_compare(r["legs"]["15m"], r["s15"]["trend"])
    if cmp15:
        lines.append("  15m leg comparison: " + "; ".join(cmp15))
    if r["range"]:
        span, er, flat = r["range"]
        lines.append(f"  15m last 12 candles: range {span} ATR, efficiency {er}" + (" - consolidating" if flat else ""))
    events = [f"swept {s['name']} {_px(s['level'])} at {_clock(s['t'])}, closed back {'below' if s['kind'] == 'high' else 'above'}"
              f" ({_rv(s['vol'])}, close at {s['loc']:.0%} of the candle)" for s in r["sweeps"]]
    events += [f"new {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} at {_clock(z['t'])} "
               f"({'disp' if z['disp'] else 'no disp'}, {_rv(z['vol'])}, {'fresh' if not z['touches'] else str(z['pct']) + '% in'})"
               for z in sorted(r["fresh"], key=lambda z: z["t"])]
    lines.append("  15m, last 8h: " + ("; ".join(events) or "no sweep, no new zone"))
    for z, seen in r["reactions"]:
        a, t, d = seen["approach"], seen["touch"], seen["away"]
        approach = (f"approach overlap {a['overlap']:.0%}, bodies {a['body']:.0%}, {_rv(a['vol'])}"
                    if a["overlap"] is not None else "approach n/a")
        touch = f"touch {t['depth']}% into the zone, closed at {t['loc']:.0%} of the candle, {_rv(t['vol'])}"
        away = (f"then {d['atr']:+.1f} ATR away over {d['bars']} candles, best {_rv(d['vol'])}"
                if d["atr"] is not None else "no candle after yet")
        if d["closed_beyond"]:
            away += f", {d['closed_beyond']} close(s) beyond the far edge"
        away += f", {d['inside']} of {d['bars'] + 1} closes inside the zone"
        if d["shift"]:
            e = d["shift"]
            away += f", 15m {e['kind']} {e['dir']} through {_px(e['level'])} ({'disp' if e['disp'] else 'no disp'}, {_rv(e['vol'])})"
        lines.append(f"  At {z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} from {_clock(seen['t'])}: "
                     f"{approach_kind(a)} approach ({approach}); {touch}; {away} - {reaction_word(d)}")
        hist = seen.get("history") or []
        if hist:
            earlier = ", ".join(f"{_clock(h['t'])} {reaction_word(h['away'])}"
                                + (f" {h['away']['atr']:+.1f} ATR" if h['away']['atr'] is not None else "") for h in hist)
            then = [h["away"]["atr"] for h in hist if h["away"]["atr"] is not None and h["away"]["closed_beyond"] < 2]
            trend = ""
            if then and d["atr"] is not None and then[-1] > 0:
                trend = (" - reactions weakening" if d["atr"] < 0.7 * then[-1] else
                         " - reactions strengthening" if d["atr"] > 1.3 * then[-1] else " - similar to before")
            lines.append(f"    earlier visits to this area: {earlier}{trend}")
    flow = f"last hour {_rv(r['flow'])} (median)" if r["flow"] is not None else "last hour RVOL n/a"
    if r.get("flow_session") is not None:
        flow += f", {r['flow_session']}x the usual volume for this time of day"
    move = f", price {r['move_2h']:+.2f}% over 2h" if r["move_2h"] is not None else ""
    lines.append(f"  15m now: {flow}{move}")
    e = r["effort"]
    if e:
        vol = f"volume {e['vol']}x" if e["vol"] is not None else "volume n/a"
        lines.append(f"  15m effort against result, last 2h against the 2h before: {vol}, bodies {e['body']}x, "
                     f"ranges {e['range']}x, net progress {e['progress']} ATR against {e['before']} ATR"
                     + (f", progress per unit of volume {e['per_vol']}x" if e.get("per_vol") is not None else ""))
    for x in r.get("expansion") or []:
        lines.append(f"  15m expansion out of consolidation at {_clock(x['t'])}: {x['dir']}, {_rv(x['vol'])}")
    p = r["provisional"]
    if p:
        lines.append(f"  PROVISIONAL forming 15m candle from {_clock(p['t'])} ({p['minutes']} min in, may change): "
                     f"open {_px(p['o'])}, high {_px(p['h'])}, low {_px(p['l'])}, now {_px(p['c'])}"
                     + (f", range {p['range_atr']} ATR" if p.get("range_atr") is not None else "")
                     + (f", volume so far {p['vol']}x a normal candle, about {p['projected']}x if it keeps this pace"
                        if p["vol"] is not None else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- the strategy (permanent memory)
def strategy():
    """(version, text) of the owner's strategy files, read in name order. Raises if the folder is missing."""
    version = re.search(r"^Version:\s*(\S+)", (STRATEGY / "VERSION.md").read_text(), re.MULTILINE)
    modules = sorted(STRATEGY.glob("[0-9][0-9]-*.md"))
    if not version or not modules:
        raise FileNotFoundError("strategy files missing")
    return version.group(1), "\n\n".join(m.read_text().strip() for m in modules)


FACTS_GUIDE = """How the facts are written
- One block per market. "bull" zone: support below price; "bear" zone: resistance above. Each zone has an
  id in square brackets; use it when a pending condition rests on that zone.
- Zone state: "fresh" (untouched), or "touched Nx, P% in" (how often, and how far into the zone price has
  been). Gaps traded through and blocks closed through are not listed.
- "disp": the move that made the zone, or the break, was a displacement candle. "RVOL x": volume over the
  median of the 20 candles before it, on the same contract; n/a when it cannot be measured.
- Structure lines give the trend from the last break, the latest swings, and the last BOS or CHoCH events
  with their level, time, displacement and RVOL.
- "At <zone> from <time>": the 15m approach (overlap between candles, body size, RVOL), the touch (how far
  into the zone, where the candle closed as a share of its range, RVOL) and the departure (move away in ATR
  over the next candles, best RVOL, closes beyond the far edge, any 15m CHoCH or BOS after the touch).
- Zone flags: "broke structure" (the move from it closed through a swing), "took liquidity first" (price
  made a new 20-candle extreme just before it formed), "formed in a range", and its height in ATR.
- "Failed areas": blocks and gaps closed through and not broken back - breaker and inverse-FVG candidates
  now facing the other way - and whether price has come back to test them.
- "legs": swing-to-swing moves, oldest first, NOW marking the leg still open: size in ATR, candles,
  efficiency (net move over the path of closes), median RVOL, displacement candles, and size as a share of
  the leg before (for a pullback, how deep it went).
- "Regime measures": efficiency over 20 candles, ATR against its normal level, candle overlap, and the plain
  reading of those numbers by code - the regime you name is your judgment.
- "effort against result": the last 2 hours of 15m candles against the 2 hours before.
- A FAILED break closed back within 3 candles. "cluster": liquidity levels close together.
- "PROVISIONAL": the 15m candle still forming. It can change before it closes: an early warning at most.
- "Memory": your previous reads of this market, each pending condition you set and whether code found it
  met (from 15m closes), and what changed in the zones and liquidity since. Memory is history, not
  current fact: the candles above it are the current facts."""

ANSWER_GUIDE = """Your answer
Reply in JSON only: {"markets": [one entry per market]}. Each entry:
- "market": GOLD.
- "structure": the established 1H structure - Bullish, Bearish or Ranging.
- "pressure": the developing pressure, mostly from the 15M - Bullish, Bearish or Neutral.
- "stage": established, developing weakness, emerging opposing pressure, potential transition, confirmed
  transition or failed transition (module 21).
- Directional control, each judged on its own (module 24): "control" - which side has control now: Bulls,
  Bears or Neither; "control_trend" - strengthening, steady or deteriorating; "momentum" - strong, moderate
  or weak; "efficiency" - improving, stable or deteriorating; "opposing" - the other side's participation:
  none, emerging or strong; "vulnerability" - of the established structure: low, moderate or high;
  "continuation" - the quality of continuation in the controlling direction: strong, moderate, weak or poor.
  These may disagree with the structure and with each other: say so in "control_note" (at most 25 words),
  e.g. bullish structure with deteriorating bullish momentum and emerging bearish pressure. Weakness of one
  side (smaller pushes, falling volume, no new extreme) is not strength of the other: call opposing
  pressure or control only on positive opposing evidence (efficient opposing legs, opposing displacement,
  deeper retracements, structure or areas taken, follow-through, a failed regain). Slow, orderly progress
  can be healthy continuation.
- "regime": trending, correcting, expanding, compressing, consolidating, transitioning or abnormal volatility.
- "call": the overall technical view - Bullish, Bearish or Neutral. "strength": Slight, Normal or Strong
  (Neutral is always Normal).
- "evidence": strong, moderate, weak or insufficient.
- "why": at most 30 words - what the market is doing, why it matters technically, and the invalidation
  when it decides. Levels only from the facts.
- "primary": the most plausible developing scenario, at most 25 words.
- "alternative": the main competing scenario, at most 20 words.
- "changes_view": the behaviour or close at a named level that would change the view, at most 20 words.
- "draw": the liquidity price is most plausibly drawn to next, with its level, at most 10 words.
- "changed": what changed since your previous read, at most 12 words, or "unchanged".
- "case_continuation", "case_reversal", "case_range": the best evidence for each of the three outcomes, at
  most 20 words each ("none" when there is none). Before keeping the previous view, weigh the strongest
  evidence against it. "unknowns": important information that is not available or not yet decided, at
  most 20 words.
- "scenarios": up to 3, the primary first (module 22). Each has "role" (primary, alternative or less
  likely - no percentages), "direction" (Bullish, Bearish or Neutral), "path" (at most 25 words),
  "area" (the zone id price should react at, from the facts, or null), "objective" (the liquidity level
  that is the plausible objective - a price from the facts - or null), "expected_reaction" (rejection,
  acceptance, continuation or consolidation - what price should do at the area or on the way),
  "strengthens" and "weakens" (at most 15 words each), and "invalidation" (a price from the facts, or
  null) with "invalidation_direction" ("above" or "below": a 15m close beyond it invalidates; for a 4H
  horizon a 1H close), and "horizon": 15m (the next couple of hours), 1H (the session, about 12 hours) or
  4H (the broader context, about two trading days). A bullish scenario's objective lies above price and its
  invalidation below; a bearish one the other way round. Expect a rejection only at an area that defends
  the scenario's direction, and acceptance only through one that stands against it. Exactly one primary,
  unless the evidence is insufficient - then give none rather than force one; a neutral (range) scenario is
  legitimate when the market is rotating. Contradictory scenarios are rejected whole. These are checked by
  code against what price then does, and the results are shown to you next time (module 23). Horizons are
  independent: a short opposing move does not end a 4H thesis, and a 4H thesis must not hide real 15m
  opposing pressure - say how they interact.
- "thesis_verdict": what this read does to the CURRENT THESIS named in Memory (the lineage of primary
  scenarios): new (none is active), maintained, strengthened, weakened, modified (same direction, changed
  path, area, objective or invalidation), or replaced (a different thesis). "thesis_reason": at most 25
  words, naming the evidence that changed or held. Code alone decides whether a thesis is fulfilled,
  invalidated or expired; never maintain one that Memory says code has invalidated. Before maintaining a
  thesis, weigh case_reversal honestly - persistence is not evidence.
- Keep facts and interpretation apart. Facts: prices, candles, volume numbers. Calculations: what code
  computed (structure events, ATR multiples, RVOL, legs, zones). Interpretation: what you conclude. From
  price and volume alone you can say "possible absorption" or "effort without result", never confirmed
  absorption, aggressive buyers or sellers, or other order flow, which this data cannot show. A high-volume
  candle is not by itself institutional activity. Cite only prices that appear in the facts.
- "watch_next": up to 3 developments to monitor next, at most 12 words each.
- "evidence_for" and "evidence_against": up to 3 short facts each (at most 12 words) that support and
  contradict the view - observations from the facts, not interpretations.
- "macro_relation": how the chart relates to the Market Bias view given after the facts - supports, partly
  supports, contradicts or no relation; "no macro view" when none is given. "macro_note": at most 20 words
  on why. Market Bias is the separate macro view from news and data, not chart evidence: read structure,
  pressure, stage, regime, call, strength and evidence from the chart facts alone, never move them toward
  or away from it, and say plainly where the two disagree.
- "pending": up to 3 conditions you are waiting for before the view firms up or flips. Each has
  "condition" (at most 15 words), "level" (a price from the facts, or null), "direction" ("above" or
  "below", for a 15m close beyond the level, or null) and "zone" (a zone id from the facts, or null).
  An empty list when nothing is pending.
A market marked "market shut" or "no chart data": structure Ranging, pressure Neutral, stage established,
regime consolidating, call Neutral, strength Normal, evidence insufficient, the reason as why, no pending."""


MACRO_MAX_AGE = timedelta(hours=24)
MACRO_WORDS = {("up", "slight"): "Slightly bullish", ("up", "normal"): "Bullish", ("up", "strong"): "Strongly bullish",
               ("down", "slight"): "Slightly bearish", ("down", "normal"): "Bearish", ("down", "strong"): "Strongly bearish"}


def macro_view(now, asset="Gold", stored=None):
    """The Market Bias (macro) view for this market that was in force at `now`, with its time, or None when there
    is none, it is older than a day, or it was made after `now`. Read-only: daily_bias.py owns that file."""
    if stored is None:
        try:
            stored = json.loads(Path("daily_bias.json").read_text())
        except Exception:
            return None
    try:
        built = datetime.fromisoformat(stored["built"])
        bias = (stored.get("bias") or {}).get(asset)
    except Exception:
        return None
    if bias not in ("up", "down", "flat") or built > now or now - built > MACRO_MAX_AGE:
        return None
    strength = (stored.get("strength") or {}).get(asset) or "normal"
    return {"t": stored["built"], "bias": bias, "strength": strength,
            "why": str((stored.get("views") or {}).get(asset) or "").strip()[:240]}


def macro_block(m, now):
    """The macro view as one clearly separated, timestamped line after the chart facts."""
    if not m:
        return "Market Bias (macro view): none in force - answer macro_relation \"no macro view\"."
    made = datetime.fromisoformat(m["t"])
    word = "Neutral" if m["bias"] == "flat" else MACRO_WORDS.get((m["bias"], m["strength"]), m["bias"])
    return (f"Market Bias (separate macro view from news and data, NOT chart evidence), made {_clock(made)} IST, "
            f"{max(0, round((now - made).total_seconds() / 60))} min before this read: Gold {word}. "
            f"Its reason: \"{m['why']}\". Use it only for macro_relation and macro_note.")


def system_text(version, rules):
    """The fixed instruction: identical on every call (no times, no prices) so Gemini can cache it."""
    return (f"ForexPulse chart analyst - strategy version {version}\n\n{rules}\n\n{FACTS_GUIDE}\n\n{ANSWER_GUIDE}")


def prompt(blocks, now, trigger):
    """The part that changes every call: when, why, and the facts and memory of each market."""
    return (f"Chart read at {_clock(now)} IST on {now.astimezone(IST):%d %b %Y}, started by: {trigger}.\n\n"
            + "\n\n".join(blocks))


STAGES = ["established", "developing weakness", "emerging opposing pressure", "potential transition",
          "confirmed transition", "failed transition"]
CONTROL = {"control": ["Bulls", "Bears", "Neither"], "control_trend": ["strengthening", "steady", "deteriorating"],
           "momentum": ["strong", "moderate", "weak"], "efficiency": ["improving", "stable", "deteriorating"],
           "opposing": ["none", "emerging", "strong"], "vulnerability": ["low", "moderate", "high"],
           "continuation": ["strong", "moderate", "weak", "poor"]}
HORIZON_BARS = {"15m": (8, 4), "1H": (48, 24), "4H": (192, 96)}   # (life, stall) in completed 15m candles
HORIZON_REACH = {"15m": 4, "1H": 6, "4H": 12}     # an objective further than this many 1H ATRs is flagged for the horizon
VERDICTS = ["new", "maintained", "strengthened", "weakened", "modified", "replaced"]
CONTINUING = ("maintained", "strengthened", "weakened", "modified")
ROLES = ["primary", "alternative", "less likely"]
REACTIONS_EXPECTED = ["rejection", "acceptance", "continuation", "consolidation"]
MAX_SCENARIOS = 3
REGIMES = ["trending", "correcting", "expanding", "compressing", "consolidating", "transitioning", "abnormal volatility"]
EVIDENCE = ["strong", "moderate", "weak", "insufficient"]
RELATIONS = ["supports", "partly supports", "contradicts", "no relation", "no macro view"]
SCHEMA = {
    "type": "OBJECT",
    "properties": {"markets": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {
            "market": {"type": "STRING", "enum": [LABEL[a] for a in SYMBOLS]},
            "structure": {"type": "STRING", "enum": ["Bullish", "Bearish", "Ranging"]},
            "pressure": {"type": "STRING", "enum": ["Bullish", "Bearish", "Neutral"]},
            "stage": {"type": "STRING", "enum": STAGES},
            "regime": {"type": "STRING", "enum": REGIMES},
            "call": {"type": "STRING", "enum": ["Bullish", "Bearish", "Neutral"]},
            "strength": {"type": "STRING", "enum": ["Slight", "Normal", "Strong"]},
            "evidence": {"type": "STRING", "enum": EVIDENCE},
            "why": {"type": "STRING"},
            "primary": {"type": "STRING"},
            "alternative": {"type": "STRING"},
            "changes_view": {"type": "STRING"},
            "draw": {"type": "STRING"},
            "changed": {"type": "STRING"},
            **{k: {"type": "STRING", "enum": v} for k, v in CONTROL.items()},
            "control_note": {"type": "STRING"},
            "case_continuation": {"type": "STRING"}, "case_reversal": {"type": "STRING"}, "case_range": {"type": "STRING"},
            "unknowns": {"type": "STRING"},
            "scenarios": {"type": "ARRAY", "items": {
                "type": "OBJECT",
                "properties": {"role": {"type": "STRING", "enum": ROLES},
                               "direction": {"type": "STRING", "enum": ["Bullish", "Bearish", "Neutral"]},
                               "path": {"type": "STRING"},
                               "area": {"type": "STRING", "nullable": True},
                               "objective": {"type": "NUMBER", "nullable": True},
                               "expected_reaction": {"type": "STRING", "enum": REACTIONS_EXPECTED},
                               "strengthens": {"type": "STRING"}, "weakens": {"type": "STRING"},
                               "invalidation": {"type": "NUMBER", "nullable": True},
                               "invalidation_direction": {"type": "STRING", "enum": ["above", "below"], "nullable": True},
                               "horizon": {"type": "STRING", "enum": list(HORIZON_BARS)}},
                "required": ["role", "direction", "path", "expected_reaction", "horizon"]}},
            "thesis_verdict": {"type": "STRING", "enum": VERDICTS},
            "thesis_reason": {"type": "STRING"},
            "watch_next": {"type": "ARRAY", "items": {"type": "STRING"}},
            "macro_relation": {"type": "STRING", "enum": RELATIONS},
            "macro_note": {"type": "STRING"},
            "evidence_for": {"type": "ARRAY", "items": {"type": "STRING"}},
            "evidence_against": {"type": "ARRAY", "items": {"type": "STRING"}},
            "pending": {"type": "ARRAY", "items": {
                "type": "OBJECT",
                "properties": {"condition": {"type": "STRING"},
                               "level": {"type": "NUMBER", "nullable": True},
                               "direction": {"type": "STRING", "enum": ["above", "below"], "nullable": True},
                               "zone": {"type": "STRING", "nullable": True}},
                "required": ["condition"]}}},
        "required": ["market", "structure", "pressure", "stage", "regime", "call", "strength", "evidence", "why",
                     "primary", *CONTROL, "scenarios", "thesis_verdict"]}}},
    "required": ["markets"]}
WAY = {"bullish": "up", "bearish": "down", "neutral": "flat"}
MAX_PENDING = 3


def check_scenarios(items, r, market, evidence, rejected):
    """
    Gemini's scenarios checked for logic, not just shape. A scenario that contradicts itself or the market is
    rejected WHOLE with the reason (never repaired into something that looks valid):
      - the area must exist; the objective and invalidation must be real prices;
      - a bullish scenario's objective lies above price and its invalidation below (a 15m close below);
        a bearish one the other way round; a neutral one's invalidation lies on the side it names;
      - expecting a REJECTION at an area needs an area that defends the scenario's direction (a bull area
        for a bullish scenario, a bear area for a bearish one); expecting ACCEPTANCE needs one that opposes it;
      - one primary: a second primary is rejected; none (when the evidence is not insufficient) is flagged.
    Softer problems are flagged, not rejected: an objective far beyond what the horizon can plausibly reach.
    Returns (scenarios, flags).
    """
    out, flags = [], []
    zones = {z["id"]: z for z in (r or {}).get("all_zones", [])}
    price = (r or {}).get("price")
    low, high, atr = r["span"] if r else (None, None, None)
    real = lambda v: isinstance(v, (int, float)) and low is not None and low - 2 * atr <= v <= high + 2 * atr
    primaries = 0
    for item in items[:MAX_SCENARIOS + 3]:
        why = None
        if not isinstance(item, dict):
            rejected.append(f"{market}: scenario not an object")
            continue
        role = str(item.get("role") or "").lower()
        way = WAY.get(str(item.get("direction") or "").lower())
        react = str(item.get("expected_reaction") or "").lower()
        horizon = str(item.get("horizon") or "")
        path = str(item.get("path") or "").strip()
        area_id, obj, inv = item.get("area") or None, item.get("objective"), item.get("invalidation")
        inv_dir = item.get("invalidation_direction")
        if role not in ROLES or not way or react not in REACTIONS_EXPECTED or horizon not in HORIZON_BARS or not path:
            why = "malformed (role, direction, horizon, expected reaction and path are required)"
        elif area_id and area_id not in zones:
            why = f"area {area_id} does not exist"
        elif obj is not None and not real(obj):
            why = f"objective {obj} is outside real prices"
        elif inv is not None and not real(inv):
            why = f"invalidation {inv} is outside real prices"
        elif inv is not None and inv_dir not in ("above", "below"):
            why = "invalidation without a direction"
        elif price is not None and obj is not None and way in ("up", "down") and (obj <= price if way == "up" else obj >= price):
            why = f"{'bullish' if way == 'up' else 'bearish'} objective {_px(obj)} is on the wrong side of price {_px(price)}"
        elif price is not None and inv is not None and way in ("up", "down") and \
                (inv_dir != ("below" if way == "up" else "above") or (inv >= price if way == "up" else inv <= price)):
            why = f"{'bullish' if way == 'up' else 'bearish'} invalidation {inv_dir} {_px(inv)} contradicts the direction or is already crossed"
        elif price is not None and inv is not None and way == "flat" and (inv <= price if inv_dir == "above" else inv >= price):
            why = f"invalidation {inv_dir} {_px(inv)} is already crossed"
        elif area_id and way in ("up", "down") and react in ("rejection", "acceptance"):
            side = zones[area_id]["side"]
            defends = (side == "bull") == (way == "up")
            if react == "rejection" and not defends:
                why = f"expects a rejection at a {side} area that does not defend a {'bullish' if way == 'up' else 'bearish'} move"
            elif react == "acceptance" and defends:
                why = f"expects acceptance through a {side} area that would support the move, not stand in its way"
        if not why and role == "primary":
            primaries += 1
            if primaries > 1:
                why = "a second primary scenario"
        if why:
            rejected.append(f"{market}: scenario rejected - {why}: {json.dumps(item)[:120]}")
            continue
        clean = {"role": role, "dir": way, "horizon": horizon, "path": path[:180].rstrip("."), "expected_reaction": react,
                 "strengthens": str(item.get("strengthens") or "").strip()[:120].rstrip("."),
                 "weakens": str(item.get("weakens") or "").strip()[:120].rstrip("."),
                 "area": area_id, "objective": float(obj) if obj is not None else None,
                 "invalidation": float(inv) if inv is not None else None,
                 "invalidation_direction": inv_dir if inv is not None else None}
        if obj is not None and price is not None and r.get("atr1h") and abs(obj - price) > HORIZON_REACH[horizon] * r["atr1h"]:
            flags.append(f"{role} objective {_px(obj)} is {abs(obj - price) / r['atr1h']:.1f} 1H ATRs away: far for a {horizon} horizon")
        if len(out) < MAX_SCENARIOS:
            out.append(clean)
    if not any(x["role"] == "primary" for x in out) and evidence != "insufficient":
        flags.append("no valid primary scenario although the evidence is not insufficient")
    return out, flags


PRICE_LIKE = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,6}(?:\.\d+)?)(?![\d])")


def cited_flags(entry, r, asset, tolerance=0.6):
    """Prices Gemini cites in its reasoning that appear nowhere in the facts it was given (flagged, not rejected)."""
    if not r:
        return []
    known = [float(x.replace(",", "")) for x in PRICE_LIKE.findall(facts(asset, r))]
    known.append(r["price"])
    texts = " ".join(str(entry.get(k) or "") for k in ("why", "control_note", "case_continuation", "case_reversal",
                                                       "case_range", "changed", "draw", "primary", "alternative"))
    texts += " " + " ".join(str(x) for x in (entry.get("evidence_for") or []) + (entry.get("evidence_against") or []))
    out = []
    for raw in PRICE_LIKE.findall(texts):
        v = float(raw.replace(",", ""))
        if 0.5 * r["price"] <= v <= 1.5 * r["price"] and not any(abs(v - k) <= tolerance for k in known):
            out.append(f"cites {raw}, which is not in the facts")
    return sorted(set(out))[:6]


def validate(text, reads):
    """
    Gemini's answer, checked before anything is saved: ({asset: call}, [rejected items]). A market entry
    is rejected if malformed; a pending condition is dropped if it names a zone that does not exist or a
    level outside real prices (the 1H range of the last month, give or take two 1H ATRs).
    """
    by_label = {LABEL[a]: a for a in SYMBOLS}      # only the markets this view covers
    rejected, calls = [], {}
    try:
        entries = json.loads(text).get("markets")
        if not isinstance(entries, list):
            raise ValueError("no markets list")
    except Exception as error:
        return {}, [f"answer not readable JSON: {str(error)[:80]}"]
    for entry in entries:
        if not isinstance(entry, dict):
            rejected.append("market entry not an object")
            continue
        asset = by_label.get(str(entry.get("market", "")).upper())
        way = WAY.get(str(entry.get("call", "")).lower())
        force = str(entry.get("strength", "")).lower()
        why = str(entry.get("why", "")).strip()
        structure = str(entry.get("structure", "")).capitalize()
        pressure = str(entry.get("pressure", "")).capitalize()
        stage, regime, evidence = (str(entry.get(k, "")).lower() for k in ("stage", "regime", "evidence"))
        if structure not in ("Bullish", "Bearish", "Ranging") or pressure not in ("Bullish", "Bearish", "Neutral") \
                or stage not in STAGES or regime not in REGIMES or evidence not in EVIDENCE:
            rejected.append(f"{entry.get('market', '?')}: malformed assessment: {json.dumps(entry)[:120]}")
            continue
        if not asset or not way or force not in ("slight", "normal", "strong") or not why:
            rejected.append(f"{entry.get('market', '?')}: malformed entry: {json.dumps(entry)[:120]}")
            continue
        if asset in calls:
            rejected.append(f"{LABEL[asset]}: answered twice, first kept")
            continue
        r = reads.get(asset)
        pending = []
        for item in (entry.get("pending") or [])[:MAX_PENDING + 2]:
            if not isinstance(item, dict) or not str(item.get("condition", "")).strip():
                rejected.append(f"{LABEL[asset]}: empty pending item")
                continue
            level, direction, zone = item.get("level"), item.get("direction"), item.get("zone")
            if level is not None:
                low, high, atr = r["span"] if r else (None, None, None)
                if not isinstance(level, (int, float)) or low is None or not low - 2 * atr <= level <= high + 2 * atr:
                    rejected.append(f"{LABEL[asset]}: pending level {level} is outside real prices")
                    continue
            if direction not in (None, "above", "below"):
                rejected.append(f"{LABEL[asset]}: pending direction {direction!r} unknown")
                continue
            if zone and (not r or zone not in {z["id"] for z in r["all_zones"]}):
                rejected.append(f"{LABEL[asset]}: pending zone {zone} does not exist")
                continue
            if len(pending) < MAX_PENDING:
                pending.append({"condition": str(item["condition"]).strip()[:140], "level": level,
                                "direction": direction if level is not None else None, "zone": zone or None})
        text = lambda key, size: str(entry.get(key) or "").strip()[:size].rstrip(".")
        relation = str(entry.get("macro_relation") or "").strip().lower()
        verdict = str(entry.get("thesis_verdict") or "").strip().lower()
        control = {}
        for key, allowed in CONTROL.items():
            value = next((a for a in allowed if a.lower() == str(entry.get(key) or "").strip().lower()), None)
            control[key] = value
        scenarios, flags = check_scenarios(entry.get("scenarios") or [], r, LABEL.get(asset, "?"), evidence, rejected)
        calls[asset] = {"bias": way, "strength": "normal" if way == "flat" else force, "line": why[:280].rstrip("."),
                        "structure": structure, "pressure": pressure, "stage": stage, "regime": regime,
                        "evidence": evidence, "primary": text("primary", 220), "alternative": text("alternative", 180),
                        "changes_view": text("changes_view", 180), "draw": text("draw", 100),
                        "changed": text("changed", 120), "pending": pending,
                        "macro_relation": relation if relation in RELATIONS else None,
                        **control, "control_note": text("control_note", 200),
                        "case_continuation": text("case_continuation", 160), "case_reversal": text("case_reversal", 160),
                        "case_range": text("case_range", 160), "unknowns": text("unknowns", 160),
                        "scenarios": scenarios, "flags": flags + cited_flags(entry, r, asset),
                        "thesis_verdict": verdict if verdict in VERDICTS else None,
                        "thesis_reason": text("thesis_reason", 200),
                        "watch_next": [str(x).strip()[:100].rstrip(".") for x in (entry.get("watch_next") or [])[:3] if str(x).strip()],
                        "macro_note": text("macro_note", 160),
                        "evidence_for": [str(x).strip()[:120] for x in (entry.get("evidence_for") or [])[:3] if str(x).strip()],
                        "evidence_against": [str(x).strip()[:120] for x in (entry.get("evidence_against") or [])[:3] if str(x).strip()]}
    return calls, rejected


# ---------------------------------------------------------------- the market state (dynamic memory)
def append_ledger(rows, now):
    """Append to chart_ledger.jsonl (one JSON object per line); rows older than LEDGER_DAYS are dropped once a day."""
    if rows:
        with LEDGER.open("a") as out:
            for row in rows:
                out.write(json.dumps(row, default=str) + "\n")
    try:
        with LEDGER.open() as f:
            first = json.loads(f.readline() or "{}").get("t", "")
        cutoff = (now - timedelta(days=LEDGER_DAYS)).isoformat()
        if first and first < cutoff:
            kept = [line for line in LEDGER.read_text().splitlines() if json.loads(line).get("t", "") >= cutoff]
            tmp = LEDGER.with_name(LEDGER.name + ".tmp")
            tmp.write_text("\n".join(kept) + ("\n" if kept else ""))
            tmp.replace(LEDGER)
    except FileNotFoundError:
        pass


def read_ledger(since=None):
    """The latest record of every expectation and thesis in the ledger: ({id: expectation}, {id: thesis})."""
    exps, theses = {}, {}
    try:
        lines = LEDGER.read_text().splitlines()
    except FileNotFoundError:
        return exps, theses
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        rec = row.get("record") or {}
        if since and (rec.get("made") or rec.get("origin") or "") < since:
            continue
        (exps if row.get("type") == "expectation" else theses)[rec.get("id")] = rec
    return exps, theses


def _write(path, data):
    """Write JSON whole or not at all (a temporary file renamed into place): a run that dies mid-write
    leaves the previous file intact instead of a truncated one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def _state_path(asset):
    return STATE_DIR / f"{LABEL[asset]}.json"


def load_state(asset):
    try:
        stored = json.loads(_state_path(asset).read_text())
        return stored if isinstance(stored, dict) else {}
    except Exception:
        return {}


def _zone_state(z):
    return "fresh" if not z["touches"] else f"touched {z['touches']}x, {z['pct']}% in" + (
        ", far edge swept" if z.get("swept") else "")


def check_pending(pending, since, recent, now):
    """Whether each pending condition happened, from completed 15m closes after `since`. Code, not Gemini, decides.
    B50: a close counts when the candle ENDED after the read (`recent` holds candle start times): the candle that
    was forming when the read was made closes after it, so its close is new information. Before B50 that candle
    was skipped (start before the read), which on 17 Dec delayed "MET" by a candle."""
    out = []
    for item in pending or []:
        made = datetime.fromisoformat(since)
        if item.get("level") is None or not item.get("direction"):
            out.append((item, "cannot be checked by code - judge it from the facts"))
            continue
        hit = next(((t, c) for t, c in recent if t + QUARTER > made and
                    (c > item["level"] if item["direction"] == "above" else c < item["level"])), None)
        if hit:
            out.append((item, f"MET at {_clock(hit[0] + QUARTER)} (15m close {_px(hit[1])})"))
        elif now - made > PENDING_LIFE:
            out.append((item, f"expired after {int(PENDING_LIFE.total_seconds() // 3600)}h, not met"))
        else:
            last = recent[-1][1] if recent else None
            out.append((item, "not met yet" + (f" (last close {_px(last)})" if last is not None else "")))
    return out


NARRATIVE_KEPT, NARRATIVE_SHOWN, NARRATIVE_DAYS = 60, 16, 3
EXPECTATIONS_KEPT = 40
THESES_KEPT = 12
QUARTER = timedelta(minutes=15)


def _reaction_at(box, touch, after, atr):
    """The departure from an area over the four candles after the touch: acceptance (two closes beyond the
    far edge) or a rejection measured in 15m ATRs from the near edge (as reaction_word reads it)."""
    bull = box["side"] == "bull"
    beyond = sum(1 for b in after if (b[3] < box["lo"] if bull else b[3] > box["hi"]))
    last = after[-1][3]
    away = round(((last - box["hi"]) if bull else (box["lo"] - last)) / atr, 1) if atr else None
    return {"atr": away, "closed_beyond": beyond, "bars": len(after)}


def track_expectations(exps, r, now):
    """
    Each open scenario against what price did after the read that made it, candle by completed candle,
    incrementally (where the last check stopped), so a scenario is judged only on candles that started after
    it was made and only up to the end of its horizon:
      - fulfilled: its objective traded (intrabar), dated by the end of that 15m candle;
      - invalidated: a close beyond its invalidation - a 15m close, or a 1H close for a 4H horizon;
      - ambiguous (B50): the objective traded and the candle closed beyond the invalidation in the SAME candle -
        with high, low and close only, the order is not established, so it is neither right nor wrong;
      - the candle that was forming when the read was made (B50): its close counts (it came after the read),
        its intrabar high and low do not (they may have come before the read) - it is noted, never guessed;
      - its area: the first visit after it was made and the four candles after (as expected, weaker, opposite),
        from the area's own bounds kept with the scenario - not from the list of areas shown now;
        a visit and the objective in the same candle is marked ambiguous (their order is unknown);
      - stalled: half its horizon gone with under 30% of the way to its objective; expired: horizon used up.
    Horizons are counted in completed candles, so weekends and closures cost nothing. A gap in the data
    (candles missing since the last check) is recorded, not guessed. Resolved outcomes never change.
    Code decides all of this, never Gemini.
    """
    bars = r.get("bars_15m") or []
    out = []
    for x in exps or []:
        x = dict(x)
        if x.get("status", "open") != "open":
            out.append(x)
            continue
        life, stall = HORIZON_BARS.get(x.get("horizon") or "1H", HORIZON_BARS["1H"])
        made = datetime.fromisoformat(x["made"])
        done_to = datetime.fromisoformat(x["checked_to"]) if x.get("checked_to") else None
        new = [b for b in bars if b[0] + QUARTER > made and (done_to is None or b[0] > done_to)]
        if done_to and bars and bars[0][0] > done_to + QUARTER:
            x["gap"] = True                      # candles between the last check and the window are not available
        up = x["objective"] > x["price"] if x.get("objective") is not None else x["dir"] == "up"
        for b in new:
            start, high, low, close = b
            end = start + QUARTER
            x["checked_to"] = start.isoformat()
            straddle = start < made                # forming at the read: its close is after it, its range may not be
            if straddle:
                x["straddle"] = f"the 15m candle to {_clock(end)} was forming at the read: its close counted, its range not"
                closing = x.get("horizon") != "4H" or end.minute == 0
                if x.get("invalidation") is not None and closing and \
                        (close > x["invalidation"] if x["invalidation_direction"] == "above" else close < x["invalidation"]):
                    x.update(status="invalidated", resolved=end.isoformat(),
                             outcome=f"invalidated by a {'1H' if x.get('horizon') == '4H' else '15m'} close {_px(close)} "
                                     f"{x['invalidation_direction']} {_px(x['invalidation'])} at {_clock(end)}")
                    break
                continue
            x["bars"] = x.get("bars", 0) + 1
            box = x.get("area_box")
            if box and not x.get("area_result"):
                if not x.get("touch") and low <= box["hi"] and high >= box["lo"]:
                    x["touch"] = start.isoformat()
                    x["touch_after"] = []
                elif x.get("touch"):
                    x["touch_after"] = x.get("touch_after", []) + [b[3]]
                    if len(x["touch_after"]) >= 4:
                        after = [(None, None, None, c) for c in x["touch_after"]]
                        word = reaction_word(_reaction_at(box, None, after, x.get("atr15")))
                        accepted = word.startswith("accepted")
                        if x["expected_reaction"] == "acceptance":
                            verdict = "as expected" if accepted else "opposite (rejected instead)"
                        elif x["expected_reaction"] == "rejection":
                            verdict = ("opposite (accepted instead)" if accepted else
                                       "as expected" if word in ("strong rejection", "modest rejection") else "weaker than expected")
                        else:
                            verdict = "observed"
                        x["area_result"] = {"t": x["touch"], "verdict": verdict, "word": word}
                        x.pop("touch_after", None)
            reached = x.get("objective") is not None and (high >= x["objective"] if up else low <= x["objective"])
            closing = x.get("horizon") != "4H" or end.minute == 0          # 4H theses: hourly closes only
            broken = x.get("invalidation") is not None and closing and \
                (close > x["invalidation"] if x["invalidation_direction"] == "above" else close < x["invalidation"])
            if reached and broken:                 # B50: order within the candle unknown - not right, not wrong
                x.update(status="ambiguous", resolved=end.isoformat(),
                         outcome=f"objective {_px(x['objective'])} traded and the candle closed {_px(close)} beyond the "
                                 f"invalidation {_px(x['invalidation'])} in the same 15m candle to {_clock(end)}: "
                                 "their order is not established")
                break
            if reached:
                if x.get("touch") == start.isoformat():
                    x["ambiguous"] = "the area visit and the objective came in the same 15m candle: their order is unknown"
                x.update(status="fulfilled", resolved=end.isoformat(),
                         outcome=f"reached its objective {_px(x['objective'])} in the 15m candle to {_clock(end)}")
                break
            if broken:
                x.update(status="invalidated", resolved=end.isoformat(),
                         outcome=f"invalidated by a {'1H' if x.get('horizon') == '4H' else '15m'} close {_px(close)} "
                                 f"{x['invalidation_direction']} {_px(x['invalidation'])} at {_clock(end)}")
                break
            if x.get("objective") is not None:
                span = abs(x["objective"] - x["price"]) or 1e-9
                gained = (high - x["price"]) if up else (x["price"] - low)
                x["best"] = round(max(x.get("best", 0.0), gained / span), 2)
                if x["bars"] == stall and x["best"] < 0.3:
                    x["stalled"] = end.isoformat()
            if x["bars"] >= life:
                x.update(status="expired", resolved=end.isoformat(),
                         outcome=f"neither objective nor invalidation within its {x.get('horizon', '1H')} horizon "
                                 f"({life} candles)")
                break
        out.append(x)
    return out


def expectation_line(x):
    """One scenario and what happened to it, for the Memory part of the facts and the app."""
    life = HORIZON_BARS.get(x.get("horizon") or "1H", HORIZON_BARS["1H"])[0]
    bits = [f"{x['role']} {({'up': 'bullish', 'down': 'bearish'}).get(x['dir'], 'neutral')} {x.get('horizon', '1H')} "
            f"(read {_clock(datetime.fromisoformat(x['made']))}): \"{x['path']}\""]
    if x.get("area_result"):
        a = x["area_result"]
        bits.append(f"at its area expected {x['expected_reaction']}, got {a['word']} - {a['verdict']}")
    if x.get("status", "open") not in ("open",):
        bits.append(x.get("outcome", x["status"]))
    elif x.get("stalled"):
        bits.append(f"stalled: {round(100 * x.get('best', 0))}% of the way to its objective at half its horizon")
    else:
        bits.append(f"open, {x.get('bars', 0)} of {life} candles used"
                    + (f", {round(100 * x['best'])}% of the way to its objective" if x.get("best") is not None else ""))
    if x.get("ambiguous"):
        bits.append(x["ambiguous"])
    if x.get("restated"):
        bits.append(f"restated by {x['restated']} later read(s)")
    if x.get("gap"):
        bits.append("some candles were missing while it was tracked")
    return "; ".join(bits)


MATERIAL_ATR = 0.3        # an objective or invalidation moved further than this many 1H ATRs is a material revision
THESIS_FIELDS = ("dir", "horizon", "path", "area", "objective", "invalidation", "invalidation_direction", "expected_reaction")


def _expectation(sc, r, stamp, k, zones, thesis=None, revision=None):
    z = zones.get(sc.get("area"))
    return {"id": f"{stamp}-{k}", "made": stamp, "price": r["price"], "atr15": r.get("atr15"), "atr1h": r.get("atr1h"),
            "role": sc["role"], "dir": sc["dir"], "horizon": sc.get("horizon") or "1H", "path": sc["path"],
            "area": sc.get("area"), "objective": sc.get("objective"),
            "area_box": {k2: z[k2] for k2 in ("lo", "hi", "side", "kind", "tf")} if z else None,
            "expected_reaction": sc["expected_reaction"], "invalidation": sc.get("invalidation"),
            "invalidation_direction": sc.get("invalidation_direction"), "status": "open",
            "thesis": thesis, "revision": revision}


def _same_scenario(a, b, atr):
    """Two scenarios that say the same thing: direction, horizon, reaction and area alike, levels within 0.3 ATR."""
    near = lambda x, y: (x is None and y is None) or (x is not None and y is not None and abs(x - y) <= MATERIAL_ATR * (atr or 1))
    return (a["dir"] == b["dir"] and a.get("horizon") == b.get("horizon") and a["expected_reaction"] == b["expected_reaction"]
            and a.get("area") == b.get("area") and near(a.get("objective"), b.get("objective"))
            and near(a.get("invalidation"), b.get("invalidation")))


def new_expectations(call, r, stamp, exps=()):
    """
    The non-primary scenarios of a read, as expectations for code to track (each area's bounds kept with it).
    One that restates a scenario already open is not added again: the open one is marked as restated.
    Returns (new expectations, the existing list with restatements marked). Primaries belong to theses
    (update_theses), so they are not made here.
    """
    zones = {z["id"]: z for z in r.get("all_zones") or []}
    exps = [dict(x) for x in exps]
    out = []
    for k, sc in enumerate(call.get("scenarios") or []):
        if sc["role"] == "primary":
            continue
        twin = next((x for x in exps if x.get("status", "open") == "open" and x["role"] != "primary"
                     and _same_scenario(x, sc, r.get("atr1h"))), None)
        if twin:
            twin["restated"] = twin.get("restated", 0) + 1
            continue
        out.append(_expectation(sc, r, stamp, k, zones))
    return out, exps


def scenario_expectations(call, r, stamp):
    """Every scenario of one read as an expectation, primary included, with no memory (isolated tests)."""
    zones = {z["id"]: z for z in r.get("all_zones") or []}
    return [_expectation(sc, r, stamp, k, zones) for k, sc in enumerate(call.get("scenarios") or [])]


def update_theses(theses, exps, call, r, stamp):
    """
    The market theses: one per horizon at most (a 15m, a 1H and a 4H view may coexist, never two at one
    horizon). A read's primary belongs to the thesis at ITS horizon; Gemini says what the read does to it
    (new, maintained, strengthened, weakened, modified, replaced). Code keeps the identity and, on its own
    checks, ends it (fulfilled, invalidated, expired).

    The ORIGINAL assessment is never reset: its expectation is tracked to its own end over its own horizon.
    A revision that changes nothing material (same direction, horizon, area, reaction; objective and
    invalidation within 0.3 ATR) is only noted, with its reason. A material revision gets its own tracked
    expectation too, so both the original and each revised assessment get an actual outcome. Moving the
    invalidation further away is recorded as loosening. The thesis's current reading (structure, pressure,
    evidence, expected reaction) follows the latest read; the original evidence is kept apart.
    Returns (theses, expectations, thesis id, flags).
    """
    theses = [dict(t) for t in theses or []]
    exps = list(exps)
    flags = []
    zones = {z["id"]: z for z in r.get("all_zones") or []}
    primary = next(((k, sc) for k, sc in enumerate(call.get("scenarios") or []) if sc["role"] == "primary"), None)
    verdict = call.get("thesis_verdict")
    if not primary:
        return theses, exps, None, flags
    k, sc = primary
    horizon = sc.get("horizon") or "1H"
    active = {t.get("horizon"): t for t in theses if t["status"] == "active"}
    mine = active.get(horizon)
    if verdict in CONTINUING and not mine:
        other = [t for t in active.values() if t["dir"] == sc["dir"]]
        if len(other) == 1 and other[0].get("horizon") not in (None, horizon) and horizon not in active:
            mine = other[0]                       # the same thesis moved to another horizon: a material change
        else:
            flags.append(f"said the {horizon} thesis is {verdict}, but none is active at that horizon: treated as new")
            verdict = "new"
    if verdict in CONTINUING and mine and sc["dir"] != mine["dir"]:
        flags.append(f"said the {horizon} thesis is {verdict}, but the primary changed direction: treated as replaced")
        verdict = "replaced"
    if verdict == "new" and mine:
        flags.append(f"declared a new {horizon} thesis while {mine['id']} was active there: recorded as replacing it")
        verdict = "replaced"
    if verdict is None:
        verdict = "maintained" if mine and sc["dir"] == mine["dir"] else "replaced" if mine else "new"
        flags.append(f"thesis verdict missing: recorded as {verdict} (unstated)")
    reading = {"structure": call.get("structure"), "pressure": call.get("pressure"), "stage": call.get("stage"),
               "evidence_for": call.get("evidence_for") or [], "evidence_against": call.get("evidence_against") or []}
    view = {f: sc.get(f) for f in THESIS_FIELDS} | {"horizon": horizon}
    if mine and verdict in CONTINUING:
        cur = mine["current"]
        atr = r.get("atr1h") or 1
        moved = lambda f: (cur.get(f) is None) != (view.get(f) is None) or (
            cur.get(f) is not None and abs(cur[f] - view[f]) > MATERIAL_ATR * atr)
        changes = [f for f in ("horizon", "area", "expected_reaction", "invalidation_direction") if cur.get(f) != view.get(f)]
        changes += [f for f in ("objective", "invalidation") if moved(f)]
        revision = {"t": stamp, "verdict": verdict, "reason": call.get("thesis_reason") or "", "path": sc["path"],
                    "changes": changes, "expectation": None}
        if changes:
            if "invalidation" in changes and cur.get("invalidation") is not None and view.get("invalidation") is not None \
                    and abs(view["invalidation"] - r["price"]) > abs(cur["invalidation"] - r["price"]):
                revision["loosened"] = True
                flags.append(f"thesis {mine['id']}: invalidation moved further away ({_px(cur['invalidation'])} -> "
                             f"{_px(view['invalidation'])})")
            n = sum(1 for x in mine.get("revisions") or [] if x.get("expectation"))   # the original's entry counts as 0
            x = _expectation(sc, r, stamp, k, zones, mine["id"], n)
            exps.append(x)
            revision["expectation"] = x["id"]
            mine["current_expectation"] = x["id"]
        mine["revisions"] = (mine.get("revisions") or []) + [revision]
        mine["current"] = view | {"path": sc["path"]}
        mine["reading"] = reading
        if horizon != mine.get("horizon"):
            mine["horizon"] = horizon
        return theses[-THESES_KEPT:], exps, mine["id"], flags
    if mine:                                       # replaced
        mine.update(status="replaced", resolved=stamp)
        mine["revisions"] = (mine.get("revisions") or []) + [
            {"t": stamp, "verdict": "replaced", "reason": call.get("thesis_reason") or "", "path": sc["path"], "changes": []}]
    tid = f"T{stamp[:16].replace('-', '').replace(':', '').replace('T', '-')}-{horizon}"
    x = _expectation(sc, r, stamp, k, zones, tid, 0)
    exps.append(x)
    theses.append({"id": tid, "origin": stamp, "horizon": horizon, "dir": sc["dir"], "status": "active",
                   "verdict": "replaced" if mine else "new", "replaces": mine["id"] if mine else None,
                   "original": view | {"path": sc["path"], "expectation": x["id"], **reading},
                   "current": view | {"path": sc["path"]}, "reading": reading,
                   "original_expectation": x["id"], "current_expectation": x["id"],
                   "revisions": [{"t": stamp, "verdict": "replaced" if mine else "new",
                                  "reason": call.get("thesis_reason") or "", "path": sc["path"], "changes": [],
                                  "expectation": x["id"]}]})
    return theses[-THESES_KEPT:], exps, tid, flags


def close_theses(theses, exps):
    """
    A thesis ends when code resolves its CURRENT assessment (the latest material revision, or the original):
    fulfilled, invalidated or expired - never by Gemini. The original assessment's own outcome is recorded
    apart, whenever it comes, so a thesis that was revised after its original failed shows both.
    """
    by_id = {x["id"]: x for x in exps}
    out = []
    for t in theses or []:
        t = dict(t)
        orig = by_id.get(t.get("original_expectation"))
        if orig and orig.get("status", "open") != "open" and not t.get("original_outcome"):
            t["original_outcome"] = {"status": orig["status"], "resolved": orig.get("resolved"), "outcome": orig.get("outcome")}
        cur = by_id.get(t.get("current_expectation"))
        if t["status"] == "active":
            if cur and cur.get("status") in ("fulfilled", "invalidated", "expired", "ambiguous"):
                t.update(status=cur["status"], resolved=cur.get("resolved"), outcome=cur.get("outcome"))
        elif t["status"] == "replaced" and cur and cur.get("status", "open") != "open" and not t.get("after_replaced"):
            t["after_replaced"] = {"status": cur["status"], "outcome": cur.get("outcome")}   # was replacing it right?
        out.append(t)
    return out


def assessment_result(x):
    """
    One expectation's result in four plain classes, so unresolved is never counted as wrong:
    right (objective reached), wrong (invalidated), not activated (an alternative or conditional scenario
    whose area price never reached before it expired), unresolved (expired without either), pending (open).
    """
    status = x.get("status", "open")
    if status == "ambiguous":
        return "ambiguous"                     # B50: objective and invalidation in one candle, order unknown
    if status == "fulfilled":
        return "right"
    if status == "invalidated":
        return "wrong"
    if status == "expired":
        return "not activated" if x.get("area_box") and not x.get("touch") and x["role"] != "primary" else "unresolved"
    return "pending"


def memory_lines(asset, r, state, now):
    """What the previous reads left behind, for this market: the Memory part of its facts."""
    last = state.get("last_read")
    if not last:
        return ["  Memory: no previous chart read of this market."]
    lines = [f"  Memory: previous read at {_clock(datetime.fromisoformat(last['t']))} ({last.get('trigger', '')[:60]}): "
             f"view {last.get('call', '')} {last.get('strength', '')}; 1H structure {last.get('structure', '?')}; "
             f"pressure {last.get('pressure', '?')} ({last.get('stage', '?')}); regime {last.get('regime', '?')}; "
             f"\"{last.get('why', '')}\""]
    if last.get("primary"):
        lines.append(f"  Its primary scenario: \"{last['primary']}\"; it would change if: \"{last.get('changes_view', '')}\"")
    if last.get("evidence_for") or last.get("evidence_against"):
        lines.append(f"  Its evidence for: {'; '.join(last.get('evidence_for') or []) or 'none'} | against: "
                     f"{'; '.join(last.get('evidence_against') or []) or 'none'}")
    before = (state.get("measures") or [None])[-1]
    if before:
        now_m = _measures(r, "")
        moved = []
        for tf in ("leg_1h", "leg_15m"):
            a, b = before.get(tf), now_m.get(tf)
            if a and b and (a["atr"], a["eff"]) != (b["atr"], b["eff"]):
                moved.append(f"last completed {tf[4:].upper()} leg {a['dir']} {a['atr']} ATR (eff {a['eff']}) -> "
                             f"{b['dir']} {b['atr']} ATR (eff {b['eff']})")
        ea, eb = before.get("effort") or {}, now_m.get("effort") or {}
        if ea and eb and ea.get("per_vol") != eb.get("per_vol"):
            moved.append(f"progress per unit of volume {ea.get('per_vol')} -> {eb.get('per_vol')}")
        for tf in ("1H", "15m"):
            a, b = (before.get("regime") or {}).get(tf), (now_m.get("regime") or {}).get(tf)
            if a and b and a != b:
                moved.append(f"{tf} regime reading {a} -> {b}")
        lines.append("  Measures since that read: " + ("; ".join(moved) if moved else "no material change"))
    if last.get("control"):
        lines.append(f"  Its control assessment: {last['control']} in control, {last.get('control_trend', '?')}; momentum "
                     f"{last.get('momentum', '?')}, efficiency {last.get('efficiency', '?')}, opposing participation "
                     f"{last.get('opposing', '?')}, vulnerability {last.get('vulnerability', '?')}, continuation "
                     f"{last.get('continuation', '?')}" + (f" - \"{last['control_note']}\"" if last.get("control_note") else ""))
    earlier = [x for x in state.get("reads", [])[:-1]][-4:]
    if earlier:
        lines.append("  Earlier reads, oldest first: " + "; ".join(
            f"{_clock(datetime.fromisoformat(x['t']))} {x['call']} {x['strength']}, pressure {x.get('pressure', '?')} "
            f"({x.get('stage', '?')})" + (f", {x['control']} {x.get('control_trend', '')}" if x.get("control") else "")
            for x in earlier))
    tracked = track_expectations(state.get("expectations"), r, now)
    theses = close_theses(state.get("theses"), tracked)
    active = [t for t in theses if t["status"] == "active"]
    by_id = {x["id"]: x for x in tracked}
    word = lambda d: {"up": "bullish", "down": "bearish"}.get(d, "neutral")
    for t in theses:
        if t["status"] != "active" and t.get("resolved", "") > last["t"]:
            lines.append(f"  THESIS {t['id']} ({word(t['dir'])}, {t.get('horizon')}, from {_clock(datetime.fromisoformat(t['origin']))}) "
                         f"has ended: {t['status']}" + (f" - {t['outcome']}" if t.get("outcome") else "")
                         + (". Do not maintain it." if t["status"] != "replaced" else "."))
    for t in active:
        orig = by_id.get(t.get("original_expectation"))
        cur = by_id.get(t.get("current_expectation"))
        revs = t.get("revisions") or []
        chain = "; ".join(f"{_clock(datetime.fromisoformat(u['t']))} {u['verdict']}"
                          + (f" [{', '.join(u['changes'])} changed]" if u.get("changes") else "")
                          + (f" ({u['reason']})" if u.get("reason") else "") for u in revs[-5:])
        lines.append(f"  ACTIVE {t.get('horizon')} THESIS {t['id']} ({word(t['dir'])}, since "
                     f"{_clock(datetime.fromisoformat(t['origin']))}): {chain}")
        if orig:
            lines.append("    original assessment, checked by code: " + expectation_line(orig))
        if cur and cur is not orig:
            lines.append("    latest material revision, checked by code: " + expectation_line(cur))
    if active:
        lines.append("  thesis_verdict refers to the active thesis at your primary scenario's horizon; the others continue "
                     "and are tracked by code - say how they interact. Before keeping a thesis, name the strongest evidence "
                     "that it is wrong, and anything it expected that has not happened.")
    else:
        lines.append("  No thesis is active: if the evidence supports one, give a primary scenario (thesis_verdict new).")
    owned = {i for t in active for i in (t.get("original_expectation"), t.get("current_expectation"))}
    mine = [x for x in tracked if x["made"] == last["t"] and x["role"] != "primary"]
    others = [x for x in tracked if x["made"] != last["t"] and x["id"] not in owned][-5:]
    for x in mine:
        lines.append("  Other scenario from that read, checked by code: " + expectation_line(x))
    for x in others:
        lines.append("  Earlier scenario, checked by code" + (" (its thesis was replaced)" if x.get("thesis") else "")
                     + ": " + expectation_line(x))
    story = [n for n in state.get("narrative") or [] if datetime.fromisoformat(n["t"]) >= now - timedelta(days=1)]
    if story:
        lines.append("  Story of the last 24h, oldest first (code observations and earlier reads): " + " | ".join(
            f"{_clock(datetime.fromisoformat(n['t']))} {n['text']}" for n in story[-NARRATIVE_SHOWN:]))
    for item, result in check_pending(last.get("pending"), last["t"], r["recent"], now):
        lines.append(f"  Pending from that read: \"{item['condition']}\" - {result}")
    old = state.get("read_zones") or state.get("zones", {})      # the zones as they were at that read
    now_ids = {z["id"]: z for z in r["all_zones"]}
    changes = []
    for zid, z in now_ids.items():
        if zid not in old:
            changes.append(f"new {z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])}")
        elif old[zid].get("state") != _zone_state(z):
            changes.append(f"{z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} now {_zone_state(z)}")
    for zid, z in old.items():
        if zid not in now_ids:
            how = "aged out" if datetime.fromisoformat(z["created"]) < now - timedelta(days=HTF_DAYS.get(z["tf"], 30)) \
                else ("traded through" if z["kind"] == "FVG" else "closed through")
            changes.append(f"{z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} gone ({how})")
    for x in r["sweeps"]:
        if x["t"] > datetime.fromisoformat(last["t"]) - timedelta(minutes=30):
            changes.append(f"{x['name']} {_px(x['level'])} swept at {_clock(x['t'])}")
    lines.append("  Changes since that read: " + ("; ".join(changes[:MAX_CHANGES]) if changes else "none")
                 + (f" (+{len(changes) - MAX_CHANGES} more)" if len(changes) > MAX_CHANGES else ""))
    return lines


def _measures(r, stamp):
    """The momentum and volume numbers of a read, kept so the next read can see how they changed."""
    last = lambda tf: next((l for l in reversed(r["legs"].get(tf) or []) if not l["open"]), None)
    pick = lambda leg: {k: leg[k] for k in ("dir", "atr", "eff", "vol")} if leg else None
    e = r.get("effort") or {}
    return {"t": stamp, "leg_1h": pick(last("1H")), "leg_15m": pick(last("15m")),
            "effort": {k: e.get(k) for k in ("vol", "body", "progress", "per_vol")} if e else None,
            "regime": {tf: (g or {}).get("reading") for tf, g in (r.get("regime") or {}).items()},
            "flow": r.get("flow"), "pressure_tests": r.get("pressure_tests", 0)}


LEDGER = Path("chart_ledger.jsonl")
LEDGER_DAYS = 120


def save_state(asset, r, call, state, now, trigger, version, read=True, notes=()):
    """The market's memory after this read (or check: read=False), written to market_state/; every new or
    changed expectation and thesis is appended in full to the evaluation ledger."""
    out = state_after(asset, r, call, state, now, trigger, version, read, notes)
    append_ledger(out.pop("ledger_pending", []), now)
    STATE_DIR.mkdir(exist_ok=True)
    _write(_state_path(asset), out)


def state_after(asset, r, call, state, now, trigger, version, read=True, notes=()):
    """
    The market's memory: every open zone with its history, liquidity, structure, reads. Updated on every check
    (read=False: objective facts only) and on every read (read=True: also the measures and the zones as they
    were at the read, which the next read is compared with).
    """
    stamp = now.isoformat(timespec="seconds")
    old = state.get("zones", {})
    zones, retired = {}, state.get("retired", [])
    for z in r["all_zones"]:
        before = old.get(z["id"], {})
        history = before.get("history", [])
        current = _zone_state(z)
        if not history or history[-1][1] != current:
            history = (history + [[stamp, current]])[-ZONE_HISTORY:]
        zones[z["id"]] = {"tf": z["tf"], "kind": z["kind"], "side": z["side"], "lo": round(z["lo"], 4),
                          "hi": round(z["hi"], 4), "created": z["t"].isoformat(), "first_seen": before.get("first_seen", stamp),
                          "state": current, "displacement": z["disp"], "rvol": z["vol"], "history": history}
    for zid, z in old.items():
        if zid not in zones:
            retired.append({**z, "id": zid, "ended": stamp})
    liquidity = {}
    for x in r["liquidity"]:
        swept = next((s for s in r["sweeps"] if s["name"] == x["name"]), None)
        status = f"swept {swept['t'].isoformat()}" if swept else ("taken today" if x["taken"] else "untaken")
        liquidity[x["id"]] = {"name": x["name"], "level": round(x["level"], 4), "kind": x["kind"], "status": status}
    structure = {tf: {"trend": s["trend"], "swings": s["seq"], "swing_high": s["swing_high"], "swing_low": s["swing_low"],
                      "last_event": ({k: (v.isoformat() if isinstance(v, datetime) else v)
                                      for k, v in s["events"][-1].items() if k != "i"} if s["events"] else None)}
                 for tf, s in (("4H", r["s4h"]), ("1H", r["s1h"]), ("15m", r["s15"]))}
    call_read = None
    if call:
        call_read = {"t": stamp, "trigger": trigger, "call": {"up": "Bullish", "down": "Bearish", "flat": "Neutral"}[call["bias"]],
                "strength": call["strength"].capitalize(), "why": call["line"], "changed": call.get("changed", ""),
                "pending": call.get("pending", []), "strategy": version,
                **{k: call.get(k) for k in ("structure", "pressure", "stage", "regime", "evidence", "primary",
                                            "alternative", "changes_view", "draw", "evidence_for", "evidence_against",
                                            *CONTROL, "control_note")}}
    if call_read:
        call_read["view_changes"], call_read["view_changes_rejected"] = view_conditions(call, r, asset)
    # expectations: every open one is tracked to its own end (a new read does not end them); the thesis
    # lineage decides which primary carries the thesis on
    exps = track_expectations(state.get("expectations"), r, now)
    resolved_now = [x for x, y in zip(exps, state.get("expectations") or [])
                    if x.get("status") != y.get("status", "open") or (x.get("area_result") and not y.get("area_result"))
                    or (x.get("stalled") and not y.get("stalled"))]
    before_theses = {t["id"]: t for t in state.get("theses") or []}
    theses = close_theses(state.get("theses"), exps)
    thesis_flags, fresh = [], []
    if call_read:
        theses, exps, thesis_id, thesis_flags = update_theses(theses, exps, call, r, stamp)
        fresh, exps = new_expectations(call, r, stamp, exps)
        exps += fresh
        th = next((t for t in theses if t["id"] == thesis_id), None)
        call_read["thesis"] = {"id": thesis_id, "verdict": th["revisions"][-1]["verdict"] if th else None,
                               "flags": thesis_flags}
    known = {x["id"] for x in state.get("expectations") or []}
    # the evaluation ledger: every new or changed expectation and thesis, kept in full (save_state appends it);
    # memory below keeps only the recent ones, the ledger keeps the whole history for the self-check and tests
    ledger = [{"t": stamp, "type": "expectation", "record": x} for x in exps
              if x["id"] not in known or x in resolved_now]
    ledger += [{"t": stamp, "type": "thesis", "record": t} for t in theses if before_theses.get(t["id"]) != t]
    exps = [x for x in exps if x.get("status", "open") == "open"][-EXPECTATIONS_KEPT:] + \
        [x for x in exps if x.get("status", "open") != "open"][-EXPECTATIONS_KEPT:]
    exps.sort(key=lambda x: x["made"])
    # the story: what code saw, what each read concluded, what became of expectations and liquidity - in order
    narrative = list(state.get("narrative") or [])
    told = {n.get("key") for n in narrative}
    def tell(key, t, text):
        if key not in told:
            narrative.append({"key": key, "t": t, "text": text[:220]})
            told.add(key)
    for e in notes:
        if e.get("tier") != "provisional" and not e["key"].startswith("expect-"):    # expectation results are told below
            tell(e["key"], e.get("first_seen") or e["t"], f"[{e['tier']}] {e['what']}")
    for o in r.get("liquidity_taken") or []:
        if o["outcome"] != "just taken":
            tell(f"liq-{o['name']}-{o['t']:%Y%m%dT%H%M}", o["t"].isoformat(),
                 f"took {o['name']} {_px(o['level'])}, then {o['outcome']}")
    for x in resolved_now:
        tell(f"exp-{x['id']}-{x.get('status')}-{bool(x.get('area_result'))}-{bool(x.get('stalled'))}",
             x.get("resolved") or stamp, "expectation " + expectation_line(x))
    was = {t["id"]: t["status"] for t in state.get("theses") or []}
    for t in theses:
        if t["status"] != "active" and was.get(t["id"]) == "active":
            tell(f"thesis-{t['id']}-{t['status']}", t.get("resolved") or stamp, f"thesis {t['id']} {t['status']}"
                 + (f": {t['outcome']}" if t.get("outcome") else ""))
    if call_read:
        th = call_read.get("thesis") or {}
        tell(f"read-{stamp}", stamp, f"AI read: {call_read['call']} {call_read['strength']}, {call_read.get('stage')}"
             + (f", thesis {th['id']} {th.get('verdict')}" if th.get("id") else "")
             + (f", {call_read['control']} {call_read.get('control_trend')}" if call_read.get("control") else "")
             + (f" - primary: {call.get('scenarios')[0]['path']}" if call.get("scenarios") else ""))
    cutoff = (now - timedelta(days=NARRATIVE_DAYS)).isoformat()
    narrative = sorted((n for n in narrative if n["t"] >= cutoff), key=lambda n: n["t"])[-NARRATIVE_KEPT:]
    measures = _measures(r, stamp)
    kept = (state.get("reads", []) + ([call_read] if call_read else []))[-READS_KEPT:]
    out = {"asset": asset, "symbol": r["symbol"], "source": feed_text((r.get("freshness") or {}).get("feed"), r["symbol"]),
           "updated": stamp, "last_candle": r["t"].isoformat(), "price": r["price"], "zones": zones,
           "retired": retired[-RETIRED_KEPT:], "liquidity": liquidity, "structure": structure,
           "failed_areas": [{"tf": z["tf"], "kind": z["kind"], "side": z["side"], "lo": z["lo"], "hi": z["hi"],
                             "failed": z["failed_t"].isoformat(), "retested": z["retested"]} for z in r.get("failed", [])],
           "measures": ((state.get("measures", []) + [measures]) if read else state.get("measures", []))[-READS_KEPT:],
           "measures_now": measures, "freshness": r.get("freshness"),
           "read_zones": ({k: {kk: v[kk] for kk in ("tf", "kind", "side", "lo", "hi", "created", "state")} for k, v in zones.items()}
                          if read else state.get("read_zones")),
           "last_read": call_read or state.get("last_read"), "reads": kept,
           "expectations": exps, "narrative": narrative, "theses": theses, "ledger_pending": ledger,
           "liquidity_taken": [{**o, "t": o["t"].isoformat()} for o in r.get("liquidity_taken") or []]}
    return out


# ---------------------------------------------------------------- making the view
def load():
    try:
        stored = json.loads(STORE.read_text())
        return stored if isinstance(stored, dict) else None
    except Exception:
        return None


def _load_log():
    try:
        stored = json.loads(LOG.read_text())
        return stored if isinstance(stored, list) else []
    except Exception:
        return []


EARLY_STAGES = ("developing weakness", "emerging opposing pressure", "potential transition")
STAGE_REVIEW_AFTER = timedelta(hours=12)


def review_reads(state, now):
    """
    Self-check of past reads, kept apart from whether the direction was right (that is graded at 1h/4h/24h):
    what became of each scenario (fulfilled, invalidated, expired, updated by its thesis; its area reaction as expected,
    weaker or opposite; stalled), and, 12 hours after a read that saw opposing pressure building, whether the
    1H structure then turned that way (warning confirmed) or not yet. Written into the read's log entry.
    A good read can still meet an unfavourable outcome: these are records, never rules.
    """
    entries = _load_log()
    by_t = {e.get("t"): e for e in entries}
    changed = False
    for x in state.get("expectations") or []:
        entry = by_t.get(x["made"])
        if not entry:
            continue
        row = {"role": x["role"], "dir": x["dir"], "status": x.get("status", "open"),
               "area": (x.get("area_result") or {}).get("verdict"), "stalled": bool(x.get("stalled"))}
        review = entry.setdefault("review", {}).setdefault("scenarios", {})
        if review.get(x["id"]) != row:
            review[x["id"]] = row
            changed = True
    trend = ((state.get("structure") or {}).get("1H") or {}).get("trend")
    last_event = ((state.get("structure") or {}).get("1H") or {}).get("last_event") or {}
    for entry in entries:
        a = (entry.get("assessment") or {}).get("Gold") or {}
        if a.get("stage") not in EARLY_STAGES or (entry.get("review") or {}).get("stage"):
            continue
        made = datetime.fromisoformat(entry["t"])
        if now - made < STAGE_REVIEW_AFTER:
            continue
        way = {"Bullish": "up", "Bearish": "down"}.get(a.get("pressure"))
        turned = bool(way) and trend == way and last_event.get("t", "") > entry["t"] and last_event.get("dir") == way
        entry.setdefault("review", {})["stage"] = {"stage": a["stage"], "pressure": a.get("pressure"),
                                                   "verdict": "confirmed: 1H structure turned" if turned
                                                   else "not confirmed within 12h",
                                                   "checked": now.isoformat(timespec="seconds")}
        changed = True
    if changed:
        _write(LOG, entries)
    return changed


def _calls_today(now):
    day = now.date().isoformat()
    return sum(1 for e in _load_log() if e.get("t", "")[:10] == day)


def _run(ask, ref, trigger, day_id, now, fetch, reads=None, events=(), tier="requested", rebuild=False, macro="auto"):
    """
    Read the market(s), ask Gemini, check the answer, then save memory and log the call. `reads` are the
    candles already fetched in this run (reused, not fetched again). `macro`: the Market Bias view to relate
    the chart to ("auto": the one in force now, unless TECH_MACRO is "0"). True if saved. Raises on a Gemini error.
    """
    if macro == "auto":
        macro = macro_view(now) if os.environ.get("TECH_MACRO", "1").strip() != "0" else None
    version, rules = strategy()
    cache, states, blocks = {}, {}, []
    reads = dict(reads or {})
    for asset, symbol in SYMBOLS.items():
        try:
            if asset not in reads:
                reads[asset] = read_asset(symbol, fetch, now, cache)
            states[asset] = load_state(asset)
            block = facts(asset, reads[asset])
            if not reads[asset]["stale"]:
                block += "\n" + "\n".join(memory_lines(asset, reads[asset], states[asset], now))
            blocks.append(block)
        except Exception as error:
            log.warning("chart read %s skipped: %s", symbol, str(error)[:120])
            blocks.append(f"{LABEL[asset]}: no chart data.")
    live = [a for a, r in reads.items() if not r["stale"]]
    if not live:
        log.info("chart read skipped: every market shut or unreadable")
        return False
    if events:
        blocks.insert(0, "What code found since the last read (" + tier + "): " +
                      "; ".join(f"[{e['tier']}] {e['what']}" for e in events[:MAX_EVENTS_SHOWN]))
    if rebuild:
        blocks.insert(0, "Reassessment read: form the view from the current facts first, as if new to this chart; only then "
                         "compare it with the previous read in Memory and say plainly what changed and why. Do not keep a "
                         "conclusion only because it was the previous one.")
    blocks.append(macro_block(macro, now))
    usage = {}
    answer = ask(prompt(blocks, now, trigger), system=system_text(version, rules), schema=SCHEMA, usage=usage)
    calls, rejected = validate(answer, reads)
    calls = {a: c for a, c in calls.items() if a in live}
    for asset, call in calls.items():
        if not reads[asset]["volume"] and call["strength"] == "strong":
            call["strength"] = "normal"      # the rule the strategy gives, held in code too: no volume, never Strong
            rejected.append(f"{LABEL[asset]}: Strong without volume data, lowered to Normal")
    for item in rejected:
        log.warning("chart read: rejected %s", item)
    if not calls:
        log.warning("chart read answer unusable; keeping the last one")
        return False
    thesis = {}
    for asset in live:
        save_state(asset, reads[asset], calls.get(asset), states[asset], now, trigger, version, read=True,
                   notes=[e for e in events if e.get("market", LABEL[asset]) == LABEL[asset]])
        if asset in calls:
            th = (load_state(asset).get("last_read") or {}).get("thesis") or {}
            thesis[asset] = th
            calls[asset]["thesis"] = {"id": th.get("id"), "verdict": th.get("verdict")}
            calls[asset]["flags"] = calls[asset].get("flags", []) + th.get("flags", [])
            for flag in calls[asset]["flags"]:
                log.warning("chart read: flagged %s: %s", LABEL[asset], flag)
    lead = events[0] if events else None
    minutes = lambda a, b: max(0, round((a - b).total_seconds() / 60))
    timing = {"data_age_min": next(((r.get("freshness") or {}).get("age_minutes") for r in reads.values()), None),
              "detected_after_close_min": minutes(datetime.fromisoformat(lead["first_seen"]),
                                                  datetime.fromisoformat(lead["t"]) + timedelta(minutes=lead.get("bar", 15)))
              if lead and lead.get("first_seen") and lead["tier"] != "provisional" else None,
              "waited_min": max((minutes(now, datetime.fromisoformat(e["first_seen"])) for e in events if e.get("first_seen")),
                                default=None),      # B50: the longest wait among the events read (was the first's)
              "gemini_s": usage.get("seconds")}
    payload = {"version": VERSION, "strategy": version, "built": now.isoformat(timespec="seconds"), "trigger": trigger,
               "tier": tier, "rebuild": rebuild, "timing": timing, "events": [e["what"] for e in events[:MAX_EVENTS_SHOWN]],
               "calls": calls, "bars": {a: r["t"].isoformat() for a, r in reads.items()}, "rejected": rejected,
               "usage": usage, "freshness": {a: r.get("freshness") for a, r in reads.items()},
               "facts": "\n\n".join(blocks), "day": day_id,
               "macro": {k: macro[k] for k in ("t", "bias", "strength")} if macro else None}
    _write(STORE, payload)
    ref = {a: p for a, p in (ref or {}).items() if a in calls and isinstance(p, (int, float))}
    if ref:
        entry = {"id": f"chart|{payload['built']}", "t": payload["built"], "day": day_id, "trigger": trigger,
                 "tier": tier, "strategy": version, "bias": {a: calls[a]["bias"] for a in ref},
                 "strength": {a: calls[a]["strength"] for a in ref},
                 "assessment": {a: {k: calls[a].get(k) for k in ("structure", "pressure", "stage", "regime", "evidence", *CONTROL)}
                                for a in ref},
                 "usage": {k: usage.get(k) for k in ("prompt", "cached", "answer", "thinking", "seconds")},
                 "data_age": {a: (r.get("freshness") or {}).get("age_minutes") for a, r in reads.items()}, "timing": timing,
                 "feed": {a: ((r.get("freshness") or {}).get("feed") or {}).get("mode") for a, r in reads.items()},
                 "thesis": {a: calls[a].get("thesis") for a in ref},
                 "flags": {a: calls[a].get("flags") or [] for a in ref}, "rejected": rejected,
                 "ref": ref, "out": {}}
        cutoff = (now - timedelta(days=LOG_DAYS)).isoformat()
        kept = [e for e in _load_log() if e.get("t", "") >= cutoff and e.get("id") != entry["id"]]
        _write(LOG, kept + [entry])
    _count_call(now, usage)
    log.info("technical view (strategy v%s, %s: %s): %s", version, tier, trigger[:120],
             ", ".join(f"{LABEL[a]} {c['bias']} {c['strength']}" for a, c in calls.items()))
    return True


def refresh(ask, day_entry, now=None, fetch=None):
    """A read on request, logged with the day view's own prices. Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        stored = load()
        if stored and now - datetime.fromisoformat(stored["built"]) < AFTER_DAY_GAP:
            return False
        if _calls_today(now) >= READS_FUSE:
            log.info("chart read skipped: safety fuse of %d reads today reached", READS_FUSE)
            return False
        return _run(ask, (day_entry or {}).get("ref"), "day view rebuilt", (day_entry or {}).get("id"), now, fetch)
    except Exception as error:
        log.warning("chart read failed: %s", str(error)[:200])
        return False


# ---------------------------------------------------------------- the event engine
MAX_EVENTS_SHOWN = 8
# weakness of one side is not strength of the other (strategy module 24): these stay early warnings, but carry
# no direction - what they show is a side losing force, not the other side taking control
WEAKNESS_ONLY = {"momentum fading", "no new extreme", "effort without result", "objective not reached"}
MIDDLE_NOISE = {"acceptance", "rejection", "15m shift", "displacement", "sweep", "failed break"}   # in a range's middle third
RANGE_SENSITIVE = {"1H break", "15m shift", "sweep", "displacement", "failed break"}
SEEN_KEPT = 300
TIER_ORDER = ("confirmed", "significant", "early", "provisional")


def load_watch():
    try:
        stored = json.loads(WATCH.read_text())
        return stored if isinstance(stored, dict) else {}
    except Exception:
        return {}


def _save_watch(state):
    _write(WATCH, state)


def _count_call(now, usage):
    """API use per UTC day: calls, tokens (cached and not), and response time."""
    state = load_watch()
    day = now.date().isoformat()
    api = state.get("api") if (state.get("api") or {}).get("day") == day else {"day": day, "calls": 0, "prompt": 0,
                                                                             "cached": 0, "answer": 0, "thinking": 0, "seconds": []}
    api["calls"] += 1
    for k in ("prompt", "cached", "answer", "thinking"):
        api[k] += int(usage.get(k) or 0)
    if usage.get("seconds") is not None:
        api["seconds"] = (api["seconds"] + [usage["seconds"]])[-40:]
    state["api"] = api
    _save_watch(state)


def detect(r, state, checked, now):
    """
    Everything the chart has done that may change the view, from completed candles (plus the forming candle,
    as provisional). Each event: key (stable, so it is read once), tier, kind, a plain description,
    direction ("up", "down" or None) and time. Uses only candles up to `now`: nothing from the future.
    """
    out = []
    if r["stale"]:
        return out
    life = TRIGGERS["event_life"]
    fresh = lambda t: t is not None and (checked is None or t > checked) and now - t <= life
    recent = lambda t: t is not None and now - t <= life
    trend = r["s1h"]["trend"]
    atr1h = r.get("atr1h") or 0
    # inside a range, breaks and sweeps are mostly two-sided noise (strategy module 18): they count as early
    # signs there - a read needs a second kind of sign or the same sign again - while expansion out of the
    # range still counts in full
    flat15 = bool(r.get("range") and r["range"][2]) or \
        ((r.get("regime") or {}).get("15m") or {}).get("reading") in ("consolidating", "compressing")
    flat1h = ((r.get("regime") or {}).get("1H") or {}).get("reading") in ("consolidating", "compressing")
    box = r.get("box") if not (r.get("box") or {}).get("accepted") else None   # a range price has left no longer frames events
    # the areas that matter most: 1H/4H order blocks and FVGs, and the 1H protected swing
    poi = [(z["lo"], z["hi"]) for z in r["all_zones"] if z["tf"] in ("1H", "4H")]
    if r["s1h"].get("protected"):
        poi.append((r["s1h"]["protected"]["level"], r["s1h"]["protected"]["level"]))
    near = lambda px: bool(atr1h) and any(lo - TRIGGERS["near_area_atr"] * atr1h <= px <= hi + TRIGGERS["near_area_atr"] * atr1h
                                          for lo, hi in poi)

    def add(key, tier, kind, what, direction, t, level=None, strength=None, bar=15):
        if flat1h and kind == "deep pullback":
            return                                   # deep swings are the normal rhythm of a 1H range
        if flat1h and kind == "acceptance":
            tier, what = "early", what + " (1H ranging: areas get crossed both ways)"
        elif flat1h and tier == "confirmed" and kind != "range acceptance":
            tier, what = "significant", what + " (1H ranging)"
        elif tier in ("significant", "confirmed") and kind in RANGE_SENSITIVE and kind != "1H break" and flat15:
            tier, what = "early", what + " (inside a 15m range)"
        weakens = None
        if kind in WEAKNESS_ONLY and direction in ("up", "down"):
            weakens, direction = ("down" if direction == "up" else "up"), None
        place = range_place(box, level if level is not None else r["price"])
        if place == "middle" and tier == "significant" and kind in MIDDLE_NOISE:
            tier, what = "early", what + " (middle of the 1H range: rotation)"
        out.append({"key": key, "tier": tier, "kind": kind, "what": what, "dir": direction, "range_pos": place, "weakens": weakens,
                    "t": t.isoformat() if isinstance(t, datetime) else t, "bar": bar,
                    "level": round(level, 4) if level is not None else None, "strength": strength,
                    "near": near(level if level is not None else r["price"]), "atr": atr1h})

    # confirmed: the 1H structure itself, and areas the 1H/4H respected that price has now closed through
    for e in r["s1h"]["events"]:
        if fresh(e["t"]) and not e.get("failed"):
            add(f"1H-{e['kind']}-{e['dir']}-{e['t']:%Y%m%dT%H%M}", "confirmed", "1H break",
                f"1H {e['kind']} {e['dir']} through {_px(e['level'])}", e["dir"], e["t"], e["level"], bar=60)
        if e.get("failed") and fresh(e["failed"]):
            add(f"1H-failed-{e['t']:%Y%m%dT%H%M}", "significant", "failed break",
                f"1H {e['kind']} {e['dir']} through {_px(e['level'])} failed", "down" if e["dir"] == "up" else "up", e["failed"],
                e["level"], bar=60)
    open_ids = {z["id"] for z in r["all_zones"]}
    for zid, z in (state.get("zones") or {}).items():
        if z.get("tf") in ("1H", "4H") and z.get("kind") == "OB" and zid not in open_ids and \
                datetime.fromisoformat(z["created"]) >= now - timedelta(days=HTF_DAYS[z["tf"]]) and z.get("state") != "fresh":
            add(f"accept-{zid}", "confirmed", "acceptance", f"closed through the respected {z['tf']} {z['side']} {z['kind']} "
                f"{_px(z['lo'])}-{_px(z['hi'])}", "down" if z["side"] == "bull" else "up", r["t"], (z["lo"] + z["hi"]) / 2)

    # significant: 15m shifts, sweeps, opposing displacement, rejection, expansion, a pending condition met
    for e in r["s15"]["events"]:
        if fresh(e["t"]) and not e.get("failed"):
            if e["kind"] == "CHoCH" or (trend and e["dir"] != trend):
                add(f"15m-{e['kind']}-{e['dir']}-{e['t']:%Y%m%dT%H%M}", "significant", "15m shift",
                    f"15m {e['kind']} {e['dir']} through {_px(e['level'])}{' with displacement' if e['disp'] else ''}",
                    e["dir"], e["t"], e["level"])
            else:
                add(f"15m-{e['kind']}-{e['dir']}-{e['t']:%Y%m%dT%H%M}", "early", "continuation",
                    f"15m BOS {e['dir']} with the 1H trend", e["dir"], e["t"], e["level"])
        if e.get("failed") and fresh(e["failed"]):
            add(f"15m-failed-{e['t']:%Y%m%dT%H%M}", "significant", "failed break",
                f"15m break {e['dir']} through {_px(e['level'])} failed", "down" if e["dir"] == "up" else "up", e["failed"],
                e["level"])
    for x in r["sweeps"]:
        if fresh(x["t"]):
            direction = "down" if x["kind"] == "high" else "up"
            # a sweep against the trend may start a turn; one in the trend's direction is a pause in it
            add(f"sweep-{x['name']}-{x['t']:%Y%m%dT%H%M}", "significant" if not trend or direction != trend else "early",
                "sweep", f"swept {x['name']} {_px(x['level'])} and closed back ({_rv(x['vol'])})", direction, x["t"],
                x["level"], x.get("vol"))
    for t, side, vol in r.get("disp_bars") or []:
        direction = "up" if side == "bull" else "down"
        if fresh(t) and (vol or 0) >= ELEVATED:
            tier = "significant" if trend and direction != trend else "early"
            add(f"disp-{side}-{t:%Y%m%dT%H%M}", tier, "displacement",
                f"15m {side} displacement on RVOL {vol}{' against the 1H trend' if tier == 'significant' else ''}", direction, t,
                r["price"] if t == r["t"] else None, vol)
    for z, seen in r["reactions"]:
        d = seen["away"]
        if recent(seen["t"]) and d["atr"] is not None and d["atr"] >= TRIGGERS["rejection_atr"] and not d["closed_beyond"]:
            add(f"reject-{z['id']}-{seen['t']:%Y%m%dT%H%M}", "significant", "rejection",
                f"rejected from the {z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])} ({d['atr']:+.1f} ATR away)",
                "up" if z["side"] == "bull" else "down", seen["t"], (z["lo"] + z["hi"]) / 2, abs(d["atr"]))
        if recent(seen["t"]) and d["closed_beyond"] >= 2 and z["tf"] in ("1H", "4H"):
            add(f"accept-{z['id']}", "confirmed", "acceptance",
                f"{d['closed_beyond']} closes beyond the {z['tf']} {z['side']} {z['kind']} {_px(z['lo'])}-{_px(z['hi'])}",
                "down" if z["side"] == "bull" else "up", seen["t"], (z["lo"] + z["hi"]) / 2)
    for x in r.get("expansion") or []:
        if fresh(x["t"]):
            add(f"expand-{x['t']:%Y%m%dT%H%M}", "significant", "expansion",
                f"15m expansion {x['dir']} out of consolidation ({_rv(x['vol'])})", x["dir"], x["t"])
    last = state.get("last_read") or {}
    for item, result in check_pending(last.get("pending"), last["t"], r["recent"], now) if last.get("t") else []:
        if result.startswith("MET"):
            add(f"pending-{last['t']}-{item['condition'][:40]}", "significant", "pending met",
                f"pending condition met: {item['condition']}", None, r["t"], item.get("level"))
        elif item.get("level") is not None and atr1h and abs(r["price"] - item["level"]) <= TRIGGERS["pending_near_atr"] * atr1h:
            add(f"pending-near-{last['t']}-{item['condition'][:40]}", "early", "pending near",
                f"price is at the pending level {_px(item['level'])} ({item['condition']})", None, r["t"], item["level"])

    # early warning: the direction losing quality before anything breaks
    if trend:
        legs = [l for l in r["legs"].get("15m") or [] if not l["open"]]
        pushes = [l for l in legs if l["dir"] == trend]
        if len(pushes) >= 2 and recent(pushes[-1]["t"]):
            a, b = pushes[-2], pushes[-1]
            if (a["atr"] and b["atr"] is not None and b["atr"] < TRIGGERS["shrink"] * a["atr"]) or \
                    b["eff"] <= a["eff"] - TRIGGERS["efficiency_drop"]:
                add(f"fade-{b['t']:%Y%m%dT%H%M}", "early", "momentum fading",
                    f"15m push {trend} smaller or less efficient ({a['atr']} -> {b['atr']} ATR, eff {a['eff']} -> {b['eff']})",
                    "down" if trend == "up" else "up", b["t"])
        s15 = r["s15"]
        if trend == "up" and "lower high" in s15["seq"] and fresh(s15.get("swing_high_t")):
            add(f"no-new-high-{s15['swing_high_t']:%Y%m%dT%H%M}", "early", "no new extreme",
                f"15m made a lower high {_px(s15['swing_high'])} in a 1H uptrend", "down", s15["swing_high_t"], s15["swing_high"])
        if trend == "down" and "higher low" in s15["seq"] and fresh(s15.get("swing_low_t")):
            add(f"no-new-low-{s15['swing_low_t']:%Y%m%dT%H%M}", "early", "no new extreme",
                f"15m made a higher low {_px(s15['swing_low'])} in a 1H downtrend", "up", s15["swing_low_t"], s15["swing_low"])
        now_leg = (r["legs"].get("15m") or [None])[-1]
        if now_leg and now_leg["open"] and now_leg["dir"] != trend and (now_leg.get("share") or 0) >= TRIGGERS["deep_pullback"]:
            add(f"pullback-{legs[-1]['t']:%Y%m%dT%H%M}" if legs else "pullback", "early", "deep pullback",
                f"15m pullback against the 1H trend is {now_leg['share']}% of the leg before", now_leg["dir"], r["t"])
    e = r.get("effort") or {}
    if e.get("vol") and e.get("before") and e["vol"] >= TRIGGERS["effort_vol"] and (e.get("body") or 9) <= TRIGGERS["effort_body"] \
            and e["progress"] <= TRIGGERS["effort_progress"] * e["before"]:
        add(f"effort-{r['t']:%Y%m%dT%H%M}", "early", "effort without result",
            f"15m volume {e['vol']}x with bodies {e['body']}x and progress {e['progress']} vs {e['before']} ATR", None, r["t"])
    lb = r.get("last_bar") or {}
    if (lb.get("rvol") or 0) >= TRIGGERS["high_effort_rvol"] and lb.get("body", 1) <= TRIGGERS["high_effort_body"] and fresh(r["t"]):
        add(f"churn-{r['t']:%Y%m%dT%H%M}", "early", "effort without result",
            f"last 15m candle on RVOL {lb['rvol']} with a small body: heavy two-way trade", None, r["t"])
    flat = r.get("range")
    if flat and flat[2] and atr1h:
        at = [z for z in r["zones"] if min(abs(z["lo"] - r["price"]), abs(z["hi"] - r["price"])) <= TRIGGERS["near_area_atr"] * atr1h
              or z["lo"] <= r["price"] <= z["hi"]]
        if at:
            add(f"compress-{at[0]['id']}", "early", "compression at area",
                f"15m compressing at the {at[0]['tf']} {at[0]['side']} {at[0]['kind']} {_px(at[0]['lo'])}-{_px(at[0]['hi'])}",
                None, r["t"], (at[0]["lo"] + at[0]["hi"]) / 2)
    if r.get("pressure_tests", 0) >= TRIGGERS["pressure_tests"] and r["s1h"].get("protected"):
        pr = r["s1h"]["protected"]
        add(f"pressure-{pr['kind']}-{pr['level']:.2f}-{r['t']:%Y%m%dT%H}", "early", "pressure on protected swing",
            f"{r['pressure_tests']} of the last 8 15m candles tested the 1H protected {pr['kind']} {_px(pr['level'])}",
            "down" if pr["kind"] == "low" else "up", r["t"], pr["level"], r["pressure_tests"])
    before = ((state.get("measures") or [None])[-1] or {}).get("regime") or {}
    for tf in ("1H",):                   # the 15m reading flickers near its thresholds; it is in the facts every read
        now_reading = ((r.get("regime") or {}).get(tf) or {}).get("reading")
        if before.get(tf) and now_reading and now_reading != before[tf]:
            add(f"regime-{tf}-{before[tf]}-{now_reading}-{r['t']:%Y%m%d}",
                "significant" if now_reading == "abnormal volatility" else "early",
                "regime change", f"{tf} regime reading {before[tf]} -> {now_reading}", None, r["t"])

    # the 1H range's edges: a breakout that failed is significant (back into the box); acceptance outside is the
    # range ending (module 18). Judged on the box as a whole, not on one area inside it.
    rb = r.get("box")
    if rb:
        for f in rb["failed"]:
            if recent(f["t"]):
                add(f"range-failed-{f['side']}-{f['t']:%Y%m%dT%H%M}", "significant", "failed range breakout",
                    f"breakout {f['side']} the 1H range {_px(rb['lo'])}-{_px(rb['hi'])} failed (closed back inside)",
                    "down" if f["side"] == "above" else "up", f["t"], rb["hi"] if f["side"] == "above" else rb["lo"])
        if rb["accepted"] and recent(rb["accepted"]["t"]):
            side = rb["accepted"]["side"]
            add(f"range-accepted-{side}-{rb['since']:%Y%m%dT%H%M}", "confirmed", "range acceptance",
                f"two 1H closes {side} the 1H range {_px(rb['lo'])}-{_px(rb['hi'])}: accepted outside", "up" if side == "above" else "down",
                rb["accepted"]["t"], rb["hi"] if side == "above" else rb["lo"], bar=60)

    # expectations against behaviour (strategy module 23): what the last read expected, and what price did
    old = {x["id"]: x for x in state.get("expectations") or []}
    last_t = (state.get("last_read") or {}).get("t")
    owned = {t.get("current_expectation") for t in state.get("theses") or [] if t["status"] == "active"}
    for x in track_expectations(state.get("expectations"), r, now):
        was = old.get(x["id"], {})
        if x.get("made") != last_t and x["id"] not in owned:
            continue                                     # only the view in force: its scenarios and each active thesis
        lead = x["role"] == "primary"
        against = {"up": "down", "down": "up"}.get(x["dir"])
        if x.get("status") != was.get("status", "open"):
            if x["status"] == "invalidated":
                add(f"expect-{x['id']}-invalidated", "significant" if lead else "early", "expectation failed",
                    f"the {x['role']} scenario was invalidated ({x['outcome']})", against,
                    datetime.fromisoformat(x["resolved"]), x.get("invalidation"))
            elif x["status"] == "fulfilled":
                add(f"expect-{x['id']}-fulfilled", "significant", "objective reached",
                    f"the {x['role']} scenario reached its objective ({x['outcome']}): what follows decides",
                    None if lead else x["dir"], datetime.fromisoformat(x["resolved"]), x.get("objective"))
        if x.get("area_result") and not was.get("area_result"):
            verdict = x["area_result"]["verdict"]
            if verdict.startswith("opposite") or verdict == "weaker than expected":
                add(f"expect-{x['id']}-area", "significant" if verdict.startswith("opposite") and lead else "early",
                    "unexpected reaction", f"the {x['role']} scenario expected {x['expected_reaction']} at its area; "
                    f"got {x['area_result']['word']} ({verdict})", against if lead and verdict.startswith("opposite") else None,
                    datetime.fromisoformat(x["area_result"]["t"]))
        if lead and x.get("stalled") and not was.get("stalled"):
            add(f"expect-{x['id']}-stalled", "early", "objective not reached",
                f"the primary scenario made little progress toward its objective {_px(x['objective'])} in 6 hours",
                against, datetime.fromisoformat(x["stalled"]), x.get("objective"))
    # a transition that fails: opposing pressure was building, then the established side broke structure its way
    last = state.get("last_read") or {}
    if last.get("stage") in ("emerging opposing pressure", "potential transition") and last.get("structure") in ("Bullish", "Bearish"):
        own = "up" if last["structure"] == "Bullish" else "down"
        read_at = datetime.fromisoformat(last["t"])
        for e in r["s15"]["events"] + r["s1h"]["events"]:
            if e["dir"] == own and e["t"] > read_at and recent(e["t"]):
                add(f"failed-transition-{e['t']:%Y%m%dT%H%M}", "significant", "failed transition",
                    f"after opposing pressure ({last['stage']}), price broke structure {own} again: "
                    f"{e['kind']} through {_px(e['level'])} - the established side may have regained control",
                    own, e["t"], e["level"])
                break

    # provisional: the forming candle alone, scaled for how much of it has passed
    p = r.get("provisional")
    if p and p["minutes"] >= TRIGGERS["provisional_minutes"] and (p.get("range_atr") or 0) >= TRIGGERS["provisional_range"] \
            and (p.get("projected") or 0) >= TRIGGERS["provisional_vol"]:
        direction = "up" if p["c"] > p["o"] else "down"
        add(f"prov-{p['t']:%Y%m%dT%H%M}", "provisional", "forming candle",
            f"PROVISIONAL: forming 15m candle {direction}, {p['range_atr']} ATR wide, volume on pace for {p['projected']}x",
            direction, p["t"])
    seen, unique = set(), []
    for e in out:
        if e["key"] not in seen:
            seen.add(e["key"])
            unique.append(e)
    return unique


def fingerprint(r):
    """The parts of the chart whose change matters to the view: trends, the 1H regime, the protected swing,
    the 1H/4H areas (and whether price has touched them), and yesterday's and last week's highs and lows.
    Stable while nothing material happens, so an unchanged market is not read again just because time passed."""
    pr = r["s1h"].get("protected") or {}
    return {"trend": [r["s4h"]["trend"], r["s1h"]["trend"]],
            "regime": ((r.get("regime") or {}).get("1H") or {}).get("reading"),
            "protected": [pr.get("kind"), round(pr["level"], 2) if pr.get("level") is not None else None],
            "zones": {z["id"]: bool(z["touches"]) for z in r["all_zones"] if z["tf"] in ("1H", "4H")},
            "external": sorted(x["id"] for x in r["liquidity"] if x["id"][:3] in ("PDH", "PDL", "PWH", "PWL") and x["taken"])}


def material(r, last):
    """What changed materially since the last AI read ([] when nothing did). `last` is the watch's record of that read.
    A new area forming away from price is not material by itself (the next read lists it); an area price has
    reached for the first time, or closed through, is."""
    if not last or not isinstance((last.get("fp") or {}).get("zones"), dict):
        return ["no earlier read to compare with"]
    now_fp, old = fingerprint(r), last["fp"]
    out = [w for k, w in (("trend", "1H/4H trend"), ("regime", "1H regime"), ("protected", "protected swing"),
                          ("external", "yesterday's or last week's high/low taken")) if old.get(k) != now_fp[k]]
    if any(zid not in now_fp["zones"] for zid in old["zones"]):
        out.append("a 1H/4H area closed through or filled")
    if any(touched and not old["zones"].get(zid, True) for zid, touched in now_fp["zones"].items()):
        out.append("price reached a 1H/4H area")
    atr = r.get("atr1h") or 0
    if atr and last.get("price") is not None and abs(r["price"] - last["price"]) >= TRIGGERS["drift_atr"] * atr:
        out.append(f"price {abs(r['price'] - last['price']) / atr:.1f} ATR from the last read")
    return out


def _repeat(e, areas, now, fp_now=None):
    """
    True only for a repeated observation: the same kind of development, the same way, on the same timeframe,
    within 0.5 ATR of an area read in the last 3 hours, not clearly stronger, and with the market's
    material picture (fingerprint) unchanged since that read. A different kind, direction or timeframe, a
    stronger one, or one arriving after the picture changed is a genuine development and is read.
    Confirmed structure is never treated as a repeat.
    """
    if e["tier"] == "confirmed" or e.get("level") is None or not e.get("atr"):
        return False
    for a in areas:
        if a["kind"] == e["kind"] and a["dir"] == e["dir"] and a.get("bar", 15) == e.get("bar", 15) \
                and now - datetime.fromisoformat(a["t"]) < TRIGGERS["cluster_life"] \
                and abs(a["level"] - e["level"]) <= TRIGGERS["cluster_atr"] * e["atr"] \
                and (e.get("strength") is None or a.get("strength") is None or e["strength"] <= a["strength"] * TRIGGERS["repeat_strength"]) \
                and (fp_now is None or a.get("fp") is None or a["fp"] == _fp_key(fp_now)):
            return True
    return False


def _fp_key(fp):
    """A short stable key for a fingerprint, stored with each area read."""
    return json.dumps(fp, sort_keys=True)[:4000]


# ---------------------------------------------------------------- B50: decisive developments
VIEW_LEVEL = re.compile(r"\b(above|over|beyond|below|under)\b[^\d;.]{0,30}?"
                        r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,6}(?:\.\d+)?)", re.I)
LEVEL_TOLERANCE = 0.6        # a parsed level must be this close to a price in the facts or a structured level


def view_conditions(call, r, asset):
    """
    The conditions that change the published view, STRUCTURED and validated, stored with the read (B50):
      1. the primary scenario's invalidation (level and side - validated by the scenario checks),
      2. each pending condition with a level and a side (validated by validate()),
      3. bias-change levels in "changes_view" only when they are not already above, each with an explicit side
         ("above"/"below" next to it) and a level that appears in the facts given to Gemini or among the
         structured levels; anything else is rejected and kept with its reason, never guessed.
    Returns (conditions, rejected).
    """
    out, rejected = [], []

    def add(level, side, source, text):
        if level is None or side not in ("above", "below"):
            return
        if any(abs(c["level"] - level) < 0.05 and c["direction"] == side for c in out):
            return
        out.append({"level": round(float(level), 4), "direction": side, "source": source, "text": str(text)[:120]})

    primary = next((sc for sc in call.get("scenarios") or [] if sc.get("role") == "primary"), None)
    if primary:
        add(primary.get("invalidation"), primary.get("invalidation_direction"), "primary invalidation", primary.get("path"))
    for item in call.get("pending") or []:
        add(item.get("level"), item.get("direction"), "pending", item.get("condition"))
    text = str(call.get("changes_view") or "")
    if text and r:
        try:
            known = [float(x.replace(",", "")) for x in PRICE_LIKE.findall(facts(asset, r))] + [r["price"]]
        except Exception:
            known = [r.get("price") or 0]
        known += [c["level"] for c in out]
        for clause in re.split(r"[;\n]", text):
            for word, raw in VIEW_LEVEL.findall(clause):
                level = float(raw.replace(",", ""))
                side = "above" if word.lower() in ("above", "over", "beyond") else "below"
                if word.lower() == "beyond":
                    rejected.append({"text": clause.strip()[:120], "why": "'beyond' gives no side"})
                    continue
                if not (0.5 * r["price"] <= level <= 1.5 * r["price"]) or \
                        not any(abs(level - k) <= LEVEL_TOLERANCE for k in known):
                    rejected.append({"text": clause.strip()[:120], "why": f"{raw} is not a price in the facts"})
                    continue
                add(level, side, "bias change", clause.strip())
    return out[:6], rejected[:4]


def decisive_events(state, r, now, market):
    """
    B50: developments that settle a condition of the view in force, from completed candles only (closes of
    candles that ended after the read). Pending conditions and the primary invalidation/objective already come
    from detect() (marked decisive by mark_decisive); this adds the validated bias-change levels and an ambiguous
    primary outcome. Each condition can start at most one event per read (its key holds the read's time), so price
    crossing the same level again and again asks Gemini nothing more until a new read publishes it again.
    """
    last = state.get("last_read") or {}
    if not last.get("t") or r is None:
        return []
    made = datetime.fromisoformat(last["t"])
    out = []
    covered = {(round(c["level"], 2), c["direction"]) for c in last.get("view_changes") or []
               if c["source"] in ("pending", "primary invalidation")}
    for c in last.get("view_changes") or []:
        if c["source"] != "bias change" or (round(c["level"], 2), c["direction"]) in covered:
            continue
        hit = _crossing(r.get("recent") or [], made, c["level"], c["direction"])
        if hit:
            out.append({"key": f"decisive-{last['t']}-{c['direction']}-{c['level']:.2f}", "tier": "significant",
                        "kind": "view condition met", "decisive": "bias-change level", "side": c["direction"],
                        "what": f"15m close {_px(hit[1])} {c['direction']} the published bias-change level "
                                f"{_px(c['level'])} (\"{c['text'][:80]}\")",
                        "dir": "up" if c["direction"] == "above" else "down", "t": hit[0].isoformat(), "bar": 15,
                        "level": c["level"], "strength": None, "atr": r.get("atr1h"), "market": market})
    for x in track_expectations(state.get("expectations"), r, now):
        if x.get("made") == last["t"] and x["role"] == "primary" and x.get("status") == "ambiguous":
            out.append({"key": f"expect-{x['id']}-ambiguous", "tier": "significant", "kind": "objective and invalidation",
                        "decisive": "primary objective and invalidation", "side": x.get("invalidation_direction"),
                        "what": f"the primary scenario: {x['outcome']}",
                        "dir": None, "t": (datetime.fromisoformat(x["resolved"]) - QUARTER).isoformat(), "bar": 15,
                        "level": x.get("invalidation"), "strength": None, "atr": r.get("atr1h"), "market": market})
    return out


def _crossing(recent, made, level, side):
    """The first completed 15m close after the read (by candle end) beyond `level` that CROSSED it - the close
    before it was not beyond - as (start, close); None otherwise. A condition price already sat beyond at the read
    (Gemini restating a level that is already met) is not a fresh development, so it never bypasses the gap."""
    beyond = (lambda c: c > level) if side == "above" else (lambda c: c < level)
    before = None
    for t, close in recent:
        if t + QUARTER > made and beyond(close):
            return (t, close) if before is not None and not beyond(before) else None
        before = close
    return None


def mark_decisive(events, state, r=None):
    """Mark detect()'s events that settle the view in force: a pending condition met by a fresh crossing, and the
    primary scenario of the latest read invalidated or reaching its objective. Nothing else changes in them."""
    last_t = (state.get("last_read") or {}).get("t")
    roles = {x["id"]: (x["role"], x.get("made")) for x in state.get("expectations") or []}
    pending = {f"pending-{last_t}-{p.get('condition', '')[:40]}": p for p in (state.get("last_read") or {}).get("pending") or []}
    for e in events:
        key = e.get("key", "")
        if e.get("kind") == "pending met" and last_t and key in pending:
            item = pending[key]
            if r is None or item.get("level") is None or \
                    _crossing(r.get("recent") or [], datetime.fromisoformat(last_t), item["level"], item.get("direction")):
                e["decisive"], e["side"] = "pending condition met", item.get("direction")
        elif key.startswith("expect-") and e.get("kind") in ("expectation failed", "objective reached"):
            xid = key[len("expect-"):].rsplit("-", 1)[0]
            role, made = roles.get(xid, (None, None))
            if role == "primary" and made == last_t:
                x = next((y for y in state.get("expectations") or [] if y["id"] == xid), {})
                if e["kind"] == "expectation failed":
                    e["decisive"], e["side"] = "primary invalidated", x.get("invalidation_direction")
                else:
                    up = (x.get("objective") or 0) > (x.get("price") or 0)
                    e["decisive"], e["side"] = "primary objective reached", "above" if up else "below"
    return events


def _bypass_levels(ws, now):
    """Levels that started a decisive bypass read in the last cluster_life (3 h)."""
    kept = [u for u in ws.get("bypass_levels") or [] if now - datetime.fromisoformat(u["t"]) < TRIGGERS["cluster_life"]]
    ws["bypass_levels"] = kept
    return kept


def _bypasses(ws, now):
    """Reads started by a decisive bypass in the last hour (kept for two hours)."""
    kept = [t for t in ws.get("bypasses") or [] if now - datetime.fromisoformat(t) < timedelta(hours=2)]
    ws["bypasses"] = kept
    return [t for t in kept if now - datetime.fromisoformat(t) < timedelta(hours=1)]


def _hold(e, why, eligible):
    """Record on a held event why it waits and from when it may be read (None: on a condition, not a time)."""
    e["why"] = why
    e["eligible_at"] = eligible.isoformat(timespec="seconds") if eligible else None


def plan(events, ws, stored, now, new_candles, r, budget="ok", view=None):
    """
    Whether to read now: (tier, chosen events, avoided {reason: count}, all events). Read as soon as the
    evidence justifies it, and not otherwise:
      confirmed / significant developments - after a short gap; ones that arrive inside the gap are kept
        (carried) until read, never dropped;
      early signs - two kinds together, one seen on two checks, or one at a key area against the current view
        (no waiting for confirmation when a transition is developing where it matters);
      nothing new - only if the chart changed materially since the last read, or the heartbeat is due.
    Repeats of a development already read at the same area are not read again. Budgets never hold a read
    back here: they are information; only a hard limit (gemini_usage, opt-in) stops calls.
    """
    avoided = {}
    skip = lambda why: avoided.__setitem__(why, avoided.get(why, 0) + 1)
    seen = set(ws.get("seen") or [])
    keys = {e["key"] for e in events}
    for c in ws.get("carry") or []:          # developments still waiting for a read, from earlier checks
        life = TRIGGERS["early_carry"] if c["tier"] == "early" else TRIGGERS["carry_life"]
        if c["key"] not in keys and c["key"] not in seen and now - datetime.fromisoformat(c["first_seen"]) <= life:
            events = events + [dict(c, carried=True)]
    first = {c["key"]: c["first_seen"] for c in ws.get("carry") or []}
    for e in events:
        e.setdefault("first_seen", first.get(e["key"], now.isoformat(timespec="seconds")))
    unseen = []
    fp_now = fingerprint(r) if r is not None else None
    for e in events:
        if e["key"] in seen:
            continue
        if not e.get("decisive") and _repeat(e, ws.get("areas") or [], now, fp_now):   # B50.1: a decisive event
            skip("same development at an area just read")                               # is new by definition
        else:
            unseen.append(e)
    ws.pop("material", None)                 # B50: only the read that used it may show it (was stale since 16 Dec)
    last_read = datetime.fromisoformat(stored["built"]) if stored else None
    since = now - last_read if last_read else timedelta(days=9)
    after = lambda gap: last_read + gap if last_read else None
    by = {tier: [e for e in unseen if e["tier"] == tier] for tier in TIER_ORDER}
    decisive = [e for e in unseen if e.get("decisive") and e["tier"] in ("confirmed", "significant")]
    used = _bypass_levels(ws, now)
    for e in decisive:                       # a level that already started a bypass: normal gaps from now on
        if e.get("level") is not None and any(          # B50.1: the SAME condition - same side, same level
                abs(e["level"] - u["level"]) <= TRIGGERS["restated_level"] and u.get("side") == e.get("side")
                for u in used):
            e["decisive_note"] = "this level already started a bypass read in the last 3 h: normal gap"
    decisive = [e for e in decisive if not e.get("decisive_note")]
    tier, chosen = None, []
    bypass_held = None
    kinds = {e["kind"] for e in by["early"]}
    persistent = {e["kind"] for e in by["early"] if not e.get("carried")} & set(ws.get("early_kinds") or [])   # seen again, newly
    at_area = [e for e in by["early"] if e.get("near") and e.get("dir") and view in ("up", "down") and e["dir"] != view]
    if by["confirmed"] and since >= TRIGGERS["confirmed_gap"]:
        tier, chosen = "confirmed structural event", by["confirmed"] + by["significant"] + by["early"]
    elif decisive and since < TRIGGERS["significant_gap"]:
        # B50: one read for everything the view in force set as decisive (several in one candle: one read)
        if since < TRIGGERS["decisive_gap"]:
            bypass_held = ("decisive: minimum 5 min after the last read", after(TRIGGERS["decisive_gap"]))
        elif len(_bypasses(ws, now)) >= TRIGGERS["decisive_per_hour"]:
            first = min(datetime.fromisoformat(t) for t in _bypasses(ws, now))
            bypass_held = (f"decisive: hourly bypass cap ({TRIGGERS['decisive_per_hour']} in 60 min) reached",
                           min(first + timedelta(hours=1), after(TRIGGERS["significant_gap"])))
        else:
            tier, chosen = "decisive technical event", by["confirmed"] + by["significant"] + by["early"]
            ws["bypass_pending"] = True                   # counted as a bypass if the read is made (watch)
    if tier:
        pass
    elif by["significant"] and since >= TRIGGERS["significant_gap"]:
        tier, chosen = "significant technical event", by["significant"] + by["early"]
    elif by["early"] and (len(kinds) >= TRIGGERS["early_needs"] or persistent or at_area) and since >= TRIGGERS["early_gap"]:
        tier, chosen = "early warning", by["early"]
    elif by["provisional"] and since >= TRIGGERS["provisional_gap"]:
        tier, chosen = "provisional early warning", by["provisional"] + by["early"]
    elif new_candles and since >= TRIGGERS["routine_gap"]:
        changed = material(r, ws.get("read"))
        if changed:
            tier, chosen = "material change", []
            ws["material"] = changed
        elif since >= TRIGGERS["heartbeat"]:
            tier, chosen = "heartbeat", []
        else:
            skip("no material change since the last read")
    if not tier:
        if bypass_held:
            skip(bypass_held[0])
        elif by["confirmed"] or by["significant"]:
            skip("waiting for the minimum gap (kept for the next check)")
        elif by["early"]:
            skip("early sign not yet confirmed")
        for e in unseen:                         # B50: every held event says why, and from when
            if e.get("decisive") and bypass_held:
                _hold(e, bypass_held[0], bypass_held[1])
            elif e["tier"] == "confirmed":
                _hold(e, "confirmed: 10 min after the last read", after(TRIGGERS["confirmed_gap"]))
            elif e["tier"] == "significant":
                _hold(e, "significant: 20 min after the last read", after(TRIGGERS["significant_gap"]))
            elif e["tier"] == "early":
                _hold(e, "early: needs a second kind of sign, the same sign again, or one at a key area against the view"
                      + ", 30 min after the last read", None)
            elif e["tier"] == "provisional":
                _hold(e, "provisional: 30 min after the last read", after(TRIGGERS["provisional_gap"]))
    return tier, chosen, avoided, events


def after_check(ws, events, newest, now):
    """The watch's memory after a check: the candle checked, early signs seen, and significant developments
    not yet read (carried until read, for at most carry_life - through gap waits and Gemini outages)."""
    seen = set(ws.get("seen") or [])
    ws.update(checked=newest.isoformat(),
              early_kinds=sorted({e["kind"] for e in events if e["tier"] == "early" and e["key"] not in seen
                                  and not e.get("carried")}),
              carry=[e for e in events if e["key"] not in seen and (
                         (e["tier"] in ("confirmed", "significant") and now - datetime.fromisoformat(e["first_seen"]) <= TRIGGERS["carry_life"])
                         or (e["tier"] == "early" and now - datetime.fromisoformat(e["first_seen"]) <= TRIGGERS["early_carry"]))][-24:])
    return ws


def after_read(ws, events, chosen, now, r=None):
    """The watch's memory after a read: every event it was given is seen, the kinds and areas that led are
    noted (so repeats are recognised), and the chart's fingerprint is kept to compare the next checks with."""
    ws["seen"] = ((ws.get("seen") or []) + [e["key"] for e in events])[-SEEN_KEPT:]
    ws.pop("material", None)
    ws["early_kinds"], ws["carry"] = [], []
    ws.pop("kinds_read", None)
    stamp = now.isoformat(timespec="seconds")
    areas = [a for a in ws.get("areas") or [] if now - datetime.fromisoformat(a["t"]) < TRIGGERS["cluster_life"]]
    fp = _fp_key(fingerprint(r)) if r is not None else None
    areas += [{"kind": e["kind"], "dir": e["dir"], "level": e["level"], "strength": e.get("strength"), "t": stamp,
               "bar": e.get("bar", 15), "fp": fp} for e in chosen if e.get("level") is not None]
    ws["areas"] = areas[-40:]
    if r is not None:
        ws["read"] = {"t": stamp, "fp": fingerprint(r), "price": r["price"]}
        ws["reads_since_rebuild"] = ws.get("reads_since_rebuild", 0) + 1
    ws.pop("quota_until", None)
    ws.pop("ai_down", None)
    return ws


def _count_avoided(ws, now, avoided):
    """Requests not made, by reason, per UTC day (last 14 days)."""
    day = now.date().isoformat()
    book = ws.setdefault("avoided", {})
    today = book.setdefault(day, {})
    for why, n in avoided.items():
        today[why] = today.get(why, 0) + n
    ws["avoided"] = {d: v for d, v in sorted(book.items())[-14:]}


def _note_feed(ws, reads, now):
    """Which feed the check used, since when, and when it was last live (chart_watch.json; the health check reads it)."""
    feed = next(((r.get("freshness") or {}).get("feed") for r in reads.values()), None)
    if not feed:
        return
    was, stamp = ws.get("feed") or {}, now.isoformat(timespec="seconds")
    ws["feed"] = {"configured": feed.get("configured"), "mode": feed["mode"], "why": feed.get("why"),
                  "since": was.get("since") if was.get("mode") == feed["mode"] else stamp, "checked": stamp,
                  "last_live": stamp if feed["mode"] == "live" else was.get("last_live")}


def watch(ask, snapshot_fn, day_entry, now=None, fetch=None, deadline=None):
    """
    Every monitor run: fetch gold's candles once, find events, keep the market's objective state current,
    and read the chart with Gemini when the evidence justifies it (see plan). Records what it has seen,
    what it did not ask for and why, and Gemini outages (developments are kept, never a made-up view).
    Never raises.
    """
    import time
    now = now or datetime.now(timezone.utc)
    left = lambda: deadline - time.monotonic() if deadline is not None else 9999
    try:
        if left() < 30:
            log.info("technical check skipped: no time left in this run")
            return False
        ws = load_watch()
        stored = load()
        reads, states, events, newest = {}, {}, [], None
        checked = datetime.fromisoformat(ws["checked"]) if ws.get("checked") else None
        cache = {}
        for asset, symbol in SYMBOLS.items():
            try:
                r = read_asset(symbol, fetch, now, cache)
            except Exception as error:
                log.info("technical check %s skipped: %s", symbol, str(error)[:80])
                continue
            reads[asset] = r
            if not r["stale"]:
                states[asset] = load_state(asset)
                found = [dict(e, market=LABEL[asset]) for e in detect(r, states[asset], checked, now)]
                try:                               # B50: what settles the view in force (planner, not detection)
                    known = {e["key"] for e in found}
                    found = mark_decisive(found, states[asset], r) + [
                        e for e in decisive_events(states[asset], r, now, LABEL[asset]) if e["key"] not in known]
                except Exception as error:
                    log.warning("decisive check skipped: %s", str(error)[:120])
                events += found
                newest = max(newest, r["t"]) if newest else r["t"]
        if not states or newest is None:
            return False                                   # market shut or no data
        ws["last_check"] = now.isoformat(timespec="seconds")
        _note_feed(ws, reads, now)
        builds = ws.setdefault("builds", {})
        if TECH_BUILD not in builds:                       # B50: for comparing before and after
            builds[TECH_BUILD] = {"first_check": now.isoformat(timespec="seconds"),
                                  "commit": os.environ.get("GITHUB_SHA") or None}
        new_candles = checked is None or newest > checked
        if not new_candles and not ws.get("carry") and not any(e["tier"] == "provisional" for e in events):
            _count_avoided(ws, now, {"no new candle since the last check": 1})
            _save_watch(ws)
            return False
        main = next(iter(states))
        view = (((stored or {}).get("calls") or {}).get(main) or {}).get("bias")
        try:
            budget = gemini_usage.budget(now)["state"]
        except Exception:
            budget = "ok"
        tried = max([t for t in ((stored or {}).get("built"), ws.get("attempted")) if t], default=None)
        tier, chosen, avoided, events = plan(events, ws, {"built": tried} if tried else None, now, new_candles, reads[main], budget, view)
        for asset, state in states.items():               # objective facts stay current, read or not
            save_state(asset, reads[asset], None, state, now, "check", None, read=False,
                       notes=[e for e in events if e.get("market") == LABEL[asset]])
            review_reads(load_state(asset), now)
        guard = None
        if tier and _calls_today(now) >= READS_FUSE:
            avoided["safety fuse: daily read limit reached"] = 1
            log.warning("technical view: %s wanted but the safety fuse of %d reads today is reached", tier, READS_FUSE)
            guard = ("safety fuse: daily read limit reached",
                     datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
        elif tier and ws.get("quota_until") and now < datetime.fromisoformat(ws["quota_until"]):
            avoided["Gemini paused after a quota error"] = 1
            guard = ("Gemini paused after a quota error", datetime.fromisoformat(ws["quota_until"]))
        elif tier and left() < TRIGGERS["time_needed"]:
            avoided["not enough time left in this run (kept for the next)"] = 1
            guard = ("not enough time left in this run: the next check", None)
        if guard:
            for e in chosen:                     # kept (carried) with the reason and, where known, the time
                _hold(e, guard[0], guard[1])
            tier = None
        bypass = ws.pop("bypass_pending", False) and bool(tier)
        if tier:                                 # its events were chosen: earlier hold reasons no longer apply
            for e in chosen:
                e.pop("why", None), e.pop("eligible_at", None)
        after_check(ws, events, newest, now)     # B50: after the guards, so held events keep their reasons
        _count_avoided(ws, now, avoided)
        seen = set(ws.get("seen") or [])
        ws["open"] = [{"what": e["what"], "tier": e["tier"], "first_seen": e["first_seen"],
                       **{k: e[k] for k in ("decisive", "why", "eligible_at") if e.get(k)}}
                      for e in events if e["key"] not in seen and e["tier"] != "provisional"][:MAX_EVENTS_SHOWN]
        for e in [e for e in events if e["key"] not in seen and e.get("why")][:6]:
            log.info("technical: held %s (%s%s) - %s; eligible %s", e["what"][:90], e["tier"],
                     ", decisive: " + e["decisive"] if e.get("decisive") else "", e["why"],
                     _clock(datetime.fromisoformat(e["eligible_at"])) if e.get("eligible_at") else "on a condition")
        if not tier:
            if not any(e["key"] not in seen for e in events):
                log.info("technical: no read - %s", ", ".join(avoided) or "nothing new")
            _save_watch(ws)
            return False
        log.info("technical: reading now - %s%s", tier, " (decisive bypass)" if bypass else "")
        rebuild = tier == "heartbeat" or ws.get("reads_since_rebuild", 0) + 1 >= TRIGGERS["rebuild_every"]
        trigger = "; ".join(f"{e['market']} {e['what']}" for e in chosen[:3]) or {
            "material change": "chart changed since the last read: " + ", ".join(ws.get("material") or []),
            "heartbeat": f"heartbeat: full reassessment ({int(TRIGGERS['heartbeat'].total_seconds() // 60)} min since a read)",
        }.get(tier, "first technical read")
        try:
            snapshot = snapshot_fn(now)
        except Exception:
            snapshot = {}
        ref = {a: snapshot[a]["now"] for a in SYMBOLS if isinstance(snapshot.get(a), dict)
               and isinstance(snapshot[a].get("now"), (int, float))}
        ws["attempted"] = now.isoformat(timespec="seconds")   # a failed or unusable read waits its gap too: no retry every check
        if bypass:                               # B50.1: counted when attempted - failures spend calls too
            stamp = now.isoformat(timespec="seconds")
            ws["bypasses"] = (ws.get("bypasses") or []) + [stamp]
            ws["bypass_levels"] = (ws.get("bypass_levels") or []) + [
                {"level": e["level"], "side": e.get("side"), "t": stamp, "why": e["decisive"]}
                for e in chosen if e.get("decisive") and e.get("level") is not None][-20:]
        try:
            done = _run(ask, ref, trigger[:300], (day_entry or {}).get("id"), now, fetch, reads, chosen, tier, rebuild)
        except Exception as error:
            message = str(error)
            ws["ai_down"] = {"since": (ws.get("ai_down") or {}).get("since") or now.isoformat(timespec="seconds"),
                             "error": message[:160]}
            if "quota" in message.lower():
                ws["quota_until"] = (now + TRIGGERS["quota_backoff"]).isoformat(timespec="seconds")
                log.warning("technical view: Gemini quota used up; pausing until %s", ws["quota_until"])
            else:
                log.warning("technical view failed (developments kept for the next read): %s", message[:200])
            _save_watch(ws)
            return False
        if done:
            ws = after_read(dict(ws, api=load_watch().get("api")), events, chosen, now, reads[main])   # _run updated api on disk
            ws["open"] = []
            if rebuild:
                ws["reads_since_rebuild"] = 0
        _save_watch(ws)
        return done
    except Exception as error:
        log.warning("technical watch failed: %s", str(error)[:200])
        return False
