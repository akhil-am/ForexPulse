"""
OFFLINE regression tests for B49.2 (and the B49.1 fixes it keeps): no network, no Gemini, no Telegram.
Run from the repo root:  python -m unittest tests.test_b49_offline -v

B49.2's requirement: shadow mode must not influence production. The tests prove it with IDENTICAL production
scorer outputs (so Gemini's own variability cannot hide or fake a difference):
  Isolation         several monitor runs, state saved and reloaded between them as in Actions, with the gold
                    shadow off / on with random verdicts / malformed / failing / timing out / out of budget /
                    GOLD_FILTER=on: the production state, the alerts, the analyses and the pushes are identical
  Discovery         B48's own headlines, filter and order are chosen exactly as before; gold extras only in spare
                    plus extra capacity; the gold-first order is measured, not used
  ShadowBuffer      persisted, deduplicated, bounded, reproducible sample, retry then drop, own budget
  GoldContext       "gold" must mean the market: jewellery theft is not a driver, demand, imports, central-bank
                    buying and material smuggling or import policy are
  Reports           the four-arm replay separates variability, drift and gold verdict quality
  ProtectedLoophole, Validation, Actuals, LateFigures - the B49.1 fixes (decide(), verdict validation, actual-value
                    checks, late-figure reassessment), unchanged
"""
import itertools
import json
import os
import random
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")
for name in [k for k in os.environ if k.startswith(("GOLD_", "RELEASE_FILTER", "MONITOR_AI_BUDGET", "HEADLINES_PER_RUN"))]:
    os.environ.pop(name)                       # the defaults are under test

import pandas as pd  # noqa: E402

CLOCK = [datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)]


class _FlatTicker:                             # offline prices: flat, so a watched 7 never confirms
    def __init__(self, symbol):
        self.symbol = symbol

    def history(self, period="2d", interval="1m"):
        end = CLOCK[0] - timedelta(minutes=10)
        index = pd.date_range(end - timedelta(hours=48), end, freq="1min", tz="UTC")
        return pd.DataFrame({"Close": [100.0] * len(index)}, index=index)


sys.modules["yfinance"] = types.SimpleNamespace(Ticker=_FlatTicker, download=lambda *a, **k: pd.DataFrame())

import gemini_client  # noqa: E402
import gold_lens  # noqa: E402
import gold_replay  # noqa: E402
import gold_shadow  # noqa: E402
import news_analysis as na  # noqa: E402
import news_monitor as nm  # noqa: E402

nm.now_utc = na.now_utc = lambda: CLOCK[0]
HORMUZ = "Mines close Strait of Hormuz; tankers halted"
T = nm.THRESHOLD           # 7: watched; 8+ analysed at once


def info(score=9, **gold):
    return dict({"id": 0, "score": score, "topic": "t", "story": None, "new_fact": False, "change": None}, **gold)


def head(title, minutes_ago=3, n=0):
    return {"title": title, "source": "Reuters", "pub": CLOCK[0] - timedelta(minutes=minutes_ago), "h": f"h{n}{title}"}


def counter(state, key, n=1):
    return nm.count(state, key, n)


