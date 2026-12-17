"""
OFFLINE tests for the hourly macro engine (NEWS_ANALYSIS_MODE=hourly, macro_hourly.py): no network, no Gemini, no
Telegram, no push. Gemini is a stub that answers in the schema (or fails, on purpose). Run from the repo root:

    python -m unittest tests.test_hourly_offline -v

The numbered tests follow the 24 cases of the hourly-macro brief.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")
for name in [k for k in os.environ if k.startswith(("GOLD_", "MACRO_", "NEWS_ANALYSIS_MODE"))]:
    os.environ.pop(name)

import pandas as pd  # noqa: E402

CLOCK = [datetime(2026, 12, 17, 14, 5, tzinfo=timezone.utc)]


class _FlatTicker:
    def __init__(self, symbol):
        self.symbol = symbol

    def history(self, period="2d", interval="1m"):
        end = CLOCK[0] - timedelta(minutes=10)
        index = pd.date_range(end - timedelta(hours=48), end, freq="1min", tz="UTC")
        return pd.DataFrame({"Close": [100.0] * len(index)}, index=index)


sys.modules["yfinance"] = types.SimpleNamespace(Ticker=_FlatTicker, download=lambda *a, **k: pd.DataFrame())

import app_data  # noqa: E402
import bot_memory as mem  # noqa: E402
import chart_read  # noqa: E402
import daily_bias  # noqa: E402
import gemini_client  # noqa: E402
import gemini_usage  # noqa: E402
import macro_hourly as mh  # noqa: E402
import news_analysis as na  # noqa: E402
import news_monitor as nm  # noqa: E402

nm.now_utc = na.now_utc = lambda: CLOCK[0]
mem_now = mem.datetime if hasattr(mem, "datetime") else None


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def raw(title, minutes_ago=5, source="Reuters", link=""):
    return {"source": source, "title": title, "link": link, "pub": CLOCK[0] - timedelta(minutes=minutes_ago)}


SNAP = {"Gold": {"now": 3700.0, "chg_24h_pct": 0.4, "since_event_pct": 0.1, "unit": "%"},
        "Oil (WTI)": {"now": 70.0, "chg_24h_pct": -1.0, "since_event_pct": -0.2, "unit": "%"},
        "DXY": {"now": 99.0, "chg_24h_pct": -0.1, "since_event_pct": 0.0, "unit": "%"},
        "US10Y": {"error": "offline"}}


class Gemini:
    """The stub: answers in the schema from the prompt's own story groups, or fails as told. Counts every call."""

    def __init__(self, fail=None, label="Bullish"):
        self.calls, self.prompts, self.fail, self.label = 0, [], fail, label

    def __call__(self, prompt, **extra):
        self.calls += 1
        self.prompts.append(prompt)
        assert "schema" in extra, "the macro read must ask for JSON in the schema"
        if self.fail == "timeout":
            raise TimeoutError("read timed out")
        if self.fail == "invalid":
            return "GOLD is up, I think"
        if self.fail == "missing":
            return json.dumps({"theme": "x", "gold": {"label": "Up a lot", "why": "?"}})
        groups = sorted({line.split(" ")[0] for line in prompt.splitlines() if line.startswith("C") and " (" in line})
        answer = {"theme": "Rates and the dollar lead gold", "story": "The dollar eased. Gold held its bid.",
                  "drivers": "dominant - softer dollar; against - none clear", "outlook": "Leans up into US data.",
                  "changed": "First read", "confidence": "Medium", "confidence_why": "prices agree, thin news",
                  "watch": "A hot CPI print", "invalidation": "Gold back below 3,650", "check": "Gold +0.1% in the window.",
                  "stories": [{"id": "new", "title": "Hormuz shipping", "status": "open",
                               "new_fact": "Tanker traffic halted", "read": "supply risk for oil", "groups": groups[:2]}],
                  "relevant": [{"c": g, "score": 8, "note": "supply risk"} for g in groups[:1]]}
        for key, _ in mh.VIEW_KEYS:
            answer[key.lower()] = {"label": self.label, "why": "softer dollar"}
        return json.dumps(answer)


