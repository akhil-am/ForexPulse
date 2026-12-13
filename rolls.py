"""
Futures contract rolls: telling a contract switch apart from a real market move.

Gold, Nasdaq and oil are measured through Yahoo's front-month futures (GC=F, NQ=F, CL=F). Every so
often that symbol stops meaning one contract and starts meaning the next, and the next one trades at
a different price - Nasdaq's March contract sits about 1% above December. To anything reading the
price, that switch looks like a 1% move that never happened: a false price-shock alert, a wrong
"24h change", and a graded call measured against a jump in the data rather than the market.

So, per symbol:
  1. The exchange calendar says when a switch can happen. Outside that window nothing is changed.
  2. Inside it, the switch shows as an unusual jump across the daily trading break - Yahoo changes
     contract between sessions, not in the middle of one.
  3. A move measured across that jump is divided by it, which leaves only what the market did.

The dollar index and the 10Y yield are cash indices and never roll.
"""
from datetime import date, datetime, timedelta, timezone

# symbol -> (schedule, smallest jump taken for a roll, in %)
# The floors sit well under the usual gap between contracts (Nasdaq about 1%, gold about 0.6%,
# oil 0.2-1%) and well above an ordinary minute's move, so a quiet market never looks like a roll.
ROLLING = {
    "NQ=F": ("quarterly", 0.35),
    "ES=F": ("quarterly", 0.35),
    "YM=F": ("quarterly", 0.35),
    "GC=F": ("gold", 0.25),
    "CL=F": ("crude", 0.2),
}
BREAK = timedelta(minutes=20)     # a gap this long between bars is the daily trading break
NOISE = 6                         # a roll jump must also be this many times the typical one-minute move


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
    day = (date(year + month // 12, month % 12 + 1, 1)) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _crude_last_trade(year, month):
    """WTI stops trading 3 business days before the 25th of the month before delivery (4 if the 25th is a weekend)."""
    the_25th = date(year, month, 25)
    return _business_days_before(the_25th, 3 if the_25th.weekday() < 5 else 4)


def windows(symbol, around):
    """The date ranges, near `around`, in which this symbol's contract can switch."""
    kind = ROLLING.get(symbol, (None,))[0]
    out = []
    for shift in (-1, 0, 1):
        month0 = around.month + shift
        year, month = around.year + (month0 - 1) // 12, (month0 - 1) % 12 + 1
        if kind == "quarterly" and month in (3, 6, 9, 12):
            expiry = _third_friday(year, month)                    # the roll starts about 8 days before expiry
            out.append((expiry - timedelta(days=10), expiry + timedelta(days=3)))
        elif kind == "crude":
            last = _crude_last_trade(year, month)
            out.append((last - timedelta(days=4), last + timedelta(days=3)))
        elif kind == "gold" and month in (1, 3, 5, 7, 9, 11):       # before Feb, Apr, Jun, Aug, Oct, Dec delivery
            notice = _last_business_day(year, month)
            out.append((notice - timedelta(days=9), notice + timedelta(days=3)))
    return out


def in_window(symbol, when):
    day = when.date() if isinstance(when, datetime) else when
    return any(start <= day <= end for start, end in windows(symbol, day))


def _utc(ts):
    ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def jumps(symbol, close):
    """
    Contract switches found in a price series: [(time of the first bar on the new contract, ratio)].

    `close` is a pandas Series of prices with a time index, as yfinance returns it. The ratio is
    new price / old price across the switch, so dividing a later price by it puts it back on the
    old contract's scale. Only gaps across the daily break, inside a roll window, that are both
    bigger than the floor and far bigger than an ordinary minute's move, count.
    """
    if symbol not in ROLLING or close is None or len(close) < 30:
        return []
    floor = ROLLING[symbol][1] / 100
    values, times = [float(v) for v in close.values], [_utc(t) for t in close.index]
    steps = [abs(values[i] / values[i - 1] - 1) for i in range(1, len(values)) if values[i - 1]]
    typical = sorted(steps)[len(steps) // 2] if steps else 0
    found = []
    for i in range(1, len(values)):
        if times[i] - times[i - 1] < BREAK or not values[i - 1]:
            continue
        ratio = values[i] / values[i - 1]
        if abs(ratio - 1) >= max(floor, NOISE * typical) and in_window(symbol, times[i]):
            found.append((times[i], ratio))
    # one switch per window: if two breaks qualify, the bigger gap is the contract change
    best = {}
    for when, ratio in found:
        key = next((w for w in windows(symbol, when.date()) if w[0] <= when.date() <= w[1]), None)
        if key not in best or abs(ratio - 1) > abs(best[key][1] - 1):
            best[key] = (when, ratio)
    return sorted(best.values())


def factor(symbol, close, start, end, found=None):
    """
    What to divide the later price by, for a move from `start` to `end` measured on this series:
    the product of every switch in between, or 1.0 when there was none. Pass `found` (from jumps)
    when measuring many moves on one series, so it is searched once.
    """
    start, end = _utc(start), _utc(end)
    out = 1.0
    for when, ratio in (jumps(symbol, close) if found is None else found):
        if start < when <= end:
            out *= ratio
    return out


def spans_break(close, start, end):
    """True if the series has a daily trading break between start and end."""
    times = [_utc(t) for t in close.index if _utc(start) <= _utc(t) <= _utc(end)]
    before = [_utc(t) for t in close.index if _utc(t) < _utc(start)]
    if before:
        times = [before[-1]] + times
    return any(b - a >= BREAK for a, b in zip(times, times[1:]))
