"""
OFFLINE tests (mocked HTTP) for Gemini model discovery and failure handling.
Run: python -m unittest tests.test_gemini_offline
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["GEMINI_API_KEY"] = "secretkey123456"

import gemini_client as gc  # noqa: E402

MODELS = ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.7-flash-image", "gemini-3.7-flash-preview",
          "gemini-3.5-flash-lite", "gemini-3.7-pro", "gemini-3.5-flash-live", "gemini-3.7-flash-tts"]


class Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._d, self.text = status, data or {}, text

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class GeminiTests(unittest.TestCase):
    def setUp(self):
        os.environ["GEMINI_API_KEY"] = "secretkey123456"   # other test modules set their own dummy key
        gc._cache.clear()
        for k in ("GEMINI_MODEL", "GEMINI_SCORE_MODEL"):
            os.environ.pop(k, None)
        self.calls, self.retired, self.list_fails, self.reject_tools = [], set(), False, False

        def fake_get(url, params=None, headers=None, timeout=None):
            self.calls.append(("GET", url, params, headers))
            if self.list_fails:
                return Resp(500, text="boom")
            return Resp(200, {"models": [{"name": f"models/{m}", "supportedGenerationMethods": ["generateContent"]} for m in MODELS]
                                         + [{"name": "models/gemini-embedding-2", "supportedGenerationMethods": ["embedContent"]}]})

        def fake_post(url, headers=None, json=None, timeout=None):
            self.calls.append(("POST", url, json, headers))
            model = url.split("/models/")[1].split(":")[0]
            if model in self.retired:
                return Resp(404, text=f"models/{model} is not found for API version v1beta")
            if self.reject_tools and json.get("tools"):
                return Resp(400, text="Search tool is not supported for this model")
            return Resp(200, {"candidates": [{"content": {"parts": [{"text": f"answer from {model}"}]}}]})
        gc.requests = types.SimpleNamespace(get=fake_get, post=fake_post)

    def test_picks_newest_stable_models(self):
        self.assertEqual(gc.choose("analysis"), "gemini-3.7-flash")     # not image/preview/live/tts, not pro, not older
        self.assertEqual(gc.choose("score"), "gemini-3.5-flash-lite")

    def test_retired_model_is_replaced_automatically(self):
        os.environ["GEMINI_MODEL"] = "gemini-2.5-flash"                 # pinned to a model that has been shut down
        self.retired.add("gemini-2.5-flash")
        self.assertEqual(gc.generate("hi", grounded=False), "answer from gemini-3.7-flash")

    def test_newest_model_retired_falls_back_to_next(self):
        self.retired.add("gemini-3.7-flash")
        self.assertEqual(gc.generate("hi", grounded=False), "answer from gemini-3.5-flash")

    def test_list_failure_uses_rolling_alias(self):
        self.list_fails = True
        self.assertEqual(gc.generate("hi", grounded=False), "answer from gemini-flash-latest")

    def test_key_only_in_header_never_in_url(self):
        gc.generate("hi", grounded=False)
        for method, url, extra, headers in self.calls:
            self.assertNotIn("secretkey", url)
            self.assertNotIn("key=", url)
            self.assertEqual(headers["x-goog-api-key"], "secretkey123456")
        if self.calls[0][0] == "GET":
            self.assertNotIn("key", (self.calls[0][2] or {}))

    def test_search_tool_rejected_retries_without_it(self):
        self.reject_tools = True
        self.assertEqual(gc.generate("hi", grounded=True), "answer from gemini-3.7-flash")
        self.assertNotIn("tools", self.calls[-1][2])

    def test_real_errors_are_raised_not_hidden(self):
        gc.requests.post = lambda *a, **k: Resp(403, text="API key not valid")
        with self.assertRaises(RuntimeError) as cm:
            gc.generate("hi", grounded=False)
        self.assertIn("403", str(cm.exception))
        self.assertNotIn("secretkey", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