class Base(unittest.TestCase):
    """Each test runs in its own empty folder, with the hourly mode on and the clock at 14:05 UTC."""

    def setUp(self):
        self.old_cwd = os.getcwd()
        self.dir = tempfile.mkdtemp()
        os.chdir(self.dir)
        CLOCK[0] = datetime(2026, 12, 17, 14, 5, tzinfo=timezone.utc)
        self.old_mode = mh.MODE
        mh.MODE = "hourly"

    def tearDown(self):
        mh.MODE = self.old_mode
        os.chdir(self.old_cwd)
        shutil.rmtree(self.dir, ignore_errors=True)

    def step(self, state, gemini, records=(), now=None):
        return mh.step(state, list(records), gemini, lambda t: SNAP, now=now or CLOCK[0],
                       trend_fn=lambda: ["Gold 1d +0.4%"], coming_fn=lambda now: [], feedback_fn=lambda now, b: "",
                       setting_fn=lambda records, now: [])

    def fresh(self, titles, minutes_ago=50):
        state = mh.blank()
        state["slot"]["done"] = "2026-12-17T12"          # running in hourly mode before this hour
        mh.collect(state, [raw(t, minutes_ago) for t in titles], CLOCK[0] - timedelta(minutes=minutes_ago - 2))
        return state


RELEASE = {"id": "scheduled|2026-12-17T14:30:00+00:00|CPI m/m", "kind": "scheduled", "t": "2026-12-17T14:30:00+00:00",
           "title": "CPI m/m", "actual": "0.4%", "forecast": "0.3%", "previous": "0.2%", "group": "G-1430",
           "bias": {}, "strength": {}, "ref": {}, "reaction": {}}


