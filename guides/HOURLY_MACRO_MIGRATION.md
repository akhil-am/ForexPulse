# Hourly macro engine - migration guide

> Collect continuously. Analyse collectively. Reason once per hour. Preserve technical intelligence. Execute independently.

Status: **LIVE since 17 Dec 2026 ~23:55 IST**, switched on early at the owner's explicit request (the PaperLab
comparison window ran to 18 Dec 20:33 IST). Merged into `main`.
Switch: repo variable `NEWS_ANALYSIS_MODE`. The two workflows default to `hourly` when it is unset (the session could
not set repo variables); set it to `legacy` to switch back. In code (tests, other jobs) the default stays `legacy`.

## 1. Backup references

| What | Value |
|---|---|
| Last code commit in production | `ceae642c1e1473e8a46a5a2ebdd56250d84e443e` (B50.1: B49.2 news pipeline + B50.1 technical view) |
| `main` when the backup was taken | `8a282d8f83cbbb4e6647c10d5efa0c06e77040d6` (17 Dec 2026 17:52 UTC, a data commit; no code change after `ceae642`) |
| Backup branch | `backup/pre-hourly-macro` -> `8a282d8` (pushed and verified with `git ls-remote`) |
| Backup tag | `pre-hourly-macro` -> `8a282d8` - **to be created by the owner** (the session proxy refused tag pushes): `git tag pre-hourly-macro 8a282d8f83cbbb4e6647c10d5efa0c06e77040d6 && git push origin pre-hourly-macro`, or GitHub -> Releases -> Draft a new release -> Choose a tag -> type `pre-hourly-macro`, target the backup branch |
| Development branch | `feature/hourly-macro-engine` (no workflow runs on push; scheduled runs use `main` only) |

Nothing was deleted. Every legacy source, workflow, prompt, schema, test, history file, memory file, technical state
and usage log is unchanged and still used in legacy mode.

## 2. Architecture and data flow

```
every monitor run (~10 min, news-monitor.yml, one job at a time)
  RSS feeds + Google News queries + gold-driver queries   (same sources as legacy: news_monitor.raw_headlines)
    -> keyword filter (legacy KEYWORDS or a gold-driver word)                    no AI
    -> dedup: legacy fingerprint, canonical URL, near-duplicate (word overlap >= 0.85 with a headline of the last 6 h AND no material difference)
    -> story groups (word overlap >= 0.34 with 3+ shared words)                  no AI
    -> macro_state.json buffer, status "pending"                                 persistent
  price shock detection (unchanged thresholds) -> a "Price shock: ..." item in the buffer, no AI
  scheduler: is an hour slot or a release due?
    no  -> nothing else (technical view runs as before)
    yes -> ONE Gemini call (schema JSON) with: previous view, story memory, the batch grouped by story,
           one market window, trend, releases, backdrop, calendar ahead, the view's own track record
        -> validated -> rendered into the day-view text format -> daily_bias.json + daily_bias_log.json
        -> only then: batch headlines "processed", story memory merged, relevant groups to news_log.json
chart_read.watch (technical view) - unchanged, independent, runs every run
```

What hourly mode does NOT run: headline scoring (`news_monitor.score`), story classification (`_classify`), the
watch/confirm queue, breaking analysis (`_analyse`), shock analysis (`scan_price_shocks`), the gold shadow
(`gold_shadow.run_if_due`, which also made the B48 baseline sample), and the per-news day view (`daily_bias.refresh`).
Every one of their call paths (retries, format repair, fallback models, grounding) is skipped with them, because
`main()` never enters them (`tests 01, 16, 21`). Legacy mode runs exactly the old sequence.

### Release exception
`news_analysis.py` (news-impact) is unchanged: it still verifies actuals, sends pre/post alerts and logs one record per
released event with the release group id. The next monitor run (within ~10 min) finds records of a group it has
not read yet (last 3 h) and reads at once - trigger `release`, or `release+hourly` when the hour is due too - with
every headline waiting at that moment. One read per release group: the same record seen again never triggers again
(test 13); a late figure logged later as a new record is new information and does trigger. A release without an AI
view (Gemini down at release time) still triggers: its figures are evidence; no bias is invented for it.
Unscheduled news is never treated as a release. After a release read, the next hour re-reads only if there is new
news, or if the release read is older than `MACRO_QUIET_MINUTES`.

