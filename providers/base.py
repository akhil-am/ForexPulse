"""
Shared plumbing for every data provider: key handling (environment only), pacing, retries, timeouts,
error classes, rate-limit capture, per-endpoint health and the status shown on the dashboard.
Nothing here ever invents data: a failed call is recorded as a failure and returns nothing.
"""
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

CONNECTED, DELAYED, FAILED, KEY_REQUIRED, UNAVAILABLE = "CONNECTED", "DELAYED", "FAILED", "API KEY REQUIRED", "UNAVAILABLE"
KEY_ENVS = ["FRED_API_KEY", "TWELVEDATA_API_KEY", "FINNHUB_API_KEY", "FMP_API_KEY", "EIA_API_KEY", "CFTC_APP_TOKEN"]

WEEKEND_SHUT_H = 22     # UTC: Friday's close and Sunday's reopen for futures, forex and the US cash markets


def now():
    return datetime.now(timezone.utc)


def parse_ts(s):
    return datetime.fromisoformat(s) if isinstance(s, str) else s


def weekend_hours(start, end):
    """Hours between two moments that fall at the weekend, when none of these markets trade."""
    total = 0.0
    day = (start - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        if day.weekday() == 4:                                  # Friday
            shut = day.replace(hour=WEEKEND_SHUT_H)
            opens = shut + timedelta(days=2)                    # Sunday evening
            first, last = max(start, shut), min(end, opens)
            if last > first:
                total += (last - first).total_seconds() / 3600
        day += timedelta(days=1)
    return total


def trading_age_h(latest, market=True, end=None):
    """
    How old a figure is in hours, counting only the time its market was open to trade.

    A price from Friday's close is not stale on a Sunday - there has been nothing to trade since.
    Measured in wall-clock hours it looks 30 hours out of date and every market provider reports
    itself DELAYED all weekend, which is a false alarm that teaches you to ignore the panel.
    News never stops, so `market=False` keeps plain wall-clock age for it.
    """
    end = end or now()
    start = parse_ts(latest)
    hours = (end - start).total_seconds() / 3600
    return max(0.0, hours - weekend_hours(start, end)) if market else hours


def redact(text):
    """Remove any API key from text before it is logged, stored or shown."""
    text = str(text)
    for env in KEY_ENVS:
        v = os.environ.get(env, "").strip()
        if len(v) >= 6:
            text = text.replace(v, "***")
    return re.sub(r"(?i)(api_?key|token|apikey)=[^&\s'\"]+", r"\1=***", text)[:300]


class ProviderError(Exception):
    """kind: auth | plan | rate | timeout | http | schema | empty"""

    def __init__(self, kind, message):
        super().__init__(redact(message))
        self.kind = kind


class Provider:
    name = ""
    env = None            # environment variable holding the API key (None = no key needed)
    home = ""             # attribution URL
    base = ""
    kind = "market"       # market | macro | positioning | energy | news
    min_gap = 0.0         # seconds between calls
    timeout = 12
    forbidden_kind = "plan"   # what HTTP 403 means for this provider

    def __init__(self):
        self.key = os.environ.get(self.env, "").strip() if self.env else ""
        self.endpoints = {}
        self.rate_limit = None
        self.last_ok = None
        self.errors = []
        self._last_call = 0.0

    def has_key(self):
        return self.env is None or bool(self.key)

    # ---------------------------------------------------------------- http
    def get(self, path, params=None, headers=None):
        url = path if path.startswith("http") else self.base + path
        err = None
        for attempt in range(3):
            wait = self.min_gap - (time.time() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.time()
            try:
                r = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.Timeout:
                err = ProviderError("timeout", f"{self.name}: request timed out")
            except requests.RequestException as ex:
                err = ProviderError("http", f"{self.name}: {type(ex).__name__}")
            else:
                self._read_limits(r)
                sc = r.status_code
                if sc == 429:
                    err = ProviderError("rate", f"{self.name}: rate limited (HTTP 429)")
                elif sc >= 500:
                    err = ProviderError("http", f"{self.name}: HTTP {sc}")
                elif sc == 401:
                    raise ProviderError("auth", f"{self.name}: invalid or missing API key (HTTP 401)")
                elif sc in (402, 403):
                    kind = "plan" if sc == 402 else self.forbidden_kind
                    raise ProviderError(kind, f"{self.name}: HTTP {sc} ({'not permitted on this plan' if kind == 'plan' else 'key rejected'})")
                elif sc == 400 and re.search(r"api[_ ]?key", r.text[:300], re.I):
                    raise ProviderError("auth", f"{self.name}: API key rejected (HTTP 400)")
                elif sc >= 400:
                    raise ProviderError("http", f"{self.name}: HTTP {sc}")
                else:
                    return r
            time.sleep(1.5 * (attempt + 1))
        raise err

    def json(self, path, params=None, headers=None):
        r = self.get(path, params, headers)
        try:
            return r.json()
        except ValueError:
            if "limit" in r.text[:120].lower():
                raise ProviderError("rate", f"{self.name}: rate limited")
            raise ProviderError("schema", f"{self.name}: response was not JSON")

    def _read_limits(self, r):
        h = {k.lower(): v for k, v in r.headers.items()}
        rem = h.get("x-ratelimit-remaining") or h.get("api-credits-left") or h.get("x-rate-limit-remaining")
        lim = h.get("x-ratelimit-limit") or h.get("x-rate-limit-limit")
        if rem is not None:
            self.rate_limit = f"{rem} remaining" + (f" of {lim}" if lim else "")

    # ---------------------------------------------------------------- health bookkeeping
    def record(self, name, ok, latest=None, n=None, err=None, max_age_h=None):
        self.endpoints[name] = {
            "ok": ok,
            "latest": latest.isoformat() if hasattr(latest, "isoformat") else latest,
            "n": n,
            "max_age_h": max_age_h,
            "error_kind": None if ok else (err.kind if isinstance(err, ProviderError) else "http"),
            "error": None if ok else redact(err),
        }
        if ok:
            self.last_ok = now().isoformat()
        else:
            self.errors = (self.errors + [f"{name}: {redact(err)}"])[-3:]

    def attempt(self, name, fn, max_age_h=None):
        """Run fn() -> (data, latest_ts, n). Records the outcome; returns data or None. Never returns made-up data."""
        try:
            data, latest, n = fn()
            if not data:
                raise ProviderError("empty", f"{self.name}/{name}: no data returned")
            self.record(name, True, latest, n, max_age_h=max_age_h)
            return data
        except ProviderError as ex:
            self.record(name, False, err=ex)
        except Exception as ex:
            self.record(name, False, err=ProviderError("schema", f"{self.name}/{name}: unexpected data ({type(ex).__name__})"))
        return None

    def status(self):
        if not self.has_key():
            return KEY_REQUIRED
        if not self.endpoints:
            return UNAVAILABLE  # not tested yet
        ok = [e for e in self.endpoints.values() if e["ok"]]
        if not ok:
            kinds = {e["error_kind"] for e in self.endpoints.values()}
            return UNAVAILABLE if kinds <= {"plan", "schema", "empty"} else FAILED
        for e in ok:
            if e.get("latest") and e.get("max_age_h") and self.age_h(e["latest"]) > e["max_age_h"]:
                return DELAYED
        return CONNECTED

    def age_h(self, latest):
        """Age of a figure in hours, ignoring the weekend for a market that shuts over it."""
        return trading_age_h(latest, market=self.kind == "market")

    def mode(self):
        lat = [parse_ts(e["latest"]) for e in self.endpoints.values() if e["ok"] and e.get("latest")]
        if not lat:
            return "unknown"
        age_min = (now() - max(lat)).total_seconds() / 60
        if self.kind in ("market", "news"):
            live = 60 if self.kind == "news" else 15
            return "live" if age_min <= live else "delayed" if age_min <= 36 * 60 else "historical"
        return "historical"  # official periodic releases

    def to_dict(self):
        lat = [e["latest"] for e in self.endpoints.values() if e.get("latest")]
        stale = []
        for k, e in self.endpoints.items():
            if e["ok"] and e.get("latest") and e.get("max_age_h"):
                age = self.age_h(e["latest"])
                if age > e["max_age_h"]:
                    stale.append({"endpoint": k, "latest": e["latest"], "age_h": round(age, 1), "max_age_h": e["max_age_h"]})
        return {
            "name": self.name, "status": self.status(), "mode": self.mode(), "last_success": self.last_ok,
            "latest_data": max(lat) if lat else None, "errors": self.errors, "rate_limit": self.rate_limit,
            "key_env": self.env, "key_present": self.has_key(),
            "availability": {k: ("ok" if v["ok"] else v["error_kind"]) for k, v in self.endpoints.items()}, "stale": stale,
            "source": self.home,
        }

    def collect(self, focus=None, full=False):
        raise NotImplementedError
