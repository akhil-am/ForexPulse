"""
FOMC statement diff: what the Fed actually changed in its words.

The Committee reuses the same sentences meeting after meeting and edits only what has changed, so the
edits are the clearest read on a hawkish or dovish shift - often clearer than the rate decision itself,
which is usually priced in. This module fetches the newest statement, compares it with the previous one
and returns the changed sentences twice over: a plain block for the AI prompt and a short block for Telegram.

Source   : federalreserve.gov press releases (public domain, a US government work, so the text may be stored)
State    : fed_statements.json - the last few statements, so the next meeting has something to compare with
Failures : never fatal. If the Fed site cannot be reached the alert simply goes out without this section.
"""
import difflib
import json
import re
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from xml.etree import ElementTree

import requests

from botlog import get_logger

log = get_logger("fedstmt")

FEED = "https://www.federalreserve.gov/feeds/press_monetary.xml"
YEAR_INDEX = "https://www.federalreserve.gov/newsevents/pressreleases/{year}-press-fomc.htm"
SITE = "https://www.federalreserve.gov"
STORE = Path("fed_statements.json")
KEEP = 6                       # statements kept in the repo (about a year and a half of meetings)
TIMEOUT = 15
HEADERS = {"User-Agent": "ForexPulse-news-bot (GitHub Actions)"}
MAX_CHANGES = 8                # changed sentences shown; the rest are counted
TELEGRAM_LIMIT = 260           # characters per changed sentence in the Telegram block

# a statement lives at /newsevents/pressreleases/monetary<YYYYMMDD>a.htm; the "b" page is the projections
_STATEMENT_URL = re.compile(r"/newsevents/pressreleases/monetary(\d{8})a\.htm")
_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_BOILERPLATE = re.compile(r"(?i)^(last update|for media inquiries|share|implementation note|stay connected|"
                          r"board of governors|please enable javascript|about the fed)")
_SENTENCE_SPLIT = re.compile(r"(?<=[.;])\s+(?=[A-Z(])")


# ---------------------------------------------------------------- fetching
def _get(url):
    response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return response.text


def _url_date(url):
    """The release date is in the file name, which is more reliable than the feed's own date field."""
    found = _STATEMENT_URL.search(url or "")
    return datetime.strptime(found.group(1), "%Y%m%d").date() if found else None


def _newest_from_feed():
    """Newest statement link in the monetary policy feed, or None if the feed cannot be read."""
    # the Fed serves this file with a byte-order mark, which the XML parser rejects as a stray token
    items = ElementTree.fromstring(_get(FEED).lstrip("﻿ \t\r\n")).iter("item")
    links = [(item.findtext("link") or "").strip() for item in items]
    dated = [(_url_date(link), link) for link in links if _url_date(link)]
    return max(dated)[1] if dated else None


def _newest_from_index(year):
    """Fallback if the feed is down: the year's FOMC press release page lists the same links."""
    links = _STATEMENT_URL.findall(_get(YEAR_INDEX.format(year=year)))
    return SITE + f"/newsevents/pressreleases/monetary{max(links)}a.htm" if links else None


def _newest_statement_url(year):
    try:
        url = _newest_from_feed()
        if url:
            return url
    except Exception as error:
        log.info("Fed feed unreadable (%s); trying the year index", str(error)[:80])
    return _newest_from_index(year)


def _statement_text(html):
    """The statement paragraphs, without navigation, footers or the implementation note."""
    paragraphs = []
    for raw in _PARAGRAPH.findall(html):
        text = re.sub(r"\s+", " ", unescape(_TAG.sub(" ", raw))).strip()
        if len(text) >= 40 and not _BOILERPLATE.match(text):
            paragraphs.append(text)
    return "\n".join(paragraphs)


# ---------------------------------------------------------------- stored statements
def _load():
    try:
        return json.loads(STORE.read_text()).get("statements", [])
    except Exception:
        return []


def _save(statements):
    ordered = sorted(statements, key=lambda s: s["date"])[-KEEP:]
    STORE.write_text(json.dumps({"statements": ordered}, indent=1))


def _remember(statements, entry):
    """Add this statement unless its date is already stored, and keep the file small."""
    kept = [s for s in statements if s["date"] != entry["date"]]
    _save(kept + [entry])


# ---------------------------------------------------------------- the diff itself
def _sentences(text):
    out = []
    for paragraph in text.split("\n"):
        out += [s.strip() for s in _SENTENCE_SPLIT.split(paragraph) if s.strip()]
    return out


def _mark_words(old, new):
    """The new sentence with new wording in [brackets], followed by the words it replaced."""
    old_words, new_words = old.split(), new.split()
    matcher = difflib.SequenceMatcher(None, old_words, new_words, autojunk=False)
    shown, dropped = [], []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            shown += new_words[j1:j2]
            continue
        if j2 > j1:
            shown.append("[" + " ".join(new_words[j1:j2]) + "]")
        if i2 > i1:
            dropped.append(" ".join(old_words[i1:i2]))
    return " ".join(shown) + (f"  (was: {'; '.join(dropped)})" if dropped else "")


