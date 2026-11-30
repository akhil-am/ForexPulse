import math
from datetime import timedelta, timezone

from .base import Provider, ProviderError


class Yahoo(Provider):
    name = "Yahoo Finance"
    home = "https://finance.yahoo.com"
    kind = "market"
    MAX_AGE_H = {"US10Y": 20, "DXY": 2}   # default 0.5 h; the 10Y yield index only trades during US hours
    SYMS = {"Gold": "GC=F", "Nasdaq": "NQ=F", "DXY": "DX-Y.NYB", "US10Y": "^TNX", "Oil (WTI)": "CL=F"}

    def collect(self, focus=None, full=False):
        import yfinance as yf
        out = {}
        for label, sym in self.SYMS.items():
            def fn(sym=sym):
                s = yf.Ticker(sym).history(period="2d", interval="5m")["Close"].dropna()
                if s.empty:
                    return None, None, 0
                last = float(s.iloc[-1])
                if not math.isfinite(last) or last <= 0:
                    raise ProviderError("schema", f"Yahoo: invalid price for {sym}")
                ts = s.index[-1].to_pydatetime().astimezone(timezone.utc)
                ref = s[s.index <= s.index[-1] - timedelta(hours=24)]
                chg = (last / float(ref.iloc[-1]) - 1) * 100 if len(ref) else None
                return {"price": round(last, 3), "ts": ts.isoformat(),
                        "chg_24h_pct": round(chg, 2) if chg is not None else None}, ts, len(s)
            d = self.attempt(label, fn, max_age_h=self.MAX_AGE_H.get(label, 0.5))
            if d:
                out[label] = d
        return out
