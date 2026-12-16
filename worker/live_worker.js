/**
 * Near-live quotes for the ForexPulse app.
 *
 * A browser cannot call Yahoo directly: the response carries no cross-origin headers, so the request
 * is refused. This Worker sits in between. It asks Yahoo for the five tracked assets, returns one
 * small JSON object, and adds the header the browser needs.
 *
 * It answers from a five second cache so a phone polling every ten seconds never produces more than
 * a trickle of traffic upstream.
 *
 * Live prices (w11): when the secret BRIDGE_READ_KEY is set, gold, oil and the dollar come from a
 * NinjaTrader candle bridge - real-time futures - and Yahoo (delayed) fills in whatever the bridge
 * does not have or cannot give right now. The key never leaves this Worker: it is sent upstream in a
 * header and appears in no response. Without the secret the Worker behaves exactly as w10.
 *
 * Deployed as its OWN Worker, beside the Yahoo-only worker.js (w10), so switching is one repo variable:
 * LIVE_QUOTES_URL points the app at this Worker's URL, and pointing it back at the old one undoes it.
 * Paste this file into a new Worker at dash.cloudflare.com and add the secret BRIDGE_READ_KEY
 * (Settings -> Variables and Secrets -> type Secret).
 */

// Bumped whenever this file changes, and returned in every response, so "is the new code actually
// deployed?" is answered by opening the URL rather than by reading the numbers and guessing.
const VERSION = "w13";

// The same symbols the bot grades, so the app's live numbers and its alerts always agree.
const SYMBOLS = {
  "Gold": "GC=F",
  "Nasdaq": "NQ=F",
  "Oil (WTI)": "CL=F",
  "DXY": "DX-Y.NYB",
  "US10Y": "^TNX",
};

// w13: the app polls every second while markets are open. The live bridge is re-read at most once a
// second; Yahoo - 10-15 minutes delayed anyway - only every 20 seconds, and its parsed answers are kept
// in this Worker's memory too, so a request costs almost no CPU (the free plan allows 10 ms each).
const CACHE_SECONDS = 1;          // the response, and the bridge snapshot
const YAHOO_SECONDS = 20;         // Yahoo charts: delayed data, no gain in asking more often
const YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/";

// ---------------------------------------------------------------- the NinjaTrader bridge (w11)
const BRIDGE = "https://ninjaapi.shanslab.online";
// Which bridge series stands for which asset, best first. Matched against the names the bridge
// itself reports in /snapshot, so nothing here has to be guessed right: a name it does not carry
// is simply skipped and that asset stays on Yahoo.
const BRIDGE_SERIES = {
  "Gold": ["GC", "MGC"],
  "Oil (WTI)": ["CL", "MCL"],
  "DXY": ["DX"],
};
// The Yahoo exchange suffix for each root, to read the SAME contract's previous close: the move is
// only right when the price and the close it is measured from belong to one contract.
const YAHOO_EXCHANGE = { GC: "CMX", MGC: "CMX", CL: "NYM", MCL: "NYM", DX: "NYB" };
const MONTH_CODE = "FGHJKMNQUVXZ";
const BRIDGE_FRESH_MS = 3 * 60000;  // a bar that ended longer ago than this is not "live"

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Cache-Control": `public, max-age=${CACHE_SECONDS}`,
};

const STUFFED_GAP = 0.0005;        // 0.05%: how far the final bar must jump to be disbelieved
const SESSION_OVER_MS = 5 * 60000; // a series that stopped this long ago is a finished session
const SERIES_POINTS = 40;          // points kept per asset for the app's session line

/**
 * The session as a short series of percentages from the previous close.
 *
 * We already hold every minute of it - the quote is read from the same response - so sending a
 * downsampled copy costs one more field rather than another request. Percentages, not prices, so
 * the four assets can be averaged into one line for the market view despite living on scales from
 * 4.88 to 26,000.
 */
function sessionLine(prints, before) {
  if (!before || prints.length < 4) return null;
  const step = (prints.length - 1) / (SERIES_POINTS - 1);
  const line = [];
  for (let i = 0; i < SERIES_POINTS; i++) {
    const at = prints[Math.round(i * step)];
    if (at) line.push(Number(((at.price / before - 1) * 100).toFixed(3)));
  }
  return line.length >= 4 ? line : null;
}

