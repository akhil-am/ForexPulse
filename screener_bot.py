"""Screener.in -> Telegram bot.

Opens your saved Screener screen, reads the result table and sends only the
companies that are NEW since the last run (with 52-week high), followed by
TradingView-style 30-day daily candle charts with volume. Every Sunday it
sends the full list again.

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
ONLY_NEW = os.environ.get("ONLY_NEW", "1") == "1"     # after the first run, send only companies not seen last time
SEND_EMPTY = os.environ.get("SEND_EMPTY", "1") == "1"  # send a short note when nothing is new
REFRESH_DAY = os.environ.get("REFRESH_DAY", "sunday").strip().lower()  # weekday for the full list: sunday, monday... or off
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
STATE_FILE = os.environ.get("STATE_FILE", "screener_seen.json")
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
            if bits:
                out.append(" · ".join(bits))
        else:
            for k in range(0, len(parts), 3):          # three facts per line
                out.append(" · ".join(parts[k:k + 3]))
            w = week52_text(c)
            if w:
                out.append(w)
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
    """Optional source: last ~30 days of daily candles + volume from Yahoo Finance."""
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


def company_info(url):
    """Fetch a company page once: chart ids + 52-week high/low."""
    if url in INFO:
        return INFO[url]
    info = {"ids": [], "high": None, "low": None}
    try:
        page, _ = get(url)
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
        c["high"], c["low"] = info["high"], info["low"]


def cmp_of(c):
    for h, v in c["cols"]:
        if h.upper().startswith("CMP"):
            try:
                return float(v.replace(",", ""))
            except ValueError:
                return None
    return None


def fetch_screener_series(url):
    """Daily close + volume from Screener's own chart data (works from GitHub)."""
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
        if
