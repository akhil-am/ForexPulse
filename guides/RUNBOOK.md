# Runbook

## Where to look
Actions tab > the workflow > latest run > the step log. The dashboard "Data sources" panel and the Telegram command `/sources` show provider status.

## Symptoms
| Symptom | Likely cause | Fix |
|---|---|---|
| No pre/post alert for a release | cron-job.org jobs missing (event added after 8 AM IST run, or Schedule News Jobs failed) | Run **Schedule News Jobs** manually; check jobs named `NI|<date time>` in cron-job.org |
| Alert says "actual not available yet" | Calendar feed has no actual and web search failed | Wait for the UPDATE message; if missing, check Gemini quota |
| Provider shows API KEY REQUIRED | Secret missing or misnamed | Add the secret with the exact name from `guides/PROVIDERS.md` |
| Provider UNAVAILABLE (plan) | Endpoint not in your plan | Ignore, or upgrade; the bot reports it and carries on |
| Provider UNAVAILABLE (schema) | Dataset/series ID or field names are wrong or changed | Read the log line, fix the ID in the provider module, rerun Data Sources Check |
| Provider FAILED (rate) | Quota hit | Lower call frequency; GDELT needs 5.5 s spacing |
| Gemini error 404 "model not found" | Google retired the model name | Handled automatically: `gemini_client.py` picks the newest available model. If it still fails, the key may lack model access: check it in Google AI Studio |
| "AI step failed 3 runs" Telegram warning | Gemini quota or key problem | Check the key and the free-tier quota; raise `ALERT_THRESHOLD` to reduce calls |
| Duplicate or missing commits / push rejected | Two workflows writing one file | See state-file table in `guides/ARCHITECTURE.md`; keep one writer per file |
| Commands never answered | Monitor not running, or chat not in the recipient list | Check the cron-job.org monitor job; add the chat ID to `TELEGRAM_CHAT_IDS` |
| Too many or too few breaking alerts | Threshold | Use the `tune-alerts` skill |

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
