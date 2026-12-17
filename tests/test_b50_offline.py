"""
OFFLINE regression tests for B50 (technical monitoring: close timing, decisive bypass, reasons). No network, no
Gemini. Run from the repo root:  python -m unittest tests.test_b50_offline -v

The incident: 17 Dec 2026, 07:34:02 IST read (Gold neutral; pending: 15m close above 3,692.0; primary scenario
invalidated by a close above 3,695.8; "A 15m close above 3,695.8 turns view Bullish Slight"). The 07:30-07:45
candle closed 3,699.40. At the 07:52:16 check the 15m CHoCH up through 3,695.8 was held by the 20-minute gap
(18m14s since the read), the pending condition was not seen as met (candle-start rule) and the primary scenario
was not tracked; the view changed only at 08:03:16.

tests/fixtures/b50_incident_20261217.json keeps what is RECORDED (from the repo's files at the commits named
there: the read, its scenarios, pending conditions, the watch state, the detected CHoCH, and three 15m closes:
3,687.30, 3,699.40, 3,699.50) apart from what is SYNTHETIC (candle highs and lows, which the repo never stored:
made up around the recorded closes). detect() itself needs the full chart and is not run here: the events it
would emit from check_pending/track_expectations are built with its own key formats (checked against its source).
"""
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
try:
    import yfinance  # noqa: F401
except ImportError:
    sys.modules["yfinance"] = types.SimpleNamespace(Ticker=None, download=None)

import chart_read as cr  # noqa: E402

with open(os.path.join(ROOT, "tests", "fixtures", "b50_incident_20261217.json")) as _handle:
    FX = json.load(_handle)
REC = FX["recorded"]
T = lambda text: datetime.fromisoformat(text)
READ = T(REC["read_t"])                    # 02:04:02 UTC = 07:34:02 IST
CHECK = T(REC["check_t"])                  # 02:22:16 UTC = 07:52:16 IST


def bars(upto=None):
    """Synthetic OHLC (highs/lows made up) carrying the RECORDED closes."""
    out = [(T(t), h, l, c) for t, h, l, c in FX["synthetic"]["bars_15m"]]
    return [b for b in out if upto is None or b[0] + cr.QUARTER <= upto]


def chart(now, extra=()):
    """The parts of a chart read the planner and the evaluation use (completed candles up to `now`)."""
    b = bars(now) + [x for x in extra if x[0] + cr.QUARTER <= now]
    return {"recent": [(t, c) for t, _, _, c in b], "bars_15m": b, "price": b[-1][3], "t": b[-1][0],
            "atr1h": REC["atr1h"], "stale": False,
            # the fingerprint's inputs (trend, regime, protected swing, areas, liquidity): fixed, so it never changes
            "s4h": {"trend": "down"}, "s1h": {"trend": "down", "protected": None}, "regime": {}, "all_zones": [],
            "liquidity": []}


def state():
    st = {"last_read": json.loads(json.dumps(REC["last_read"])),
          "expectations": json.loads(json.dumps(REC["open_expectations"])), "theses": REC["theses"]}
    st["last_read"]["view_changes"], _ = cr.view_conditions(REC["call"], chart(READ), "Gold")
    return st


def detect_like(st, r, now):
    """The pending-met and expectation events detect() emits, with its own key formats (see test_key_formats)."""
    out = []
    last = st["last_read"]
    for item, result in cr.check_pending(last.get("pending"), last["t"], r["recent"], now):
        if result.startswith("MET"):
            out.append({"key": f"pending-{last['t']}-{item['condition'][:40]}", "tier": "significant",
                        "kind": "pending met", "what": f"pending condition met: {item['condition']}", "dir": None,
                        "t": r["t"].isoformat(), "level": item.get("level"), "bar": 15, "market": "GOLD",
                        "atr": REC["atr1h"]})
    old = {x["id"]: x for x in st["expectations"]}
    for x in cr.track_expectations(st["expectations"], r, now):
        if x["made"] != last["t"] or x.get("status") == old[x["id"]].get("status", "open"):
            continue
        lead = x["role"] == "primary"
        if x["status"] == "invalidated":
            out.append({"key": f"expect-{x['id']}-invalidated", "tier": "significant" if lead else "early",
                        "kind": "expectation failed", "what": f"the {x['role']} scenario was invalidated ({x['outcome']})",
                        "dir": None, "t": x["resolved"], "level": x.get("invalidation"), "bar": 15, "market": "GOLD",
                        "atr": REC["atr1h"]})
    return out


def choch():
    e = dict(REC["choch_event"])
    e.pop("first_seen", None)
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(tempfile.mkdtemp())

    def tearDown(self):
        os.chdir(self._cwd)


