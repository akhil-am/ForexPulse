"""
Creates the one-off cron-job.org timers that trigger news-impact.yml at the exact moments each upcoming release needs:
10 minutes before it, then 2, 7 and 15 minutes after it (the later ones catch slow actuals).

It also keeps the one recurring job that starts the breaking-news monitor every 10 minutes, and clears away
release timers that are long past. The monitor job used to be made by hand; when it went missing nothing noticed,
and GitHub's own 20-minute fallback schedule (best effort, not guaranteed) then stopped as well.

cron-job.org limits job creation to 1 request per second and 5 per minute, and the free plan to 100 API requests per day.
Creation is therefore paced, a 429 answer is waited out, and the script is safe to rerun: timers that already exist are
skipped, so a rerun (or the next scheduled run) simply continues where the previous one stopped.

Exit code: 0 when every needed timer exists, 1 when some could not be created (the workflow then sends a warning).
"""
import hashlib
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from botlog import get_logger

log = get_logger("schedule")

FEEDS = (
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
)
CRON_API = "https://api.cron-job.org"

OFFSETS_MIN = (-10, 2, 7, 15)    # minutes around each release time
MONITOR_WORKFLOW = "news-monitor.yml"
MONITOR_EVERY_MIN = 10           # how often cron-job.org starts the monitor
OLD_TIMER_AGE = timedelta(days=1)   # release timers this far past their time are deleted
CLEANUP_PER_RUN = 10             # deletions per run, so the 100-requests-a-day limit is never at risk
HORIZON = timedelta(hours=24)    # how far ahead timers are created

CREATE_GAP_SECONDS = 13          # 5 creations per minute are allowed: one every 12 s, plus a margin
RATE_LIMIT_WAIT_SECONDS = 65     # a 429 means the per-minute window is full; it resets within a minute
RATE_LIMIT_RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 120


class QuotaExceeded(RuntimeError):
    """cron-job.org keeps answering 429: the per-minute or the daily limit is used up."""


class ConfigError(RuntimeError):
    """A required secret is missing or empty."""


