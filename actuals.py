"""
Official actuals for the biggest US releases, straight from the U.S. Bureau of Labor Statistics public API.

Used when the calendar feed has no actual yet, before any web search. No key is needed (BLS_API_KEY is optional and raises the
daily limit). A number is returned only when the BLS series already contains the reference month of the release; otherwise the
answer is None ("not published yet"). Nothing is guessed, and an unexpected value is rejected rather than shown.
"""
import os

import requests

from botlog import get_logger

log = get_logger("actuals")

API_V1 = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
API_V2 = "https://api.bls.gov/publicAPI/v2/timeseries/data/"   # used when BLS_API_KEY is set

# ForexFactory event title -> (BLS series id, how the series becomes the number the calendar shows)
SERIES = {
    "Non-Farm Employment Change": ("CES0000000001", "change_k"),   # all employees, change in thousands
    "Unemployment Rate": ("LNS14000000", "level"),                  # percent
    "Average Hourly Earnings m/m": ("CES0500000003", "mom"),        # month-on-month percent
    "CPI m/m": ("CUSR0000SA0", "mom"),                              # seasonally adjusted index
    "Core CPI m/m": ("CUSR0000SA0L1E", "mom"),
    "CPI y/y": ("CUUR0000SA0", "yoy"),                              # not seasonally adjusted, year-on-year
    "Core CPI y/y": ("CUUR0000SA0L1E", "yoy"),
}
PLAUSIBLE = {"change_k": (-1500, 1500), "level": (0, 25), "mom": (-5, 5), "yoy": (-10, 30)}   # anything outside is rejected

_cache = {}   # year -> {series id: {(year, month): value}}; one request per run


def _previous_month(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def fetch_series(series_ids, year):
    """{series id: {(year, month): value}} covering `year` and the year before, or {} if BLS cannot answer."""
    payload = {"seriesid": list(series_ids), "startyear": str(year - 1), "endyear": str(year)}
    key = os.environ.get("BLS_API_KEY", "").strip()
    url = API_V1
    if key:
        payload["registrationkey"] = key
        url = API_V2
    try:
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as error:
        log.warning("BLS request failed: %s", str(error)[:120])
        return {}
    if body.get("status") != "REQUEST_SUCCEEDED":
        log.warning("BLS did not answer the request: %s", "; ".join(body.get("message", []))[:200])
        return {}

    result = {}
    for series in body.get("Results", {}).get("series", []):
        values = {}
        for point in series.get("data", []):
            period = point.get("period", "")
            if not period.startswith("M") or period == "M13":      # monthly points only (M13 is the annual average)
                continue
            try:
                values[(int(point["year"]), int(period[1:]))] = float(str(point["value"]).replace(",", ""))
            except (KeyError, ValueError):
                continue
        result[series.get("seriesID")] = values
    return result


def _all_series(year):
    if year not in _cache:
        data = fetch_series(sorted({series for series, _ in SERIES.values()}), year)
        if data:
            _cache[year] = data
        return data
    return _cache[year]


def _number(kind, values, reference):
    """The calendar-style number for the reference month, or None if the data is missing or implausible."""
    current = values.get(reference)
    if current is None:
        return None
    previous = values.get(_previous_month(*reference))
    if kind == "level":
        number = current
    elif kind == "change_k":
        number = None if previous is None else current - previous
    elif kind == "mom":
        number = None if not previous else (current / previous - 1) * 100
    else:   # yoy
        year_ago = values.get((reference[0] - 1, reference[1]))
        number = None if not year_ago else (current / year_ago - 1) * 100
    if number is None:
        return None
    low, high = PLAUSIBLE[kind]
    if not low <= number <= high:
        log.warning("BLS value %.2f for a %s release is outside the plausible range; ignored", number, kind)
        return None
    return f"{number:.0f}K" if kind == "change_k" else f"{number:.1f}%"


def official_actual(event):
    """The actual from BLS for a calendar event, or None if it is not covered or not published yet."""
    spec = SERIES.get(event.get("title"))
    if not spec:
        return None
    series_id, kind = spec
    release = event["_when"]
    reference = _previous_month(release.year, release.month)   # these reports describe the month before the release
    return _number(kind, _all_series(release.year).get(series_id) or {}, reference)
