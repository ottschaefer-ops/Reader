// Keeps the app shell available offline, or when the connection is too slow.
// Feeds are always fetched live.
const CACHE = "reader-v45";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png", "favicon-32.png", "readability.js", "fonts/saira.woff2"];
self.addEventListener("install", e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL.map(u => new Request(u, { cache: "reload" }))))); self.skipWaiting(); });
self.addEventListener("activate", e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE && k !== "reader-flags").map(k => caches.delete(k))))); self.clients.claim(); });
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (u.origin !== location.origin || e.request.method !== "GET") return;
  // The network's copy first, but a weak signal can leave a request hanging: the
  // saved copy is shown after a few seconds. A server's error page is never saved.
  e.respondWith((async () => {
    const saved = () => caches.match(e.request, { ignoreSearch: true });
    const live = fetch(e.request, { cache: "no-cache" }).then(async r => {
      if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {}); return r; }
      return r.status >= 500 ? (await saved()) || r : r;
    });
    const late = new Promise(ok => setTimeout(ok, 3500)).then(saved).then(r => r || live);
    try { return await Promise.race([live, late]); } catch { return (await saved()) || Response.error(); }
  })());
});

// The feed job sends a push when new articles arrive: set the icon count, and
// show the notification iOS requires with every push.
self.addEventListener("push", e => {
  let d = {}; try { d = e.data ? e.data.json() : {}; } catch {}
  const jobs = [self.registration.showNotification(d.title || "Reader", { body: d.body || "New articles", tag: d.digest ? "reader-digest" : "reader-new", icon: "icon-192.png", data: { digest: !!d.digest } })];
  const nav = self.navigator;
  // Tell Reader new articles came, so it refreshes when opened even if it did
  // a few minutes ago.
  jobs.push(caches.open("reader-flags").then(c => c.put("push-at", new Response(String(Date.now())))));
  if (typeof d.badge === "number" && nav && nav.setAppBadge) jobs.push(d.badge > 0 ? nav.setAppBadge(d.badge) : nav.clearAppBadge());
  e.waitUntil(Promise.all(jobs.map(p => Promise.resolve(p).catch(() => {}))));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const digest = !!(e.notification.data && e.notification.data.digest);
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true })
    .then(ws => { if (!ws.length) return self.clients.openWindow(digest ? "./#digest" : "./"); ws[0].postMessage({ type: "refresh", digest }); return ws[0].focus(); }));
});
