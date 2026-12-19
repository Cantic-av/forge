const CACHE = "forge-v27";
const ASSETS = [
  "./", "./index.html", "./manifest.webmanifest",
  "./icon-180.png", "./icon-192.png", "./icon-512.png", "./favicon.ico"
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(ASSETS)));
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

// fitness.cantic.co (v22) : l'app est derrière la connexion Face ID. Les pages de connexion ne
// passent jamais par le service worker, et seule une vraie réponse de l'app entre dans le cache
// (jamais une redirection vers la connexion ni la page de connexion elle-même).
const APP_PATHS = new Set(ASSETS.map((a) => new URL(a, self.registration.scope).pathname));
const CONNEXION = /^\/(connexion|deconnexion)(\/|$)/;
const bonne = (resp) => resp && resp.ok && resp.type === "basic" && !resp.redirected;

self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET") return;
  const url = new URL(e.request.url);
  if (url.origin === self.location.origin && CONNEXION.test(url.pathname)) return;
  // v24 : l'API (analyse des repas, sauvegarde) ne passe jamais par le cache.
  if (url.origin === self.location.origin && url.pathname.startsWith("/api/")) return;
  // La page elle-même : réseau d'abord (nouvelle version visible dès l'ouverture), cache si hors ligne.
  if (e.request.mode === "navigate") {
    e.respondWith(
      fetch(e.request, { cache: "no-cache" })
        .then((resp) => {
          if (bonne(resp)) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put("./index.html", copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() => caches.match("./index.html").then((r) => r || caches.match("./")))
    );
    return;
  }
  // v27 : seules les ressources de l'app passent par le cache. Le reste (polices, ressources ajoutées par le
  // navigateur, chemins inconnus) va au réseau sans être stocké : le cache ne grossit plus à chaque visite.
  if (url.origin !== self.location.origin || !APP_PATHS.has(url.pathname)) return;
  e.respondWith(
    caches.match(e.request).then((hit) => {
      if (hit) return hit;
      return fetch(e.request)
        .then((resp) => {
          if (bonne(resp)) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put(e.request, copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() => Response.error());
    })
  );
});