### Scheduling policy
- Slot = UTC hour. At each run the due slot is the last completed hour. A read takes every pending headline collected
  before the current hour began (a release read takes everything pending).
- Late or missed runs: one read covers every missed slot (no catch-up storm); the reasons say how many (test 09).
- Quiet hour (no new headline, no new release): re-read the markets if the last read is older than 55 min and gold
  is trading; with the market shut (weekend, daily break) no call. Headlines are never invented.
- Failure: the previous view stays, every headline stays pending, the failure is logged; one retry after 20 min; after
  two failures the slot is given up and its headlines join the next hour's read (test 11). No retry loop on every run.
- Daily safety cap: 40 macro calls (IST day) across all triggers and retries; hitting it is logged and counted.
- Capacity: 300 headlines a read; the rest are held for the next read with a count shown to the model and stored in
  the view (`batch.held`). Headlines waiting 3 h+ go first, then protected subjects, then oldest (tests 05, 23).
- Delay: a headline is read at the first run after the hour it was collected in: 0-60 min plus up to ~10 min for the
  run. Measured on 1,286 headlines of 17 Dec (section 7): +44 min median, +63 min max over legacy.

### Exactly-once - what holds and what does not
- One job at a time (workflow concurrency group `news-monitor`), so two runs never read the same slot concurrently.
- The slot, batch and release state are saved by the job's commit at the end. If a run calls Gemini and then dies or
  cannot push (3 push attempts), the next run repeats the read: **at least once**, never lost (test 08b). The cost of
  that case is one extra call.
- The daily cap bounds any repeat loop.

