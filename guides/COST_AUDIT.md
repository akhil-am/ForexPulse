# B39 – Gemini cost and quality audit

This report covers how B39 changed the cost of Gemini calls without lowering the quality of the analysis. **Measured** means something was run, either in tests here or in a replay on synthetic candles. **Estimated** means a calculation from token counts and list prices. No B39 figure comes from the live app yet, because b36–b38 were never deployed. Once B39 is live, the usage ledger gives real token counts.

## 1. Inefficiencies found in B38

| # | Finding | Type | Fixed in B39 |
|---|---|---|---|
| 1 | The technical view was read every hour while the market was open, even when nothing had changed. These routine reads made up 17–28 of the reads per synthetic scenario. | cost | Yes |
| 2 | A significant development that arrived inside the minimum gap was only detected on the candle after the last check. If no read followed straight away, it was silently dropped. | **quality bug** | Yes (developments are now carried until read) |
| 3 | The same development at the same area, for example a second sweep of the same low on the same volume, started a new read. | cost | Yes (repeat suppression) |
| 4 | A read that failed or gave an unusable answer could be retried on every check (every 10 minutes) with no wait. | cost | Yes (a failed read now waits its gap) |
| 5 | The chart facts (`market_state`) were updated only on a read. During a Gemini outage, developments aged out and were lost. | quality | Yes |
| 6 | Only technical calls were counted. There was no cost per purpose, no retry, search or thinking counts, and no figures in rupees. | visibility | Yes (usage ledger) |
| 7 | A fixed cap of 40 reads a day could block significant reads on an active day while saving nothing on a quiet one. | quality and cost | Replaced: reads now follow the evidence, with a safety fuse of 96 a day and optional budgets |
| 8 | State files were written in place, so a run that died mid-write could leave a truncated file. | reliability | Yes (atomic writes) |
| – | Grounding is used correctly. The technical view, day view, scoring and reformat calls run without Google Search. Release and breaking-news analyses use it for verification. | audit | No change needed |
| – | Day-view and news prompts are below the 4,096-token minimum for implicit caching. Making them cacheable would mean changing the existing prompts. | cost | **Not changed** (existing analysis left untouched). I'll revisit this once the ledger has measured how much they cost |
| – | Compressing the strategy knowledge (about 8,100 tokens) would save about ₹0.05 per read once it is cached, and could lose knowledge. | quality | Not done |

## 2. Files changed

- **New:** `gemini_usage.py`, `gemini_prices.json`, `guides/COST_AUDIT.md`
- **Changed:**
  - `gemini_client.py`: every call is recorded, and the optional hard budget is checked before calling.
  - `chart_read.py`: B39 scheduling, carried developments, state kept on every check, timing, reassessment reads, atomic writes.
  - `chart_replay.py`: B38's rules are frozen for comparison, and a B39 engine and avoided-request counts were added.
  - `news_monitor.py`: logs the day's estimated spend.
  - `app_data.py`: adds check time, developments since the last read, Gemini outage and spend.
  - `docs/index.html` and `docs/sw.js`: build b39.
  - Both workflows: usage file, budget variables and the technical heartbeat and fuse variables.
  - `guides/ARCHITECTURE.md` and `guides/TECHNICAL_AUDIT.md`.
- **Unchanged:** the day view, the news and release analyses, their prompts, the model choice, thinking, output limits and the Market Bias card.

## 3. Optimisations

- **Adaptive technical reads.** When nothing new has happened, there is no read unless the chart changed materially since the last read, or the heartbeat is due. The default heartbeat was 180 minutes in B39; B41 makes it 120. It is a repo variable.
  - "Material" means:
    - the 1H or 4H trend changed
    - the 1H regime changed
    - the protected swing changed
    - price reached a 1H or 4H area for the first time, or closed through one
    - yesterday's or last week's high or low was taken
    - price moved one ATR from the last read
