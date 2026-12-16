import math
from datetime import datetime, timedelta, timezone

import assets

from .base import Provider, ProviderError

STUFFED_GAP = 0.0005          # 0.05%: how far the final bar must jump before it is disbelieved
SESSION_OVER_MIN = 15         # a series that stopped this long ago is a finished session, not a live one


def drop_stuffed_close(s):
    """
    Drop the last bar when it is the stale price Yahoo writes over a finished session.

    For a future, Yahoo's regularMarketPrice is the close of the *regular* session - 13:30 in New
    York for gold, while Globex trades on until 17:00 - and once the session ends Yahoo writes that
    price over the final bar of the intraday series. Friday's gold ran 3752-3755 through its closing
    minutes and the last bar read 3743.70, a price that never traded then.

    Only dropped when the series has stopped (so the session is over) AND the bar jumps away from
    the one before it. While the market is trading the first test fails, so a real spike at a
    release - the thing this bot exists to measure - is never discarded.
    """
    if len(s) < 2:
        return s
    stopped_for = datetime.now(timezone.utc) - s.index[-1].to_pydatetime().astimezone(timezone.utc)
    if stopped_for < timedelta(minutes=SESSION_OVER_MIN):
        return s
    previous = float(s.iloc[-2])
    if previous and abs(float(s.iloc[-1]) / previous - 1) > STUFFED_GAP:
        return s.iloc[:-1]
    return s


class Yahoo(Provider):
    name = "Yahoo Finance"
    home = "https://finance.yahoo.com"
    kind = "market"
    MAX_AGE_H = {"US10Y": 20, "DXY": 2}   # default 0.5 h; the 10Y yield index only trades during US hours
    SYMS = {label: sym for label, sym in {"Gold": "GC=F", "Nasdaq": "NQ=F", "DXY": "DX-Y.NYB", "US10Y": "^TNX",
                                          "Oil (WTI)": "CL=F"}.items() if assets.on(label)}

    def collect(self, focus=None, full=False):
        import yfinance as yf
        out = {}
        for label, sym in self.SYMS.items():
            def fn(sym=sym):
                s = yf.Ticker(sym).history(period="2d", interval="5m")["Close"].dropna()
                if s.empty:
                    return None, None, 0
                s = drop_stuffed_close(s)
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
