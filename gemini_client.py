"""
Gemini access with automatic model discovery and quota-aware fallback.

* Google retires model names (HTTP 404) and gives each model its own quota (HTTP 429). The model is therefore chosen at run
  time from the list the API offers for this key: the newest stable flash for analysis, the newest flash-lite for scoring.
* A model that answers 404 (retired) or 429 (quota used up) is skipped and the next best one is tried. A short per-minute
  limit is waited out once. Skipped models are remembered for the rest of the run.
* Failure is never hidden: if no model can answer, RuntimeError explains why, and callers send data-only alerts.
* GEMINI_MODEL / GEMINI_SCORE_MODEL pin a model; GEMINI_GROUNDING=0 turns off live web search (saves quota).
The API key travels in a header, never in the URL.
"""
import os
import re
import time

import requests

from botlog import get_logger

log = get_logger("gemini")

BASE = "https://generativelanguage.googleapis.com/v1beta"
FALLBACK = {"analysis": "gemini-flash-latest", "score": "gemini-flash-lite-latest"}  # rolling aliases, used only if the list is unreadable
MAX_ATTEMPTS = 14
MAX_QUOTA_WAIT_SECONDS = 25

_STABLE_NAME = re.compile(r"^gemini-(\d+(?:\.\d+)?)-(flash-lite|flash)$")
_SPECIAL_PURPOSE = ("image", "tts", "live", "audio", "embedding", "robotics", "veo", "lyria", "imagen", "nano", "omni",
                    "preview", "exp", "thinking")
_cache = {}      # model list and per-role choices
_bad = set()     # models that were retired or out of quota during this run


def _headers():
    return {"x-goog-api-key": os.environ["GEMINI_API_KEY"], "Content-Type": "application/json"}


# ---------------------------------------------------------------- choosing a model
def list_models():
    """Names of the models that support generateContent for this key."""
    names, page_token = [], None
    for _ in range(6):
        params = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        response = requests.get(f"{BASE}/models", params=params, headers=_headers(), timeout=30)
        response.raise_for_status()
        body = response.json()
        names += [model["name"].split("/", 1)[1] for model in body.get("models", [])
                  if "generateContent" in model.get("supportedGenerationMethods", [])]
        page_token = body.get("nextPageToken")
        if not page_token:
            break
    return names


def pick(names, family, avoid=()):
    """Newest stable model of a family ('flash' or 'flash-lite'); falls back to a plain, non-preview name."""
    best = None
    for name in names:
        match = _STABLE_NAME.match(name)
        if match and match.group(2) == family and name not in avoid:
            version = tuple(int(part) for part in match.group(1).split("."))
            if best is None or version > best[0]:
                best = (version, name)
    if best:
        return best[1]

    def plain(name):
        return (name.startswith("gemini-") and family in name and name not in avoid
                and not any(word in name for word in _SPECIAL_PURPOSE)
                and (family == "flash-lite" or "lite" not in name))
    candidates = sorted(name for name in names if plain(name))
    return candidates[-1] if candidates else None


def choose(role, avoid=()):
    """The model to use for a role ('analysis' or 'score'), skipping `avoid` and models already known to be unusable."""
    avoid = set(avoid) | _bad
    pinned = os.environ.get("GEMINI_MODEL" if role == "analysis" else "GEMINI_SCORE_MODEL", "").strip()
    if pinned and pinned not in avoid:
        return pinned

    cache_key = (role, tuple(sorted(avoid)))
    if cache_key in _cache:
        return _cache[cache_key]

    model, list_was_read = None, False
    try:
        if "names" not in _cache:
            _cache["names"] = list_models()
        names = _cache["names"]
        list_was_read = True
        if role == "score":
            model = pick(names, "flash-lite", avoid) or pick(names, "flash", avoid)
        else:
            model = pick(names, "flash", avoid) or pick(names, "flash-lite", avoid)
    except Exception as error:   # best effort by design: any failure reading the list falls back to a rolling alias
        log.warning("Gemini model list failed: %s", str(error)[:120])

    if model is None and not list_was_read:
        model = FALLBACK[role]   # the list could not be read: use a rolling alias (never when the list was read and is used up)
    _cache[cache_key] = model
    return model


