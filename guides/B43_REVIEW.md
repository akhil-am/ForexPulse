# B43 – Final refinement and validation (review of the owner's brief)

**Frozen from here.** After B43, no new analytical features until the live validation below has produced real measurements.

- "Measured" means run here, on synthetic candles with Gemini faked. It checks the mechanics, not intelligence.
- This workspace has **no internet access to market data**, so the real-candle replay asked for in the brief could not be run here. It is step 1 of the validation procedure below.

## Verified problems (each confirmed in the B42 code, then fixed)

1. **A maintained thesis restarted its evaluation at every read.**
   - What happened: `update_theses()` closed the previous primary as "updated" and opened a new expectation with a fresh horizon.
   - Effect: a thesis read hourly could never expire or be judged on its original terms, so the goalposts moved.
2. **A restated alternative was duplicated at every read.**
3. **Only one thesis could be active across all horizons.**
   - What happened: a new 4H primary ended a live 1H thesis.
   - A "new" thesis could also be declared while one was active without saying what happened to the old one.
4. **The engine treated one side's weakness as the other side's strength.**
   - What happened: "momentum fading", "no new extreme" and "objective not reached" (and a weaker-than-expected area reaction) carried the *opposing* direction.
   - Effect: they counted as counter-trend directional warnings, which explains part of the quiet-trend false warnings in B42.
5. **The stateful benchmark ran its two variants one after the other.**
   - Effect: a spend cut during the first variant left the second with nothing. The two could also cover different periods.
6. **Memory limits cut the statistics.**
   - What happened: benchmark and self-check figures came from memory, which keeps 40 scenarios and 12 theses, so long runs were truncated.
7. **"Not resolved" was mixed with "wrong".**
   - What happened: an alternative whose area price never reached, and which expired, looked like a failed scenario.
8. **Snapshot comparisons included unmatched moments.**
   - What happened: variant figures were computed over every moment, even when the other variant's answer had failed at that moment.

## Corrections

**Thesis continuity** (`update_theses`, `close_theses`)
- Each thesis keeps two records:
  - its **original** assessment: time, expectation, objective, invalidation, horizon, structure, pressure and evidence. It is tracked to its own end and never reset.
  - its **current** reading, updated at each read.
- A revision that changes nothing material is only noted, with its reason.
- A material revision gets its own tracked assessment. Material means the area, reaction or horizon changed, or the objective or invalidation moved by more than 0.3 ATR.
- Moving the invalidation further from price is flagged as loosening (a moved goalpost).
- The thesis ends when code resolves its latest assessment. The original's outcome is recorded whenever it comes, so "original invalidated, revision still open" is visible.
- When a thesis is replaced, its last assessment is still tracked, which shows whether replacing it was right.

**Ownership** (`update_theses`)
- There is at most one active thesis per horizon (15m, 1H, 4H). They may coexist and disagree.
- A read's primary belongs to the thesis at its horizon.
- A "new" thesis where one is already active is recorded as replacing it.
- Memory lists every active thesis and tells Gemini which one its verdict refers to.

**Duplication** (`new_expectations`)
- An alternative that says the same thing as an open one is not added again; the open one is marked as restated.

**Weakness vs opposing strength** (`detect`, answer guide)
- Weakness-only developments still raise early warnings and still lead to reads, but carry no opposing direction.
- The answer guide gained one sentence: name positive opposing evidence before calling opposing pressure or control. Slow, orderly progress can be healthy continuation.
- No thresholds were changed.

**Evaluation ledger** (`chart_ledger.jsonl`, `read_ledger`)
- Every scenario and thesis is appended in full whenever it is created or changes, and kept for 120 days.
- The self-check and the stateful benchmark read the ledger, not memory.

**Four result classes** (`assessment_result`)
- **right**: the objective was reached.
- **wrong**: invalidated.
- **not activated**: a conditional scenario whose area was never reached.
- **unresolved**: expired with neither.

  Unresolved and not activated are never counted as errors.

