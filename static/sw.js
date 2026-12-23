// Service worker: the app opens instantly from the saved copy, even if the Render server is asleep.
// Files are served from the saved copy immediately and refreshed in the background
// (a new version appears the next time the app is opened). API calls are never cached.
<<<<<<< HEAD
const CACHE = "workout-tracker-v38";
=======
const CACHE = "workout-tracker-v40";
>>>>>>> b99532a (google map)
const SHELL = [
  "/", "/static/manifest.json", "/static/icon-192.png", "/static/icon-512.png",
  "/static/icon-maskable-192.png", "/static/icon-maskable-512.png", "/static/apple-touch-icon.png", "/static/favicon-64.png",
  "/static/exercises/mon-bodyweight-squats.webp",
  "/static/exercises/mon-reverse-lunges.webp",
  "/static/exercises/mon-glute-bridges.webp",
  "/static/exercises/mon-plank.webp",
  "/static/exercises/mon-lying-leg-raises.webp",
  "/static/exercises/tue-brisk-walk.webp",
  "/static/exercises/tue-reverse-lunges.webp",
  "/static/exercises/tue-squat-pulses.webp",
  "/static/exercises/tue-side-lunges.webp",
  "/static/exercises/wed-push-ups.webp",
  "/static/exercises/wed-pike-push-ups.webp",
  "/static/exercises/wed-table-or-backpack-rows.webp",
  "/static/exercises/wed-chair-dips.webp",
  "/static/exercises/wed-superman-hold.webp",
  "/static/exercises/wed-dead-bug.webp",
  "/static/exercises/thu-steps.webp",
  "/static/exercises/thu-light-stretching.webp",
  "/static/exercises/fri-bulgarian-split-squats.webp",
  "/static/exercises/fri-step-ups.webp",
  "/static/exercises/fri-sumo-squats.webp",
  "/static/exercises/fri-single-leg-glute-bridges.webp",
  "/static/exercises/fri-wall-sit.webp",
  "/static/exercises/fri-standing-calf-raises.webp",
  "/static/exercises/sat-jumping-jacks.webp",
  "/static/exercises/sat-squat-jumps.webp",
  "/static/exercises/sat-high-knees.webp",
  "/static/exercises/sat-mountain-climbers.webp",
  "/static/exercises/sat-skater-hops.webp",
  "/static/exercises/sat-step-back-burpees.webp"
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname === "/sw.js") return;

  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const cached = await cache.match(req, { ignoreSearch: true });
    const net = fetch(req)
      .then((res) => {
        if (res && res.ok) { cache.put(req, res.clone()); return res; }
        return cached || res;               // server error page (for example while waking up): prefer the saved copy
      })
      .catch(() => cached || null);
    e.waitUntil(net.catch(() => null));     // keep refreshing the saved copy in the background
    if (cached) return cached;              // open instantly, never wait for a sleeping server
    const res = await net;
    if (res) return res;
    if (req.mode === "navigate") { const home = await cache.match("/"); if (home) return home; }
    return Response.error();
  })());
});