class Collection(Base):
    def test_01_collection_uses_no_ai(self):
        """A monitor run in hourly mode with no slot due: headlines are buffered and nothing calls Gemini."""
        calls = []
        old = (gemini_client.generate, nm.raw_headlines, nm.detect_shocks, chart_read.watch, nm.score)
        state = mh.blank()
        state["slot"]["done"] = mh._slot(CLOCK[0] - timedelta(hours=1))      # this hour's read already made
        state["last_ok"] = mh._iso(CLOCK[0] - timedelta(minutes=4))
        mh.STATE.write_text(json.dumps(state))
        try:
            gemini_client.generate = lambda *a, **k: calls.append(a) or "x"
            nm.raw_headlines = lambda: [raw("Iran says it closed the Strait of Hormuz to tankers"),
                                        raw("Gold climbs as dollar slips before CPI")]
            nm.detect_shocks = lambda state: []
            nm.score = lambda *a, **k: self.fail("headline scoring must not run in hourly mode")
            chart_read.watch = lambda *a, **k: None
            nm.main()
        finally:
            gemini_client.generate, nm.raw_headlines, nm.detect_shocks, chart_read.watch, nm.score = old
        self.assertEqual(calls, [])
        saved = mh.load()
        self.assertEqual(len([i for i in saved["buffer"] if i["status"] == "pending"]), 2)

    def test_02_exact_duplicates(self):
        state = mh.blank()
        stats = mh.collect(state, [raw("Fed's Powell says rates stay high - Reuters"),
                                   raw("Fed's Powell says rates stay high - CNBC", source="CNBC"),
                                   raw("Fed's Powell says rates stay high - Reuters")], CLOCK[0])
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(stats["exact"], 2)
        self.assertIn("CNBC", state["buffer"][0]["srcs"])

    def test_02b_same_url(self):
        state = mh.blank()
        mh.collect(state, [raw("Oil jumps on supply fears", link="https://x.com/a?utm_source=rss")], CLOCK[0])
        stats = mh.collect(state, [raw("Oil prices jump on new supply fears", link="https://x.com/a")], CLOCK[0])
        self.assertEqual(stats["url"], 1)

    def test_03_similar_headlines_merge(self):
        state = mh.blank()
        stats = mh.collect(state, [raw("Gold rises as the dollar weakens - Reuters"),
                                   raw("Gold rises as dollar weakens - Bloomberg", source="Bloomberg")], CLOCK[0])
        self.assertEqual((stats["kept"], stats["near"]), (1, 1))
        self.assertEqual(state["buffer"][0]["dups"], 1)

    def test_04_material_differences_are_kept(self):
        pairs = [("Fed holds rates at 4.5% in December", "Fed holds rates at 4.25% in December"),
                 ("Iran says Strait of Hormuz closed to shipping", "Iran says Strait of Hormuz reopened to shipping"),
                 ("Iran closes Strait of Hormuz to tankers", "Iran denies it closes Strait of Hormuz to tankers"),
                 ("US sanctions Russian oil exports", "US lifts sanctions on Russian oil exports"),
                 ("Drone strike hits tanker near Basra", "Drone strike hits tanker near Fujairah"),
                 ("Israel and Hamas agree ceasefire talks", "Israel and Hamas ceasefire talks collapse after strike")]
        for a, b in pairs:
            state = mh.blank()
            stats = mh.collect(state, [raw(a), raw(b)], CLOCK[0])
            self.assertEqual(stats["kept"], 2, (a, b))
            self.assertIsNotNone(mh.material_difference(a, b), (a, b))

    def test_05_protected_geopolitical_kept_and_first(self):
        state = mh.blank()
        filler = [raw(f"Local council approves budget item {n} for parks", 50) for n in range(200)]
        mh.collect(state, filler + [raw("Missile strike hits oil tanker in the Strait of Hormuz", 40)],
                   CLOCK[0] - timedelta(minutes=30))
        hormuz = [i for i in state["buffer"] if "Hormuz" in i["title"]]
        self.assertEqual(len(hormuz), 1)
        self.assertIsNotNone(hormuz[0]["protect"])
        taken, held, _ = mh.batch_items(state, CLOCK[0], "hourly")
        self.assertIn(hormuz[0], taken)
        self.assertEqual(len(taken) + len(held), 201)            # nothing dropped

    def test_06_persistence_across_runs(self):
        state = self.fresh(["Oil surges as OPEC cuts output", "Gold steady ahead of Fed"])
        mh.save(state, CLOCK[0])
        again = mh.load()
        self.assertEqual([i["id"] for i in again["buffer"]], [i["id"] for i in state["buffer"]])
        stats = mh.collect(again, [raw("Oil surges as OPEC cuts output")], CLOCK[0])
        self.assertEqual(stats["exact"], 1)
        # a corrupt state file is moved aside, never silently overwritten
        mh.STATE.write_text("{not json")
        fresh = mh.load()
        self.assertEqual(fresh["buffer"], [])
        self.assertTrue(Path("macro_state.json.bad").exists())


