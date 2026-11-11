self.addEventListener('install', event => { self.skipWaiting(); });
self.addEventListener('activate', event => { event.waitUntil(self.clients.claim()); });
self.addEventListener('push', event => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_) { data = {body: event.data ? event.data.text() : ''}; }
  const title = data.title || 'ForexPulse';
  const options = {
    body: data.body || 'You have a new calendar alert.',
    icon: '/icon.svg',
    badge: '/icon.svg',
    tag: data.tag || 'forexpulse-alert',
    data: { url: data.url || '/' },
    renotify: true
  };
  event.waitUntil(self.registration.showNotification(title, options));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || '/', self.location.origin).href;
  event.waitUntil(clients.matchAll({type:'window', includeUncontrolled:true}).then(list => {
    for (const client of list) { if (client.url.startsWith(self.location.origin) && 'focus' in client) return client.focus(); }
    return clients.openWindow ? clients.openWindow(target) : undefined;
  }));
});