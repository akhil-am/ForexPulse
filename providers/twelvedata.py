import math
from datetime import datetime, timezone

from .base import Provider, ProviderError

SYMBOLS = {"Gold spot (XAU/USD)": "XAU/USD", "Nasdaq-100 ETF (QQQ)": "QQQ", "EUR/USD": "EUR/USD"}
PROBES = {"Nasdaq Composite index (IXIC)": "IXIC", "Nasdaq-100 index (NDX)": "NDX"}  # often plan-restricted; tested only in full checks


class TwelveData(Provider):
    name = "Twelve Data"
    env = "TWELVEDATA_API_KEY"
    home = "https://twelvedata.com"
    base = "https://api.twelvedata.com"
    kind = "market"

    def call(self, path, params):
        j = self.json(path, params, headers={"Authorization": f"apikey {self.key}"})
        if isinstance(j, dict) and j.get("status") == "error":
            code, msg = j.get("code"), str(j.get("message", ""))
            low = msg.lower()
            if code == 401 or "apikey" in low and "invalid" in low:
                raise ProviderError("auth", "Twelve Data: invalid API key")
            if code == 429 or "credits" in low:
                raise ProviderError("rate", "Twelve Data: out of API credits for this period")
            if code == 403 or any(w in low for w in ("plan", "upgrade", "grow", "pro")):
                raise ProviderError("plan", "Twelve Data: symbol or endpoint not available on this plan")
            raise ProviderError("empty", f"Twelve Data: {msg[:100]}")
        return j

    def quote(self, symbol):
        j = self.call("/quote", {"symbol": symbol})
        price = float(j["close"])
        if not math.isfinite(price) or price <= 0:
            raise ProviderError("schema", f"Twelve Data: invalid price for {symbol}")
        ts = datetime.fromtimestamp(int(j["timestamp"]), tz=timezone.utc)
        return {"symbol": symbol, "price": price, "ts": ts.isoformat(), "percent_change": float(j.get("percent_change", "nan")),
                "market_open": bool(j.get("is_market_open"))}, ts, 1

    def collect(self, focus=None, full=False):
        out = {}
        for label, sym in {**SYMBOLS, **(PROBES if full else {})}.items():
            d = self.attempt(label, lambda sym=sym: self.quote(sym), max_age_h=0.5)
            if d:
                out[label] = d
            elif self.endpoints[label]["error_kind"] in ("auth", "rate"):
                break

        def hist():
            j = self.call("/time_series", {"symbol": "XAU/USD", "interval": "1day", "outputsize": 30})
            vals = j["values"]
            closes = [float(v["close"]) for v in vals]
            ts = datetime.strptime(vals[0]["datetime"][:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return {"symbol": "XAU/USD", "last_close": closes[0], "chg_5d_pct": round((closes[0] / closes[5] - 1) * 100, 2),
                    "chg_30d_pct": round((closes[0] / closes[-1] - 1) * 100, 2), "date": vals[0]["datetime"][:10]}, ts, len(vals)
        if full or "Gold spot (XAU/USD)" in out:
            d = self.attempt("Gold history (daily, 30d)", hist, max_age_h=96)
            if d:
                out["Gold history"] = d
        return out
