import os
from datetime import datetime, timezone

from .base import Provider, ProviderError

LEGACY = "6dca-aqww"  # Legacy report, futures only: commercial / non-commercial
SECOND = {"disagg": "72hh-3qpy", "tff": "gpe5-46if"}  # Disaggregated (managed money) / Traders in Financial Futures (leveraged funds)
MARKETS = {"Gold": ("088691", "disagg"), "WTI crude": ("067651", "disagg"), "Nasdaq-100 mini": ("209742", "tff")}

LEGACY_FIELDS = ["report_date_as_yyyy_mm_dd", "open_interest_all", "noncomm_positions_long_all", "noncomm_positions_short_all",
                 "comm_positions_long_all", "comm_positions_short_all"]
SECOND_GROUPS = {
    "disagg": {"managed_money": ("m_money_positions_long_all", "m_money_positions_short_all"),
               "producers": ("prod_merc_positions_long", "prod_merc_positions_short")},
    "tff": {"leveraged_funds": ("lev_money_positions_long", "lev_money_positions_short"),
            "asset_managers": ("asset_mgr_positions_long", "asset_mgr_positions_short")},
}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        raise ProviderError("schema", "CFTC: non-numeric position value")


def group(rows, lf, sf):
    nets = [_f(r[lf]) - _f(r[sf]) for r in rows]
    cur = rows[0]
    out = {"long": _f(cur[lf]), "short": _f(cur[sf]), "net": nets[0],
           "net_chg_1w": nets[0] - nets[1] if len(nets) > 1 else None,
           "net_chg_4w": nets[0] - nets[4] if len(nets) > 4 else None, "trend_12w": list(reversed(nets[:12]))}
    win = nets[:52]
    out["pct_rank_52w"] = round((nets[0] - min(win)) / (max(win) - min(win)) * 100) if len(win) >= 20 and max(win) > min(win) else None
    if out["long"] < 0 or out["short"] < 0:
        raise ProviderError("schema", "CFTC: negative long/short position")
    return out


class Cftc(Provider):
    name = "CFTC COT"
    home = "https://publicreporting.cftc.gov"
    base = "https://publicreporting.cftc.gov/resource/"
    kind = "positioning"
    min_gap = 0.3
    timeout = 20

    def _rows(self, dataset, code, required):
        headers = {"X-App-Token": os.environ["CFTC_APP_TOKEN"]} if os.environ.get("CFTC_APP_TOKEN") else None
        rows = self.json(f"{dataset}.json", {"$where": f"cftc_contract_market_code='{code}'",
                                              "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": 60}, headers)
        if not isinstance(rows, list) or not rows:
            return []
        missing = [f for f in required if f not in rows[0]]
        if missing:  # schema validation: never guess field names
            raise ProviderError("schema", f"CFTC dataset {dataset}: missing fields {missing[:4]}")
        return rows

    def collect(self, focus=None, full=False):
        out = {}
        for market, (code, kind2) in MARKETS.items():
            def legacy(code=code):
                rows = self._rows(LEGACY, code, LEGACY_FIELDS)
                if not rows:
                    return None, None, 0
                oi = _f(rows[0]["open_interest_all"])
                g = {"noncommercial": group(rows, "noncomm_positions_long_all", "noncomm_positions_short_all"),
                     "commercial": group(rows, "comm_positions_long_all", "comm_positions_short_all")}
                for v in g.values():
                    if max(v["long"], v["short"]) > oi * 1.01:
                        raise ProviderError("schema", "CFTC: positions exceed open interest")
                d = rows[0]["report_date_as_yyyy_mm_dd"][:10]
                return {"report_date": d, "open_interest": oi, **g}, datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc), len(rows)
            res = self.attempt(f"{market} (comm/non-comm)", legacy, max_age_h=12 * 24)

            def second(code=code, kind2=kind2):
                need = ["report_date_as_yyyy_mm_dd"] + [f for pair in SECOND_GROUPS[kind2].values() for f in pair]
                rows = self._rows(SECOND[kind2], code, need)
                if not rows:
                    return None, None, 0
                d = rows[0]["report_date_as_yyyy_mm_dd"][:10]
                return {n: group(rows, *pair) for n, pair in SECOND_GROUPS[kind2].items()}, \
                    datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc), len(rows)
            res2 = self.attempt(f"{market} ({'managed money' if kind2 == 'disagg' else 'leveraged funds'})", second, max_age_h=12 * 24)
            if res or res2:
                out[market] = {**(res or {}), **(res2 or {})}
        return out