**Benchmarks**
- *Stateful*: the two variants advance in lockstep through the same moments.
  - The budget is split equally.
  - When either variant reaches its share, both stop at that moment and the report says `complete: false` and where it stopped.
  - Results are graded from each variant's ledger.
- *Snapshots*: variants and baselines are compared only on moments where both variants answered. Unmatched moments are reported separately.
- *Free replay*: results are split
  - by market condition (trending, quiet directional, ranging, volatile, mixed, all from code's 1H measures at each moment)
  - by kind of development (liquidity sweeps, POI interactions, failed continuation, failed transitions, structure, weakness only)
  - into a **development half and an evaluation half** of the period: tune on the first, judge on the second.

**App**
- One line per active thesis (with what was revised and the original's outcome).
- The self-check card shows:
  - original vs revised thesis results
  - other scenarios
  - "moved goalposts"
  - unresolved and not activated, kept apart from wrong

## Regression tests (run here)

**All passing:**
- B43 suite:
  - original never reset or duplicated
  - material revision tracked, with loosening flagged
  - original invalidated while its revision lives on
  - 1H and 4H theses coexisting
  - "new" at an occupied horizon recorded as a replacement
  - ledger completeness
  - result classes
- Weakness-event check on synthetic markets: momentum fading ×2 and effort without result ×4, none with a direction.
- Engine, watch and memory suite; tracking and scenario-logic suite; hook, combined-view, macro, usage-ledger and purpose tests.
- Snapshot and stability benchmarks.
- Stateful benchmark: lockstep, and a forced cut-short gave equal calls per variant (2 and 2).
- App: build b43, no errors.

**Synthetic replay**, a mechanics check only; real data is still needed:

| Scenario | B42 | B43 |
|---|---|---|
| Quiet trend: false-warning rate | 0.60 | 0.50 |
| Range: false-warning rate | 0.43 | 0.40 |
| Reversal: first *directional* flag | at the turn | 75 min after |

- Reads per day and their timing are unchanged in all three: early warnings still fire and Gemini is still asked at the turn.
- The later first directional flag in the reversal is the cost of not calling weakness a direction. In that sample, the first signs at the turn were weakness only.
- This is a semantic correction, not evidence of better intelligence.

## Remaining limitations

- No real-candle results yet, and no Gemini results yet (see the procedure below).
- The material-revision tolerance (0.3 ATR), the horizon lengths and the stall point are reasoned defaults, not fitted.
- The thesis verdict is Gemini's own label. Code checks it against facts but cannot judge whether "strengthened" was deserved.
- The weakness/strength split covers the events code generates. Gemini's own wording is guided, not enforced.
- The ledger starts empty at the first B43 run.

## Recommended live validation procedure (then freeze)

1. **Upload b43 and run Actions → Technical replay (free, 20 days).**
   - Read `segments.halves.development` first.
   - Treat `segments.halves.evaluation` as untouched until any change has been decided.
   - Note the false-warning rate by condition and category against the 1H-trend and 4h-momentum baselines.
2. **Let it run live for 5 trading days with no changes.** The ledger, self-check card and log fill on their own.
3. **About 18–19 Dec, run the Technical benchmark** in three runs, one per mode:

   | Mode | Settings | Estimated spend | What it shows |
   |---|---|---|---|
   | `stability` | 20 snapshots, ₹70 | about ₹20–70 | do conclusions change with no new evidence? |
   | `snapshots` | 30 snapshots, ₹110 | about ₹30–110 | macro anchoring, and how reads compare with the baselines |
   | `stateful` | 2 days, ₹180 | about ₹50–180 | the live architecture with memory; check `complete: true` |

4. **On about 22 Dec, review together:**
   - real-candle replay by condition
   - live self-check: original thesis results, moved goalposts, unresolved vs wrong
   - stability same-rates
   - stateful results against the baselines
   - cost
5. **Change something only if** the development half shows a clear, explainable problem and the evaluation half confirms the fix. Otherwise keep measuring.
