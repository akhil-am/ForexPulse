"""
Gemini access with automatic model discovery.

Google retires model names regularly, and a retired name answers HTTP 404. So the model is chosen at run time from the list
the API itself offers for this key (newest stable flash for analysis, newest flash-lite for scoring). If a chosen model
answers 404 the next best one is tried. To pin a model instead, set GEMINI_MODEL / GEMINI_SCORE_MODEL.
The API key travels in a header, never in the URL.
"""
import os
import re
import time

import requests

BASE = "https://generativelanguage.googleapis.com/v1beta"
FALLBACK = {"analysis": "gemini-flash-latest", "score": "gemini-flash-lite-latest"}   # rolling aliases; only used if the list cannot be read
_STABLE = re.compile(r"^gemini-(\d+(?:\.\d+)?)-(flash-lite|flash)$")
_AVOID = ("image", "tts", "live", "audio", "embedding", "robotics", "veo", "lyria", "imagen", "nano", "omni", "preview", "exp", "thinking")
_cache = {}


def _headers():
    return {"x-goog-api-key": os.environ["GEMINI_API_KEY"], "Content-Type": "application/json"}


def list_models():
    """Names of models that support generateContent for this key."""
    names, token = [], None
    for _ in range(6):
        params = {"pageSize": 200}
        if token:
            params["pageToken"] = token
        r = requests.get(f"{BASE}/models", params=params, headers=_headers(), timeout=30)
        r.raise_for_status()
        j = r.json()
        names += [m["name"].split("/", 1)[1] for m in j.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
        token = j.get("nextPageToken")
        if not token:
            break
    return names


def pick(names, family, avoid=()):
    """Newest stable model of a family ('flash' or 'flash-lite'); falls back to a plain-looking non-preview name."""
    best = None
    for n in names:
        m = _STABLE.match(n)
        if m and m.group(2) == family and n not in avoid:
            v = tuple(int(x) for x in m.group(1).split("."))
            if best is None or v > best[0]:
                best = (v, n)
    if best:
        return best[1]
    cand = sorted(n for n in names if n.startswith("gemini-") and family in n and n not in avoid
                  and not any(w in n for w in _AVOID) and (family == "flash-lite" or "lite" not in n))
    return cand[-1] if cand else None


def choose(role, avoid=()):
    env = os.environ.get("GEMINI_MODEL" if role == "analysis" else "GEMINI_SCORE_MODEL", "").strip()
    if env and env not in avoid:
        return env
    key = (role, tuple(sorted(avoid)))
    if key in _cache:
        return _cache[key]
    model = None
    try:
        if "names" not in _cache:
            _cache["names"] = list_models()
        names = _cache["names"]
        model = (pick(names, "flash-lite", avoid) if role == "score" else None) or pick(names, "flash", avoid)
    except Exception as ex:
        print("Gemini model list failed:", str(ex)[:120])
    model = model or FALLBACK[role]
    _cache[key] = model
    return model


def generate(prompt, role="analysis", grounded=True, timeout=120):
    """Return the model's text. Raises RuntimeError with the real reason (never silently returns made-up text)."""
    avoid, last = set(), ""
    for attempt in range(4):
        model = choose(role, avoid)
        body = {"contents": [{"parts": [{"text": prompt}]}]}
        if grounded:
            body["tools"] = [{"google_search": {}}]   # live web context
        r = requests.post(f"{BASE}/models/{model}:generateContent", headers=_headers(), json=body, timeout=timeout)
        if r.status_code == 404:                       # retired or unavailable model: pick another
            print(f"Gemini model {model} not found; choosing another")
            avoid.add(model)
            _cache.pop("names", None)
            last = f"model {model} not found"
            continue
        if r.status_code == 400 and grounded and "tool" in r.text.lower():
            print("Gemini: live-search tool not accepted for this model, retrying without it")
            grounded = False
            continue
        if r.status_code in (429, 500, 503) and attempt < 3:
            time.sleep(5 * (attempt + 1))
            last = f"HTTP {r.status_code}"
            continue
        if r.status_code != 200:
            raise RuntimeError(f"Gemini HTTP {r.status_code} for model {model}: {r.text[:200]}")
        j = r.json()
        try:
            parts = j["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError):
            raise RuntimeError(f"Gemini returned no answer (blocked or empty): {str(j.get('promptFeedback', ''))[:150]}")
        return "".join(p.get("text", "") for p in parts).strip()
    raise RuntimeError(f"Gemini: no usable model ({last})")
