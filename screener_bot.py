"""Screener.in -> Telegram bot.

Opens your saved Screener screen, reads the result table and sends the list
of companies to Telegram. Standard library only - nothing to install.

Secrets needed:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SCREEN_URL
Only for private screens:  SCREENER_EMAIL, SCREENER_PASSWORD
"""
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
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
MAX_COLS = int(os.environ.get("MAX_COLS", "4"))      # data columns per company
CHARTS = os.environ.get("CHARTS", "1") == "1"         # send 30-day candle charts
CHART_MAX = int(os.environ.get("CHART_MAX", "40"))    # max companies to chart
CHART_PER_IMAGE = int(os.environ.get("CHART_PER_IMAGE", "8"))  # charts per picture
CHART_SOURCE = os.environ.get("CHART_SOURCE", "screener")  # screener | auto | yahoo
REQ_GAP = float(os.environ.get("REQ_GAP", "3"))       # seconds between Screener requests
SHOW_52W = os.environ.get("SHOW_52W", "1") == "1"     # add 52-week high to the list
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


def build_message(title, companies, today):
    out = [
        f"📊 <b>{html.escape(title or 'Screener')}</b>",
        f"<i>{today.strftime('%A · %d %b %Y')}</i>",
        f"<b>{len(companies)}</b> companies matched",
        LINE,
        "",
    ]
    for i, c in enumerate(companies[:MAX_SHOW], 1):
        out.append(f"<b>{i}.</b> <a href=\"{html.escape(c['url'])}\">{html.escape(c['name'])}</a>")
        det = " · ".join(f"{html.escape(h)} {html.escape(v)}".strip() for h, v in c["cols"][:MAX_COLS])
        if det:
            out.append(det)
        hi = c.get("high")
        if hi:
            cmp_ = cmp_of(c)
            if cmp_ and cmp_ >= hi * 0.999:
                out.append(f"52W High {hi:,.2f} · at high 🔝")
            elif cmp_:
                out.append(f"52W High {hi:,.2f} · {(1 - cmp_ / hi) * 100:.1f}% below")
            else:
                out.append(f"52W High {hi:,.2f}")
        out.append("")
    if len(companies) > MAX_SHOW:
        out.append(f"<i>+{len(companies) - MAX_SHOW} more - open the screen to see all</i>")
        out.append("")
    out.append(LINE)
    return "\n".join(out)