class InTempDir(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(tempfile.mkdtemp())
        self._clock = CLOCK[0]
        gold_lens.FILTER, gold_lens.PROTECT, gold_lens.SCORING, gold_lens.DISCOVERY = "shadow", True, True, True
        self._budget = gold_shadow.BUDGET

    def tearDown(self):
        os.chdir(self._cwd)
        CLOCK[0] = self._clock
        gold_shadow.BUDGET = self._budget

    def shadow(self):
        if not os.path.exists("gold_shadow.jsonl"):
            return []
        with open("gold_shadow.jsonl") as handle:
            return [json.loads(line) for line in handle.read().splitlines()]


# ---------------------------------------------------------------- production isolation (B49.2)
VIEW = ("GOLD: Bearish bias - x\nOIL: Bullish bias - x\nDOLLAR: Bullish bias - x\nSTORY: s\nOUTLOOK: o\nCHANGED: c\n"
        "CONFIDENCE: Medium - m\nWATCH: w")
RUN_HEADLINES = [
    [("Iran fires missiles at Gulf tanker terminal", 9), ("Fed's Waller says cuts can wait", 7),
     ("Local football final postponed", None), ("PBOC adds to gold reserves for a 14th month", 5)],
    [("Spot gold falls 1.8% as dollar hits 21-month high", 6), ("Gold ornaments worth Rs750,000 snatched", None),
     ("Brent rises 3% after Gulf tanker attacks", 7)],
    [("Iran says tankers on fire in Hormuz, new phase begins", 8), ("ECB holds rates, signals patience", 6),
     ("Celebrity wedding draws crowds", None)],
    [("Regional bank collapse sparks contagion fears", 9), ("Oil settles higher on supply worries", 5)],
    [("Yemen vows crushing blows against Saudi Arabia", 7), ("Treasury yields jump after strong retail sales", 6)],
    [("Swiss National Bank cuts its policy rate", 6), ("India's gold imports jump in November", 5)],
    [("OPEC+ agrees surprise output cut", 9)], [], [("Gold ETF outflows hit record", 5)],
]


class Isolation(InTempDir):
    """Identical production scorer outputs in every scenario; only the gold shadow differs."""

    def production(self, scoring=True, shadow="random", gold_filter="shadow", budget=30):
        os.chdir(tempfile.mkdtemp())
        CLOCK[0] = datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)
        gold_lens.SCORING, gold_lens.FILTER, gold_shadow.BUDGET = scoring, gold_filter, budget
        out = {"analysis": [], "push": [], "telegram": [], "shadow_calls": 0, "score_prompts": []}
        current = {"run": 0}
        rng = random.Random(7)

        def generate(prompt, role="analysis", grounded=True, timeout=None, **extra):
            if prompt.startswith("You triage breaking news"):
                out["score_prompts"].append(prompt)
                scores = [s for _, s in RUN_HEADLINES[current["run"]]]
                return json.dumps([{"id": n, "score": s, "topic": f"topic {n} run {current['run']}", "story": None,
                                    "new_fact": False, "change": None, "why": "gold: test"}
                                   for n, s in enumerate(scores) if s is not None])
            if prompt.startswith("You judge news headlines for a trader of GOLD"):
                out["shadow_calls"] += 1
                size = prompt.split("Headlines:")[1].count("\n") - 3
                if shadow == "raise":
                    raise RuntimeError("shadow scorer down")
                if shadow == "timeout":
                    raise TimeoutError("shadow scorer timed out")
                if shadow == "malformed":
                    return "the model rambled instead of JSON"
                return json.dumps([{"id": n, "g": rng.choice(["A", "B", "C", "U", "Banana"]),
                                    "gs": rng.choice([1, 3, 8, 10, "x"]), "p": rng.choice([None, "energy", "geo"]),
                                    "x": "noise"} for n in range(max(size, 1) + 3)])
            out["analysis"].append(prompt)
            return VIEW

        saved = (gemini_client.generate, nm.fresh_headlines, nm.telegram, nm.push.send, nm.price_snapshot,
                 nm.send_chart, nm.data_hub.context)
        try:
            gemini_client.generate = generate
            nm.telegram = lambda text, *a, **k: out["telegram"].append(text)
            nm.push.send = lambda *a, **k: out["push"].append([str(x) for x in a]) or True
            nm.price_snapshot = lambda t: {"Gold": {"now": 3700.0, "chg_24h_pct": 0.1, "since_event_pct": 0.0,
                                                    "unit": "%"}}
            nm.send_chart = lambda *a, **k: None
            nm.data_hub.context = lambda *a, **k: ("DATA", [], [])
            for run, heads in enumerate(RUN_HEADLINES):
                current["run"] = run
                CLOCK[0] += timedelta(minutes=10)
                nm.fresh_headlines = lambda state, heads=heads, run=run: [
                    dict(head(title, 3, f"{run}-{n}"), link=f"https://example.com/{run}/{n}")
                    for n, (title, _) in enumerate(heads)]
                state = nm.load_state()                        # a fresh Actions run: state from the file
                nm.scan_headlines(state)
                nm.shadow_step(state, time.monotonic())
                nm.save_state(state)
            CLOCK[0] += timedelta(minutes=70)                  # one more run, past the hour: the shadow is due
            state = nm.load_state()
            nm.shadow_step(state, time.monotonic())
            nm.save_state(state)
        finally:
            (gemini_client.generate, nm.fresh_headlines, nm.telegram, nm.push.send, nm.price_snapshot,
             nm.send_chart, nm.data_hub.context) = saved
        final = nm.load_state()
        files = {}
        for name in ("history_breaking.json", "news_log.json"):
            if os.path.exists(name):
                with open(name) as handle:
                    files[name] = handle.read()
        return self._production_view(final), files, out, final

    @staticmethod
    def _production_view(state):
        view = json.loads(json.dumps(state, default=str))
        for key in ("gold_buffer", "gold_shadow"):
            view.pop(key, None)
        for day in (view.get("b44") or {}).get("days", {}).values():
            for key in [k for k in day if k.startswith("shadow.")]:
                day.pop(key)
        return view

    def assertSameProduction(self, base, other, label):
        self.assertEqual(base[0], other[0], f"production state differs: {label}")
        self.assertEqual(base[1], other[1], f"history files differ: {label}")
        for key in ("analysis", "push", "telegram", "score_prompts"):
            self.assertEqual(base[2][key], other[2][key], f"{key} differs: {label}")

    def test_production_is_identical_whatever_the_gold_shadow_does(self):
        base = self.production(scoring=False)
        self.assertEqual(base[2]["shadow_calls"], 0)
        self.assertTrue(base[2]["analysis"])                   # the scenario does produce analyses...
        self.assertTrue(base[0]["watch"] or base[0]["stories"])  # ...and stories or watched 7s
        for label, kwargs in (("random verdicts", {}), ("GOLD_FILTER=on", {"gold_filter": "on"}),
                              ("filter off", {"gold_filter": "off"})):
            other = self.production(**kwargs)
            self.assertGreater(other[2]["shadow_calls"], 0, label)   # the shadow really ran
            self.assertSameProduction(base, other, label)

    def test_failure_injection_production_continues_unchanged(self):
        base = self.production(scoring=False)
        for label, kwargs in (("shadow scorer raises", {"shadow": "raise"}),
                              ("shadow scorer times out", {"shadow": "timeout"}),
                              ("shadow answer is not JSON", {"shadow": "malformed"}),
                              ("shadow budget exhausted", {"budget": 0})):
            other = self.production(**kwargs)
            self.assertSameProduction(base, other, label)
            final = other[3]
            if kwargs.get("budget") == 0:
                self.assertEqual(other[2]["shadow_calls"], 0)
            else:
                self.assertGreater(other[2]["shadow_calls"], 0, label)
                self.assertTrue(final.get("gold_buffer"), f"{label}: the batch is kept for a retry")

    def test_a_crash_inside_the_shadow_never_reaches_the_run(self):
        saved = gold_shadow._run
        try:
            gold_shadow._run = lambda *a, **k: 1 / 0
            state = {}
            self.assertTrue(nm.shadow_step(state, time.monotonic()) in (True, False))
            gold_shadow._run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("buffer corrupt"))
            nm.shadow_step(state, time.monotonic())
        finally:
            gold_shadow._run = saved

    def test_shadow_reads_copies_only(self):
        items = [head("Iran fires missiles at Gulf tanker terminal", 3, 1)]
        info_item = info(9, story=None)
        ranked = [(9, info_item, items[0])]
        snapshot = nm._shadow_copy(items, ranked)
        snapshot[0]["score"] = 1
        self.assertEqual(info_item["score"], 9)                    # the shadow's copy, not production's object
        snapshot[0]["score"] = 9
        state = {}
        gold_shadow.enqueue(state, items, snapshot, CLOCK[0], counter)
        info_item["score"] = 2
        items[0]["title"] = "changed by production later"
        self.assertEqual(state["gold_buffer"][0]["old"], 9)
        self.assertEqual(state["gold_buffer"][0]["title"], "Iran fires missiles at Gulf tanker terminal")
        for value in state["gold_buffer"][0].values():
            self.assertIsInstance(value, (str, int, float, bool, type(None)))


