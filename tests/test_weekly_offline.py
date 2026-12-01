"""
OFFLINE test: the week-ahead alert is off by default (the weekly digest always goes out).
Run: python -m unittest tests.test_weekly_offline
"""
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1", GEMINI_API_KEY="g")

import weekly_preview as wp  # noqa: E402


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        os.chdir(tempfile.mkdtemp())
        self.sent, self.ai_calls = [], []
        ev = {"title": "CPI m/m", "country": "USD", "forecast": "0.3%", "previous": "0.4%", "_when": datetime.now(timezone.utc) + timedelta(days=2)}
        wp.telegram = lambda text, chat_ids=None: self.sent.append(text)
        wp.week_events = lambda days=7: [ev]
        wp.gemini = lambda prompt, grounded=True: self.ai_calls.append(prompt) or "NASDAQ: Neutral bias - x"
        wp.price_snapshot = lambda t: {}
        wp.data_hub = types.SimpleNamespace(context=lambda *a, **k: ("", [], []), attribution=lambda u: "")
        os.environ.pop("SEND_WEEK_AHEAD", None)

    def test_default_sends_only_the_digest_and_uses_no_ai(self):
        wp.main()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("WEEKLY DIGEST"))
        self.assertEqual(self.ai_calls, [])

    def test_week_ahead_can_be_switched_on(self):
        os.environ["SEND_WEEK_AHEAD"] = "1"
        wp.main()
        self.assertEqual(len(self.sent), 3)                # event list, AI outlook, digest
        self.assertTrue(self.sent[0].startswith("WEEK AHEAD"))
        self.assertTrue(self.sent[2].startswith("WEEKLY DIGEST"))
        self.assertEqual(len(self.ai_calls), 1)


if __name__ == "__main__":
    unittest.main()