/**
 * The most recent real print in the series, and the moment it traded.
 *
 * Two traps here, both from meta.regularMarketPrice, which for a future is the last price of the
 * *regular* session - 13:30 in New York for gold, while Globex trades on until 17:00.
 *
 * The first is reading that field directly, hours out of date every evening and all weekend.
 *
 * The second is subtler: once a session ends, Yahoo writes that same stale price over the FINAL
 * bar of the minute series, so simply taking the last bar walks back into it. Friday's gold ran
 * 3752-3755 through the closing minutes and the 21:59 bar reads 3743.70 - exactly
 * regularMarketPrice, a price that never traded in that minute.
 *
 * So the final bar is dropped only when all three hold: the series has stopped, meaning the
 * session is over; the bar equals regularMarketPrice to the decimal; and it jumps away from the
 * minute before it. During live trading the first condition is false, so a real closing spike -
 * exactly what this bot exists to measure - is never thrown away.
 */
function prints(result) {
  const stamps = result.timestamp || [];
  const closes = ((result.indicators || {}).quote || [{}])[0]?.close || [];
  const real = [];
  for (let i = 0; i < closes.length; i++) {
    if (typeof closes[i] === "number") {
      real.push({ price: closes[i], at: typeof stamps[i] === "number" ? stamps[i] * 1000 : null });
    }
  }
  return real;
}

function lastPrint(real, meta) {
  if (!real.length) return null;
  const last = real[real.length - 1];

  /* Not `===`. The series comes back as 32-bit floats and the meta field as a 64-bit one, so the
     identical price reads 3743.699951171875 in one and 3743.7 in the other and an exact
     comparison never matches - which is how this guard once sat here doing nothing. A millionth
     is far tighter than any real price move and far looser than that artefact. */
  const quoted = meta.regularMarketPrice;
  const quotedAgain = (bar) =>
    typeof quoted === "number" && quoted !== 0 && Math.abs(bar.price / quoted - 1) < 1e-6;

  // live, or the last bar is a price of its own: nothing to second-guess
  if (!last.at || (Date.now() - last.at) <= SESSION_OVER_MS || !quotedAgain(last)) return last;

  /* Walk back past EVERY trailing copy of it, not just one. Yahoo appends the stale quote to a
     finished session more than once - at 5-minute bars Friday ended
     "21:50 3752.20, 21:55 3743.70, 21:59 3743.70", the last of those not even on a bar boundary.
     Comparing only the final two found no jump between two copies of the same wrong number. */
  let i = real.length - 1;
  while (i >= 0 && quotedAgain(real[i])) i--;
  const traded = real[i];
  if (!traded || !traded.price) return last;
  return Math.abs(last.price / traded.price - 1) > STUFFED_GAP ? traded : last;
}

const SESSION_MS = 26 * 3600 * 1000;    // a Globex session, with room either side

/** One chart response. */
async function chart(symbol, interval, range) {
  const url = `${YAHOO}${encodeURIComponent(symbol)}?interval=${interval}&range=${range}&includePrePost=true`;
  const response = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0", "Accept": "application/json" },
    cf: { cacheTtl: YAHOO_SECONDS, cacheEverything: true },
  });
  if (!response.ok) throw new Error(`${symbol}: HTTP ${response.status}`);
  return (((await response.json()).chart || {}).result || [{}])[0];
}

/**
 * The bars of the most recent session, going further back when the usual request comes up empty.
 *
 * range=1d is a rolling calendar day, not "the last session". By Sunday afternoon Friday has
 * dropped out of it and Yahoo returns a response with meta but no series at all - at which point
 * falling back to meta.regularMarketPrice hands back the very stale price the guard exists to
 * catch, and the guard cannot fire because it has no bars to compare. So when the series is empty
 * we ask again over five days at a coarser interval and keep the last session's worth.
 */
async function sessionBars(symbol, first) {
  let real = prints(first);
  if (real.length >= 4) return real;
  real = prints(await chart(symbol, "5m", "5d"));
  if (!real.length) return real;
  const until = real[real.length - 1].at;
  return until ? real.filter((p) => p.at && until - p.at < SESSION_MS) : real;
}

/**
 * quote() remembered for YAHOO_SECONDS in this Worker's memory (one isolate serves many requests), the
 * promise itself so simultaneous requests share one fetch. A failure is not remembered.
 */