# ---------------------------------------------------------------- A: close timing
class CloseTiming(Base):
    def test_pending_met_on_the_candle_that_closed_after_the_read(self):
        st = state()
        result = dict((i["condition"], res) for i, res in
                      cr.check_pending(st["last_read"]["pending"], REC["read_t"], chart(CHECK)["recent"], CHECK))
        self.assertTrue(result["15m close above today Asia high"].startswith("MET at 7:45"), result)
        self.assertTrue(result["15m close below today Asia low"].startswith("not met"))

    def test_primary_invalidated_at_0745_not_fulfilled_later(self):
        exps = cr.track_expectations(state()["expectations"], chart(CHECK + timedelta(minutes=20)), CHECK + timedelta(minutes=20))
        primary = next(x for x in exps if x["id"] == f"{REC['read_t']}-0")
        self.assertEqual(primary["status"], "invalidated")
        self.assertIn("3,699.4", primary["outcome"])
        self.assertIn("7:45", primary["outcome"])
        self.assertIn("forming at the read", primary["straddle"])

    def test_intrabar_touch_in_the_straddling_candle_is_not_counted(self):
        x = {"id": "x", "made": "2026-12-17T02:04:02+00:00", "role": "alternative", "dir": "up", "horizon": "1H",
             "price": 3687.3, "objective": 3700.0, "invalidation": 3660.0, "invalidation_direction": "below"}
        out = cr.track_expectations([x], chart(T("2026-12-17T02:15:00+00:00")), T("2026-12-17T02:20:00+00:00"))[0]
        self.assertEqual(out.get("status", "open"), "open")           # 3,700.6 traded, but maybe before the read
        self.assertEqual(out.get("bars", 0), 0)                       # the horizon counts candles after the read

    def test_objective_and_invalidation_in_one_candle_is_ambiguous(self):
        x = {"id": "y", "made": "2026-12-17T02:15:00+00:00", "role": "primary", "dir": "flat", "horizon": "15m",
             "price": 3699.0, "objective": 3692.0, "invalidation": 3699.2, "invalidation_direction": "above"}
        out = cr.track_expectations([x], chart(T("2026-12-17T02:30:00+00:00")), T("2026-12-17T02:31:00+00:00"))[0]
        self.assertEqual(out["status"], "ambiguous")                  # 02:15 candle: low 3,691.8, close 3,699.5
        self.assertEqual(cr.assessment_result(out), "ambiguous")
        thesis = {"id": "t", "status": "active", "current_expectation": "y", "original_expectation": "y"}
        self.assertEqual(cr.close_theses([thesis], [out])[0]["status"], "ambiguous")

    def test_key_formats_match_detect(self):
        with open(cr.__file__) as handle:
            source = handle.read()
        self.assertIn('add(f"pending-{last[\'t\']}-{item[\'condition\'][:40]}", "significant", "pending met",', source)
        self.assertIn('add(f"expect-{x[\'id\']}-invalidated", "significant" if lead else "early", "expectation failed",',
                      source)


