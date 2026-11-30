import math
from datetime import datetime, timedelta, timezone

from .base import Provider, ProviderError

MEGA = ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "NFLX", "COST", "ADBE", "QCOM", "CSCO", "INTC"]


class Fmp(Provider):
    name = "Financial Modeling Prep"
    env = "FMP_API_KEY"
    home = "https://financialmodelingprep.com"
    base = "https://financialmodelingprep.com/stable"
    kind = "market"

    def call(self, path, params=None):
        j = self.json(path, {**(params or {}), "apikey": self.key})
        if isinstance(j, dict) and ("Error Message" in j or "error" in j):
            msg = str(j.get("Error Message") or j.get("error")).lower()
            if "api key" in msg or "apikey" in msg:
                raise ProviderError("auth", "FMP: invalid API key")
            if any(w in msg for w in ("premium", "subscription", "restricted", "upgrade", "plan")):
                raise ProviderError("plan", "FMP: endpoint not included in this plan")
            raise ProviderError("schema", f"FMP: {msg[:80]}")
        return j

    def collect(self, focus=None, full=False):
        out = {"earnings": [], "quotes": {}}
        today = datetime.now(timezone.utc).date()

        def earn():
            rows = self.call("/earnings-calendar", {"from": today.isoformat(), "to": (today + timedelta(days=7)).isoformat()})
            keep = [{"symbol": r["symbol"], "date": r["date"], "eps_est": r.get("epsEstimated"), "rev_est": r.get("revenueEstimated")}
                    for r in rows if r.get("symbol") in MEGA]
            return keep, datetime.now(timezone.utc), len(keep)
        out["earnings"] = self.attempt("earnings calendar", earn) or []

        def quote(sym="NVDA"):
            rows = self.call("/quote", {"symbol": sym})
            price = float(rows[0]["price"])
            if not math.isfinite(price) or price <= 0:
                raise ProviderError("schema", "FMP: invalid quote")
            return {"symbol": sym, "price": price, "day_pct": rows[0].get("changePercentage")}, datetime.now(timezone.utc), 1
        q = self.attempt("quote NVDA", quote, max_age_h=24)
        if q:
            out["quotes"]["NVDA"] = q
        if full:  # availability probes (plan-dependent); data is not stored
            def cons():
                rows = self.call("/nasdaq-constituent")
                return {"count": len(rows)}, datetime.now(timezone.utc), len(rows)
            self.attempt("Nasdaq constituents", cons)

            def eco():
                rows = self.call("/economic-calendar", {"from": today.isoformat(), "to": (today + timedelta(days=3)).isoformat()})
                return rows, datetime.now(timezone.utc), len(rows)
            self.attempt("economic calendar", eco)
        return out
