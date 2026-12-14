"""
Phone notifications, with the urgency set by what was released.

The app holds the detail; this is the nudge that gets you to it. A short line on the phone, loud
for an FOMC decision at half past midnight, silent for the weekly oil number. Tapping it opens the
app at that alert or brief.

Two ways to the phone, both optional and both used when both are set up:
  - web push, straight to the ForexPulse app on the home screen (VAPID_PRIVATE_KEY and
    WEB_PUSH_SUBSCRIPTION). No other app needed, and tapping opens ForexPulse itself;
  - ntfy (NTFY_TOPIC), through the ntfy app. Kept as the fallback while web push proves itself.

Neither set up means nothing is sent and nothing is logged as wrong. Never fatal: a push that fails
is logged and the alert goes out regardless.
"""
import json
import os
import re

import requests

import webpush
from botlog import get_logger

log = get_logger("push")

SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = (os.getenv("NTFY_TOPIC") or "").strip()
APP_URL = (os.getenv("APP_URL") or "").strip()       # the GitHub Pages address, for the tap action
VAPID_KEY = (os.getenv("VAPID_PRIVATE_KEY") or "").strip()
SUBSCRIPTIONS = os.getenv("WEB_PUSH_SUBSCRIPTION") or ""
TIMEOUT = 15
KEEP_FOR = 3 * 3600         # an undelivered push older than this is stale news, so it is dropped

# Releases worth waking up for, whatever the hour.
LOUD = re.compile(r"fomc|federal funds|rate statement|press conference|powell|\bcpi\b|consumer price|"
                  r"payroll|\bnfp\b|employment change", re.I)
# Routine weekly numbers: delivered, but they should not make a sound.
QUIET = re.compile(r"crude|oil invent|natural gas|claims|api weekly", re.I)

NTFY_PRIORITY = {"loud": 4, "normal": 3, "quiet": 2}         # ntfy: 2 low, 3 default, 4 high
WEB_URGENCY = {"loud": "high", "normal": "normal", "quiet": "low"}
ARROW = {"up": "▲", "down": "▼", "flat": "▬"}
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "10Y"}


def urgency(title, kind="scheduled"):
    """How loudly this should arrive. Breaking news is always worth a sound."""
    if kind != "scheduled" or LOUD.search(title or ""):
        return "loud"
    return "quiet" if QUIET.search(title or "") else "normal"


def summary(bias):
    """'Gold ▲  Nasdaq ▼' - the whole view in a glance, in the notification itself."""
    parts = [f"{SHORT.get(asset, asset)} {ARROW.get(way, '')}" for asset, way in (bias or {}).items()]
    return "  ".join(parts)


PAYLOAD_BUDGET = 3600      # bytes of JSON; a web push body is capped at 4096 once encrypted


def _carrying(shown, alert):
    """
    The web push message with the alert itself inside, so the app can show it before the data file
    is published. The analysis is shortened if it has to be; if even that does not fit, the message
    goes without it and the app waits for the publish as before. ntfy never carries it.
    """
    if not alert:
        return shown
    alert = dict(alert)
    view = alert.get("view") or ""
    for keep in (len(view), 300, 120, 0):
        alert["view"] = view[:keep]
        message = {**shown, "alert": alert}
        if len(json.dumps(message, ensure_ascii=False).encode()) <= PAYLOAD_BUDGET:
            return message
    return shown


