"""
One-line phone notifications through ntfy, with the urgency set by what was released.

Telegram carries the full alert and the web app holds the detail. This is only the nudge: a short
line that reaches the phone, loud for an FOMC decision at half past midnight, silent for the weekly
oil number. Tapping it opens the app at that alert.

Set NTFY_TOPIC to switch it on. Without it nothing is sent and nothing is logged as wrong, so the
bot behaves exactly as before. Anyone who knows the topic can read the notifications, so the topic
should be long and random rather than guessable.

Never fatal: a push that fails is logged and the alert goes out regardless.
"""
import os
import re

import requests

from botlog import get_logger

log = get_logger("push")

SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = (os.getenv("NTFY_TOPIC") or "").strip()
APP_URL = (os.getenv("APP_URL") or "").strip()       # the GitHub Pages address, for the tap action
TIMEOUT = 15

# Releases worth waking up for, whatever the hour.
LOUD = re.compile(r"fomc|federal funds|rate statement|press conference|powell|\bcpi\b|consumer price|"
                  r"payroll|\bnfp\b|employment change", re.I)
# Routine weekly numbers: delivered, but they should not make a sound.
QUIET = re.compile(r"crude|oil invent|natural gas|claims|api weekly", re.I)

PRIORITY = {"loud": "high", "normal": "default", "quiet": "low"}
ARROW = {"up": "▲", "down": "▼", "flat": "▬"}
SHORT = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar", "US10Y": "10Y"}


def urgency(title, kind="scheduled"):
    """How loudly this should arrive. Breaking news is always worth a sound."""
    if kind != "scheduled" or LOUD.search(title or ""):
        return "loud"
    return "quiet" if QUIET.search(title or "") else "normal"


def summary(bias):
    """'Gold up, Nasdaq down' - the whole view in a glance, in the notification itself."""
    parts = [f"{SHORT.get(asset, asset)} {ARROW.get(way, '')}" for asset, way in (bias or {}).items()]
    return "  ".join(parts)


def send(title, bias=None, note="", kind="scheduled", alert_id=None):
    """
    Push one line to the phone. Returns True if ntfy accepted it.

    `note` is an optional short sentence under the headline; `alert_id` makes the notification open
    the app at that alert instead of the Today screen.
    """
    if not TOPIC:
        return False
    level = urgency(title, kind)
    body = " · ".join(part for part in (summary(bias), note) if part) or "Tap for the detail"
    headers = {
        "Title": (title or "ForexPulse")[:120],
        "Priority": PRIORITY[level],
        "Tags": "chart_with_upwards_trend" if kind == "scheduled" else "rotating_light",
    }
    if APP_URL:
        link = f"{APP_URL.rstrip('/')}/#alert/{requests.utils.quote(alert_id, safe='')}" if alert_id else APP_URL
        headers["Click"] = link
    try:
        response = requests.post(f"{SERVER}/{TOPIC}", data=body[:400].encode("utf-8"),
                                 headers=headers, timeout=TIMEOUT)
        response.raise_for_status()
        log.info("pushed (%s): %s", level, title[:60])
        return True
    except Exception as error:
        log.warning("push failed: %s", str(error)[:120])
        return False


def reachable():
    """Used by the health check: (ok, message)."""
    if not TOPIC:
        return True, "not set up (optional); Telegram is carrying the alerts"
    try:
        requests.get(f"{SERVER}/{TOPIC}/json?poll=1", timeout=TIMEOUT).raise_for_status()
        return True, f"{SERVER} reachable, topic set"
    except Exception as error:
        return False, str(error)[:120]
