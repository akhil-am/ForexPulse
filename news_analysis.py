"""
News Impact Analysis - Gold, Nasdaq, Oil and the Dollar around high-impact ForexFactory events.

Triggered by cron-job.org jobs created by schedule_jobs.py (exact event times). For each event:
  1. PRE   : 5-20 min before  -> scenario brief using ~3 years of history
  2. POST  : 1-90 min after   -> actual number + "my conclusion right now" cards + chart
State is kept in news_state.json so each stage is sent only once.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

import bot_memory as mem
from providers import hub as data_hub

IST = ZoneInfo("Asia/Kolkata")
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FEED_NEXT = "https://nfs.faireconomy.media/ff_calendar_nextweek.json"
STATE_FILE = Path("news_state.json")

TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

# Everyone who receives alerts: the main chat plus optional friends (comma-separated secret TELEGRAM_CHAT_IDS)
RECIPIENTS = list(dict.fromkeys([TG_CHAT] + [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]))

# Red events of these currencies are analysed (US data plus other central banks that move the dollar and gold)
CURRENCIES = {c.strip().upper() for c in os.environ.get("CURRENCIES", "USD").split(",")}
# Optional: also analyse non-red events whose title contains these words
EXTRA_KEYWORDS = [k.strip().lower() for k in os.environ.get("EXTRA_KEYWORDS", "").split(",") if k.strip()]

ASSETS = dict(mem.TRACKED)
STOOQ = {"Gold": "xauusd", "Nasdaq": "ndx.f", "Oil (WTI)": "cl.f", "DXY": "dx.f", "US10Y": "10usy.b"}  # backup quotes

PRE_WINDOW = (5, 20)      # minutes before event
POST_WINDOW = (1, 90)     # minutes after event
GROUP_WAIT_MIN = 6        # wait this long for every actual in a group before sending what is available


# ---------------------------------------------------------------- helpers
def now_utc():
    return datetime.now(timezone.utc)


def telegram(text, chat_ids=None):
    for chat in (chat_ids or RECIPIENTS):
        try:
            for i in range(0, len(text), 3900):
                r = requests.post(
                    f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                    json={"chat_id": chat, "text": text[i:i + 3900], "disable_web_page_preview": True},
                    timeout=30,
                )
                r.raise_for_status()
        except Exception as ex:
            print(f"telegram failed for one recipient: {str(ex)[:80]}")
            if chat == TG_CHAT:
                raise


def telegram_photo(path, caption="", chat_ids=None):
    for chat in (chat_ids or RECIPIENTS):
        try:
            with open(path, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                              data={"chat_id": chat, "caption": caption[:900]}, files={"photo": f}, timeout=60).raise_for_status()
        except Exception as ex:
            print(f"photo failed: {str(ex)[:80]}")


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {}


def save_state(state):
    cutoff = (now_utc() - timedelta(days=7)).isoformat()
    state = {k: v for k, v in state.items() if v.get("t", "") >= cutoff}
    STATE_FILE.write_text(json.dumps(state, indent=1))


def load_events(urls=None):
    """Red events (plus EXTRA_KEYWORDS matches) for the configured currencies. Pass urls to include next week."""
    events, seen = [], set()
    for url in (urls or [FEED]):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            data = r.json()
        except Exception:
            if urls is None:
                raise
            continue
        for e in data:
            title = e.get("title", "")
            is_red = e.get("impact") == "High"
            is_extra = any(k in title.lower() for k in EXTRA_KEYWORDS)
            if e.get("country", "").upper() not in CURRENCIES or not (is_red or is_extra):
                continue
            try:
                when = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
            except Exception:
                continue
            e["_when"] = when
            e["_id"] = f"{e['date']}|{e['country']}|{title}"
            if e["_id"] not in seen:
                seen.add(e["_id"])
                events.append(e)
    return events


# ---------------------------------------------------------------- prices
def stooq_last(name):
    """Backup quote if Yahoo fails. No history, so no change data."""
    sym = STOOQ.get(name)
    if not sym:
        return None
    try:
        r = requests.get("https://stooq.com/q/l/", params={"s": sym, "f": "sd2t2c", "e": "csv"}, timeout=15)
        return float(r.text.strip().splitlines()[0].split(",")[3])
    except Exception:
        return None


def price_snapshot(event_time):
    """Level now, 24h change, and move since the event time for each tracked asset (US10Y in basis points)."""
    out = {}
    for name, sym in ASSETS.items():
        isy = name == "US10Y"
        try:
            df = yf.Ticker(sym).history(period="2d", interval="1m")
            if df.empty:
                df = yf.Ticker(sym).history(period="5d", interval="5m")
            close = df["Close"].dropna()
            now_px = float(close.iloc[-1])
            day_ago = close[close.index <= close.index[-1] - timedelta(hours=24)]
            ref24 = float(day_ago.iloc[-1]) if len(day_ago) else float(close.iloc[0])
            before = close[close.index <= event_time]
            at_event = float(before.iloc[-1]) if len(before) else None
            out[name] = {
                "now": round(now_px, 3),
                "chg_24h_pct": round((now_px - ref24) * 100, 1) if isy else round((now_px / ref24 - 1) * 100, 2),
                "since_event_pct": (round((now_px - at_event) * 100, 1) if isy else round((now_px / at_event - 1) * 100, 2))
                if at_event else None,
                "unit": "bp" if isy else "%",
            }
        except Exception as ex:
            last = stooq_last(name)
            out[name] = {"now": round(last, 3), "backup": True, "unit": "bp" if isy else "%"} if last else {"error": str(ex)[:80]}
    return out


def fmt_prices(snap, with_reaction, label="since release", only=None):
    lines = []
    for name, d in snap.items():
        if only and name not in only:
            continue
        if "error" in d:
            lines.append(f"{name}: unavailable")
            continue
        if d.get("backup"):
            lines.append(f"{name}: {d['now']} (backup source, no change data)")
            continue
        u = d.get("unit", "%")
        s = f"{name}: {d['now']} (24h {d['chg_24h_pct']:+.2f}{u})"
        if with_reaction and d.get("since_event_pct") is not None:
            s += f" | {label} {d['since_event_pct']:+.2f}{u}"
        lines.append(s)
    return "\n".join(lines)


# ---------------------------------------------------------------- AI
def gemini(prompt, grounded=True):
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if grounded:
        body["tools"] = [{"google_search": {}}]  # live web context for fresh data
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        params={"key": GEMINI_KEY},
        json=body,
        timeout=120,
    )
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


def get_actual(ev):
    if ev.get("actual"):
        return ev["actual"], "ForexFactory feed"
    ans = gemini(
        f"What was the officially released ACTUAL value of '{ev['title']}' ({ev['country']}) "
        f"scheduled at {ev['_when'].isoformat()}? Today is {now_utc().date()}. "
        "Reply with ONLY the number with its unit (e.g. 0.3% or 3.1%). "
        "If it has not been released yet or you cannot confirm it from a reliable source, reply exactly UNKNOWN."
    )
    if not ans or "UNKNOWN" in ans.upper() or len(ans) > 40:
        return None, None
    return ans, "web search (verify)"


SYSTEM_RULES = (
    "You are a macro markets analyst. Write for a retail trader in plain English, tight and specific. "
    "No hype, no guarantees, no financial advice; give conditional views and key risks. "
    "Use live search to check current context: recent related data, Fed/central-bank expectations, "
    "dollar and yields, geopolitics and supply news for oil. Facts about rates, macro data, CFTC positioning, EIA energy data, "
    "news and earnings come from a VERIFIED DATA BLOCK in the prompt: use those numbers exactly and name the source briefly. "
    "Use live search only for what the block lacks (for example CME FedWatch odds, gold ETF flows, the VIX). Never invent figures "
    "for sources the block lists as unavailable. Mention only what is relevant to the view. Under 300 words. Plain text, no markdown symbols."
)


def _lines(evs, actuals=None, srcs=None):
    """One line per event: forecast/previous before the release, actual and surprise after it."""
    out = []
    for e in evs[:8]:
        a = (actuals or {}).get(e["_id"])
        if actuals is None:
            out.append(f"- {e['title']} ({e['country']}): forecast {e.get('forecast') or 'n/a'} | previous {e.get('previous') or 'n/a'}")
        elif a:
            sp = mem.surprise(a, e.get("forecast"))
            star = "*" if (srcs or {}).get(e["_id"], "ForexFactory feed") != "ForexFactory feed" else ""
            out.append(f"- {e['title']} ({e['country']}): ACTUAL {a}{star} | forecast {e.get('forecast') or 'n/a'} | "
                       f"previous {e.get('previous') or 'n/a'}" + (f" | {sp}" if sp else ""))
        else:
            out.append(f"- {e['title']} ({e['country']}): actual not available yet | forecast {e.get('forecast') or 'n/a'}")
    if len(evs) > 8:
        out.append(f"- ... and {len(evs) - 8} more")
    return "\n".join(out)


def pre_prompt(evs, snap, hist, ctx=""):
    when = evs[0]["_when"]
    return f"""{SYSTEM_RULES}

