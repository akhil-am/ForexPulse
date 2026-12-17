# B49: gold-centric intelligence

Build b49, 16 Dec 2026. The governing brief is "B49 — Complete Gold-Centric Intelligence Architecture" with the eight agreed refinements.
**Updated to B49.1 (17 Dec 2026)** after the independent review: section 14 lists the seven points and what changed; sections 4, 5, 8 and 9 below describe B49.1.
**B49.2 (17 Dec 2026) supersedes the scoring design of sections 2, 3, 5 and 9:** the combined prompt moved the any-market score itself (the B49.1 replay and the first live baseline both showed it), so production went back to the B48 scorer exactly and gold is judged in a separate shadow call. Section 15.

B49 is a **quality upgrade**. Headline filtering ships in **shadow mode**: production analysis eligibility is exactly B48's until the shadow evidence has been reviewed and the filter is switched on.

**Technical engine, strategy knowledge, live bridge and Worker: not modified.** `chart_read.py`, `chart_replay.py`, `chart_bench.py`, `strategy/`, `market_bridge.py` and `worker/live_worker.js` are byte-identical to b48 (test 38b).

## 1. Files

| File | Change |
|---|---|
| `gold_lens.py` | **New.** Gold verdict, decision rules, safety net, gold lens text, release tiers, shadow log |
| `gold_replay.py`, `.github/workflows/gold-replay.yml` | **New.** Historical re-score (paid, run by hand) |
| `news_monitor.py` | The scorer asks for the gold verdict in the same call; `gold_triage()` decides and logs; the gold lens is added to breaking and shock prompts; B49 timestamps |
| `news_analysis.py` | Gold lens in pre- and post-release prompts; release tiers (RELEASE_FILTER); grouped, paced actual-value lookups |
| `daily_bias.py` | Gold lens and the DRIVERS line in Market Bias; prompt version 7 (5 with the lens off) |
| `bot_memory.py` | Parser boundary fix: the day view's DRIVERS and CHECK lines no longer run into STORY and WATCH (CHECK had been leaking into WATCH before B49) |
| `app_data.py`, `docs/index.html`, `docs/sw.js` | Market Bias shows "Gold drivers"; build b49 |
| `gemini_usage.py` | Grouped lookups are labelled "actual value lookup" |
| `.github/workflows/news-monitor.yml`, `news-impact.yml` | The new switches; `gold_shadow.jsonl` committed |
| `AGENTS.md`, `guides/ARCHITECTURE.md`, `guides/B49_REVIEW.md` | Documentation |

## 2. Architecture

Broad collection is unchanged: the same feeds, queries, keywords and calendar.

The pipeline:
1. The **existing** flash-lite scoring call now also returns a compact gold verdict per listed headline.
2. `gold_lens.decide()` turns that verdict into a gold value, failing open whenever the verdict is unclear (see section 5).
3. The verdict is logged with what the old rule did.
4. **In shadow mode, the old score drives everything.** Story grouping, novelty, B44 cooldowns, material bypasses and cumulative handling are untouched and run on whichever value is in force.

The comprehensive analyses and Market Bias reason through a **gold lens**. They work out:
- which transmission channels are active, and whether the market confirms them;
- what dominates and what pulls the other way;
- that no relationship is fixed;
- that Neutral is valid when the evidence is balanced.

Answer formats, parsers, grading, records and the app's Oil and Dollar cards are unchanged; that migration is deferred, as agreed.

## 3. Scorer change: same call, appended after the existing rules

The existing score rubric and wording are untouched. The scorer is asked for these fields, "separately, for gold":

| Field | Values |
|---|---|
| `g` | A direct / B indirect / C no credible channel / U unsure. "When unsure, use U, never C." |
| `gs` | 1–10: how much it can matter for gold's outlook, "including when the channels pull both ways (that is uncertain, not small)" |
| `ch` | Up to 3 codes: fed, rates, ry, usd, inf, oil, growth, risk, haven, liq, stress, cb, flows, phys |
| `p` | Protected category: mon, macro, fx, energy, geo, fin, gold |
| `x` | Exclusion reason, 6 words or fewer, only for C |

- `ch` and `p` are only given when `gs` is 5 or more.
- The listing rule widens to "score ≥ 4 **or gs ≥ 4**", so headlines that matter only for gold are now seen.
- **Measured size:** +436 input tokens per scoring call. Output is about +15–20 tokens per listed headline, plus any newly listed gold-only headlines. This is **measured, not assumed**: compare "headline scoring" in `usage/news_monitor.json` before and after the deployment time.

## 4. Gold relevance decision (`gold_lens.decide`)

