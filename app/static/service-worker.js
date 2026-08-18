"use strict";

const VERSION = "__ASSET_VERSION__";
const CACHE_NAME = `moji-eracuni-${VERSION}`;
const APP_SHELL = [
  "/",
  "/offline.html",
  `/static/app.css?v=${VERSION}`,
  `/static/invoices.css?v=${VERSION}`,
  `/static/spa.css?v=${VERSION}`,
  `/static/spa.js?v=${VERSION}`,
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name.startsWith("moji-eracuni-") && name !== CACHE_NAME).map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(() => caches.match("/offline.html")));
    return;
  }

  if (url.pathname.startsWith("/static/")) {
    event.respondWith(caches.match(request).then((cached) => cached || fetch(request)));
  }
});

self.addEventListener("push", (event) => {
  let data = { title: "Moji eRačuni", body: "Novo obvestilo", url: "/", tag: "moji-eracuni" };
  try {
    if (event.data) data = { ...data, ...event.data.json() };
  } catch (_) {}
  event.waitUntil(self.registration.showNotification(data.title, {
    body: data.body,
    icon: "/static/icons/icon-192.png",
    badge: "/static/icons/icon-192.png",
    tag: data.tag,
    renotify: false,
    data: { url: data.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = new URL(event.notification.data?.url || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const windowClients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const existing = windowClients.find((client) => client.url.startsWith(self.location.origin));

    if (existing) {
      try {
        await existing.focus();
        existing.postMessage({ type: "notification-navigation", url: targetUrl });
        return;
      } catch (_) {
        // Če Android ne more obuditi starega PWA okna, spodaj odpremo novo.
      }
    }

    await self.clients.openWindow(targetUrl);
  })());
});
