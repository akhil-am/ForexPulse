"""
Health check: verifies, in one run, everything an alert depends on, and reports it in the log and on Telegram.

  secrets     - are the required secrets set (names only, never values)
  Telegram    - does the bot token work and can the bot reach your chat
  GitHub token- can the token that cron-job.org uses really start workflows
  Gemini      - does a tiny request succeed (and with which model)
  BLS         - can the official statistics API (source of jobs and inflation actuals) be reached
  Fed         - can federalreserve.gov be read, for the FOMC statement comparison
  timers      - do the cron-job.org timers for the next 24 hours exist
  monitor     - is the news monitor really being triggered every 10 minutes
  runs        - recent runs of the alert workflows and whether they failed
  data        - status of the data providers from the last Data Sources Check

A manual run always sends the report. The daily scheduled run sends it only when something is wrong.
Exit code: 1 if any check failed (the workflow then shows red), otherwise 0.
"""
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import actuals
import fed_statement
import gemini_client
import push
import schedule_jobs
from botlog import get_logger, mask_secrets

log = get_logger("health")

IST = ZoneInfo("Asia/Kolkata")
OK, WARN, FAIL = "ok", "warn", "fail"
ICONS = {OK: "✅", WARN: "⚠️", FAIL: "❌"}

# Telegram is the backup channel, switched by the repo variable TELEGRAM; its secrets are needed only when it is on.
TELEGRAM_ON = (os.environ.get("TELEGRAM") or "").strip().lower() in ("on", "1", "true", "yes")
REQUIRED_SECRETS = ("GEMINI_API_KEY", "CRONJOB_API_KEY", "GH_DISPATCH_TOKEN", "FRED_API_KEY",
                    "VAPID_PRIVATE_KEY", "WEB_PUSH_SUBSCRIPTION") + (
                    ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if TELEGRAM_ON else ())
OPTIONAL_SECRETS = ("EIA_API_KEY", "FINNHUB_API_KEY", "TWELVEDATA_API_KEY", "FMP_API_KEY", "TELEGRAM_CHAT_IDS")
MONITOR_MAX_SILENCE = timedelta(minutes=35)     # the monitor should start every 10 minutes
RELEASE_LOOKAHEAD = 3                           # how many upcoming release times to show
STATUS_FILE = Path("source_status.json")
GITHUB_API = "https://api.github.com"
TELEGRAM_API = "https://api.telegram.org"


@dataclass
class Check:
    name: str
    status: str
    detail: str


# ---------------------------------------------------------------- the checks
def check_secrets():
    missing = [name for name in REQUIRED_SECRETS if not os.environ.get(name, "").strip()]
    if missing:
        return Check("Secrets", FAIL, "missing or empty: " + ", ".join(missing))
    unset_optional = [name for name in OPTIONAL_SECRETS if not os.environ.get(name, "").strip()]
    note = ("; optional, not set: " + ", ".join(unset_optional)) if unset_optional else ""
    return Check("Secrets", OK, "all required secrets are set" + note)


def telegram_api(path, **params):
    """A Telegram call, retried on a dropped connection: a reset should not fail the whole health check."""
    for attempt in range(1, 4):
        try:
            return requests.get(f"{TELEGRAM_API}/{path}", params=params or None, timeout=20).json()
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(2 * attempt)


def check_telegram():
    if not TELEGRAM_ON:
        return Check("Telegram", OK, "switched off (backup). Set the repo variable TELEGRAM to on to use it")
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    bot = telegram_api(f"bot{token}/getMe")
    if not bot.get("ok"):
        return Check("Telegram", FAIL, f"the bot token was rejected ({bot.get('description', 'no reason given')}). Check TELEGRAM_BOT_TOKEN")
    username = bot["result"].get("username", "?")
    chat_info = telegram_api(f"bot{token}/getChat", chat_id=chat)
    if not chat_info.get("ok"):
        return Check("Telegram", FAIL, f"bot @{username} works, but chat {chat} was rejected ({chat_info.get('description', 'no reason given')}). "
                                      "Open the bot in Telegram and press Start, or fix TELEGRAM_CHAT_ID")
    return Check("Telegram", OK, f"bot @{username} can reach your chat")


