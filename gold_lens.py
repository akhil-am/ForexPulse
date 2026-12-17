"""
B49: gold-centric triage - every development judged by what it can mean for gold.

Information is still collected broadly (feeds, calendar and queries are unchanged). What changes is the
judgement at the expensive step: the existing headline-scoring call also returns a compact gold verdict,

    "g":  "A" direct channel to gold, "B" indirect (through rates, the dollar, oil, risk...), "C" no credible
          material channel, "U" unsure
    "gs": 1-10, how much it can matter for gold's outlook - including when its channels pull both ways
    "ch": up to three transmission channels (CHANNELS below)
    "p":  a protected category (PROTECTED below), when it is one
    "x":  a few words, only when "g" is "C": why it cannot matter for gold

and decide() turns that into the value the monitor uses. Neutral is not irrelevant: a headline whose channels
cancel out still scores for its materiality.

B49.1 (review fixes): the ONLY verdict that may lower a headline is a high-confidence "irrelevant" (C, with its
reason, no channel, no protected category, a low "gs"), and then only when no protection applies: a protected-
keyword headline the any-market score rated material, or a material change (escalation, official, policy...) is
kept. A/B relevance never lowers anything: a lower gold score on a relevant headline is logged as "downgraded" and
the previous score is kept, so nothing gold-relevant is excluded or delayed (a 9 never becomes a 7 that waits for
the market). Missing, malformed or contradictory verdicts change nothing. "Unsure" keeps the higher score.

Configuration (repo variables, no code change needed):
    GOLD_SCORING   on (default) | off  - ask for the gold verdict at all; off = the B48 scoring prompt exactly
    GOLD_FILTER    shadow (default) | on | off - shadow: decide and log, change nothing; on: use the gold value
    GOLD_PROTECT   on (default) | off  - the protected-keyword safety net
    GOLD_DISCOVERY on (default) | off  - the gold-driver news queries (extra capacity only, never displacing B48's)

B49.2: production is the B48 scorer exactly, in every mode. The gold verdict comes from a separate, hourly,
gold-only shadow call (gold_shadow.py) and is only logged; GOLD_FILTER=on is not acted on until a production
design is approved. GOLD_SCORING switches that shadow call; it no longer touches the production prompt.
Every decision that matters is logged in gold_shadow.jsonl (7 days), with the headline, so exclusions and
rescues can be reviewed; low-on-both headlines are counted only.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botlog import get_logger

log = get_logger("gold_lens")


def _flag(name, default, allowed):
    value = (os.environ.get(name) or "").strip().lower() or default
    return value if value in allowed else default


SCORING = _flag("GOLD_SCORING", "on", ("on", "off")) == "on"
FILTER = _flag("GOLD_FILTER", "shadow", ("shadow", "on", "off")) if SCORING else "off"
PROTECT = _flag("GOLD_PROTECT", "on", ("on", "off")) == "on"
DISCOVERY = _flag("GOLD_DISCOVERY", "on", ("on", "off")) == "on"
VERSION = "b49.2"
CODES = ("A", "B", "C", "U")
# the scorer's change classes that make a development material (news_monitor.MATERIAL_CHANGES, B44)
MATERIAL_CHANGES = ("escalation", "de-escalation", "contradiction", "official", "figures", "policy")
SHADOW = Path("gold_shadow.jsonl")
SHADOW_DAYS = 7

CHANNELS = ("fed", "rates", "ry", "usd", "inf", "oil", "growth", "risk", "haven", "liq", "stress", "cb", "flows", "phys")
PROTECTED = ("mon", "macro", "fx", "energy", "geo", "fin", "gold")

# The safety net. Not proof of materiality - a match only keeps a headline the gold verdict would drop when the
# any-market score rated it material (the two judgements disagree on a protected subject: keep it, look later).
LEXICON = {
    "mon": r"\b(fed|fomc|powell|federal reserve|rate (cut|hike|decision)s?|interest rates?|ecb|lagarde|boj|bank of japan|"
           r"ueda|boe|bank of england|pboc|snb|rba|central banks?|monetary|quantitative|balance sheet)\b",
    "macro": r"\b(inflation|cpi|pce|ppi|payrolls?|nfp|jobs report|unemployment|jobless|gdp|recession|stagflation|"
             r"deficit|debt ceiling|shutdown|fiscal|stimulus|budget)\b",
    "fx": r"\b(treasur(y|ies)|bonds?|yields?|dollar|dxy|yen|yuan|renminbi|euro|currenc(y|ies)|forex|devaluation|"
          r"intervention|sovereign|downgrade)\b",
    "energy": r"\b(hormuz|opec\+?|oil|crude|brent|wti|tankers?|pipelines?|lng|refiner(y|ies)|energy|bab al-mandab|"
              r"red sea|suez|shipping)\b",
    "geo": r"\b(war|missiles?|strikes?|attacks?|invasion|troops|military|nuclear|ceasefire|truce|peace talks|"
           r"sanctions?|tariffs?|trade war|embargo|blockade|escalat\w*|nato|taiwan)\b",
    "fin": r"\b(bank runs?|banking|credit|liquidity|defaults?|bankrupt\w*|contagion|sell-?off|crash|plunges?|"
           r"volatility|vix|margin calls?|carry trade|bailout)\b",
    "gold": r"\b(gold|bullion|precious metals?|etfs?|reserves|comex|jewel(le)?ry)\b",
}
_LEX = {name: re.compile(pattern, re.I) for name, pattern in LEXICON.items()}


def protected_hit(title):
    """The first protected category whose words appear in the headline, or None."""
    for name, pattern in _LEX.items():
        if pattern.search(title or ""):
            return name
    return None


# ---------------------------------------------------------------- discovery (B49.1)
# Narrower than LEXICON: words that name a gold driver itself, not just a conflict or a market move. They decide
# (1) which headlines pass the keyword filter in addition to the B48 KEYWORDS, (2) the priority at the per-run
# headline cap, and (3) which headlines the scorer must give an explicit verdict on. Order = priority.
DRIVERS = {
    "gold": r"\b(bullion|precious metals?|jewell?ery (demand|sales|imports?|exports?|buying|purchases))\b",
    # plain "gold" needs market context: _gold_market()
    "cb": r"\b(fed|fomc|powell|federal reserve|central banks?|ecb|lagarde|boj|bank of japan|ueda|boe|bank of england|"
          r"pboc|people's bank of china|snb|swiss national bank|rba|reserve bank|rbi|bank of canada|"
          r"rate (cut|hike|decision)s?|interest rates?|monetary policy|emergency (rate|meeting))\b",
    "stress": r"\b(bank runs?|bank (collapse|failure|rescue)s?|credit (crisis|crunch|event|freeze|markets?)|"
              r"liquidity (crisis|crunch|injection|squeeze)|contagion|bailout|defaults?|defaulted|margin calls?|"
              r"repo market|systemic|financial stability)\b",
    "supply": r"\b(hormuz|opec\+?|tankers?|shipping lanes?|suez|bab al-mandab|red sea|oil (supply|exports?|output|"
              r"production|field|facility|terminal|embargo)|pipelines?|refiner(y|ies)|lng)\b",
    "ry": r"\b(treasur(y|ies)|real yields?|bond (yields?|markets?|sell-?off|rout)|10-year|yields? (jump|surge|soar|"
          r"spike|plunge|tumble|climb)s?|inflation|cpi|pce)\b",
}
_DRIVERS = [(name, re.compile(pattern, re.I)) for name, pattern in DRIVERS.items()]
MUST_LIST = 10            # at most this many headlines per scoring call get a required verdict ("!")


_GOLD = re.compile(r"\bgold\b", re.I)
_NOT_MARKET = re.compile(r"\bgold (medals?|medallists?|medalists?|cup|coast|card|standard bearer|star|stars|rush)\b|"
                         r"\bolympic", re.I)
_MARKET = re.compile(r"\b(price[sd]?|futures|spot|ounces?|oz|record|rall(y|ies|ied)|surg\w*|jump\w*|climb\w*|"
                     r"ris(e|es|ing)|gain\w*|fall(s|ing)?|fell|drop\w*|slump\w*|slid\w*|tumbl\w*|reserves?|"
                     r"central banks?|purchas\w*|buy(s|ing|ers?)?|holdings?|etfs?|demand|imports?|exports?|dut(y|ies)|"
                     r"tariffs?|tax\w*|jewell?ery|mines?|mining|miners?|output|supply|tonnes?|tons|hedge|haven|"
                     r"market|investors?|trad(e|ing|ers?)|loans?|monetis\w*|monetiz\w*|repatriat\w*)\b", re.I)
_CRIME = re.compile(r"\b(stole|stolen|steal\w*|theft|thie(f|ves)|rob(bed|bery|beries|bers?)|snatch\w*|loot\w*|"
                    r"heist|burglar\w*|smuggl\w*|seiz\w*|arrest\w*|haul|fraud\w*)\b", re.I)
# a crime story about gold is a gold-market driver only with one of these (policy, scale, demand)
_MATERIAL = re.compile(r"\b(policy|polic(ies)|dut(y|ies)|tax\w*|tariffs?|import (curbs?|bans?|limits?|restrictions?|"
                       r"rules?)|government|ministry|minister|crackdown|tonnes?|tons|surge\w*|soar\w*|rising|"
                       r"demand|central bank|rbi|premiums?|discounts?|quota\w*)\b", re.I)


def _gold_market(title):
    """True when "gold" in the headline is the market, not a medal, a colour or an isolated crime.
    'Gold ornaments worth Rs750,000 snatched' is not; 'Gold smuggling surges after import duty hike' is."""
    if not _GOLD.search(title) or _NOT_MARKET.search(title):
        return False
    if _CRIME.search(title):
        return bool(_MATERIAL.search(title))
    return bool(_MARKET.search(title))


def driver_hit(title):
    """The first gold-driver group named in the headline, or None."""
    title = title or ""
    for name, pattern in _DRIVERS:
        if pattern.search(title) or (name == "gold" and _gold_market(title)):
            return name
    return None


def priority(title):
    """0 = names a gold driver, 1 = a protected subject (LEXICON), 2 = anything else. Lower goes first."""
    if driver_hit(title):
        return 0
    return 1 if protected_hit(title) else 2


def must_list(items):
    """Indexes of the headlines the scorer must judge explicitly: gold-driver headlines, the most direct first."""
    if not SCORING:
        return set()
    order = {name: n for n, (name, _) in enumerate(_DRIVERS)}
    hits = [(order[hit], n) for n, item in enumerate(items) if (hit := driver_hit(item.get("title")))]
    return {n for _, n in sorted(hits)[:MUST_LIST]}


def prompt_block(gold=None):
    """The scorer's gold instructions, appended after its existing rules (empty with GOLD_SCORING=off)."""
    if not (SCORING if gold is None else gold):
        return ""
    return f"""
SEPARATELY, judge every listed headline for GOLD - the user trades gold only. This never changes "score".
A headline need not mention gold to matter: oil, rates, the dollar, bonds, equities, credit, foreign central banks
and geopolitics all reach gold through channels - and the same news can push it both ways (an oil shock: inflation
and higher real yields against haven demand and weaker growth). Judge which channels are credible now; do not
assume a fixed direction, and do not treat "the effects may cancel" as "irrelevant".
"g": "A" direct channel to gold, "B" indirect channel, "C" no credible material channel (routine company news,
local incidents without wider effect, recycled commentary), "U" unsure. When unsure, use "U", never "C".
"gs": 1-10 on the same scale as "score", but for how much it can matter for gold's outlook - including when the
channels pull both ways (that is uncertain, not small).
"ch": up to 3 of {",".join(CHANNELS)} (ry = real yields, inf = inflation expectations, haven = safe-haven demand,
liq = liquidity, stress = financial stress, cb = central-bank gold/reserves, flows = ETF and positioning,
phys = physical supply and demand), space-separated.
"p": only when it is one of these, else leave it out: mon (central banks), macro (inflation, jobs, growth, fiscal),
fx (bonds, yields, currencies, sovereign debt), energy (oil and gas supply, routes, OPEC+), geo (wars, sanctions,
tariffs, ceasefires), fin (banking, credit, liquidity, market crashes), gold (central-bank buying, ETF flows,
physical demand).
"x": only when "g" is "C": why it cannot matter for gold, at most 6 words.
Give "ch" and "p" only when "gs" is 5 or more (fewer words: output is the expensive part).
Headlines marked "!" name a gold driver: ALWAYS list them with "g" and "gs", whatever their scores. When a "!"
headline is under {_LOW} on both scores, give only "id", "score", "g", "gs" (and "x" for "C").
"""


