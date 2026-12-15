/* Service worker: makes the site an installable app that opens instantly and says so when offline.
 * Served from /sw.js (root scope) by the server, which fills in __BUILD__ and __SHELL__.
 *
 *   app files (/static/*)       stale-while-revalidate: instant, refreshed in the background
 *   the page itself (/)         network first, cached copy when offline
 *   stops / routes lists        stale-while-revalidate (big, change rarely)
 *   everything else (/api, ws)  never cached: live data must be live
 */
const BUILD = '__BUILD__';
const CACHE = 'bus-shell-' + BUILD;
const SHELL = __SHELL__;
const SWR = ['/api/stops/all', '/api/routes'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  // No skipWaiting here: a new version waits until the page asks for it (so we never swap files mid-trip).
});
self.addEventListener('message', (e) => { if (e.data === 'skip-waiting') self.skipWaiting(); });
self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k.startsWith('bus-shell-') && k !== CACHE) await caches.delete(k);
    await self.clients.claim();
  })());
});

async function swr(req) {
  const cache = await caches.open(CACHE);
  const hit = await cache.match(req, { ignoreSearch: true });
  const net = fetch(req).then((r) => { if (r.ok) cache.put(req, r.clone()); return r; }).catch(() => null);
  return hit || (await net) || new Response('', { status: 503 });
}

self.addEventListener('fetch', (e) => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin) return; // map tiles etc. go straight to the network
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).then((r) => { const c = r.clone(); caches.open(CACHE).then((x) => x.put('/', c)); return r; })
      .catch(async () => (await caches.match('/')) || new Response('Offline', { status: 503 })));
  } else if (url.pathname.startsWith('/static/') || SWR.includes(url.pathname)) {
    e.respondWith(swr(req));
  }
});
