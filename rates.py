"""
The rates reaction around every alert - recorded, but not shown to the AI yet.

What moves gold, Nasdaq and the dollar after a release is less the number than what it does to the
expected path of Fed rates. This records, for every alert:
  - the Fed path the market expects: the rate implied by each of the next six months' Fed funds
    futures (100 minus the price), just before the event and 15 minutes and 1 hour after it;
  - the 2-year Treasury note future, the fastest read of a hawkish or dovish surprise;
  - Brent and WTI, and the gap between them, which says whether an oil move is a global supply
    scare or a US story.

It is a trial run. The analysis prompts do not see any of it, so the memory changes of 13 Dec can be
judged on their own; the review in January checks whether these numbers would have pointed the
right way on the calls the bot missed, and only then do they go into the analysis.

Nothing is assumed about Yahoo's symbols: every code is tried, what could not be read is stored as
missing, and the health check reports which codes work.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botlog import get_logger

log = get_logger("rates")

STORE = Path("rates_shadow.json")
MONTH_CODE = "FGHJKMNQUVXZ"
PATH_MONTHS = 6                  # the next six months of expected Fed funds
FED_FUNDS_FRONT = "ZQ=F"
TWO_YEAR = "ZT=F"                # 2-year Treasury note future: its price falls when 2-year yields rise
BRENT, WTI = "BZ=F", "CL=F"
WINDOWS = {"15m": 15, "1h": 60}
TOLERANCE = {"fed": timedelta(minutes=90), "other": timedelta(minutes=20)}   # Fed funds futures trade thinly
GIVE_UP = timedelta(days=6)      # Yahoo keeps one-minute prices for about a week
KEEP = timedelta(days=150)


def _month_label(year, month):
    return f"{datetime(year, month, 1):%b%y}"


def fed_path_codes(when):
    """The next PATH_MONTHS Fed funds futures after `when`'s month: [(label like 'Jan27', Yahoo code)]."""
    out = []
    for ahead in range(1, PATH_MONTHS + 1):
        total = when.year * 12 + when.month - 1 + ahead
        year, month = total // 12, total % 12 + 1
        out.append((_month_label(year, month), f"ZQ{MONTH_CODE[month - 1]}{year % 100:02d}.CBT"))
    return out


def _utc(ts):
    ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


class Prices:
    """One-minute prices per symbol, fetched once per run; a symbol Yahoo does not serve stays empty."""

    def __init__(self, fetch=None):
        self.fetch = fetch or (lambda s: __import__("yfinance").Ticker(s).history(period="7d", interval="1m")["Close"].dropna())
        self.cache = {}

    def series(self, symbol):
        if symbol not in self.cache:
            try:
                s = self.fetch(symbol)
                self.cache[symbol] = s if s is not None and len(s) else None
            except Exception as error:
                log.info("no prices for %s: %s", symbol, str(error)[:80])
                self.cache[symbol] = None
        return self.cache[symbol]

    def at(self, symbol, when, tolerance):
        """The last price at or before `when`, if the symbol traded within `tolerance` before it."""
        s = self.series(symbol)
        if s is None:
            return None
        before = s[s.index <= when]
        if before.empty or when - _utc(before.index[-1]) > tolerance:
            return None
        return float(before.iloc[-1])


def _start(record):
    """When the market started reacting: the scheduled release time, or the alert time for news."""
    group = record.get("group") or ""
    if record.get("kind") == "scheduled" and group.startswith("G|"):
        try:
            return datetime.fromisoformat(group[2:])
        except ValueError:
            pass
    return datetime.fromisoformat(record["t"])


def _pct(a, b):
    return round((b / a - 1) * 100, 3) if a and b else None


