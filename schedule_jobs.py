"""
Creates one-off cron-job.org jobs that trigger news-impact.yml at the exact times
needed for each upcoming red event: 10 min before, then +2, +7, +15 min after.
Run once a day (see schedule-news-jobs.yml). Safe to run twice: existing jobs are skipped.
"""
import os
import time
from datetime import datetime, timedelta, timezone

import requests

FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CRON_API = "https://api.cron-job.org"
CRON_KEY = os.environ["CRONJOB_API_KEY"]
GH_TOKEN = os.environ["GH_DISPATCH_TOKEN"]       # PAT with Actions: write on the repo
REPO = os.environ.get("GH_REPO", "akhil-am/ForexPulse")
BRANCH = os.environ.get("GH_BRANCH", "main")
WORKFLOW = os.environ.get("NEWS_WORKFLOW", "news-impact.yml")
CURRENCIES = {c.strip().upper() for c in os.environ.get("CURRENCIES", "USD").split(",")}
EXTRA_KEYWORDS = [k.strip().lower() for k in os.environ.get("EXTRA_KEYWORDS", "").split(",") if k.strip()]

OFFSETS_MIN = [-10, 2, 7, 15]   # minutes relative to the event time
HEAD = {"Authorization": f"Bearer {CRON_KEY}", "Content-Type": "application/json"}


def upcoming_slots():
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=24)
    r = requests.get(FEED, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    slots = set()
    for e in r.json():
        title = e.get("title", "")
        if e.get("country", "").upper() not in CURRENCIES:
            continue
        if not (e.get("impact") == "High" or any(k in title.lower() for k in EXTRA_KEYWORDS)):
            continue
        try:
            when = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
        except Exception:
            continue
        for off in OFFSETS_MIN:
            t = when + timedelta(minutes=off)
            if now + timedelta(minutes=1) <= t <= horizon:
                slots.add(t.replace(second=0, microsecond=0))
    return sorted(slots)


def existing_titles():
    r = requests.get(f"{CRON_API}/jobs", headers=HEAD, timeout=30)
    r.raise_for_status()
    return {j.get("title", "") for j in r.json().get("jobs", [])}


def create_job(slot):
    expires = (slot + timedelta(minutes=30)).strftime("%Y%m%d%H%M%S")
    job = {
        "title": f"NI|{slot:%Y%m%d%H%M}",
        "url": f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
        "enabled": True,
        "saveResponses": False,
        "requestMethod": 1,  # POST
        "schedule": {
            "timezone": "UTC",
            "expiresAt": int(expires),
            "hours": [slot.hour],
            "minutes": [slot.minute],
            "mdays": [slot.day],
            "months": [slot.month],
            "wdays": [-1],
        },
        "extendedData": {
            "headers": {
                "Authorization": f"Bearer {GH_TOKEN}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "news-impact-scheduler",
                "Content-Type": "application/json",
            },
            "body": f'{{"ref":"{BRANCH}"}}',
        },
    }
    r = requests.put(f"{CRON_API}/jobs", headers=HEAD, json={"job": job}, timeout=30)
    r.raise_for_status()


def main():
    slots = upcoming_slots()
    if not slots:
        print("No red events in the next 24h.")
        return
    have = existing_titles()
    made = 0
    for s in slots:
        title = f"NI|{s:%Y%m%d%H%M}"
        if title in have:
            continue
        create_job(s)
        made += 1
        time.sleep(1.5)  # stay under cron-job.org API rate limits
    print(f"{len(slots)} slots needed, {made} jobs created.")


if __name__ == "__main__":
    main()
