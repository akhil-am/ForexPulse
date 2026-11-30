"""
OFFLINE tests with canned (mocked) API responses. They prove the code paths: parsing, validation, status logic,
secret redaction, failure honesty and that the AI prompt really contains the new data.
They do NOT prove a real API works; only `python -m providers.check` (real network) can do that.
Run: python -m unittest tests.test_providers_offline
"""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

KEY = "testkey123456"
for k in ("FRED_API_KEY", "TWELVEDATA_API_KEY", "FINNHUB_API_KEY", "FMP_API_KEY", "EIA_API_KEY"):
    os.environ[k] = KEY
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")

from providers import base, hub  # noqa: E402
from providers.base import Provider, ProviderError  # noqa: E402
from providers.yahoo import Yahoo  # noqa: E402

TODAY = date.today()
NOW = int(time.time())
MODE = {"cftc_missing": False, "finnhub_down": False, "fred_bad": False}


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.headers = data, status, {}
        self.text = data if isinstance(data, str) else json.dumps(data)

    def json(self):
        if isinstance(self._d, str):
            raise ValueError
        return self._d


def fred(params):
    sid = params["series_id"]
    base_v = {"DGS2": 4.5, "DGS10": 4.6, "DFII10": 2.0, "T10Y2Y": 0.1, "DFF": 4.33, "DFEDTARU": 4.5, "CPIAUCSL": 320, "CPILFESL": 325,
              "PCEPI": 128, "PCEPILFE": 127, "UNRATE": 4.2, "PAYEMS": 159150, "A191RL1Q225SBEA": 2.8, "ICSA": 220000,
              "STLFSI4": -0.5, "NFCI": -0.45}[sid]
    if MODE["fred_bad"] and sid == "DGS10":
        base_v = 99.0
    growth = sid in ("CPIAUCSL", "CPILFESL", "PCEPI", "PCEPILFE")
    obs = []
    for i in range(15):
        v = base_v / (1.0025 ** i) if growth else (base_v - 150 * i if sid == "PAYEMS" else base_v)
        obs.append({"date": (TODAY - timedelta(days=1 + 30 * i)).isoformat(), "value": str(v)})
    return {"observations": obs}


def cftc(path):
    rows = []
    for i in range(60):
        d = (TODAY - timedelta(days=4 + 7 * i)).isoformat() + "T00:00:00.000"
        r = {"report_date_as_yyyy_mm_dd": d, "open_interest_all": "500000",
             "noncomm_positions_long_all": str(200000 + 500 * i), "noncomm_positions_short_all": "50000",
             "comm_positions_long_all": "100000", "comm_positions_short_all": str(250000 - 300 * i),
             "m_money_positions_long_all": str(150000 + 300 * i), "m_money_positions_short_all": "30000",
             "prod_merc_positions_long": "90000", "prod_merc_positions_short": "200000",
             "lev_money_positions_long": "60000", "lev_money_positions_short": str(90000 - 100 * i),
             "asset_mgr_positions_long": "120000", "asset_mgr_positions_short": "40000"}
        if MODE["cftc_missing"]:
            r.pop("noncomm_positions_long_all")
        rows.append(r)
    return rows


def eia(params):
    sid = dict(params_list(params))["facets[series][]"]
    base_v = {"WCESTUS1": 421000, "W_EPC0_SAX_YCUOK_MBBL": 22000, "WGTSTUS1": 215000, "WDISTUS1": 112000, "WCRFPUS2": 13500, "WPULEUS3": 91.2}[sid]
    return {"response": {"data": [{"period": (TODAY - timedelta(days=5 + 7 * i)).isoformat(), "series": sid, "value": str(base_v - 500 * i if base_v > 1000 else base_v)}
                                  for i in range(6)]}}


def params_list(p):
    return p if isinstance(p, list) else list(p.items())


