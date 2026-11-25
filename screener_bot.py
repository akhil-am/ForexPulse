"""Screener.in -> Telegram bot.

Opens your saved Screener screen, reads the result table and sends the list
of companies to Telegram. Standard library only - nothing to install.

Secrets needed:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SCREEN_URL
Only for private screens:  SCREENER_EMAIL, SCREENER_PASSWORD
"""
import html
import http.cookiejar
import os
import re
import sys
import time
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
LINE = "━━━━━━━━━━━━━━━━━━"

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
opener.addheaders = [("User-Agent", UA), ("Accept-Language", "en-US,en;q=0.9")]


def get(url):
    with opener.open(url, timeout=40) as r:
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
    send(build_message(title, companies, today))


if __name__ == "__main__":
    main()
