# AGENTS.md

Guidance for AI coding agents working on this repository. People: see `README.md`.

## Project
A Python bot run by GitHub Actions. It sends analysis of how news affects Gold, Oil and the Dollar (DXY, US10Y) - and Nasdaq when the repo variable `TRACK_NASDAQ` is `on` (`assets.py`; off by default) - to an app, with few phone notifications (web push). Telegram is a backup channel behind the repo variable `TELEGRAM` (off unless `on`).
The repository is public and must stay free to run: no paid services, no always-on server.

## Commands
```bash
pip install -r requirements-news.txt
python -m providers.check      # REAL network check of every data provider (needs the API keys in the environment)
python -m py_compile *.py providers/*.py    # syntax check before committing
```
Entry points are the workflows' `run:` lines: `news_analysis.py`, `news_monitor.py`, `weekly_preview.py`, `schedule_jobs.py`, `backfill_history.py`, `healthcheck.py`.

## Repo map
| Path | Role |
|---|---|
| `news_analysis.py` | Scheduled events: groups same-time events, pre/post alerts, prices, prompts, Telegram sending |
| `news_monitor.py` | Breaking news scoring, price shocks, Telegram commands |
| `weekly_preview.py` | Weekly digest; optional week-ahead preview |
| `schedule_jobs.py` | Creates the one-off cron-job.org timers; paced and idempotent |
| `formatting.py` | Telegram HTML layout (headers, event blocks, price block, brief) |
| `assets.py` | Which markets are followed: Nasdaq behind `TRACK_NASDAQ` (off by default); `strip()` hides its past calls when reading |
| `gold_lens.py` | B49 gold-centric triage: the scorer's compact gold verdict, validated by `check()`; `decide()` (only a high-confidence irrelevant verdict may lower a score; A/B never lowers; protected-keyword safety net and material-change guard); gold-driver words (with market context for "gold"); the gold lens for analysis prompts; release tiers. Switches: `GOLD_SCORING` (the shadow call), `GOLD_FILTER` (shadow; "on" not acted on in B49.2), `GOLD_PROTECT`, `GOLD_LENS`, `RELEASE_FILTER`, `GOLD_DISCOVERY` |
| `gold_shadow.py` | B49.2 gold shadow, isolated from production: buffers copies of scored headlines in `news_seen.json`, one gold-only call an hour under its own budget (`GOLD_SHADOW_BUDGET`), decisions logged in `gold_shadow.jsonl`, never applied. Production headline scoring is the B48 prompt in every mode |
| `gold_replay.py` | B49 validation reports (workflow "B49 gold replay", run by hand): `replay` = the four-arm replay on a frozen set (B48 twice, the B49.1 combined prompt, the gold-only prompt; paid); `shadow` = the live shadow, isolation, discovery and budget audit (free) |
| `tests/test_b49_offline.py` | B49 regression tests, offline, incl. production isolation and shadow failure injection: `python -m unittest tests.test_b49_offline` |
| `macro_hourly.py` | Hourly macro engine behind `NEWS_ANALYSIS_MODE=hourly` (default `legacy` = B49.2 unchanged): collects headlines without AI, dedups and groups them, buffers them in `macro_state.json`, and makes ONE schema-validated Gemini read per completed UTC hour (or at once after a release) that writes `daily_bias.json` in the same fields. `guides/HOURLY_MACRO_MIGRATION.md`, `guides/HOURLY_MACRO_ROLLBACK.md`; tests `tests/test_hourly_offline.py`; offline comparison `macro_compare.py` |
| `bot_memory.py` | History records, outcome grading, history prompt blocks, conclusion parse/render |
| `gemini_client.py` | All Gemini calls: model discovery, quota-aware fallback |
| `botlog.py` | Logging with timestamps; `mask_secrets()` scrubs any text before it is logged or sent |
| `actuals.py` | Official actuals (jobs, unemployment, wages, CPI) from the BLS public API; used when the calendar feed has none, before any web search |
| `healthcheck.py` | Verifies secrets, Telegram, Gemini, cron-job.org timers, monitor cadence, recent runs and provider status; reports to the log and Telegram |
| `bot_chart.py` | Six-hour price chart image |
| `market_bridge.py` | Technical-view candles provider `bridge` (repo variable `MARKET_DATA=bridge`): live 1-minute futures bars from the NinjaTrader bridge spliced onto Yahoo's (which gives the depth). Asks for at most 500 bars (the bridge refuses more with HTTP 422). Uses a bridge candle only when all its minutes are there; an absent minute is never read as "no trades". Every frame states its source and up to when its candles are final (`attrs["source"]`, `attrs["as_of"]`); a fallback is logged as a warning, stored in `chart_watch.json` -> `feed`, shown in the app and reported by the health check. Key: secret `BRIDGE_READ_KEY`. Tests: `python -m unittest tests.test_bridge_offline` |
| `backfill_history.py` | One-time 3-year history from FRED and Yahoo (optional Gemini forecasts) |
| `providers/` | One module per data source, `base.py` plumbing, `hub.py` context, validation and status |
| `docs/index.html` | Static dashboard (reads JSON from raw.githubusercontent.com) |
| `guides/` | Architecture, alert format, providers, runbook |
| `.claude/skills/` | Playbooks: add-data-provider, debug-workflow-run, tune-alerts, add-indicator |

