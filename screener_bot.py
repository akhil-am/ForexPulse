"""Screener.in -> Telegram bot.

Opens your saved Screener screen, reads the result table and sends the list
of companies to Telegram. Standard library only - nothing to install.

Secrets needed:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SCREEN_URL
Only for private screens:  SCREENER_EMAIL, SCREENER_PASSWORD
"""
import csv
import html
import http.cookiejar
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
BASE = "https://www.screener.in"
SCREEN_URL = os.environ.get("SCREEN_URL", "").strip()
EMAIL = os.environ.get("SCREENER_EMAIL", "").strip()
PASSWORD = os.environ.get("SCREENER_PASSWORD", "")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# Telegram is a backup channel, off unless the repo variable TELEGRAM is "on" (or 1/true/yes).
TELEGRAM_ON = (os.environ.get("TELEGRAM") or "").strip().lower() in ("on", "1", "true", "yes")
MAX_PAGES = int(os.environ.get("MAX_PAGES", "10"))   # result pages to read
MAX_SHOW = int(os.environ.get("MAX_SHOW", "100"))    # companies to list
MAX_COLS = int(os.environ.get("MAX_COLS", "6"))      # data columns per company
LIST_STYLE = os.environ.get("LIST_STYLE", "card")    # card | compact
CHARTS = os.environ.get("CHARTS", "1") == "1"         # send 30-day candle charts
CHART_MAX = int(os.environ.get("CHART_MAX", "40"))    # max companies to chart
CHART_PER_IMAGE = int(os.environ.get("CHART_PER_IMAGE", "6"))  # charts per picture (1 = big single charts)
CHART_SOURCE = os.environ.get("CHART_SOURCE", "nse,screener")  # order to try: nse, yahoo, screener
SOURCES = ["nse", "yahoo", "screener"] if CHART_SOURCE == "auto" else [x.strip() for x in CHART_SOURCE.split(",") if x.strip()]
NSE_URL = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d}.csv"
NSE_DAYS = 30
NSE_DATA = {}             # symbol -> list of daily candles from NSE bhavcopy
REQ_GAP = float(os.environ.get("REQ_GAP", "3"))       # seconds between Screener requests
SHOW_52W = os.environ.get("SHOW_52W", "1") == "1"     # add 52-week high to the list
SHOW_NEWS = os.environ.get("SHOW_NEWS", "1") == "1"   # add recent exchange filings (news) to the list
NEWS_DAYS = int(os.environ.get("NEWS_DAYS", "7"))     # how many days back counts as recent
NEWS_MAX = int(os.environ.get("NEWS_MAX", "2"))       # filings shown per company
SHOW_MEDIA = os.environ.get("SHOW_MEDIA", "1") == "1"  # media headlines from Google News (free, no key)
MEDIA_MAX = int(os.environ.get("MEDIA_MAX", "2"))     # headlines shown per company
ONLY_NEW = os.environ.get("ONLY_NEW", "1") == "1"     # after the first run, send only companies not seen last time
SEND_EMPTY = os.environ.get("SEND_EMPTY", "1") == "1"  # send a short note when nothing is new
REFRESH_DAY = os.environ.get("REFRESH_DAY", "sunday").strip().lower()  # weekday for the full list: sunday, monday... or off
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
STATE_FILE = os.environ.get("STATE_FILE", "screener_seen.json")
APP_FILE = os.environ.get("APP_FILE", "screener_state.json")   # read by the ForexPulse app's Stocks tab
APP_BARS = int(os.environ.get("APP_BARS", "30"))      # days of price kept in APP_FILE for the app's chart
APP_DAYS = int(os.environ.get("APP_DAYS", "7"))       # days of past alerts kept in APP_FILE for the app
INFO = {}                 # cache of per-company page data (ids, 52w high/low)
ERRS = {}                 # first error seen per data source (shown if charts fail)
STATE = {"yahoo_fails": 0, "last_req": 0.0}
LINE = "━━━━━━━━━━━━━━━━━━"

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
opener.addheaders = [("User-Agent", UA), ("Accept-Language", "en-US,en;q=0.9")]


def polite_open(req, timeout=40):
    """Open a Screener URL slowly, and wait + retry when Screener says 'too many requests'."""
    for attempt in range(5):
        wait = REQ_GAP - (time.time() - STATE["last_req"])
        if wait > 0:
            time.sleep(wait)
        STATE["last_req"] = time.time()
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                ra = e.headers.get("Retry-After") if e.headers else None
                delay = min(int(ra), 90) if ra and str(ra).isdigit() else 20 * (attempt + 1)
                print(f"Screener said 429 - waiting {delay}s")
                time.sleep(delay)
                continue
            raise


def get(url):
    with polite_open(url) as r:
        return r.read().decode("utf-8", "replace"), r.geturl()


def login():
    get(BASE + "/login/")
    csrf = next((c.value for c in jar if c.name == "csrftoken"), "")
    data = urllib.parse.urlencode({
        "username": EMAIL, "password": PASSWORD,
        "csrfmiddlewaretoken": csrf, "next": "/",
    }).encode()
    req = urllib.request.Request(BASE + "/login/", data=data,
                                 headers={"Referer": BASE + "/login/", "Origin": BASE})
    opener.open(req, timeout=40).read()
    if not any(c.name == "sessionid" for c in jar):
        raise RuntimeError("Screener login failed - check SCREENER_EMAIL / SCREENER_PASSWORD")