Only one verdict can ever lower a headline: a **high-confidence irrelevant** one. Every other case keeps the old score or raises it.

| Case | Value used | Verdict (report category) |
|---|---|---|
| No gold fields | old score | missing (malformed) |
| Relevance not exactly A/B/C/U ("Banana"), gold score not a whole 1–10, or only one of them | old score | malformed |
| C with a gold score ≥5, a channel or a protected category | old score | contradictory (malformed) |
| U | max(old, gs) | uncertain, or rescue (marked uncertain) |
| C without its reason (`x`) | old score | uncertain |
| C, old score below the bar (7) | old score (no saving there, so no loss) | irrelevant |
| C, old ≥7, protected words in the headline | old score | override (safety net) |
| C, old ≥7, a material change class (escalation, de-escalation, contradiction, official, figures, policy) | old score | override |
| C, old ≥7, none of the above | gs | **exclude** (the only lowering) |
| Protected category from the scorer, gs < old | old score | override |
| A/B (with or without a category), gs < old | old score | downgraded |
| gs ≥7 > old | gs | rescue |
| gs > old otherwise | gs | raise |

Keyword matches never raise anything. A/B never lowers anything: a Hormuz headline at 9 stays a 9 even if the gold score says 6 or 7, so it is neither excluded nor sent to the one-hour market watch.

The previous verdict is never carried forward. Each headline is judged on its own, so a story first called C is analysed when a later development matters (test 33).

## 5. Protected categories and fail-open

- **Protected categories:** central banks; inflation, jobs, growth and fiscal; bonds, yields, currencies and sovereign debt; energy supply, routes and OPEC+; wars, sanctions, tariffs and ceasefires; banking, credit, liquidity and crashes; gold's own fundamentals (central-bank buying, ETF flows, physical demand).
  - A protected headline is never excluded on the gold value. Its value is the higher of the two scores.
- **Safety net:** keyword groups for the same categories.
  - They only overrule a C verdict when the any-market score said the headline was material, meaning the two judgements disagree on a protected subject.
  - They are never proof of materiality, and they never send a headline to analysis on their own.
- **Fail-open:** a missing, malformed, contradictory or "unsure" verdict keeps the old score (or the higher one).
  - An unreadable scorer answer takes the existing failure path (unchanged).
- **Required verdicts (B49.1):** up to 10 headlines a call that name a gold driver (`gold_lens.DRIVERS`) are marked "!" and must be listed with a gold verdict, however low.
  - One the scorer still leaves out is "omitted": it is not marked seen, so the next run's normal scoring call judges it again. If it is left out twice it is logged and let go.
  - No extra call is made, and no analysis is triggered by a keyword.
- **Logged for review:** other protected-subject headlines left unlisted by both scores, a daily sample of 40. They were dropped before B49 too; they are kept so false negatives can be looked for. Unlisted is never counted as irrelevant.

## 6. Economic releases

**Tiers:**
- **Core:** any USD high-impact release, plus any title matching Fed, CPI, PCE, NFP and employment, GDP, PPI, ISM, retail sales, JOLTS, or ECB/BOJ/BOE and other policy-rate decisions.
- **Conditional:** everything else, for example a German flash PMI or EIA crude inventories.

**Pre-release analysis:**
- `RELEASE_FILTER=on` skips the standalone pre-release analysis for conditional releases.
- **Shadow (default)** still writes the analysis and logs "would skip".

**Post-release analysis is never skipped.** Actual-value retrieval is unchanged in scope, so a surprise from a conditional release is analysed as before (test 24).

**Actual-value lookups:**
- **Order:** the feed first, then BLS (official), then one grouped search for all the group's remaining events. Before B49 there was one search per event.
- **The prompt gives forecast and previous** and says never to return either as the actual.
- **Pacing:** a "not found yet" is searched again only after 3, then 5, then 8 minutes, so overlapping timer runs no longer repeat it. Searching continues to the end of the existing 90-minute window; one failure never stops it.
- **Not done: other official sources (BEA, Census, DOL claims, EIA, foreign agencies).** Their data formats can't be verified from this workspace, and AGENTS.md forbids guessing endpoints. Adding them needs one real `providers.check` run.
- **Measured before B49:** 33 lookups in about 13 hours, most returning nothing, each running the full model with search (about ₹23/day). Savings will be measured independently from the "actual value lookup" line in `usage/news_analysis.json`.

## 7. Market Bias