def fake_get(self, path, params=None, headers=None):
    n = self.name
    if n == "FRED":
        return Resp(fred(params))
    if n == "CFTC COT":
        return Resp(cftc(path))
    if n == "EIA":
        return Resp(eia(params))
    if n == "GDELT":
        if params["mode"] == "artlist":
            now_s = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            return Resp({"articles": [
                {"url": "https://a.com/1", "title": "Fed signals rates to stay higher as inflation persists", "seendate": now_s, "domain": "a.com"},
                {"url": "https://b.com/1", "title": "Fed signals rates to stay higher as inflation persists!", "seendate": now_s, "domain": "b.com"},
                {"url": "https://c.com/1", "title": "Gold climbs as missile attack lifts safe haven demand", "seendate": now_s, "domain": "c.com"}]})
        pts = [{"date": (datetime.now(timezone.utc) - timedelta(minutes=15 * i)).strftime("%Y%m%dT%H%M%SZ"), "value": -1.0 - i * 0.001} for i in range(300)]
        return Resp({"timeline": [{"series": "x", "data": list(reversed(pts))}]})
    if n == "Twelve Data":
        sym = params["symbol"]
        if path == "/time_series":
            vals = [{"datetime": (TODAY - timedelta(days=i)).isoformat(), "close": str(4050 - i)} for i in range(30)]
            return Resp({"values": vals})
        if sym in ("IXIC", "NDX"):
            return Resp({"code": 403, "message": "This symbol is available starting with the Grow plan", "status": "error"})
        price = {"XAU/USD": "4048.2", "QQQ": "612.4", "EUR/USD": "1.08"}[sym]
        return Resp({"symbol": sym, "close": price, "timestamp": NOW, "percent_change": "0.4", "is_market_open": True})
    if n == "Finnhub":
        if MODE["finnhub_down"]:
            raise ProviderError("timeout", "Finnhub: request timed out")
        if path == "/news":
            return Resp([{"headline": "FINNHUB-ONLY headline: chip stocks slide on export curbs", "url": "https://f.com/1", "datetime": NOW, "source": "Reuters"}])
        if path == "/company-news":
            return Resp([{"headline": f"{params['symbol']} unveils new AI chips", "url": "https://f.com/2", "datetime": NOW, "source": "CNBC"}])
        if path == "/calendar/earnings":
            return Resp({"earningsCalendar": [{"symbol": "NVDA", "date": (TODAY + timedelta(days=3)).isoformat(), "epsEstimate": 1.25, "revenueEstimate": 5e10, "hour": "amc"},
                                              {"symbol": "ZZZZ", "date": TODAY.isoformat()}]})
        if path == "/quote":
            return Resp({"c": 612.0, "dp": 0.3, "t": NOW})
        raise ProviderError("plan", "Finnhub: HTTP 403 (not permitted on this plan)")
    if n == "Financial Modeling Prep":
        if path == "/earnings-calendar":
            return Resp([{"symbol": "NVDA", "date": (TODAY + timedelta(days=3)).isoformat(), "epsEstimated": 1.24}])
        if path == "/quote":
            return Resp([{"symbol": "NVDA", "price": 150.2, "changePercentage": -1.1}])
        return Resp({"Error Message": "Restricted Endpoint: this endpoint is only available for premium subscribers"})
    raise AssertionError(f"unexpected provider {n}")


