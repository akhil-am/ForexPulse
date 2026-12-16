"""
Futures contract rolls: telling a contract switch apart from a real market move.

Gold, Nasdaq and oil are measured through Yahoo's front-month futures (GC=F, NQ=F, CL=F). Every so
often that symbol stops meaning one contract and starts meaning the next, and the next one trades at
a different price - Nasdaq's March contract sits about 1% above December. To anything reading the
price, that switch looks like a 1% move that never happened: a false price-shock alert, a wrong
"24h change", and a graded call measured against a jump in the data rather than the market.

Nothing here guesses when the switch happens. Inside a roll window the two real contracts are
fetched too - for Nasdaq in December, NQZ26 (expiring) and NQH27 (next) - and the front-month price
is compared with both, minute by minute. It always equals one of them, so:
  - the switch is the first minute the front month matches the new contract;
  - its size is the real gap between the two contracts at that minute.
A move measured across the switch is divided by that gap, which leaves only what the market did.

Only if the contract prices cannot be fetched does it fall back to estimating the switch from a
price gap across the daily break, and every run says in the log which of the two it used, so the
result can be checked against the real data.

The exchange calendar decides the windows; outside them nothing is changed. The dollar index and
the 10Y yield are cash indices and never roll.
"""
from datetime import date, datetime, timedelta, timezone

import assets
from botlog import get_logger

log = get_logger("rolls")

# symbol -> (schedule, Yahoo contract prefix, exchange suffix, smallest gap taken for a roll by the
# fallback, in %). The fallback floors sit well under the usual gap between contracts (Nasdaq about
# 1%, gold about 0.6%, oil 0.2-1%) and well above an ordinary minute's move.
ROLLING = {
    "NQ=F": ("quarterly", "NQ", "CME", 0.35),
    "ES=F": ("quarterly", "ES", "CME", 0.35),
    "YM=F": ("quarterly", "YM", "CBT", 0.35),
    "GC=F": ("gold", "GC", "CMX", 0.25),
    "CL=F": ("crude", "CL", "NYM", 0.2),
}
MONTH_CODE = "FGHJKMNQUVXZ"       # January .. December, as futures symbols write them
BREAK = timedelta(minutes=20)     # a gap this long between bars is the daily trading break
NOISE = 6                         # a fallback gap must also be this many times the typical one-minute move
SAME = 0.25                       # the front month "matches" a contract when it is this much closer to it than to the other


# ---------------------------------------------------------------- the calendar
def _third_friday(year, month):
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def _business_days_before(day, n):
    while n:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            n -= 1
    return day


def _last_business_day(year, month):
    day = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _crude_last_trade(year, month):
    """WTI stops trading 3 business days before the 25th of the month before delivery (4 if the 25th is a weekend)."""
    the_25th = date(year, month, 25)
    return _business_days_before(the_25th, 3 if the_25th.weekday() < 5 else 4)


def _add_months(year, month, n):
    total = year * 12 + month - 1 + n
    return total // 12, total % 12 + 1


def _code(symbol, year, month):
    _, prefix, exchange, _ = ROLLING[symbol]
    return f"{prefix}{MONTH_CODE[month - 1]}{year % 100:02d}.{exchange}"


