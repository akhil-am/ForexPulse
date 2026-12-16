"""Small price chart (% change over the last hours) for Gold, Nasdaq, Oil and the Dollar."""
from datetime import timedelta
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import yfinance as yf  # noqa: E402

import assets  # noqa: E402

PLOT = {name: sym for name, sym in {"Gold": "GC=F", "Nasdaq": "NQ=F", "Oil (WTI)": "CL=F", "DXY": "DX-Y.NYB"}.items()
        if assets.on(name)}
IST = ZoneInfo("Asia/Kolkata")


def make_chart(mark=None, hours=6, path="chart.png", title="% change, last 6h (IST)"):
    """Draw normalised lines for the four assets; a dashed line marks the event time. Returns the file path."""
    fig, ax = plt.subplots(figsize=(7, 4), dpi=130)
    drawn = 0
    for name, sym in PLOT.items():
        try:
            s = yf.Ticker(sym).history(period="2d", interval="5m")["Close"].dropna()
            if s.empty:
                continue
            w = s[s.index >= s.index[-1] - timedelta(hours=hours)]
            ax.plot(w.index, (w / w.iloc[0] - 1) * 100, label=name, linewidth=1.8)
            drawn += 1
        except Exception:
            continue
    if not drawn:
        raise RuntimeError("no price data for chart")
    if mark is not None:
        ax.axvline(mark, linestyle="--", color="gray", linewidth=1)
    ax.axhline(0, color="gray", linewidth=0.6)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=IST))
    ax.set_title(title, fontsize=10)
    ax.set_ylabel("%")
    ax.legend(fontsize=8, loc="best")
    ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path