- **New line:** "DRIVERS: for gold: dominant — the force in charge and its evidence; against — what pulls the other way". The app shows it as "Gold drivers".
- **What would change the view** stays in the existing WATCH line. CHECK (prices vs headlines) is kept.
- **The lens adds:** Market Bias is a synthesis, not a headline count; it can strengthen or weaken without reversing; a driver stays in force until it is invalidated.
- **Prompt version 7** makes the first B49 run rebuild Market Bias on the new prompt.

## 8. Configuration and rollback (repo variables, no code change)

| Variable | Default | Rollback to B48 |
|---|---|---|
| `GOLD_SCORING` | on | off: the B48 scoring prompt exactly (checked) |
| `GOLD_FILTER` | **shadow** | off. `on` turns the filter on in production |
| `GOLD_PROTECT` | on | off disables the safety net only |
| `GOLD_LENS` | on | off: B48 analysis and Market Bias prompts exactly (checked), Market Bias version 5 |
| `RELEASE_FILTER` | shadow | off. `on` skips conditional pre-release analyses |
| `GOLD_DISCOVERY` | on | off: B48 sources and the B48 cut at the headline cap |
| `GOLD_BASELINE` | on (only while `GOLD_FILTER=shadow`) | off: no hourly B48 comparison call |
| `MONITOR_AI_BUDGET` | **150** (was a fixed 100) | 100 |
| `HEADLINES_PER_RUN` | 40 (unchanged) | – |

The B44 cooldown variables work unchanged. Timestamps are kept apart in `news_seen.json` → `b49`: `since` (first B49 run), `shadow_since`, `filter_since` (set when `GOLD_FILTER=on` is first seen).

## 9. Monitoring (`news_seen.json` → `b44.days[IST date]`)

| Counter | Meaning |
|---|---|
| `gold.evaluated` | Headlines scored |
| `gold.rel:A/B/C/U/none` | Gold relevance verdicts |
| `gold.protected` | Protected headlines |
| `gold.<verdict>` | Decisions: exclude, irrelevant, override, downgraded, rescue, raise, uncertain, missing, malformed, contradictory, same |
| `gold.must_listed` / `gold.omitted` / `gold.omitted_twice` | Gold-driver headlines judged explicitly / left out once / twice |
| `gold.unlisted_protected` | Other protected-subject headlines below the listing bar on both scores |
| `gold.lag:0-10` … `30+` | Minutes from publication to scoring (discovery delay) |
| `discovery.cut` / `discovery.aged_out` / `discovery.aged_out_driver` | Headlines held at the cap / never scored / of which gold drivers (logged) |
| `baseline.calls` / `.differ` / `.crossed_up` / `.crossed_down` / `.omitted` / `.failed` | The hourly B48 comparison |
| `score.failed` | Failed scoring calls |

These sit alongside the B44 counters (analyses, holds, bypasses, Market Bias rebuilds). Tokens, thinking, cache, searches and cost by purpose stay in the usage ledger.

## 10. Tests

**`t_b49.py`: 31 checks covering the brief's 40 scenarios and the 3 acceptance tests, in shadow and with the filter on.**
- **Hormuz acceptance test:**
  - Setup: bearish Market Bias, both cooldowns on, a Hormuz disruption that never mentions gold.
  - It is scored as an indirect channel, protected, and analysed at once inside the story cooldown.
  - Market Bias is rebuilt past its cooldown.
  - The technical engine's macro context shows the new view with its real time.
  - The duplicate report after it is an update only.
- **The same path for** a foreign central bank surprise (ECB) and for a de-escalation.

**Also passing:**
- the B44 suite (22);
- the bridge suite (10);
- the Nasdaq-off suite (7);
- 16 earlier suites, which give identical results on b48 and b49.

**What these tests do and don't prove:** the scorer and Gemini are faked, so the tests prove what the pipeline does with each verdict. Whether the real scorer gives the right verdicts is what the historical replay and the shadow log measure.

## 11. Historical replay and shadow validation (to run)

**Historical replay:** Actions → **B49 gold replay**. It re-scores the analysed headlines since 10 Dec (`history_breaking.json`) and the noted-but-not-analysed ones (`news_log.json`) with the production scorer. Paid: one flash-lite call per 25 headlines.

It reports:
- every analysed headline B49 would exclude, with the scorer's reason;
- rescues;
- safety-net overrides;
- how the earlier gold-neutral calls are classified, with "neutral" kept apart from "irrelevant".

**Limits of the replay:**
- It cannot measure recall on headlines the old scorer rejected outright, because those were never stored. The shadow log collects them from now on.
- Prices after the headline are not used.

**Shadow (2–3 days):** every decision that matters goes to `gold_shadow.jsonl`. **Before switching on `GOLD_FILTER`, I will present:**
- every "exclude" and "rescue";
- protected coverage;
- uncertain verdicts and fallbacks;
- timing;
- the measured extra scorer tokens against savings.