const MEMO = new Map();
function quoteCached(symbol) {
  const hit = MEMO.get(symbol);
  if (hit && Date.now() - hit.at < YAHOO_SECONDS * 1000) return hit.value;
  const value = quote(symbol);
  MEMO.set(symbol, { at: Date.now(), value });
  value.catch(() => MEMO.delete(symbol));
  return value;
}

/** One asset: the last traded level, when it traded, and the move against the previous close. */
async function quote(symbol) {
  const result = await chart(symbol, "1m", "1d");
  const meta = result?.meta;
  if (!meta) throw new Error(`${symbol}: no data`);

  // the series first; the regular-session field only as a fallback, when even five days are empty
  const real = await sessionBars(symbol, result);
  const last = lastPrint(real, meta);
  // the chart must end where the headline number does: when the stuffed bar is dropped from one it
  // has to go from the other, or the line finishes at a price the card does not show
  const drawn = last ? real.slice(0, real.indexOf(last) + 1) : real;
  const now = last ? last.price : meta.regularMarketPrice;
  const at = (last && last.at) ? last.at
    : (typeof meta.regularMarketTime === "number" ? meta.regularMarketTime * 1000 : null);
  const before = meta.chartPreviousClose ?? meta.previousClose;
  if (typeof now !== "number") throw new Error(`${symbol}: no price`);

  // the ten year is quoted as a yield, so its move is in basis points rather than percent
  const isYield = symbol === "^TNX";
  const change = typeof before === "number" && before
    ? (isYield ? (now - before) * 100 : (now / before - 1) * 100)
    : null;

  // `at` is what lets the app say how old a number is instead of calling a Friday close "live";
  // `line` is the session in percent, for the app to draw
  return { now, at, pct: change === null ? null : Number(change.toFixed(isYield ? 1 : 2)),
           line: sessionLine(drawn, before), before: typeof before === "number" ? before : null };
}

/** "GC 02-27" -> "GCG27.CMX": the Yahoo symbol of the very contract a bridge bar came from. */
function yahooContract(root, contract) {
  const found = /^\s*([A-Z0-9]+)\s+(\d{2})-(\d{2})\s*$/.exec(contract || "");
  const exchange = YAHOO_EXCHANGE[root];
  if (!found || !exchange) return null;
  const month = Number(found[2]);
  if (month < 1 || month > 12) return null;
  return `${found[1]}${MONTH_CODE[month - 1]}${found[3]}.${exchange}`;
}

/**
 * The newest bar of every series the bridge publishes, and its feed status.
 * { live: boolean, status, message, bars: [...] }, or null when no key is set or it cannot be reached.
 * A 503 still carries the last known bars; they are kept for the report but never shown as live.
 */
