/**
 * Near-live quotes for the ForexPulse app.
 *
 * A browser cannot call Yahoo directly: the response carries no cross-origin headers, so the request
 * is refused. This Worker sits in between. It asks Yahoo for the five tracked assets, returns one
 * small JSON object, and adds the header the browser needs.
 *
 * It holds no keys, because Yahoo's chart endpoint needs none, and it answers from a five second
 * cache so a phone polling every ten seconds never produces more than a trickle of traffic upstream.
 *
 * Deploy: one file, a free Cloudflare account, nothing to configure.
 *   npx wrangler deploy
 * or paste it into the Workers editor at dash.cloudflare.com.
 */

// The same symbols the bot grades, so the app's live numbers and its alerts always agree.
const SYMBOLS = {
  "Gold": "GC=F",
  "Nasdaq": "NQ=F",
  "Oil (WTI)": "CL=F",
  "DXY": "DX-Y.NYB",
  "US10Y": "^TNX",
};

const CACHE_SECONDS = 5;
const YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/";

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Cache-Control": `public, max-age=${CACHE_SECONDS}`,
};

/**
 * The most recent real print in the series, and the moment it traded.
 *
 * meta.regularMarketPrice is NOT this. For a future it is the last price of the *regular* session,
 * which for gold ends at 13:30 in New York while Globex keeps trading until 17:00 - so every
 * evening and all weekend that field sits a few tenths of a percent away from what the charts
 * show. The series itself, asked for with includePrePost, carries the real last trade.
 */
function lastPrint(result) {
  const stamps = result.timestamp || [];
  const closes = ((result.indicators || {}).quote || [{}])[0]?.close || [];
  for (let i = closes.length - 1; i >= 0; i--) {
    if (typeof closes[i] === "number") {
      return { price: closes[i], at: typeof stamps[i] === "number" ? stamps[i] * 1000 : null };
    }
  }
  return null;
}

/** One asset: the last traded level, when it traded, and the move against the previous close. */
async function quote(symbol) {
  const url = `${YAHOO}${encodeURIComponent(symbol)}?interval=1m&range=1d&includePrePost=true`;
  const response = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0", "Accept": "application/json" },
    cf: { cacheTtl: CACHE_SECONDS, cacheEverything: true },
  });
  if (!response.ok) throw new Error(`${symbol}: HTTP ${response.status}`);

  const result = (((await response.json()).chart || {}).result || [{}])[0];
  const meta = result?.meta;
  if (!meta) throw new Error(`${symbol}: no data`);

  // the series first; the regular-session field only as a fallback, when the series came back empty
  const last = lastPrint(result);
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

  // `at` is what lets the app say how old a number is instead of calling a Friday close "live"
  return { now, at, pct: change === null ? null : Number(change.toFixed(isYield ? 1 : 2)) };
}

export default {
  async fetch(request) {
    if (request.method === "OPTIONS") {
      return new Response(null, { headers: { ...CORS, "Access-Control-Allow-Headers": "*" } });
    }

    const names = Object.keys(SYMBOLS);
    const results = await Promise.allSettled(names.map((name) => quote(SYMBOLS[name])));

    const prices = {};
    const missing = [];
    results.forEach((result, index) => {
      if (result.status === "fulfilled") prices[names[index]] = result.value;
      else missing.push(names[index]);
    });

    // An asset Yahoo did not answer for is left out rather than guessed: the app keeps showing
    // the last committed figure for it, which is honest about what is current and what is not.
    const body = JSON.stringify({ at: new Date().toISOString(), prices, missing });
    const status = Object.keys(prices).length ? 200 : 502;
    return new Response(body, { status, headers: { ...CORS, "Content-Type": "application/json" } });
  },
};