class Scheduling(Base):
    def test_07_one_call_per_hour_slot(self):
        state = self.fresh(["Oil surges as OPEC cuts output"])
        gemini = Gemini()
        for minute in (5, 15, 25, 45, 55):
            CLOCK[0] = datetime(2026, 12, 17, 14, minute, tzinfo=timezone.utc)
            self.step(state, gemini)
        self.assertEqual(gemini.calls, 1)
        stored = json.loads(daily_bias.STORE.read_text())
        self.assertEqual((stored["mode"], stored["trigger"]), ("hourly", "hourly"))
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))

    def test_08_duplicate_invocation(self):
        state = self.fresh(["Oil surges as OPEC cuts output"])
        gemini = Gemini()
        self.step(state, gemini)
        mh.save(state, CLOCK[0])
        self.step(mh.load(), gemini)                              # the same slot invoked again (fallback cron)
        self.assertEqual(gemini.calls, 1)

    def test_08b_lost_save_repeats_never_loses(self):
        """The documented limit: a run whose state never got saved is repeated - at least once, nothing lost."""
        state = self.fresh(["Oil surges as OPEC cuts output"])
        mh.save(state, CLOCK[0])
        gemini = Gemini()
        self.step(mh.load(), gemini)                              # its save is lost
        again = mh.load()
        self.step(again, gemini)
        self.assertEqual(gemini.calls, 2)
        self.assertTrue(all(i["status"] == "processed" for i in again["buffer"]))

    def test_09_missed_runs_read_once(self):
        state = self.fresh(["Oil surges as OPEC cuts output"], minutes_ago=280)
        state["slot"]["done"] = "2026-12-17T09"
        CLOCK[0] = datetime(2026, 12, 17, 14, 20, tzinfo=timezone.utc)
        gemini = Gemini()
        report = self.step(state, gemini)
        self.step(state, gemini, now=CLOCK[0] + timedelta(minutes=10))
        self.assertEqual(gemini.calls, 1)
        self.assertEqual(state["slot"]["done"], "2026-12-17T13")
        self.assertTrue(any("slots in one read" in r for r in report["reasons"]))

    def test_10_timeout_and_invalid_output_keep_previous_view(self):
        for fail in ("timeout", "invalid", "missing"):
            with self.subTest(fail=fail):
                daily_bias.STORE.write_text(json.dumps({"built": "2026-12-17T13:02:00+00:00", "bias": {"Gold": "up"}, "mode": "hourly"}))
                before = daily_bias.STORE.read_text()
                state = self.fresh(["Oil surges as OPEC cuts output"])
                gemini = Gemini(fail=fail)
                self.step(state, gemini)
                self.step(state, gemini, now=CLOCK[0] + timedelta(minutes=10))     # no retry inside RETRY_GAP
                self.assertEqual(gemini.calls, 1)
                self.assertEqual(daily_bias.STORE.read_text(), before)
                self.assertTrue(all(i["status"] == "pending" for i in state["buffer"]))
                self.assertEqual(state["failures"][-1]["trigger"], "hourly")

    def test_11_failed_batch_recovery(self):
        state = self.fresh(["Oil surges as OPEC cuts output"])
        self.step(state, Gemini(fail="timeout"))
        good = Gemini()
        self.step(state, good, now=CLOCK[0] + timedelta(minutes=21))                # the one retry
        self.assertEqual(good.calls, 1)
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))
        self.assertIn("macro retry", gemini_usage.PURPOSES.values())
        # two failures: the slot is given up, its headlines wait for the next hour, nothing is lost
        state = self.fresh(["Gold slides as yields jump"])
        bad = Gemini(fail="timeout")
        self.step(state, bad)
        self.step(state, bad, now=CLOCK[0] + timedelta(minutes=21))
        self.step(state, bad, now=CLOCK[0] + timedelta(minutes=45))
        self.assertEqual(bad.calls, 2)
        self.assertTrue(all(i["status"] == "pending" for i in state["buffer"]))
        good = Gemini()
        self.step(state, good, now=CLOCK[0] + timedelta(hours=1))
        self.assertEqual(good.calls, 1)
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))


