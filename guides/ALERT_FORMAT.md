# Alert format

Gemini must answer with exactly nine lines (see `bot_memory.BIAS_INSTR`):
```
NASDAQ: <Bearish|Bullish|Neutral> bias - <reason>
GOLD: ...
OIL: ...
DOLLAR: ...   (US dollar index DXY, mention the 10Y yield)
STORY: <3-4 sentences>
OUTLOOK: <1-7 day view>
CHANGED: <what differs from the last similar alert>
CONFIDENCE: <Low|Medium|High> - <reason>
WATCH: <what to watch next, what would flip the view>
```
`parse_conclusion` splits it; `render_conclusion` turns it into the Telegram card layout (red = bearish, green = bullish, yellow = neutral) ending with "Macro interpretation, not financial advice." If Gemini ignores the format, the raw text is sent instead.

`parse_bias` derives `up/down/flat` per asset from the labels and stores it for grading. A qualifier before "bias" (for example "Geopolitical bullish bias") is allowed.

## Telegram message layout
```
RELEASED | <names> | <date time> IST
- <event> (USD): ACTUAL x | forecast y | previous z | above forecast
<core prices with moves since release>

MY CONCLUSION RIGHT NOW
<cards, story, outlook, changed, confidence, watch>

Data: <providers actually used, with as-of dates>
```
Actuals found by web search carry `*`. Pre-release briefs are free text (scenarios), not cards.

## Changing the format
Edit `BIAS_INSTR`, `CONC_KEYS`, `CARDS`, `EXTRAS` and the renderer together, then update the tests in `tests/test_grouping_offline.py`. Never remove the bias labels: grading depends on them.
