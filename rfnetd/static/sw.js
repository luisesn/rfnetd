// Avisos en segundo plano y copia local de la página. Los datos (/api, /stream) nunca se guardan.
"use strict";
const CACHE = "rfnetd-1", KEEP = /\/(leaflet\/.*|symbols\/.*|extra\.js|icon-[^/]*\.png)$/;
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith("rfnetd-") && k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));
self.addEventListener("fetch", e => {
  const page = e.request.mode === "navigate", url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || !(page || KEEP.test(url.pathname))) return;
  e.respondWith((async () => {      // primero la red; la copia solo si no responde
    const key = page ? self.registration.scope : e.request, cache = await caches.open(CACHE);
    try { const r = await fetch(e.request); if (r.ok) e.waitUntil(cache.put(key, r.clone())); return r; }
    catch (err) { const r = await cache.match(key); if (r) return r; throw err; }
  })());
});
self.addEventListener("push", e => {
  let m = {}; try { m = e.data.json(); } catch (err) {}
  e.waitUntil(self.registration.showNotification(m.title || "rfnetd", {body: m.text || "", tag: m.tag, renotify: !!m.tag, icon: "icon-192.png", badge: "icon-badge-96.png", data: {tab: m.tab || "map"}}));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const tab = e.notification.data.tab;
  e.waitUntil((async () => {
    for (const c of await self.clients.matchAll({type: "window", includeUncontrolled: true})) if (c.url.startsWith(self.registration.scope.replace(/\/$/, ""))) { c.postMessage({tab}); return c.focus(); }
    return self.clients.openWindow(self.registration.scope + "#" + tab);
  })());
});
