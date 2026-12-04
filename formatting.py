"""
Telegram message layout.

Alerts use Telegram's HTML mode for bold headings. Every piece of dynamic text is escaped here, and each tag pair stays on one
line, so long messages can be split safely between lines. If Telegram ever rejects a layout, the sender falls back to plain text.
"""
import re
from html import escape, unescape

LABELS = {"Gold": "Gold", "Nasdaq": "Nasdaq", "Oil (WTI)": "Oil", "DXY": "Dollar (DXY)", "US10Y": "10Y yield"}
ARROWS = {"above forecast": "▲", "below forecast": "▼", "in line": "＝"}
BRIEF_HEADINGS = {"EXPECTATIONS": "What the market expects", "HOT": "If hotter than forecast", "IN LINE": "If in line",
                  "COOL": "If cooler than forecast", "HISTORY": "History", "RISK": "Risk"}


def esc(x):
    return escape(str(x), quote=False)


def to_plain(html_text):
    """Remove tags and entities (used for the plain-text fallback)."""
    return unescape(re.sub(r"</?(b|i|u|code)>", "", html_text))


def compose(*parts):
    """Join non-empty message parts with a blank line between them."""
    return "\n\n".join(p for p in parts if p)


def when_label(dt):
    """'06 Nov · 7:00 PM IST' for an IST datetime."""
    return f"{dt:%d %b} · {dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'} IST"


def header(icon, label, subject, dt=None):
    line = f"{icon} <b>{esc(label)}</b> · {esc(subject)}"
    return line + (f"\n🗓 {esc(when_label(dt))}" if dt else "")


def event_block(title, country, forecast, previous, actual=None, surprise=None, star="", pending=False):
    """Two lines per event: the name, then the numbers. The arrow shows actual versus forecast."""
    name = title if country == "USD" else f"{title} ({country})"
    fc, pv = forecast or "n/a", previous or "n/a"
    if pending:
        return f"⏳ <b>{esc(name)}</b>\n   Actual pending · Forecast {esc(fc)} · Previous {esc(pv)}"
    if actual is None:
        return f"• <b>{esc(name)}</b>\n   Forecast {esc(fc)} · Previous {esc(pv)}"
    arrow = ARROWS.get(surprise, "•")
    return f"{arrow} <b>{esc(name)}</b>\n   Actual <b>{esc(actual)}</b>{esc(star)} · Forecast {esc(fc)} · Previous {esc(pv)}"


def _level(name, x):
    if name in ("Gold", "Nasdaq"):
        return f"{x:,.0f}"
    if name == "US10Y":
        return f"{x:.3f}%"
    return f"{x:,.2f}"


def price_block(snap, order, title, move_key):
    """Prices with an arrow for the move. move_key: 'since_event_pct' (since the news) or 'chg_24h_pct'."""
    rows = []
    for name in order:
        d = snap.get(name)
        if not d or "error" in d:
            continue
        label, level = LABELS.get(name, name), _level(name, d["now"])
        move = None if d.get("backup") else d.get(move_key)
        if d.get("backup"):
            rows.append(f"{label}  {level}  (backup quote)")
        elif move is None:
            rows.append(f"{label}  {level}")
        else:
            unit = d.get("unit", "%")
            arrow = "▲" if move > 0 else "▼" if move < 0 else "▬"
            rows.append(f"{label}  {level}   {arrow} {abs(move):.1f}{unit}" if unit == "bp" else f"{label}  {level}   {arrow} {abs(move):.2f}{unit}")
    return f"<b>{esc(title)}</b>\n" + "\n".join(esc(r) for r in rows) if rows else ""


def render_brief(text):
    """Pre-release brief: known headings become bold, everything else is escaped plain text."""
    out = []
    for line in (text or "").strip().split("\n"):
        m = re.match(r"^\W*(EXPECTATIONS|HOT|IN LINE|COOL|HISTORY|RISK)\W*(?::\s*(.*))?$", line.strip(), re.I)
        if m:
            if out:
                out.append("")          # blank line before every heading except the first
            out.append(f"<b>{esc(BRIEF_HEADINGS[m.group(1).upper()])}</b>")
            if m.group(2):
                out.append(esc(m.group(2)))
        else:
            out.append(esc(line))
    return "\n".join(out)
