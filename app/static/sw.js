// Stockvane service worker: makes the app installable and keeps the look cached.
// Stock data is always fetched live, never served from cache.
const CACHE = 'stockvane-v5';
const ASSETS = ['/static/style.css?v=5', '/static/app.js?v=5', '/static/icons/icon-192.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  if (self.registration.navigationPreload) self.registration.navigationPreload.enable();
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(caches.match(e.request).then(hit => hit || fetch(e.request)));
    return;
  }
  // Pages: always go to the network. If offline, show a simple message.
  if (e.request.mode === 'navigate') {
    e.respondWith(Promise.resolve(e.preloadResponse).then(r => r || fetch(e.request)).catch(() => new Response(
      '<meta name=viewport content="width=device-width"><body style="font-family:system-ui;padding:40px;text-align:center">' +
      '<h2>You\'re offline</h2><p>Stockvane needs an internet connection to show live stock.</p></body>',
      { headers: { 'Content-Type': 'text/html' } })));
  }
});