# ---------------------------------------------------------------- discovery (B49.2: B48 first, extras on top)
class Discovery(InTempDir):
    def feeds(self, b48, gold, extra_b48_source=()):
        """Fake parse_feed: the B48 feeds and queries return `b48` (+ `extra_b48_source`), the gold queries `gold`."""
        def parse_feed(name, url, params=None):
            q = (params or {}).get("q")
            if q in nm.GOLD_QUERIES:
                return [dict(item) for item in gold] if q == nm.GOLD_QUERIES[0] else []
            if (name, url) == nm.FEEDS[0]:
                return [dict(item) for item in list(b48) + list(extra_b48_source)]
            return []
        return parse_feed

    def run_fresh(self, b48, gold, extra_b48_source=()):
        saved = nm.parse_feed
        try:
            nm.parse_feed = self.feeds(b48, gold, extra_b48_source)
            return nm.fresh_headlines({"seen": {}})
        finally:
            nm.parse_feed = saved

    def b48_items(self, n):
        return [{"title": f"Oil story number {i} about crude", "source": "R", "pub": CLOCK[0] - timedelta(minutes=5)}
                for i in range(n)]

    def gold_items(self, n):
        return [{"title": f"Gold price rally number {i}", "source": "G", "pub": CLOCK[0] - timedelta(minutes=5)}
                for i in range(n)]

    def test_b48_selection_is_unchanged_and_extras_only_use_extra_capacity(self):
        full = self.run_fresh(self.b48_items(55), self.gold_items(15))
        gold_lens.DISCOVERY = False
        b48_only = self.run_fresh(self.b48_items(55), self.gold_items(15))
        self.assertEqual(len(b48_only), 40)
        self.assertEqual([x["title"] for x in full[:40]], [x["title"] for x in b48_only])      # same 40, same order
        self.assertEqual(len(full), 40 + nm.GOLD_EXTRA_CAP)                                     # only the extra slot
        self.assertTrue(all(x.get("_origin") == "gold" for x in full[40:]))

    def test_b48_feed_order_is_kept_even_when_gold_drivers_come_last(self):
        filler = [{"title": f"Trump attends gala number {i}", "source": "R", "pub": CLOCK[0] - timedelta(minutes=5)}
                  for i in range(42)]
        drivers = [{"title": f"Fed hikes rates {i}", "source": "R", "pub": CLOCK[0] - timedelta(minutes=1)}
                   for i in range(3)]
        self.assertLess(gold_lens.priority(drivers[0]["title"]), gold_lens.priority(filler[0]["title"]))
        full = self.run_fresh(filler + drivers, [])
        self.assertEqual([x["title"] for x in full[:40]], [x["title"] for x in filler[:40]])
        self.assertFalse(any(x["title"].startswith("Fed hikes") for x in full))     # they wait, as in B48

    def test_spare_room_is_used_when_b48_has_fewer(self):
        full = self.run_fresh(self.b48_items(30), self.gold_items(25))
        self.assertEqual([x["title"] for x in full[:30]], [x["title"] for x in self.b48_items(30)])
        self.assertEqual(len(full), 30 + 10 + nm.GOLD_EXTRA_CAP)

    def test_a_headline_b48_cut_is_never_taken_by_an_extra(self):
        b48 = self.b48_items(45)
        full = self.run_fresh(b48, [dict(b48[42])])           # the gold query returns one B48 cut at the cap
        self.assertNotIn(b48[42]["title"], [x["title"] for x in full])

    def test_b48_sources_matched_only_by_gold_words_are_extras(self):
        only_gold = [{"title": "Bullion banks brace for delivery squeeze", "source": "R",
                      "pub": CLOCK[0] - timedelta(minutes=5)}]
        full = self.run_fresh(self.b48_items(40), [], extra_b48_source=only_gold)
        self.assertEqual(full[-1]["title"], only_gold[0]["title"])
        self.assertEqual(full[-1]["_origin"], "gold")

    def test_gold_first_order_is_measured_not_used(self):
        state = {"seen": {}}
        picked = [dict(head(f"Celebrity story {n}", 5, n)) for n in range(40)] + \
                 [dict(head("Fed signals emergency meeting", 1, 99))]
        chosen = picked[:40]
        nm._track_cut(state, picked, chosen)
        self.assertEqual(nm._today_count(state, "shadow.order_would_take"), 1)
        self.assertEqual(nm._today_count(state, "discovery.cut"), 1)

    def test_a_gold_driver_b48_never_scored_is_logged(self):
        state = {"seen": {}, "deferred": {"hx": {"t": nm._iso(CLOCK[0] - timedelta(minutes=90)), "n": 3, "p": 0,
                                               "title": "Fed emergency meeting called"}}}
        self.assertTrue(nm._age_out_deferred(state))
        self.assertEqual(self.shadow()[-1]["verdict"], "aged_out")

    def test_budget_and_switches(self):
        self.assertGreaterEqual(nm.AI_BUDGET_PER_DAY, 144)            # 6 runs an hour x 24 (live, B49.1)
        self.assertEqual(nm.HEADLINES_PER_RUN, 40)
        with open(os.path.join(ROOT, ".github/workflows/news-monitor.yml")) as handle:
            yml = handle.read()
        for var in ("MONITOR_AI_BUDGET", "HEADLINES_PER_RUN", "GOLD_DISCOVERY", "GOLD_EXTRA_CAP",
                    "GOLD_SHADOW_BUDGET", "GOLD_FILTER", "GOLD_SCORING"):
            self.assertIn(f"${{{{ vars.{var} }}}}", yml)
        self.assertNotIn("GOLD_BASELINE", yml)

    def test_production_prompt_is_b48_in_every_mode(self):
        items = [head("Fed signals emergency meeting", 3, 1), head("Local football final postponed", 3, 2)]
        prompts = []
        saved = gemini_client.generate
        try:
            gemini_client.generate = lambda prompt, **k: prompts.append(prompt) or "[]"
            for scoring, mode in itertools.product((True, False), ("shadow", "on", "off")):
                gold_lens.SCORING, gold_lens.FILTER = scoring, mode
                nm.score([dict(x) for x in items], {"stories": []})
        finally:
            gemini_client.generate = saved
        self.assertEqual(len(set(prompts)), 1)
        self.assertEqual(prompts[0], nm._score_prompt(items, {"stories": []}, gold=False))
        for marker in ('"gs"', "GOLD", "! ["):
            self.assertNotIn(marker, prompts[0])


