const CACHE_NAME = "tsl-shell-20261216-7";
const APP_SHELL = [
  "/static/styles.css?v=20261216-system-push1",
  "/static/workspace.css?v=20261216-ui-fixes1",
  "/static/shell.css?v=20261127-corporate-ui1",
  "/static/dashboard.css?v=20261206-dashboard-ui3",
  "/static/corporate.css?v=20261216-brand-checklists2",
  "/static/emoji.js?v=20261025-emoji",
  "/static/app.js?v=20261216-system-push2",
  "/static/workspace.js?v=20261216-international-days1",
  "/static/attendance.js?v=20261127-corporate-ui1",
  "/static/dashboard.js?v=20261215-dashboard-fast1",
  "/static/manifest.webmanifest",
  "/static/pwa-icon-192.png",
  "/static/pwa-icon-512.png",
  "/static/offline.html",
  "/public/logo.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith("tsl-shell-") && key !== CACHE_NAME)
          .map((key) => caches.delete(key)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname === "/service-worker.js") return;

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).then(async (response) => {
        if (response.ok && response.headers.get("content-type")?.includes("text/html")) {
          const cache = await caches.open(CACHE_NAME);
          await cache.put("/", response.clone());
        }
        return response;
      }).catch(async () => (
        await caches.match(request)
        || await caches.match("/")
        || await caches.match("/static/offline.html")
      )),
    );
    return;
  }

  if (url.pathname.startsWith("/static/") || url.pathname.startsWith("/public/")) {
    event.respondWith(
      caches.match(request).then((cached) => cached || fetch(request)),
    );
  }
});

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { body: event.data?.text() || "" };
  }
  const options = {
    body: data.body || "Open the workspace to review this update.",
    icon: "/static/pwa-icon-512.png",
    badge: "/static/pwa-icon-512.png",
    timestamp: Date.parse(data.created_at) || Date.now(),
    tag: data.notification_id
      ? `${data.notification_id}:${data.created_at || ""}`
      : undefined,
    renotify: true,
    data: { target_url: data.target_url || "/#notifications" },
  };
  event.waitUntil(
    self.registration.showNotification(data.title || "The Social Links", options),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const requested = new URL(
    event.notification.data?.target_url || "/#notifications",
    self.location.origin,
  );
  const target = requested.origin === self.location.origin
    ? requested.href
    : new URL("/#notifications", self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(async (clients) => {
      for (const client of clients) {
        if (client.url.startsWith(self.location.origin) && "focus" in client) {
          await client.navigate(target);
          return client.focus();
        }
      }
      return self.clients.openWindow(target);
    }),
  );
});