# ---------------------------------------------------------------- B: structured conditions and the bypass
class Decisive(Base):
    def test_structured_conditions_first_changes_view_validated(self):
        conditions, rejected = cr.view_conditions(REC["call"], chart(READ), "Gold")
        sources = {(c["level"], c["direction"]): c["source"] for c in conditions}
        self.assertEqual(sources[(3695.8, "above")], "primary invalidation")   # same level in changes_view: not repeated
        self.assertEqual(sources[(3692.0, "above")], "pending")
        self.assertEqual(sources[(3671.0, "below")], "pending")
        call = dict(REC["call"], changes_view="a close above 3,711.1 turns it Bullish; beyond 3,700.0 too", pending=[],
                    scenarios=[])
        conditions, rejected = cr.view_conditions(call, chart(READ), "Gold")
        self.assertEqual(conditions, [])                                        # 3,711.1 is in no fact here
        self.assertEqual(len(rejected), 2)

    def test_the_incident_is_read_at_0752_in_one_call(self):
        st = state()
        r = chart(CHECK)
        events = cr.mark_decisive(detect_like(st, r, CHECK) + [choch()], st, r)
        events += cr.decisive_events(st, r, CHECK, "GOLD")
        ws = json.loads(json.dumps(REC["watch"]))
        tier, chosen, avoided, events = cr.plan(events, ws, {"built": REC["read_t"]}, CHECK, True, r)
        self.assertEqual(tier, "decisive technical event")
        kinds = sorted(e["kind"] for e in chosen)
        self.assertEqual(kinds, ["15m shift", "expectation failed", "expectation failed", "pending met"])  # one read
        self.assertEqual({e.get("decisive") for e in chosen if e.get("decisive")},
                         {"pending condition met", "primary invalidated"})

    def test_before_b50_the_same_events_waited(self):
        ws = json.loads(json.dumps(REC["watch"]))
        tier, chosen, avoided, events = cr.plan([choch()], ws, {"built": REC["read_t"]}, CHECK, True, chart(CHECK))
        self.assertIsNone(tier)                                                   # a routine significant event
        held = next(e for e in events if e["kind"] == "15m shift")
        self.assertEqual(held["why"], "significant: 20 min after the last read")
        self.assertEqual(held["eligible_at"], "2026-12-17T02:24:02+00:00")

    def test_floor_and_hourly_cap_hold_with_reason_and_time(self):
        st = state()
        r = chart(CHECK)
        events = lambda: cr.mark_decisive(detect_like(st, r, CHECK), st, r)
        ws = {}
        tier, _, _, held = cr.plan(events(), ws, {"built": (CHECK - timedelta(minutes=3)).isoformat()}, CHECK, True, r)
        self.assertIsNone(tier)
        self.assertTrue(held[0]["why"].startswith("decisive: minimum 5 min"))
        ws = {"bypasses": [(CHECK - timedelta(minutes=m)).isoformat() for m in (50, 30, 10)]}
        tier, _, avoided, held = cr.plan(events(), ws, {"built": (CHECK - timedelta(minutes=8)).isoformat()}, CHECK, True, r)
        self.assertIsNone(tier)
        e = held[0]
        self.assertIn("hourly bypass cap", e["why"])
        self.assertEqual(e["eligible_at"], (CHECK + timedelta(minutes=10)).isoformat(timespec="seconds"))  # gap ends first

    def test_a_condition_already_met_at_the_read_is_not_decisive(self):
        made = T("2026-12-17T02:16:00+00:00")         # read after the 3,699.4 close: price already above 3,692
        r = chart(T("2026-12-17T02:31:00+00:00"))
        self.assertIsNone(cr._crossing(r["recent"], made, 3692.0, "above"))
        self.assertEqual(cr._crossing(r["recent"], READ, 3692.0, "above")[1], 3699.4)   # the incident: a real cross
        st = state()
        st["last_read"]["t"] = made.isoformat()
        event = {"key": f"pending-{made.isoformat()}-15m close above today Asia high", "kind": "pending met",
                 "tier": "significant", "level": 3692.0}
        self.assertNotIn("decisive", cr.mark_decisive([event], st, r)[0])

    def test_a_level_that_already_bypassed_waits_the_normal_gap(self):
        st = state()
        r = chart(CHECK)
        ws = {"bypass_levels": [{"level": 3692.0, "side": "above", "t": (CHECK - timedelta(minutes=40)).isoformat()}]}
        events = [e for e in cr.mark_decisive(detect_like(st, r, CHECK), st, r) if e["kind"] == "pending met"]
        tier, _, _, held = cr.plan(events, ws, {"built": REC["read_t"]}, CHECK, True, r)
        self.assertIsNone(tier)
        self.assertIn("already started a bypass", held[0]["decisive_note"])
        self.assertEqual(held[0]["why"], "significant: 20 min after the last read")

    def test_a_validated_bias_change_level_is_decisive_and_storable(self):
        st = state()
        st["last_read"]["view_changes"] = [{"level": 3697.0, "direction": "above", "source": "bias change",
                                            "text": "a 15m close above 3,697.0 turns it Bullish"}]
        events = cr.decisive_events(st, chart(CHECK), CHECK, "GOLD")
        flip = [e for e in events if e["kind"] == "view condition met"]
        self.assertEqual(len(flip), 1)
        json.dumps(flip)                                # stored in chart_watch.json as it is
        tier, chosen, _, _ = cr.plan(flip, {}, {"built": REC["read_t"]}, CHECK, True, chart(CHECK))
        self.assertEqual(tier, "decisive technical event")

    def test_repeat_filter_never_drops_a_decisive_event(self):          # B50.1
        r = chart(CHECK)
        ws = {"areas": [{"kind": "expectation failed", "dir": None, "level": 3693.5, "strength": None, "bar": 15,
                         "t": (CHECK - timedelta(minutes=60)).isoformat(), "fp": cr._fp_key(cr.fingerprint(r))}]}
        e = {"key": "expect-NEW-0-invalidated", "tier": "significant", "kind": "expectation failed", "dir": None,
             "level": 3695.8, "atr": REC["atr1h"], "t": r["t"].isoformat(), "bar": 15, "what": "x"}
        self.assertIsNone(cr.plan([dict(e)], dict(ws), {"built": REC["read_t"]}, CHECK, True, r)[0])   # routine: repeat
        tier = cr.plan([dict(e, decisive="primary invalidated", side="above")], dict(ws), {"built": REC["read_t"]},
                       CHECK, True, r)[0]
        self.assertEqual(tier, "decisive technical event")

    def test_cooldown_holds_only_the_same_condition(self):               # B50.1
        r = chart(CHECK)
        used = {"bypass_levels": [{"level": 3692.0, "side": "above", "t": (CHECK - timedelta(minutes=30)).isoformat()}]}
        e = {"key": "k", "tier": "significant", "kind": "expectation failed", "dir": None, "atr": REC["atr1h"],
             "t": r["t"].isoformat(), "bar": 15, "what": "x", "decisive": "primary invalidated"}
        for level, side, held in ((3699.0, "above", False),     # 7 points away: a distinct level
                                  (3692.0, "below", False),     # same number, other side: a distinct condition
                                  (3692.3, "above", True)):     # restated: the same condition
            tier, _, _, evs = cr.plan([dict(e, level=level, side=side)], json.loads(json.dumps(used)),
                                      {"built": REC["read_t"]}, CHECK, True, r)
            self.assertEqual(tier is None, held, (level, side))

    def test_material_note_never_stale(self):
        ws = {"material": ["no earlier read to compare with"]}
        cr.plan([], ws, {"built": REC["read_t"]}, CHECK, False, chart(CHECK))
        self.assertNotIn("material", ws)


