# B42 – Thesis continuity, precision and validation (review of the owner's brief)

The B42 brief was reviewed against the B41 code before anything was built. Where the code was wrong, it was fixed. Where the brief asked for something that would make results look better without making them more correct, the request was challenged and is recorded below.

"Measured" means run here on synthetic candles with Gemini faked. Nothing below shows that Gemini's analysis has improved; that needs the paid benchmark on real data.

## Problems found in B41 (and fixed)

| # | Problem | Effect | Fix |
|---|---|---|---|
| 1 | Each new read set all open scenarios to "superseded" | Reads come about hourly and scenarios lived 12 h, so most were never resolved and the self-check measured little | **Thesis lineage.** Each read says what it does to the active thesis: new, maintained, strengthened, weakened, modified or replaced. Code alone ends a thesis (fulfilled, invalidated, expired). A continued thesis hands tracking to the new primary. A replaced thesis keeps its last scenario open until it resolves, which later shows whether replacing it was right. Alternatives are tracked to their own end |
| 2 | One wall-clock lifespan (12 h, stall at 6 h) for every scenario | Weekends and market closures expired live scenarios; a 15m idea and a 4H idea were judged alike | Each scenario has a **horizon** (15m, 1H, 4H), counted in completed 15m candles: 8, 48 and 192, with a stall check at half. A 4H thesis is invalidated only by a 1H close |
| 3 | When the objective and an invalidating close came in the same candle, the scenario counted as **invalidated** | Wrong: the objective trades intrabar, before that candle's close | The objective now wins, and the close beyond the invalidation is noted. When an area visit and the objective share a candle, the result is marked **ambiguous** (OHLCV cannot order them) |
| 4 | Resolution times were stamped with the candle's start | Every outcome looked 15 minutes earlier than it could have been known | Resolution is stamped with the candle's close |
| 5 | Tracking re-read the last 24 h of candles on every check | It could not judge horizons longer than 24 h, and a data gap went unnoticed | Tracking is incremental (it continues where it stopped), stops at the end of the horizon, and records gaps |
| 6 | An area's outcome depended on the area still being in the top-3 list shown now | Outcomes were lost when the area dropped off the list | The area's bounds are stored with the scenario and its visit is measured from them |
| 7 | Validation stripped bad fields (a fake area, an impossible level) and kept the scenario | A broken scenario looked valid | A contradictory or malformed scenario is **rejected whole**, with its reason. See the logic checks below |
| 8 | `close_at()` in the paid test used the last candle that **started** before the time, which may not have closed | Up to 15 minutes of look-ahead in grading | Only completed candles are used. The free replay's scoring window has the same fix |
| 9 | The replay scored a read whose developments pointed both ways by majority vote | 10 of 43 range reads (synthetic) were scored on a mixed signal | Two-sided reads are counted separately, not scored |
| 10 | The price table was found relative to the working folder | The stateful test (which runs in separate folders) would have estimated ₹0, so its spend limit would never have stopped it | The table is found next to the code |

## Scenario logic checks (new)

A scenario is **rejected whole** if any of these fail:
- Role, direction, horizon, expected reaction and path are all present.
- The area exists.
- The objective and the invalidation are real prices.
- A bullish scenario has its objective above price and its invalidation below price (and not already crossed). A bearish scenario is the mirror image.
- A neutral scenario's invalidation lies on the side it names.
- An expected **rejection** is at an area that defends the scenario's direction.
- An expected **acceptance** is through an area that stands against it.
- There is not a second primary.

These are **flagged** (kept, but shown in the log and the self-check):
- No valid primary, unless the evidence is "insufficient": then none is allowed, rather than forcing one.
- An objective too far for the horizon.
- A price cited in the reasoning that appears nowhere in the facts.

## Consolidation: what the evidence showed

- **The diagnosis** (synthetic range):
  - False directional calls were spread across event kinds and across range edges and middle.
  - Rejection events scored 0 right / 6 wrong. In this synthetic wave a 1×15m-ATR departure fires late in the swing. That is a possible real issue, but tuning it on a sine wave would be overfitting, so it is left for the real-data replay.
- **What changed:**
  - A **1H range map**, both in the facts for Gemini and used by the event engine. It records:
    - the box and how long it has held
    - price's position in it
    - how often each edge was tested
    - failed breakouts
    - acceptance outside the box
    - internal and external liquidity
  - Failed range breakouts are now significant events.
  - Acceptance outside the box is confirmed.
  - Rejections, acceptance, shifts, displacement, sweeps and failed breaks in the **middle third** of the box count as early signs (rotation).
- **No thresholds were tuned to improve the statistics.** The middle-third rule did not change the synthetic read counts.

## Benchmark methodology

