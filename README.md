# ForexPulse News Impact Bot

An app with phone alerts that explain how high-impact news affects **Gold, Oil and the US Dollar** (with the US 10Y yield). Nasdaq can be followed too: set the repo variable `TRACK_NASDAQ` to `on`.
The bot remembers past events and uses them in every new analysis. It runs free on GitHub Actions, with cron-job.org as the clock.
Macro interpretation only, not financial advice.

## What you get
| Feature | How it works |
|---|---|
| Scheduled releases | Reads the ForexFactory calendar. One pre-release brief (about 10 min before) and one post-release analysis per release time, covering every event at that time |
| Breaking news | Free RSS and Google News headlines, scored 1-10 by AI and grouped into stories. A new story at 8+ alerts at once; a 7 alerts once the market reacts (at once when markets are shut); later headlines on a story alert only when they add a new fact, otherwise they are listed under the alert and fed to the next analysis. Sharp price moves trigger an alert with a chart |
| Notifications | Few and important: through the app's web push. Every scheduled high-impact release notifies. Breaking news notifies only for a 10, a new story at 9, or a story the market moves hard on within the hour; one story at most every 6 hours, and apart from 10s at most 3 a day. Everything else is analysed and waits in the app. Telegram is a backup channel, off unless the repo variable `TELEGRAM` is `on`, and then carries only what notifies |
| Alert content | Event list with forecast, previous and actual, key prices, a conclusion card for Gold, Oil and the Dollar (and Nasdaq when followed), outlook, what changed, confidence, what to watch, and the data sources used |
| Memory | About 3 years of backfilled reactions plus live alerts, graded after 1, 4 and 24 hours |
| Data sources | Yahoo Finance, FRED, CFTC, GDELT, Twelve Data, Finnhub, FMP and EIA, validated and shown on a status dashboard |
| Weekly digest | Sunday summary of how the bot's views performed (the week-ahead preview is optional) |
| Telegram commands (when Telegram is on) | `/today` `/week` `/prices` `/gold` `/nasdaq` `/oil` `/dollar` `/history CPI` `/digest` `/sources` (answered within about 10 minutes) |
| Dashboard | `docs/index.html` on GitHub Pages: source status, hit rates, past reactions |

## How it fits together
```
cron-job.org  --exact release times-->  news-impact.yml   -> news_analysis.py  --+
cron-job.org  --every 10 minutes----->  news-monitor.yml  -> news_monitor.py  ---+--> Gemini --> Telegram
GitHub cron   --8 AM, 2 PM, 8 PM IST->  schedule-news-jobs.yml (creates the exact-time timers)
GitHub cron   --every 6 hours-------->  data-refresh.yml  -> providers.check (real status check)
GitHub cron   --Sunday---------------->  weekly.yml        -> weekly_preview.py
                providers/ (data hub) + bot_memory.py (history, grading) feed every analysis
```
More detail: `guides/ARCHITECTURE.md`.

## Workflows
| File | Trigger | Purpose |
|---|---|---|
| `news-impact.yml` | cron-job.org at exact event times | Pre- and post-release alerts for scheduled events |
| `news-monitor.yml` | cron-job.org every 10 min (GitHub fallback every 20) | Breaking news, price shocks, commands, outcome grading |
| `schedule-news-jobs.yml` | GitHub cron 3 times a day | Creates one-off cron-job.org timers for the next 24 hours (paced to the service's rate limit) |
| `data-refresh.yml` | Every 6 hours | Really calls every data provider; writes `source_status.json` and `data_snapshot.json` |
| `weekly.yml` | Sunday | Weekly digest. The week-ahead preview is sent only if the repo variable `SEND_WEEK_AHEAD` is `1` |
| `health-check.yml` | Manual, and daily at 7 AM IST | Checks secrets, Telegram, Gemini, the cron-job.org timers, the monitor's 10-minute cadence and recent runs. A manual run always reports to Telegram; the daily run messages you only when something is wrong |
| `backfill.yml` | Manual | Builds the 3-year history (run once) |

## Setup
1. Add all files to the repository, keeping the folders (including the hidden `.github` and `.claude`).
2. Add the secrets below (Settings > Secrets and variables > Actions) and set Settings > Actions > General > Workflow permissions to **Read and write**.
3. Run these once from the Actions tab, in order: **Health Check** (confirms secrets, Telegram and Gemini), **Data Sources Check**, **Backfill History**, **Schedule News Jobs**, **Breaking News Monitor**.
4. In cron-job.org add one job that POSTs `{"ref":"main"}` every 10 minutes to
   `https://api.github.com/repos/<owner>/<repo>/actions/workflows/news-monitor.yml/dispatches`
   with headers `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `User-Agent: cronjob`, `Content-Type: application/json`.
5. Optional: Settings > Pages > Deploy from branch `main`, folder `/docs`, for the dashboard.

### Secrets
| Name | Needed for |
|---|---|
| `VAPID_PRIVATE_KEY`, `WEB_PUSH_SUBSCRIPTION` | Phone notifications through the app (the bell in the app gives the subscription) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Only when the Telegram backup is switched on |
| `GEMINI_API_KEY` | Analysis and scoring |
| `FRED_API_KEY` | Macro data and the backfill |
| `CRONJOB_API_KEY`, `GH_DISPATCH_TOKEN` | Creating the exact-time timers |
| `EIA_API_KEY`, `FINNHUB_API_KEY`, `TWELVEDATA_API_KEY`, `FMP_API_KEY` | Optional extra data |
| `TELEGRAM_CHAT_IDS` | Optional: friends' chat IDs, comma-separated |
| `CFTC_APP_TOKEN` | Optional: higher CFTC rate limit |

Optional repository variables: `TELEGRAM=on` (switch on the Telegram backup channel; off when unset), `GEMINI_GROUNDING=0` (turn off live web search to save quota), `GEMINI_MODEL` (pin one model), `SEND_WEEK_AHEAD=1`.

## Principles
- A failed data source is reported as unavailable. Data is never invented or silently replaced.
- Only public-domain data (FRED, CFTC, EIA, GDELT trends) is stored in the repo. Twelve Data, Finnhub and FMP data is used in memory only.
- API keys live only in GitHub Secrets and are masked in logs.
- Gemini models are discovered at run time. A retired or out-of-quota model is skipped, and if the AI is unavailable the alert still goes out with plain data.
- cron-job.org limits: creating jobs is paced (5 per minute), and the scheduler is safe to rerun.

## Known limits
Alerts arrive about 2-5 minutes after a release. Free news feeds lag a few minutes. Daily history uses close-to-close moves. Hit rates need several weeks of data before they mean much.

## Working on this repo with an AI agent
Read `AGENTS.md` (Claude Code reads `CLAUDE.md`, which points to it). Task playbooks are in `.claude/skills/`.
