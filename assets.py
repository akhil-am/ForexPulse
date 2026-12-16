"""
Which markets the bot follows.

Gold, Oil and the Dollar (with the 10-year yield as context) are always followed. Nasdaq is behind a
switch: the repo variable TRACK_NASDAQ. Unset or anything but "on" leaves it out everywhere - the
analyses, the calls and their grading, Market Bias, breaking-news triage, recaps, data feeds and the app.
Records already saved are never changed: switching it back on shows past Nasdaq calls again.
"""
import os
import re

NASDAQ = os.environ.get("TRACK_NASDAQ", "").strip().lower() in ("on", "1", "true", "yes")


def on(asset):
    """True when the bot follows this asset (only Nasdaq can be switched off)."""
    return NASDAQ or asset not in ("Nasdaq", "NASDAQ", "nasdaq", "NQ=F")


def keep(items):
    """The items (asset names, keys or symbols) the bot follows, in their order."""
    return [item for item in items if on(item)]


def listing(names=("Gold", "Nasdaq", "Oil", "the Dollar")):
    """'Gold, Oil and the Dollar' - the followed markets for prompt and help text."""
    names = keep(list(names))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


_NASDAQ_LINE = re.compile(r"^\s*\**NASDAQ\**\s*:.*(?:\n|$)", re.I | re.M)


def strip(data):
    """
    `data` as it reads without the markets no longer followed: their keys anywhere inside it, and the
    NASDAQ line of a stored answer ("view", "text"). For reading only - the history files keep every
    past call, so switching Nasdaq back on brings them back. Unchanged while Nasdaq is followed.
    """
    if NASDAQ:
        return data
    if isinstance(data, dict):
        return {k: (_NASDAQ_LINE.sub("", v) if k in ("view", "text") and isinstance(v, str) else strip(v))
                for k, v in data.items() if on(k)}
    if isinstance(data, list):
        return [strip(item) for item in data]
    return data
