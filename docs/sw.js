/**
 * Makes the app open instantly and keep working without a signal.
 *
 * Three rules, because the parts want different things:
 *   - the page itself and its data must be current, so try the network first and fall back to the
 *     last copy only when the network fails. Cache-first on the page looked instant and then
 *     served yesterday's build for hours, which is a poor trade for the 50ms it saved;
 *   - the icons and the manifest never change, so they come straight from the cache;
 *   - offline, everything falls back to the last copy, which is the point of being here at all.
 *
 * Bump VERSION whenever the page changes, so old caches are thrown away on the next visit.
 */
const VERSION = "fp-22";
const SHELL = `shell-${VERSION}`;
const DATA = `data-${VERSION}`;
const PRECACHE = ["./", "./index.html", "./manifest.webmanifest", "./icon.svg", "./icon-192.png"];

self.addEventListener("install", (event) => {
  /* addAll fails the whole install if any one file 404s, so each is cached on its own. `reload`
     matters more than it looks: without it the browser may satisfy these from its own HTTP cache
     and a brand new worker installs with the OLD page inside it, which is how a fresh deploy kept
     showing the previous build. */
  event.waitUntil(
    caches.open(SHELL)
      .then((cache) => Promise.all(PRECACHE.map(
        (url) => cache.add(new Request(url, { cache: "reload" })).catch(() => null))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== SHELL && k !== DATA).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

/** The page and the data file: network first, cache as the safety net. */
async function fresh(request) {
  try {
    const response = await fetch(request, { cache: "no-store" });
    if (response && response.ok) {
      const cache = await caches.open(DATA);
      cache.put(request, response.clone());
    }
    return response;
  } catch (error) {
    const cached = await caches.match(request, { ignoreSearch: true });
    if (cached) return cached;
    throw error;
  }
}

/** Icons and the manifest: cache first, with a quiet refresh for next time. */
async function cachedShell(request) {
  const cached = await caches.match(request, { ignoreSearch: true });
  const network = fetch(request)
    .then((response) => {
      if (response && response.ok) caches.open(SHELL).then((cache) => cache.put(request, response.clone()));
      return response;
    })
    .catch(() => cached);
  return cached || network;
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  // the quote Worker and anything else off this site is left alone: it must always be live
  if (url.origin !== self.location.origin) return;

  // the page and the data go to the network first; only the unchanging files come from the cache
  const live = request.mode === "navigate" ||
    url.pathname.endsWith("app.json") || url.pathname.endsWith(".html") || url.pathname === "/";
  event.respondWith(live ? fresh(request) : cachedShell(request));
});
