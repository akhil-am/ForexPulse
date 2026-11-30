from datetime import datetime, timezone

from .base import Provider, ProviderError

# label, route, series id, unit, valid range
SPEC = [
    ("US crude oil stocks (ex-SPR)", "petroleum/stoc/wstk", "WCESTUS1", "kbbl", (1e5, 1e6)),
    ("Cushing crude stocks", "petroleum/stoc/wstk", "W_EPC0_SAX_YCUOK_MBBL", "kbbl", (1e3, 1e5)),
    ("US gasoline stocks", "petroleum/stoc/wstk", "WGTSTUS1", "kbbl", (5e4, 5e5)),
    ("US distillate stocks", "petroleum/stoc/wstk", "WDISTUS1", "kbbl", (5e4, 5e5)),
    ("US crude production", "petroleum/sum/sndw", "WCRFPUS2", "kb/d", (5e3, 2e4)),
    ("Refinery utilization", "petroleum/sum/sndw", "WPULEUS3", "%", (30, 100)),
]


class Eia(Provider):
    name = "EIA"
    env = "EIA_API_KEY"
    home = "https://www.eia.gov/opendata/"
    base = "https://api.eia.gov/v2/"
    kind = "energy"
    min_gap = 0.4
    forbidden_kind = "auth"  # EIA answers 403 for a bad key

    def collect(self, focus=None, full=False):
        out = {}
        for label, route, sid, unit, (lo, hi) in SPEC:
            def fn(route=route, sid=sid, unit=unit, lo=lo, hi=hi, label=label):
                params = [("api_key", self.key), ("frequency", "weekly"), ("data[0]", "value"), ("facets[series][]", sid),
                          ("sort[0][column]", "period"), ("sort[0][direction]", "desc"), ("offset", "0"), ("length", "6")]
                j = self.json(f"{route}/data/", params)
                rows = (j.get("response") or {}).get("data") or []
                vals = [(r["period"], float(r["value"])) for r in rows if r.get("value") not in (None, "")]
                if not vals:
                    return None, None, 0
                if not lo <= vals[0][1] <= hi:
                    raise ProviderError("schema", f"EIA {sid}: value outside expected range")
                dt = datetime.strptime(vals[0][0][:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                return {"label": label, "series": sid, "unit": unit, "period": vals[0][0], "value": vals[0][1],
                        "chg_1w": vals[0][1] - vals[1][1] if len(vals) > 1 else None,
                        "chg_4w": vals[0][1] - vals[4][1] if len(vals) > 4 else None}, dt, len(vals)
            d = self.attempt(label, fn, max_age_h=14 * 24)
            if d:
                out[label] = d
            elif self.endpoints[label]["error_kind"] in ("auth", "rate"):
                break
        return out
