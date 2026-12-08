---
name: add-data-provider
description: Add, extend or repair a data provider in the news bot (new market, news or macro API; new endpoint; validation; status panel). Use when integrating another API or when a provider shows FAILED or UNAVAILABLE.
---

# Add or fix a data provider

1. **Read first:** `providers/base.py` (error kinds, `get`, `attempt`, `record`, status rules) and one similar provider (`fred.py` for keyed APIs, `cftc.py` for schema-checked datasets).
2. **Create `providers/<name>.py`** with a `Provider` subclass: `name`, `env` (API key variable, or None), `home`, `base`, `kind` (market, macro, positioning, energy, news), `min_gap`, `forbidden_kind` ("plan" unless 403 means a bad key).
3. **Implement `collect(self, focus=None, full=False)`.** Wrap every endpoint with `self.attempt(name, fn, max_age_h=...)` where `fn` returns `(data, latest_timestamp, count)`. Put plan-limited probes under `if full:` so alerts do not waste calls.
4. **Validate before returning:** check required fields, numeric ranges and timestamps; raise `ProviderError("schema", ...)` otherwise. Never return placeholder data.
5. **Keys:** read from the environment only; send them in headers when the API allows; log only `redact()`ed text.
6. **Register** the class in `registry()` in `providers/hub.py` and add its name to `FAST` (live at alert time) or `SLOW` (served from the snapshot, only for public-domain data).
7. **Use the data:** add a section to `build_text()` in `hub.py` with source and as-of date, and add the source to the `used` list so attribution appears.
8. **Secrets:** add `<NAME>_API_KEY` to `KEY_ENVS` in `base.py`, to the env blocks of `news-impact.yml`, `news-monitor.yml`, `weekly.yml`, `data-refresh.yml`, and to the table in `README.md` and `guides/PROVIDERS.md`.
9. **Check:** run `python -m providers.check` with real keys. Confirm the status, the per-endpoint availability, that no key appears in the output, and that commercial data is not written to the repo.
10. **Say plainly** that behaviour is unverified until that check has succeeded.

Storage rule: commercial provider data is never written to the repo.
