---
name: add-indicator
description: Add an economic indicator, central-bank decision or market shock to the news bot's 3-year history and live event matching. Use when a release or event is missing from the history or should trigger alerts.
---

# Add an indicator or shock

**Economic release (scheduled)**
1. Use the exact ForexFactory event title, because history matches live events by title (`bot_memory._norm`).
2. Add an entry to `INDICATORS` in `backfill_history.py`: `title`, FRED `series`, `calc` (`pct` month-on-month, `chg` level change, `lin` as published), `vintage` (True when the series is revised, so the first-reported value is rebuilt), tolerance `tol`, `desc`, and `scale`/`fmt` for units (for example claims in thousands). Weekly series use `no_forecast: True`.
3. Confirm the FRED series ID by running **Backfill History** and reading the log: a wrong ID is skipped with an error, never guessed.
4. Make sure the event is analysed live: its currency is in `CURRENCIES`, or its title is in `EXTRA_KEYWORDS` if it is not red.

**Central bank decision:** add the decision date to `FOMC` in `backfill_history.py` (US only; other banks have no free FRED history here).

**Market shock:** add `("YYYY-MM-DD", "short description")` to `SHOCKS` using the first trading day that priced the news. Titles should contain distinctive words (4+ letters) so similar future headlines match.

After editing: run `python -m py_compile backfill_history.py`, run **Backfill History** (re-runs are safe), then check `history_scheduled.json` for the new title and the dashboard indicator list.