class Releases(Base):
    def test_12_release_reads_at_once(self):
        state = self.fresh(["Gold steady ahead of CPI"])
        self.step(state, Gemini())                                   # the 13:00-14:00 read
        CLOCK[0] = datetime(2026, 12, 17, 14, 32, tzinfo=timezone.utc)
        mh.collect(state, [raw("Oil slips on demand worries", 2)], CLOCK[0])
        gemini = Gemini()
        self.step(state, gemini, records=[RELEASE])
        self.assertEqual(gemini.calls, 1)
        self.assertIn("RELEASES JUST OUT", gemini.prompts[0])
        self.assertIn("actual 0.4% vs forecast 0.3%", gemini.prompts[0])
        stored = json.loads(daily_bias.STORE.read_text())
        self.assertEqual(stored["trigger"], "release")
        self.assertEqual(stored["release_exception"], {"groups": ["G-1430"]})
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))   # waiting news read with it

    def test_13_duplicate_release_notification(self):
        state = self.fresh(["Gold steady ahead of CPI"])
        self.step(state, Gemini())
        CLOCK[0] = datetime(2026, 12, 17, 14, 32, tzinfo=timezone.utc)
        second = dict(RELEASE, id="scheduled|2026-12-17T14:30:00+00:00|Core CPI m/m", title="Core CPI m/m")
        gemini = Gemini()
        self.step(state, gemini, records=[RELEASE, second])           # one group, one call
        self.step(state, gemini, records=[RELEASE, second], now=CLOCK[0] + timedelta(minutes=10))
        self.step(state, gemini, records=[RELEASE, RELEASE, second], now=CLOCK[0] + timedelta(minutes=20))
        self.assertEqual(gemini.calls, 1)

    def test_14_release_and_hour_together(self):
        state = self.fresh(["Gold steady ahead of CPI"])
        CLOCK[0] = datetime(2026, 12, 17, 14, 32, tzinfo=timezone.utc)
        gemini = Gemini()
        self.step(state, gemini, records=[RELEASE])
        self.step(state, gemini, records=[RELEASE], now=CLOCK[0] + timedelta(minutes=10))
        self.assertEqual(gemini.calls, 1)
        self.assertEqual(json.loads(daily_bias.STORE.read_text())["trigger"], "release+hourly")
        self.assertEqual(state["slot"]["done"], "2026-12-17T13")
        # the next hour, with nothing new, reuses the release read only when it is fresh; here it is 88 min old
        quiet = Gemini()
        self.step(state, quiet, records=[RELEASE], now=datetime(2026, 12, 17, 15, 2, tzinfo=timezone.utc))
        self.assertEqual(quiet.calls, 0)          # read at 14:32 is 30 min old: it stands

    def test_15_breaking_news_waits_for_the_hour(self):
        state = self.fresh(["Gold steady ahead of CPI"])
        self.step(state, Gemini())
        gemini = Gemini()
        for minute in (12, 22, 32, 42, 52):
            CLOCK[0] = datetime(2026, 12, 17, 14, minute, tzinfo=timezone.utc)
            mh.collect(state, [raw(f"Iran closes Strait of Hormuz, US strikes {minute} targets", 1)], CLOCK[0])
            self.step(state, gemini)
        self.assertEqual(gemini.calls, 0)
        self.step(state, gemini, now=datetime(2026, 12, 17, 15, 2, tzinfo=timezone.utc))
        self.assertEqual(gemini.calls, 1)
        self.assertEqual(sum("Iran closes Strait of Hormuz" in line for line in gemini.prompts[0].splitlines()), 5)

    def test_16_price_shocks_do_not_call(self):
        calls, pushes = [], []
        old = (nm.detect_shocks, nm.near_scheduled_event, nm.push.send, nm.telegram, gemini_client.generate)
        try:
            nm.detect_shocks = lambda state: [("Gold", 0.82)]
            nm.near_scheduled_event = lambda: False
            nm.push.send = lambda *a, **k: pushes.append((a, k))
            nm.telegram = lambda *a, **k: None
            gemini_client.generate = lambda *a, **k: calls.append(a)
            state = {"shock": {}, "rings": []}
            macro = mh.blank()
            self.assertTrue(nm.scan_price_shocks_hourly(state, macro))
        finally:
            nm.detect_shocks, nm.near_scheduled_event, nm.push.send, nm.telegram, gemini_client.generate = old
        self.assertEqual(calls, [])
        self.assertIn("Price shock: Gold +0.82% in 15 min", macro["buffer"][0]["title"])
        self.assertNotIn("bias", pushes[0][1])


