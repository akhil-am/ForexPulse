---
name: debug-workflow-run
description: Diagnose why a news-bot alert did not arrive, arrived late or wrong, or why a GitHub Actions workflow failed. Use for missing Telegram alerts, failed runs, stale status or duplicate commits.
---

# Debug a missing or failed alert

1. **Identify the path.** Scheduled event -> `news-impact.yml`. Breaking news, shocks, commands -> `news-monitor.yml`. Provider data -> `data-refresh.yml`. Preview -> `weekly.yml`.
2. **Check the trigger.** For scheduled events confirm cron-job.org has jobs named `NI|<yyyymmddhhmm>` (UTC) around the event. If not, run **Schedule News Jobs** and read its log (`slots needed`, `jobs created`).
3. **Read the run log** for the printed reason: `Nothing due.`, `waiting for actuals`, `feed failed`, `scoring/analysis failed`, `ERROR:`.
4. **Check state files** for what was already sent: `news_state.json` key `G|<release time>` has `pre`, `post`, `actuals`, `pending`; `news_seen.json` has hashes and the failure counter.
5. **Check timing windows** in `news_analysis.py`: PRE 5-20 min before, POST 1-90 min after, `GROUP_WAIT_MIN`.
6. **Check providers:** `source_status.json` or `/sources`. Provider problems degrade the data block but must not stop alerts; if they do, that is a bug (`data_hub.context()` must never raise).
7. **Check Gemini:** quota or key errors appear as `scoring/analysis failed`; three in a row triggers a Telegram warning.
8. **Reproduce locally:** run the entry point (`python news_analysis.py`, `python news_monitor.py`) with the same environment variables and read the timestamped log. Patch `load_events`, `now_utc`, `gemini` and `telegram` in a small script if you need to replay a specific moment.
9. **Push rejected or conflicting commits:** a file has two writers. Fix ownership using the table in `guides/ARCHITECTURE.md`.

Never print secrets while debugging; use `redact()`.