def _changes(old_text, new_text):
    """[(kind, sentence)] where kind is changed, added or removed. Sentences that did not move are skipped."""
    old, new = _sentences(old_text), _sentences(new_text)
    found = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            found += [("removed", s) for s in old[i1:i2]]
        elif tag == "insert":
            found += [("added", s) for s in new[j1:j2]]
        else:                                        # replace: pair the sentences, then list the leftovers
            paired = min(i2 - i1, j2 - j1)
            found += [("changed", _mark_words(o, n)) for o, n in zip(old[i1:i1 + paired], new[j1:j1 + paired])]
            found += [("removed", s) for s in old[i1 + paired:i2]]
            found += [("added", s) for s in new[j1 + paired:j2]]
    return found


# ---------------------------------------------------------------- rendering
def _nice_date(iso):
    return f"{datetime.strptime(iso, '%Y-%m-%d'):%d %b}"


def _as_prompt(changes, new_date, old_date, extra):
    labels = {"changed": "CHANGED", "added": "NEW", "removed": "DROPPED"}
    lines = [f"- {labels[kind]}: {text}" for kind, text in changes]
    if extra:
        lines.append(f"- ...and {extra} further edits")
    return ("FOMC STATEMENT EDITS (federalreserve.gov, {new} statement against the {old} one). Square brackets mark new "
            "wording; 'was' gives the wording it replaced. These are the Committee's own words, so treat them as verified. "
            "Say whether the edits are hawkish, dovish or neutral and which one matters most.\n{body}"
            ).format(new=_nice_date(new_date), old=_nice_date(old_date), body="\n".join(lines))


def _as_telegram(changes, new_date, old_date, extra):
    from formatting import esc                        # imported here so this module stays usable on its own

    icons = {"changed": "✏️", "added": "➕", "removed": "➖"}
    rows = []
    for kind, text in changes:
        short = text if len(text) <= TELEGRAM_LIMIT else text[:TELEGRAM_LIMIT - 1].rsplit(" ", 1)[0] + "…"
        rows.append(f"{icons[kind]} {esc(short)}")
    if extra:
        rows.append(esc(f"…and {extra} further edits"))
    head = f"<b>STATEMENT EDITS · vs {esc(_nice_date(old_date))}</b>"
    return head + "\n" + "\n".join(rows) + "\n<i>[ ] marks new wording</i>"


# ---------------------------------------------------------------- entry point
def changes_for(when_utc):
    """
    The statement released around `when_utc`, compared with the one before it.

    Returns {'prompt', 'telegram', 'date', 'prev_date'} or None when there is nothing to show: no new
    statement for this meeting, no earlier statement stored yet, no wording changed, or the site was
    unreachable. Never raises, so a Fed site problem can never stop an alert.
    """
    try:
        url = _newest_statement_url(when_utc.year)
        released = _url_date(url)
        if not released:
            log.info("no FOMC statement link found")
            return None
        if abs((released - when_utc.date()).days) > 1:
            log.info("newest statement is %s, not this release; skipping the diff", released)
            return None

        text = _statement_text(_get(url if url.startswith("http") else SITE + url))
        if len(text) < 400:
            log.warning("statement page gave only %d characters; skipping the diff", len(text))
            return None

        iso = released.isoformat()
        stored = _load()
        previous = max([s for s in stored if s["date"] < iso], key=lambda s: s["date"], default=None)
        _remember(stored, {"date": iso, "url": url, "text": text,
                           "saved": datetime.now(timezone.utc).isoformat(timespec="seconds")})

        if not previous:
            log.info("first statement stored (%s); diffs start at the next meeting", iso)
            return None
        changes = _changes(previous["text"], text)
        if not changes:
            return {"prompt": f"FOMC STATEMENT: no wording changed against the {_nice_date(previous['date'])} statement "
                              "(federalreserve.gov). An unchanged statement is itself a signal: the Committee saw no reason to shift.",
                    "telegram": f"<b>STATEMENT EDITS · vs {_nice_date(previous['date'])}</b>\nNo wording changed.",
                    "date": iso, "prev_date": previous["date"]}

        shown, extra = changes[:MAX_CHANGES], max(0, len(changes) - MAX_CHANGES)
        log.info("statement %s vs %s: %d edits", iso, previous["date"], len(changes))
        return {"prompt": _as_prompt(shown, iso, previous["date"], extra),
                "telegram": _as_telegram(shown, iso, previous["date"], extra),
                "date": iso, "prev_date": previous["date"]}
    except Exception as error:
        log.warning("statement diff unavailable: %s", str(error)[:200])
        return None


def feed_reachable():
    """Used by the health check: (ok, message)."""
    try:
        url = _newest_statement_url(datetime.now(timezone.utc).year)
        released = _url_date(url)
        if not released:
            return False, "no statement link found on the Fed site"
        stored = len(_load())
        return True, f"latest statement {released:%d %b %Y}; {stored} stored for comparison"
    except Exception as error:
        return False, str(error)[:120]
