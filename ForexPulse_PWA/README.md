# ForexPulse PWA

A dark, mobile-first Progressive Web App for the Forex Factory economic calendar.

## Features included
- Today's High and Medium impact calendar events.
- Bank-holiday entries present in the calendar feed.
- IST display.
- Daily 08:00 IST web-push briefing.
- High/Medium event push reminders 30 and 5 minutes before release.
- Currency filters.
- iPhone Home Screen manifest and service worker.

## Local setup
Requires Python 3.10+.

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Generate a VAPID key pair once (requires Node.js/npm):
```bash
npx web-push generate-vapid-keys --json
```
Copy the returned `publicKey` to `VAPID_PUBLIC_KEY` and `privateKey` to `VAPID_PRIVATE_KEY`. Set `VAPID_SUBJECT` to a valid `mailto:` contact. Keep the private key secret and do not regenerate it after users subscribe.

Start:
```bash
python app.py
```

For local UI preview, open http://localhost:8000. Real iPhone installation and web push require a public HTTPS origin. The app must be added to the Home Screen before iOS web-push permission can be requested.

## Deploy
Deploy this repository as a single Python web service on a host that supports persistent processes and HTTPS (the included `render.yaml` is a Render Blueprint). Configure all variables from `.env.example` as environment variables. On Render, set `DB_PATH=/opt/render/project/src/data/forexpulse.sqlite3` to store subscriptions and sent-alert deduplication on the included persistent disk. Run exactly one app process/worker because the in-process scheduler is single-instance. Do not use an ephemeral filesystem for production subscriptions.

After deployment:
1. Open the HTTPS URL in Safari on iPhone.
2. Share → Add to Home Screen → enable Open as Web App → Add.
3. Launch ForexPulse from the Home Screen.
4. Tap Enable push alerts and allow notifications.
5. Confirm the test push arrives.
6. Leave the server running continuously.

## Data and timing notes
- The code interprets Forex Factory XML clock times as `America/New_York` by default. Verify a known event against the calendar and change SOURCE_TZ if needed before relying on alerts.
- Calendar refresh is hourly; event alert checks run every 15 seconds.
- Holiday coverage is limited to holiday events actually present in the feed. It is not an exhaustive bank-holiday source.
- The XML feed may not provide actual release values. This app displays actual only if present in the feed; it does not fetch a separate live actuals source.
- The daily digest sends after 08:00 on startup if the service was offline at the scheduled time, provided calendar data is loaded.
- This app is a personal calendar tool, not a trading signal. Review the calendar provider's current terms before redistribution.
- Push delivery depends on iOS notification permissions, network availability, and the push service. Do not treat it as guaranteed execution-critical delivery.