def fake_yahoo(self, focus=None, full=False):
    out = {}
    for label, price in (("Gold", 4055.0), ("Nasdaq", 25100.0), ("DXY", 99.1), ("US10Y", 4.6), ("Oil (WTI)", 60.2)):
        d = self.attempt(label, lambda price=price: ({"price": price, "ts": base.now().isoformat(), "chg_24h_pct": -0.3}, base.now(), 100), max_age_h=0.5)
        out[label] = d
    return out


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.orig = (Provider.get, Yahoo.collect)
        Provider.get, Yahoo.collect = fake_get, fake_yahoo
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)
        for k in MODE:
            MODE[k] = False
        for k in ("FRED_API_KEY", "TWELVEDATA_API_KEY", "FINNHUB_API_KEY", "FMP_API_KEY", "EIA_API_KEY"):
            os.environ[k] = KEY
        hub.reset()

    def tearDown(self):
        Provider.get, Yahoo.collect = self.orig

    def test_full_check_statuses_and_no_key_leak(self):
        results, status = hub.check_all(write=True)
        st = {p["name"]: p for p in status["providers"]}
        for name in ("FRED", "CFTC COT", "GDELT", "Twelve Data", "Finnhub", "Financial Modeling Prep", "EIA", "Yahoo Finance"):
            self.assertEqual(st[name]["status"], base.CONNECTED, name)
        self.assertEqual(st["Twelve Data"]["availability"]["Nasdaq Composite index (IXIC)"], "plan")   # plan limits reported, not hidden
        self.assertEqual(st["Financial Modeling Prep"]["availability"]["Nasdaq constituents"], "plan")
        self.assertEqual(st["Finnhub"]["availability"]["economic calendar"], "plan")
        for f in ("source_status.json", "data_snapshot.json"):
            with open(f) as fh:
                self.assertNotIn(KEY, fh.read())
        with open("data_snapshot.json") as fh:
            snap = json.load(fh)
        self.assertTrue(all(k in snap for k in ("FRED", "CFTC COT", "EIA")))
        self.assertFalse(any(k in snap for k in ("Finnhub", "Twelve Data", "Financial Modeling Prep")))   # commercial data never stored

    def test_context_contains_new_data_and_validation(self):
        hub.check_all(write=True)
        hub.reset()
        text, used, unavail = hub.context()
        for needle in ("VERIFIED DATA BLOCK", "US 10Y Treasury yield", "10Y real yield", "managed money", "commercial", "Cushing",
                       "Recent news", "Big-tech earnings", "NVDA", "consistent", "St. Louis Fed financial stress"):
            self.assertIn(needle, text, needle)
        self.assertEqual(text.count("Fed signals rates to stay higher"), 1)      # duplicate headline removed
        self.assertEqual(unavail, [])
        self.assertIn("Data: ", hub.attribution(used))
        self.assertIn("FRED", hub.attribution(used))

    def test_failures_are_reported_not_faked(self):
        hub.check_all(write=True)
        hub.reset()
        del os.environ["TWELVEDATA_API_KEY"]
        MODE["finnhub_down"] = True
        text, used, unavail = hub.context()
        self.assertTrue(any("Twelve Data - API KEY REQUIRED (TWELVEDATA_API_KEY)" in u for u in unavail))
        self.assertTrue(any(u.startswith("Finnhub") for u in unavail))
        self.assertNotIn("FINNHUB-ONLY", text)                                   # nothing invented for the failed source
        self.assertIn("UNAVAILABLE SOURCES", text)
        reg = hub.by_name()
        self.assertEqual(reg["Twelve Data"].status(), base.KEY_REQUIRED)
        self.assertEqual(reg["Finnhub"].status(), base.FAILED)

    def test_schema_and_range_validation(self):
        MODE["cftc_missing"] = True
        MODE["fred_bad"] = True
        hub.check_all(write=False)
        reg = hub.by_name()
        ep = reg["CFTC COT"].endpoints["Gold (comm/non-comm)"]
        self.assertFalse(ep["ok"])                                                # wrong schema -> rejected, never guessed
        self.assertEqual(ep["error_kind"], "schema")
        self.assertIn("missing fields", ep["error"])
        self.assertEqual(reg["FRED"].endpoints["US 10Y Treasury yield"]["error_kind"], "schema")   # 99% yield rejected

    def test_redaction(self):
        self.assertNotIn(KEY, base.redact(f"GET https://x/y?api_key={KEY}&z=1 failed"))
        self.assertNotIn(KEY, str(ProviderError("http", f"boom {KEY}")))

    def test_analysis_prompt_uses_new_data(self):
        hub.check_all(write=True)
        hub.reset()
        import news_analysis as na
        ctx, used, _ = hub.context()
        ev = {"title": "CPI m/m", "country": "USD", "forecast": "0.3%", "previous": "0.6%", "_when": datetime.now(timezone.utc), "_id": "x"}
        prompt = na.post_prompt([ev], {"x": "0.4%"}, {"Gold": {"now": 4000.0, "chg_24h_pct": -1.0, "since_event_pct": -2.0, "unit": "%"}}, "HIST", ctx)
        self.assertIn("VERIFIED DATA BLOCK", prompt)
        self.assertIn("managed money", prompt)
        self.assertIn("VERIFIED DATA BLOCK", na.SYSTEM_RULES)
        self.assertIn("Never invent figures", na.SYSTEM_RULES)


if __name__ == "__main__":
    unittest.main()