def _required(name):
    """GitHub passes an empty string for a secret that does not exist, so an empty value counts as missing."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set (or is empty). Add it under Settings > Secrets and variables > Actions. "
                          "Timers created without it would fire but could never start a workflow.")
    return value


@dataclass(frozen=True)
class Settings:
    cron_key: str
    github_token: str
    repo: str
    branch: str
    workflow: str
    currencies: frozenset
    extra_keywords: tuple

    @classmethod
    def from_env(cls):
        env = os.environ
        return cls(
            cron_key=_required("CRONJOB_API_KEY"),
            github_token=_required("GH_DISPATCH_TOKEN"),
            repo=env.get("GH_REPO", "akhil-am/ForexPulse"),
            branch=env.get("GH_BRANCH", "main"),
            workflow=env.get("NEWS_WORKFLOW", "news-impact.yml"),
            currencies=frozenset(c.strip().upper() for c in env.get("CURRENCIES", "USD").split(",") if c.strip()),
            extra_keywords=tuple(k.strip().lower() for k in env.get("EXTRA_KEYWORDS", "").split(",") if k.strip()),
        )


# ---------------------------------------------------------------- which timers are needed
def _wanted(event, settings):
    """Red events of the configured currencies, plus events whose title matches an extra keyword."""
    if event.get("country", "").upper() not in settings.currencies:
        return False
    title = event.get("title", "").lower()
    return event.get("impact") == "High" or any(keyword in title for keyword in settings.extra_keywords)


def _fetch_events():
    events, reachable = [], 0
    for url in FEEDS:
        try:
            response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            if response.status_code == 404 and url == FEEDS[-1]:
                log.info("next week's calendar is not published yet (normal); using this week's")
                continue
            response.raise_for_status()
            events += response.json()
            reachable += 1
        except (requests.RequestException, ValueError) as error:
            log.warning("calendar feed unavailable (%s): %s", url.rsplit("/", 1)[-1], error)
    if not reachable:
        raise RuntimeError("no calendar feed could be loaded")
    return events


def upcoming_slots(settings, now):
    """Sorted UTC times at which a timer must fire, for every wanted release inside the horizon."""
    slots = set()
    for event in _fetch_events():
        if not _wanted(event, settings):
            continue
        try:
            release = datetime.fromisoformat(event["date"]).astimezone(timezone.utc)
        except (KeyError, ValueError):
            continue
        for offset in OFFSETS_MIN:
            slot = release + timedelta(minutes=offset)
            if now + timedelta(minutes=1) <= slot <= now + HORIZON:
                slots.add(slot.replace(second=0, microsecond=0))
    return sorted(slots)


def token_tag(settings):
    """Short fingerprint of the GitHub token. It is part of every timer's title, so timers made with an old, empty or wrong
    token are never mistaken for valid ones: after the token changes, fresh timers are created automatically."""
    return hashlib.sha256(settings.github_token.encode()).hexdigest()[:6]


def title_for(slot, settings):
    return f"NI|{slot:%Y%m%d%H%M}|{token_tag(settings)}"


# ---------------------------------------------------------------- cron-job.org API
def _retry_after(response):
    """Seconds suggested by the Retry-After header, if present and sensible."""
    try:
        return min(int(response.headers.get("Retry-After", "")), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return None


def _call(settings, method, path, **kwargs):
    """One API call. A 429 is waited out (up to RATE_LIMIT_RETRIES times) before QuotaExceeded is raised."""
    headers = {"Authorization": f"Bearer {settings.cron_key}", "Content-Type": "application/json"}
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        response = requests.request(method, CRON_API + path, headers=headers, timeout=30, **kwargs)
        if response.status_code != 429:
            response.raise_for_status()
            return response.json()
        if attempt < RATE_LIMIT_RETRIES:
            wait = _retry_after(response) or RATE_LIMIT_WAIT_SECONDS
            log.warning("cron-job.org rate limit reached; waiting %ds (retry %d of %d)", wait, attempt + 1, RATE_LIMIT_RETRIES)
            time.sleep(wait)
    raise QuotaExceeded("cron-job.org still answers 429 (limits: 5 creations per minute, 100 API requests per day)")


def existing_jobs(settings):
    """Every job in the cron-job.org account: [{jobId, title, ...}]."""
    return _call(settings, "GET", "/jobs").get("jobs", [])


def existing_titles(settings):
    return {job.get("title", "") for job in existing_jobs(settings)}


def _headers(settings, agent):
    return {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": agent,
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------- the monitor's recurring job
def monitor_title(settings):
    """'MON|' plus the token fingerprint: a token change makes the old job recognisably stale."""
    return f"MON|{token_tag(settings)}"


def monitor_payload(settings):
    return {
        "title": monitor_title(settings),
        "url": f"https://api.github.com/repos/{settings.repo}/actions/workflows/{MONITOR_WORKFLOW}/dispatches",
        "enabled": True,
        "saveResponses": False,
        "requestMethod": 1,  # POST
        "schedule": {
            "timezone": "UTC",
            "expiresAt": 0,                                   # never
            "hours": [-1],
            "minutes": list(range(0, 60, MONITOR_EVERY_MIN)),
            "mdays": [-1],
            "months": [-1],
            "wdays": [-1],
        },
        "extendedData": {"headers": _headers(settings, "news-monitor-scheduler"), "body": f'{{"ref":"{settings.branch}"}}'},
    }


def ensure_monitor_job(settings, jobs):
    """
    Make sure exactly one current monitor job exists. Returns True if it is in place afterwards.

    A job carrying an older token's fingerprint is removed once the new one exists, so a token change
    never leaves the monitor without a trigger, nor with two.
    """
    current = [job for job in jobs if job.get("title") == monitor_title(settings)]
    stale = [job for job in jobs if str(job.get("title", "")).startswith("MON|") and job not in current]
    if current and all(job.get("enabled", True) for job in current):
        log.info("Monitor job %s is in place (every %d minutes).", monitor_title(settings), MONITOR_EVERY_MIN)
        ok = True
    else:
        try:
            if current:                                       # it exists but was switched off: switch it back on
                _call(settings, "PATCH", f"/jobs/{current[0]['jobId']}", json={"job": {"enabled": True}})
                log.info("Monitor job %s was disabled; enabled it again.", monitor_title(settings))
            else:
                _call(settings, "PUT", "/jobs", json={"job": monitor_payload(settings)})
                log.info("Created monitor job %s: starts %s every %d minutes.", monitor_title(settings),
                         MONITOR_WORKFLOW, MONITOR_EVERY_MIN)
            ok = True
        except (QuotaExceeded, requests.RequestException) as error:
            log.error("Could not set up the monitor job: %s", error)
            return False
    for job in stale:
        try:
            _call(settings, "DELETE", f"/jobs/{job['jobId']}")
            log.info("Removed the old monitor job %s (made with a previous token).", job.get("title"))
        except (QuotaExceeded, requests.RequestException) as error:
            log.warning("Could not remove the old monitor job %s: %s", job.get("title"), error)
    return ok


# ---------------------------------------------------------------- tidying up
def _timer_time(title):
    """The UTC time a release timer was for, from its title ('NI|202612101330|abc123'), or None."""
    parts = str(title).split("|")
    if len(parts) < 2 or parts[0] != "NI":
        return None
    try:
        return datetime.strptime(parts[1], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def remove_old_timers(settings, jobs, now):
    """Delete release timers that are more than a day past their time, a few per run. Returns how many went."""
    old = sorted((job for job in jobs if (_timer_time(job.get("title")) or now) < now - OLD_TIMER_AGE),
                 key=lambda job: _timer_time(job.get("title")))
    removed = 0
    for job in old[:CLEANUP_PER_RUN]:
        try:
            _call(settings, "DELETE", f"/jobs/{job['jobId']}")
            removed += 1
        except (QuotaExceeded, requests.RequestException) as error:
            log.warning("Could not delete the old timer %s: %s", job.get("title"), error)
            break
    if old:
        log.info("Removed %d of %d release timers more than a day past their time.", removed, len(old))
    return removed


def _job_payload(settings, slot):
    return {
        "title": title_for(slot, settings),
        "url": f"https://api.github.com/repos/{settings.repo}/actions/workflows/{settings.workflow}/dispatches",
        "enabled": True,
        "saveResponses": False,
        "requestMethod": 1,  # POST
        "schedule": {
            "timezone": "UTC",
            "expiresAt": int((slot + timedelta(minutes=30)).strftime("%Y%m%d%H%M%S")),   # the timer removes itself
            "hours": [slot.hour],
            "minutes": [slot.minute],
            "mdays": [slot.day],
            "months": [slot.month],
            "wdays": [-1],
        },
        "extendedData": {"headers": _headers(settings, "news-impact-scheduler"), "body": f'{{"ref":"{settings.branch}"}}'},
    }


def create_job(settings, slot):
    _call(settings, "PUT", "/jobs", json={"job": _job_payload(settings, slot)})


# ---------------------------------------------------------------- main
def main():
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        log.error("%s", error)
        return 1
    now = datetime.now(timezone.utc)
    jobs = existing_jobs(settings)
    monitor_ok = ensure_monitor_job(settings, jobs)

    slots = upcoming_slots(settings, now)
    if not slots:
        log.info("No timers needed: no matching events in the next %d hours.", HORIZON.total_seconds() // 3600)
        remove_old_timers(settings, jobs, now)
        return 0 if monitor_ok else 1

    existing = {job.get("title", "") for job in jobs}
    todo = [slot for slot in slots if title_for(slot, settings) not in existing]
    log.info("%d timers needed, %d already exist, %d to create.", len(slots), len(slots) - len(todo), len(todo))

    created = 0
    for index, slot in enumerate(todo):
        if index:
            time.sleep(CREATE_GAP_SECONDS)
        try:
            create_job(settings, slot)
        except QuotaExceeded as error:
            log.error("%s. Stopping; the next scheduled run continues with the rest.", error)
            break
        except requests.RequestException as error:
            log.error("Could not create %s: %s", title_for(slot, settings), error)
            continue
        created += 1
        log.info("Created %s (%d of %d).", title_for(slot, settings), created, len(todo))

    remaining = len(todo) - created
    if remaining:
        log.warning("%d timers still missing; they will be created on the next run.", remaining)
        return 1
    log.info("All needed timers exist.")
    remove_old_timers(settings, jobs, now)
    return 0 if monitor_ok else 1


if __name__ == "__main__":
    sys.exit(main())