Upcoming release time: {when.astimezone(IST):%d %b %H:%M} IST. {len(evs)} event(s) at this same time:
{_lines(evs)}

Current market:
{fmt_prices(snap, False)}

{hist}

{ctx}

Write ONE PRE-RELEASE brief that covers all of these releases together:
1) What the market currently expects and which release matters most right now.
2) Three scenarios (hotter / in line / cooler than forecast, or the equivalent) with the likely combined reaction for Gold, Nasdaq, Oil, the Dollar and the 10Y yield, and the reason (rates, dollar, growth). Use the historical averages above.
3) One line on what could invalidate these reactions.
4) Where logged history exists, note how these indicators moved these assets before."""


def post_prompt(evs, actuals, snap, hist, ctx=""):
    when = evs[0]["_when"]
    return f"""{SYSTEM_RULES}

Released together at {when.astimezone(IST):%d %b %H:%M} IST ({len(evs)} event(s)):
{_lines(evs, actuals)}

Market now and reaction since release:
{fmt_prices(snap, True)}

{hist}

{ctx}

Treat these releases as ONE combined picture: say which release is driving the reaction and whether they agree or conflict.
Work through these points, then give ONLY the final answer in the format of item 5:
1) Surprise: each actual vs forecast and vs previous, and what it signals (inflation, jobs, growth, etc).
2) Rate/Fed implications using the latest related data you can find (other recent releases, current rate expectations).
3) View for Nasdaq, Gold, Oil and the Dollar (DXY, with the 10Y yield): direction bias, whether the observed move fits the data or looks like noise, key levels or catalysts to watch next.
4) One line of risk: what would flip this view.
5) {mem.BIAS_INSTR}"""


# ---------------------------------------------------------------- main
def _log(evs, actuals, snap, text, gid):
    """One history record per event. Only the first carries the view, so the track record counts each alert once."""
    for i, e in enumerate([x for x in evs if x["_id"] in actuals]):
        mem.log_alert("scheduled", mem.make_record(
            "scheduled", e["title"], now_utc(), snap, text if i == 0 else "",
            country=e["country"], forecast=e.get("forecast"), previous=e.get("previous"), actual=actuals[e["_id"]], group=gid))


def main():
    import bot_chart  # imported lazily: plotting libraries are only needed when an alert is sent

    state = load_state()
    now = now_utc()
    changed = False

    # ONE alert per release time: every event scheduled for the same minute is analysed together
    groups = {}
    for ev in load_events():
        groups.setdefault(ev["_when"].replace(second=0, microsecond=0), []).append(ev)

    for when, evs in sorted(groups.items()):
        evs = sorted(evs, key=lambda e: e.get("impact") != "High")  # red first, otherwise keep the calendar order
        mins = (when - now).total_seconds() / 60
        since = -mins
        gid = "G|" + when.isoformat()
        rec = state.setdefault(gid, {"t": when.isoformat()})
        names = evs[0]["title"] if len(evs) == 1 else f"{len(evs)} releases"
        header = f"{names} | {when.astimezone(IST):%d %b %H:%M} IST"

        # ---- PRE
        if not rec.get("pre") and PRE_WINDOW[0] <= mins <= PRE_WINDOW[1]:
            snap = price_snapshot(when)
            ctx, used, _ = data_hub.context()
            hist = mem.history_block_multi([(e["title"], None, None) for e in evs])
            text = gemini(pre_prompt(evs, snap, hist, ctx))
            telegram(f"PRE-RELEASE | {header}\n{_lines(evs)}\n\n{fmt_prices(snap, False, only=mem.CORE)}\n\n{text}{data_hub.attribution(used)}")
            rec["pre"] = True
            changed = True

        # ---- POST: wait for all actuals (up to GROUP_WAIT_MIN), then send one combined analysis
        if not rec.get("post") and POST_WINDOW[0] <= since <= POST_WINDOW[1]:
            actuals = rec.setdefault("actuals", {})
            for e in evs:
                if e["_id"] not in actuals:
                    a, src = get_actual(e)
                    if a is not None:
                        actuals[e["_id"]] = {"v": a, "src": src}
            changed = True
            missing = [e for e in evs if e["_id"] not in actuals]
            if not actuals or (missing and since < GROUP_WAIT_MIN):
                print(f"{header}: waiting for actuals ({len(missing)} missing)")
                continue
            av = {k: v["v"] for k, v in actuals.items()}
            srcs = {k: v["src"] for k, v in actuals.items()}
            snap = price_snapshot(when)
            ctx, used, _ = data_hub.context()
            items = [(e["title"], mem.surprise(av[e["_id"]], e.get("forecast")), mem.vs_previous(av[e["_id"]], e.get("previous")))
                     for e in evs if e["_id"] in av]
            text = gemini(post_prompt(evs, av, snap, mem.history_block_multi(items), ctx))
            note = "\n* actual found by web search, verify it" if any(v != "ForexFactory feed" for v in srcs.values()) else ""
            telegram(f"RELEASED | {header}\n{_lines(evs, av, srcs)}{note}\n\n{fmt_prices(snap, True, only=mem.CORE)}\n\n"
                     f"{mem.render_conclusion(text)}{data_hub.attribution(used)}")
            try:
                telegram_photo(bot_chart.make_chart(when), f"{names} | last 6h, dashed line = release")
            except Exception as ex:
                print("chart failed:", str(ex)[:80])
            _log(evs, av, snap, text, gid)
            rec["post"] = True
            rec["pending"] = [e["_id"] for e in missing]

        # ---- late actuals: one short update, no second full analysis
        if rec.get("post") and rec.get("pending") and since <= POST_WINDOW[1]:
            still, late, lines = [], {}, []
            for eid in rec["pending"]:
                e = next((x for x in evs if x["_id"] == eid), None)
                if not e:
                    continue
                a, src = get_actual(e)
                if a is None:
                    still.append(eid)
                else:
                    late[eid] = a
                    sp = mem.surprise(a, e.get("forecast"))
                    lines.append(f"- {e['title']} ({e['country']}): ACTUAL {a} | forecast {e.get('forecast') or 'n/a'}" + (f" | {sp}" if sp else ""))
            if late:
                telegram(f"UPDATE | late actuals | {header}\n" + "\n".join(lines) +
                         "\nThe conclusion above did not include these. Check whether they change the view.")
                _log([e for e in evs if e["_id"] in late], late, price_snapshot(when), "", gid)
            rec["pending"] = still
            changed = True

    if changed:
        save_state(state)
    else:
        print("Nothing due.")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        print("ERROR:", ex, file=sys.stderr)
        raise