- **No unnecessary confirmation.** One early sign at a 1H/4H area or at the protected swing, pointing against the current view, is read without waiting for a second check.
- **Carried developments.** A significant development inside a gap or during a Gemini outage is kept for up to 4 hours and read once that is possible. The read uses the latest market state; missed requests are not replayed one by one.
- **Repeat suppression.** A development is not read again if it is the same kind, in the same direction, within 0.5 ATR of an area read in the last 3 hours, and not at least 25% stronger. A different kind of development, one in the other direction or a stronger one is still read. Confirmed structure is never suppressed.
- **Budgets.** These are optional and none are set by default.
  - (B39) At the warning level, only confirmed and significant developments were read, and over the budget only confirmed structure. **B41 removed this**: soft budgets are now information only.
  - A hard limit stops Gemini calls only when you switch it on.
- **Avoided-request counters** by reason are stored in `chart_watch.json`.

## 4. Technical knowledge kept

- The `strategy/` modules 00–22 are sent in full on every technical read, unchanged and byte-identical between calls. A test checks this.
- No selective retrieval and no compression.
- The facts block (structure, zones, liquidity, legs, effort, regime, reactions) is unchanged.
- The memory block (previous view, scenario, evidence for and against, pending conditions, changes since) is unchanged. It now compares against the zones and measures **as they were at the last read**, even though the facts are updated on every check.

## 5. Event detection and scheduling

See `guides/TECHNICAL_AUDIT.md` → "What starts a read". `plan()` replaces `decide()`. `detect()` still finds the same events, and each event now also carries its price level, strength, its location relative to the key areas, and its bar length for the timing figures.

## 6. Prompt construction

- **Fixed instruction (strategy plus guides):** unchanged, so the cache prefix is unchanged.
- **Dynamic part:**
  - On every 6th read, and on each heartbeat, a short reassessment line asks Gemini to form the view from the facts first and only then compare it with memory. This guards against anchoring on earlier conclusions.
  - The events line now also includes carried developments.
- **Macro context (approved 16 Dec):** the Market Bias view in force is added after the chart facts as one timestamped line (direction, strength, its reason, how many minutes old), labelled "not chart evidence". It is left out when it is more than a day old.
  - Gemini returns `macro_relation` (supports, partly supports, contradicts, no relation) and a short note. It is told to read the chart fields from the chart alone and to state any disagreement.
  - This happens inside the existing request, so there is no extra call. Code's own "With Market Bias" verdict stays as it was.
  - The cost is about 80 tokens per read. Repo variable `TECH_MACRO` = 0 turns it off.

## 7. Caching (measured and not measured)

- **Measured here:**
  - The fixed instruction is about 32,400 characters (about 8,100 tokens, estimated at 4 characters per token), above the 4,096-token minimum.
  - It is byte-identical between calls.
  - The dynamic part is about 1,550 tokens (estimated).