# ---------------------------------------------------------------- the shadow buffer and call
class ShadowBuffer(InTempDir):
    def items(self, n, prefix="Oil supply story"):
        return [head(f"{prefix} {i}", 3, i) for i in range(n)]

    def test_persisted_across_runs_deduplicated_and_bounded(self):
        state = nm.load_state()
        items = self.items(5)
        scored = {n: info(6) for n in range(5)}
        gold_shadow.enqueue(state, items, scored, CLOCK[0], counter)
        gold_shadow.enqueue(state, items, scored, CLOCK[0], counter)          # the same headlines again
        self.assertEqual(len(state["gold_buffer"]), 5)
        nm.save_state(state)
        self.assertEqual(len(nm.load_state()["gold_buffer"]), 5)               # survives to the next Actions run
        later = CLOCK[0] + timedelta(minutes=gold_shadow.KEEP_MIN + 1)
        gold_shadow.enqueue(state, self.items(1, "New"), {0: info(6)}, later, counter)
        self.assertEqual([e["title"] for e in state["gold_buffer"]], ["New 0"])  # the old ones aged out
        many = self.items(gold_shadow.MAX_BUFFER + 20, "Many")
        gold_shadow.enqueue(state, many, {n: info(6) for n in range(len(many))}, later, counter)
        self.assertEqual(len(state["gold_buffer"]), gold_shadow.MAX_BUFFER)

    def test_what_is_queued_listed_drivers_and_a_reproducible_sample(self):
        state = {}
        items = [head("Fed signals emergency meeting", 3, 1)] + self.items(200, "Celebrity news")
        gold_shadow.enqueue(state, items, {}, CLOCK[0], counter)                # nothing listed by B48
        why = [e["why"] for e in state["gold_buffer"]]
        self.assertEqual(why[0], "driver")
        samples = [e for e in state["gold_buffer"] if e["why"] == "sample"]
        self.assertTrue(5 <= len(samples) <= 35)                                 # about 1 in 12
        self.assertTrue(all(gold_shadow.sampled(e["h"]) for e in samples))
        again = {}
        gold_shadow.enqueue(again, items, {}, CLOCK[0], counter)
        self.assertEqual(state["gold_buffer"], again["gold_buffer"])            # reproducible
        self.assertIn("md5", gold_shadow.SAMPLE_METHOD)

    def run_shadow(self, state, answer, minutes=61):
        CLOCK[0] += timedelta(minutes=minutes)
        saved = gemini_client.generate
        try:
            def generate(prompt, **k):
                if isinstance(answer, Exception):
                    raise answer
                return answer(prompt) if callable(answer) else answer
            gemini_client.generate = generate
            return gold_shadow.run_if_due(state, CLOCK[0], counter, 300, T, nm.NEW_STORY_ALERT)
        finally:
            gemini_client.generate = saved

    def test_hourly_call_decides_against_the_b48_score_and_logs_omissions(self):
        state = {}
        items = [head(HORMUZ, 3, 1), head("Nvidia beats quarterly earnings estimates", 3, 2)]
        gold_shadow.enqueue(state, items, {0: info(9), 1: info(8)}, CLOCK[0], counter)
        self.run_shadow(state, json.dumps([{"id": 0, "g": "B", "gs": 6}]))
        verdicts = {e["title"]: e for e in self.shadow()}
        self.assertEqual(verdicts[HORMUZ]["verdict"], "downgraded")
        self.assertEqual(verdicts[HORMUZ]["used"], 9)
        self.assertEqual(verdicts["Nvidia beats quarterly earnings estimates"]["verdict"], "omitted")
        self.assertEqual(state["gold_buffer"], [])
        self.assertFalse(self.run_shadow(state, "[]", minutes=5))                   # not due again yet

    def test_failure_keeps_the_batch_then_drops_it_after_three_tries(self):
        state = {}
        gold_shadow.enqueue(state, [head(HORMUZ, 3, 1)], {0: info(9)}, CLOCK[0], counter)
        for attempt in range(1, gold_shadow.MAX_TRIES + 1):
            self.assertTrue(self.run_shadow(state, RuntimeError("down")))
            if attempt < gold_shadow.MAX_TRIES:
                self.assertEqual(state["gold_buffer"][0]["tries"], attempt)
        self.assertEqual(state["gold_buffer"], [])
        self.assertEqual(nm._today_count(state, "shadow.failed_dropped"), 1)

    def test_own_budget_and_time_guard(self):
        state = {}
        gold_shadow.enqueue(state, [head(HORMUZ, 3, 1)], {0: info(9)}, CLOCK[0], counter)
        CLOCK[0] += timedelta(minutes=61)
        self.assertFalse(gold_shadow.run_if_due(state, CLOCK[0], counter, 10, T, nm.NEW_STORY_ALERT))  # no time
        self.assertEqual(nm._today_count(state, "shadow.waited_for_time"), 1)
        gold_shadow.BUDGET = 0
        state["gold_shadow"]["calls"] = 0
        self.run_shadow(state, "[]", minutes=1)
        self.assertEqual(nm._today_count(state, "shadow.budget_exhausted"), 1)
        self.assertEqual(state["ai_calls"] if "ai_calls" in state else None, None)    # production budget untouched

    def test_shadow_off_does_nothing(self):
        gold_lens.SCORING = False
        state = {}
        self.assertEqual(gold_shadow.enqueue(state, [head(HORMUZ)], {0: info(9)}, CLOCK[0], counter), 0)
        self.assertFalse(gold_shadow.run_if_due(state, CLOCK[0], counter, 300, T, nm.NEW_STORY_ALERT))

    def test_the_gold_only_prompt_asks_no_market_score(self):
        prompt = gold_shadow.prompt([{"title": HORMUZ, "src": "R"}])
        self.assertNotIn('"score"', prompt)
        self.assertIn("ONE object for EVERY headline", prompt)