def windows(symbol, around):
    """
    The roll windows near `around`: [(first day, last day, expiring contract, next contract)].

    Nasdaq: quarterly, expiring on the third Friday of Mar/Jun/Sep/Dec, rolled from about 8 days before.
    Oil: monthly, the contract stops trading 3 business days before the 25th of the previous month.
    Gold: Feb/Apr/Jun/Aug/Oct/Dec, the switch comes before first notice, the last business day of
    the previous month.
    """
    if symbol not in ROLLING:
        return []
    kind = ROLLING[symbol][0]
    out = []
    for shift in (-1, 0, 1):
        year, month = _add_months(around.year, around.month, shift)
        if kind == "quarterly" and month in (3, 6, 9, 12):
            expiry = _third_friday(year, month)
            out.append((expiry - timedelta(days=10), expiry + timedelta(days=3),
                        _code(symbol, year, month), _code(symbol, *_add_months(year, month, 3))))
        elif kind == "crude":
            last = _crude_last_trade(year, month)
            out.append((last - timedelta(days=4), last + timedelta(days=3),
                        _code(symbol, *_add_months(year, month, 1)), _code(symbol, *_add_months(year, month, 2))))
        elif kind == "gold" and month in (1, 3, 5, 7, 9, 11):
            notice = _last_business_day(year, month)
            out.append((notice - timedelta(days=9), notice + timedelta(days=3),
                        _code(symbol, *_add_months(year, month, 1)), _code(symbol, *_add_months(year, month, 3))))
    return out


def in_window(symbol, when):
    day = when.date() if isinstance(when, datetime) else when
    return any(start <= day <= end for start, end, _, _ in windows(symbol, day))


# ---------------------------------------------------------------- finding the switch
def _utc(ts):
    ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


_CONTRACTS = {}


def _contract(code, fetch):
    """One contract's prices, fetched once per run."""
    if code not in _CONTRACTS:
        try:
            series = fetch(code)
            _CONTRACTS[code] = series if series is not None and len(series) else None
        except Exception as error:
            log.info("could not fetch %s: %s", code, str(error)[:80])
            _CONTRACTS[code] = None
    return _CONTRACTS[code]


def _yahoo(code):
    import yfinance as yf
    return yf.Ticker(code).history(period="7d", interval="1m")["Close"].dropna()


def _as_utc(series):
    index = series.index
    index = index.tz_convert("UTC") if index.tz is not None else index.tz_localize("UTC")
    return series.set_axis(index).sort_index()


def _from_contracts(close, old, new, start, end):
    """
    The switch read off the real contracts: (first minute on the new contract, new / old), or None
    if the front month never moved from the old one to the new one in this stretch.

    The three series are lined up minute by minute in one pass; a contract's price only counts if
    it traded in the 30 minutes before.
    """
    import pandas as pd
    front = _as_utc(close).rename("front").to_frame()
    front = front[(front.index.date >= start) & (front.index.date <= end)]
    if front.empty:
        return None
    lined = front
    for name, series in (("old", old), ("new", new)):
        other = _as_utc(series).rename(name).to_frame()
        lined = pd.merge_asof(lined, other, left_index=True, right_index=True,
                              direction="backward", tolerance=pd.Timedelta(minutes=30))
    on_new, last_old = None, None
    for when, row in lined.iterrows():
        a, b, value = row["old"], row["new"], row["front"]
        if pd.isna(a) or pd.isna(b) or not a or abs(b / a - 1) < 1e-4:
            continue                       # one side not trading, or the two are too close to tell apart
        gap_old, gap_new = abs(value - a), abs(value - b)
        if gap_new < gap_old * SAME:
            on_new = on_new or (when.to_pydatetime(), float(b / a))
        elif gap_old < gap_new * SAME:
            last_old, on_new = when.to_pydatetime(), None   # back on the old contract: an earlier match was noise
    return on_new if on_new and (last_old is None or on_new[0] > last_old) else None