def measure(record, prices):
    """The rates reaction around one alert, or None when no symbol had a price before it."""
    start = _start(record)
    before = start - timedelta(minutes=1)
    path = fed_path_codes(start)
    entry = {"t": start.isoformat(), "kind": record.get("kind"), "title": (record.get("title") or "")[:80],
             "fed_path_before": {}, "fed_path_change_bp": {w: {} for w in WINDOWS},
             "fed_front_change_bp": {}, "two_year_pct": {}, "brent_pct": {}, "wti_pct": {}, "brent_wti_gap": {}}

    for label, code in path + [("front", FED_FUNDS_FRONT)]:
        p0 = prices.at(code, before, TOLERANCE["fed"])
        if p0 is None:
            continue
        if label != "front":
            entry["fed_path_before"][label] = round(100 - p0, 3)
        for window, minutes in WINDOWS.items():
            p1 = prices.at(code, start + timedelta(minutes=minutes), TOLERANCE["fed"])
            if p1 is None:
                continue
            change = round((p0 - p1) * 100, 1)          # the implied rate is 100 - price, in basis points
            if label == "front":
                entry["fed_front_change_bp"][window] = change
            else:
                entry["fed_path_change_bp"][window][label] = change

    for key, symbol in (("two_year_pct", TWO_YEAR), ("brent_pct", BRENT), ("wti_pct", WTI)):
        p0 = prices.at(symbol, before, TOLERANCE["other"])
        for window, minutes in WINDOWS.items():
            p1 = prices.at(symbol, start + timedelta(minutes=minutes), TOLERANCE["other"])
            if _pct(p0, p1) is not None:
                entry[key][window] = _pct(p0, p1)

    for when, label in [(before, "before")] + [(start + timedelta(minutes=m), w) for w, m in WINDOWS.items()]:
        brent, wti = prices.at(BRENT, when, TOLERANCE["other"]), prices.at(WTI, when, TOLERANCE["other"])
        if brent and wti:
            entry["brent_wti_gap"][label] = round(brent - wti, 2)

    measured = entry["fed_path_before"] or entry["fed_front_change_bp"] or entry["two_year_pct"] or entry["brent_pct"]
    return entry if measured else None


def record_all(records, now=None, fetch=None):
    """
    Measure every live alert from the last week that is at least an hour old and not measured yet.
    Returns True if the store changed. Never raises: this is a trial, it must not stop an alert.
    """
    now = now or datetime.now(timezone.utc)
    try:
        store = json.loads(STORE.read_text())
        store = store if isinstance(store, dict) else {}
    except Exception:
        store = {}
    prices, changed = Prices(fetch), False
    for record in records:
        if record.get("backfill") or record["id"] in store:
            continue
        start = _start(record)
        if now < start + timedelta(minutes=max(WINDOWS.values()) + 5) or now - start > timedelta(days=8):
            continue
        try:
            entry = measure(record, prices)
        except Exception as error:
            log.info("rates reaction for %s failed: %s", record["title"][:40], str(error)[:100])
            continue
        if entry:
            store[record["id"]] = entry
            changed = True
            log.info("rates reaction recorded for %s: Fed path %s, 2Y %s, Brent %s", record["title"][:40],
                     entry["fed_path_change_bp"]["1h"] or entry["fed_front_change_bp"] or "n/a",
                     entry["two_year_pct"] or "n/a", entry["brent_pct"] or "n/a")
        elif now - start > GIVE_UP:
            store[record["id"]] = {"t": start.isoformat(), "na": True}   # no prices left to find: stop retrying
            changed = True
    if changed:
        cutoff = (now - KEEP).isoformat()
        store = {k: v for k, v in store.items() if v.get("t", "") >= cutoff}
        STORE.write_text(json.dumps(store, indent=1))
    return changed


def probe(today, fetch=None):
    """Ask Yahoo for every symbol this records: {code: True if it returned prices}. For the health check."""
    fetch = fetch or (lambda s: __import__("yfinance").Ticker(s).history(period="5d", interval="1h")["Close"].dropna())
    codes = [code for _, code in fed_path_codes(today)] + [FED_FUNDS_FRONT, TWO_YEAR, BRENT, WTI]
    result = {}
    for code in codes:
        try:
            result[code] = len(fetch(code)) > 0
        except Exception:
            result[code] = False
    return result


if __name__ == "__main__":
    for code, ok in probe(datetime.now(timezone.utc)).items():
        print(f"{code}: {'prices available' if ok else 'NO PRICES'}")