class TableParser(HTMLParser):
    """Reads the first <table class='data-table'> on the page."""

    def __init__(self):
        super().__init__()
        self.in_table = False
        self.done = False
        self.headers = []
        self.rows = []
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and not self.in_table and not self.done and "data-table" in (a.get("class") or ""):
            self.in_table = True
        elif self.in_table:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._cell = {"text": "", "href": "", "th": tag == "th"}
            elif tag == "a" and self._cell is not None and a.get("href") and not self._cell["href"]:
                self._cell["href"] = a["href"]

    def handle_endtag(self, tag):
        if not self.in_table:
            return
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = " ".join(self._cell["text"].split())
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                if all(c["th"] for c in self._row):
                    if not self.headers:
                        self.headers = [c["text"] for c in self._row]
                else:
                    self.rows.append(self._row)
            self._row = None
        elif tag == "table":
            self.in_table = False
            self.done = True

    def handle_data(self, d):
        if self._cell is not None:
            self._cell["text"] += d


def clean_header(h):
    h = h.replace("Rs.Cr.", "Cr").replace("Rs.", "").replace("  ", " ")
    return h.strip()


def parse_page(page):
    p = TableParser()
    p.feed(page)
    out = []
    for row in p.rows:
        ni = next((i for i, c in enumerate(row) if "/company/" in c["href"]), None)
        if ni is None:
            continue
        cols = []
        for i, c in enumerate(row):
            if i == ni or (i == 0 and c["text"].rstrip(".").isdigit()):
                continue
            h = clean_header(p.headers[i]) if i < len(p.headers) else ""
            if c["text"]:
                cols.append((h, c["text"]))
        out.append({"name": row[ni]["text"], "url": BASE + row[ni]["href"], "cols": cols})
    return out


def page_url(n):
    parts = urllib.parse.urlparse(SCREEN_URL)
    q = dict(urllib.parse.parse_qsl(parts.query))
    q["page"] = str(n)
    return urllib.parse.urlunparse(parts._replace(query=urllib.parse.urlencode(q)))


def fetch_all():
    if not SCREEN_URL:
        raise RuntimeError("SCREEN_URL secret is missing")
    if EMAIL and PASSWORD:
        login()
    companies, seen, title = [], set(), ""
    for n in range(1, MAX_PAGES + 1):
        page, final_url = get(page_url(n))
        if n == 1:
            m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
            title = " ".join(html.unescape(m.group(1)).split()) if m else ""
            title = re.sub(r"\s*[-|]\s*Screener.*$", "", title, flags=re.I)
        rows = parse_page(page)
        if not rows and n == 1 and ("/login" in final_url or 'name="password"' in page):
            raise RuntimeError("This screen is private - add SCREENER_EMAIL and SCREENER_PASSWORD secrets")
        new = [r for r in rows if r["url"] not in seen]
        if not new:
            break
        for r in new:
            seen.add(r["url"])
        companies += new
        time.sleep(2)
    return title, companies


KNOWN_COLS = {                # screener column -> (label, prefix, suffix)
    "cmp": ("", "₹", ""),
    "p/e": ("P/E", "", ""),
    "mar cap cr": ("MCap", "₹", " Cr"),
    "div yld %": ("Yield", "", "%"),
    "np qtr cr": ("Qtr Profit", "₹", " Cr"),
    "qtr profit var %": ("Profit Var", "", "%"),
    "sales qtr cr": ("Qtr Sales", "₹", " Cr"),
    "qtr sales var %": ("Sales Var", "", "%"),
    "roce %": ("ROCE", "", "%"),
}


def inr(num_str, trim=False):
    """1234567.5 -> 12,34,567.5 (Indian grouping). trim=True drops decimals on numbers of 1,000 or more."""
    raw = num_str.replace(",", "").strip()
    try:
        x = float(raw)
    except ValueError:
        return num_str
    decimals = 0 if (trim and abs(x) >= 1000) else (len(raw.split(".")[1]) if "." in raw else 0)
    whole, _, frac = f"{abs(x):.{decimals}f}".partition(".")
    if len(whole) > 3:
        head, tail, parts = whole[:-3], whole[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if x < 0 else "") + whole + ("." + frac if frac else "")


SIGN_COLS = {"np qtr cr", "qtr profit var %", "qtr sales var %"}   # get +/- and a green/red dot


def fmt_col(header, value, bold=False):
    low = header.strip().lower()
    if low in KNOWN_COLS:
        label, prefix, suffix = KNOWN_COLS[low]
    else:
        label, prefix, suffix = header.strip(), "", ""
        if label.endswith("%"):
            label, suffix = label[:-1].strip(), "%"
        elif label.endswith(" Cr"):
            label, suffix = label[:-3].strip(), " Cr"
    val = inr(value, trim=(suffix == " Cr"))
    try:
        num = float(value.replace(",", ""))
    except ValueError:
        num = None
    signed = low in SIGN_COLS or "var" in label.lower()
    sign, dot = "", ""
    if val.startswith("-"):
        sign, val = "-", val[1:]
    elif signed and num is not None and num > 0:
        sign = "+"
    if signed and num:
        dot = "🟢 " if num > 0 else "🔴 "
    text = f"{sign}{prefix}{val}{suffix}"
    text = f"<b>{html.escape(text)}</b>" if bold else html.escape(text)
    return f"{html.escape(label)} {dot}{text}".strip()


def near_dot(c):
    """Colour dot for how close the price is to its 52-week high."""
    hi, cmp_ = c.get("high"), cmp_of(c)
    if not hi or not cmp_:
        return "⚪"
    below = (1 - cmp_ / hi) * 100
    return "🟢" if below <= 3 else "🟡" if below <= 10 else "🟠" if below <= 25 else "🔴"


