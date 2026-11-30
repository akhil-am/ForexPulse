"""
OFFLINE test (mocked feed, AI, prices, Telegram) of the grouped-alert flow:
events released at the same time produce ONE pre-release alert and ONE post-release alert.
Run: python -m unittest tests.test_grouping_offline
"""
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")
sys.modules["bot_chart"] = types.SimpleNamespace(make_chart=lambda *a, **k: "chart.png")

import news_analysis as na  # noqa: E402

CANNED = """NASDAQ: Bearish bias - Strong jobs keep a hike in play.
GOLD: Bearish bias - Higher yields.
OIL: Neutral bias - Offsetting forces.
DOLLAR: Bullish bias - Yields support the dollar.
STORY: Strong labour data across the board.
OUTLOOK: Dollar firm into CPI.
CHANGED: Reverses the weak summer narrative.
CONFIDENCE: Medium - CPI can change the path.
WATCH: CPI on Tuesday."""
SNAP = {"Gold": {"now": 4000.0, "since_event_pct": -0.5, "chg_24h_pct": -1.0, "unit": "%"},
        "Nasdaq": {"now": 25000.0, "since_event_pct": -0.4, "chg_24h_pct": -0.8, "unit": "%"}}


class GroupTests(unittest.TestCase):
    def setUp(self):
        os.chdir(tempfile.mkdtemp())
        self.when = datetime(2026, 11, 6, 13, 30, tzinfo=timezone.utc)
        self.later = self.when + timedelta(hours=1, minutes=30)

        def ev(title, fc, prev, when):
            return {"title": title, "country": "USD", "impact": "High", "forecast": fc, "previous": prev, "_when": when,
                    "_id": f"{when.isoformat()}|USD|{title}"}
        self.evs = [ev("Non-Farm Employment Change", "65K", "29K", self.when), ev("Unemployment Rate", "4.2%", "4.2%", self.when),
                    ev("Average Hourly Earnings m/m", "0.3%", "0.3%", self.when), ev("ISM Services PMI", "52.0", "51.5", self.later)]
        self.sent, self.clock = [], [self.when]
        self.actual = {"Non-Farm Employment Change": "165K", "Unemployment Rate": "4.1%"}
        na.load_events = lambda urls=None: self.evs
        na.now_utc = lambda: self.clock[0]
        na.telegram = lambda text, chat_ids=None: self.sent.append(text)
        na.telegram_photo = lambda *a, **k: None
        na.price_snapshot = lambda t: SNAP
        na.gemini = lambda prompt, grounded=True: CANNED
        na.get_actual = lambda e: (self.actual[e["title"]], "ForexFactory feed") if e["title"] in self.actual else (None, None)
        na.data_hub = types.SimpleNamespace(context=lambda *a, **k: ("", [], []), attribution=lambda used: "")

    def run_at(self, delta, base=None):
        self.clock[0] = (base or self.when) + timedelta(minutes=delta)
        na.main()

    def test_one_alert_per_time_slot(self):
        self.run_at(-12)                                   # pre-release window for the 3 same-time events
        self.assertEqual(len(self.sent), 1)
        pre = self.sent[0]
        self.assertTrue(pre.startswith("PRE-RELEASE | 3 releases"))
        for t in ("Non-Farm Employment Change", "Unemployment Rate", "Average Hourly Earnings m/m"):
            self.assertIn(t, pre)
        self.assertNotIn("ISM Services", pre)             # different time -> its own alert

        self.run_at(2)                                     # earnings actual still missing, inside the 6 min wait
        self.assertEqual(len(self.sent), 1)

        self.run_at(9)                                     # wait is over: ONE combined alert with what is available
        self.assertEqual(len(self.sent), 2)
        post = self.sent[1]
        self.assertTrue(post.startswith("RELEASED | 3 releases"))
        self.assertIn("ACTUAL 165K", post)
        self.assertIn("ACTUAL 4.1%", post)
        self.assertIn("actual not available yet", post)
        self.assertIn("MY CONCLUSION RIGHT NOW", post)
        self.assertIn("DOLLAR (DXY)", post)

        with open("history_scheduled.json") as f:
            recs = json.load(f)
        self.assertEqual(len(recs), 2)                     # one record per released event ...
        self.assertEqual(sum(1 for r in recs if r["bias"]), 1)   # ... but the view is counted once in the track record

        self.actual["Average Hourly Earnings m/m"] = "0.4%"
        self.run_at(15)                                    # late actual -> short update, not a second full analysis
        self.assertEqual(len(self.sent), 3)
        self.assertTrue(self.sent[2].startswith("UPDATE | late actuals"))
        self.assertNotIn("MY CONCLUSION", self.sent[2])

        self.run_at(20)                                    # nothing repeats
        self.assertEqual(len(self.sent), 3)

        self.run_at(-10, base=self.later)                  # the later time slot gets its own single alert
        self.assertEqual(len(self.sent), 4)
        self.assertTrue(self.sent[3].startswith("PRE-RELEASE | ISM Services PMI"))

    def test_all_actuals_available_sends_immediately(self):
        self.actual["Average Hourly Earnings m/m"] = "0.4%"
        self.run_at(2)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("RELEASED | 3 releases"))
        self.assertNotIn("not available", self.sent[0])


if __name__ == "__main__":
    unittest.main()