## Hard rules
1. **Never fabricate data.** If a provider fails, record the failure and return nothing. No simulated or remembered numbers.
2. **Never log or commit secrets.** Keys come from environment variables. Use `get_logger()` from `botlog` (it masks keys) and `providers.base.redact()` on error text. Send keys in headers, not URLs.
3. **Public repo storage.** Only FRED, CFTC, EIA and GDELT trend data may be written to the repo. Twelve Data, Finnhub and FMP data stays in memory for the run.
4. **One writer per state file** (table in `guides/ARCHITECTURE.md`). Two workflows writing one file makes pushes collide.
5. **Respect rate limits.** GDELT: one request per 5.5 s. cron-job.org: 5 job creations per minute, 100 API requests per day. Twelve Data free: a few credits per minute. Keep alert-time calls minimal.
6. **The alert format is a contract.** The answer in `bot_memory.BIAS_INSTR` (one line per followed market, then STORY, OUTLOOK, CHANGED, CONFIDENCE, WATCH: eight lines, nine with Nasdaq) must stay in sync with `parse_conclusion`, `CARDS` and `render_conclusion`; all four are built from `assets.py`. Grading depends on the bias labels.
7. **Telegram messages use HTML via `formatting.py`.** Escape all dynamic text with `fmt.esc`. The sender falls back to plain text if Telegram rejects the layout. Messages are chunked at 3900 characters. Times shown to people are IST.
8. **One alert per release time.** Events in the same minute are analysed together (`ReleaseGroup` in `news_analysis.py`). Only the first logged record of a group carries the AI view, so the track record counts it once.
9. **Never hard-code a Gemini model name.** Models are retired (HTTP 404) and each has its own quota (HTTP 429). Call `gemini_client.generate()`; pin a model only through `GEMINI_MODEL` / `GEMINI_SCORE_MODEL`.
10. **The AI is optional for delivery.** If Gemini fails, scheduled alerts still send the data (events, actuals, prices, typical past reactions) and retry the analysis for up to 90 minutes. An AI error must never stop an alert or the digest.

## Conventions
- Python 3.12 with `requests` and `yfinance`; no heavy frameworks. Small functions with docstrings; constants at the top of each module.
- Status values: CONNECTED, DELAYED, FAILED, API KEY REQUIRED, UNAVAILABLE. A source counts as CONNECTED only after a real successful call.
- Workflows that commit files run `git pull --rebase` before pushing, and on failure push a warning to the app (and Telegram when it is on).
- Notifications are scarce on purpose (the ring rules in `news_monitor.py`). Anything new that wants to reach the phone goes through `push.send` and must justify the interruption; the app is where everything else goes.

## Items to confirm with a real `providers.check` run
CFTC dataset IDs and field names, EIA series IDs, FMP `/stable` endpoints, Stooq backup symbols, FRED series `PPIFIS` and `PPICPE`, and the plan limits of Twelve Data, Finnhub and FMP. A wrong item appears as UNAVAILABLE with the reason; fix it from the log, never by guessing values.