def send(title, bias=None, note="", kind="scheduled", alert_id=None, link=None, level=None, alert=None):
    """
    Push one notification to every channel that is set up. True if any of them took it.

    `note` is an optional short sentence under the headline. `alert_id` makes the notification open
    the app at that alert; `link` opens any other screen instead ("brief/<id>"). `level` overrides
    the urgency worked out from the title, for a heads-up that should not ring like the release.
    `alert` (from bot_memory.card) travels inside the web push, so the app can show it at once.
    """
    if not (TOPIC or (VAPID_KEY and SUBSCRIPTIONS)):
        return False
    level = level or urgency(title, kind)
    path = link or (f"alert/{requests.utils.quote(alert_id, safe='')}" if alert_id else "")
    shown = {
        "title": (title or "ForexPulse")[:120],
        "body": (" · ".join(part for part in (summary(bias), note) if part) or "Tap for the detail")[:400],
        "url": (f"{APP_URL.rstrip('/')}/#{path}" if path else APP_URL) if APP_URL else "",
        # one tag per alert: the late "analysis is in" replaces "numbers are out" instead of stacking
        "tag": path or "forexpulse",
    }
    sent = [_web(_carrying(shown, alert), level), _ntfy(shown, level, kind)]
    if any(sent):
        log.info("pushed (%s): %s", level, shown["title"][:60])
    return any(sent)


def _web(shown, level):
    """Web push to each subscribed device. True if at least one accepted it."""
    if not (VAPID_KEY and SUBSCRIPTIONS):
        return False
    try:
        key, devices = webpush.private_key(VAPID_KEY), webpush.subscriptions(SUBSCRIPTIONS)
    except Exception as error:
        log.warning("web push is set up wrongly: %s", str(error)[:120])
        return False
    delivered = False
    for device in devices:
        try:
            delivered = webpush.deliver(device, shown, key, contact=APP_URL or "mailto:alerts@forexpulse.invalid",
                                        urgency=WEB_URGENCY[level], ttl=KEEP_FOR) or delivered
        except webpush.Gone:
            # the bot cannot fix this itself: the phone has to subscribe again and the secret be updated
            log.warning("web push subscription has expired - open ForexPulse, tap the bell, "
                        "and paste the new subscription into WEB_PUSH_SUBSCRIPTION")
        except Exception as error:
            log.warning("web push failed: %s", str(error)[:120])
    return delivered


def _ntfy(shown, level, kind):
    """
    One message through ntfy. True if it was accepted.

    Published as JSON, not with ntfy's header form. Headers only carry Latin-1, so a headline with
    a curly apostrophe or an em dash - most of them - raised an encoding error before the request
    was made, and the notification simply never went.
    """
    if not TOPIC:
        return False
    message = {"topic": TOPIC, "title": shown["title"], "message": shown["body"],
               "priority": NTFY_PRIORITY[level],
               "tags": ["chart_with_upwards_trend" if kind == "scheduled" else "rotating_light"]}
    if shown["url"]:
        message["click"] = shown["url"]
    try:
        requests.post(SERVER, json=message, timeout=TIMEOUT).raise_for_status()
        return True
    except Exception as error:
        log.warning("ntfy push failed: %s", str(error)[:120])
        return False


def reachable():
    """Used by the health check: (ok, message)."""
    channels = []
    if VAPID_KEY and SUBSCRIPTIONS:
        try:
            webpush.private_key(VAPID_KEY)
            channels.append(f"web push to {len(webpush.subscriptions(SUBSCRIPTIONS))} device(s)")
        except Exception as error:
            return False, f"web push is set up wrongly: {str(error)[:100]}"
    if TOPIC:
        try:
            requests.get(f"{SERVER}/{TOPIC}/json?poll=1", timeout=TIMEOUT).raise_for_status()
            channels.append("ntfy")
        except Exception as error:
            return False, f"ntfy: {str(error)[:100]}"
    return True, (" and ".join(channels) if channels else "not set up: no phone notifications will be sent")


if __name__ == "__main__":
    # The "Test Phone Notification" workflow runs this: one push down every channel that is set up,
    # and a red run if none of them took it, so a broken setup shows up before a real release does.
    import sys
    ok, state = reachable()
    log.info("channels: %s", state)
    sent = ok and send("ForexPulse is connected", note="Alerts will arrive here. Tap to open the app.",
                       link="today", level="normal")
    sys.exit(0 if sent else 1)