def week52_text(c, short=False):
    hi = c.get("high")
    if not hi:
        return ""
    cmp_ = cmp_of(c)
    if cmp_ and cmp_ >= hi * 0.999:
        return "at 52W high 🔝" if short else f"📈 52W High {inr(f'{hi:.2f}')} · at high 🔝"
    if cmp_:
        below = (1 - cmp_ / hi) * 100
        return f"{below:.1f}% below 52W high" if short else f"📈 52W High {inr(f'{hi:.2f}')} · {below:.1f}% below"
    return "" if short else f"📈 52W High {inr(f'{hi:.2f}')}"


def build_message(title, companies, today, total=None, is_new=False, refresh=False, fresh=None):
    fresh = fresh or set()
    if refresh:
        count_line = f"🔄 <b>Full refresh</b> · {len(companies)} on the screen · {len(fresh)} new"
    elif is_new:
        count_line = f"🆕 <b>{len(companies)}</b> new · {total} on the screen"
    else:
        count_line = f"<b>{len(companies)}</b> companies matched"
    out = [
        f"📊 <b>{html.escape(title or 'Screener')}</b>",
        f"🗓 <i>{today.strftime('%A · %d %b %Y')}</i>",
        count_line,
        LINE,
        "",
    ]
    compact = LIST_STYLE == "compact"
    for i, c in enumerate(companies[:MAX_SHOW], 1):
        mark = " 🆕" if refresh and c["url"] in fresh else ""
        out.append(f"{near_dot(c)} <b>{i}.</b> <a href=\"{html.escape(c['url'])}\">{html.escape(c['name'])}</a>{mark}")
        parts = [fmt_col(h, v, bold=(h.strip().lower() == "cmp")) for h, v in c["cols"][:MAX_COLS]]
        if compact:
            bits = parts[:2]
            w = week52_text(c, short=True)
            if w:
                bits.append(w)
            if SHOW_NEWS:
                kind, val = news_for(c, today)
                if kind == "items":
                    bits.append(f"📰 {val[0]['date'].day} {val[0]['date'].strftime('%b')}")
            if SHOW_MEDIA and c.get("media"):
                bits.append(f"🗞 {len(c['media'])}")
            if bits:
                out.append(" · ".join(bits))
        else:
            for k in range(0, len(parts), 3):          # three facts per line
                out.append(" · ".join(parts[k:k + 3]))
            w = week52_text(c)
            if w:
                out.append(w)
            if SHOW_MEDIA:
                out.extend(media_lines(c))
            if SHOW_NEWS:
                out.extend(news_lines(c, today))
            out.append("")
    if compact:
        out.append("")
    if len(companies) > MAX_SHOW:
        out.append(f"<i>+{len(companies) - MAX_SHOW} more - open the screen to see all</i>")
        out.append("")
    out.append(LINE)
    return "\n".join(out)


def send(text):
    """Returns True if at least one chat received it."""
    if DRY_RUN:
        print(text)
        return True
    if not TELEGRAM_ON:
        # counted as delivered, so the list is saved exactly as before; it is in the app's Stocks tab
        print("Telegram is switched off: not sent (the list is in the app)")
        return True
    if not TOKEN or not CHAT_ID:
        sys.exit("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    ok = False
    for chat in [c.strip() for c in CHAT_ID.split(",") if c.strip()]:
        try:
            for c in chunks:
                data = urllib.parse.urlencode({
                    "chat_id": chat, "text": c, "parse_mode": "HTML",
                    "disable_web_page_preview": "true"}).encode()
                urllib.request.urlopen(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data, timeout=30)
            print(f"Telegram OK: sent {len(chunks)} message(s) to {chat}")
            ok = True
        except urllib.error.HTTPError as e:
            print(f"Telegram FAILED for {chat}: {e.code} {e.read().decode('utf-8', 'replace')[:200]}")
        except Exception as e:
            print(f"Telegram FAILED for {chat}: {e}")
    return ok


def symbol_of(url):
    m = re.search(r"/company/([^/]+)/", url)
    return urllib.parse.unquote(m.group(1)) if m else None


def nse_get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/csv,*/*", "Referer": "https://www.nseindia.com/"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf-8", "replace")


def load_nse(companies):
    """Daily OHLC + volume for all companies at once, from NSE's free daily bhavcopy files."""
    want = {symbol_of(c["url"]) for c in companies}
    want = {x for x in want if x and not x.isdigit()}
    if not want:
        return {}
    today = datetime.now(IST).date()
    found, hard_fails = {}, 0
    for back in range(NSE_DAYS + 1):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        try:
            txt = nse_get(NSE_URL.format(d=d.strftime("%d%m%Y")))
        except urllib.error.HTTPError as e:
            if e.code == 404:        # market holiday, or today's file not published yet
                continue
            ERRS.setdefault("NSE", str(e)[:100])
            hard_fails += 1
            if hard_fails >= 3:
                break
            time.sleep(3)
            continue
        except Exception as e:
            ERRS.setdefault("NSE", str(e)[:100])
            hard_fails += 1
            if hard_fails >= 3:
                break
            time.sleep(3)
            continue
        hard_fails = 0
        for row in csv.DictReader(io.StringIO(txt)):
            row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            sym = row.get("SYMBOL")
            if sym not in want:
                continue
            series = row.get("SERIES", "")
            try:                      # the real trade date written inside the file
                rd = datetime.strptime(row.get("DATE1", ""), "%d-%b-%Y").date()
            except ValueError:
                rd = d
            prev = found.get((sym, rd))
            if prev and prev[0] == "EQ" and series != "EQ":
                continue
            try:
                o, h, l, c = (float(row[k]) for k in ("OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE"))
                v = float(row.get("TTL_TRD_QNTY") or 0)
            except (KeyError, ValueError):
                continue
            found[(sym, rd)] = (series, (datetime(rd.year, rd.month, rd.day), o, h, l, c, v))
        time.sleep(0.7)
    out = {}
    for (sym, d), (_, candle) in sorted(found.items(), key=lambda kv: kv[0][1]):
        lst = out.setdefault(sym, [])
        if lst and lst[-1][1:] == candle[1:]:   # identical to the previous day = holiday copy, skip
            continue
        lst.append(candle)
    return out


def yahoo_symbol(url):
    """Screener /company/RELIANCE/ -> RELIANCE.NS ; /company/532540/ -> 532540.BO"""
    m = re.search(r"/company/([^/]+)/", url)
    if not m:
        return None
    sym = urllib.parse.unquote(m.group(1))
    return sym + (".BO" if sym.isdigit() else ".NS")


def fetch_candles(sym):
    """Source 1: last ~30 days of daily candles + volume from Yahoo Finance."""
    path = urllib.parse.quote(sym, safe="-.")
    for host in ("query1", "query2"):
        try:
            req = urllib.request.Request(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{path}?range=1mo&interval=1d",
                headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                j = json.loads(r.read().decode("utf-8"))
            res = j["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            vols = q.get("volume") or [0] * len(res["timestamp"])
            out = []
            for t, o, h, l, c, v in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"], vols):
                if None in (o, h, l, c):
                    continue
                out.append((datetime.fromtimestamp(t, IST), o, h, l, c, v or 0))
            return out
        except Exception as e:
            ERRS.setdefault("Yahoo", str(e)[:100])
            time.sleep(1)
    return []


def parse_hl(page):
    """52-week High / Low from the Screener company page."""
    m = re.search(r'High\s*/\s*Low.{0,400}?<span class="number">([\d,\.]+)</span>.{0,120}?'
                  r'<span class="number">([\d,\.]+)</span>', page, re.S)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))
    except ValueError:
        return None


MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
ROUTINE = re.compile(r"loss of certificate|duplicate certificate|trading window|newspaper publication|"
                     r"reg\.? ?(39|40|74|13|24a)\b|compliance certificate|certificate under|"
                     r"shareholding pattern|investor complaints|secretarial compliance|"
                     r"intimation of (book closure|record date)", re.I)


def parse_announcements(page, today):
    """Recent exchange filings from a Screener company page.
    Returns None if the Announcements section is not found, else a list (newest first) of
    {date, title, summary, url, routine}."""
    i = page.find('id="documents"')
    base = page[i:] if i >= 0 else page
    j = base.find("Announcements")
    if j < 0:
        return None
    seg = base[j:]
    k = re.search(r"Annual reports|Credit ratings|Concall", seg)
    if k:
        seg = seg[:k.start()]
    out = []
    for m in re.finditer(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', seg, re.S):
        href, inner = m.group(1), m.group(2)
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", inner)).split())
        d = re.search(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b(?: (\d{4}))?", text)
        if not d:
            continue
        day, mon, yr = int(d.group(1)), MONTHS[d.group(2)], d.group(3)
        try:
            when = datetime(int(yr), mon, day).date() if yr else datetime(today.year, mon, day).date()
            if not yr and when > today + timedelta(days=2):      # "28 Dec" seen in January = last year
                when = datetime(today.year - 1, mon, day).date()
        except ValueError:
            continue
        title = text[:d.start()].strip(" -–:")
        summary = text[d.end():].strip(" -–:")
        out.append({"date": when, "title": title or summary, "summary": summary if title else "",
                    "url": href, "routine": bool(ROUTINE.search(text))})
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def news_for(c, today):
    """Pick what to show for one company: ('items', [...]) / ('routine', n) / ('none', 0) / (None, 0)."""
    news = c.get("news")
    if news is None:
        return None, 0
    day0 = today.date() if isinstance(today, datetime) else today
    cutoff = day0 - timedelta(days=NEWS_DAYS)
    recent = [n for n in news if n["date"] >= cutoff]
    real = [n for n in recent if not n["routine"]]
    if real:
        return "items", real[:NEWS_MAX]
    if recent:
        return "routine", len(recent)
    return "none", 0


def news_lines(c, today):
    kind, val = news_for(c, today)
    if kind is None:
        return []
    if kind == "none":
        return [f"📰 No filings in the last {NEWS_DAYS} days"]
    if kind == "routine":
        return [f"📰 Routine filings only (last {NEWS_DAYS} days)"]
    lines = []
    for n in val:
        title = n["title"][:70] + ("…" if len(n["title"]) > 70 else "")
        extra = n["summary"][:90] + ("…" if len(n["summary"]) > 90 else "")
        line = (f"📰 {n['date'].day} {n['date'].strftime('%b')} · "
                f"<a href=\"{html.escape(n['url'])}\">{html.escape(title)}</a>")
        if extra:
            line += f" – {html.escape(extra)}"
        lines.append(line)
    return lines


def media_news(name, today):
    """Recent media headlines for a company from the Google News RSS feed.
    Returns a list (newest first) of {date, title, source, url}, or None if the lookup failed."""
    base = re.sub(r"\b(ltd|limited|pvt|private)\b\.?", "", name, flags=re.I).strip(" .,-")
    q = f'"{base}" (share OR stock OR results OR order OR NSE OR BSE) when:{NEWS_DAYS}d'
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(q) +
           "&hl=en-IN&gl=IN&ceid=IN:en")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            root = ET.fromstring(r.read())
    except Exception as e:
        print(f"Media news failed for {name}: {e}")
        return None
    day0 = today.date() if isinstance(today, datetime) else today
    out, seen = [], set()
    for it in root.iter("item"):
        title = html.unescape((it.findtext("title") or "").strip())
        link = (it.findtext("link") or "").strip()
        src_el = it.find("source")
        src = (src_el.text or "").strip() if src_el is not None else ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3].strip()
        elif not src and " - " in title:
            title, src = title.rsplit(" - ", 1)
        try:
            when = parsedate_to_datetime(it.findtext("pubDate")).astimezone(IST).date()
        except Exception:
            continue
        key = re.sub(r"\W+", "", title.lower())[:50]
        if not title or not link or key in seen or when < day0 - timedelta(days=NEWS_DAYS):
            continue
        seen.add(key)
        out.append({"date": when, "title": title, "source": src, "url": link})
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def media_lines(c):
    m = c.get("media")
    if m is None:
        return []
    if not m:
        return [f"🗞 No media news in the last {NEWS_DAYS} days"]
    lines = []
    for n in m[:MEDIA_MAX]:
        t = n["title"][:90] + ("…" if len(n["title"]) > 90 else "")
        line = (f"🗞 {n['date'].day} {n['date'].strftime('%b')} · "
                f"<a href=\"{html.escape(n['url'])}\">{html.escape(t)}</a>")
        if n["source"]:
            line += f" ({html.escape(n['source'])})"
        lines.append(line)
    return lines


