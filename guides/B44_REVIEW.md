# B44: fewer repeat analyses and day-view rebuilds, material news still at once

Build b44, 16 Dec 2026. Scope: the fundamental pipeline only (breaking news and the day view, "Market Bias").
**The technical engine was not modified**: `chart_read.py`, `chart_replay.py`, `chart_bench.py` and `strategy/` are byte-identical to b43 (checked by test 27).
The app (`docs/`) is unchanged, so the build shown in the app stays b43. To see that b44 is live, look for the `b44` block in `news_seen.json` (written by the first run) or the Actions log line "B44 rules in force from now".

## What changed

### 1. Day view (Market Bias), `daily_bias.py`
| Trigger | Before | B44 |
|---|---|---|
| Scheduled release | at once | at once (unchanged) |
| Routine breaking news | rebuild at most every 30 min | rebuild at most every **120 min** (`DAYVIEW_COOLDOWN_MINUTES`) |
| Material breaking news | every 30 min, like the rest | **at once** (`DAYVIEW_MATERIAL_BYPASS`) |
| No view yet today, stale over 20 h, new prompt version | at once | at once (unchanged) |

What counts as material is read from what the new alerts already contain: each alert's calls per asset and the scorer's change class. **There is no extra Gemini call.** A breaking alert is material when one of these holds:
- it is an escalation, de-escalation, contradiction, official confirmation, new figures or a policy change;
- it calls an asset against the day view (bullish against bearish). This does not count when the view has already read that same call from that story and kept its own. Without that exception, the Iran story's 25 "oil up" alerts against an "oil down" day would each have forced a rebuild. Measured on 15–16 Dec, a plain "any opposing call" rule fires on 53 of 91 alerts, and this rule fires on 27;
- it makes a strong call on an asset the view has as neutral, or a call two steps stronger than the view's own (slight → strong), and that call is new from its story;
- it is a 10, or a 9 on a story the view has not yet seen at 9.

Where the case is unclear, the view is reassessed. An alert with no earlier alert from its story counts as new. If the view has no call on an asset, it is treated as neutral there.

Each rebuilt view stores its reasons in `daily_bias.json` → `why`.

### 2. Same-story follow-ups, `news_monitor.py`
After a story is analysed, its routine follow-ups are held for **60 min** (`SAME_STORY_COOLDOWN_MINUTES`, was 30). They are then analysed together in one call, with every held headline in the prompt.
- **The first headline of a new story at 8+ is analysed at once.** This is unchanged. A new 7 still waits up to an hour for the market to confirm it, as before, because B44 changes no thresholds.
- **Material follow-ups go at once**, at 8 or 9 alike (`STORY_MATERIAL_BYPASS`):
  - an escalation, de-escalation, contradiction, official confirmation, new figures or a policy change;
  - a 10;
  - the market already moving on the follow-up. This is checked every run for held headlines, with the same net-of-trend confirmation rule as before and no AI;
  - the third small detail held on one story (cumulative developments).
- **Duplicates, rewordings and repeat reporting are never analysed.** They stay as updates under the alert, with their time, source, score and class (`change`).
- **A held follow-up is always analysed in the end**, with no new headline needed: the run after its gap ends releases it. The "too old" limit (2 h) now counts from the end of the gap, so a wait that the bot itself imposed can never drop a headline.
- **If the scorer gives no class**, the old 30-minute gap applies. When unsure, the bot is never slower than before.
- **A material follow-up also bypasses the day-view cooldown.** Its class is stored on the alert (`change`), and the day-view rule reads it on the next step of the same run. Tests 25 and 26 cover this end to end.

To classify follow-ups, the existing headline-scoring call (flash-lite) now also returns `change`. That adds about 120 input tokens per scoring call and a few output tokens per linked headline. There is no new call, and models, thinking, thresholds and grounding are all unchanged. Notification rules are unchanged: a 10 rings, a new 9 rings, and a followed story rings on a hard market move.

### Challenged and changed from the brief
**"9/10 genuinely new → immediate" is implemented as "genuinely new = one of the material changes", not "any 9 with new_fact".** On 14–16 Dec, 36 of the 152 follow-ups were 9s on stories already alerted, 25 of them on one Iran story. Before B44 these waited 30 minutes and were folded in with the rest. A score-only rule would send each of them at once. The replay shows that this alone would cancel most of the saving: 8 analyses avoided instead of 21 over two days, before even counting the 44 folded 9-scored updates that could each become an analysis of its own. A 9 that is an escalation, official confirmation, contradiction and so on still goes at once. A 9 that only repeats or details an event already analysed is read with the rest at the end of the gap. One line in `_go_now` reverses this if you prefer.

**"Challenge to the day view" is judged after the analysis, not by the scorer.** The scorer sees only a headline. Asked whether that headline challenges the day view, it would flag almost every follow-up of a long story. In the day-view step, the analysed alert's own calls are compared with the view, with the novelty rule above.

## Timestamps kept apart
| What | Where |
|---|---|
| Headline published | `pub` / update `t` |
| Update recorded | update `t` under the alert |
| First held for the gap | `held_t` on the alert |
| Analysis made | alert `t` |
| Reason it went inside the gap | `why_now` |
| Day view rebuilt | `daily_bias.json` `built` (and `why`) |

