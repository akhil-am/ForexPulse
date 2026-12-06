"""Logging shared by every entry point: timestamps, levels, and automatic masking of any API key that slips into a message."""
import logging
import os
import sys

_SECRET_VARIABLES = (
    "GEMINI_API_KEY", "FRED_API_KEY", "TWELVEDATA_API_KEY", "FINNHUB_API_KEY", "FMP_API_KEY", "EIA_API_KEY",
    "CFTC_APP_TOKEN", "TELEGRAM_BOT_TOKEN", "CRONJOB_API_KEY", "GH_DISPATCH_TOKEN", "GITHUB_TOKEN",
)
_NOISY_LIBRARIES = ("urllib3", "yfinance", "peewee", "matplotlib", "PIL")


def mask_secrets(text):
    """Replace the value of every configured secret with ***."""
    text = str(text)
    for name in _SECRET_VARIABLES:
        value = os.environ.get(name, "").strip()
        if len(value) >= 6:
            text = text.replace(value, "***")
    return text


class _MaskSecrets(logging.Filter):
    """Mask secrets in every log record before it is written."""

    def filter(self, record):
        record.msg, record.args = mask_secrets(record.getMessage()), ()
        return True


def get_logger(name="forexpulse"):
    """Return a logger; the first call configures output to stdout (what GitHub Actions shows)."""
    root = logging.getLogger()
    if not getattr(root, "_forexpulse_ready", False):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
        handler.addFilter(_MaskSecrets())
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        for library in _NOISY_LIBRARIES:
            logging.getLogger(library).setLevel(logging.WARNING)
        root._forexpulse_ready = True
    return logging.getLogger(name)