_LOW = 4      # = news_monitor.SCORED_FROM (checked by the tests)


def listing_rule(scored_from, gold=None):
    """Which headlines the scorer lists: the B48 rule, plus any that matter for gold (so rescues are seen)."""
    if not (SCORING if gold is None else gold):
        return f"listing ONLY headlines that score {scored_from} or more (leave the rest out)"
    return (f'listing ONLY headlines that score {scored_from} or more, or whose "gs" is {scored_from} or more, '
            f'or that are marked "!" (leave the rest out)')


def example_fields(gold=None):
    """The gold fields in the scorer's example line (empty with GOLD_SCORING=off)."""
    return ',"g":"B","gs":8,"ch":"oil inf haven","p":"energy"' if (SCORING if gold is None else gold) else ""


def _score_value(raw):
    """An integer 1-10 from 8, 8.0 or "8"; None for anything else (7.5, "8/10", True, 0, 11...)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and re.fullmatch(r"\s*\d{1,2}\s*", raw):
        value = int(raw)
    else:
        return None
    return value if 1 <= value <= 10 else None


def check(info):
    """
    The gold verdict in one scorer item, validated: (verdict, status, problem).

    status "ok"; "missing" (no gold fields at all); "malformed" (a relevance code that is not exactly one of
    A/B/C/U - "Banana" is not B - or a score that is not a whole number 1-10, or only one of the two);
    "contradictory" ("irrelevant" while also giving a material score, a channel or a protected category).
    `verdict` is {"g", "gs", "ch", "p", "x"} for ok and contradictory, else None. An unknown protected category
    is kept as "other" (the scorer meant one), unknown channel names are dropped.
    """
    if not isinstance(info, dict):
        return None, "malformed", "not an object"
    has_g, has_gs = info.get("g") not in (None, ""), info.get("gs") not in (None, "")
    if not has_g and not has_gs:
        return None, "missing", "no gold fields"
    raw_g = info.get("g")
    g = raw_g.strip().upper() if isinstance(raw_g, str) else None
    gs = _score_value(info.get("gs"))
    problems = []
    if g not in CODES:
        problems.append(f"relevance {str(raw_g)[:12]!r}")
    if gs is None:
        problems.append(f"gold score {str(info.get('gs'))[:12]!r}")
    if problems:
        return None, "malformed", ", ".join(problems)
    raw_ch = info.get("ch")
    words = raw_ch if isinstance(raw_ch, list) else re.split(r"[\s,]+", raw_ch) if isinstance(raw_ch, str) else []
    channels = [c for c in (str(w).strip().lower() for w in words) if c in CHANNELS][:3]
    p = info.get("p").strip().lower() if isinstance(info.get("p"), str) else ""
    p = p if p in PROTECTED else ("other" if p else None)
    x = info.get("x")
    verdict = {"g": g, "gs": gs, "ch": channels, "p": p, "x": x.strip()[:60] or None if isinstance(x, str) else None}
    if g == "C" and (gs >= 5 or channels or p):
        why = "gs %d" % gs if gs >= 5 else "a channel" if channels else "protected " + p
        return verdict, "contradictory", f"irrelevant but {why}"
    return verdict, "ok", None


def parse(info):
    """The gold verdict in one scorer item ({"g", "gs", "ch", "p", "x"}), or None when missing or malformed."""
    return check(info)[0]


def decide(old, info, title, threshold):
    """
    (value, verdict, why) for one scored headline. `old` is the any-market score, `threshold` the alert bar (7:
    a 7 is watched, 8+ analysed at once). `value` is what GOLD_FILTER=on uses; it is below `old` ONLY for
    "exclude". Verdicts, one per report category:
      exclude       high-confidence irrelevant (C, with a reason, gs <= 4, no channel or protected category):
                    a headline the old score would analyse is dropped
      irrelevant    the same verdict on a headline below the bar: nothing changes (no saving there, so no loss)
      override      a protection held the old score against a lower gold score: a protected category from the
                    scorer, the protected-keyword safety net, or a material change class
      downgraded    relevant (A/B) but scored lower for gold: the old score is kept (A/B never lowers)
      rescue        gold makes it eligible though the old score did not (A/B/U, or protected)
      raise         gold scores it higher, without crossing the bar
      uncertain     "unsure", or "irrelevant" without its reason: the higher score / the old score
      missing, malformed, contradictory - the old score, unchanged
      same          no difference
    """
    if not SCORING:
        return old, "missing", "gold scoring off"
    verdict, status, problem = check(info)
    if status in ("missing", "malformed"):
        return old, status, (problem or status) + ": previous score kept"
    if status == "contradictory":
        return old, status, problem + ": previous score kept"
    gs, g = verdict["gs"], verdict["g"]

    def up(kind, why):
        if gs >= threshold > old:
            return gs, "rescue", why
        return max(old, gs), (kind if gs > old else "same"), why

    if g == "U":
        return max(old, gs), ("rescue" if gs >= threshold > old else "uncertain"), "unsure for gold: the higher score"
    if g == "C":
        if not verdict["x"]:
            return old, "uncertain", "irrelevant without a reason: previous score kept"
        if old < threshold:
            return old, ("irrelevant" if gs < old else "same"), "irrelevant to gold, below the bar: " + verdict["x"]
        hit = protected_hit(title) if PROTECT else None
        if hit:
            return old, "override", f"safety net: '{hit}' words and material on the old score ({old})"
        change = str(info.get("change") or "").strip().lower()
        if change in MATERIAL_CHANGES:
            return old, "override", f"material change ({change}) on the old score ({old})"
        return min(old, gs), "exclude", "irrelevant to gold: " + verdict["x"]
    if verdict["p"]:
        if gs < old:
            return old, "override", f"protected ({verdict['p']}): gold {gs} below the previous {old}, previous kept"
        return up("raise", f"protected ({verdict['p']})")
    if gs < old:
        return old, "downgraded", f"{g}: gold {gs} below the previous {old}, previous kept (relevant to gold)"
    return up("raise", f"{g}: material for gold ({gs})" if gs >= threshold > old else g)


def path(value, threshold, at_once):
    """What a new headline at this score gets: "now" (analysed at once), "watch" (waits up to an hour for the
    market), "note" (memory only) or "none". The latency side of a decision; stories follow-ups differ slightly."""
    if value >= at_once:
        return "now"
    if value >= threshold:
        return "watch"
    return "note" if value >= 5 else "none"


def record(entries, now=None):
    """Append decisions to the shadow log and keep SHADOW_DAYS of it. Never raises."""
    if not entries:
        return
    try:
        now = now or datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=SHADOW_DAYS)).isoformat()
        kept = []
        if SHADOW.exists():
            for line in SHADOW.read_text().splitlines():
                try:
                    if json.loads(line).get("t", "") >= cutoff:
                        kept.append(line)
                except ValueError:
                    continue
        kept += [json.dumps(entry, separators=(",", ":")) for entry in entries]
        SHADOW.write_text("\n".join(kept) + "\n")
    except Exception as error:
        log.warning("could not write the gold shadow log: %s", str(error)[:100])


# ---------------------------------------------------------------- scheduled releases
# Always analysed before the release: they move rates, the dollar and gold directly. Everything else is
# "conditional": its pre-release brief can be skipped (RELEASE_FILTER=on), never its post-release analysis.
CORE_RELEASE = re.compile(
    r"\b(fomc|federal funds|fed chair|powell|cpi|pce|non-?farm|nfp|employment change|unemployment rate|average hourly"
    r"|gdp|ppi|ism|retail sales|jolts|main refinancing|ecb|monetary policy|policy rate|boj|bank of japan|boe|"
    r"official bank rate|bank rate|cash rate|interest rate decision|rate statement|press conference)\b", re.I)
RELEASE_FILTER = _flag("RELEASE_FILTER", "shadow", ("shadow", "on", "off"))


def release_tier(events):
    """"core" when any event in the group is core (or a USD high-impact release), else "conditional"."""
    for event in events:
        title = str(event.get("title") or "")
        if CORE_RELEASE.search(title):
            return "core"
        if event.get("country") == "USD" and str(event.get("impact") or "").lower() == "high":
            return "core"
    return "conditional"


# ---------------------------------------------------------------- the analyses
LENS = _flag("GOLD_LENS", "on", ("on", "off")) == "on"


def lens(kind="analysis"):
    """
    The gold lens for the comprehensive analyses (GOLD_LENS=on, default). It changes how they reason, never their
    answer format: the same lines, parsers, grading and app. Off gives the B48 prompts exactly.
    """
    if not LENS:
        return ""
    base = """GOLD LENS: the user trades gold only; oil, the dollar, yields, equities and everything else matter here as
gold's drivers. Work out what this means for gold now and over the next days: which transmission channels are
active (Fed and global rate expectations, real yields, the dollar, inflation expectations, energy prices, growth
and recession risk, risk appetite and haven demand, liquidity and financial stress, central-bank and investment
demand, physical demand), whether the market is confirming them (yields, the dollar, oil, equities - not only
gold), which one dominates and which pulls the other way. No relationship is fixed: an oil shock can be bearish
for gold through inflation and real yields or bullish through haven demand and weaker growth; gold and the
dollar can rise together in stress; liquidations can hit gold in a panic. Separate confirmed facts from
inference. A balanced or uncertain result is a valid Neutral - never force a direction or conviction."""
    if kind != "brief":         # the answers with GOLD / OIL / DOLLAR lines (a pre-release brief has none)
        base += """ The GOLD
line names the dominant driver; the oil and dollar lines describe those markets as the drivers they are."""
    if kind == "day":
        base += """
The day's gold bias is a synthesis of the drivers, not a count of bullish and bearish headlines: a new development
can strengthen or weaken the view without reversing it, and a driver stays in force until something invalidates it."""
    return base