async function bridgeSnapshot(env) {
  // a key pasted with a stray space, newline or quotes is the commonest reason for a refusal
  const key = String((env && env.BRIDGE_READ_KEY) || "").trim().replace(/^["']|["']$/g, "");
  if (!key) return null;
  try {
    const response = await fetch(`${BRIDGE}/snapshot`, {
      headers: { "X-API-Key": key, "Accept": "application/json", "User-Agent": "ForexPulse-live/" + VERSION },
      cf: { cacheTtlByStatus: { "200-299": CACHE_SECONDS, "300-599": 0 }, cacheEverything: true },
    });
    if (response.status === 401 || response.status === 403) {
      // The bridge answers a bad key with JSON; a firewall in front of it answers with a web page.
      // Saying which tells a wrong key apart from a block on Cloudflare's servers. Never echoes the key.
      const text = (await response.text().catch(() => "")).slice(0, 300);
      let detail = null;
      try { detail = JSON.parse(text).detail; } catch (e) { /* not JSON */ }
      const from = detail !== null && detail !== undefined
        ? `the bridge says: ${String(typeof detail === "string" ? detail : JSON.stringify(detail)).slice(0, 120)}`
        : `not the bridge's own answer (a web page, server ${response.headers.get("server") || "?"}) - likely a firewall`;
      return { live: false, status: "key refused", bars: [],
               message: `HTTP ${response.status}, ${from}` };
    }
    const body = await response.json().catch(() => null);
    if (response.status === 503) {
      const detail = (body && body.detail) || {};
      return { live: false, status: detail.status || "not live", message: detail.message || "feed not live",
               bars: (body && body.data) || [] };
    }
    if (!response.ok) return { live: false, status: `HTTP ${response.status}`, message: "", bars: [] };
    const bars = Array.isArray(body) ? body : ((body && body.data) || []);
    return { live: true, status: "ok", message: "Live.", bars };
  } catch (error) {
    return { live: false, status: "unreachable", message: String(error).slice(0, 80), bars: [] };
  }
}

/**
 * The freshest usable bar for an asset: the first root in BRIDGE_SERIES the bridge carries, its
 * shortest series (the newest bar of all its timeframes), and only if that bar ended within
 * BRIDGE_FRESH_MS. A forming bar's end time can be up to a bar ahead of now; that is fine.
 */
function bridgeBar(bars, asset) {
  for (const root of BRIDGE_SERIES[asset] || []) {
    const mine = bars.filter((bar) => bar && bar.instrument === root && typeof bar.close === "number"
                                      && typeof bar.timestamp === "number");
    if (!mine.length) continue;
    const newest = mine.reduce((a, b) => (b.timestamp > a.timestamp ? b : a));
    if (Date.now() - newest.timestamp > BRIDGE_FRESH_MS) return { root, stale: newest };
    return { root, bar: newest };
  }
  return null;
}

/**
 * One asset priced from the bridge: its live price and bar time, measured against the previous
 * close of the same contract on Yahoo, with the session line ending at the live price.
 * Returns null (keep Yahoo) when that contract cannot be read - a move against another contract's
 * close would be wrong by the roll gap, which is worse than a delayed but right number.
 */
async function liveQuote(found) {
  const symbol = yahooContract(found.root, found.bar.contract);
  if (!symbol) return null;
  const base = await quoteCached(symbol).catch(() => null);
  if (!base) return null;
  const now = found.bar.close;
  const before = base.before;
  const pct = before ? Number(((now / before - 1) * 100).toFixed(2)) : null;
  const line = base.line && before ? base.line.concat([Number(((now / before - 1) * 100).toFixed(3))]) : base.line;
  return { now, at: Math.min(Date.now(), found.bar.timestamp), pct, line,
           src: "live", contract: found.bar.contract };
}

/**
 * ?probe=1 - every plausible symbol for the five assets, side by side.
 *
 * Yahoo's "=F" symbols follow a continuous front month, and which contract that is near an expiry
 * is not something the response tells you. When the app's number disagrees with a chart elsewhere,
 * this says which symbol the other number belongs to instead of leaving it to be guessed at.
 * Diagnostic only - the app never calls it.
 */
const PROBE = [
  // gold, widely: the continuous, every nearby month, the micro, the ETF, and three spellings of
  // spot. One of these should be the number the charts show; the months either side of February
  // matter most, because a price between Feb and Apr is what an intermediate month looks like.
  "GC=F", "GCZ26.CMX", "GCG27.CMX", "GCH27.CMX", "GCJ27.CMX", "MGC=F", "GLD",
  "XAUUSD=X", "XAU=X", "GCUSD=X",
  "NQ=F", "NQZ26.CME", "NQH27.CME", "^NDX", "^IXIC",     // nasdaq: continuous, Dec, Mar, cash, composite
  "CL=F", "CLF27.NYM", "CLG27.NYM", "BZ=F",              // oil: continuous, Jan, Feb, Brent
  "DX-Y.NYB", "^TNX",                                    // these two have no contract to roll
];

/**
 * The closing minutes of the last session.
 *
 * Gold's Globex close is 17:00 in New York and our last bar is 16:59, so if the price was running
 * into the close we may simply be missing the final print. These bars say whether it was.
 */
async function tail(symbol, bars = 8) {
  const first = await chart(symbol, "1m", "1d");
  const real = await sessionBars(symbol, first);     // the same bars the quote was read from
  return real.slice(-bars).map((p) =>
    new Date(p.at).toISOString().slice(11, 16) + " " + p.price.toFixed(2));
}

/**
 * The last two daily bars, which for a future often carry the exchange settlement rather than the
 * final Globex trade. Gold settles at 13:30 in New York and then trades on for three and a half
 * hours, so the two can differ by a few dollars - and a chart showing one while we show the other
 * looks exactly like a wrong price.
 */
async function dailyCloses(symbol) {
  const url = `${YAHOO}${encodeURIComponent(symbol)}?interval=1d&range=7d`;
  const response = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0", "Accept": "application/json" },
    cf: { cacheTtl: YAHOO_SECONDS, cacheEverything: true },
  });
  if (!response.ok) throw new Error(`${symbol}: HTTP ${response.status}`);
  const result = (((await response.json()).chart || {}).result || [{}])[0];
  const stamps = result.timestamp || [];
  const closes = ((result.indicators || {}).quote || [{}])[0]?.close || [];
  const days = [];
  for (let i = closes.length - 1; i >= 0 && days.length < 2; i--) {
    if (typeof closes[i] === "number") {
      const high = ((result.indicators.quote[0].high || [])[i]);
      const low = ((result.indicators.quote[0].low || [])[i]);
      days.push({ day: new Date(stamps[i] * 1000).toISOString().slice(0, 10),
                  close: Number(closes[i].toFixed(2)),
                  // if the figure we are hunting falls inside the day's range, it was traded
                  high: typeof high === "number" ? Number(high.toFixed(2)) : null,
                  low: typeof low === "number" ? Number(low.toFixed(2)) : null });
    }
  }
  return days;
}

