# Technical view: from strategy to code (audit, b43)

For each concept in `strategy/00`–`22`: whether code computes objective evidence for it (`chart_read.py`),
whether that evidence reaches Gemini, whether it can start a read (the event engine), whether it is kept
in memory (`market_state/GOLD.json`, `chart_watch.json`), and how Gemini's answer about it is checked.
"Gemini" means the concept is judged by Gemini from the computed facts, by design.

| Concept (module) | Computed by code | In Gemini's facts | Can start a read | Kept in memory | Answer checked |
|---|---|---|---|---|---|
| Internal / external structure (01, 10) | 4H, 1H, 15m BOS/CHoCH by closes through confirmed swings; trend from the last break | yes | 1H break (confirmed); 15m CHoCH or break against 1H (significant) | structure per timeframe, last event | `structure` enum |
| Swings, protected swing (02) | two-candle pivots, known only once confirmed; protected swing = the one that launched the last break | yes | repeated tests of the 1H protected swing (early) | structure.protected | — |
| BOS / CHoCH / failed breaks (03, 20) | yes; a break closed back within 3 candles is marked failed | yes | failed break (significant) | last event | — |
| Order blocks and classes (04) | blocks with touches, depth %, far-edge sweep, and flags: broke structure, took liquidity first, formed in a range, height in ATR; failed blocks kept as breaker candidates with retest | yes | rejection (significant), acceptance through a respected 1H/4H block (confirmed) | every open zone with a stable id and its history; failed areas | pending `zone` must be a real id |
| Fair value gaps, inverse gaps (05) | three-candle wick gaps, size in ATR, mitigation %, displacement, volume; closed-through gaps as inverse candidates | yes | as order blocks | as order blocks | — |
| Displacement (05) | body ≥ 1.2 ATR, ≥ 65% of range, close in the outer quarter | yes | on RVOL ≥ 1.5: significant against the 1H trend, early with it | via zone flags | — |
| Liquidity and hierarchy (06, 07) | yesterday's / last week's high and low, today's Asia and London highs and lows, equal highs and lows, clusters; untaken / taken / swept | yes (4 nearest each side) | sweep against the trend (significant), with it (early) | liquidity status per level | pending `level` must lie within real prices |
| Inducement (08) | **new in b38:** untaken 15m swing between price and the nearest 1H/4H zone, labelled a hypothesis | yes | no (a hypothesis, not an event) | no | — |
| Premium / discount (09) | 1H dealing range and price's position in it | yes | no | no | — |
| Multi-timeframe (10) | 4H / 1H / 15m side by side; 15m zones only when structurally relevant | yes | tiers depend on the timeframe | zones of all three | — |
| Compression / expansion (11) | 12-candle range in ATR and efficiency; expansion = a 1.5-ATR candle out of a consolidation | yes | compression at an area (early); expansion (significant) | regime readings | — |
| Price at areas: approach, interaction, departure (12) | for up to 3 nearest 4H/1H/15m zones reached in 8h, counting only touches after the zone formed: overlap, bodies, RVOL; depth, close location, RVOL; move away in ATR, best RVOL, closes beyond, time inside, 15m shift after | yes | rejection / acceptance | zone history | — |
| Volume-price, effort vs result (13) | RVOL (median of 20, same contract), **new:** RVOL for the time of day, ranges and progress per unit of volume, volume across legs, forming-candle volume scaled to elapsed time | yes | effort without result; a heavy candle that went nowhere (early) | measures per read | "no volume → never Strong" enforced in code |
| Absorption / exhaustion (14) | proxies only (effort without result, heavy small-bodied candles); OHLCV cannot show order flow | yes, as "possible" | as above | measures | — |
| The view, strength, invalidation (15) | — (Gemini) | — | — | every read: view, structure, pressure, stage, regime, evidence for and against | all enums; Strong capped without volume |
| The draw (16) | liquidity facts | yes | — | in each read | — |
| Auction and acceptance (17) | closes beyond an area; **new:** closes inside it after a touch (time spent) | yes | acceptance | zone history | — |
| Regime (18) | efficiency, ATR against normal, overlap, plain reading | yes | 1H reading change (early; abnormal volatility significant) | measures per read | `regime` enum |
| Momentum deterioration (19) | legs: size, candles, efficiency, volume, depth against the leg before | yes | momentum fading, no new extreme, deep pullback (early) | measures per read, compared next read | — |
| Early transition stages (21) | evidence above | yes, with the events code found | the tiered engine | stage in every read, shown to the next | `stage` enum |
| Scenarios (22) | — (Gemini) | previous scenario and "would change if" shown next read | a pending level met (significant) or reached (early) | reads | pending checked by code against closes |
| Data freshness | candle age, missing and repeated candles in 24h, roll window, session, volume present | yes (header) | — | in state and each read | — |