# ---------------------------------------------------------------- asking the model
def _quota_info(response):
    """(which quota, retry-after seconds) from a 429 body. The quota id says whether it is a per-day or per-minute limit."""
    try:
        error = response.json().get("error", {})
    except ValueError:
        return response.text[:120], None
    reason, retry_after = str(error.get("message", ""))[:100], None
    for detail in error.get("details", []):
        kind = str(detail.get("@type", ""))
        if kind.endswith("RetryInfo"):
            match = re.match(r"([\d.]+)s", str(detail.get("retryDelay", "")))
            if match:
                retry_after = float(match.group(1))
        if kind.endswith("QuotaFailure"):
            for violation in detail.get("violations", []):
                reason = f"{violation.get('quotaId', '')} {violation.get('quotaMetric', '')}".strip() or reason
    return reason, retry_after


def _answer_text(response):
    body = response.json()
    try:
        parts = body["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        raise RuntimeError(f"Gemini returned no answer (blocked or empty): {str(body.get('promptFeedback', ''))[:150]}")
    return "".join(part.get("text", "") for part in parts).strip()


def generate(prompt, role="analysis", grounded=True, timeout=120):
    """Return the model's answer. Raises RuntimeError, with the reason for every model tried, if none can answer."""
    if os.environ.get("GEMINI_GROUNDING", "1").strip() == "0":
        grounded = False

    skipped, problems, already_waited = set(_bad), [], set()

    def give_up_on(model, reason):
        skipped.add(model)
        _bad.add(model)
        problems.append(f"{model}: {reason}")

    for _ in range(MAX_ATTEMPTS):
        model = choose(role, skipped)
        if not model or model in skipped:
            break   # nothing left to try

        body = {"contents": [{"parts": [{"text": prompt}]}]}
        if grounded:
            body["tools"] = [{"google_search": {}}]   # live web context
        response = requests.post(f"{BASE}/models/{model}:generateContent", headers=_headers(), json=body, timeout=timeout)
        status = response.status_code

        if status == 200:
            return _answer_text(response)

        if status == 404:                                   # retired or unavailable
            log.warning("Gemini model %s not found; trying the next one", model)
            give_up_on(model, "not found (retired?)")
            _cache.pop("names", None)
        elif status == 400 and grounded and "tool" in response.text.lower():
            log.warning("Gemini: live-search tool not accepted for this model, retrying without it")
            grounded = False
        elif status == 429:                                 # quota
            reason, retry_after = _quota_info(response)
            is_daily = "perday" in reason.lower().replace(" ", "")
            if retry_after is not None and retry_after <= MAX_QUOTA_WAIT_SECONDS and not is_daily and (model, "wait") not in already_waited:
                already_waited.add((model, "wait"))
                log.info("Gemini %s: rate limited, waiting %.0fs", model, retry_after)
                time.sleep(retry_after + 1)
            else:
                log.warning("Gemini %s: quota used up (%s); trying the next model", model, reason[:300])
                give_up_on(model, f"quota ({reason[:80]})")
        elif status in (500, 503):
            if (model, "retry") not in already_waited:
                already_waited.add((model, "retry"))
                time.sleep(5)
            else:
                skipped.add(model)
                problems.append(f"{model}: HTTP {status}")
        else:
            raise RuntimeError(f"Gemini HTTP {status} for model {model}: {response.text[:200]}")

    hint = ""
    if any("quota" in problem for problem in problems):
        hint = (" Quota resets daily (Pacific midnight). Check usage in Google AI Studio, enable billing, or set the repo "
                "variable GEMINI_GROUNDING=0 to save quota.")
    raise RuntimeError("Gemini: no model could answer. " + "; ".join(problems[-5:]) + "." + hint)