## 3. State: `macro_state.json` (written by news-monitor only)
| Key | Contents |
|---|---|
| `buffer` | headlines: `id`, `title` (publisher suffix removed), `source` (outlet), `url`, `pub`, `collected` (UTC ISO), `fp` (legacy fingerprint, 16 characters), `cluster`, `status` (pending/processed), `batch`, `dups`/`srcs` (merged reports), `protect` (gold_lens category), `carried`, `score`/`note` (the read's score for its group, when relevant). Pending items are never pruned; processed ones after 6 h (24 h when the read weighed them) |
| `seen`, `urls` | fingerprints and short keys of canonical URLs, 36 h |
| `slot` | `done` (last slot read), `tries`, `failed`, `reused` |
| `releases` | release group -> record ids read, batch, status |
| `memory` | `stories`: id, title, status, first/last, `facts` (what was reported, max 4, timestamped), `read` (interpretation), groups |
| `batches`, `failures`, `calls`, `counts`, `last_ok`, `watermark` | audit, daily calls, freshness |

`daily_bias.json` keeps every legacy field (version, built, covers, alerts, releases, theme, bias, strength, views,
story, confidence, check, drivers, why, text) and adds: `mode`, `engine`, `trigger`, `batch` {id, window, news,
stories, held, releases}, `last_ok`, `watermark`, `invalidation`, `release_exception`. `daily_bias_log.json` gets one
entry per read, graded at 1h/4h/24h exactly like before.

## 4. Dependency audit
| Consumer | Uses | Hourly mode |
|---|---|---|
| `daily_bias.window/prompt/due/refresh` | records with bias; per-alert calls, tallies, per-headline reaction sums | Not called in hourly mode; unchanged for legacy and rollback. The hourly prompt uses releases **with or without** a bias, one market window per read (no per-headline reaction windows, so nothing is double-counted), story groups instead of alert tallies, and any earlier analysed alerts still in today's window |
| `daily_bias.fill_grades`, `_log_view` | log entries | Same entries, graded the same way |
| `chart_read.macro_view` | `daily_bias.json` built, bias, strength, views | Same fields; the technical prompt already shows when the macro view was made. `chart_read.py` is byte-identical to `ceae642` (test 17) |
| `app_data.day_view` | needed at least one alert with a bias today | Shows the hourly view even on a day with no alerts; "Set by the hourly read of N headlines" / "the release read"; `mode`, `trigger`, `stale` (older than 2 h) added |
| `app_data.noted` / Today "news" list | `news_log.json` scored 5-6 headlines | Collected headlines with their status: waiting for the next read / weighed in a read (the read's own 1-10 for that story group) / read without weight. No per-headline bias or grade |
| `news_log.json` -> release prompts' "also in the news" | scored headlines | Groups the read scored 5+ are logged there, marked "(hourly read)" |
| Record tab, `history_breaking.json` | breaking alerts | Kept as history. No new breaking alerts in hourly mode, so the breaking track record stops growing; the day-view track record keeps growing |
| Phone notifications | release pushes; breaking rings (9-10 scores); shock rings | Release pushes unchanged. **No breaking rings** (nothing is scored). Shock rings kept within the same 3-a-day budget, as a plain price message |
| `gemini_usage` | purpose from the caller | New purposes: "hourly macro", "release macro", "macro retry"; attempts (API requests), tokens incl. thinking, cost per call as before |
| PaperLab | `chart_read.json`, `chart_watch.json`, `market_state/GOLD.json` | Not written by the hourly engine (test 19); schemas unchanged |
| `weekly_recap.py`, `monthly_recap.py` | breaking alerts with a bias, as stories | No new breaking alerts in hourly mode, so `monthly_recap._news` adds the hourly reads in the window (entries of `daily_bias_log.json` marked `mode: hourly`), one line per theme with its view and how many reads had it. Windows without hourly reads are unchanged (test 26) |
| Telegram commands, outcome grading, rates trial, B44/B49 stamps | - | Unchanged |

## 5. Configuration
| Repo variable | Default | Meaning |
|---|---|---|
| `NEWS_ANALYSIS_MODE` | `hourly` in the two workflows (`legacy` in code) | `legacy` switches back to the B49.2 pipeline (news-monitor and publish-app read it) |
| `MACRO_MAX_HEADLINES` | 300 | headlines per read; the rest wait |
| `MACRO_DAY_CAP` | 40 | macro calls a day, all triggers and retries |
| `MACRO_QUIET_MINUTES` | 55 | a quiet hour is re-read only after this |
| `MACRO_RETRY_MINUTES` | 20 | wait before the one retry |

The model is unchanged: role "analysis" (the same as the day view), no grounding. In hourly mode the legacy-only
variables (`MONITOR_AI_BUDGET`, `HEADLINES_PER_RUN`, `GOLD_*` shadow switches, `DAYVIEW_*`, `SAME_STORY_*`,
`STORY_MATERIAL_BYPASS`) have no effect; leave them as they are for rollback. `GOLD_LENS` and `GOLD_DISCOVERY` still apply.

## 6. Tests
`python -m unittest tests.test_hourly_offline -v` - 30 tests (25-26: go-live first run, recaps) for the brief's 24 cases (Gemini mocked; 01 collection
without AI, 02 exact/URL duplicates, 03 similar, 04 material differences kept, 05 protected kept and first, 06
persistence and corrupt state, 07 one call per slot, 08 duplicate invocation and lost save, 09 missed runs, 10 timeout /
invalid / incomplete output, 11 recovery, 12 release, 13 duplicate release, 14 release + hour, 15 breaking waits, 16
shocks, 17 technical independence, 18 dashboard, 19 PaperLab files, 20 history, 21 legacy unchanged, 22 rollback, 23
burst over capacity, 24 usage with retries). B49 (47) and B50 (21) suites still pass. The gemini, providers, weekly
and grouping suites fail identically on `main` before this change (pre-existing).

## 7. Offline comparison on recent history (free)
`python macro_compare.py` on `gold_shadow.jsonl` (17 Dec 01:02-17:21 UTC: every headline legacy listed at 4+, every
gold-driver headline and a 1-in-12 sample of the rest; 1,286 headlines):

| | Result |
|---|---|
| Retained as separate items | 1,270 |
| Merged as the same report | 16 (all checked by hand: same fact, another outlet or wording; none carried a different figure or event) |
| Excluded by the hourly engine | 0 (relevance is Gemini's call in the read) |
| Story groups | 775 (largest 45 headlines) |
| Per hour in this sample | median 71, max 142 (the full feed: ~200-290 new headlines an hour on 16-17 Dec) |
| Legacy path of retained | analysed at once 242, watched 136, noted 339, dropped 519 |
| Delay, headlines legacy analysed at once | legacy: median 40 / max 99 min from publication; hourly: median 80 / max 149; **added: median 44, max 63 min** |

Most of the delay from publication is the feeds' own lag (Google News), not the bot. Accuracy is NOT measured by
this comparison; only a live trial can show whether one hourly read is as good as the per-news reads.

## 8. Cost (estimates, current prices; both sides double on 1 Jan 2027)
Legacy news pipeline on 17 Dec (ledger, 00:30-17:50 UTC, a heavy Iran/Hormuz day): headline scoring 105 calls $0.31,
breaking analysis 88 calls $1.12, day view 58 calls $0.79, gold shadow 18 calls $0.18, baseline 1 call: **~273 calls,
~$2.40 (~Rs 206)**. Technical view 30 calls $0.69 - unchanged by this build.

Hourly: 24 routine reads (fewer on weekends: quiet shut-market hours are skipped) + 1-5 release reads + 0-2 retries.
Per read: input ~6-13k tokens (300 headlines + context measured at ~13k), output JSON ~1.5k, thinking ~2-5k (the day
view averaged 2.2k on 4.7k input; more input may mean more thinking). Per read ~$0.018-0.040.
**~26-31 calls, ~$0.50-1.20 a day (~Rs 45-105), central ~Rs 65.** Calls -89%; cost -50% to -80% on a day like 17 Dec.
The call cut is not the cost cut: one read carries far more input and thinking than one scoring call.
Release analyses in news-impact (pre/post, actual lookups) and the technical view are unchanged and not in these
numbers. Verify with the ledger after a live trial ("hourly macro", "release macro", "macro retry").

## 9. Limitations
- Up to ~70 min added delay for every unscheduled event, including a Hormuz closure or an emergency Fed move (accepted
  in the brief). No breaking push for such news.
- Near-duplicate and story grouping are word-overlap heuristics: they can split one story into several groups (the
  read sees them together anyway) and, rarely, merge two reports of one fact worded differently. Any difference in
  figures, escalation/de-escalation/confirmation/policy/sanction/supply/revision words, negation, or names blocks a merge.
- The story memory is written by the model; facts and interpretation are kept apart but are not verified by code.
- The ten reasoning questions were rewritten from the brief's description (the working copy kept the requirement,
  not the exact list): check `macro_hourly.QUESTIONS` against your list.
- At-least-once, not exactly-once (section 2).
- Go-live: the first run in hourly mode only collects; the first read follows the next full hour, and the legacy view
  stays in force until then (a release still reads at once).
- Breaking alerts stop growing the Record tab's breaking statistics in hourly mode. The recaps see the hourly reads'
  themes instead of individual breaking stories.

## 10. Deployment checklist (only with the owner's approval, after the PaperLab comparison ends 18 Dec 20:33 IST)
1. Create the `pre-hourly-macro` tag (section 1).
2. Merge `feature/hourly-macro-engine` into `main` (fast-forward or merge commit). With `NEWS_ANALYSIS_MODE` unset
   nothing changes: legacy runs as before. Check one monitor run and one app publish.
3. Set the repo variable `NEWS_ANALYSIS_MODE=hourly`. The next monitor run collects; the first read follows at once
   (no previous slot), then hourly.
4. Watch the first runs: log lines "hourly mode: collected ..." and "macro read B... (hourly)"; `macro_state.json`
   committed; app shows "Last read: HH:MM IST · hourly".
5. After 24-48 h compare: the ledger (calls, tokens, cost by purpose), `macro_state.json` (held, failures, counts),
   and the day-view grades against the legacy days.
6. Rollback at any time: `guides/HOURLY_MACRO_ROLLBACK.md`.