def check_github_token():
    """The token cron-job.org uses to start workflows. A manual run really starts one (harmless) workflow to prove it."""
    token = os.environ.get("GH_DISPATCH_TOKEN", "").strip()
    if not token:
        return Check("GitHub token", FAIL, "not set, so cron-job.org cannot start any workflow. Add the secret GH_DISPATCH_TOKEN")
    repo = os.environ["GITHUB_REPOSITORY"]
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = f"{GITHUB_API}/repos/{repo}/actions/workflows/news-impact.yml"
    manual = os.environ.get("HEALTH_ALWAYS_SEND") == "1"
    if manual:
        response = requests.post(f"{url}/dispatches", json={"ref": os.environ.get("GITHUB_REF_NAME", "main")}, headers=headers, timeout=30)
        accepted = response.status_code == 204
    else:
        response = requests.get(url, headers=headers, timeout=30)
        accepted = response.status_code == 200
    if accepted:
        return Check("GitHub token", OK, "it can start workflows" + (" (a harmless News Impact Analysis run was started)" if manual else ""))
    reasons = {
        401: "the token was rejected (wrong, expired or mistyped)",
        403: "the token may read but not start workflows: it needs 'Actions: Read and write' on this repository",
        404: "the token cannot see this repository or workflow: give it access to the repository",
        422: "GitHub refused the request: check the branch name and that the workflow has a manual trigger",
    }
    return Check("GitHub token", FAIL, f"HTTP {response.status_code}: " + reasons.get(response.status_code, "unexpected answer from GitHub"))


def check_gemini():
    answer = gemini_client.generate("Reply with the single word OK.", role="score", grounded=False, timeout=60)
    if not answer:
        return Check("Gemini", WARN, "the request worked but returned an empty answer")
    return Check("Gemini", OK, f"answered using model {gemini_client.choose('score')}")


def check_official_actuals():
    """Can the BLS public API be reached from here? It supplies the actuals for the jobs and inflation releases."""
    now = datetime.now(timezone.utc)
    data = actuals.fetch_series(["CES0000000001"], now.year).get("CES0000000001")
    if not data:
        return Check("Official actuals (BLS)", WARN, "BLS did not answer. Actuals will come from the calendar feed or the web search instead")
    year, month = max(data)
    return Check("Official actuals (BLS)", OK, f"reachable; latest jobs data is for {datetime(year, month, 1):%B %Y}")


def check_push():
    """
    Are phone notifications set up, and can the bot reach them? Optional: alerts reach the app
    without them. This only sees the channels whose secrets this workflow passes in; the "Test Phone
    Notification" workflow is the end-to-end proof, because it actually delivers one.
    """
    reachable, message = push.reachable()
    if not reachable:
        return Check("Phone notifications", WARN, f"{message}. Alerts still reach the app")
    return Check("Phone notifications", OK, message)


def check_fed_statement():
    """Can the Fed site be read? It supplies the FOMC statement, which is compared word by word with the previous one."""
    reachable, message = fed_statement.feed_reachable()
    if not reachable:
        return Check("Fed statement", WARN, f"federalreserve.gov could not be read ({message}). "
                                            "FOMC alerts will still go out, but without the statement comparison")
    return Check("Fed statement", OK, message)


def _upcoming_releases(settings, now):
    """Next few release times (IST) with the number of wanted events at each."""
    times, seen = {}, set()
    for event in schedule_jobs._fetch_events():
        key = (event.get("title"), event.get("country"), event.get("date"))
        if key in seen or not schedule_jobs._wanted(event, settings):
            continue                                    # overlapping week feeds can list an event twice
        seen.add(key)
        try:
            release = datetime.fromisoformat(event["date"]).astimezone(timezone.utc)
        except (KeyError, ValueError):
            continue
        if release > now:
            times[release] = times.get(release, 0) + 1
    upcoming = sorted(times)[:RELEASE_LOOKAHEAD]
    if not upcoming:
        return "no upcoming releases found in the calendar"
    return "next releases: " + "; ".join(f"{t.astimezone(IST):%a %d %b %I:%M %p} IST ({times[t]} event{'s' if times[t] > 1 else ''})" for t in upcoming)


def check_timers():
    settings = schedule_jobs.Settings.from_env()
    now = datetime.now(timezone.utc)
    needed = schedule_jobs.upcoming_slots(settings, now)
    existing = schedule_jobs.existing_titles(settings)
    missing = [slot for slot in needed if schedule_jobs.title_for(slot, settings) not in existing]
    releases = _upcoming_releases(settings, now)
    # the recurring job that starts the breaking-news monitor every 10 minutes
    monitor = ("monitor job in place" if schedule_jobs.monitor_title(settings) in existing
               else "the monitor's 10-minute job is MISSING - run 'Schedule News Jobs' to create it")
    if missing or schedule_jobs.monitor_title(settings) not in existing:
        return Check("Timers", WARN, f"{len(missing)} of {len(needed)} release timers for the next 24 h are missing; {monitor}. "
                                     f"Run 'Schedule News Jobs'. {releases}")
    return Check("Timers", OK, f"{len(needed)} timers needed in the next 24 h and all exist; {monitor}; {releases}")


