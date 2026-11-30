# AGENTS.md

Guidance for AI coding agents working on this repository. Humans: see `README.md`.

## Project
Python bot run by GitHub Actions. It sends Telegram analysis of how news affects Gold, Nasdaq, Oil and the Dollar (DXY, US10Y).
Public repo, zero-cost constraint: no paid services, no always-on server.

## Commands
```bash
pip install -r requirements-news.txt
python -W ignore -m unittest tests.test_providers_offline tests.test_grouping_offline tests.test_gemini_offline   # offline, mocked, no keys
python -m providers.check        # REAL network check of every provider; needs the API keys in the environment
```
Always run the offline tests before committing. They prove code paths, not that a real API works.

## Repo map
| Path | Role |
|---|---|
| `news_analysis.py` | Scheduled events: groups same-time events, pre/post alerts, Telegram helpers, prices (`price_snapshot`), Gemini call, prompts |
| `news_monitor.py` | Breaking news scoring, price shocks, Telegram commands, outcome grading hook |
| `weekly_preview.py` | Sunday preview and digest; `week_text()` also feeds `/week` |
| `schedule_jobs.py` | Creates one-off cron-job.org jobs (offsets -10, +2, +7, +15 min) |
| `bot_memory.py` | History records, outcome grading, history prompt blocks, alert format parse/render |
| `gemini_client.py` | All Gemini calls; discovers the current model at run time and survives retired models |
| `bot_chart.py` | 6-hour price chart image |
| `backfill_history.py` | One-time 3-year history from FRED + Yahoo (+ optional Gemini forecasts) |
| `providers/` | One module per data source, `base.py` plumbing, `hub.py` context/validation/status |
| `tests/` | Offline tests with mocked responses |
| `docs/index.html` | Static dashboard (reads JSON from raw.githubusercontent.com) |
| `guides/` | Architecture, runbook, providers, alert format |
| `.claude/skills/` | Playbooks: add-data-provider, debug-workflow-run, tune-alerts, add-indicator |

## Hard rules
1. **Never fabricate data.** If a provider fails, record the failure and return nothing. Do not substitute simulated or remembered numbers.
2. **Never log or commit secrets.** Keys come from environment variables only. Use `providers.base.redact()` on any error text. Prefer headers over query strings for keys.
3. **Public repo storage limits.** Only FRED, CFTC, EIA and GDELT trend data may be written to the repo (`data_snapshot.json`). Twelve Data, Finnhub and FMP data stays in memory for the run.
4. **One writer per state file** (see `guides/ARCHITECTURE.md`). Do not make two workflows write the same file; pushes will collide.
5. **Respect rate limits.** GDELT: one request per 5.5 s. Twelve Data free: few credits per minute. Keep alert-time calls to the minimum.
6. **Alert format is a contract.** The 9-line answer in `bot_memory.BIAS_INSTR` must stay in sync with `parse_conclusion`, `CARDS`, `render_conclusion` and the tests.
7. **Telegram messages are plain text**, chunked at 3900 characters. Times shown to users are IST.
8. **One alert per release time.** Events at the same minute are analysed together (`news_analysis.main`). Only the first logged record of a group carries the AI view, so the track record counts it once.

9. **Never hard-code a Gemini model name.** Google retires models (a retired name answers 404). Go through `gemini_client.generate()`; pin a model only with the `GEMINI_MODEL` / `GEMINI_SCORE_MODEL` environment variables.

## Conventions
- Python 3.12, `requests` and `yfinance`, no heavy frameworks. Keep modules small and testable.
- New provider behaviour is covered by a mocked test in `tests/test_providers_offline.py`.
- Status values: CONNECTED, DELAYED, FAILED, API KEY REQUIRED, UNAVAILABLE. A source is CONNECTED only after a real successful call.
- Workflows that commit files use `git pull --rebase` before pushing and send a Telegram warning on failure.

## Known unverified items (confirm with a real `providers.check` run)
CFTC dataset IDs and field names, EIA series IDs, FMP `/stable` endpoints, Stooq backup symbols, FRED series `PPIFIS` and `PPICPE`, and plan limits of Twelve Data, Finnhub and FMP. A wrong item shows up as UNAVAILABLE with the reason; fix it from the log, never by guessing values.
