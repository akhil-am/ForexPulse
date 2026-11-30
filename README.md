# ForexPulse News Impact Bot

Telegram alerts that explain how high-impact news affects **Gold, Nasdaq, Oil and the US Dollar (DXY, with the US 10Y yield)**.
It remembers past events and uses them in new analysis. Runs free on GitHub Actions. Macro interpretation, not financial advice.

## What it does
| Feature | How |
|---|---|
| Scheduled releases | ForexFactory calendar. ONE pre-release brief (about 10 min before) and ONE post-release analysis per release time, covering every event at that time |
| Breaking news | Free RSS and Google News headlines, scored 1-10 by AI; alerts for market-moving stories; price-shock detection |
| Alert content | Four cards (Nasdaq, Gold, Oil, Dollar), key story, 1-7 day outlook, what changed, confidence, what to watch, chart, data sources used |
| Memory | About 3 years of backfilled reactions plus live alerts, graded after 1h, 4h and 24h |
| Data sources | Yahoo, FRED, CFTC, GDELT, Twelve Data, Finnhub, FMP, EIA, validated, with a status dashboard |
| Weekly | Sunday week-ahead preview and track-record digest |
| Telegram commands | /today /week /prices /gold /nasdaq /oil /dollar /history CPI /digest /sources (answered within about 10 min) |
| Dashboard | `docs/index.html` on GitHub Pages: source status, hit rates, past reactions |

## How it fits together
```
cron-job.org ──(exact event times)──► news-impact.yml ──► news_analysis.py ─┐
cron-job.org ──(every 10 min)───────► news-monitor.yml ─► news_monitor.py ──┤
GitHub cron ──(daily 8 AM IST)──────► schedule-news-jobs.yml (creates the exact-time jobs)
GitHub cron ──(every 6 h)───────────► data-refresh.yml ──► providers.check ┤
GitHub cron ──(Sunday 7 PM IST)─────► weekly.yml ─► weekly_preview.py      │
                                                                           ▼
 providers/ (data hub, validation) + bot_memory.py (history, grading) ──► Gemini ──► Telegram
```
Details: `guides/ARCHITECTURE.md`.

## Workflows
| File | Trigger | Purpose |
|---|---|---|
| `news-impact.yml` | cron-job.org, exact event times | Pre/post-release alerts for scheduled events |
| `news-monitor.yml` | cron-job.org every 10 min (GitHub fallback every 20) | Breaking news, price shocks, commands, outcome grading |
| `schedule-news-jobs.yml` | Daily 02:30 UTC (8 AM IST) | Creates one-off cron-job.org jobs for the next 24 h |
| `weekly.yml` | Sunday 13:30 UTC | Week-ahead preview and digest |
| `data-refresh.yml` | Every 6 h | Offline tests, then a REAL check of every provider; writes status and snapshot |
| `backfill.yml` | Manual | Builds the 3-year history (run once) |

## Secrets (Settings > Secrets and variables > Actions)
| Name | Needed for |
|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Sending alerts (shared with the ForexPulse alert bot) |
| `GEMINI_API_KEY` | Analysis and scoring |
| `FRED_API_KEY` | Macro data and the backfill |
| `CRONJOB_API_KEY`, `GH_DISPATCH_TOKEN` | Creating exact-time jobs |
| `EIA_API_KEY`, `FINNHUB_API_KEY`, `TWELVEDATA_API_KEY`, `FMP_API_KEY` | Optional extra data |
| `TELEGRAM_CHAT_IDS` | Optional: friends' chat IDs, comma-separated |
| `CFTC_APP_TOKEN` | Optional: higher CFTC rate limit |

## First-time setup
1. Add all files, keeping folders (including hidden `.github` and `.claude`).
2. Add the secrets. Set Settings > Actions > General > Workflow permissions to Read and write.
3. Run in this order from the Actions tab: **Data Sources Check**, **Backfill History**, **Weekly Preview and Digest**, **Schedule News Jobs**, **Breaking News Monitor**.
4. In cron-job.org add a job every 10 min that POSTs to the `news-monitor.yml` dispatch URL (same setup as your existing job).
5. Settings > Pages > Deploy from branch `main`, folder `/docs`.
Full operations guide: `guides/RUNBOOK.md`.

## Rules the bot lives by
- A failed data source is shown as unavailable. Data is never invented or silently replaced.
- Only public-domain data (FRED, CFTC, EIA, GDELT trends) is stored in this public repo. Data from Twelve Data, Finnhub and FMP is used in memory only.
- API keys live only in GitHub Secrets and are redacted from logs.
- Gemini model names are discovered at run time, so a retired model does not stop the bot.

## Known limits
Alerts take about 2-5 minutes after a release. Free news feeds lag a few minutes. Daily history uses close-to-close moves. Hit rates need weeks of data before they mean much.

## Working on this repo with an AI agent
Read `AGENTS.md` (Claude Code reads `CLAUDE.md`, which points to it). Task playbooks are in `.claude/skills/`.
