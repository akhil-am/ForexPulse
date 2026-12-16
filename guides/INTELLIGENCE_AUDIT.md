# B41 – Market intelligence audit (owner's B40 brief)

This build is "b41" in the app. The app's own build "b40" carried the macro line and the paid test, so this brief's work comes one build later.

This audit checks the B39/B40 code against each point of the brief and lists what was built.

**Measured** means run here, on synthetic candles and with Gemini's answers faked. **Not yet measured** means it needs live data or the paid benchmark. Nothing in this audit claims institutional-grade quality: there is no evidence for that yet.

| # | Requirement | Before (B39/B40) | Now (B41) |
|---|---|---|---|
| 1 | Preserve intelligence | – | All modules, memory, calculations, the model and its thinking are unchanged. The strategy went from v2 to v3; nothing was removed |
| 2 | Cost controls must not restrict quality | Partial: soft budgets held reads back, and an early sign of a category read in the last 2 h was suppressed | Soft budgets are information only. The category suppression is gone. Only the opt-in hard limit stops calls. The heartbeat is 120 min (was 180) |
| 3 | Continuous narrative | Partial: last read, 3 earlier reads, measures, pending, changes | `market_state` keeps a chronological story covering 3 days: code observations, liquidity taken and what followed, each AI read with its control assessment, and expectation outcomes. Each read gets the last 24 h of it, plus the control path of the earlier reads |
| 4 | Expectation vs behaviour | Partial: pending conditions were checked as met or not | Each read's scenarios become expectations that code checks against price on every run: fulfilled (objective traded), invalidated (15m close), area reaction as expected / weaker / opposite, stalled, expired (B42: lifecycles now depend on each scenario's horizon and count completed candles; see B42_REVIEW.md). Discrepancies trigger reads (significant or early). Results appear in the next read's memory and on the card |
| 5 | Directional control in parts | Partial: structure, pressure, stage, regime, call | Gemini also returns control (side), control trend, momentum, efficiency, opposing participation, vulnerability and continuation quality, plus a note on how they relate. Strategy module 24 |
| 6 | Area intelligence | Partial: one visit per area (approach, touch, departure) | Every visit to an area since it formed is measured and compared: approach (corrective, aggressive or mixed), departure (strong, modest or weak rejection, or acceptance), and whether reactions are weakening or strengthening. Module 24 says fresh does not mean strong and touched does not mean dead |
| 7 | Leg comparison | Partial: legs with size, candles, efficiency, volume and depth | Same-direction legs are compared on size, pace (ATR per candle), efficiency, volume and new extreme. Counter-trend legs are checked for getting deeper, faster, or turning impulsive. Done for 1H and 15m |
| 8 | Liquidity narrative | Partial: taken flags and sweeps | Each pool taken in the last 24 h is recorded with when it was taken and what followed (rejected and how far, or accepted with closes beyond). Objectives not reached come through the expectations |
| 9 | Early transition | Partial: five stages and early signs | A sixth stage, failed transition, with transitions treated as non-linear (module 21). There is a code event when the established side breaks structure again after a read that saw opposing pressure. Discrepancies feed this too |
| 10 | Deduplication | Partial: area clusters, plus a category cooldown | Only repeated observations are deduplicated: same kind, direction and timeframe, same area, not stronger, with the market picture unchanged. Early signs are carried for 2 h, significant and confirmed for 4 h |
| 11 | Contradictory evidence | Partial: evidence for and against, reassessment reads | The best case for continuation, for reversal and for a range, plus unknowns. Gemini must weigh the strongest evidence against the previous view before keeping it. The macro view stays labelled "not chart evidence" |
| 12 | Forward-looking | Partial: primary, alternative, would change, draw, pending | Up to 3 structured scenarios, each with direction, path, area, objective, expected reaction, what strengthens or weakens it, and invalidation. Plus a "watch next" list. No percentages |
| 13 | Self-evaluation | Partial: direction graded at 1h/4h/24h | Each read's log entry records what became of its scenarios and area reactions. Early-warning stages are checked 12 h later for a 1H structure change. A Record tab card keeps this apart from direction hits. Nothing is promoted to a rule; module 23 says so |
| 14 | Real-time readiness | Partial: completed and forming candles separated by time, provider passed in | A provider registry (`MARKET_DATA`) with the data contract written down. No Yahoo assumption remains in the engine except the default provider and its contract codes (`rolls.py`) |
| 15 | Output | Partial | The card shows a control line, structured scenarios, the cases, unknowns, watch next, and expectations checked by code |
| 16 | Validation | – | See below |

## Validation (measured here)

- **B41 tests, all passing:**
  - leg comparison
  - area visit history
  - liquidity outcomes
  - scenario validation (a fake area, an impossible objective and a bad role are all rejected)
  - expectation tracking in every state (open, fulfilled, invalidated, stalled, expired, weaker or opposite area reaction)
  - discrepancy and failed-transition events, including the case where nothing should fire
  - narrative ordering
  - self-review of past reads
  - the provider hook
- **Earlier tests:**
  - the engine, watch and memory tests (updated where B41 deliberately changed the rules) all pass
  - end-to-end, hook, combined-view, usage-ledger and macro tests pass
  - 8 older tests fail exactly as they did before. They are test-data drift, and include the screener bot's date test.
- **App:** iPhone width, build b41, no errors.
- **Synthetic replay** (event engine only; no Gemini):

| Scenario | B38 | B41 |
|---|---|---|
| Trend, fade, reversal | turn flagged after 120 min; false 0/40; 25.8 reads/day | flagged at the turn (0 min); false 2/49; 26.7 reads/day |
| Sideways range | 12/12 turns, median 75 min; false rate 0.44; 30.5 reads/day | 12/12, median 60 min; false rate 0.44; 28.0 reads/day |
| Quiet drift | 0/2 turns; false rate 0.50; 26.0 reads/day | 2/2 (median 240 min); false rate 0.40; 19.3 reads/day |

## Not yet measured

- **Gemini's answers.** Run Actions → **Technical benchmark**.
  - It now also grades, 12 hours on, what became of each read's scenarios and early warnings, separately from direction.
  - Its spend limit is still on (default ₹100).
- **Real gold candles.** Run Actions → **Technical replay**.

## Cost (estimated, secondary as asked)

- The fixed instruction grew from about 8,100 to about 9,900 tokens (strategy v3). It is still identical on every call, so it can still be cached.
- The per-read facts and memory grew from about 1,550 to about 2,000 tokens.
- The answer is about 300–500 tokens longer (scenarios, control parts, the three cases).
- Together: roughly 25–40% more per read. Read frequency is still set by the evidence.

## Limitations

- The narrative, expectations and visit history start empty and build up from the first B41 read.
- Area visits and liquidity outcomes only reach as far back as the 15m window (5 days).
- The failed-transition event is deliberately simple (a break the established way after opposing pressure). Gemini makes the judgement.
- An expectation without an objective or invalidation can only expire. Its area reaction is still checked.
- The early-warning review is a single yes or no after 12 h ("1H structure turned"). It says nothing about a turn that came later.
- Yahoo data is still about 10 minutes behind. The engine is ready for a real-time provider, but none is connected.
- The synthetic tests are sanity checks, not evidence of edge. Accuracy is not claimed until the replay and the paid benchmark have run on real data.
