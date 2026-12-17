"""
OFFLINE regression tests for B49.1 (the independent review of B49): no network, no Gemini, no Telegram.
Run from the repo root:  python -m unittest tests.test_b49_offline -v

Each test names the review point it covers:
  1 protected-category loophole        2 malformed-verdict validation      3 upstream discovery coverage
  4 omitted protected developments     5 actual-value verification         6 replay and shadow reporting
The scorer is faked: these prove what the pipeline does with each verdict. Whether the real scorer gives good
verdicts is what the replay (Actions -> B49 gold replay) and the shadow log measure.
"""
import itertools
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")
for name in [k for k in os.environ if k.startswith(("GOLD_", "RELEASE_FILTER", "MONITOR_AI_BUDGET", "HEADLINES_PER_RUN"))]:
    os.environ.pop(name)                       # the defaults are under test
try:
    import yfinance  # noqa: F401
except ImportError:                            # imported by news_monitor, never called by these tests
    sys.modules["yfinance"] = types.SimpleNamespace(Ticker=None, download=None)

import gold_lens  # noqa: E402
import gold_replay  # noqa: E402
import news_analysis as na  # noqa: E402
import news_monitor as nm  # noqa: E402

CLOCK = [datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)]
nm.now_utc = na.now_utc = lambda: CLOCK[0]
HORMUZ = "Mines close Strait of Hormuz; tankers halted"
T = nm.THRESHOLD           # 7: watched; 8+ analysed at once


def info(score=9, **gold):
    return dict({"id": 0, "score": score, "topic": "t", "story": None, "new_fact": False, "change": None}, **gold)


def head(title, minutes_ago=3, n=0):
    return {"title": title, "source": "Reuters", "pub": CLOCK[0] - timedelta(minutes=minutes_ago), "h": f"h{n}{title}"}


