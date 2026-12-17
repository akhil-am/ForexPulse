# Hourly macro engine - rollback

Three levels, fastest first. None of them overwrites data written after the switch.

## 1. Switch back (seconds, no code change) - use this first
Repo -> Settings -> Secrets and variables -> Actions -> Variables -> New repository variable: `NEWS_ANALYSIS_MODE` =
`legacy`. (Deleting it does NOT switch back: the workflows default to `hourly` when it is unset.)

- The next monitor run is the legacy pipeline again: scoring, stories, breaking analysis, shocks, gold shadow, day view.
- Legacy reads the last hourly view in `daily_bias.json` as its previous view and rebuilds as soon as a new alert or
  release lands (test 22). The app keeps showing the hourly view until then.
- Legacy re-checks only headlines from the last 45 minutes, so up to ~45 min of news is scored once more (about five
  scoring calls). Headlines still pending in `macro_state.json` are not re-read by legacy; they stay in the file.
- `macro_state.json` stays in the repo untouched (legacy never writes it), so switching back to hourly later resumes
  from it. Delete it only if you want a clean start; nothing else reads it.
- Both workflows (news-monitor and publish-app) read the same repo variable: one setting switches both.

## 2. Revert the code (minutes) - if the switch is not enough
Code and data are separate commits. Revert only the merge of `feature/hourly-macro-engine`:

```bash
git checkout main && git pull
git revert -m 1 <merge commit sha>      # or: git revert <first>^..<last> for a fast-forward merge
git push origin main
```
The data files committed since (history, logs, `daily_bias*.json`, usage, technical state) are kept, because a revert
touches only the files the merge changed: `news_monitor.py`, `app_data.py`, `gemini_usage.py`, `docs/index.html`,
`docs/sw.js`, two workflows, the guides, `macro_hourly.py`, `macro_compare.py` and the new test.

## 3. Restore the pre-migration code exactly (last resort)
Restore the code files from the backup without touching any data file:

```bash
git checkout main && git pull
git checkout pre-hourly-macro -- '*.py' providers .github/workflows docs/index.html docs/sw.js tests guides AGENTS.md
git rm -q --cached macro_hourly.py macro_compare.py tests/test_hourly_offline.py 2>/dev/null; rm -f macro_hourly.py macro_compare.py tests/test_hourly_offline.py
git commit -m "Restore pre-hourly-macro code (data kept)" && git push origin main
```
(`backup/pre-hourly-macro` works the same as the tag.) Never `git reset --hard` to the backup on `main`: that would
throw away every data commit made since (history, grades, technical memory, usage).

## Checks after any rollback
- One monitor run log shows "scored N of M headlines" (legacy) and no "hourly mode" line.
- `daily_bias.json` gets a legacy rebuild (no `mode` field) at the next alert or release.
- The app's Market Bias card no longer shows "Last read: ... hourly".
- The technical view and PaperLab files carried on throughout; nothing to restore there.