## Monitoring for the 22 Dec review
`news_seen.json` → `b44`:
- `since`: the first b44 run, which is the deployment time.
- `build`: "b44".
- `days[YYYY-MM-DD]`: counters by IST day, kept 30 days.

| Counter | Meaning |
|---|---|
| `story.analysed:new` / `story.analysed:follow-up` | breaking analyses performed |
| `story.held` | follow-ups held for the story's gap |
| `story.released` | held ones analysed when the gap ended (no new headline needed) |
| `story.folded` | headlines read inside another analysis of their story, so analyses avoided |
| `story.bypass:<reason>` | analysed inside the gap: escalation, official, market reacting, details adding up, 10 … |
| `story.update:<class>` | duplicates, rewords and repeats kept as updates (repeat, detail, unclassified …) |
| `story.too_late` | held, then too old to analyse (expected 0) |
| `day.rebuild:<reason>` | day views built: release, cooldown over, material, new day view |
| `day.bypass:<reason>` | which material reason forced it |
| `day.avoided` | rebuilds the pre-B44 30-min rule would have made (shadow clock, an estimate) |
| `day.not_built` | due, but the answer was unreadable or failed (the last view was kept) |

## Rollback (repo variables, no code change)
| Variable | Default | Pre-B44 |
|---|---|---|
| `DAYVIEW_COOLDOWN_MINUTES` | 120 | 30 |
| `DAYVIEW_MATERIAL_BYPASS` | on | off |
| `SAME_STORY_COOLDOWN_MINUTES` | 60 | 30 |
| `STORY_MATERIAL_BYPASS` | on | off |

With all four at pre-B44 values, the old behaviour is restored. For the day view, test 22 checks this exactly: 874 decisions on the real history, identical to the b43 rule. The story gap matches to the minute. The scorer still returns `change`, which is then unused.

## Tests (all passing)
B44 suite: 27 scenarios, including the mandatory pair.
- **25:** bullish day view, both cooldowns active, a contradiction follow-up scoring 8 with a bearish call → analysed at once → day-view bypass ("contradiction", "against the day view on Gold") → reassessed bearish.
- **26:** the mirror, bearish → bullish.
- Others: new story at once; duplicate kept as an update; routine follow-up held 60 min, then released with no headline; the six material classes at 8; a genuinely new 9 goes and a detail 9 waits; a 10 goes; details add up; unclassified gets 30 min; market moving releases a held one early; notification rules unchanged; grounding and models unchanged; counters and stamp; day-view materiality cases; config and rollback; technical files untouched.

Earlier suites, run on b43 code, b44 code and b44 with the rollback values, each from an identical copied state:
- `t_e2e`, `t_hook`, `t_news`, `t_rolls`, `t_turns` pass on all three.
- `t_daybias` and `t_e2e_fresh` pass on b43 and on the rollback, and differ on b44 only where they assert the old 30-minute day-view rebuild.
- `t_stories` passes on b43 and on the rollback. On b44 it passes in full once its two held 9s are made 8s, which is the one intended difference.

## Historical validation (repo records, 14–16 Dec)
| | Measured / replayed | Estimated |
|---|---|---|
| Day views, 28 h | real 38; pre-B44 rule replayed 43 (calibration); **B44 rule replayed 27 (−37%)**: 19 material, 5 cooldown, 3 releases | a replayed rebuild uses the real view in force at that time, because the real model output isn't available |
| Alert → day view that includes it | before: median 10 min, 90th percentile 21, max 30. **B44: median 11, 90th percentile 70, max 107** | routine alerts only; material ones still go within the run |
| Breaking analyses, 2 days (207: 55 new, 152 follow-ups) | **up to 21 avoided (−10%)**; 84 follow-ups would wait, extra wait median 21 min, max 60 | upper bound. The change class isn't in old records, so only 10s, market confirmations and reversed calls (as a stand-in for contradictions) could be counted as bypasses. Lower bound 0 if every held one would have been classed material |

**Cost, estimated:**
- Per-call cost from the b43 usage ledger (only 2 calls each so far): breaking analysis ≈ $0.018, day view ≈ $0.011, at the ₹86/$ display rate in `gemini_prices.json`.
- Expected saving: up to ≈ ₹16/day on breaking analyses plus ≈ ₹13/day on day views, so **up to ≈ ₹29/day**. That is about 18% of the ≈ ₹164/day spent on 15–16 Dec, and roughly double that in rupees after the 1 Jan price rise.
- The scoring addition costs under ₹1/day.

B44 trims repeats. **It does not solve the cost on its own: the largest line is still breaking-analysis volume (about 60 a day), which B44 deliberately leaves to the existing thresholds.**

## Effect on the technical view
None in code. The technical read's macro line already shows the day view with its real built time and age (`macro_view`). With the 120-min cooldown, that line can be up to about 2 h old on quiet routine news instead of up to 30 min. Material news refreshes it as soon as it lands.

## Files
- `news_monitor.py`
- `daily_bias.py`
- `guides/ARCHITECTURE.md` (the `news_seen.json` row)
- `guides/B44_REVIEW.md` (this file)
- `.github/workflows/news-monitor.yml` (4 optional repo variables)