## What starts a read (event engine: `TRIGGERS` and `plan()` in chart_read.py)
- Confirmed (≥ 10 min after the last read): a 1H break; acceptance through a respected 1H/4H block.
- Significant (≥ 20 min): 15m CHoCH or break against 1H, failed break, sweep against the trend, opposing
  displacement, rejection, expansion, a pending condition met, abnormal volatility.
- Early warning (≥ 30 min): two different early signs (within the 2 hours an unread early sign is
  carried), one seen again on a later check, or ONE at a 1H/4H area or the protected swing pointing
  against the current view (no waiting for confirmation there). A category read recently no longer holds
  a new development back (B41).
- Expectation against behaviour (B41): the view in force's primary scenario invalidated, or its area
  reacting the opposite way to the one expected, is significant; an objective reached is significant; a
  weaker reaction than expected, or half its horizon gone with under 30% of the way to its objective, is early.
  The view in force means the latest read's scenarios and the active thesis (B42).
- Range (B42): a breakout of the 1H range that closes back inside within two 15m candles is significant;
  two 1H closes outside the box are confirmed (range acceptance). Inside the box, rejections, acceptance,
  15m shifts, displacement, sweeps and failed breaks in the middle third count as early (rotation).
- Failed transition (B41): after a read that saw opposing pressure (stage 3 or 4), a 15m or 1H break in
  the established direction is significant.
- Provisional (≥ 30 min): the forming candle at least 1.5 ATR wide on pace for 2x volume.
- Nothing new (≥ 60 min): read only if the chart changed materially since the last read (1H/4H trend, 1H
  regime, protected swing, a 1H/4H area reached for the first time or closed through, yesterday's or last
  week's high/low taken, price 1 ATR away), or at the heartbeat (`TECH_HEARTBEAT_MINUTES`, default 120).
- Inside a 15m range, breaks, sweeps and displacement count as early signs; inside a 1H range, confirmed
  events count as significant and deep pullbacks are not warnings.
- A development that arrives inside a gap, or while Gemini is down, is carried (significant and confirmed
  up to 4 h, early 2 h) and read once possible - never dropped. Only a repeated observation is suppressed:
  the same kind, the same way, the same timeframe, within 0.5 ATR of an area read in the last 3 hours, not
  25% stronger, and with the market's material picture unchanged since that read. A different kind,
  direction or timeframe, a stronger one, or one after the picture changed is new. Confirmed structure is
  never suppressed.
- Every 6th read and every heartbeat re-forms the view from the facts first (then compares with memory).
- An event is read once (stable keys); a failed or unusable read waits its gap before another attempt;
  safety fuse `TECH_READS_FUSE` (default 96 a day); 30 minutes' pause after a quota error; skipped when the
  monitor run has under 150 s left. Budgets are information only; an opt-in hard limit
  (gemini_usage) stops all Gemini calls.
- Every check, read or not, updates `market_state/GOLD.json` and records requests avoided by reason.

## The Market Bias view in the technical read
The macro view in force (made before the read, at most a day old) is added after the chart facts as one
timestamped line marked "not chart evidence". Gemini reads every chart field from the chart alone and answers
`macro_relation` and `macro_note` about the relation; code's own "With Market Bias" verdict is kept beside it.
`TECH_MACRO` = 0 leaves it out. Technical benchmark measures whether it pulls the chart reading toward itself.

## Theses and weakness (B43)
- One active thesis per horizon (15m, 1H, 4H); they may coexist and disagree. A read's primary belongs to
  the thesis at its horizon; "new" there while one is active is recorded as replacing it.
- A thesis's original assessment is tracked to its own end and never restarted. A revision that changes
  nothing material is only noted; a material one (area, reaction, horizon, objective or invalidation moved
  > 0.3 ATR) is tracked as its own assessment; moving the invalidation further away is flagged.
- Weakness of one side (momentum fading, no new extreme, effort without result, objective not reached)
  still raises early warnings but carries no opposing direction.

## Gaps that remain
- Order flow (delta, footprint, bid/ask) is not available: absorption and exhaustion stay "possible".
- No broker tick volume, so tick-versus-futures divergence cannot be measured.
- RVOL for the time of day needs three earlier days in the 5-day window (not available early in a week).
- Yahoo prices are about 10 minutes behind; the delay is measured and shown, not removed.
- Event thresholds were set from the strategy and three synthetic scenarios; `chart_replay.py` (Actions →
  Technical replay) measures B37, B38 and B39 on real gold candles. Accuracy is not claimed until that has run.
- The replay cannot know Gemini's view, so it does not count the early-at-an-area-against-the-view reads:
  live B39 may read somewhat more often than the replay shows.
- Gemini's interpretations never become rules: `strategy/` changes only by the owner.