# ---------------------------------------------------------------- "gold" must mean the market (B49.2)
class GoldContext(unittest.TestCase):
    DRIVERS = ("Gold smuggling surges after India raises import duty", "India tightens gold import rules to curb smuggling",
               "Spot gold falls 1.8% as dollar hits 21-month high", "PBOC adds to gold reserves for a 14th month",
               "Gold ETF outflows hit record", "India jewellery demand jumps ahead of wedding season",
               "India's gold imports jump in November", "Bullion banks brace for delivery squeeze",
               "Government cuts gold import tax to curb smuggling", "Central banks bought record gold in Q3")
    NOT_DRIVERS = ("Gold ornaments worth Rs750,000 snatched - Business Recorder", "Customs seize 2 kg gold at Chennai airport",
                   "Man arrested with gold chains in Kochi", "Sprinter wins gold medal in Paris",
                   "Golden Globes nominations announced", "Gold Coast flood warning", "Jewellery store robbed in Delhi",
                   "Thieves steal gold bars from bank vault in record heist")

    def test_market_gold_is_a_driver(self):
        for title in self.DRIVERS:
            self.assertEqual(gold_lens.driver_hit(title), "gold", title)

    def test_crime_medals_and_names_are_not(self):
        for title in self.NOT_DRIVERS:
            self.assertNotEqual(gold_lens.driver_hit(title), "gold", title)


