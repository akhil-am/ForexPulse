"""
OFFLINE tests for the technical view's data feed (22 Dec 2026): the live bridge spliced over Yahoo, its limits, its
fallbacks, and what each read says about its source. No network. All candles here are synthetic.
Run from the repo root:  python -m unittest tests.test_bridge_offline -v

The incident: the bridge began refusing limit=1500 (HTTP 422, cap 500). The view fell back to Yahoo without saying so,
and judged Yahoo's newest candle as closed while Yahoo was still about 10 minutes short of its end.
"""
import json
import os
import random
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "t")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
os.environ.setdefault("GEMINI_API_KEY", "g")
try:
    import yfinance  # noqa: F401
except ImportError:
    sys.modules["yfinance"] = types.SimpleNamespace(Ticker=None, download=None)

import pandas as pd  # noqa: E402

import chart_read as cr  # noqa: E402
import healthcheck  # noqa: E402
import market_bridge as mb  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 14, 18, 20, tzinfo=UTC)      # a Wednesday, 3m20s after the 14:00 candle closed
CAP = 500


def tape():
    """One synthetic market, minute by minute, 30 days to NOW: {start: (o, h, l, c, v)}."""
    rng, price, out = random.Random(7), 3700.0, {}
    t = NOW.replace(second=0) - timedelta(days=30)
    while t <= NOW:
        o = price
        c = round(o + rng.gauss(0, 0.6), 1)
        out[t] = (o, round(max(o, c) + 0.2, 1), round(min(o, c) - 0.2, 1), c, 50 + rng.randrange(50))
        price, t = c, t + timedelta(minutes=1)
    return out


TAPE = tape()


def frame(interval, upto, days=30):
    """The tape as candles of `interval`, using only the minutes before `upto`."""
    rows = {t: v for t, v in TAPE.items() if NOW - timedelta(days=days) <= t < upto}
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["Open", "High", "Low", "Close", "Volume"])
    df.index = pd.DatetimeIndex(df.index)
    return df.resample(mb.RULE[interval]).agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})


def yahoo(symbol, interval, period):
    """Yahoo as it is: 10 minutes late, the newest candle unfinished."""
    df = frame(interval, (NOW - timedelta(minutes=10)).replace(second=0), 5 if period == "5d" else 30)
    df.attrs["as_of"] = NOW - cr.YAHOO_SETTLES
    df.attrs["source"] = {"feed": "yahoo", "live": False, "configured": "yahoo", "why": None}
    return df


class Reply:
    def __init__(self, code, body=None, feed="ok"):
        self.status_code, self.body = code, body
        self.headers = {"X-Feed-Status": feed} if feed else {}

    def json(self):
        return self.body


class Bridge:
    """The bridge as seen in production: at most `cap` closed bars, HTTP 422 above that."""
    def __init__(self, cap=CAP, feed="ok", drop=(), edit=None, code=None, root="GC"):
        self.cap, self.feed, self.drop, self.edit, self.code, self.root, self.asked = cap, feed, drop, edit, code, root, []

    def bar(self, t, closed):
        o, h, l, c, v = TAPE[t]
        return {"instrument": self.root, "timeframe": mb.TIMEFRAME, "contract": "GC 02-27", "is_closed": closed,
                "timestamp": int((t + timedelta(minutes=1)).timestamp() * 1000),
                "open": o, "high": h, "low": l, "close": c, "volume": v}

    def get(self, url, params=None, timeout=None, headers=None):
        assert "secret" not in url
        if url.endswith("/snapshot"):
            return Reply(200, [self.bar(NOW.replace(second=0), False)], self.feed)
        self.asked.append(params["limit"])
        if self.code:
            return Reply(self.code)
        if params["limit"] > self.cap:
            return Reply(422, {"detail": "limit"})
        end = NOW.replace(second=0)
        bars = [self.bar(end - timedelta(minutes=i), True) for i in range(params["limit"], 0, -1)]
        bars = [b for b in bars if datetime.fromtimestamp(b["timestamp"] / 1000, UTC) - timedelta(minutes=1) not in self.drop]
        return Reply(200, self.edit(bars) if self.edit else bars, self.feed)