def send(text):
    if DRY_RUN:
        print(text)
        return
    if not TOKEN or not CHAT_ID:
        sys.exit("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    for chat in [c.strip() for c in CHAT_ID.split(",") if c.strip()]:
        try:
            for c in chunks:
                data = urllib.parse.urlencode({
                    "chat_id": chat, "text": c, "parse_mode": "HTML",
                    "disable_web_page_preview": "true"}).encode()
                urllib.request.urlopen(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data, timeout=30)
        except Exception as e:
            print(f"Failed for {chat}: {e}")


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
    """Returns (data, kind): kind is 'candle' (Yahoo) or 'line' (Screener)."""
    if CHART_SOURCE in ("auto", "yahoo") and (CHART_SOURCE == "yahoo" or STATE["yahoo_fails"] < 3):
        sym = yahoo_symbol(c["url"])
        cd = fetch_candles(sym) if sym else []
        if len(cd) >= 5:
            STATE["yahoo_fails"] = 0
            return cd, "candle"
        STATE["yahoo_fails"] += 1
    if CHART_SOURCE in ("auto", "screener"):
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

    green, red = "#16a34a", "#dc2626"
    cols = 2
    rows = (len(batch) + cols - 1) // cols
    fig = plt.figure(figsize=(12, 5 * rows))
    outer = fig.add_gridspec(rows, cols, hspace=0.38, wspace=0.18)
    for idx, (name, cd, kind) in enumerate(batch):
        r, cc = divmod(idx, cols)
        inner = outer[r, cc].subgridspec(2, 1, height_ratios=[3, 1], hspace=0.06)
        ax = fig.add_subplot(inner[0])
        axv = fig.add_subplot(inner[1], sharex=ax)
        n = len(cd)
        if kind == "candle":
            dates = [x[0] for x in cd]
            closes = [x[4] for x in cd]
            vols = [x[5] for x in cd]
            colors = [green if c >= o else red for (_, o, h, l, c, v) in cd]
            for i, (d, o, h, l, c, v) in enumerate(cd):
                ax.vlines(i, l, h, color=colors[i], linewidth=1)
                ax.bar(i, max(abs(c - o), (h - l) * 0.01, 0.01), bottom=min(o, c), width=0.6, color=colors[i])
        else:
            dates = [x[0] for x in cd]
            closes = [x[1] for x in cd]
            vols = [x[2] for x in cd]
            colors = [green if closes[i] >= (closes[i - 1] if i else closes[0]) else red for i in range(n)]
            up = closes[-1] >= closes[0]
            ax.plot(range(n), closes, color=green if up else red, linewidth=2)
            ax.fill_between(range(n), closes, min(closes), color=green if up else red, alpha=0.12)
        last, first = closes[-1], closes[0]
        pct = (last / first - 1) * 100
        ax.set_title(f"{name[:24]}  {last:,.1f}  ({pct:+.1f}%)", fontsize=12, fontweight="bold",
                     color=green if pct >= 0 else red)
        ax.grid(alpha=0.25)
        ax.tick_params(axis="y", labelsize=9)
        ax.tick_params(axis="x", labelbottom=False)

        axv.bar(range(n), vols, width=0.6, color=colors, alpha=0.85)
        avg = sum(vols) / n
        if avg > 0:
            axv.axhline(avg, color="#6b7280", linestyle="--", linewidth=0.9)
            axv.text(0.01, 0.95, f"Vol {fmt_vol(vols[-1])}  ({vols[-1] / avg:.1f}x avg)",
                     transform=axv.transAxes, va="top", fontsize=9, color="#374151")
        axv.yaxis.set_major_formatter(FuncFormatter(lambda y, _: fmt_vol(y)))
        axv.tick_params(axis="y", labelsize=8)
        xt = sorted({0, n // 2, n - 1})
        axv.set_xticks(xt)
        axv.set_xticklabels([dates[i].strftime("%d %b") for i in xt], fontsize=9)
        axv.grid(alpha=0.2)
        for a_ in (ax, axv):
            for sp in ("top", "right"):
                a_.spines[sp].set_visible(False)
    fig.subplots_adjust(left=0.06, right=0.98, top=0.96, bottom=0.04)
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=100)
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
    data, missing = [], []
    for c in picked:
        cd, kind = get_series(c)
        print(f"{c['name']}: {kind or 'no data'}")
        if cd:
            data.append((c["name"], cd, kind))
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
            else:
                still.append(c)
        missing = still
    order = {c["name"]: i for i, c in enumerate(picked)}
    data.sort(key=lambda x: order.get(x[0], 0))
    missing = [c["name"] for c in missing]
    batches = [data[i:i + CHART_PER_IMAGE] for i in range(0, len(data), CHART_PER_IMAGE)]
    chats = [c.strip() for c in CHAT_ID.split(",") if c.strip()]
    for n, batch in enumerate(batches, 1):
        png = make_grid_png(batch)
        caption = f"📈 Daily charts · last 30 days ({n}/{len(batches)})"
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
    if len(companies) > CHART_MAX:
        notes.append(f"Charts shown for the first {CHART_MAX} of {len(companies)} companies.")
    if missing:
        notes.append("No chart data for: " + ", ".join(html.escape(m) for m in missing))
        if ERRS:
            notes.append("Why: " + "; ".join(f"{k} - {html.escape(v)}" for k, v in ERRS.items()))
    if notes:
        send("<i>" + "\n".join(notes) + "</i>")


def main():
    today = datetime.now(IST).date()
    try:
        title, companies = fetch_all()
    except Exception as e:
        send(f"⚠️ Screener bot error: {html.escape(str(e))}")
        raise
    if not companies:
        send(f"📊 <b>{html.escape(title or 'Screener')}</b>\nNo companies matched on {today.strftime('%d %b %Y')}.")
        return
    if SHOW_52W:
        try:
            enrich_52w(companies)
        except Exception as e:
            print(f"52-week data skipped: {e}")
    send(build_message(title, companies, today))
    if CHARTS:
        try:
            send_charts(companies)
        except Exception as e:
            send(f"⚠️ Charts skipped: {html.escape(str(e))}")


if __name__ == "__main__":
    main()