That shadow evidence is required as well as the acceptance tests passing here.

## 12. Cost (estimates, to be measured)

| Item | Estimate |
|---|---|
| Scorer additions | **+₹8–10/day** (input +436 tokens per call; output +15–20 tokens per listed headline), paid while in shadow too |
| Grouped and paced actual lookups | **−₹9–12/day** (about 40–50% of ~₹23/day) |
| Gold filter, when on | **−₹3–5/day** (~5% of breaking analyses, from the earlier manual review) |
| Conditional pre-release skips, when on | **−₹3/day** |
| Net during shadow | about **₹0–3/day saved** |
| Net with everything on | about **₹5–10/day saved** |

B49's value is the gold focus, not the saving.

## 13. Open limits

- Analysis prompts change with B49 itself (`GOLD_LENS`), so before/after quality comparisons start at the B49 deployment time. The technical review already splits reads by data source.
- **Whether the new instructions shift the old score** can't be guaranteed. It can only be measured: compare the scores of analysed records and analyses per day before and after.
- Release tiers are title rules. A conditional release can still be analysed after it lands, so a surprise isn't lost.

## 14. B49.1: the independent review (17 Dec 2026)

The architecture is unchanged. `GOLD_FILTER` and `RELEASE_FILTER` stay in shadow, `GOLD_LENS` and the gold drivers are kept, and the technical engine, scheduling, strategy, bridge and technical memory are untouched (byte-identical, test 38b).

| # | Review point | What changed |
|---|---|---|
| 1 | Protected-category loophole: Hormuz at 9 with B/6 or B/7 and no `p` was excluded or downgraded | `decide()` rewritten (section 4). Only a high-confidence C may lower; A/B never lowers; the safety net and the material-change guard apply to every exclusion. Hormuz B/6 and B/7 now stay at 9, analysed at once. |
| 2 | "Banana" accepted as B | `gold_lens.check()`: exact codes, whole scores 1–10 (not 7.5, "8/10", True, 0, 11), both fields or neither, contradictions detected. None of these ever excludes or delays. |
| 3 | Upstream coverage | Audit findings below. Five targeted Google News queries; a word-bounded gold-driver filter; gold drivers first at the cap, oldest first, one tier up per run waited (no starvation); aged-out drivers logged; the daily scoring budget raised to cover the whole day. |
| 4 | Omitted protected developments | Required "!" verdicts in the same call; one re-judgement in the next run; omissions logged in full, not sampled. |
| 5 | Actual values | The search must return value, release date and source. Checks: one number, no hedges or ranges, the forecast's unit, a plausible size, this release's date, a named source. Equal to forecast or previous is accepted. Rejections are paced misses, with reasons kept. A late material surprise on a core or high-impact release gets one reassessment with the earlier conclusion; the phone hears only if the gold view changed. No new official endpoints were guessed. |
| 6 | Reporting | Replay and a free shadow summary report the eight categories separately, plus latency (path changes; publication-to-analysis minutes). Unlisted is never counted as irrelevant. Replay measures prompt drift against the genuine B48 scores of the time; live, one B48-prompt call an hour (shadow only) measures it on fresh headlines. |
| 7 | Regression tests | `tests/test_b49_offline.py`: 38 tests, all passing; mutation-checked (each loophole, reintroduced, fails the suite). |

**Coverage audit (repo data, 15–16 Dec):**
- **Budget:** `news_seen.json` shows 240 headlines scored an hour, which is 6 runs × the 40 cap. The 100-call daily budget ran out at 16:31 UTC on 16 Dec (17:xx on 15 Dec), so from 22:00 to 05:30 IST no headline was scored. `MONITOR_AI_BUDGET` was not passed by the workflow, so it could not be changed. B49.1 sets the default to 150 and wires the variable.
- **Cap order:** the cap cut in feed order, and the last query (Fed, ECB, BoJ) came last. B49.1 orders by gold-driver priority at the cap.
- **No query for:** central-bank gold, ETF and physical demand, bond yields, banking and credit stress, tanker and shipping disruption, or central banks beyond the Fed, ECB and BoJ. Five queries were added. The existing sources and queries are unchanged.
- **Noted, not changed:** the existing queries use single quotes ('Red Sea', 'Truth Social'), which Google does not treat as phrases. They are left as they are (to preserve the existing sources) and flagged for a decision.