def company_info(url):
    """Fetch a company page once: chart ids + 52-week high/low."""
    if url in INFO:
        return INFO[url]
    info = {"ids": [], "high": None, "low": None, "news": None}
    try:
        page, _ = get(url)
        info["news"] = parse_announcements(page, datetime.now(IST).date())
        info["ids"] = [m.group(1) for m in (re.search(r'data-warehouse-id="(\d+)"', page),
                                            re.search(r'data-company-id="(\d+)"', page)) if m]
        hl = parse_hl(page)
        if hl:
            info["high"], info["low"] = hl
    except Exception as e:
        ERRS.setdefault("Screener", str(e)[:100])
    INFO[url] = info
    return info


def enrich_52w(companies):
    for c in companies[:MAX_SHOW]:
        info = company_info(c["url"])
        c["high"], c["low"], c["news"] = info["high"], info["low"], info["news"]
        if SHOW_MEDIA:
            c["media"] = media_news(c["name"], datetime.now(IST))
            time.sleep(1)


def cmp_of(c):
    for h, v in c["cols"]:
        if h.upper().startswith("CMP"):
            try:
                return float(v.replace(",", ""))
            except ValueError:
                return None
    return None


def fetch_screener_series(url):
    """Source 2: daily close + volume from Screener's own chart data (works from GitHub)."""
    try:
        ids = company_info(url)["ids"]
        if not ids:
            raise RuntimeError("company id not found on page")
        consolidated = "true" if "/consolidated/" in url else "false"
        last_err = None
        for cid in ids:
            try:
                req = urllib.request.Request(
                    f"{BASE}/api/company/{cid}/chart/?q=Price-Volume&days=30&consolidated={consolidated}",
                    headers={"Referer": url, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
                with polite_open(req) as r:
                    j = json.loads(r.read().decode("utf-8"))
                ds = {d.get("metric"): d.get("values", []) for d in j.get("datasets", [])}
                prices = ds.get("Price") or []
                if not prices:
                    raise RuntimeError("no price data in response")
                vols = {v[0]: v[1] for v in ds.get("Volume", [])}
                out = []
                for row in prices:
                    out.append((datetime.strptime(str(row[0])[:10], "%Y-%m-%d"),
                                float(row[1]), float(vols.get(row[0]) or 0)))
                return out
            except Exception as e:
                last_err = e
        raise last_err
    except Exception as e:
        ERRS.setdefault("Screener", str(e)[:100])
        return []


def get_series(c):
    """Returns (data, kind): kind is 'candle' (NSE / Yahoo) or 'line' (Screener close-only)."""
    sym = symbol_of(c["url"])
    for src in SOURCES:
        if src == "nse" and sym in NSE_DATA and len(NSE_DATA[sym]) >= 5:
            return NSE_DATA[sym], "candle"
        if src == "yahoo" and STATE["yahoo_fails"] < 3:
            ysym = yahoo_symbol(c["url"])
            cd = fetch_candles(ysym) if ysym else []
            if len(cd) >= 5:
                STATE["yahoo_fails"] = 0
                return cd, "candle"
            STATE["yahoo_fails"] += 1
        if src == "screener":
            sd = fetch_screener_series(c["url"])
            if len(sd) >= 5:
                return sd, "line"
    return [], ""


def fmt_vol(v):
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if v >= div:
            return f"{v / div:.1f}{suf}"
    return f"{v:.0f}"


def make_grid_png(batch):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter
    from io import BytesIO

    BG, GRID, TXT = "#131722", "#2a2e39", "#d1d4dc"       # TradingView dark theme
    UP, DOWN, BLUE = "#26a69a", "#ef5350", "#2962ff"
    cols = 1 if CHART_PER_IMAGE == 1 else 2
    rows = (len(batch) + cols - 1) // cols
    fig = plt.figure(figsize=(12 if cols == 2 else 8, (5.2 if cols == 2 else 6.5) * rows))
    fig.patch.set_facecolor(BG)
    outer = fig.add_gridspec(rows, cols, hspace=0.30, wspace=0.28)
    for idx, (name, cd, kind) in enumerate(batch):
        r, cc = divmod(idx, cols)
        inner = outer[r, cc].subgridspec(2, 1, height_ratios=[3.4, 1], hspace=0.04)
        ax = fig.add_subplot(inner[0])
        axv = fig.add_subplot(inner[1], sharex=ax)
        n = len(cd)
        dates = [x[0] for x in cd]
        if kind == "candle":
            opens, highs = [x[1] for x in cd], [x[2] for x in cd]
            lows, closes, vols = [x[3] for x in cd], [x[4] for x in cd], [x[5] for x in cd]
            colors = [UP if closes[i] >= opens[i] else DOWN for i in range(n)]
            lo, hi = min(lows), max(highs)
            min_body = ((hi - lo) or max(hi * 0.02, 0.01)) * 0.006   # flat candles still show as a thin line
            for i in range(n):
                ax.vlines(i, lows[i], highs[i], color=colors[i], linewidth=1.2)
                body = max(abs(closes[i] - opens[i]), min_body)
                ax.bar(i, body, bottom=(opens[i] + closes[i]) / 2 - body / 2, width=0.7, color=colors[i])
            prev = closes[-2] if n > 1 else opens[-1]
            chg = (closes[-1] / prev - 1) * 100
            ohlc = (f"O {opens[-1]:,.2f}  H {highs[-1]:,.2f}  L {lows[-1]:,.2f}  C {closes[-1]:,.2f}"
                    f"  {chg:+.2f}%")
            tag_col = UP if closes[-1] >= prev else DOWN
        else:
            closes, vols = [x[1] for x in cd], [x[2] for x in cd]
            colors = [UP if closes[i] >= (closes[i - 1] if i else closes[0]) else DOWN for i in range(n)]
            ax.plot(range(n), closes, color=BLUE, linewidth=2)
            ax.fill_between(range(n), closes, min(closes), color=BLUE, alpha=0.12)
            lo, hi = min(closes), max(closes)
            chg = (closes[-1] / closes[0] - 1) * 100
            ohlc = f"C {closes[-1]:,.2f}  {chg:+.2f}% (30d)  · close-only line"
            tag_col = UP if chg >= 0 else DOWN
        rng = (hi - lo) or max(hi * 0.02, 0.01)
        ax.set_ylim(lo - rng * 0.06, hi + rng * 0.30)
        ax.set_xlim(-1, n + 1.5)
        last = closes[-1]
        ax.axhline(last, color=tag_col, linestyle=":", linewidth=0.9, alpha=0.9)
        ax.text(1.0, last, f" {last:,.2f} ", transform=ax.get_yaxis_transform(), ha="left", va="center",
                color="white", fontsize=9, fontweight="bold", clip_on=False,
                bbox=dict(facecolor=tag_col, edgecolor="none", boxstyle="square,pad=0.25"))
        ax.text(0.015, 0.975, f"{name[:30]}  ·  1D", transform=ax.transAxes, va="top",
                color=TXT, fontsize=13, fontweight="bold")
        ax.text(0.015, 0.905, ohlc, transform=ax.transAxes, va="top", color=tag_col, fontsize=9.5)

        axv.bar(range(n), vols, width=0.7, color=colors, alpha=0.55)
        avg = sum(vols) / n
        if avg > 0:
            axv.axhline(avg, color="#787b86", linestyle="--", linewidth=0.8)
            axv.text(0.015, 0.93, f"Vol {fmt_vol(vols[-1])}  ({vols[-1] / avg:.1f}x avg)",
                     transform=axv.transAxes, va="top", fontsize=9, color=TXT)
        axv.yaxis.set_major_formatter(FuncFormatter(lambda y, _: fmt_vol(y)))
        xt = sorted({0, n // 3, (2 * n) // 3, n - 1})
        axv.set_xticks(xt)
        axv.set_xticklabels([dates[i].strftime("%d %b") for i in xt])
        for a_ in (ax, axv):
            a_.set_facecolor(BG)
            a_.grid(color=GRID, linewidth=0.6)
            a_.yaxis.tick_right()
            a_.tick_params(colors=TXT, labelsize=9)
            for sp in a_.spines.values():
                sp.set_color(GRID)
        ax.tick_params(axis="x", labelbottom=False)
    fig.subplots_adjust(left=0.03, right=0.93, top=0.97, bottom=0.04)
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=100, facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


def send_photo(chat, png, caption):
    b = "----ffbot" + str(int(time.time() * 1000))
    parts = []
    for k, v in (("chat_id", chat), ("caption", caption)):
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append((f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                  f'Content-Type: image/png\r\n\r\n').encode() + png + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/sendPhoto", data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    urllib.request.urlopen(req, timeout=60)


def send_charts(companies):
    picked = companies[:CHART_MAX]
    if "nse" in SOURCES:
        print("Downloading NSE daily data...")
        NSE_DATA.update(load_nse(picked))
        print(f"NSE data found for {len(NSE_DATA)} symbols")
    data, missing = [], []
    stats = {}                       # url -> day's move and volume multiple, for the app's Stocks tab
    for c in picked:
        cd, kind = get_series(c)
        print(f"{c['name']}: {kind or 'no data'}")
        if cd:
            data.append((c["name"], cd, kind))
            stats[c["url"]] = series_stats(cd, kind)
        else:
            missing.append(c)
    if missing:                      # one more try for the ones that failed, after a pause
        print(f"Retrying {len(missing)} companies in 45s")
        time.sleep(45)
        ERRS.clear()
        still = []
        for c in missing:
            cd, kind = get_series(c)
            print(f"{c['name']} (retry): {kind or 'no data'}")
            if cd:
                data.append((c["name"], cd, kind))
                stats[c["url"]] = series_stats(cd, kind)
            else:
                still.append(c)
        missing = still
    order = {c["name"]: i for i, c in enumerate(picked)}
    data.sort(key=lambda x: order.get(x[0], 0))
    missing = [c["name"] for c in missing]
    batches = [data[i:i + CHART_PER_IMAGE] for i in range(0, len(data), CHART_PER_IMAGE)]
    chats = [c.strip() for c in CHAT_ID.split(",") if c.strip()]
    for n, batch in enumerate(batches, 1):
        if not (TELEGRAM_ON or DRY_RUN):
            continue        # the chart images only go to Telegram; the day's move and volume above are kept
        png = make_grid_png(batch)
        caption = f"📈 Daily candles · last 30 days ({n}/{len(batches)})"
        if DRY_RUN:
            with open(f"charts_{n}.png", "wb") as f:
                f.write(png)
            continue
        for chat in chats:
            try:
                send_photo(chat, png, caption)
            except Exception as e:
                print(f"Chart failed for {chat}: {e}")
                send(f"⚠️ Chart upload failed: {html.escape(str(e))}")
        time.sleep(1.5)
    notes = []
    lines = [nm for nm, _, k in data if k == "line"]
    if lines:
        notes.append("Close-only line chart (no candle data): " + ", ".join(html.escape(m) for m in lines))
    if len(companies) > CHART_MAX:
        notes.append(f"Charts shown for the first {CHART_MAX} of {len(companies)} companies.")
    if missing:
        notes.append("No chart data for: " + ", ".join(html.escape(m) for m in missing))
        if ERRS:
            notes.append("Why: " + "; ".join(f"{k} - {html.escape(v)}" for k, v in ERRS.items()))
    if notes:
        send("<i>" + "\n".join(notes) + "</i>")
    return stats


def series_stats(cd, kind):
    """
    The last completed session: its move, how heavy its volume was, and the series for the chart.

    Every figure here describes the last session in the data, not today - the screen runs before the
    market opens - so the session's own date goes out with them and the app says which day it means.
    """
    closes = [x[4] for x in cd] if kind == "candle" else [x[1] for x in cd]
    vols = [x[5] for x in cd] if kind == "candle" else [x[2] for x in cd]
    out = {"chart": chart_series(cd, kind)}
    try:
        out["as_of"] = cd[-1][0].strftime("%Y-%m-%d")
    except (IndexError, AttributeError):
        pass
    if len(closes) >= 2 and closes[-2]:
        out["change_pct"] = round((closes[-1] / closes[-2] - 1) * 100, 2)
    # the day being measured is left out of its own average, which would otherwise flatten the spike
    earlier = vols[:-1]
    avg = (sum(earlier) / len(earlier)) if earlier else 0
    if avg > 0:
        out["volume_x"] = round(vols[-1] / avg, 1)
        out["volume_days"] = len(earlier)
    return out


def chart_series(cd, kind):
    """
    The last APP_BARS days as numbers, for the app to draw the same chart the Telegram picture shows.

    Numbers, not a picture: an SVG drawn in the app stays sharp, costs no bandwidth and needs no
    image files committed to the repo. Candles keep open/high/low/close; a close-only source keeps
    just the closes, and the app draws a line for those, exactly as the Telegram chart does.
    """
    rows = cd[-APP_BARS:]
    if len(rows) < 5:
        return None
    if kind == "candle":
        return {"kind": "candle",
                "bars": [[round(r[1], 2), round(r[2], 2), round(r[3], 2), round(r[4], 2)] for r in rows]}
    return {"kind": "line", "closes": [round(r[1], 2) for r in rows]}


def ago(day, today):
    gap = (today - day).days
    return "today" if gap <= 0 else "yesterday" if gap == 1 else f"{gap}d ago"


def headline_for(c, today):
    """The one piece of news that might explain the move: a media story first, else a real filing."""
    media = (c.get("media") or [None])[0]
    if media:
        return {"headline": media["title"], "source": media.get("source") or "News",
                "ago": ago(media["date"], today), "url": media.get("url")}
    kind, val = news_for(c, today)
    if kind == "items":
        n = val[0]
        return {"headline": n["title"], "source": "Exchange filing",
                "ago": ago(n["date"], today), "url": n.get("url")}
    return None


def merge_days(rows, today):
    """
    Today's companies folded into the days already in APP_FILE, newest day first.

    The bot only alerts on companies it did not see last time, so each day's list is short and a day
    not looked at is a day lost unless the file remembers it. Today replaces any entry already held
    for the same date, because a run writes this file two or three times. Older days keep their
    figures but lose their charts, which is where nearly all of the size is.
    """
    stamp = today.isoformat()
    try:
        with open(APP_FILE, encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        previous = {}
    saved = previous.get("days") if isinstance(previous, dict) else None
    if not saved and isinstance(previous, dict) and previous.get("new"):
        # a file written before the history existed holds just its own day's list: keep it as a day
        # rather than drop it. Skipping it is how the 13 Dec list was lost when the history began.
        when = str(previous.get("updated") or "")[:10]
        saved = [{"date": when, "new": previous["new"]}] if len(when) == 10 else []
    saved = saved or []
    older = [day for day in saved if isinstance(day, dict) and day.get("date") and day["date"] != stamp]
    older.sort(key=lambda day: day["date"], reverse=True)
    trimmed = [{"date": day["date"],
                "new": [{k: v for k, v in row.items() if k != "chart"} for row in (day.get("new") or [])]}
               for day in older[:max(0, APP_DAYS - 1)]]
    return [{"date": stamp, "new": rows}] + trimmed


def write_app_state(title, shown, total, today, extras=None):
    """
    Write screener_state.json, which the ForexPulse app reads for its Stocks tab.

    The same companies as the Telegram message, in the same order, with the figures the app shows:
    price, the day's move, how heavy the volume was, the last 30 days of price for its chart, and
    the news that might explain it. A company with nothing written about it is saved without news,
    so the app can say so plainly instead of leaving a gap. The chart is only there for companies
    the charting step reached, so the app must cope with it missing.
    Never fatal: a failure here must not cost you the alert itself.
    """
    extras = extras or {}
    rows = []
    for c in shown[:MAX_SHOW]:
        extra = extras.get(c["url"], {})
        rows.append({
            "ticker": symbol_of(c["url"]) or c["name"][:12],
            "name": c["name"],
            "url": c["url"],
            "price": cmp_of(c),
            "change_pct": extra.get("change_pct"),
            "volume_x": extra.get("volume_x"),
            "volume_days": extra.get("volume_days"),
            "as_of": extra.get("as_of"),
            "high_52w": c.get("high"),
            "chart": extra.get("chart"),
            "news": headline_for(c, today),
        })
    payload = {"updated": datetime.now(IST).isoformat(timespec="seconds"),
               "date": today.strftime("%d %b %Y"),
               "screen": title or "Screener",
               "total": total,
               "new": rows,                        # today alone, for an app build that predates `days`
               "days": merge_days(rows, today)}    # today and the days before it, newest first
    try:
        with open(APP_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, ensure_ascii=False)
        print(f"Wrote {APP_FILE}: {len(rows)} companies")
    except Exception as e:
        print(f"Could not write {APP_FILE}: {e}")


def refresh_due(today, baseline):
    """True when the refresh weekday has come round since the last full list.
    Fires on that weekday itself, or on the next run after it if there was no run that day."""
    if REFRESH_DAY not in WEEKDAYS:
        return False
    try:
        last_full = datetime.strptime(baseline, "%Y-%m-%d").date()
    except ValueError:
        return False
    target = WEEKDAYS.index(REFRESH_DAY)
    last_refresh_day = today - timedelta(days=(today.weekday() - target) % 7)
    return last_full < last_refresh_day


def load_state():
    """Saved state from the previous run: {'companies': {url: name}, 'baseline': 'YYYY-MM-DD'} or None."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        st["companies"]
        return st
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_state(companies, baseline):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"updated": datetime.now(IST).isoformat(timespec="seconds"),
                   "baseline": baseline,
                   "companies": {c["url"]: c["name"] for c in companies}}, f, indent=1, ensure_ascii=False)


def main():
    today = datetime.now(IST).date()
    try:
        title, companies = fetch_all()
    except Exception as e:
        send(f"⚠️ Screener bot error: {html.escape(str(e))}")
        raise
    print(f"Fetched {len(companies)} companies from the screen")
    if not companies:                # do not touch the saved list when the screen came back empty
        send(f"📊 <b>{html.escape(title or 'Screener')}</b>\nNo companies matched on {today.strftime('%d %b %Y')}.")
        return

    state = load_state() if ONLY_NEW else None
    prev = state["companies"] if state else None
    baseline = (state or {}).get("baseline") or today.isoformat()   # day of the last full list
    refresh = prev is not None and refresh_due(today, baseline)
    fresh = {c["url"] for c in companies if prev is not None and c["url"] not in prev}
    if prev is None or refresh:      # first run, or time for a full refresh: show everything
        shown, new_baseline = companies, today.isoformat()
    else:
        shown, new_baseline = [c for c in companies if c["url"] not in prev], baseline
    mode = "first run" if prev is None else ("full refresh" if refresh else "only new")
    print(f"Mode: {mode} | showing {len(shown)} of {len(companies)} (previous list: {'none' if prev is None else len(prev)})")

    if not shown:
        if SEND_EMPTY:
            send(f"📊 <b>{html.escape(title or 'Screener')}</b>\n"
                 f"No new companies today · {len(companies)} still on the screen.")
        write_app_state(title, [], len(companies), today)   # the app should say "nothing new today"
        save_state(companies, new_baseline)
        return
    if SHOW_52W or SHOW_NEWS or SHOW_MEDIA:
        try:
            enrich_52w(shown)
        except Exception as e:
            print(f"52-week data skipped: {e}")
    delivered = send(build_message(title, shown, today, total=len(companies),
                                   is_new=prev is not None and not refresh, refresh=refresh, fresh=fresh))
    if delivered:
        save_state(companies, new_baseline)
    else:
        print("Telegram delivery failed - list not saved, so these companies are retried next run")

    # written now so the app has the list even if the chart step fails, then again with the
    # price move and volume multiple that building the charts works out along the way
    write_app_state(title, shown, len(companies), today)
    if CHARTS:
        try:
            stats = send_charts(shown)
            write_app_state(title, shown, len(companies), today, stats)
        except Exception as e:
            send(f"⚠️ Charts skipped: {html.escape(str(e))}")


if __name__ == "__main__":
    main()