# ---------------------------------------------------------------- reports
class Reports(InTempDir):
    def test_four_arm_replay_separates_variability_drift_and_quality(self):
        items = [dict(head(f"Story {n}", 3, n), _old=old, _set="analysed", source="R")
                 for n, old in enumerate([8, 7, 7, 9, 5, 6, 8, 7, 2, 4])]
        items[0]["title"] = HORMUZ
        b48 = [8, 7, 7, 9, 5, 6, 8, 7, 0, 4]
        b48_again = [8, 6, 7, 9, 5, 6, 8, 7, 0, 4]          # one crossing: Gemini's own variability
        combined = [8, 4, 4, 4, 5, 6, 8, 7, 0, 4]           # three crossings against both
        def entries(scores):
            return [{"id": n, "score": s} if s >= 4 else None for n, s in enumerate(scores)]
        gold = [{"id": 0, "g": "C", "gs": 2, "x": "shipping only"}, {"id": 1, "g": "B", "gs": 6}, None,
                {"id": 3, "g": "Banana", "gs": 2}, {"id": 4, "g": "A", "gs": 8, "p": "gold"},
                {"id": 5, "g": "U", "gs": 9}, {"id": 6, "g": "C", "gs": 1, "x": "company news"},
                {"id": 7, "g": "C", "gs": 2, "x": "r", "change": "official"}, {"id": 8, "g": "C", "gs": 1, "x": "x"},
                {"id": 9, "g": "B", "gs": 5}]
        arms = {"a": entries(b48), "b": entries(b48_again), "c": entries(combined), "d": gold}
        report = gold_replay.replay_report(items, arms, T, nm.NEW_STORY_ALERT)
        self.assertEqual(report["variability"]["a_vs_b"]["crossed"], 1)
        self.assertEqual(report["drift"]["a_vs_c"]["crossed"], 3)
        self.assertAlmostEqual(report["drift"]["excess_over_noise"], 0.15, places=3)  # (0.3 + 0.2) / 2 - 0.1
        cats = {name: block["n"] for name, block in report["categories"].items()}
        self.assertEqual(cats["protected_overrides"], 2)          # Hormuz C (safety net) + material change
        self.assertEqual(cats["relevant_but_downgraded"], 1)
        self.assertEqual(cats["omitted_by_new_scorer"], 1)
        self.assertEqual(cats["malformed"], 1)
        self.assertEqual(cats["potential_rescues"], 2)
        self.assertEqual(cats["confirmed_irrelevant_exclusions"], 1)
        self.assertGreaterEqual(report["protected_misses"]["n"], 1)
        self.assertIn("raw", report["categories"]["malformed"]["rows"][0])
        self.assertTrue(report["uncontrolled"])

    def test_frozen_set_is_bounded_and_ordered(self):
        history = [{"t": "2026-12-17T00:59:00+00:00", "title": "b", "score": 8},
                   {"t": "2026-12-17T01:02:00+00:00", "title": "after the freeze", "score": 8},
                   {"t": "2026-12-12T01:00:00+00:00", "title": "a", "score": 7, "source": "price"},
                   {"t": "2026-12-11T01:00:00+00:00", "title": "a", "score": 7}]
        items = gold_replay.frozen_set(history, [{"t": "2026-12-12T00:00:00+00:00", "title": "n", "score": 5}])
        self.assertEqual([i["title"] for i in items], ["a", "n", "b"])

    def test_shadow_report_audits_isolation_discovery_and_budget(self):
        entries = [{"t": "2026-12-17T10:00+00:00", "pub": "2026-12-17T09:50+00:00", "title": HORMUZ,
                    "verdict": "downgraded", "lag": 10, "path_old": "now", "path_new": "now"},
                   {"t": "2026-12-17T10:00+00:00", "title": "x", "verdict": "omitted"}]
        counters = {"2026-12-17": {"shadow.calls": 3, "shadow.failed": 1, "discovery.extra_scored": 12,
                                   "discovery.extra_alerts": 1, "budget.extra_calls": 40, "score.failed": 2}}
        history = [{"t": "2026-12-17T10:02:00+00:00", "title": HORMUZ}]
        report = gold_replay.shadow_report(entries, counters, history)
        self.assertEqual(report["analysis_latency_min"]["median"], 12.0)
        self.assertEqual(report["categories"]["failed_requests"]["n"], 3)
        self.assertEqual(report["production_isolation"]["shadow_calls"], 3)
        self.assertEqual(report["discovery_audit"]["extra_alerts"], 1)
        self.assertEqual(report["budget_audit"]["extra_calls"], 40)
        self.assertEqual(report["categories"]["omitted_by_new_scorer"]["n"], 1)


