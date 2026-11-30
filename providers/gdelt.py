import re
import time
from datetime import datetime, timedelta, timezone

from .base import Provider, ProviderError, now

TOPICS = {
    "gold": '("gold price" OR bullion OR "gold futures" OR "safe haven")',
    "monetary_policy": '("Federal Reserve" OR "interest rates" OR "rate hike" OR "rate cut" OR Powell OR inflation)',
    "geopolitics": '(war OR missile OR airstrike OR sanctions OR ceasefire OR invasion)',
    "tech_nasdaq": '(Nasdaq OR Nvidia OR semiconductor OR "artificial intelligence" OR "big tech")',
    "economy": '(recession OR GDP OR unemployment OR "consumer prices" OR tariffs)',
    "oil_energy": '(OPEC OR "crude oil" OR pipeline OR refinery)',
}
FOCUS_TOPICS = {"gold": ["gold", "monetary_policy"], "nasdaq": ["tech_nasdaq", "monetary_policy"], "oil": ["oil_energy", "geopolitics"]}
CLASS_RULES = [
    ("monetary policy", ["federal reserve", "fed ", "rate cut", "rate hike", "interest rate", "powell", "inflation", "treasury yield", "central bank", "ecb", "boj"]),
    ("geopolitics/conflict", ["war", "missile", "airstrike", "sanction", "ceasefire", "invasion", "troops", "attack", "military", "drone"]),
    ("gold", ["gold", "bullion", "safe haven", "safe-haven"]),
    ("tech/nasdaq", ["nasdaq", "nvidia", "apple", "microsoft", "semiconductor", "chip", "artificial intelligence", " ai ", "earnings", "big tech"]),
    ("economy", ["gdp", "unemployment", "jobs report", "payroll", "recession", "consumer price", "tariff", "retail sales"]),
    ("energy", ["oil", "crude", "opec", "pipeline", "refinery", "natural gas"]),
]


def classify(title):
    low = " " + title.lower() + " "
    return [c for c, kws in CLASS_RULES if any(k in low for k in kws)]


def dedupe_key(title):
    return " ".join(re.sub(r"[^a-z0-9 ]", "", title.lower()).split()[:8])


class Gdelt(Provider):
    name = "GDELT"
    home = "https://www.gdeltproject.org"
    base = "https://api.gdeltproject.org/api/v2/doc/doc"
    kind = "news"
    min_gap = 5.5      # GDELT asks for at most one request every 5 seconds
    timeout = 25

    def _query(self, topic, mode, timespan, **extra):
        p = {"query": f"{TOPICS[topic]} sourcelang:english", "mode": mode, "format": "json", "timespan": timespan}
        p.update(extra)
        return self.json("", p)

    def articles(self, topic, timespan="12h", n=40):
        j = self._query(topic, "artlist", timespan, maxrecords=n, sort="datedesc")
        out = []
        for a in j.get("articles", []):
            try:
                seen = datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                out.append({"title": a["title"].strip(), "url": a["url"], "domain": a.get("domain", ""), "seen": seen, "topic": topic})
            except (KeyError, ValueError):
                continue
        return out

    def trend(self, topic, mode):
        """Average of the last 24h vs the 3 days before it (tone, or share of global coverage for volume)."""
        j = self._query(topic, mode, "4d")
        data = (j.get("timeline") or [{}])[0].get("data") or []
        pts = []
        for d in data:
            try:
                pts.append((datetime.strptime(d["date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc), float(d["value"])))
            except (KeyError, ValueError):
                continue
        if len(pts) < 8:
            return None, None, 0
        cut = pts[-1][0] - timedelta(hours=24)
        recent = [v for t, v in pts if t > cut]
        earlier = [v for t, v in pts if t <= cut]
        if not recent or not earlier:
            return None, None, 0
        return {"now": round(sum(recent) / len(recent), 3), "prior": round(sum(earlier) / len(earlier), 3)}, pts[-1][0], len(pts)

    def collect(self, focus=None, full=False):
        topics = []
        for f in (focus or ["gold", "nasdaq", "oil"]):
            topics += [t for t in FOCUS_TOPICS.get(f, []) if t not in topics]
        topics = topics if full else topics[:3]   # keep alert-time latency bounded (5.5 s per call)
        deadline = time.time() + (150 if full else 40)   # time budget: stop issuing calls instead of hanging the run
        skipped = ProviderError("timeout", "GDELT: time budget reached, skipped")
        seen_keys, items, trends = set(), [], {}
        for t in topics:
            if time.time() > deadline:
                self.record(f"articles:{t}", False, err=skipped)
                continue

            def fn(t=t):
                arts = self.articles(t)
                return arts, max((a["seen"] for a in arts), default=None), len(arts)
            arts = self.attempt(f"articles:{t}", fn, max_age_h=6)
            for a in sorted(arts or [], key=lambda a: a["seen"], reverse=True):
                k = dedupe_key(a["title"])
                if k in seen_keys or sum(1 for i in items if i["domain"] == a["domain"] and i["topic"] == t) >= 2:
                    continue
                seen_keys.add(k)
                a["tags"] = classify(a["title"])
                a["seen"] = a["seen"].isoformat()
                items.append(a)
        if full:   # tone trend only (volume doubles the calls and adds little)
            for t in topics:
                if time.time() > deadline:
                    self.record(f"tone:{t}", False, err=skipped)
                    continue
                d = self.attempt(f"tone:{t}", lambda t=t: self.trend(t, "timelinetone"), max_age_h=12)
                if d:
                    trends.setdefault(t, {})["tone"] = d
        return {"articles": items, "trend": trends}