**Cost (estimates from the usage ledger: scorer ≈ $0.0026–0.0038 a call, mostly output):**
- Budget 100 → 150: about +44 calls a day, ≈ +₹11–14/day. This is the price of scoring the US afternoon.
- Required verdicts: ≤10 minimal items a call, ≈ +₹3–6/day.
- B48 baseline: 24 calls a day while in shadow only, ≈ +₹6–8/day; off when the filter goes on.
- Late reassessment: one analysis (≈ $0.015) only on a material late surprise; rare.
- New queries: free. They feed the same capped call.
- Actual-value verification: no extra calls; rejections retry on the existing pacing.

## 15. B49.2: production isolation (17 Dec 2026)

**Why.** Shadow mode must not influence production. B49.1 asked for the gold verdict inside the production scoring call, and that moved the any-market score:
- **Replay:** 63 of 297 re-scored headlines fell below the alert bar, against 12 that rose.
- **Live:** in the first hourly B48 comparison, four oil and war headlines fell from 7 to 4.
- **Investigation of the four:**
  - The published Gold bias was Bearish before and after.
  - Three were recaps of the Gulf tanker story, which was analysed at 00:12, 00:22, 00:32 and 01:02 UTC.
  - The fourth, "Yemen vows crushing blows against Saudi Arabia", would have been a one-hour watch under B48, not an immediate analysis.
  - Nothing was back-filled.

**Architecture.**
| Part | Production (acts) | Shadow (logs only) |
|---|---|---|
| Headline scoring | `news_monitor.score`: the B48 prompt byte for byte in every mode and switch setting (tested) | — |
| Headlines per call | B48's sources, keyword filter, dedup and feed order, cut at 40 | the B49.1 gold-first order: counted (`shadow.order_would_take`) |
| Gold discovery | the five queries and gold-driver words, only in spare room under 40 plus `GOLD_EXTRA_CAP` (10); never a headline B48 had, cut or not | — |
| Daily scoring budget | 150 (live), measured: `budget.extra_*` | — |
| Gold verdict | none | `gold_shadow.py`: buffer → one gold-only call an hour → `decide()` against the B48 score → `gold_shadow.jsonl` |

**Shadow guarantees.**
- **Copies only.** The buffer holds plain copies taken before production acts: headline, B48 score, change class.
- **What it holds:** every B48-listed headline (4+), every gold-driver headline, and a reproducible sample: `int(md5(headline hash)[:8],16) % 12 == 0`.
- **Bounds:** deduplicated, at most 300 headlines and 6 hours, persisted in `news_seen.json` across Actions runs.
- **When it runs:** after every production step of the run, only with 75 s to spare, under its own budget (`GOLD_SHADOW_BUDGET`, 30 calls a day; production keeps `MONITOR_AI_BUDGET`).
- **Failures:** every failure is caught. A failed batch is kept and retried at the next due time, then dropped after 3 tries and counted. `GOLD_FILTER=on` is not acted on (logged warning). `GOLD_SCORING=off` stops the shadow; production is the same either way.

**"Gold" needs market context.**
- **Market words required:** "gold" counts as a driver only with words such as price, futures, reserves, central-bank buying, ETF, demand, imports, duty, tax, jewellery or mining. "Bullion", "precious metals" and jewellery demand, sales or imports count on their own.
- **Crime stories:** these (theft, snatching, seizure, smuggling, arrest) count only with a material word: policy, duty, tax, tariff, import rules, government, crackdown, tonnes, surge, demand, central bank, premium, quota. "Gold ornaments worth Rs750,000 snatched" is not a driver; "Gold smuggling surges after India raises import duty" is.

**Tests** (`tests/test_b49_offline.py`, 47 tests):
- **Production isolation:** nine monitor runs, the state saved and reloaded between them as in Actions. The production scorer's answers are identical in every scenario.
- **Scenarios:** shadow off; random verdicts; `GOLD_FILTER=on`; the shadow failing, timing out, answering garbage or out of budget. Production state, history files, analyses, pushes, Telegram and scorer prompts are identical in all of them.
- **Mutation-checked:** 17 deliberate faults were re-introduced one at a time (leaks, displacement, order, failure escape, copy, keyword context, drift arithmetic), and the suite caught every one.

**Validation still to run:** the four-arm replay (Actions → B49 gold replay, mode `replay`) on the frozen set up to 2026-12-17T01:00Z. It reports four things apart:
- Gemini's own variability (B48 vs B48);
- combined-prompt drift net of that variability;
- gold-only verdict quality;
- what the replay could not hold fixed (listed in the report).

The live discovery and budget audit comes from the `shadow` mode.

**Deployment.** Each build's first production run is recorded in `news_seen.json` → `b49.builds`, for the paper-trading experiment. Alerts made before that time are not changed or back-filled.
