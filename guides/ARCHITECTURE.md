# Architecture

## Flows
**Scheduled events** (`news-impact.yml` -> `news_analysis.py`)
1. `schedule-news-jobs.yml` runs at 8 AM, 2 PM and 8 PM IST and creates cron-job.org timers at -10, +2, +7 and +15 minutes around every release in the next 24 hours. cron-job.org allows 5 creations per minute, so `schedule_jobs.py` creates one timer every 13 seconds, waits out a 429, skips timers that already exist and exits non-zero if some are still missing (the workflow then sends a warning).
2. Each job triggers `news-impact.yml`. The script loads the ForexFactory feed (red events plus `EXTRA_KEYWORDS`, for `CURRENCIES`), groups events by release minute and, per group:
   - **PRE** (5-20 min before): history + data block + live prices -> Gemini -> one brief.
   - **POST** (1-90 min after): gets every actual (feed, else Gemini web search marked with `*`), waits up to `GROUP_WAIT_MIN` for stragglers, then sends one combined analysis and a chart.
   - **UPDATE**: a late actual after the main alert gets a short message only.
3. State: `news_state.json` (key `G|<release time>`), so each stage is sent once.

**Breaking news** (`news-monitor.yml` -> `news_monitor.py`), every ~10 minutes
1. Answer Telegram commands (`getUpdates`; only chats in the recipient list).
2. `bot_memory.fill_outcomes()` grades older alerts.
3. Fetch RSS and Google News, keep recent keyword matches not seen before, score them in ONE cheap Gemini call (threshold `ALERT_THRESHOLD`), alert on high scores with live search verification.
4. Price-shock check: sharp 15-minute move with no scheduled event nearby -> "why is it moving" analysis.

**Messages** are built with `formatting.py` (Telegram HTML; the sender falls back to plain text if Telegram rejects the layout). **Logs** use `botlog.py` (timestamps, levels, secret masking).

**AI calls** go through `gemini_client.py`: it lists the models your key can use, picks the newest stable flash (analysis) and flash-lite (scoring), and switches to the next one if a model is retired. The key is sent in a header, never in the URL.

**Data layer** (`providers/`)
- `hub.context()` builds a VERIFIED DATA BLOCK for the AI: FRED/CFTC/EIA from `data_snapshot.json` when fresh (36 h), others live in parallel with a timeout. Failed sources are listed as unavailable.
- `data-refresh.yml` runs `providers.check` every 6 h: real calls to every provider, writes `source_status.json` and the snapshot.
- `fed_statement.changes_for()` runs only for a Fed decision: it fetches the new FOMC statement from federalreserve.gov, compares it sentence by sentence with the stored previous one, and adds the edits to both the prompt and the alert. Any failure is logged and skipped, never fatal.

## State files (one writer each)
| File | Written by | Contains |
|---|---|---|
| `news_state.json` | news-impact | Sent stages and actuals per release group |
| `history_scheduled.json` | news-impact, backfill | One record per released event (backfill rows marked `backfill: true`, never trimmed) |
| `history_breaking.json` | news-monitor, backfill | Breaking/shock alerts and curated shocks |
| `outcomes.json` | news-monitor | 1h/4h/24h moves and hit/miss per alert |
| `news_seen.json` | news-monitor | Headline hashes, recent topics, shock cooldowns, Telegram offset, failure counter |
| `data_snapshot.json`, `source_status.json` | data-refresh | Public-domain data and provider status (no secrets) |
| `fed_statements.json` | news-impact | The last 6 FOMC statements (public domain), so each new one can be compared with the previous |

## Memory and grading
- A record holds: event, actual/forecast/previous, surprise, prices at alert (`ref`), reaction, the AI view and its direction per asset (`bias`).
- Outcomes: percent move since the alert (US10Y in basis points) at 1h, 4h, 24h. A view is a **hit** if the move exceeds 0.15% in the stated direction (`up`, `down`) or stays within it (`flat`).
- `history_block_multi()` feeds the AI: average event-day reactions by surprise bucket, the most recent similar events, and the track record.

## Timing facts
Pre-release brief about 6:52 PM for a 7:00 PM IST release; post-release about 7:04 PM. US data at 8:30 ET is 7:00 PM IST in winter, 6:00 PM IST in summer; the code reads real times from the feed.