# ---------------------------------------------------------------- B49.1 fixes (unchanged)
class ProtectedLoophole(InTempDir):
    def test_hormuz_missing_protection_gs6_is_not_excluded(self):
        value, verdict, why = gold_lens.decide(9, info(9, g="B", gs=6, ch="oil haven"), HORMUZ, T)
        self.assertEqual((value, verdict), (9, "downgraded"), why)

    def test_hormuz_missing_protection_gs7_is_not_delayed(self):
        value, verdict, _ = gold_lens.decide(9, info(9, g="B", gs=7), HORMUZ, T)
        self.assertEqual(value, 9)
        self.assertEqual(gold_lens.path(value, T, nm.NEW_STORY_ALERT), "now")     # not "watch" (up to an hour later)

    def test_hormuz_incorrectly_low_irrelevant_is_kept_by_the_safety_net(self):
        value, verdict, why = gold_lens.decide(9, info(9, g="C", gs=2, x="regional shipping only"), HORMUZ, T)
        self.assertEqual((value, verdict), (9, "override"))
        self.assertIn("safety net", why)

    def test_material_change_protects_even_without_keywords(self):
        title = "Acme Corp confirms it will close all plants"                 # no protected words
        self.assertIsNone(gold_lens.protected_hit(title))
        value, verdict, _ = gold_lens.decide(8, info(8, g="C", gs=2, x="company news", change="official"), title, T)
        self.assertEqual((value, verdict), (8, "override"))

    def test_only_a_high_confidence_irrelevant_verdict_excludes(self):
        title = "Nvidia beats quarterly earnings estimates"
        self.assertEqual(gold_lens.decide(8, info(8, g="C", gs=2, x="company earnings"), title, T)[:2], (2, "exclude"))
        self.assertEqual(gold_lens.decide(8, info(8, g="C", gs=2), title, T)[:2], (8, "uncertain"))       # no reason
        self.assertEqual(gold_lens.decide(8, info(8, g="B", gs=2), title, T)[:2], (8, "downgraded"))      # relevant

    def test_keyword_matches_are_never_promoted(self):
        for g, gs in (("C", 2), ("B", 2), ("A", 1)):
            value, _, _ = gold_lens.decide(3, info(3, g=g, gs=gs, x="local"), "Attack on a shop in a small town", T)
            self.assertEqual(value, 3)

    def test_relevant_verdicts_still_rescue(self):
        self.assertEqual(gold_lens.decide(5, info(5, g="A", gs=8, ch="cb", p="gold"), "PBOC buys gold", T)[:2],
                         (8, "rescue"))

    def test_property_only_a_high_confidence_irrelevant_verdict_ever_lowers(self):
        """Every combination: a value below the old score only for exclude, and only under all its conditions."""
        titles = (HORMUZ, "Nvidia beats quarterly earnings estimates")
        grid = itertools.product(range(1, 11), ("A", "B", "C", "U", None, "Banana", "b"),
                                 (None, 0, 1, 2, 4, 5, 7, 9, 10, 11, "8", 7.5, True), (None, "energy", "banana"),
                                 (None, "why not"), (None, "oil"), (None, "escalation", "repeat"), titles, (True, False))
        checked = 0
        for old, g, gs, p, x, ch, change, title, protect in grid:
            gold_lens.PROTECT = protect
            item = info(old, g=g, gs=gs, p=p, x=x, ch=ch, change=change)
            item = {k: v for k, v in item.items() if v is not None}
            value, verdict, _ = gold_lens.decide(old, item, title, T)
            checked += 1
            if value < old:
                self.assertEqual(verdict, "exclude")
                self.assertTrue(old >= T and str(g).strip().upper() == "C" and x)
                self.assertLessEqual(gold_lens._score_value(gs), 4)
                self.assertTrue(p is None and ch is None and change != "escalation")
                self.assertFalse(protect and gold_lens.protected_hit(title))
            if verdict in ("malformed", "missing", "contradictory", "downgraded", "override"):
                self.assertEqual(value, old)
        self.assertGreater(checked, 100000)


class Validation(InTempDir):
    def test_exact_relevance_codes(self):
        self.assertEqual(gold_lens.check(info(g="Banana", gs=3))[1], "malformed")
        self.assertEqual(gold_lens.check(info(g="BB", gs=3))[1], "malformed")
        self.assertEqual(gold_lens.check(info(g=1, gs=3))[1], "malformed")
        self.assertEqual(gold_lens.check(info(g=" b ", gs=3))[0]["g"], "B")

    def test_score_values(self):
        for bad in (0, 11, 7.5, True, "8/10", "high", [8]):
            self.assertEqual(gold_lens.check(info(g="B", gs=bad))[1], "malformed", bad)
        for good, want in ((8, 8), (8.0, 8), ("8", 8), (" 10 ", 10), (1, 1)):
            self.assertEqual(gold_lens.check(info(g="B", gs=good))[0]["gs"], want)

    def test_partial_and_missing(self):
        self.assertEqual(gold_lens.check(info())[1], "missing")
        self.assertEqual(gold_lens.check(info(g="B"))[1], "malformed")
        self.assertEqual(gold_lens.check(info(gs=8))[1], "malformed")
        self.assertEqual(gold_lens.check("not an object")[1], "malformed")

    def test_contradictions(self):
        for extra in (dict(gs=8), dict(gs=2, ch="oil"), dict(gs=2, p="energy")):
            self.assertEqual(gold_lens.check(info(g="C", x="r", **dict({"gs": 2}, **extra)))[1], "contradictory")

    def test_unknown_protected_category_counts_as_protected(self):
        verdict, status, _ = gold_lens.check(info(g="B", gs=5, p="shipping", ch="oil banana"))
        self.assertEqual((status, verdict["p"], verdict["ch"]), ("ok", "other", ["oil"]))
        self.assertEqual(gold_lens.decide(9, info(9, g="B", gs=5, p="shipping"), "x", T)[:2], (9, "override"))

    def test_malformed_never_excludes_or_delays(self):
        for bad in (dict(g="Banana", gs=2), dict(g="C", gs=0), dict(g="C"), dict(g="C", gs=8, x="r"),
                    dict(g="C", gs=2, ch="oil", x="r")):
            value, verdict, _ = gold_lens.decide(9, info(9, **bad), "Nvidia earnings", T)
            self.assertEqual(value, 9, bad)
            self.assertIn(verdict, ("malformed", "contradictory", "missing"))


