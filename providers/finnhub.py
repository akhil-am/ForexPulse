import math
from datetime import datetime, timedelta, timezone

from .base import Provider

MEGA = ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "NFLX", "COST", "ADBE", "QCOM", "CSCO", "INTC"]


class Finnhub(Provider):
    name = "Finnhub"
    env = "FINNHUB_API_KEY"
    home = "https://finnhub.io"
    base = "https://finnhub.io/api/v1"
    kind = "news"

    def f(self, path, params=None):
        return self.json(path, params, headers={"X-Finnhub-Token": self.key})  # key in a header, never in the URL

    def news(self, category):
        rows = self.f("/news", {"category": category})
        out = []
        for r in rows:
            ts = datetime.fromtimestamp(int(r["datetime"]), tz=timezone.utc)
            out.append({"title": r["headline"].strip(), "url": r["url"], "domain": r.get("source", ""), "seen": ts, "topic": category})
        return out, max((a["seen"] for a in out), default=None), len(out)

    def company_news(self, sym):
        today = datetime.now(timezone.utc).date()
        rows = self.f("/company-news", {"symbol": sym, "from": (today - timedelta(days=2)).isoformat(), "to": today.isoformat()})
        out = [{"title": r["headline"].strip(), "url": r["url"], "domain": r.get("source", ""),
                "seen": datetime.fromtimestamp(int(r["datetime"]), tz=timezone.utc), "topic": sym} for r in rows[:6]]
        return out, max((a["seen"] for a in out), default=None), len(out)

    def earnings(self):
        today = datetime.now(timezone.utc).date()
        j = self.f("/calendar/earnings", {"from": today.isoformat(), "to": (today + timedelta(days=7)).isoformat()})
        rows = [{"symbol": r["symbol"], "date": r["date"], "eps_est": r.get("epsEstimate"), "rev_est": r.get("revenueEstimate"),
                 "hour": r.get("hour")} for r in j.get("earningsCalendar", []) if r.get("symbol") in MEGA]
        return rows, datetime.now(timezone.utc), len(rows)

    def quote(self, sym):
        j = self.f("/quote", {"symbol": sym})
        if not j.get("c") or not math.isfinite(float(j["c"])):
            return None, None, 0
        return {"symbol": sym, "price": float(j["c"]), "day_pct": j.get("dp"), "ts": datetime.fromtimestamp(int(j["t"]), tz=timezone.utc).isoformat()}, \
            datetime.fromtimestamp(int(j["t"]), tz=timezone.utc), 1

    def collect(self, focus=None, full=False):
        out = {"news": [], "earnings": [], "quotes": {}}
        for cat in ("general", "forex"):
            out["news"] += self.attempt(f"news:{cat}", lambda cat=cat: self.news(cat), max_age_h=6) or []
        # big-tech news, earnings and the QQQ quote serve Nasdaq only; the bot's callers always put "nasdaq" in the
        # focus while it is followed, and leave it out while TRACK_NASDAQ is off (assets.py)
        if "nasdaq" in (focus or []):
            for sym in MEGA[:4]:
                out["news"] += self.attempt(f"company news:{sym}", lambda sym=sym: self.company_news(sym), max_age_h=72) or []
            out["earnings"] = self.attempt("earnings calendar", self.earnings) or []
            q = self.attempt("quote QQQ", lambda: self.quote("QQQ"), max_age_h=0.5)
            if q:
                out["quotes"]["QQQ"] = q
        if full:  # probe: the economic calendar is a premium endpoint on most plans
            def eco():
                today = datetime.now(timezone.utc).date()
                j = self.f("/calendar/economic", {"from": today.isoformat(), "to": (today + timedelta(days=3)).isoformat()})
                rows = j.get("economicCalendar", [])
                return rows, datetime.now(timezone.utc), len(rows)
            self.attempt("economic calendar", eco)
        for a in out["news"]:
            a["seen"] = a["seen"].isoformat()
        return out
