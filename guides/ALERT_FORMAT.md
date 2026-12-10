# Alert format

## What the AI returns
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
`parse_conclusion` splits the answer. `render_conclusion` turns it into one card per asset (red = bearish, green = bullish, yellow = neutral) followed by the story, outlook, what changed, confidence and what to watch. If the AI ignores the format, its raw text is sent (escaped) so an alert is never blank. `parse_bias` derives `up`, `down` or `flat` per asset from the labels and stores it for grading; a qualifier before "bias" (for example "Geopolitical bullish bias") is allowed.

Pre-release briefs are free text with fixed headings (what the market expects, if hotter, if in line, if cooler, history, risk), formatted by `formatting.render_brief`.

## Telegram layout (`formatting.py`)
Messages use Telegram's HTML mode: a bold header with an icon and the release time in IST, one block per event, a markets block, the conclusion and a "Data" line naming the sources used.

| Message | Header |
|---|---|
| Pre-release brief | ⏰ PRE-RELEASE |
| Post-release alert | 📊 RELEASED |
| Delayed analysis (AI was down) | 🧠 ANALYSIS (delayed) |
| Late actual | 🔔 UPDATE |
| Breaking news | 🚨 BREAKING n/10 |
| Price shock | ⚡ PRICE SHOCK |

For a Fed decision the released alert carries a **STATEMENT EDITS** block above the conclusion (`fed_statement.py`): the sentences the FOMC changed, added or dropped against the previous statement, with new wording in `[brackets]` and the replaced wording after `was:`. The same edits go into the prompt, so the conclusion can call them hawkish or dovish. The block is absent when there is no stored previous statement, nothing changed, or the Fed site could not be read.

Event blocks show forecast, previous and actual with ▲ above forecast, ▼ below forecast or ＝ in line. An actual found by web search carries `*`. Every piece of dynamic text goes through `fmt.esc`.

## Changing the format
Edit `BIAS_INSTR`, `CONC_KEYS`, `CARDS`, `EXTRAS` and `render_conclusion` together. Layout changes belong in `formatting.py`. Never remove the bias labels: grading depends on them.