- **Not yet measured:** the real cache hit rate across separate GitHub runs. The ledger now records `cachedContentTokenCount` for every call, and the Record tab shows the share of input tokens served from the cache.
- **Explicit caching:** not implemented. Implicit caching already gives 90% off cached tokens with no storage fee (Google's docs, checked 15 Dec). Explicit caching adds storage charges, and runs here are 10 minutes apart. I'll revisit it only if the measured implicit hit rate is low.

## 8. Cost before and after (estimated)

- **Per technical read:** about 9,700 input tokens and about 700–900 answer tokens. Thinking tokens are not measured yet.
  - At $0.75/$3.75 per million tokens, with the cache working: **about ₹0.40–1.40 per read**, depending on thinking.
  - Without the cache: about ₹0.85–1.75.
  - **Prices double on 1 Jan 2027.**
- **Reads per day** (measured in the synthetic replay below):

| Scenario | B38 | B39 |
|---|---|---|
| Trend, fade, reversal | 25.8 | 26.2 |
| Sideways range | 30.5 | 26.5 |
| Quiet drift | 26.0 | **15.3** |

- **What this means for cost:**
  - Savings come mainly on quiet days (about 40% fewer reads).
  - On active days spending stays about the same, by design.
  - Estimated technical cost is ₹10–44 a day for B38 and ₹6–38 a day for B39, before the January price rise.
- **Other calls are not affected by B39.** The day view and news calls were not changed. Their real cost will show in the ledger.

## 9. Analytical quality (synthetic replay, measured; not Gemini's answers)

| Scenario | Engine | Direction flags hit / false | False rate | Turns caught |
|---|---|---|---|---|
| Trend, fade, reversal | B38 | 35 / 0 | 0.00 | 1/1 |
| | B39 | 43 / 0 | 0.00 | 1/1 |
| Range | B38 | 18 / 14 | 0.44 | 12/12 |
| | B39 | 15 / 14 | 0.48 | 11/12* |
| Quiet drift | B38 | 3 / 3 | 0.50 | 0/2 |
| | B39 | 3 / 3 | 0.50 | 0/2 |

\* The one "missed" turn in the range scenario: B39 flagged that direction 30 minutes **before** the hindsight turning point. The same sweep 15 minutes after it was suppressed as a repeat, because it came at the same level with the same volume. The scoring only counts flags after the turn.

None of this tests Gemini's reasoning. A replay cannot do that.

## 10. Detection lag (synthetic, measured)

- **Trend reversal:** flagged after 60 minutes in B39, against 120 minutes in B38. The carried development fixed this.
- **Range:** the median lag is 75 minutes for both. B39 was 15 minutes faster on 5 turns and equal on 6.
- **Live timing:** each read now records the data age, how long after the candle closed the development was detected, how long it waited, and Gemini's response time.

## 11. Tests (run here)

- **Engine tests, all passing:**
  - plan, carry, repeats, material change, heartbeat and budgets
  - watch, including carry after the gap, the Gemini outage being kept and recovered, quota back-off, the time limit and the safety fuse
- **Usage ledger tests:**
  - cost formula with cached and thinking tokens, and the 2027 price
  - failed and blocked calls
  - the hard limit stopping a call
  - purpose and reformat tagging
- **Other checks:**
  - the hook and combined-view tests
  - the end-to-end monitor run (on an empty news log)
  - the app at iPhone size, build b39, no errors
- **Full suite:** 7 older tests fail identically on the live repo code. These are pre-existing test-data drifts, not regressions: t_stories, t_late, t_replay, t_bias, test_appdata, t_lessons, t_push (still expects ntfy).

## 12. Remaining limitations

- The ledger estimates cost; Google AI Studio holds the real bill.
- Calls from a run that times out or crashes before its commit step are not saved to the ledger. The run's state is not saved either, as before.
- The replay cannot know Gemini's view, so live B39 may read somewhat more often than the replay shows, through the "early at an area against the view" rule.
- Thinking tokens and real cache hits are not known until B39 runs live.
- Yahoo data is still about 10 minutes behind.

## 13. Recommended budget configuration (not applied)

1. Run with **no budget for 7 days** (tracking only) and read the Record tab or `python gemini_usage.py`.
2. Then set `GEMINI_BUDGET_MONTH` to about 1.25 times the measured monthly run-rate, `GEMINI_BUDGET_WARN` = 0.8, and `GEMINI_BUDGET_HARD` off. Since B41 the warning level only informs: no read is held back.
3. Use `GEMINI_BUDGET_HARD` = on only if you need a ceiling that is never crossed. It stops every Gemini call, release analyses included.
4. Raise the Google AI Studio cap (₹500 a month) before 1 Jan 2027. The day view and news calls at about ₹17 a day, plus the technical view, already come close to it, and prices double then.

## Decisions taken (16 Dec)

1. **Macro view in the technical read: yes.** See section 6.
2. **Paid test: yes.** Run it from Actions → **Technical benchmark** (`chart_bench.py`).
   - It reads up to 30 past moments twice: chart only, and chart plus the Market Bias view that was in force at that moment. The Market Bias view comes from `daily_bias.json`'s git history, so nothing is invented and nothing is seen after the moment.
   - Both reads are graded on the app's own 0.15% rule at 1h and 4h.
   - It reports:
     - hit rates
     - how often the call matched the macro direction (anchoring)
     - whether structure, pressure and stage stayed the same with macro added
     - tokens, thinking, latency and estimated spend
   - It stops before the spend passes the limit you set (default ₹100). The expected spend is about ₹25–85.
   - The day-view history only starts on 14 Dec, so it works best after a few more trading days.
   - If the macro view turns out to pull the chart reading toward itself, set `TECH_MACRO` = 0.