class Compatibility(Base):
    def test_17_technical_runs_whatever_the_macro_read_does(self):
        watched = []
        old = (gemini_client.generate, nm.raw_headlines, nm.detect_shocks, chart_read.watch)
        state = self.fresh(["Oil surges as OPEC cuts output"])
        mh.save(state, CLOCK[0])
        try:
            def boom(*a, **k):
                raise RuntimeError("Gemini down")
            gemini_client.generate = boom
            nm.raw_headlines = lambda: []
            nm.detect_shocks = lambda state: []
            chart_read.watch = lambda *a, **k: watched.append(k.get("deadline"))
            nm.main()
        finally:
            gemini_client.generate, nm.raw_headlines, nm.detect_shocks, chart_read.watch = old
        self.assertEqual(len(watched), 1)
        self.assertEqual(mh.load()["failures"][-1]["trigger"], "hourly")
        try:   # the technical engine itself is untouched by this build
            base = subprocess.run(["git", "-C", ROOT, "show", "ceae642:chart_read.py"], capture_output=True, check=True).stdout
            self.assertEqual(hashlib.md5(base).hexdigest(), hashlib.md5(Path(ROOT, "chart_read.py").read_bytes()).hexdigest())
        except (subprocess.CalledProcessError, FileNotFoundError):
            self.skipTest("git history not available")

    def test_18_dashboard(self):
        state = self.fresh(["Oil surges as OPEC cuts output", "Gold steady ahead of Fed"])
        self.step(state, Gemini())
        mh.collect(state, [raw("Dollar slips as yields ease", 2)], CLOCK[0])
        mh.save(state, CLOCK[0])
        view = app_data.day_view([], now=CLOCK[0])                 # no alerts at all: the hourly view still shows
        self.assertEqual(view["mode"], "hourly")
        self.assertEqual(view["views"]["Gold"]["bias"], "up")
        self.assertIn("the hourly read of 2 headlines", view["set_by"])
        self.assertFalse(view["stale"])
        feed = app_data.noted(now=CLOCK[0])
        self.assertTrue(all("bias" not in e for e in feed))
        notes = {e["title"]: e["note"] for e in feed}
        self.assertTrue(notes["Dollar slips as yields ease"].startswith("waiting for the"))
        self.assertTrue(any(n.startswith("weighed in the") for n in notes.values()))
        self.assertTrue(app_data._stale({"built": mh._iso(CLOCK[0] - timedelta(hours=3))}, CLOCK[0]))
        mh.MODE = "legacy"          # after a rollback the hourly view shows until legacy writes its own
        self.assertEqual(app_data.day_view([], now=CLOCK[0])["mode"], "hourly")
        stored = json.loads(daily_bias.STORE.read_text())
        stored.pop("mode")
        daily_bias.STORE.write_text(json.dumps(stored))
        self.assertIsNone(app_data.day_view([], now=CLOCK[0]))      # legacy view, no alerts: as before

    def test_19_paperlab_files_untouched(self):
        for name, body in (("chart_read.json", '{"a": 1}'), ("chart_watch.json", '{"b": 2}')):
            Path(name).write_text(body)
        Path("market_state").mkdir()
        Path("market_state/GOLD.json").write_text('{"c": 3}')
        before = {p: p.read_bytes() for p in Path(".").rglob("*") if p.is_file()}
        state = self.fresh(["Oil surges as OPEC cuts output"])
        self.step(state, Gemini())
        mh.save(state, CLOCK[0])
        after = {p: p.read_bytes() for p in Path(".").rglob("*") if p.is_file()}
        changed = {str(p) for p in after if before.get(p) != after[p]}
        self.assertEqual(changed, {"daily_bias.json", "daily_bias_log.json", "macro_state.json", "news_log.json"})

    def test_20_history_intact(self):
        old_log = [{"id": "day|2026-12-16T10:00:00+00:00", "t": "2026-12-16T10:00:00+00:00", "bias": {"Gold": "down"},
                    "ref": {"Gold": 3600}, "out": {"1h": {"Gold": 0.1}}}]
        daily_bias.LOG.write_text(json.dumps(old_log))
        hist = [dict(RELEASE, id="scheduled|old", t="2026-12-15T13:30:00+00:00", bias={"Gold": "up"})]
        Path("history_scheduled.json").write_text(json.dumps(hist))
        Path("history_breaking.json").write_text("[]")
        state = self.fresh(["Oil surges as OPEC cuts output"])
        self.step(state, Gemini(), records=mem._records())
        log_now = json.loads(daily_bias.LOG.read_text())
        self.assertEqual(log_now[0], old_log[0])
        self.assertEqual(len(log_now), 2)
        self.assertEqual(json.loads(Path("history_scheduled.json").read_text()), hist)
        self.assertEqual(json.loads(Path("history_breaking.json").read_text()), [])

    def test_21_legacy_mode_unchanged(self):
        mh.MODE = "legacy"
        ran = []
        old = (nm.scan_headlines, nm.scan_price_shocks, daily_bias.refresh, chart_read.watch, nm.shadow_step, nm.macro_step)
        try:
            nm.scan_headlines = lambda state: ran.append("scan") or False
            nm.scan_price_shocks = lambda state: ran.append("shocks") or False
            daily_bias.refresh = lambda *a, **k: ran.append("day view") or False
            chart_read.watch = lambda *a, **k: ran.append("technical")
            nm.shadow_step = lambda state, started: ran.append("shadow") or False
            nm.macro_step = lambda *a: self.fail("the hourly engine must not run in legacy mode")
            nm.main()
        finally:
            (nm.scan_headlines, nm.scan_price_shocks, daily_bias.refresh, chart_read.watch, nm.shadow_step,
             nm.macro_step) = old
        self.assertEqual(ran, ["scan", "shocks", "day view", "technical", "shadow"])
        self.assertFalse(Path("macro_state.json").exists())

    def test_22_rollback_reads_the_hourly_view(self):
        state = self.fresh(["Oil surges as OPEC cuts output"])
        self.step(state, Gemini())
        stored = daily_bias.load()
        breaking = {"id": "breaking|x", "kind": "breaking", "t": mh._iso(CLOCK[0] + timedelta(minutes=5)),
                    "title": "Iran closes Hormuz", "bias": {"Gold": "up", "Oil (WTI)": "up", "DXY": "flat"},
                    "strength": {}, "score": 9, "reaction": {}}
        later = CLOCK[0] + timedelta(minutes=6)
        why = []
        self.assertTrue(daily_bias.due([breaking], stored, later, why))      # legacy picks up after the hourly view
        self.assertIn("THE BACKDROP", daily_bias.prompt([breaking], SNAP, stored))
        self.assertIsNotNone(chart_read.macro_view(later, stored=stored))     # technical reads it as before


