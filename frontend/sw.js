/* Jay's Graphic Arts — service worker (v1.2).
   Offline resilience for the PUBLIC storefront:
   - App shell (/, /frontend/*, manifest, icon): cache-first, so the
     public pages load when the network/data is down (after a first
     visit, which is what populates the cache).
   - GET /api/public (the public catalog): stale-while-revalidate —
     serve the cached catalog at once offline, refresh in the
     background when online.
   - The outbox script is precached with the shell, so queued actions
     can be listed and replayed offline/online.
   - Everything else is NETWORK-ONLY and never cached: all POSTs,
     /api/health, orders, auth, and every owner route. Order data,
     payments, and owner pages are never served from cache as if
     they were fresh — the owner console shows its own clearly
     marked saved copy instead (see owner.js). The owner console
     HTML itself is deliberately NOT precached: it is served only
     at the unguessable owner route, and the console needs a
     connection to sign in anyway. */
const CACHE = "jga-store-v2";
const SHELL = [
  "/",
  "/frontend/index.html",
  "/frontend/app.js",
  "/frontend/outbox.js",
  "/frontend/style.css",
  "/frontend/manifest.json",
  "/frontend/icon.svg",
  "/frontend/owner.js",
];

self.addEventListener("install", function (e) {
  e.waitUntil(
    caches.open(CACHE).then(function (cache) {
      return cache.addAll(SHELL);
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (e) {
  e.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE; })
        .map(function (k) { return caches.delete(k); }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (e) {
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return; // third parties: untouched
  if (e.request.method !== "GET") return; // POSTs etc: network only

  if (url.pathname === "/api/public") {
    // Stale-while-revalidate: cached catalog at once, refresh behind.
    e.respondWith(
      caches.open(CACHE).then(function (cache) {
        return cache.match(e.request).then(function (cached) {
          const refresh = fetch(e.request).then(function (resp) {
            if (resp && resp.ok) cache.put(e.request, resp.clone());
            return resp;
          }).catch(function () { return cached; });
          return cached || refresh;
        });
      })
    );
    return;
  }

  const isShell = url.pathname === "/" ||
    url.pathname === "/frontend/sw.js" ||
    url.pathname.startsWith("/frontend/");
  if (isShell) {
    // Cache-first for the shell, refreshed in the background.
    e.respondWith(
      caches.open(CACHE).then(function (cache) {
        return cache.match(e.request).then(function (cached) {
          const refresh = fetch(e.request).then(function (resp) {
            if (resp && resp.ok) cache.put(e.request, resp.clone());
            return resp;
          }).catch(function () { return cached; });
          if (cached) return cached;
          return refresh;
        });
      })
    );
    return;
  }
  // All other GETs (health, orders, owner API): network only, no cache.
});
