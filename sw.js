// Service worker : le jeu fonctionne hors connexion une fois installé.
const CACHE = 'cart-boosted-v34';
const FILES = ['./', 'Cart-Boosted.html', 'three.min.js', 'manifest.webmanifest', 'icon-192.png', 'icon-512.png', 'logo.png'];
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES)).then(() => self.skipWaiting())); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener('fetch', e => {
  if (new URL(e.request.url).origin !== location.origin) return;  // les sites extérieurs ne passent pas par ici
  if (e.request.method !== 'GET' || /\/(api\/|healthz)/.test(new URL(e.request.url).pathname)) return;  // jamais de réponse serveur périmée
  e.respondWith(fetch(e.request).then(r => { const copy = r.clone(); if (r.ok) caches.open(CACHE).then(c => c.put(e.request, copy)); return r; }).catch(() => caches.match(e.request)));
});
