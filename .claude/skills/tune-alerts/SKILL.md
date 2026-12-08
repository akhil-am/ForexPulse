---
name: tune-alerts
description: Change how often and what the news bot alerts on (thresholds, keywords, RSS feeds, shock sensitivity, timing windows, currencies, recipients, alert wording). Use when alerts are too many, too few, too slow or worded wrong.
---

# Tune alerts

Find the knob and change one thing at a time.

| Goal | Where |
|---|---|
| Fewer/more breaking alerts | `ALERT_THRESHOLD` (env in `news-monitor.yml`, default 7), `MAX_ALERTS_PER_RUN` in `news_monitor.py` |
| Which headlines are considered | `FEEDS`, `GOOGLE_QUERIES`, `KEYWORDS` in `news_monitor.py` |
| Price-shock sensitivity | `SHOCKS` (percent over 15 min per asset), `SHOCK_COOLDOWN_MIN` |
| Which scheduled events | `CURRENCIES` and `EXTRA_KEYWORDS` env in `news-impact.yml`, `schedule-news-jobs.yml`, `weekly.yml` (keep them identical) |
| When scheduled alerts fire | `OFFSETS_MIN` in `schedule_jobs.py`; `PRE_WINDOW`, `POST_WINDOW`, `GROUP_WAIT_MIN` in `news_analysis.py` (the windows must cover the offsets) |
| Who receives alerts | `TELEGRAM_CHAT_ID` plus `TELEGRAM_CHAT_IDS` secrets |
| Wording and tone of the analysis | `SYSTEM_RULES` and the prompt functions in `news_analysis.py` / `news_monitor.py` |
| Card layout | `bot_memory.BIAS_INSTR` and `render_conclusion` (see `guides/ALERT_FORMAT.md`) |
| What counts as a hit | `FLAT_BAND` and `HORIZONS` in `bot_memory.py` |

Rules: keep alert-time calls light (rate limits), keep `CURRENCIES` consistent across workflows, and never remove the bias labels from the format. After a change, explain its effect on alert volume or timing.
