# B50: technical monitoring - close timing, decisive bypass, reasons

Build b50, 17 Dec 2026. Scope: `chart_read.py` planner and evaluation only.

**Unchanged:** `detect()` (byte-identical function), the strategy files, `chart_replay.py`, `chart_bench.py`, the market data providers and bridge, the Worker, and the B49.2 news code. The independent technical workflow is B51, decided after 48–72 h of B50 measurements.

## The incident (17 Dec, IST)

At 07:34:02 a read was published: Gold neutral, with three conditions:
- pending: a 15m close above 3,692.0;
- primary scenario invalidated by a close above 3,695.8;
- "A 15m close above 3,695.8 turns view Bullish Slight".

The 07:30–07:45 candle closed at **3,699.40**.

At the 07:52:16 check:
- **Gap:** a 15m CHoCH up through 3,695.8 was held by the 20-minute significant gap (18m14s since the read).
- **Pending:** not seen as met. The candle started before the read, and code compared candle **start** times.
- **Primary scenario:** not tracked, for the same reason.
- **Logs:** nothing about the decision.

The view changed at 08:03:16. That read graded the 07:34 primary scenario "fulfilled" from the next candle, although the 07:45 close had already invalidated it.

A "no earlier read to compare with" note had been stale in `chart_watch.json` since the first B43 run (16 Dec 04:02 UTC).

## Changes

**A. Close timing (from deployment onward; past grades unchanged)**
- **Which closes count:** `check_pending()` and `track_expectations()` judge closes by the candle's **end**. A close after the read counts.
- **The candle forming at the read:**
  - its close counts;
  - its intrabar high and low do not, because they may have come before the read;
  - it is not counted in the horizon, and it is noted on the scenario.
- **Ambiguous outcomes:** when an objective traded and the candle closed beyond the invalidation in the **same** candle, the order isn't established from high, low and close. The status is `ambiguous`, which is neither right nor wrong (`assessment_result`). A thesis ends `ambiguous`.
- **Pending text:** "MET at …" now gives the close time, not the start time.

**B. Decisive bypass**
- **Structured view conditions:** saved with every read (`last_read.view_changes`), in this order:
  1. the primary scenario's invalidation (validated scenario field);
  2. pending conditions that have a level and a side (validated);
  3. bias-change levels from `changes_view`, only with an explicit side (above/below) and a level found in the facts given to Gemini or among the structured levels. Anything else is rejected and kept with its reason (`view_changes_rejected`).
- **What counts as decisive.** These are worked out in the planner from completed candles; `detect()` is unchanged:
  - a pending condition met by a fresh **crossing**: the close before it was not beyond the level;
  - the primary scenario of the view in force invalidated, or reaching its objective;
  - its outcome being ambiguous;
  - a close crossing a validated bias-change level.
- **One read:** all decisive and other unread events of a check are combined into one read. Several conditions met by one candle make one Gemini call.
- **Waiting rule:** a decisive event waits only a 5-minute floor, in practice the next check.
- **Limits:**
  - **One per condition per read:** the event key includes the read time.
  - **Restated conditions:** a condition price already sat beyond at the read is not decisive.
  - **Level cooldown:** a level that already started a bypass read waits the normal gaps for 3 h.
  - **Hourly cap:** at most **3** bypass reads in any rolling hour; after that, the normal gaps apply. This is a per-hour cap, **not a daily cost cap**: the theoretical maximum is 72 bypass reads a day, and the daily fuse of 96 reads still applies.
- **Guards preserved:** the safety fuse, the quota pause and the run-time guard still apply. A held decisive event is carried, with the reason and the next eligible time where it can be known:
  - fuse: next UTC midnight;
  - quota: `quota_until`;
  - run time: the next check.

**C. Ordinary events:** gaps, deduplication, repeat detection and carry are unchanged.

**D. Reasons**
- **Held events:** every held event gets `why` and `eligible_at` in `chart_watch.json` (`open`, `carry`) and a log line (`technical: held …`).
- **Every check:** logs its decision (`technical: no read - …`, `technical: reading now - …`).
- **`timing.waited_min`:** now the longest wait among the events read. It was the first event's wait.

**E. Stale "material" note:** cleared at every planning step and after every read.

**F. Tests:** `tests/test_b50_offline.py` has 17 offline tests, with the incident fixture in `tests/fixtures/b50_incident_20261217.json`.
- **"recorded":** from the repo's files at commits 7b715ca, f3d6adc and 22b3370 (the read, its scenarios and pending conditions, the watch state, the detected CHoCH). The 15m closes 3,687.30, 3,699.40 and 3,699.50 are each sourced.
- **"synthetic":** candle highs and lows, which the repo never stored, made up around the recorded closes. They are not market data.

## Deployment record

`chart_watch.json` → `builds.b50` holds the first check time and the commit (`GITHUB_SHA`). The app footer shows b50.

Compare pre- and post-B50 with:
- `chart_read_log.json` (tier `decisive technical event`, `timing`);
- `chart_watch.json` (`avoided`, `bypasses`);
- `usage/news_monitor.json` (purpose "technical view").

## Cost

**Estimate before measurement:** about **₹2–5/day**. A technical read costs about ₹1.8 (median $0.021 of the last 30). There were 2–4 gap holds a day on 16–17 Dec, and a bypass only adds a read when another trigger lands inside the following gap. The ledger figures replace this estimate after 48–72 h.

## B50.1 stabilization (17 Dec 2026)

Four confirmed defects were fixed. Each has a regression test that fails on the B50 code.

| Defect | Fix |
|---|---|
| The repeat filter dropped a genuinely new decisive event (e.g. a new read's primary invalidation within 0.5 ATR of an area read in the last 3 h): not read for up to 3 h | Decisive events are never treated as repeats. Their keys hold the read that published them. |
| The 3-hour level cooldown matched any decisive level within 0.5 ATR (about 8.5 points), so a distinct level 7 points away waited the normal 20-min gap | The cooldown holds only the SAME condition: same side (above/below), level within $0.60 (`restated_level`). |
| A bypass counted toward the hourly cap only when the read succeeded, so failed or unusable Gemini answers could retry every check (up to 6 calls an hour) | A bypass and its levels count when attempted. |
| Day-view grading aborted on every run since 16 Dec 15:32 IST, because 4 older day views referenced Nasdaq, which is no longer tracked. 30 day views went ungraded | `daily_bias.fill_grades` skips markets no longer followed and grades the rest. The ungraded views are graded on the next runs, from prices, within the existing 2-day window. |

Tests: `tests/test_b50_offline.py` is now 21 tests. 16 deliberate faults were re-introduced one at a time, and every one made a test fail. App b50.1; `chart_watch.json` → `builds["b50.1"]`.