class Capacity(Base):
    def test_23_burst_over_capacity(self):
        state = mh.blank()
        state["slot"]["done"] = "2026-12-17T12"
        titles = [f"Tanker {n} reports delay at port number {n}" for n in range(400)]
        mh.collect(state, [raw(t, 50) for t in titles], CLOCK[0] - timedelta(minutes=48))
        self.assertEqual(len(state["buffer"]), 400)
        gemini = Gemini()
        self.step(state, gemini)
        done = [i for i in state["buffer"] if i["status"] == "processed"]
        held = [i for i in state["buffer"] if i["status"] == "pending"]
        self.assertEqual((len(done), len(held)), (mh.MAX_LINES, 400 - mh.MAX_LINES))
        self.assertTrue(all(i["carried"] == 1 for i in held))
        self.assertIn(f"{400 - mh.MAX_LINES} more headlines are held", gemini.prompts[0])
        stored = json.loads(daily_bias.STORE.read_text())
        self.assertEqual(stored["batch"]["held"], 400 - mh.MAX_LINES)
        for hour in (15, 16):
            self.step(state, gemini, now=datetime(2026, 12, 17, hour, 2, tzinfo=timezone.utc))
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))   # none lost

    def test_23b_waiting_headlines_go_first(self):
        state = mh.blank()
        mh.collect(state, [raw("Council votes on park budget", 230)], CLOCK[0] - timedelta(hours=3, minutes=50))
        mh.collect(state, [raw(f"Missile strike number {n} on tanker", 30) for n in range(300)], CLOCK[0] - timedelta(minutes=28))
        taken, _, _ = mh.batch_items(state, CLOCK[0], "hourly")
        self.assertEqual(taken[0]["title"], "Council votes on park budget")

    def test_24_usage_counts_retries(self):
        class Response:
            def __init__(self, status, body):
                self.status_code, self._body, self.text = status, body, json.dumps(body)

            def json(self):
                return self._body

        ok_body = {"candidates": [{"content": {"parts": [{"text": Gemini()("C1 (1 headline):", schema=1)}]}}],
                   "usageMetadata": {"promptTokenCount": 9000, "candidatesTokenCount": 900, "thoughtsTokenCount": 3000}}
        replies = [Response(503, {}), Response(200, ok_body)]
        old = (gemini_client.requests.post, gemini_client.choose, gemini_client.time.sleep)
        gemini_usage._calls.clear()
        try:
            gemini_client.requests.post = lambda *a, **k: replies.pop(0)
            gemini_client.choose = lambda role, skipped=(): "gemini-3.8-flash"
            gemini_client.time.sleep = lambda s: None
            ask = lambda prompt, **extra: gemini_client.generate(prompt, role="analysis", grounded=False, **extra)
            mh.parse(mh._hourly_call(ask, "prompt"))
        finally:
            gemini_client.requests.post, gemini_client.choose, gemini_client.time.sleep = old
        entry = gemini_usage._calls[-1]
        gemini_usage._calls.clear()
        self.assertEqual(entry["purpose"], "hourly macro")
        self.assertEqual(entry["attempts"], 2)                     # two API requests, one billed answer
        self.assertEqual((entry["prompt"], entry["thinking"]), (9000, 3000))
        self.assertGreater(entry["usd"], 0)



