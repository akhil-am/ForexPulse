/**
 * Makes the app open instantly and keep working without a signal.
 *
 * Two rules, because the page and its data want opposite things:
 *   - the shell (page, icons, manifest) barely changes, so serve it from the cache and refresh it
 *     in the background: the app is on screen before the network is even asked;
 *   - the data must be current, so try the network first and fall back to the last copy only when
 *     the network fails. An old alert shown offline is useful; an old alert shown online is not.
 *
 * Bump VERSION whenever the page changes, so old caches are thrown away on the next visit.
 */
const VERSION = "fp-20";
const SHELL = `shell-${VERSION}`;
const DATA = `data-${VERSION}`;
const PRECACHE = ["./", "./index.html", "./manifest.webmanifest", "./icon.svg", "./icon-192.png"];

self.addEventListener("install", (event) => {
  // addAll fails the whole install if any one file 404s, so each is cached on its own
  event.waitUntil(
    caches.open(SHELL)
      .then((cache) => Promise.all(PRECACHE.map((url) => cache.add(url).catch(() => null))))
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

/** The data file: network first, cache as the safety net. */
async function freshData(request) {
  try {
    const response = await fetch(request);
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

/** The shell: cache first, with a quiet refresh for next time. */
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

  if (url.pathname.endsWith("app.json")) event.respondWith(freshData(request));
  else event.respondWith(cachedShell(request));
});