async function probe() {
  const found = await Promise.allSettled(PROBE.map((symbol) => quote(symbol)));
  const out = {};
  found.forEach((result, index) => {
    out[PROBE[index]] = result.status === "fulfilled"
      ? { now: Number(result.value.now.toFixed(4)), pct: result.value.pct,
          at: result.value.at ? new Date(result.value.at).toISOString() : null }
      : { error: String(result.reason).slice(0, 80) };
  });
  // the same three assets again from the daily bar, to compare settlement against last trade
  const settles = ["GC=F", "NQ=F", "CL=F"];
  const daily = await Promise.allSettled(settles.map(dailyCloses));
  out._daily = {};
  daily.forEach((result, index) => {
    out._daily[settles[index]] = result.status === "fulfilled"
      ? result.value : { error: String(result.reason).slice(0, 80) };
  });

  // and the closing minutes, to see whether the last print is simply missing
  const tails = ["GC=F", "NQ=F"];
  const ends = await Promise.allSettled(tails.map((symbol) => tail(symbol)));
  out._tail = {};
  ends.forEach((result, index) => {
    out._tail[tails[index]] = result.status === "fulfilled"
      ? result.value : [String(result.reason).slice(0, 80)];
  });
  return out;
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, { headers: { ...CORS, "Access-Control-Allow-Headers": "*" } });
    }

    if (new URL(request.url).searchParams.get("probe")) {
      return new Response(JSON.stringify({ v: VERSION, probe: await probe() }, null, 1),
        { headers: { ...CORS, "Content-Type": "application/json" } });
    }

    const names = Object.keys(SYMBOLS);
    const [results, snap] = await Promise.all([
      Promise.allSettled(names.map((name) => quoteCached(SYMBOLS[name]))),
      bridgeSnapshot(env),
    ]);

    const prices = {};
    const missing = [];
    results.forEach((result, index) => {
      if (result.status === "fulfilled") prices[names[index]] = { ...result.value, src: "yahoo" };
      else missing.push(names[index]);
    });

    // Live prices over the delayed ones, asset by asset, only while the bridge says the feed is live
    // and the bar is fresh. Anything else keeps Yahoo, and the report says why.
    let bridge = null;
    if (snap) {
      bridge = { status: snap.status, message: snap.message, live: [], kept_on_yahoo: {},
                 series: [...new Set(snap.bars.map((bar) => `${bar.instrument} ${bar.timeframe}`))] };
      for (const asset of Object.keys(BRIDGE_SERIES)) {
        const found = snap.live ? bridgeBar(snap.bars, asset) : null;
        let reason = !snap.live ? `feed ${snap.status}` : !found ? "not on the bridge"
          : found.stale ? "last bar too old" : null;
        if (!reason) {
          const live = await liveQuote(found);
          if (live) {
            prices[asset] = live;
            bridge.live.push(asset);
            const gone = missing.indexOf(asset);
            if (gone >= 0) missing.splice(gone, 1);
          } else {
            reason = `no Yahoo close for ${found.bar.contract}`;
          }
        }
        if (reason) bridge.kept_on_yahoo[asset] = reason;
      }
    }

    // An asset neither source answered for is left out rather than guessed: the app keeps showing
    // the last committed figure for it, which is honest about what is current and what is not.
    const body = JSON.stringify({ v: VERSION, at: new Date().toISOString(), prices, missing, bridge });
    const status = Object.keys(prices).length ? 200 : 502;
    return new Response(body, { status, headers: { ...CORS, "Content-Type": "application/json" } });
  },
};
