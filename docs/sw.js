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
const VERSION = "fp-50.1h1";
const SHELL = `shell-${VERSION}`;
const DATA = `data-${VERSION}`;
const PENDING = "pending-alerts";   // alerts that arrived inside a notification; kept across updates
const PENDING_KEEP = 20;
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
      .then((keys) => Promise.all(keys.filter((k) => k !== SHELL && k !== DATA && k !== PENDING).map((k) => caches.delete(k))))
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

/* A notification from the bot. push.py sends {title, body, url, tag}. Every push must show
   something: iPhone withdraws the permission from an app that receives pushes silently. */
/* An alert that came inside its notification is kept here, so the app can show it the moment the
   notification is tapped - before the data file with it has been published. The newest few are
   kept; the app removes each one once the published copy has arrived. */
async function keepPending(alert) {
  const cache = await caches.open(PENDING);
  await cache.put(new Request(`pending/${encodeURIComponent(alert.id)}`),
                  new Response(JSON.stringify(alert), { headers: { "Content-Type": "application/json" } }));
  const keys = await cache.keys();
  await Promise.all(keys.slice(0, Math.max(0, keys.length - PENDING_KEEP)).map((key) => cache.delete(key)));
  const open = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  open.forEach((client) => client.postMessage({ pending: alert }));
}

self.addEventListener("push", (event) => {
  let note = {};
  try {
    note = event.data ? event.data.json() : {};
  } catch (error) {
    note = { body: event.data ? event.data.text() : "" };
  }
  if (note.alert && note.alert.id) event.waitUntil(keepPending(note.alert).catch(() => {}));
  event.waitUntil(self.registration.showNotification(note.title || "ForexPulse", {
    body: note.body || "",
    icon: "icon-192.png",
    badge: "icon-192.png",
    tag: note.tag || "forexpulse",     // the late analysis replaces the first notice instead of stacking
    renotify: true,
    data: { url: note.url || "" },
  }));
});

/* Tapping one opens the app at that alert. If the app is already open it is brought forward and
   told which screen to show; reloading it would throw away where you were. Only this site's
   addresses are opened, whatever the payload says. */
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const home = new URL("./", self.registration.scope);
  let target = home;
  try {
    const asked = new URL((event.notification.data || {}).url || "./", self.registration.scope);
    if (asked.origin === home.origin) target = asked;
  } catch (error) { /* keep home */ }

  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const app = open.find((client) => new URL(client.url).origin === home.origin);
    if (app) {
      try { await app.focus(); } catch (error) { /* focus is not always allowed; the message still lands */ }
      app.postMessage({ go: target.hash.replace(/^#/, "") || "today" });
      return;
    }
    await self.clients.openWindow(target.href);
  })());
});
