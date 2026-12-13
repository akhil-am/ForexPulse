"""
One-line phone notifications through ntfy, with the urgency set by what was released.

The app holds the detail; this is the nudge that gets you to it. A short line on the phone, loud
for an FOMC decision at half past midnight, silent for the weekly oil number. Tapping it opens the
app at that alert or brief.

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

PRIORITY = {"loud": 4, "normal": 3, "quiet": 2}      # ntfy's scale: 2 low, 3 default, 4 high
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


def send(title, bias=None, note="", kind="scheduled", alert_id=None, link=None, level=None):
    """
    Push one line to the phone. Returns True if ntfy accepted it.

    `note` is an optional short sentence under the headline. `alert_id` makes the notification open
    the app at that alert; `link` opens any other screen instead ("brief/<id>"). `level` overrides
    the urgency worked out from the title, for a heads-up that should not ring like the release.

    Published as JSON, not with ntfy's header form. Headers only carry Latin-1, so a headline with
    a curly apostrophe or an em dash - most of them - raised an encoding error before the request
    was even made, the except below swallowed it, and the notification simply never went.
    """
    if not TOPIC:
        return False
    level = level or urgency(title, kind)
    message = {
        "topic": TOPIC,
        "title": (title or "ForexPulse")[:120],
        "message": (" · ".join(part for part in (summary(bias), note) if part) or "Tap for the detail")[:400],
        "priority": PRIORITY[level],
        "tags": ["chart_with_upwards_trend" if kind == "scheduled" else "rotating_light"],
    }
    if APP_URL:
        path = link or (f"alert/{requests.utils.quote(alert_id, safe='')}" if alert_id else "")
        message["click"] = f"{APP_URL.rstrip('/')}/#{path}" if path else APP_URL
    try:
        response = requests.post(SERVER, json=message, timeout=TIMEOUT)
        response.raise_for_status()
        log.info("pushed (%s): %s", level, message["title"][:60])
        return True
    except Exception as error:
        log.warning("push failed: %s", str(error)[:120])
        return False


def reachable():
    """Used by the health check: (ok, message)."""
    if not TOPIC:
        return True, "not set up: no phone notifications will be sent"
    try:
        requests.get(f"{SERVER}/{TOPIC}/json?poll=1", timeout=TIMEOUT).raise_for_status()
        return True, f"{SERVER} reachable, topic set"
    except Exception as error:
        return False, str(error)[:120]