def _from_gap(symbol, close, start, end):
    """Fallback: the biggest unusual gap across the daily break inside the window."""
    floor = ROLLING[symbol][3] / 100
    values, times = [float(v) for v in close.values], [_utc(t) for t in close.index]
    steps = [abs(values[i] / values[i - 1] - 1) for i in range(1, len(values)) if values[i - 1]]
    typical = sorted(steps)[len(steps) // 2] if steps else 0
    best = None
    for i in range(1, len(values)):
        if not (start <= times[i].date() <= end) or times[i] - times[i - 1] < BREAK or not values[i - 1]:
            continue
        ratio = values[i] / values[i - 1]
        if abs(ratio - 1) >= max(floor, NOISE * typical) and (best is None or abs(ratio - 1) > abs(best[1] - 1)):
            best = (times[i], ratio)
    return best


def jumps(symbol, close, fetch=None):
    """
    Contract switches in a price series: [(first minute on the new contract, new / old)].

    `close` is a pandas Series with a time index, as yfinance returns it. Dividing a later price by
    the ratio puts it back on the old contract's scale. `fetch` gets one contract's prices by its
    Yahoo code (Yahoo itself when not given).
    """
    if symbol not in ROLLING or close is None or len(close) < 30:
        return []
    fetch = fetch or _yahoo
    first, last = _utc(close.index[0]).date(), _utc(close.index[-1]).date()
    seen, found = set(), []
    for day in (first, last):
        for start, end, old_code, new_code in windows(symbol, day):
            if (start, end) in seen or end < first or start > last:
                continue
            seen.add((start, end))
            old, new = _contract(old_code, fetch), _contract(new_code, fetch)
            if old is not None and new is not None:
                switch = _from_contracts(close, old, new, start, end)
                if switch:
                    log.info("roll check %s: switched from %s to %s at %s UTC, gap %+.2f%% (read from the contracts' prices)",
                             symbol, old_code, new_code, switch[0].strftime("%d %b %H:%M"), (switch[1] - 1) * 100)
                    found.append(switch)
                else:
                    log.info("roll check %s: still on %s, no switch to %s yet in this data (read from the contracts' prices)",
                             symbol, old_code, new_code)
                continue
            switch = _from_gap(symbol, close, start, end)
            log.info("roll check %s: contract prices for %s / %s unavailable, %s (estimated from the price gap)",
                     symbol, old_code, new_code,
                     f"switch at {switch[0]:%d %b %H:%M} UTC, gap {(switch[1] - 1) * 100:+.2f}%" if switch else "no switch found")
            if switch:
                found.append(switch)
    return sorted(found)


def factor(symbol, close, start, end, found=None):
    """
    What to divide the later price by, for a move from `start` to `end`: the product of every
    switch in between, or 1.0 when there was none. Pass `found` (from jumps) when measuring many
    moves on one series, so it is searched once.
    """
    start, end = _utc(start), _utc(end)
    out = 1.0
    for when, ratio in (jumps(symbol, close) if found is None else found):
        if start < when <= end:
            out *= ratio
    return out


# ---------------------------------------------------------------- checking the contract codes
WATCHED = tuple(s for s in ("NQ=F", "GC=F", "CL=F") if assets.on(s))    # NQ=F only while Nasdaq is followed


def next_contracts(today):
    """For each watched future, the two contracts of the current or next roll window: {symbol: (old, new, window)}."""
    out = {}
    for symbol in WATCHED:
        ahead = [w for d in (today, today + timedelta(days=45), today + timedelta(days=95)) for w in windows(symbol, d)]
        ahead = sorted({w for w in ahead if w[1] >= today})
        if ahead:
            start, end, old, new = ahead[0]
            out[symbol] = (old, new, (start, end))
    return out


def probe(today, fetch=None):
    """
    Ask Yahoo for each contract the next roll will need: {code: True if it returned prices}.

    The switch is read from these contracts' prices, so this is the proof that they can be read -
    checked ahead of the window rather than discovered on the day.
    """
    fetch = fetch or (lambda code: __import__("yfinance").Ticker(code).history(period="5d", interval="1h")["Close"].dropna())
    result = {}
    for old, new, _ in next_contracts(today).values():
        for code in (old, new):
            try:
                result[code] = len(fetch(code)) > 0
            except Exception:
                result[code] = False
    return result


if __name__ == "__main__":
    today = datetime.now(timezone.utc).date()
    for symbol, (old, new, (start, end)) in next_contracts(today).items():
        print(f"{symbol}: next roll window {start} to {end}, {old} -> {new}")
    for code, ok in probe(today).items():
        print(f"  {code}: {'prices available' if ok else 'NO PRICES - the roll guard would fall back to the price gap'}")
