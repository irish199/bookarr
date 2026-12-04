// Bookarr service worker: lets Android install the app. Network only, so data is always live.
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).origin !== location.origin) return;
  e.respondWith(fetch(e.request).catch(() => new Response(
    '<body style="background:#111827;color:#e5e7eb;font-family:system-ui;display:grid;place-items:center;height:100vh"><div>Bookarr is offline. Check your connection.</div></body>',
    {headers: {'Content-Type': 'text/html'}})));
});
