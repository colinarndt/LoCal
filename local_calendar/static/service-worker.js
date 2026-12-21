const CACHE_NAME = "local-shell-v4";
// Alert notifications: a ticket in the Navis alert style for the large image
// (the app icon already sits beside it), and a white-on-transparent mark for
// Android's status bar (it draws the badge from the alpha channel only).
const ALERT_ICON = "/static/notify-ticket-192.png";
const ALERT_BADGE = "/static/badge-96.png";
const SHELL_ASSETS = [
  "/static/icon.svg",
  "/static/icon.png",
  "/static/icon-192.png",
  "/static/icon-512.png",
  ALERT_ICON,
  ALERT_BADGE,
  "/static/offline.html",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(
        names.filter((name) => name !== CACHE_NAME)
          .map((name) => caches.delete(name))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;

  // Event data, API responses, and media are private and mutable. Never put
  // them in a shared browser cache; the worker only provides an app icon and a
  // useful offline screen when the hosted service cannot be reached.
  if (event.request.mode === "navigate") {
    event.respondWith(
      fetch(event.request).catch(() => caches.match("/static/offline.html"))
    );
    return;
  }

  if (SHELL_ASSETS.includes(url.pathname)) {
    event.respondWith(caches.match(event.request).then((hit) => hit || fetch(event.request)));
  }
});

// --- tour-date alerts (Web Push; sent by local_calendar/webpush.py) ----------
// Payload: {title, body, url?, tag?, kind?} from notifications.web_push_payload.

/**
 * Chrome downloads a notification's images from the site when it shows it, and
 * LoCal is reachable only over Tailscale, so a phone off the tailnet would get a
 * grey letter tile. Hand it the copy cached at install time as a data: URL.
 */
async function inlineImage(path) {
  try {
    const hit = await caches.match(path);
    if (!hit) return path;
    const bytes = new Uint8Array(await hit.arrayBuffer());
    let binary = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return `data:${hit.headers.get("Content-Type") || "image/png"};base64,${btoa(binary)}`;
  } catch {
    return path;
  }
}

/** Ticket links are other sites; only ever open http(s) ones. */
function webUrl(raw) {
  try {
    const url = new URL(raw);
    if (url.protocol === "https:" || url.protocol === "http:") return url.href;
  } catch {
    // fall through
  }
  return null;
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { body: event.data ? event.data.text() : "" };
  }

  event.waitUntil((async () => {
    const url = webUrl(data.url);
    const options = {
      body: data.body || "",
      icon: await inlineImage(ALERT_ICON),
      badge: await inlineImage(ALERT_BADGE),
      data: { url },
    };
    if (url) options.actions = [{ action: "tickets", title: "Get tickets" }];
    if (data.tag) {
      options.tag = data.tag;
      // A changed date replaces the older notification, and should still alert.
      options.renotify = true;
    }
    await self.registration.showNotification(data.title || "LoCal", options);
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = webUrl(event.notification.data && event.notification.data.url);

  event.waitUntil((async () => {
    // With a ticket link, both the body and the button open it.
    if (url) {
      await self.clients.openWindow(url);
      return;
    }
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const open = windows.find((client) => new URL(client.url).origin === self.location.origin);
    if (open) {
      await open.focus();
      return;
    }
    await self.clients.openWindow("/");
  })());
});
