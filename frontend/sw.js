const VERSION = "{{version}}";
const VERSION_HEADER = "X-App-Version";
const SHELL_CACHE = `trainspotter-shell-${VERSION}`;
const LIBRARY_CACHE = "trainspotter-libraries-v1";
const KNOWN_CACHES = [SHELL_CACHE, LIBRARY_CACHE];

const SHELL_FILES = [
  "index.html",
  `app.js?v=${VERSION}`,
  `style.css?v=${VERSION}`,
  "manifest.webmanifest",
  "favicon.ico",
  "icons/favicon.svg",
  "icons/icon.svg",
  "icons/icon-192.png",
  "icons/icon-512.png",
  "icons/apple-touch-icon.png",
];

const VERSIONED_LIBRARIES = [
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
];

async function fetchOfThisVersion(file) {
  const response = await fetch(file, { cache: "reload" });
  if (!response.ok || response.headers.get(VERSION_HEADER) !== VERSION) {
    throw new Error(`${file} nie pochodzi z wersji ${VERSION}`);
  }
  return response;
}

async function cacheWholeShell() {
  const responses = await Promise.all(SHELL_FILES.map(fetchOfThisVersion));
  const cache = await caches.open(SHELL_CACHE);
  await Promise.all(SHELL_FILES.map((file, i) => cache.put(file, responses[i])));
}

self.addEventListener("install", (event) => {
  event.waitUntil(Promise.all([
    cacheWholeShell(),
    caches.open(LIBRARY_CACHE).then((cache) => cache.addAll(VERSIONED_LIBRARIES)),
  ]).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((n) => !KNOWN_CACHES.includes(n)).map((n) => caches.delete(n))))
      .then(() => self.clients.claim()),
  );
});

function isLiveData(url) {
  return url.origin === self.location.origin && url.pathname.startsWith("/api/");
}

function isAppShell(url) {
  return url.origin === self.location.origin;
}

function isVersionedLibrary(url) {
  return VERSIONED_LIBRARIES.includes(url.href);
}

async function networkWithOfflineShell(request) {
  try {
    return await fetch(request);
  } catch (offline) {
    const cache = await caches.open(SHELL_CACHE);
    const cached = await cache.match(request.mode === "navigate" ? "index.html" : request);
    if (cached) return cached;
    throw offline;
  }
}

async function cacheFirst(request) {
  const cached = await caches.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) (await caches.open(LIBRARY_CACHE)).put(request, response.clone());
  return response;
}

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (isLiveData(url)) return;
  if (isVersionedLibrary(url)) event.respondWith(cacheFirst(event.request));
  else if (isAppShell(url)) event.respondWith(networkWithOfflineShell(event.request));
});
