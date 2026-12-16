"""
Playbooks: the usual first reaction to each kind of release.

These are the rules of thumb a desk would apply before thinking any further. They go into the prompt
so the AI starts from the standard reaction and then says where this release departs from it, instead
of reasoning each one out from scratch and sometimes reasoning backwards.

A playbook is a starting point, never the answer: the prompt tells the model to say so when the data,
positioning or the market's own reaction argues against the usual pattern.
"""
import re

import assets

INFLATION = """INFLATION PLAYBOOK - the usual first reaction, which this release may or may not follow:
- CPI falls: usually positive for gold and for equities
- Core CPI falls: raises expectations of Fed rate cuts
- CPI rises: usually a stronger dollar
- Core CPI rises: Treasury yields higher, gold under pressure
Core matters more than headline, because the Fed targets core. Headline moves with energy and food,
so a headline fall caused by cheaper petrol says nothing new about oil - the oil price moved first and
the CPI is reporting it. Never read a falling headline CPI as a signal that oil demand is weak."""

JOBS = """JOBS PLAYBOOK - the usual first reaction, which this release may or may not follow:
- Payrolls beat, unemployment falls: yields and dollar higher, gold under pressure, equities mixed
  (growth helps earnings, but it also delays rate cuts)
- Payrolls miss, unemployment rises: yields and dollar lower, gold supported, equities rally only while
  the miss reads as slower growth rather than as a recession
- Wage growth is the inflation part of this release: hot wages act like hot inflation
A weak jobs number stops helping equities once the Fed is tightening into the weakness."""

CENTRAL_BANK = """CENTRAL BANK PLAYBOOK - the usual first reaction, which this decision may or may not follow:
- The rate decision itself is usually priced in; the statement wording, the projections and the press
  conference are what move markets
- More hikes or higher projections than expected: yields and dollar up, gold and Nasdaq down
- Cuts or a softer path than expected: yields and dollar down, gold and Nasdaq up
- Nasdaq is the most rate-sensitive of the four, because its valuation leans on future earnings"""

ENERGY = """ENERGY PLAYBOOK - the usual first reaction, which this release may or may not follow:
- Crude inventories build more than forecast: bearish oil; a bigger draw than forecast: bullish oil
- Supply and geopolitics usually outrank demand in the short term
- Oil feeds through to headline inflation with a lag, so a large oil move is tomorrow's CPI story"""

GROWTH = """GROWTH PLAYBOOK - the usual first reaction, which this release may or may not follow:
- Strong growth data (GDP, retail sales, ISM or PMI above 50 and rising, durable goods): equities up,
  yields and dollar up, gold down - unless it is strong enough to mean another hike, which then hits equities too
- Weak growth data: equities down, yields and dollar down, gold up on safe-haven and rate-cut hopes
- Oil follows the demand read: strong growth is bullish oil, weak growth bearish
The survey releases (ISM, PMI, consumer confidence) move markets mainly when they cross a round level
such as 50, or reverse a trend. A small change in an already-weak survey is noise."""

HOUSING = """HOUSING PLAYBOOK - the usual first reaction, which this release may or may not follow:
- Housing is the clearest read on how much the current level of rates is biting, so it matters most
  when the market is arguing about the next Fed move
- Weak housing data: rate-cut expectations rise, yields and dollar soften, gold supported
- Housing moves equities only through the rates channel; the direct effect on Nasdaq is small"""
if not assets.NASDAQ:       # Nasdaq switched off (assets.py): the playbooks name only the markets followed
    CENTRAL_BANK = (CENTRAL_BANK.replace("gold and Nasdaq down", "gold down").replace("gold and Nasdaq up", "gold up")
                    .replace("\n- Nasdaq is the most rate-sensitive of the four, because its valuation leans on future earnings", ""))
    HOUSING = HOUSING.replace("; the direct effect on Nasdaq is small", "")

TRADE = """TRADE AND TARIFF PLAYBOOK - the usual first reaction, which this release may or may not follow:
- New or higher tariffs: inflationary, so yields up and gold up, while equities fall on margin and growth fears
- Tariff relief or a deal: the reverse, with equities the biggest beneficiary
- Tariffs cut both ways for the dollar: higher inflation argues for a firmer dollar, weaker growth for a softer one,
  so watch which one the bond market is pricing
- Oil falls on anything that threatens global trade volumes"""

GEOPOLITICS = """GEOPOLITICAL PLAYBOOK - the usual first reaction, which this event may or may not follow:
- Conflict, attacks or sanctions involving an oil producer or a shipping route: oil up, gold up, equities down,
  dollar up as a haven
- De-escalation or peace talks: the risk premium comes out, so oil and gold fall and equities rally
- The first move is usually the largest; a risk premium fades within days unless supply is actually disrupted
- Size the reaction by what is physically at risk, not by the headline's tone"""

PLAYBOOKS = [
    (re.compile(r"\bcpi\b|consumer price|\bppi\b|producer price|\bpce\b|inflation", re.I), INFLATION),
    (re.compile(r"payroll|\bnfp\b|unemployment|jobless|claims|average hourly|employment change|"
                r"\badp\b|job openings|jolts|challenger", re.I), JOBS),
    (re.compile(r"fomc|federal funds|interest rate|rate decision|rate statement|press conference|"
                r"\becb\b|\bboe\b|\bboj\b|monetary policy|\bpowell\b|minutes", re.I), CENTRAL_BANK),
    (re.compile(r"crude|oil invent|natural gas|\beia\b|\bopec\b|gasoline", re.I), ENERGY),
    (re.compile(r"\bgdp\b|retail sales|\bism\b|\bpmi\b|durable goods|industrial production|factory orders|"
                r"consumer confidence|consumer sentiment|empire state|philly fed", re.I), GROWTH),
    (re.compile(r"housing|building permits|home sales|mortgage|construction spending", re.I), HOUSING),
    (re.compile(r"tariff|trade balance|trade deficit|import price|export price|customs|trade deal", re.I), TRADE),
    (re.compile(r"war|attack|strike|missile|invasion|sanction|ceasefire|peace talks|hormuz|"
                r"terror|coup|escalat|retaliat", re.I), GEOPOLITICS),
]


def for_events(events):
    """The playbooks that apply to this release group, joined, with no repeats. Empty when none match."""
    titles = " ".join(event.get("title", "") for event in events)
    matched = [text for pattern, text in PLAYBOOKS if pattern.search(titles)]
    return "\n\n".join(matched)


# Inflation, jobs and the central bank: the three that reshape a week on their own. Taken from the
# patterns above rather than written out a second time, so the two lists cannot drift apart.
RESHAPES_THE_WEEK = [PLAYBOOKS[0][0], PLAYBOOKS[1][0], PLAYBOOKS[2][0]]


def is_major(events):
    """True when a release group is big enough that the week's view should be written again."""
    titles = " ".join(event.get("title", "") for event in events)
    return any(pattern.search(titles) for pattern in RESHAPES_THE_WEEK)
