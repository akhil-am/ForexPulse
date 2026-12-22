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

**Usage and cost** (`gemini_usage.py`): every call is recorded with its purpose (found from the code that asked), model, input, cached, answer and thinking tokens, Google Search queries, attempts, response time and an ESTIMATED cost from `gemini_prices.json` (edit that file when Google's prices change; Google AI Studio has the real bill). `python gemini_usage.py` prints the report; the Record tab shows spend by purpose. Two hand-run checks of the technical view: **Technical replay** (`chart_replay.py`, free: the event engines on past candles) and **Technical benchmark** (`chart_bench.py`, PAID with a spend limit, three modes: `snapshots` - isolated moments, chart only against chart + Market Bias, graded on direction with simple baselines and on what became of the scenarios; `stability` - the same request twice; `stateful` - the live engine walked through past days with its own memory and theses). Market data is provider-independent (`chart_read.PROVIDERS`, repo variable `MARKET_DATA`: `yahoo`, about 10 minutes behind, or `bridge`, live, with Yahoo for depth and as the stated fallback). Budgets are optional repo variables in rupees (`GEMINI_BUDGET_DAY`, `GEMINI_BUDGET_MONTH`, `GEMINI_BUDGET_WARN`, `GEMINI_BUDGET_HARD`); none are set by default (tracking only).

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
| `news_seen.json` | news-monitor | Headline hashes, recent topics, shock cooldowns, Telegram offset, failure counter; open stories and held follow-ups; the `b44` block: first-run time and build, and per-day counters of analyses performed, held, released, folded and bypassed (by reason) and of day views rebuilt (by reason) or avoided; B49: the `b49` block (first run, shadow and filter start, `builds`: each build's first production run), headlines B48's cap order left waiting (`deferred`, measurement only), the gold shadow buffer (`gold_buffer`, copies only, at most 300 headlines / 6 h) and its call state (`gold_shadow`: last call, calls today, sample method) |
| `gold_shadow.jsonl` | news-monitor | B49.2: the hourly gold-only shadow verdicts on buffered headlines (gold relevance, gold score, channels, protected category, validation status, the B48 score, what decide() would do and the path each gives - now/watch/note/none - and the minutes from publication to scoring and to judging), omitted headlines, and gold-driver headlines B48's cap order never scored ("aged_out"). Never read by production; 7 days |
| `macro_state.json` | news-monitor | Hourly mode only (`NEWS_ANALYSIS_MODE=hourly`, `macro_hourly.py`): the collected-headline buffer (id, title, outlet, URL, publication and collection time UTC, fingerprint, story group, status pending/processed, batch id, held-over count, the read's score for its group), fingerprints and URL keys seen (36 h); about 1.6 MB at 250 new headlines an hour (gold_shadow.jsonl, ~0.7 MB, is not written in hourly mode), the hour-slot scheduler (last slot read, tries, failed and reused slots), release groups already read, the rolling story memory (facts apart from interpretation, at most 12 stories), batches, failures and daily call counts. Absent in legacy mode. See `guides/HOURLY_MACRO_MIGRATION.md` |
| `data_snapshot.json`, `source_status.json` | data-refresh | Public-domain data and provider status (no secrets) |
| `fed_statements.json` | news-impact | The last 6 FOMC statements (public domain), so each new one can be compared with the previous |
| `chart_read.json`, `chart_read_log.json` | news-monitor | The technical view of gold (chart only: structure, developing pressure and its stage, regime, scenarios), made when the event engine finds new evidence, when the chart changed materially, or at the heartbeat; with timing (data age, detection delay, wait, Gemini latency) and its 1h/4h/24h grades. Kept apart from the day view (`daily_bias.json`), which it never changes |
| `chart_watch.json` | news-monitor | The technical event engine's state: last check, events already read, developments not yet read (carried through gap waits and Gemini outages), areas and kinds recently read, the chart fingerprint at the last read, requests avoided by reason, Gemini outage, API calls/tokens/latency per day, quota back-off; B50: each held event's reason and earliest read time (`open`, `carry`: `why`, `eligible_at`, `decisive`), decisive bypass reads and the levels that started them (`bypasses`, `bypass_levels`), and each build's first check and commit (`builds`) |
| `market_state/GOLD.json` | news-monitor | The technical view's memory: open zones under stable ids with their history, liquidity status and what followed each pool taken, structure, recent reads with their control assessment, each read's scenarios tracked as expectations against price (fulfilled, invalidated, area reaction as expected / weaker / opposite, stalled, expired), a chronological narrative of developments, reads and outcomes (3 days), and the market theses - at most one per horizon (15m, 1H, 4H), each with its original assessment (never reset), its revisions and reasons, its current reading, and code's ending. Facts are updated on every check, read or not; the zones and measures at the last read are kept for comparison |
| `chart_ledger.jsonl` | news-monitor | The technical view's evaluation ledger: every scenario and thesis, in full, each time it is created or changes (one JSON per line, 120 days). Memory keeps only recent ones; the self-check and the benchmarks read this |
| `usage/news_monitor.json`, `usage/news_analysis.json` | news-monitor, news-impact (each its own) | Gemini calls per day by purpose with tokens, retries, searches and estimated cost (92 days), and the last 300 calls in detail |
| `strategy/*.md` | the owner only | The chart method Gemini is given on every call (permanent memory), versioned in `strategy/VERSION.md`. No code writes here |

## Memory and grading
- A record holds: event, actual/forecast/previous, surprise, prices at alert (`ref`), reaction, the AI view and its direction per asset (`bias`).
- Outcomes: percent move since the alert (US10Y in basis points) at 1h, 4h, 24h. A view is a **hit** if the move exceeds 0.15% in the stated direction (`up`, `down`) or stays within it (`flat`).
- `history_block_multi()` feeds the AI: average event-day reactions by surprise bucket, the most recent similar events, and the track record.

## Timing facts
Pre-release brief about 6:52 PM for a 7:00 PM IST release; post-release about 7:04 PM. US data at 8:30 ET is 7:00 PM IST in winter, 6:00 PM IST in summer; the code reads real times from the feed.