class Case(unittest.TestCase):
    def setUp(self):
        mb.reset()

    def use(self, bridge, now=NOW, key="secret"):
        for patch in (mock.patch.object(mb.requests, "get", bridge.get), mock.patch.object(mb, "_now", lambda: now),
                      mock.patch.dict(os.environ, {"BRIDGE_READ_KEY": key})):
            patch.start()
            self.addCleanup(patch.stop)
        return bridge

    def fetch(self, interval="15m", base=yahoo):
        return mb.fetch("GC=F", interval, "5d" if interval == "15m" else "1mo", base)

    def read(self, base=yahoo):
        return cr.read_asset("GC=F", lambda s, i, p: mb.fetch(s, i, p, base) if s == "GC=F" else None, NOW)

    def delayed(self, bridge, words, now=NOW, key="secret"):
        mb.reset()
        self.use(bridge, now, key)
        out = self.fetch()
        self.assertFalse(out.attrs["source"]["live"])
        self.assertIn(words, out.attrs["source"]["why"])
        self.assertEqual(out.attrs["as_of"], NOW - cr.YAHOO_SETTLES)
        return out


def same(row, t, minutes):
    """Is this candle exactly the tape's minutes from t?"""
    part = [TAPE[t + timedelta(minutes=i)] for i in range(minutes)]
    return (row["Open"], row["High"], row["Low"], row["Close"]) == (
        part[0][0], max(p[1] for p in part), min(p[2] for p in part), part[-1][3])


class Limits(Case):
    def test_accepted_size_and_step_down(self):
        self.assertTrue(self.use(Bridge()) and self.fetch().attrs["source"]["live"])
        self.assertEqual(max(mb.LIMITS), CAP)
        mb.reset()
        small = self.use(Bridge(cap=330))
        with self.assertLogs("market_bridge", "WARNING"):
            self.assertTrue(self.fetch().attrs["source"]["live"])
        self.assertEqual(small.asked, [500, 330])
        self.delayed(self.use(Bridge(cap=100)), "HTTP 422")

    def test_one_request_serves_both_timeframes(self):
        bridge = self.use(Bridge())
        self.fetch("15m"), self.fetch("1h")
        self.assertEqual(bridge.asked, [500])

    def test_enough_history(self):
        """Depth comes from Yahoo, the newest stretch from the bridge, with no hole and no double at the join."""
        for cap in (500, 330):
            mb.reset()
            self.use(Bridge(cap=cap))
            for interval, count, step in (("15m", 5 * 96, 15), ("1h", 30 * 24, 60)):
                out = self.fetch(interval)
                self.assertGreaterEqual(len(out), count - 1)
                self.assertEqual(set(out.index.to_series().diff().dropna()), {pd.Timedelta(minutes=step)})
                for t in out.index[2:-1]:
                    self.assertTrue(same(out.loc[t], t.to_pydatetime(), step), (interval, t))
            r = self.read()
            self.assertGreaterEqual(len(r["bars_15m"]), 96)
            self.assertTrue(r["s4h"] and r["s1h"] and r["atr1h"] and r["atr15"])


class Fallback(Case):
    def test_every_reason_is_said(self):
        old = NOW + timedelta(minutes=9)
        self.delayed(Bridge(feed="source_down"), "feed status source_down")
        self.delayed(Bridge(feed=None), "feed status not given")
        self.delayed(Bridge(code=503), "HTTP 503")
        self.delayed(Bridge(code=403), "key refused")
        self.delayed(Bridge(code=404), "no GC 1 Minute series")
        self.delayed(Bridge(), "not live", now=old)
        self.delayed(Bridge(), "ahead of the clock", now=NOW - timedelta(minutes=9))
        self.delayed(Bridge(), "no BRIDGE_READ_KEY", key="")
        self.delayed(Bridge(root="NQ"), "no usable bars")
        self.delayed(Bridge(edit=lambda b: [dict(x, **{k: x[k] + 25 for k in ("open", "high", "low", "close")}) for x in b]),
                     "another contract")

    def test_bad_bars_are_not_used(self):
        def edit(bars):
            bars[-40]["high"] = bars[-40]["low"] - 1
            bars[-41]["close"] = None
            bars[-42]["timestamp"] += 7
            return bars
        self.use(Bridge(edit=edit))
        self.assertEqual(self.fetch().attrs["source"]["bars"], 497)

    def test_only_the_newest_contract(self):
        def edit(bars):
            return [dict(b, contract="GC 12-26", close=b["close"]) if i < 100 else b for i, b in enumerate(bars)]
        self.use(Bridge(edit=edit))
        source = self.fetch().attrs["source"]
        self.assertEqual((source["contract"], source["bars"]), ("GC 02-27", 400))


