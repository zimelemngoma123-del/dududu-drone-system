const CACHE_NAME = "dududu-patient-v2";
const ASSETS = [
  "/app/patient.html",
  "/app/manifest.json",
  "/app/icon.svg"
];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(ASSETS)));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil(
    caches.keys().then(ks =>
      Promise.all(ks.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", e => {
  if (e.request.method !== "GET") return;
  e.respondWith(
    fetch(e.request)
      .then(r => {
        const cl = r.clone();
        caches.open(CACHE_NAME).then(c => c.put(e.request, cl));
        return r;
      })
      .catch(() => caches.match(e.request))
  );
})