class InTempDir(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(tempfile.mkdtemp())
        gold_lens.FILTER, gold_lens.PROTECT, gold_lens.SCORING, gold_lens.DISCOVERY = "shadow", True, True, True

    def tearDown(self):
        os.chdir(self._cwd)

    def shadow(self):
        if not os.path.exists("gold_shadow.jsonl"):
            return []
        with open("gold_shadow.jsonl") as handle:
            return [json.loads(line) for line in handle.read().splitlines()]


# ---------------------------------------------------------------- 1. protected-category loophole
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

    def test_end_to_end_hormuz_missing_protection_with_the_filter_on(self):
        gold_lens.FILTER = "on"
        state = {"stories": [], "seen": {}}
        h = head(HORMUZ)
        for gs in (6, 7):
            ranked = nm.gold_triage(state, [(9, info(9, g="B", gs=gs), h)], [h])
            self.assertEqual(ranked[0][0], 9)                                      # still a 9: analysed at once
            entry = self.shadow()[-1]
            self.assertEqual((entry["verdict"], entry["used"], entry["path_new"]), ("downgraded", 9, "now"))


# ---------------------------------------------------------------- 2. malformed-verdict validation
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


# ---------------------------------------------------------------- 3. upstream discovery coverage
class Discovery(InTempDir):
    AREAS = {
        "central bank gold": "PBOC adds to gold reserves for a 14th month",
        "ETF and institutional flows": "Bullion ETFs see biggest weekly outflow since March",
        "physical demand": "India's gold imports jump ahead of wedding season",
        "real yields": "US real yields climb to highest since 2008",
        "financial stress": "Regional bank collapse sparks contagion fears",
        "oil and shipping": "Tanker attacked near Bab al-Mandab",
        "global monetary policy": "Swiss National Bank cuts its policy rate",
    }

    def test_every_gold_driver_area_passes_the_filter_and_goes_first(self):
        for area, title in self.AREAS.items():
            self.assertIsNotNone(gold_lens.driver_hit(title), area)
            self.assertEqual(gold_lens.priority(title), 0, area)
        self.assertEqual(len(nm.GOLD_QUERIES), 5)
        self.assertTrue(all(q.endswith("when:1h") for q in nm.GOLD_QUERIES))

    def test_unrelated_headlines_are_not_pulled_in(self):
        for title in ("Local football final postponed", "Netflix renews a drama for a second season"):
            self.assertIsNone(gold_lens.driver_hit(title))
            self.assertEqual(gold_lens.priority(title), 2)

    def test_cap_takes_gold_drivers_first_and_keeps_feed_order(self):
        state = {"seen": {}}
        filler = [head(f"Celebrity story number {n}", 5, n) for n in range(50)]
        drivers = [head(f"Fed official {n} speaks on rates", 2, 100 + n) for n in range(10)]
        chosen = nm.cap_headlines(state, filler + drivers)
        self.assertEqual(len(chosen), nm.HEADLINES_PER_RUN)
        self.assertTrue(all(d in chosen for d in drivers))
        self.assertEqual(chosen, [item for item in filler + drivers if item in chosen])     # feed order kept
        self.assertEqual(len(state["deferred"]), 20)

    def test_no_starvation_a_waiting_headline_moves_up_each_run(self):
        state = {"seen": {}}
        old = head("Celebrity story that keeps waiting", 30, 999)
        taken = None
        for run in range(3):
            fresh = [head(f"Treasury yields story {run}-{n}", 1, n) for n in range(40)]        # 40 drivers a run
            if old in nm.cap_headlines(state, fresh + [old]):
                taken = run
                break
        self.assertEqual(taken, 2)            # cut twice, then promoted two tiers and taken (oldest first)

    def test_discovery_off_is_the_b48_cut(self):
        gold_lens.DISCOVERY = False
        items = [head(f"Story {n}", 5, n) for n in range(45)] + [head("Fed hikes", 1, 99)]
        self.assertEqual(nm.cap_headlines({"seen": {}}, items), items[:40])

    def test_a_gold_driver_that_ages_out_unscored_is_logged(self):
        state = {"seen": {}, "deferred": {"hx": {"t": nm._iso(CLOCK[0] - timedelta(minutes=90)), "n": 3, "p": 0,
                                               "title": "Fed emergency meeting called"}}}
        self.assertTrue(nm._age_out_deferred(state))
        self.assertEqual(self.shadow()[-1]["verdict"], "aged_out")
        self.assertEqual(state["deferred"], {})

    def test_budget_now_covers_the_whole_day(self):
        self.assertGreaterEqual(nm.AI_BUDGET_PER_DAY, 144)            # 6 runs an hour x 24
        self.assertEqual(nm.HEADLINES_PER_RUN, 40)
        with open(os.path.join(ROOT, ".github/workflows/news-monitor.yml")) as handle:
            yml = handle.read()
        for var in ("MONITOR_AI_BUDGET", "HEADLINES_PER_RUN", "GOLD_DISCOVERY", "GOLD_BASELINE", "GOLD_FILTER"):
            self.assertIn(f"${{{{ vars.{var} }}}}", yml)


# ---------------------------------------------------------------- 4. omitted protected developments
class Omissions(InTempDir):
    def items(self):
        return [head("Fed signals emergency meeting", 3, 1), head("Local football final postponed", 3, 2)]

    def test_gold_driver_headlines_must_get_an_explicit_verdict(self):
        items = self.items()
        prompt = nm._score_prompt([dict(items[0], _must=True), items[1]], {"stories": []})
        self.assertIn('0. ! [Reuters] Fed signals', prompt)
        self.assertIn('1. [Reuters] Local football', prompt)
        self.assertIn('marked "!"', prompt)
        self.assertEqual(gold_lens.must_list(items), {0})
        many = [head(f"Fed speaker {n}", 1, n) for n in range(15)]
        self.assertEqual(len(gold_lens.must_list(many)), gold_lens.MUST_LIST)

    def test_the_b48_prompt_has_no_marks_and_no_gold_fields(self):
        prompt = nm._score_prompt([dict(self.items()[0], _must=True)], {"stories": []}, gold=False)
        self.assertNotIn("!", prompt.split("Headlines:")[1])
        self.assertNotIn('"gs"', prompt)
        self.assertNotIn("GOLD", prompt)

    def test_omitted_once_is_judged_again_then_let_go(self):
        state = {"stories": [], "seen": {}}
        first = [dict(self.items()[0], _must=True)]
        nm.gold_triage(state, [], first)                    # the scorer left it out
        self.assertTrue(first[0].get("_retry"))             # scan_headlines will not mark it seen
        self.assertEqual(self.shadow()[-1]["verdict"], "omitted")
        second = [dict(self.items()[0], _must=True)]
        nm.gold_triage(state, [], second)
        self.assertFalse(second[0].get("_retry"))
        self.assertEqual(self.shadow()[-1]["verdict"], "omitted_twice")

    def test_the_run_leaves_an_omitted_driver_unseen_for_exactly_one_more_run(self):
        saved = nm.fresh_headlines
        try:
            nm.fresh_headlines = lambda st: [dict(self.items()[0])]
            nm.gemini_client.generate = lambda prompt, **k: "[]"          # the scorer lists nothing
            state = nm.load_state()
            key = self.items()[0]["h"]
            nm.scan_headlines(state)
            self.assertNotIn(key, state["seen"])                          # judged again next run
            nm.scan_headlines(state)
            self.assertIn(key, state["seen"])                             # omitted twice: let go
            self.assertEqual([e["verdict"] for e in self.shadow()], ["omitted", "omitted_twice"])
        finally:
            nm.fresh_headlines = saved

    def test_no_extra_gemini_call_for_a_keyword(self):
        calls = []
        nm.gemini_client.generate = lambda prompt, **k: calls.append(prompt) or "[]"
        nm.score([dict(h) for h in self.items()], {"stories": []})
        self.assertEqual(len(calls), 1)


# ---------------------------------------------------------------- 5. actual-value verification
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
        na.gemini = lambda prompt, grounded=True: "1: 0.4% | 2026-11-12 | bls.gov"
        record = {}
        self.assertEqual(na.web_actuals([self.CPI], record), {})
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


# ---------------------------------------------------------------- 6. replay and shadow reporting
class Reports(InTempDir):
    def test_replay_categories_are_separate_and_unlisted_is_not_irrelevant(self):
        def item(title, old, **extra):
            return dict({"title": title, "_old": old, "_set": "analysed", "_gold_call": "flat"}, **extra)
        rows = [(item("Nvidia earnings beat", 8), info(8, g="C", gs=2, x="company")),
                (item(HORMUZ, 9), info(9, g="B", gs=6)),
                (item(HORMUZ + " again", 9), info(9, g="C", gs=2, x="r")),
                (item("Odd report", 6), info(6, g="U", gs=8)),
                (item("Garbled", 8), info(8, g="Banana", gs=3)),
                (item("Fed hint", 5), info(5, g="A", gs=8, p="mon")),
                (item("Unlisted now", 7, _must=True), None),
                (item("Failed batch", 8, _failed=True), None)]
        report = gold_replay.replay_report(rows)
        counts = {name: block["n"] for name, block in report["categories"].items()}
        for name in ("confirmed_irrelevant_exclusions", "relevant_but_downgraded", "protected_overrides",
                     "malformed", "omitted_by_new_scorer", "failed_requests"):
            self.assertEqual(counts[name], 1, name)
        self.assertEqual(counts["potential_rescues"], 2)
        self.assertTrue(any(r.get("uncertain_rescue") for r in report["categories"]["potential_rescues"]["rows"]))
        self.assertEqual(report["latency"]["now->none"], 1)                  # the exclusion
        self.assertEqual(report["latency"]["watch->none"], 1)                # the omission, reported apart
        self.assertEqual(report["drift"]["n"], 6)

    def test_shadow_report_measures_analysis_latency(self):
        entries = [{"t": "2026-12-17T10:00+00:00", "pub": "2026-12-17T09:50+00:00", "title": HORMUZ, "verdict": "downgraded",
                    "lag": 10, "path_old": "now", "path_new": "now"}]
        entries += [{"t": "2026-12-17T10:00+00:00", "title": f"Left out {v}", "verdict": v}
                    for v in ("omitted", "omitted_twice", "unlisted", "aged_out")]
        history = [{"t": "2026-12-17T10:02:00+00:00", "title": HORMUZ}]
        report = gold_replay.shadow_report(entries, {"2026-12-17": {"score.failed": 2}}, history)
        self.assertEqual(report["analysis_latency_min"]["median"], 12.0)
        self.assertEqual(report["categories"]["relevant_but_downgraded"]["n"], 1)
        self.assertEqual(report["categories"]["failed_requests"]["n"], 2)
        self.assertEqual(report["categories"]["omitted_by_new_scorer"]["n"], 3)     # never counted as irrelevant
        self.assertEqual(report["categories"]["confirmed_irrelevant_exclusions"]["n"], 0)
        self.assertEqual(report["categories"]["never_scored_at_the_cap"]["n"], 1)

    def test_baseline_compares_with_the_b48_prompt_only_in_shadow(self):
        state = {"stories": [], "seen": {}, "b49": {}}
        gold_lens.BASELINE = True
        self.assertTrue(nm._baseline_due(state))
        gold_lens.FILTER = "on"
        self.assertFalse(nm._baseline_due(state))
        gold_lens.FILTER = "shadow"
        prompts = []
        nm.gemini_client.generate = lambda prompt, **k: prompts.append(prompt) or json.dumps(
            [{"id": 0, "score": 8}, {"id": 1, "score": 6}])
        items = [head(HORMUZ, 3, 1), head("Fed talk", 3, 2)]
        nm._baseline_sample(state, items, [(5, {"score": 5}, items[0])])
        self.assertNotIn('"gs"', prompts[0])
        verdicts = [(e["verdict"], e["b48"], e["b49"]) for e in self.shadow()]
        self.assertIn(("baseline", 8, 5), verdicts)            # crossed the alert bar between the prompts
        self.assertIn(("baseline", 6, None), verdicts)         # B48 kept it, the B49 prompt left it out
        self.assertFalse(nm._baseline_due(state))              # once an hour


if __name__ == "__main__":
    unittest.main()