class Missing(Case):
    def test_settled_candle_comes_from_yahoo(self):
        gone = datetime(2026, 12, 16, 12, 7, tzinfo=UTC)
        self.use(Bridge(drop=(gone,)))
        out = self.fetch()
        self.assertEqual(out.attrs["source"]["yahoo_filled"], 1)
        self.assertTrue(same(out.loc[pd.Timestamp("2026-12-16T12:00Z")], datetime(2026, 12, 16, 12, 0, tzinfo=UTC), 15))

    def test_newest_candle_waits(self):
        """Not settled at Yahoo yet: the series ends before it. Nothing is made up and nothing partial is judged."""
        self.use(Bridge(drop=(datetime(2026, 12, 16, 14, 7, tzinfo=UTC),)))
        out = self.fetch()
        self.assertEqual(out.index[-1], pd.Timestamp("2026-12-16T13:45Z"))
        self.assertIn("lacks a minute", out.attrs["source"]["why"])
        self.assertEqual(self.read()["t"], datetime(2026, 12, 16, 13, 45, tzinfo=UTC))

    def test_neither_source_has_it(self):
        gone = datetime(2026, 12, 16, 12, 7, tzinfo=UTC)
        self.use(Bridge(drop=(gone,)))
        out = self.fetch(base=lambda *a: (lambda d: d.drop(pd.Timestamp("2026-12-16T12:00Z")))(yahoo(*a)))
        self.assertEqual(out.attrs["source"]["partial"], 1)


class Truth(Case):
    def test_unfinished_yahoo_candle_is_not_a_close(self):
        """The defect: at 14:18 Yahoo knows trades to 14:08 only, so its 14:00 candle is not final."""
        plain = lambda s, i, p: yahoo(s, i, p) if s == "GC=F" else None
        r = cr.read_asset("GC=F", plain, NOW)
        self.assertEqual(r["t"], datetime(2026, 12, 16, 13, 45, tzinfo=UTC))
        self.assertEqual(r["price"], TAPE[datetime(2026, 12, 16, 13, 59, tzinfo=UTC)][3])
        self.assertEqual(r["freshness"]["feed"]["mode"], "delayed")

    def test_live_read(self):
        self.use(Bridge())
        r = self.read()
        self.assertEqual(r["t"], datetime(2026, 12, 16, 14, 0, tzinfo=UTC))
        self.assertEqual(r["price"], TAPE[datetime(2026, 12, 16, 14, 14, tzinfo=UTC)][3])
        self.assertEqual(r["freshness"]["feed"]["mode"], "live")
        self.assertIn("NinjaTrader bridge GC 02-27 live", cr.feed_text(r["freshness"]["feed"], "GC=F"))
        self.assertIn("live exchange feed", cr.facts("Gold", r))

    def test_fallback_never_reads_as_live(self):
        self.use(Bridge(code=422))
        r = self.read()
        text = cr.feed_text(r["freshness"]["feed"], "GC=F")
        self.assertTrue(text.startswith("Yahoo GC=F 1h/15m, delayed"))
        self.assertIn("live bridge not used: the bridge answered HTTP 422", text)
        self.assertNotIn("NinjaTrader", text)
        self.assertIn("delayed feed", cr.facts("Gold", r))
        self.assertNotIn("live exchange feed", cr.facts("Gold", r))

    def test_frames_without_a_statement_work_as_before(self):
        def bare(symbol, interval, period):
            if symbol != "GC=F":
                return None
            out = frame(interval, NOW.replace(second=0))
            out.attrs = {}
            return out
        r = cr.read_asset("GC=F", bare, NOW)
        self.assertEqual(r["t"], datetime(2026, 12, 16, 14, 0, tzinfo=UTC))
        self.assertNotIn("feed", r["freshness"])

    def test_watch_state_and_health_check(self):
        read = lambda mode, why=None: {"Gold": {"freshness": {"feed": {"mode": mode, "why": why, "configured": "bridge"}}}}
        ws = {}
        cr._note_feed(ws, read("live"), NOW)
        cr._note_feed(ws, read("delayed", "the bridge answered HTTP 422"), NOW + timedelta(hours=1))
        cr._note_feed(ws, read("delayed", "the bridge answered HTTP 422"), NOW + timedelta(hours=2))
        self.assertEqual(ws["feed"]["since"], (NOW + timedelta(hours=1)).isoformat(timespec="seconds"))
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as folder:
            os.chdir(folder)
            try:
                check = lambda: (Path("chart_watch.json").write_text(json.dumps(ws)), healthcheck.check_market_feed())[1]
                self.assertEqual(check().status, healthcheck.OK)
                cr._note_feed(ws, read("delayed", "the bridge answered HTTP 422"), NOW + timedelta(hours=5))
                self.assertEqual(check().status, healthcheck.WARN)
                self.assertIn("HTTP 422", check().detail)
                cr._note_feed(ws, read("live"), NOW + timedelta(hours=6))
                self.assertEqual(check().status, healthcheck.OK)
            finally:
                os.chdir(here)


if __name__ == "__main__":
    unittest.main()