class GoLive(Base):
    def test_25_first_run_collects_then_reads_after_the_hour(self):
        state = mh.blank()
        mh.collect(state, [raw("Oil surges as OPEC cuts output", 3)], CLOCK[0])
        gemini = Gemini()
        report = self.step(state, gemini)
        self.assertEqual(gemini.calls, 0)
        self.assertTrue(any("first run" in r for r in report["reasons"]))
        self.step(state, gemini, now=datetime(2026, 12, 17, 15, 3, tzinfo=timezone.utc))
        self.assertEqual(gemini.calls, 1)
        self.assertTrue(all(i["status"] == "processed" for i in state["buffer"]))

    def test_25b_first_run_still_reads_a_release(self):
        state = mh.blank()
        CLOCK[0] = datetime(2026, 12, 17, 14, 32, tzinfo=timezone.utc)
        gemini = Gemini()
        self.step(state, gemini, records=[RELEASE])
        self.assertEqual(gemini.calls, 1)

    def test_26_recaps_get_the_hourly_reads(self):
        import monthly_recap
        state = self.fresh(["Oil surges as OPEC cuts output"])
        self.step(state, Gemini())
        self.step(state, Gemini(), now=CLOCK[0] + timedelta(hours=1))
        start, end = CLOCK[0] - timedelta(days=7), CLOCK[0] + timedelta(hours=2)
        lines, total = monthly_recap._news([], start=start, end=end)
        self.assertEqual(total, 0)
        self.assertEqual(len(lines), 1)                         # one theme, two reads
        self.assertIn("hourly macro read: Rates and the dollar lead gold", lines[0])
        self.assertIn("2 hourly reads", lines[0])
        # legacy windows: no hourly entries, the same lines as before
        daily_bias.LOG.write_text(json.dumps([dict(e, mode=None) for e in json.loads(daily_bias.LOG.read_text())]))
        self.assertEqual(monthly_recap._news([], start=start, end=end), ([], 0))


if __name__ == "__main__":
    unittest.main()
