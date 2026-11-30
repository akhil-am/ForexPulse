from datetime import datetime, timezone

from .base import Provider, ProviderError

# label, series id, transform, unit, max age in days before the series counts as delayed, plausible range
SPEC = [
    ("US 2Y Treasury yield", "DGS2", "level", "%", 6, (-2, 25)),
    ("US 10Y Treasury yield", "DGS10", "level", "%", 6, (-2, 25)),
    ("10Y real yield (TIPS)", "DFII10", "level", "%", 6, (-5, 15)),
    ("2s10s curve", "T10Y2Y", "level", "pp", 6, (-5, 5)),
    ("Fed funds effective rate", "DFF", "level", "%", 6, (0, 25)),
    ("Fed funds target (upper)", "DFEDTARU", "level", "%", 6, (0, 25)),
    ("CPI YoY", "CPIAUCSL", "yoy", "%", 75, (-5, 30)),
    ("Core CPI YoY", "CPILFESL", "yoy", "%", 75, (-5, 30)),
    ("PCE YoY", "PCEPI", "yoy", "%", 100, (-5, 30)),
    ("Core PCE YoY", "PCEPILFE", "yoy", "%", 100, (-5, 30)),
    ("Unemployment rate", "UNRATE", "level", "%", 70, (0, 30)),
    ("Nonfarm payrolls m/m", "PAYEMS", "chg", "K", 70, (-3000, 3000)),
    ("Real GDP growth q/q SAAR", "A191RL1Q225SBEA", "level", "%", 220, (-40, 40)),
    ("Initial jobless claims", "ICSA", "k", "K", 14, (50, 3000)),
    ("St. Louis Fed financial stress index", "STLFSI4", "level", "", 16, (-5, 20)),
    ("Chicago Fed NFCI", "NFCI", "level", "", 14, (-5, 10)),
]


def transform(tf, v):
    """v = values, newest first. Returns (value, previous value)."""
    if tf == "level":
        return v[0], (v[1] if len(v) > 1 else None)
    if tf == "k":
        return v[0] / 1000, (v[1] / 1000 if len(v) > 1 else None)
    if tf == "chg":
        if len(v) < 2:
            raise ProviderError("schema", "FRED: not enough observations")
        return v[0] - v[1], (v[1] - v[2] if len(v) > 2 else None)
    if tf == "yoy":
        if len(v) < 13:
            raise ProviderError("schema", "FRED: not enough history for YoY")
        return (v[0] / v[12] - 1) * 100, ((v[1] / v[13] - 1) * 100 if len(v) > 13 else None)
    raise ProviderError("schema", f"FRED: unknown transform {tf}")


class Fred(Provider):
    name = "FRED"
    env = "FRED_API_KEY"
    home = "https://fred.stlouisfed.org"
    base = "https://api.stlouisfed.org"
    kind = "macro"
    min_gap = 0.55

    def collect(self, focus=None, full=False):
        out = {}
        for label, sid, tf, unit, max_days, (lo, hi) in SPEC:
            def fn(sid=sid, tf=tf, lo=lo, hi=hi, unit=unit, label=label):
                j = self.json("/fred/series/observations", {"series_id": sid, "api_key": self.key, "file_type": "json",
                                                              "sort_order": "desc", "limit": 15})
                obs = [(o["date"], float(o["value"])) for o in j.get("observations", []) if o.get("value") not in (".", "", None)]
                if not obs:
                    return None, None, 0
                val, prev = transform(tf, [x[1] for x in obs])
                if not lo <= val <= hi:
                    raise ProviderError("schema", f"FRED {sid}: value {val:.2f} outside expected range")
                dt = datetime.strptime(obs[0][0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                return {"label": label, "series": sid, "value": round(val, 3), "prev": None if prev is None else round(prev, 3),
                        "date": obs[0][0], "unit": unit}, dt, len(obs)
            d = self.attempt(label, fn, max_age_h=max_days * 24)
            if d:
                out[label] = d
            elif self.endpoints[label]["error_kind"] in ("auth", "rate"):
                break  # no point hammering with a bad key or after a rate limit
        return out
