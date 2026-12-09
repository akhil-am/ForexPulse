# Runbook

## Where to look
Actions tab > the workflow > latest run > the step log. The dashboard "Data sources" panel and the Telegram command `/sources` show provider status.

## First step for any problem
Run **Health Check** from the Actions tab. It reports, in one Telegram message and in the log, whether the secrets are set, Telegram and Gemini work, the timers for the next 24 hours exist, the news monitor is really being triggered every 10 minutes, and recent alert runs failed. Most of the problems below show up there first.

## Symptoms
| Symptom | Likely cause | Fix |
|---|---|---|
| Timers exist but no run ever starts (no alert, no error) | The secret `GH_DISPATCH_TOKEN` is missing, empty or lacks 'Actions: Read and write'. cron-job.org fires, GitHub refuses, and nothing is visible | Create a fine-grained token (only this repository, Actions: Read and write), save it as the secret `GH_DISPATCH_TOKEN`, rerun **Schedule News Jobs** (timer titles carry a fingerprint of the token, so timers made with an old or empty token are replaced automatically; the old ones only return 401 and expire), then run **Health Check** (its GitHub token line proves the token works). The same token goes in the cron-job.org monitor job's `Authorization: Bearer` header |
| No pre/post alert for a release | cron-job.org jobs missing (event added after 8 AM IST run, or Schedule News Jobs failed) | Run **Schedule News Jobs** manually; check jobs named `NI|<date time>` in cron-job.org |
| Alert says "actual not available yet" | Calendar feed has no actual and web search failed | Wait for the UPDATE message; if missing, check Gemini quota |
| Provider shows API KEY REQUIRED | Secret missing or misnamed | Add the secret with the exact name from `guides/PROVIDERS.md` |
| Provider UNAVAILABLE (plan) | Endpoint not in your plan | Ignore, or upgrade; the bot reports it and carries on |
| Provider UNAVAILABLE (schema) | Dataset/series ID or field names are wrong or changed | Read the log line, fix the ID in the provider module, rerun Data Sources Check |
| Provider FAILED (rate) | Quota hit | Lower call frequency; GDELT needs 5.5 s spacing |
| Gemini error 429 "exceeded your current quota" | The model's free quota is used up or zero (each model has its own; newest models are often tiny) | Handled automatically: the client tries the next model, and alerts still go out with plain data plus a note. To save quota set the repo variable `GEMINI_GROUNDING=0`; to remove limits enable billing in Google AI Studio. Daily quotas reset at midnight Pacific |
| Gemini error 404 "model not found" | Google retired the model name | Handled automatically: `gemini_client.py` picks the newest available model. If it still fails, the key may lack model access: check it in Google AI Studio |
| "AI step failed 3 runs" Telegram warning | Gemini quota or key problem | Check the key and the free-tier quota; raise `ALERT_THRESHOLD` to reduce calls |
| Duplicate or missing commits / push rejected | Two workflows writing one file | See state-file table in `guides/ARCHITECTURE.md`; keep one writer per file |
| Commands never answered | Monitor not running, or chat not in the recipient list | Check the cron-job.org monitor job; add the chat ID to `TELEGRAM_CHAT_IDS` |
| Ran the Breaking News Monitor and nothing arrived | Usually normal: only headlines scoring 7 or more of 10 alert, and quiet news sends nothing | Read the run log: `headlines: N fetched ... M new`, then `highest scores: [...] (alert threshold 7)`. If the log shows `scoring/analysis failed`, the line names the real error (Gemini key, quota or model) |
| **Schedule News Jobs** fails with `429 Too Many Requests` | cron-job.org allows 5 job creations per minute and 100 API requests per day | Already handled: creation is paced (one every 13 s) and a 429 is waited out. If the log reports missing timers, wait a few minutes and run it again: it skips timers that exist, and the workflow also runs at 8 AM, 2 PM and 8 PM IST |
| Too many or too few breaking alerts | Threshold | Use the `tune-alerts` skill |

## Timing facts worth knowing
- The pre-release brief only goes out 5 to 20 minutes before a release. If the first run of the day happens at 6:58 PM for a 7:00 PM release, there is no pre-brief; the post-release alert still arrives.
- If you start **Schedule News Jobs** by hand at 6:58 PM, it creates only the +2, +7 and +15 minute timers. Run it earlier, or the morning run will already have made all four.

## Routine
- Daily: nothing. The 8 AM IST run schedules the next 24 hours.
- Weekly: read the Sunday digest. After a few weeks, check hit rates before trusting any bias.
- Monthly: confirm all providers are still CONNECTED; rotate keys if exposed.

## Rotating a key
Create a new key at the provider, update the GitHub secret, run **Data Sources Check**, then revoke the old key.

## Re-running things
Every workflow can be started by hand (Run workflow). **Backfill History** can be re-run safely: backfilled rows are replaced, live rows are kept.

## Disclaimer
The bot gives macro interpretation from data, not financial advice or trade signals.