# ---------------------------------------------------------------- watch(): guards, repeats, one call
class Watch(Base):
    def run_watch(self, now, closes_after=(), fuse=0, quota=None, time_left=9999, done=True, next_view=None):
        st = self.st
        extra = [(T(t), max(c, 3699.0), min(c, 3690.0), c) for t, c in closes_after]
        r = chart(now, extra)
        calls = self.calls

        def fake_run(ask, ref, trigger, day_id, now_, fetch, reads=None, events=(), tier="requested", rebuild=False,
                     macro="auto"):
            calls.append((now_, tier, [e["kind"] for e in events]))
            if done:                             # the new read publishes its own conditions
                view = next_view or {"pending": [{"condition": "15m close above 3,715.0", "level": 3715.0,
                                                  "direction": "above", "zone": None}], "view_changes": []}
                st["last_read"] = dict(st["last_read"], t=now_.isoformat(timespec="seconds"), **view)
                cr._write(cr.STORE, {"built": now_.isoformat(timespec="seconds"), "calls": {}})
            return done

        saved = {k: getattr(cr, k) for k in ("read_asset", "detect", "load_state", "save_state", "review_reads", "_run",
                                             "_calls_today", "mark_decisive", "decisive_events")}
        try:
            cr.read_asset = lambda symbol, fetch, now_, cache: r
            cr.detect = lambda r_, st_, checked, now_: [dict(e) for e in detect_like(st_, r_, now_)] + \
                ([choch()] if now_ >= CHECK else [])
            if self.b49:                                   # the planner as it was before B50: nothing decisive
                cr.mark_decisive = lambda events, st_, r_=None: events
                cr.decisive_events = lambda *a, **k: []
            cr.load_state = lambda asset: st
            cr.save_state = lambda *a, **k: None
            cr.review_reads = lambda *a, **k: None
            cr._run = fake_run
            cr._calls_today = lambda now_: fuse
            if quota:
                ws = cr.load_watch()
                ws["quota_until"] = quota.isoformat()
                cr._save_watch(ws)
            os.environ["GITHUB_SHA"] = "abc123"
            deadline = __import__("time").monotonic() + time_left
            cr.watch(lambda *a, **k: "", lambda t: {}, None, now=now, deadline=deadline)
        finally:
            for k, v in saved.items():
                setattr(cr, k, v)
        return cr.load_watch()

    def setUp(self):
        super().setUp()
        self.st = state()
        self.calls = []
        self.b49 = False
        watch = json.loads(json.dumps(REC["watch"]))
        cr._write(cr.WATCH, watch)
        cr._write(cr.STORE, {"built": REC["read_t"], "calls": {}})

    def test_incident_one_call_at_0752_and_build_recorded(self):
        ws = self.run_watch(CHECK)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], "decisive technical event")
        self.assertEqual(sorted(self.calls[0][2]), ["15m shift", "expectation failed", "expectation failed", "pending met"])
        self.assertEqual(len(ws["bypasses"]), 1)
        self.assertEqual(ws["builds"][cr.TECH_BUILD]["commit"], "abc123")

    CHOP = [("2026-12-17T02:30:00+00:00", 3694.0), ("2026-12-17T02:45:00+00:00", 3697.5),
            ("2026-12-17T03:00:00+00:00", 3693.5), ("2026-12-17T03:15:00+00:00", 3698.2)]

    def chop(self, next_view=None):
        self.run_watch(CHECK, next_view=next_view)                             # the decisive read at 07:52
        for n in range(len(self.CHOP)):                                        # a check after each close
            self.run_watch(T(self.CHOP[n][0]) + timedelta(minutes=17), closes_after=self.CHOP[:n + 1],
                           next_view=next_view)

    def b49_calls(self, next_view=None):
        """The same sequence through the planner as it was before B50 (no decisive events)."""
        self.setUp()
        self.b49 = True
        self.chop(next_view=next_view)
        self.b49 = False
        return len(self.calls)

    def test_repeated_crossings_of_old_levels_ask_nothing_more(self):
        self.chop()                    # price chops across 3,692.0 and 3,695.8, which the new read no longer publishes
        ws = cr.load_watch()
        calls = len(self.calls)
        self.assertEqual(len(ws["bypasses"]), 1)                             # the 07:52 read only
        self.assertLessEqual(calls, self.b49_calls() + 1)                    # at most that one read more than before

    def test_repeated_crossings_of_a_published_level_ask_once(self):
        # every new read restates "15m close above 3,697.0" and price chops across it: restated conditions that
        # are already met, and a level that already started a bypass, never bypass again
        view = {"pending": [{"condition": "15m close above 3,697.0", "level": 3697.0, "direction": "above",
                             "zone": None}], "view_changes": []}
        self.chop(next_view=view)
        ws = cr.load_watch()
        calls = len(self.calls)
        self.assertEqual(len(ws["bypasses"]), 1)
        self.assertLessEqual(calls, self.b49_calls(next_view=view) + 1)

    def test_failed_reads_count_toward_the_bypass_cap(self):             # B50.1
        t = CHECK
        for n in range(6):                    # Gemini fails at every check for an hour
            self.run_watch(t, done=False)
            t += timedelta(minutes=10)
        ws = cr.load_watch()
        bypass_calls = [c for c in self.calls if c[1] == "decisive technical event"]
        self.assertGreaterEqual(len(bypass_calls), 1)
        self.assertLessEqual(len(bypass_calls), cr.TRIGGERS["decisive_per_hour"])
        self.assertEqual(len(ws["bypasses"]), len(bypass_calls))
        self.assertTrue(ws["carry"])                                       # still carried for a normal read

    def test_guards_keep_decisive_events_with_reason_and_time(self):
        for label, kwargs, eligible in (("safety fuse", {"fuse": 999}, "2026-12-18T00:00:00+00:00"),
                                        ("quota", {"quota": CHECK + timedelta(minutes=25)},
                                         (CHECK + timedelta(minutes=25)).isoformat(timespec="seconds")),
                                        ("not enough time", {"time_left": 100}, None)):
            self.setUp()
            ws = self.run_watch(CHECK, **kwargs)
            self.assertEqual(self.calls, [], label)
            carried = [c for c in ws["carry"] if c.get("decisive")]
            self.assertTrue(carried, label)
            self.assertTrue(all(c["eligible_at"] == eligible for c in carried), (label, carried))
            self.assertTrue(all(c["why"] for c in carried), label)
            opened = [o for o in ws["open"] if o.get("decisive")]
            self.assertTrue(opened and all("why" in o for o in opened), label)


# ---------------------------------------------------------------- B50.1 stabilization
class DayViewGrading(Base):
    def test_a_market_no_longer_followed_does_not_stop_the_grading(self):
        import daily_bias
        import bot_memory as mem
        self.assertNotIn("Nasdaq", mem.TRACKED)                     # Nasdaq off (b45 default)
        path = cr.Path("daily_bias_log.json")
        t = "2026-12-16T10:02:31+00:00"
        path.write_text(json.dumps([{"t": t, "ref": {"Gold": 3700.0, "Nasdaq": 21000.0}}]))
        reader = (lambda symbol, at: 3737.0, lambda symbol, start, end: 1.0)
        self.assertTrue(daily_bias.fill_grades(now=T(t) + timedelta(days=1, hours=1), reader=reader, path=path))
        out = json.loads(path.read_text())[0]["out"]
        self.assertEqual(out["1h"], {"Gold": 1.0})


if __name__ == "__main__":
    unittest.main()