**Free replay (event engine only)**
- Two-sided reads are counted apart.
- Each engine is compared with baselines at the same moments: follow the 1H trend, and follow the last 4 hours.
- Results are broken down by event kind.
- Only completed candles are used.

**Paid benchmark: three modes**
- `snapshots` (as before): isolated moments, chart only against chart + Market Bias. It now also reports four baselines: 1H trend, last 4h, always neutral, and the macro view alone.
- `stability` (new): the same request twice per moment. It reports how often bias, stage, control, the primary (direction, horizon, area, objective, invalidation) and the order of scenarios stayed the same, and lists every snapshot that changed with no change in evidence.
- `stateful` (new): the **live engine itself** (`chart_read.watch`) walked through past days every 10 minutes, with its own memory, theses, scenario tracking and narrative. It runs two variants in separate folders: memory + macro, and memory with chart only. It sees only candles completed by each step and only the macro view in force then. It grades reads against baselines and reports:
  - theses (verdicts, how they ended)
  - scenarios by horizon and outcome
  - area reactions
  - ambiguous cases
  - flags
  - early-warning reviews
  - tokens and spend

**B38 and B39 Gemini prompts are not compared.** Their prompt code no longer exists, and rebuilding it from memory would be an invented baseline. The event engines *are* compared (B37, B38 and the current engine, in the free replay).

## Test results (run here)

**B42 suite (`t_b42`), all passing:**
- scenario logic rejections and flags
- tracking: order within a candle, close times, 4H needing a 1H close, incremental tracking, resolved outcomes kept, horizons across a closure, stalls, data gaps
- area outcome from the stored bounds
- thesis lineage: new → strengthened → replaced, ended by code, a claim to maintain an ended thesis flagged and treated as new

**Also passing:**
- Engine, watch and memory suite.
- Hook, combined-view, macro, usage-ledger and purpose tests.
- Snapshot, stability and stateful benchmarks, run with a fake Gemini. The stateful test showed memory carried between reads, separate folders per variant, and the spend limit stopping it.
- App: iPhone width, build b42, no errors.

**Synthetic replay with corrected scoring** (false-warning rate; lower is better):

| Scenario | Engine | Follow the 1H trend | Follow the last 4h |
|---|---|---|---|
| Trend → reversal | 0.03 | 0.47 | 0.05 |
| Range | 0.43 (10 two-sided reads apart) | 0.57 | 0.74 |
| Quiet drift | 0.60 (3 of 5 one-way reads wrong) | 0.00 | 0.00 |

- In a steady drift, the engine's warnings are mostly counter-trend and mostly wrong. That is a real weakness of early warnings in quiet trends. It is reported here, not tuned away.
- In the range and the reversal, the engine does better than the simple baselines.

**The eight older failing tests, investigated one by one: none is a technical-intelligence regression.**

| Test | Finding |
|---|---|
| t_late, t_stories, t_days | Pass in a clean folder. They failed because they reuse folders holding files from earlier runs (t_days is the screener bot) |
| t_replay | Needs an argument (`quiet` or `confirmed`). Passes in both modes |
| t_bias | Tests the old "newest release owns the day" rule. You replaced it with the whole-day view |
| test_appdata | Tests the old record shape. Adapted to the current shape it still fails, identically on the live code: its fixture has no per-asset moves, and the record is now re-graded from moves. Fixture out of date |
| t_push | Expects ntfy, which was removed on purpose |
| t_lessons | Tests the `lessons` function, removed in an earlier design |

## Cost

- The fixed instruction is about 10,400 tokens (was about 9,900; the answer guide grew). It is still identical on every call, so it can still be cached.
- The per-read prompt is about 2,000 tokens.
- **Paid tests, estimated** at ₹0.5–1.8 per call:
  - snapshots: 30 moments × 2 = 60 calls, about ₹30–110
  - stability: 20 moments × 2 = 40 calls, about ₹20–70
  - stateful: 2 days × about 25 reads × 2 variants = 100 calls, about ₹50–180
- Each stops at the limit you set (default ₹100).

## Remaining limitations

- The thesis verdict is Gemini's. Code checks it against facts (an ended thesis cannot be maintained; a direction change cannot be called "maintained"), but cannot judge whether "strengthened" was deserved.
- Horizon lengths (8, 48 and 192 candles) and the stall share (half) are reasoned defaults, not fitted to data.
- The middle-third rule and the range map have not been tested on real candles yet. Run the free replay.
- The stateful benchmark covers a few days of one market and is a small sample. The macro history only starts on 14 Dec.
- Order within a candle is resolved only where the rules make it certain (intrabar objective before close). Otherwise it is marked ambiguous.
- Nothing here claims improved market intelligence. That needs the paid stateful and stability runs on real data.