def _workflow_runs(workflow, limit):
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    response = requests.get(f"{GITHUB_API}/repos/{repo}/actions/workflows/{workflow}/runs", params={"per_page": limit},
                            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}, timeout=30)
    response.raise_for_status()
    return response.json().get("workflow_runs", [])


def _started(run):
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


def check_monitor():
    runs = _workflow_runs("news-monitor.yml", 5)
    if not runs:
        return Check("News monitor", FAIL, "it has never run. Create the cron-job.org job that triggers news-monitor.yml every 10 minutes")
    age = datetime.now(timezone.utc) - _started(runs[0])
    minutes = int(age.total_seconds() // 60)
    if age > MONITOR_MAX_SILENCE:
        return Check("News monitor", WARN, f"the last run was {minutes} min ago, so the cron-job.org job that should start it every 10 minutes is not firing. "
                                           "Run 'Schedule News Jobs': it creates or re-enables that job (named MON|...). If the job exists, its History "
                                           "tab in cron-job.org shows the HTTP status GitHub returned")
    return Check("News monitor", OK, f"last run {minutes} min ago (triggered by {runs[0].get('event', '?')})")


def check_alert_runs():
    runs = _workflow_runs("news-impact.yml", 10)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    recent = [run for run in runs if _started(run) >= cutoff]
    failed = [run for run in recent if run.get("conclusion") == "failure"]
    if failed:
        times = ", ".join(f"{_started(run).astimezone(IST):%I:%M %p}" for run in failed[:3])
        return Check("Release runs", WARN, f"{len(failed)} of {len(recent)} runs in the last 24 h failed (IST {times}). Open them in the Actions tab")
    if not recent:
        return Check("Release runs", OK, "no runs in the last 24 h (normal when there were no releases)")
    last = max(recent, key=_started)
    return Check("Release runs", OK, f"{len(recent)} runs in the last 24 h, none failed; latest {_started(last).astimezone(IST):%a %I:%M %p} IST")


def check_data_sources():
    if not STATUS_FILE.exists():
        return Check("Data sources", WARN, "no status yet. Run 'Data Sources Check'")
    import json
    providers = json.loads(STATUS_FILE.read_text()).get("providers", [])
    working = [p for p in providers if p["status"] in ("CONNECTED", "DELAYED")]
    no_key = [p["name"] for p in providers if p["status"] == "API KEY REQUIRED"]      # optional sources you chose not to configure
    broken = [f"{p['name']} {p['status']}" for p in providers if p["status"] in ("FAILED", "UNAVAILABLE")]
    note = ("; optional, no key set: " + ", ".join(no_key)) if no_key else ""
    if broken:
        return Check("Data sources", WARN, f"{len(working)} working; not working: " + "; ".join(broken) + note)
    return Check("Data sources", OK, f"{len(working)} providers working" + note)


def check_market_feed():
    """The technical view's candles: live from the bridge, or delayed Yahoo candles for hours without anyone noticing."""
    feed = json.loads(Path("chart_watch.json").read_text()).get("feed") or {}
    if feed.get("configured") != "bridge":
        return Check("Technical view feed", OK, "Yahoo, about 10 min delayed (the live bridge is not switched on)"
                     if feed else "not recorded yet")
    if feed["mode"] == "live":
        return Check("Technical view feed", OK, "live futures from the bridge")
    said = f"{feed['mode']} since {datetime.fromisoformat(feed['since']).astimezone(IST):%a %I:%M %p} IST: {feed.get('why')}"
    last = feed.get("last_live") or feed["since"]
    long = datetime.fromisoformat(feed["checked"]) - datetime.fromisoformat(last) > timedelta(hours=3)
    return Check("Technical view feed", WARN if long else OK, said)


def check_contracts():
    """
    Can the bot read the individual futures contracts it uses to recognise a contract switch?

    Gold, Nasdaq and oil are measured through Yahoo's front month, which jumps when it moves to the
    next contract. The bot reads that switch from the two contracts' own prices; this checks, ahead
    of each roll window, that Yahoo returns prices for every contract it will need.
    """
    import rolls
    today = datetime.now(timezone.utc).date()
    results = rolls.probe(today)
    if not results:
        return Check("Futures contracts", WARN, "no roll window found ahead - check rolls.py")
    missing = [code for code, ok in results.items() if not ok]
    windows = "; ".join(f"{symbol} {old}->{new} from {start:%d %b}" for symbol, (old, new, (start, _))
                        in rolls.next_contracts(today).items())
    if missing:
        return Check("Futures contracts", WARN, f"no prices for {', '.join(missing)}: switches on those would be "
                                                 f"estimated from the price gap instead. Next rolls: {windows}")
    return Check("Futures contracts", OK, f"all {len(results)} contracts readable. Next rolls: {windows}")


def check_rates():
    """
    Can the trial rates recording read its symbols? Fed funds futures for the next six months, the
    2-year note future, Brent and WTI. Recorded for the January review, not yet used in the analysis.
    """
    import rates
    results = rates.probe(datetime.now(timezone.utc))
    missing = [code for code, ok in results.items() if not ok]
    path = [code for code in results if code.endswith(".CBT")]
    if len(missing) == len(results):
        return Check("Rates recording (trial)", WARN, "Yahoo returned no prices for any rates symbol")
    if missing:
        note = (" - the Fed path falls back to the front month (ZQ=F)" if set(path) <= set(missing) else "")
        return Check("Rates recording (trial)", WARN, f"no prices for {', '.join(missing)}{note}")
    return Check("Rates recording (trial)", OK, f"all {len(results)} symbols readable")


CHECKS = (check_secrets, check_telegram, check_push, check_github_token, check_gemini, check_official_actuals,
          check_fed_statement, check_timers, check_monitor, check_alert_runs, check_data_sources, check_market_feed, check_contracts,
          check_rates)


def run_checks():
    results = []
    for check in CHECKS:
        try:
            results.append(check())
        except Exception as error:   # a broken check is itself a finding, never a crash
            label = check.__name__.removeprefix("check_").replace("_", " ").capitalize()
            results.append(Check(label, FAIL, mask_secrets(str(error))[:200]))
    return results


# ---------------------------------------------------------------- report
def build_report(results, now):
    problems = sum(1 for r in results if r.status != OK)
    if not problems:
        verdict = "Everything an alert needs is working."
    else:
        verdict = f"{problems} item{'s' if problems > 1 else ''} {'need' if problems > 1 else 'needs'} attention."
    lines = [f"🩺 HEALTH CHECK · {now.astimezone(IST):%a %d %b, %I:%M %p} IST", verdict, ""]
    lines += [f"{ICONS[r.status]} {r.name}: {r.detail}" for r in results]
    return mask_secrets("\n".join(lines))


def send_report(results, report):
    """The report reaches the phone through the app's push; Telegram, when switched on, gets the full text too."""
    problems = [r for r in results if r.status != OK]
    title = (f"Health check: {len(problems)} item{'s' if len(problems) != 1 else ''} "
             f"{'need' if len(problems) != 1 else 'needs'} attention") if problems else "Health check: all working"
    note = "; ".join(f"{r.name}: {r.detail}" for r in problems)[:380] or "Everything an alert needs is working"
    try:
        push.send(title, note=mask_secrets(note), link="today", level="normal")
    except Exception as error:
        log.warning("could not push the report: %s", mask_secrets(error)[:120])
    if TELEGRAM_ON:
        send_telegram(report)


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chats = [os.environ.get("TELEGRAM_CHAT_ID", "")] + os.environ.get("TELEGRAM_CHAT_IDS", "").split(",")
    for chat in dict.fromkeys(c.strip() for c in chats if c.strip()):
        try:
            requests.post(f"{TELEGRAM_API}/bot{token}/sendMessage", json={"chat_id": chat, "text": text[:3900]}, timeout=30).raise_for_status()
        except requests.RequestException as error:
            log.warning("could not send the report to chat %s: %s", chat, mask_secrets(error)[:120])


def main():
    results = run_checks()
    report = build_report(results, datetime.now(timezone.utc))
    for result in results:
        level = {OK: log.info, WARN: log.warning, FAIL: log.error}[result.status]
        level("%s: %s", result.name, result.detail)
    if any(r.status != OK for r in results) or os.environ.get("HEALTH_ALWAYS_SEND") == "1":
        send_report(results, report)
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