class Actuals(InTempDir):
    CPI = {"title": "CPI m/m", "country": "USD", "impact": "High", "forecast": "0.3%", "previous": "0.2%",
           "_when": datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc), "_id": "cpi"}
    NFP = {"title": "Non-Farm Employment Change", "country": "USD", "impact": "High", "forecast": "180K",
           "previous": "150K", "_when": datetime(2026, 12, 5, 13, 30, tzinfo=timezone.utc), "_id": "nfp"}

    def test_accepted(self):
        for line, event, want in (("0.4% | 2026-12-10 | bls.gov", self.CPI, "0.4%"),
                                  ("0.3% | 2026-12-10 | bls.gov", self.CPI, "0.3%"),      # = forecast: legitimate
                                  ("0.2% | 2026-12-10 | bls.gov", self.CPI, "0.2%"),      # = previous: legitimate
                                  ("-0.1% | 2026-12-10 | bls.gov", self.CPI, "-0.1%"),
                                  ("215,000 | 2026-12-05 | bls.gov", self.NFP, "215K"),
                                  ("215K jobs | 2026-12-05 | bls.gov", self.NFP, "215K")):
            self.assertEqual(na.verify_actual(line, event)[0], want, line)

    def test_rejected(self):
        for line in ("0.4%",                                         # no date, no source
                     "0.4 | 2026-12-10 | bls.gov",                   # unit
                     "about 0.4% | 2026-12-10 | bls.gov",            # hedge
                     "0.3% (forecast 0.3%) | 2026-12-10 | bls.gov",  # forecast in the answer
                     "0.3%-0.4% | 2026-12-10 | bls.gov",             # a range
                     "40% | 2026-12-10 | bls.gov",                   # a scale slip
                     "0.4% | 2026-11-12 | bls.gov",                  # last month's release
                     "0.4% | 2026-12-10 | unknown"):                 # no source
            self.assertIsNone(na.verify_actual(line, self.CPI)[0], line)

    def test_a_rejected_line_is_a_paced_miss_with_its_reason(self):
        saved = na.gemini
        try:
            na.gemini = lambda prompt, grounded=True: "1: 0.4% | 2026-11-12 | bls.gov"
            record = {}
            self.assertEqual(na.web_actuals([self.CPI], record), {})
        finally:
            na.gemini = saved
        self.assertEqual(record["lookups"]["cpi"]["misses"], 1)
        self.assertIn("not this release", record["lookup_rejects"]["cpi"][0])

    def test_material_surprise(self):
        self.assertTrue(na.material_surprise(self.CPI, "0.5%"))
        self.assertTrue(na.material_surprise(self.CPI, "0.2%"))
        self.assertFalse(na.material_surprise(self.CPI, "0.3%"))
        self.assertTrue(na.material_surprise(self.NFP, "150K"))
        self.assertFalse(na.material_surprise(self.NFP, "178K"))
        self.assertFalse(na.material_surprise(dict(self.CPI, title="Some minor index", impact="Low"), "0.9%"))


class LateFigures(InTempDir):
    PATCHED = (("_free_actual", na), ("telegram", na), ("price_snapshot", na), ("data_hub", na), ("gemini_view", na),
               ("_log_to_history", na), ("send", na.push), ("find", na.mem), ("card", na.mem))

    def setUp(self):
        super().setUp()
        self._saved = [(name, owner, getattr(owner, name)) for name, owner in self.PATCHED]

    def tearDown(self):
        for name, owner, value in self._saved:
            setattr(owner, name, value)
        super().tearDown()

    VIEW = ("GOLD: {g} bias - x\nOIL: Neutral bias - x\nDOLLAR: Bullish bias - x\nSTORY: s\nOUTLOOK: o\nCHANGED: c\n"
            "CONFIDENCE: Medium - m\nWATCH: w")

    def group(self, late_value, gold_after="Bearish", ai_ok=True):
        sent, pushed, logged = [], [], []
        when = datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc)
        CLOCK[0] = when + timedelta(minutes=20)
        events = [dict(Actuals.CPI, _id="cpi"), dict(Actuals.CPI, title="CPI y/y", forecast="2.9%", previous="2.8%",
                                                     _id="yy")]
        group = na.ReleaseGroup(when, events, {})
        group.record.update(post=True, pending=["yy"], alert_id="A1",
                            actuals={"cpi": {"v": "0.3%", "src": na.FEED_SOURCE}})
        na._free_actual = lambda ev: (late_value, na.FEED_SOURCE) if ev["_id"] == "yy" else (None, None)
        na.telegram = lambda text, **k: sent.append(text)
        na.push.send = lambda *a, **k: pushed.append(k)
        na.price_snapshot = lambda t: {}
        na.data_hub = types.SimpleNamespace(context=lambda *a, **k: ("", [], []), attribution=lambda used: "")
        na.mem.find = lambda i: {"id": i, "view": self.VIEW.format(g="Bullish"), "bias": {"Gold": "up"}}
        na.mem.card = lambda r: {}
        na._log_to_history = lambda evs, vals, snap, text, gid: logged.append(text) or "A2"

        def view(prompt, **k):
            if not ai_ok:
                raise RuntimeError("quota")
            return self.VIEW.format(g=gold_after)
        na.gemini_view = view
        na._send_late_actuals(group)
        return group, sent, pushed, logged

    def test_material_late_surprise_is_reassessed_once(self):
        group, sent, pushed, logged = self.group("3.3%")
        self.assertTrue(group.record["reassessed"])
        self.assertIn("ANALYSIS (updated: late figures)", sent[0])
        self.assertTrue(logged[0])                                 # the reassessment is logged and graded
        self.assertEqual(len(pushed), 1)                           # the gold view changed: up -> down

    def test_no_push_when_the_gold_view_holds(self):
        _, _, pushed, _ = self.group("3.3%", gold_after="Bullish")
        self.assertEqual(pushed, [])

    def test_small_late_figure_keeps_the_data_only_update(self):
        group, sent, _, logged = self.group("2.9%")
        self.assertFalse(group.record.get("reassessed"))
        self.assertIn("late actuals", sent[0])
        self.assertEqual(logged, [""])

    def test_ai_failure_falls_back_to_the_data_only_update(self):
        group, sent, _, logged = self.group("3.3%", ai_ok=False)
        self.assertFalse(group.record.get("reassessed"))
        self.assertIn("late actuals", sent[0])


if __name__ == "__main__":
    unittest.main()
