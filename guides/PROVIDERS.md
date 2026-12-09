# Data providers

All providers subclass `providers.base.Provider` and are registered in `providers/hub.py`. Each call is recorded per endpoint, so the dashboard shows exactly what works.

| Provider | Key | Used for | Notes |
|---|---|---|---|
| Yahoo Finance | none | Prices, intraday moves | Via `yfinance`; unofficial, can break |
| FRED | `FRED_API_KEY` | Yields, real yield, curve, Fed funds, CPI, PCE, jobs, GDP, claims, stress indices | Official; cached in snapshot |
| CFTC COT | none (optional `CFTC_APP_TOKEN`) | Gold, WTI, Nasdaq-100 mini positioning | Socrata datasets; schema checked before use |
| GDELT | none | Global news, classification, tone and volume trends | One request per 5.5 s; articles are not stored |
| Twelve Data | `TWELVEDATA_API_KEY` | Gold spot and QQQ cross-check, 30-day gold history | Free plan: few credits per minute, indices usually paid |
| Finnhub | `FINNHUB_API_KEY` | News, company news, earnings calendar, QQQ quote | Economic calendar is usually premium |
| Financial Modeling Prep | `FMP_API_KEY` | Earnings calendar, quote | Constituents and economic calendar plan-dependent |
| EIA | `EIA_API_KEY` | Crude, Cushing, gasoline, distillate stocks, production, refinery use | 403 means a bad key |

## Official actuals (not a provider)
`actuals.py` reads the U.S. Bureau of Labor Statistics public API for Non-Farm Employment Change, Unemployment Rate, Average Hourly Earnings m/m and CPI / Core CPI (m/m and y/y). No key is needed; the optional `BLS_API_KEY` raises the daily limit. The order for an actual is: calendar feed, then BLS, then a Gemini web search (the only source marked with `*` in alerts). A number is used only when BLS already holds the release's reference month; implausible values are rejected.

## Behaviour contract
- Missing key -> status API KEY REQUIRED, no calls made.
- 401 or rejected key -> FAILED (auth). 402/403 on a plan-limited endpoint -> UNAVAILABLE (plan) for that endpoint only. 429 or timeout -> FAILED (rate/timeout).
- Values outside a plausible range, or a changed schema, are rejected (UNAVAILABLE/schema). Nothing is guessed.
- Cross-checks: Yahoo gold futures vs Twelve Data spot (warns above 2% apart); Nasdaq futures vs QQQ.
- Mode shown on the dashboard: live (data under 15 min old), delayed, historical (official periodic releases).

## Storage and terms
Public-domain data (FRED, CFTC, EIA, GDELT trend numbers) may be cached in `data_snapshot.json`. Commercial feeds (Twelve Data, Finnhub, FMP) must not be written to the repo. Check each provider's current terms before changing this.

## Adding a provider
Use the `add-data-provider` skill (`.claude/skills/add-data-provider/SKILL.md`).
