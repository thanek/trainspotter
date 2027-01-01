const APP_VERSION = document.querySelector('meta[name="app-version"]').content;
const VERSION_HEADER = "X-App-Version";
const RELOADED_FOR_KEY = "trainspotter.reloadedForVersion";
const KEEP_VIEW_KEY = "trainspotter.keepViewAfterReload";
const POZNAN = { lon: 16.9252, lat: 52.4064 };
const DEFAULT_RADIUS_KM = 15;
const MIN_USER_VIEW_RADIUS_KM = 1.5;
const TRACK_VIEW_MARGIN = 1.3;
const NEAREST_TRACK_TIMEOUT_MS = 4000;
const FIX_FRESH_MS = 30000;
const PRECISE_ENOUGH_M = 100;
const AUTO_LOCATE_TIMEOUT_MS = 5000;
const MANUAL_LOCATE_TIMEOUT_MS = 20000;
const REFRESH_INTERVAL_MS = 20000;
const GPS_PENDING_REFRESH_MS = 2000;
const MOVE_DEBOUNCE_MS = 300;
const ROUTE_TIMEOUT_MS = 20000;
const LATE_THRESHOLD_MIN = 5;
const LABELS_MIN_ZOOM = 10;
const COVERAGE_MARGIN_KM = 30;
const KM_PER_DEGREE_LAT = 111.32;

const statusEl = document.getElementById("status");
const css = getComputedStyle(document.documentElement);
const color = (name) => css.getPropertyValue(name).trim();

function boundsAround({ lon, lat }, radiusKm) {
  const dLat = radiusKm / KM_PER_DEGREE_LAT;
  const dLon = radiusKm / (KM_PER_DEGREE_LAT * Math.cos((lat * Math.PI) / 180));
  return L.latLngBounds([lat - dLat, lon - dLon], [lat + dLat, lon + dLon]);
}

const map = L.map("map", { preferCanvas: true, zoomSnap: 0.5, zoomControl: false });
L.control.zoom({ position: "topright" }).addTo(map);
map.fitBounds(boundsAround(POZNAN, DEFAULT_RADIUS_KM));
map.attributionControl.addAttribution('Dane: <a href="https://mkuran.pl/gtfs/">PKP PLK, WKD / mkuran.pl</a>');
map.attributionControl.addAttribution('GPS: <a href="https://odt.org.pl/pl/data">KD, ŁKA, KMŁ / ODT</a>');

L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  className: "base-tiles",
  attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);
L.tileLayer("https://{s}.tiles.openrailwaymap.org/standard/{z}/{x}/{y}.png", {
  maxZoom: 19,
  subdomains: "abc",
  opacity: 0.9,
  attribution: '<a href="https://www.openrailwaymap.org/">OpenRailwayMap</a> (CC-BY-SA)',
}).addTo(map);

let coverageBounds = null;

function limitZoomOutToCoverage() {
  if (!coverageBounds) return;
  map.setMinZoom(0);
  map.setMinZoom(map.getBoundsZoom(coverageBounds));
}

async function loadCoverage() {
  if (coverageBounds) return;
  const res = await fetch("/api/v1/coverage");
  if (!res.ok) return;
  const [minLon, minLat, maxLon, maxLat] = (await res.json()).bbox;
  coverageBounds = boundsAround({ lon: minLon, lat: minLat }, COVERAGE_MARGIN_KM)
    .extend(boundsAround({ lon: maxLon, lat: maxLat }, COVERAGE_MARGIN_KM));
  limitZoomOutToCoverage();
}

map.on("resize", limitZoomOutToCoverage);

const userLocationLayer = L.layerGroup().addTo(map);
let locationWatchId = null;
let lastFix = null;
let framingUser = false;
let framedAccuracyM = Infinity;
let locatingAttempt = null;
let locateButton = null;

function finishLocating() {
  locatingAttempt?.abort();
  locatingAttempt = null;
  locateButton.classList.remove("locating");
}

function giveUpLocating(message) {
  stopFramingUser();
  statusEl.textContent = message;
}

async function locationPermissionDecided(signal) {
  const permission = await navigator.permissions?.query({ name: "geolocation" }).catch(() => null);
  if (permission?.state !== "prompt") return;
  await new Promise((resolve) => permission.addEventListener("change", resolve, { once: true, signal }));
}

async function limitLocatingTime(timeoutMs) {
  finishLocating();
  const attempt = new AbortController();
  locatingAttempt = attempt;
  locateButton.classList.add("locating");
  await locationPermissionDecided(attempt.signal);
  if (attempt.signal.aborted) return;
  const deadline = setTimeout(() => giveUpLocating("Nie udało się ustalić położenia. Przycisk ◎ spróbuje ponownie."),
    timeoutMs);
  attempt.signal.addEventListener("abort", () => clearTimeout(deadline));
}

function drawUserLocation({ lat, lon, accuracyM }) {
  userLocationLayer.clearLayers();
  L.circle([lat, lon], {
    radius: accuracyM, color: color("--user"), weight: 1, fillOpacity: 0.1, interactive: false,
  }).addTo(userLocationLayer);
  L.marker([lat, lon], {
    icon: L.divIcon({ className: "user-location", iconSize: [18, 18] }),
    interactive: false, keyboard: false, zIndexOffset: 10000,
  }).addTo(userLocationLayer);
}

async function radiusReachingNearestTrack({ lat, lon }) {
  try {
    const res = await fetch(`/api/v1/nearest-track?${new URLSearchParams({ lat, lon })}`,
      { signal: AbortSignal.timeout(NEAREST_TRACK_TIMEOUT_MS) });
    if (!res.ok) return DEFAULT_RADIUS_KM;
    const { distanceKm } = await res.json();
    return Math.max(MIN_USER_VIEW_RADIUS_KM, distanceKm * TRACK_VIEW_MARGIN);
  } catch {
    return DEFAULT_RADIUS_KM;
  }
}

async function frameUser(fix) {
  const isStale = Date.now() - fix.timestamp > FIX_FRESH_MS;
  framedAccuracyM = isStale ? Infinity : fix.accuracyM;
  const radiusKm = await radiusReachingNearestTrack(fix);
  if (framingUser) map.fitBounds(boundsAround(fix, radiusKm), { animate: false });
}

function isMuchBetterThanFramed(fix) {
  return framedAccuracyM > PRECISE_ENOUGH_M && fix.accuracyM < framedAccuracyM / 2;
}

function handlePosition({ coords, timestamp }) {
  lastFix = { lat: coords.latitude, lon: coords.longitude, accuracyM: coords.accuracy, timestamp };
  finishLocating();
  drawUserLocation(lastFix);
  if (framingUser && isMuchBetterThanFramed(lastFix)) frameUser(lastFix);
}

function handlePositionError(error) {
  if (framingUser && !lastFix) statusEl.textContent = "Brak zgody na lokalizację albo jest niedostępna.";
  if (error.code !== error.PERMISSION_DENIED) return;
  stopFramingUser();
  navigator.geolocation.clearWatch(locationWatchId);
  locationWatchId = null;
  lastFix = null;
  userLocationLayer.clearLayers();
}

function watchUserLocation(timeoutMs = AUTO_LOCATE_TIMEOUT_MS) {
  if (!("geolocation" in navigator)) {
    giveUpLocating("Ta przeglądarka nie udostępnia lokalizacji.");
    return;
  }
  if (locationWatchId === null) {
    locationWatchId = navigator.geolocation.watchPosition(handlePosition, handlePositionError,
      { enableHighAccuracy: true });
  }
  if (lastFix) return;
  navigator.geolocation.getCurrentPosition(
    (position) => { if (!lastFix) handlePosition(position); },
    () => {},
    { enableHighAccuracy: false, maximumAge: FIX_FRESH_MS, timeout: timeoutMs },
  );
}

function startFramingUser(timeoutMs) {
  framingUser = true;
  framedAccuracyM = Infinity;
  if (lastFix) frameUser(lastFix);
  else limitLocatingTime(timeoutMs);
  watchUserLocation(timeoutMs);
}

function stopFramingUser() {
  framingUser = false;
  finishLocating();
}

for (const gesture of ["pointerdown", "wheel", "keydown"]) {
  map.getContainer().addEventListener(gesture, stopFramingUser, { capture: true, passive: true });
}

const LocateControl = L.Control.extend({
  options: { position: "topright" },
  onAdd() {
    const button = L.DomUtil.create("button", "map-button");
    button.type = "button";
    button.title = "Pokaż mnie i najbliższą linię kolejową";
    button.setAttribute("aria-label", button.title);
    button.textContent = "◎";
    L.DomEvent.disableClickPropagation(button);
    button.addEventListener("click", () => {
      stopFollowing();
      statusEl.textContent = "Ustalam położenie…";
      startFramingUser(MANUAL_LOCATE_TIMEOUT_MS);
    });
    locateButton = button;
    return button;
  },
});
new LocateControl().addTo(map);

const trainsLayer = L.layerGroup().addTo(map);
const routeLayer = L.layerGroup().addTo(map);
const routeStopsLayer = L.layerGroup().addTo(map);
map.createPane("routeStops").style.zIndex = 550;
const trainPopup = L.popup({ offset: [0, -4], autoPan: false });
let selectedTrainId = null;

function basisOf(p) {
  return p.position.estimate?.basedOn ?? "gps";
}

function isLate(p) {
  return (p.delayMinutes ?? 0) >= LATE_THRESHOLD_MIN;
}

function labelOf(p) {
  return [p.category, p.number].filter(Boolean).join(" ");
}

function markerRadius() {
  return Math.max(3, Math.min(9, map.getZoom() - 4));
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

function formatAge(iso) {
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  return minutes <= 0 ? "przed chwilą" : `${minutes} min temu`;
}

const BASIS_LABEL = {
  gps: "GPS",
  confirmed: "szacowana (ostatni przejazd potwierdzony przez PLK)",
  forecast: "szacowana (prognoza)",
  schedule: "szacowana (wg rozkładu)",
};

const SOURCE_LABEL = {
  "wkd-mkuran": "WKD / mkuran.pl",
  "gps-kd": "Koleje Dolnośląskie / ODT",
  "gps-lka": "Łódzka Kolej Aglomeracyjna / ODT",
  "gps-kml": "Koleje Małopolskie / ODT",
};

const STATUS_LABEL = {
  moving: "w drodze",
  at_stop: "na stacji",
  held: "czeka na potwierdzenie PLK",
  unknown: "",
};

function trainIdentifier({ carrierId, number }) {
  return carrierId && number ? `${carrierId}-${number.split("/")[0]}` : null;
}

function appUrl(params) {
  return `${location.origin}${location.pathname}?${new URLSearchParams(params)}`;
}

function shareButtonHtml(url) {
  return url ? `<button type="button" class="share-button" data-url="${escapeHtml(url)}">Udostępnij</button>` : "";
}

let loadingRouteTrainId = null;
let failedRouteTrainId = null;

function routeButtonText(trainId) {
  if (trainId === loadingRouteTrainId) return "Pobieram…";
  return trainId === failedRouteTrainId ? "Ponów trasę" : "Trasa";
}

function routeButtonHtml(trainId) {
  if (!trainId) return "";
  const loading = trainId === loadingRouteTrainId;
  return `<button type="button" class="route-button${loading ? " loading" : ""}" aria-busy="${loading}"
    data-train-id="${escapeHtml(trainId)}">${routeButtonText(trainId)}</button>`;
}

function redrawRouteButtons() {
  for (const button of document.querySelectorAll(".route-button")) {
    button.outerHTML = routeButtonHtml(button.dataset.trainId);
  }
}

function trainActionsHtml(train, url) {
  return `<div class="popup-actions">${shareButtonHtml(url)}${routeButtonHtml(train.trainId)}</div>`;
}

function trainShareUrl(train) {
  const identifier = trainIdentifier(train);
  return identifier ? appUrl({ follow: identifier }) : null;
}

function stationShareUrl(station) {
  return station.stationId ? appUrl({ station: station.stationId }) : null;
}

function popupHtml(p) {
  const position = p.position;
  const est = position.estimate;
  const delay = p.delayMinutes == null ? "" :
    `<p class="${isLate(p) ? "late" : ""}">Opóźnienie: ${p.delayMinutes} min</p>`;
  const segment = !est ? "" :
    `<p>${escapeHtml(est.fromStop)}${est.fromStop !== est.toStop ? ` → ${escapeHtml(est.toStop)}` : ""}</p>`;
  const observed = position.observedAt ? ` · ${formatAge(position.observedAt)}` : "";
  return `<div class="popup">
    <h2>${escapeHtml(labelOf(p))} ${escapeHtml(p.name)}</h2>
    <p class="muted">${escapeHtml(p.carrier)}</p>
    ${p.origin ? `<p>${escapeHtml(p.origin)} → ${escapeHtml(p.destination)}</p>` : ""}
    ${delay}
    <p>${escapeHtml(STATUS_LABEL[p.status] ?? p.status)}</p>
    ${segment}
    <p class="muted">Pozycja: ${escapeHtml(BASIS_LABEL[basisOf(p)])}<br>
      Źródło: ${escapeHtml(SOURCE_LABEL[position.source] ?? position.source)}${observed}</p>
    ${trainActionsHtml(p, trainShareUrl(p))}
  </div>`;
}

const SHARE_FEEDBACK_MS = 2000;

function copyWithTextarea(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  const copied = document.execCommand("copy");
  area.remove();
  return copied;
}

async function copyToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return copyWithTextarea(text);
}

document.addEventListener("click", async (e) => {
  const button = e.target.closest(".share-button");
  if (!button) return;
  const url = button.dataset.url;
  const copied = await copyToClipboard(url).catch(() => false);
  if (!copied) {
    window.prompt("Skopiuj link do pociągu:", url);
    return;
  }
  button.textContent = "Skopiowano link ✓";
  setTimeout(() => { button.textContent = "Udostępnij"; }, SHARE_FEEDBACK_MS);
});

const STOP_LABELS_MIN_ZOOM = 8;
let routeTrainId = null;
let routeStops = null;

function clearRoute() {
  routeTrainId = null;
  routeStops = null;
  routeLayer.clearLayers();
  routeStopsLayer.clearLayers();
}

function stopLabelHtml(stop, index, count) {
  const time = index === count - 1 ? stop.arrival : stop.departure;
  return `${escapeHtml(stop.name)}${time ? ` <span class="stop-time">${clockTime(time)}</span>` : ""}`;
}

const STOP_HIT_AREA_PX = 32;

function routeStopIcon(stop, i, count, progress, showAllLabels) {
  const passed = progress === "passed";
  const nearTrain = progress === "current" || progress === "next";
  const highlighted = nearTrain || i === 0 || i === count - 1;
  const classes = ["stop-dot", passed && "passed", nearTrain && "near-train", highlighted && "highlighted"]
    .filter(Boolean).join(" ");
  const label = showAllLabels || highlighted
    ? `<span class="stop-label${passed ? " passed" : ""}">${stopLabelHtml(stop, i, count)}</span>` : "";
  return L.divIcon({
    className: "route-stop-icon",
    html: `<span class="${classes}"></span>${label}`,
    iconSize: [STOP_HIT_AREA_PX, STOP_HIT_AREA_PX],
  });
}

function drawRouteStops() {
  routeStopsLayer.clearLayers();
  if (!routeStops) return;
  const progress = displayProgress(routeStops);
  const count = routeStops.length;
  const showAllLabels = map.getZoom() >= STOP_LABELS_MIN_ZOOM;
  routeStops.forEach((stop, i) => {
    const [lon, lat] = stop.coordinates;
    const icon = routeStopIcon(stop, i, count, progress[i], showAllLabels);
    const marker = L.marker([lat, lon], { icon, pane: "routeStops", keyboard: false, title: stop.name });
    marker.on("click", () => openRouteStopStation(stop));
    routeStopsLayer.addLayer(marker);
  });
}

async function refreshRouteStops() {
  const trainId = routeTrainId;
  if (!routeStops || !trainId) return;
  const detail = await fetchTrainDetail(trainId);
  if (!detail || routeTrainId !== trainId) return;
  routeStops = detail.stops;
  drawRouteStops();
}

map.on("zoomend", drawRouteStops);
map.on("click", function clearRouteOnBareMapClick() {
  clearRoute();
});

async function showRoute(trainId) {
  clearRoute();
  routeTrainId = trainId;
  const res = await fetch(`/api/v1/trains/${encodeURIComponent(trainId)}`);
  if (!res.ok || routeTrainId !== trainId) return null;
  const detail = await res.json();
  const latLngs = detail.route.coordinates.map(([lon, lat]) => [lat, lon]);
  const line = L.polyline(latLngs, { color: color("--route"), weight: 6, opacity: 0.85, interactive: false });
  line.addTo(routeLayer);
  routeStops = detail.stops;
  drawRouteStops();
  return { bounds: line.getBounds(), stops: detail.stops };
}

const urlState = {
  read() {
    const params = new URLSearchParams(location.search);
    const [lat, lon, zoom] = ["lat", "lon", "z"].map((k) => Number.parseFloat(params.get(k)));
    const viewIsValid = Math.abs(lat) <= 90 && Math.abs(lon) <= 180 && zoom >= 0 && zoom <= 19;
    return {
      view: viewIsValid ? { lat, lon, zoom } : null,
      query: params.get("q") ?? "",
      trainId: params.get("train"),
      follow: parseFollowParam(params.get("follow"), params.get("date")),
      stationId: params.get("station"),
    };
  },
  write(changes) {
    const params = new URLSearchParams(location.search);
    for (const [key, value] of Object.entries(changes)) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    const search = params.toString();
    history.replaceState(null, "", search ? `?${search}` : location.pathname);
  },
};

function viewParams() {
  const center = map.getCenter();
  return { lat: center.lat.toFixed(5), lon: center.lng.toFixed(5), z: String(map.getZoom()) };
}

const FOLLOW_PARAM = /^([A-Za-z0-9]{1,8})-([0-9]{1,6})$/;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const FOLLOW_KEEP_IN_VIEW_PADDING = -0.2;
let followed = null;

function parseFollowParam(raw, date) {
  const match = FOLLOW_PARAM.exec(raw ?? "");
  if (!match) return null;
  return { carrier: match[1], number: match[2], date: ISO_DATE.test(date ?? "") ? date : null, trainId: null };
}

function stopFollowing() {
  if (!followed) return;
  followed = null;
  urlState.write({ follow: null, date: null });
}

async function resolveFollowed() {
  const params = new URLSearchParams({ carrier: followed.carrier, number: followed.number });
  if (followed.date) params.set("date", followed.date);
  const res = await fetch(`/api/v1/follow?${params}`);
  return res.ok ? res.json() : null;
}

async function trackFollowedTrain() {
  const result = await resolveFollowed();
  if (!followed || !result || result.trainId !== followed.trainId) return;
  if (!result.train) {
    trainPopup.setContent(notRunningPopupHtml(result));
    return;
  }
  const [lon, lat] = result.train.geometry.coordinates;
  trainPopup.setLatLng([lat, lon]).setContent(popupHtml(result.train.properties));
  if (!map.getBounds().pad(FOLLOW_KEEP_IN_VIEW_PADDING).contains([lat, lon])) map.panTo([lat, lon]);
}

async function startFollowing(follow) {
  followed = follow;
  showInSearchInput(`${follow.carrier}-${follow.number}`);
  const result = await resolveFollowed().catch(() => null);
  if (!result) {
    statusEl.textContent = `Nie znaleziono pociągu ${follow.carrier} ${follow.number}.`;
    stopFollowing();
    return;
  }
  followed.trainId = result.trainId;
  focusResult(result);
}

function setSelectedTrain(trainId) {
  if (followed?.trainId && trainId !== followed.trainId) stopFollowing();
  selectedTrainId = trainId;
  urlState.write({ train: trainId });
}

map.on("dragstart", stopFollowing);

function selectTrain(feature) {
  setSelectedTrain(feature.properties.trainId);
  const [lon, lat] = feature.geometry.coordinates;
  trainPopup.setLatLng([lat, lon]).setContent(popupHtml(feature.properties)).openOn(map);
  showInSearchInput(trainIdentifier(feature.properties));
  showRoute(selectedTrainId);
}

trainPopup.on("remove", () => {
  clearAutoFilledSearchInput();
  stopFollowing();
  setSelectedTrain(null);
});

function directionArrow(radius, bearing) {
  if (bearing == null) return "";
  const base = radius + 1;
  const tip = base + Math.max(7, radius * 1.4);
  const halfWidth = Math.max(4.5, radius * 0.85);
  return `<polygon class="arrow" points="${-halfWidth},${-base} ${halfWidth},${-base} 0,${-tip}"
    transform="rotate(${bearing})"/>`;
}

function trainIcon(p) {
  const radius = markerRadius();
  const half = Math.ceil(radius * 2.5 + 9);
  const classes = `train basis-${basisOf(p)}${isLate(p) ? " late" : ""}`;
  const svg = `<svg class="${classes}" width="${half * 2}" height="${half * 2}"
      viewBox="${-half} ${-half} ${half * 2} ${half * 2}">
    ${directionArrow(radius, p.bearing)}
    <circle class="body" r="${radius}"/>
  </svg>`;
  return { icon: L.divIcon({ className: "train-icon", html: svg, iconSize: [half * 2, half * 2] }), radius };
}

function trainMarker(feature) {
  const p = feature.properties;
  const [lon, lat] = feature.geometry.coordinates;
  const { icon, radius } = trainIcon(p);
  const marker = L.marker([lat, lon], { icon, keyboard: false });
  marker.on("click", () => selectTrain(feature));
  if (map.getZoom() >= LABELS_MIN_ZOOM) {
    marker.bindTooltip(escapeHtml(labelOf(p)), {
      permanent: true, direction: "bottom", offset: [0, radius + 2], className: "train-label",
    });
  }
  return marker;
}

function render(collection) {
  trainsLayer.clearLayers();
  for (const feature of collection.features) {
    trainsLayer.addLayer(trainMarker(feature));
    if (feature.properties.trainId === selectedTrainId) {
      const [lon, lat] = feature.geometry.coordinates;
      trainPopup.setLatLng([lat, lon]).setContent(popupHtml(feature.properties));
    }
  }
}

const updateNotice = document.getElementById("update-notice");
let newVersion = null;
let versionChecked = false;

function reloadForUpdate() {
  sessionStorage.setItem(RELOADED_FOR_KEY, newVersion);
  sessionStorage.setItem(KEEP_VIEW_KEY, "true");
  location.reload();
}

function takeKeepViewFlag() {
  const keepView = sessionStorage.getItem(KEEP_VIEW_KEY) !== null;
  sessionStorage.removeItem(KEEP_VIEW_KEY);
  return keepView;
}

function checkForUpdate(response) {
  const served = response.headers.get(VERSION_HEADER);
  const loadedDuringDeployment = !versionChecked;
  versionChecked = true;
  newVersion = served && served !== APP_VERSION ? served : null;
  updateNotice.hidden = !newVersion;
  const alreadyTried = sessionStorage.getItem(RELOADED_FOR_KEY) === newVersion;
  if (newVersion && !alreadyTried && (document.hidden || loadedDuringDeployment)) reloadForUpdate();
}

document.getElementById("update-button").addEventListener("click", reloadForUpdate);
document.addEventListener("visibilitychange", () => {
  if (document.hidden && newVersion) reloadForUpdate();
});

let inFlight = null;
let refreshTimer = null;
let refreshedForPendingGps = false;

function nextRefreshDelay(gpsPending) {
  refreshedForPendingGps = gpsPending && !refreshedForPendingGps;
  return refreshedForPendingGps ? GPS_PENDING_REFRESH_MS : REFRESH_INTERVAL_MS;
}

function bboxParam() {
  const b = map.getBounds();
  return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(5)).join(",");
}

function describeSources(sources) {
  const live = sources.find((s) => s.kind === "live");
  return live && live.status !== "ok" ? ` · dane live: ${live.status}` : "";
}

function trainCountText(n) {
  if (n === 1) return "1 pociąg";
  const lastDigit = n % 10;
  const lastTwoDigits = n % 100;
  const isPaucal = lastDigit >= 2 && lastDigit <= 4 && !(lastTwoDigits >= 12 && lastTwoDigits <= 14);
  return `${n} ${isPaucal ? "pociągi" : "pociągów"}`;
}

async function refresh() {
  clearTimeout(refreshTimer);
  inFlight?.abort();
  inFlight = new AbortController();
  loadCoverage().catch(() => null);
  let gpsPending = false;
  try {
    if (followed?.trainId) await trackFollowedTrain().catch(() => null);
    refreshRouteDialog().catch(() => null);
    refreshRouteStops().catch(() => null);
    refreshStationBoard().catch(() => null);
    const res = await fetch(`/api/v1/trains?bbox=${bboxParam()}`, { signal: inFlight.signal });
    checkForUpdate(res);
    if (res.status === 503) {
      statusEl.textContent = "Importuję rozkład jazdy…";
      refreshTimer = setTimeout(refresh, 5000);
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    render(data);
    gpsPending = data.gpsPending;
    const time = new Date(data.generatedAt).toLocaleTimeString("pl-PL");
    const overview = data.mode === "overview" ? " · widok uproszczony" : "";
    const following = followed ? ` · śledzę ${followed.carrier} ${followed.number}` : "";
    statusEl.textContent =
      `${trainCountText(data.features.length)} · ${time}${overview}${following}${describeSources(data.sources)}`;
  } catch (err) {
    if (err.name === "AbortError") return;
    statusEl.textContent = `Błąd pobierania: ${err.message}`;
  }
  refreshTimer = setTimeout(refresh, nextRefreshDelay(gpsPending));
}

function debounce(fn, ms) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

const FOCUS_MIN_ZOOM = 13;
const SEARCH_DEBOUNCE_MS = 350;
const SEARCH_MIN_LENGTH = 2;
const COMPASS_POINTS = [
  "północ", "północny wschód", "wschód", "południowy wschód",
  "południe", "południowy zachód", "zachód", "północny zachód",
];

const searchForm = document.getElementById("search-form");
const searchInput = document.getElementById("search-input");
const searchResultsEl = document.getElementById("search-results");
let searchController = null;
let autoFilledSearchValue = null;

function showInSearchInput(value) {
  if (!value) return;
  searchInput.value = value;
  autoFilledSearchValue = value;
  urlState.write({ q: null });
}

function clearAutoFilledSearchInput() {
  if (autoFilledSearchValue !== null && searchInput.value === autoFilledSearchValue) searchInput.value = "";
  autoFilledSearchValue = null;
}

function compassPoint(bearing) {
  return COMPASS_POINTS[Math.round(bearing / 45) % COMPASS_POINTS.length];
}

function clockTime(iso) {
  return new Date(iso).toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });
}

function currentPlaceText(p) {
  const est = p.position.estimate;
  if (!est) return "pozycja GPS";
  if (p.status === "moving") return `${est.fromStop} → ${est.toStop}`;
  if (p.status === "held") return `przed stacją ${est.toStop}`;
  return `na stacji ${est.fromStop}`;
}

function positionText(result) {
  switch (result.state) {
    case "running": return currentPlaceText(result.train.properties);
    case "not_started": return `odjazd ${clockTime(result.departure)}`;
    case "finished": return `zakończył kurs o ${clockTime(result.arrival)}`;
    default: return "odwołany";
  }
}

function directionHtml(result) {
  const bearing = result.train?.properties.bearing;
  if (bearing == null) return "";
  return `<span class="heading"><span class="heading-arrow" style="transform: rotate(${bearing}deg)">↑</span>
    ${escapeHtml(compassPoint(bearing))}</span>`;
}

function delayHtml(result) {
  const delay = result.train?.properties.delayMinutes;
  if (!delay) return "";
  return ` <span class="${delay >= LATE_THRESHOLD_MIN ? "late" : "muted"}">+${delay} min</span>`;
}

function trainItemHtml(result, index) {
  const title = [result.category, result.number, result.name].filter(Boolean).join(" ");
  return `<li><button type="button" class="result state-${result.state}" data-index="${index}">
    <span class="result-title">${escapeHtml(title)}${delayHtml(result)}</span>
    <span class="result-course">${escapeHtml(result.origin)} → ${escapeHtml(result.destination)}</span>
    <span class="result-position">${escapeHtml(positionText(result))} ${directionHtml(result)}</span>
  </button></li>`;
}

function stationItemHtml(station, index) {
  return `<li><button type="button" class="result station" data-index="${index}">
    <span class="result-title">${escapeHtml(station.name)}</span>
    <span class="result-course">stacja kolejowa</span>
  </button></li>`;
}

function sectionHtml(title, items) {
  return items.length ? `<li class="result-section">${title}</li>${items.join("")}` : "";
}

function showResults(found, message) {
  searchResultsEl.hidden = false;
  const entries = [
    ...found.stations.map((station) => ({ station })),
    ...found.trains.map((train) => ({ train })),
  ];
  if (!entries.length) {
    const text = message ?? "Brak stacji i pociągów o tej nazwie lub numerze.";
    searchResultsEl.innerHTML = `<li class="result-empty">${escapeHtml(text)}</li>`;
    return;
  }
  const stationItems = found.stations.map((s, i) => stationItemHtml(s, i));
  const trainItems = found.trains.map((r, i) => trainItemHtml(r, found.stations.length + i));
  searchResultsEl.innerHTML = sectionHtml("Stacje", stationItems) + sectionHtml("Pociągi", trainItems);
  searchResultsEl.querySelectorAll("button.result").forEach((button) => {
    button.addEventListener("click", () => focusEntry(entries[Number(button.dataset.index)]));
  });
}

function hideResults() {
  searchResultsEl.hidden = true;
  searchResultsEl.innerHTML = "";
}

function focusRunningTrain(feature) {
  const [lon, lat] = feature.geometry.coordinates;
  map.setView([lat, lon], Math.max(map.getZoom(), FOCUS_MIN_ZOOM));
  selectTrain(feature);
}

function notRunningPopupHtml(result) {
  const title = [result.category, result.number, result.name].filter(Boolean).join(" ");
  return `<div class="popup">
    <h2>${escapeHtml(title)}</h2>
    <p class="muted">${escapeHtml(result.carrier)}</p>
    <p>${escapeHtml(result.origin)} → ${escapeHtml(result.destination)}</p>
    <p>${escapeHtml(positionText(result))}</p>
    ${trainActionsHtml(result, trainShareUrl(result))}
  </div>`;
}

async function focusNotRunningTrain(result) {
  setSelectedTrain(result.trainId);
  const route = await showRoute(result.trainId);
  if (!route) return;
  map.fitBounds(route.bounds, { padding: [30, 30] });
  const [lon, lat] = route.stops[0].coordinates;
  trainPopup.setLatLng([lat, lon]).setContent(notRunningPopupHtml(result)).openOn(map);
  showInSearchInput(trainIdentifier(result));
}

function focusResult(result) {
  hideResults();
  if (result.train) focusRunningTrain(result.train);
  else focusNotRunningTrain(result);
}

const STATION_ZOOM = 15;
const stationPopup = L.popup({ offset: [0, -4], className: "station-popup", minWidth: 280, maxWidth: 340 });
let popupStation = null;
stationPopup.on("remove", () => {
  popupStation = null;
  clearAutoFilledSearchInput();
  urlState.write({ station: null });
});

function boardTimeHtml(entry) {
  if (entry.status === "cancelled") return `<s>${clockTime(entry.scheduledTime)}</s>`;
  const scheduled = entry.delayMinutes ? `<s>${clockTime(entry.scheduledTime)}</s>` : "";
  return `${clockTime(entry.time)}${scheduled}`;
}

function boardBadgeHtml(entry) {
  if (entry.status === "cancelled") return `<span class="delay-badge late">odwołany</span>`;
  if (entry.timeBasis === "schedule" || entry.delayMinutes == null) return "";
  return delayBadgeHtml(entry.delayMinutes, entry.timeBasis);
}

const PLATFORM_NOTE = "Perony i tory wg rozkładu";

function platformText({ platform, track }) {
  return [platform && `peron ${platform}`, track && `tor ${track}`].filter(Boolean).join(", ");
}

function platformHtml(call) {
  const text = platformText(call);
  return text ? `<span class="platform">${escapeHtml(text)}</span>` : "";
}

function boardNoteHtml(entry) {
  if (entry.status === "at_station") return `<span class="board-note">na stacji</span>`;
  if (entry.kind === "arrival") return `<span class="board-note">przyjazd</span>`;
  return "";
}

function boardRowHtml(entry) {
  const train = [entry.category, entry.number].filter(Boolean).join(" ");
  const direction = entry.kind === "arrival" ? `z: ${entry.origin}` : `→ ${entry.destination}`;
  return `<li><button type="button" class="board-row ${entry.status}" data-train-id="${escapeHtml(entry.trainId)}">
    <span class="board-time">${boardTimeHtml(entry)}</span>
    <span class="board-main">
      <span class="board-train"><strong>${escapeHtml(train)}</strong> ${escapeHtml(entry.name ?? "")}</span>
      <span class="board-direction">${escapeHtml(direction)}</span>
      ${platformHtml(entry)}
    </span>
    <span class="board-extra">${boardBadgeHtml(entry)}${boardNoteHtml(entry)}</span>
  </button></li>`;
}

const BOARD_LOADING = "loading";
const BOARD_FAILED = "failed";
const BOARD_UNAVAILABLE = "unavailable";
const BOARD_STATUS_TEXT = {
  [BOARD_LOADING]: "Ładowanie najbliższych pociągów…",
  [BOARD_FAILED]: "Nie udało się pobrać najbliższych pociągów.",
};

function stationBoardHtml(board) {
  if (board === BOARD_UNAVAILABLE) return "";
  if (board in BOARD_STATUS_TEXT) return `<p class="muted board-status">${BOARD_STATUS_TEXT[board]}</p>`;
  if (!board.departures.length) return `<p class="muted board-status">Brak pociągów w najbliższych 4 godzinach.</p>`;
  return `<h3 class="board-title">Najbliższe pociągi</h3>
    <ul class="board">${board.departures.map(boardRowHtml).join("")}</ul>
    ${board.departures.some(platformText) ? `<p class="muted platform-note">${PLATFORM_NOTE}</p>` : ""}`;
}

function stationPopupHtml(station, board) {
  return `<div class="popup">
    <h2>${escapeHtml(station.name)}</h2>
    <p class="muted">stacja kolejowa</p>
    ${stationBoardHtml(board)}
    ${shareButtonHtml(stationShareUrl(station))}
  </div>`;
}

async function fetchStationBoard(stationId) {
  try {
    const res = await fetch(`/api/v1/stations/${encodeURIComponent(stationId)}/departures`);
    return res.ok ? await res.json() : BOARD_FAILED;
  } catch {
    return BOARD_FAILED;
  }
}

function setContentWithoutPanning(popup, html) {
  popup.options.autoPan = false;
  popup.setContent(html);
  popup.options.autoPan = true;
}

async function loadStationBoard(station, { isRefresh = false } = {}) {
  const board = await fetchStationBoard(station.stationId);
  if (popupStation !== station || (isRefresh && board === BOARD_FAILED)) return;
  const html = stationPopupHtml(station, board);
  if (isRefresh) setContentWithoutPanning(stationPopup, html);
  else stationPopup.setContent(html);
}

function refreshStationBoard() {
  if (popupStation?.stationId) return loadStationBoard(popupStation, { isRefresh: true });
  return Promise.resolve();
}

async function openBoardTrain(trainId) {
  const detail = await fetchTrainDetail(trainId);
  if (!detail?.summary) return;
  stationPopup.close();
  if (detail.current) focusRunningTrain(detail.current);
  else focusNotRunningTrain(detail.summary);
}

document.addEventListener("click", (e) => {
  const row = e.target.closest(".board-row");
  if (row) openBoardTrain(row.dataset.trainId);
});

function showStationPopup(station) {
  const [lon, lat] = station.coordinates;
  popupStation = station;
  const board = station.stationId ? BOARD_LOADING : BOARD_UNAVAILABLE;
  stationPopup.setLatLng([lat, lon]).setContent(stationPopupHtml(station, board)).openOn(map);
  if (station.stationId) loadStationBoard(station);
  showInSearchInput(station.name);
  urlState.write({ station: station.stationId });
}

function focusStation(station) {
  hideResults();
  const [lon, lat] = station.coordinates;
  map.setView([lat, lon], STATION_ZOOM);
  showStationPopup(station);
}

async function openRouteStopStation(stop) {
  const res = stop.stationId ? await fetch(`/api/v1/stations/${encodeURIComponent(stop.stationId)}`) : null;
  const station = res?.ok ? await res.json() : { stationId: null, name: stop.name, coordinates: stop.coordinates };
  if (!routeStops) return;
  hideResults();
  showStationPopup(station);
}

function focusEntry(entry) {
  stopFramingUser();
  if (entry.station) focusStation(entry.station);
  else focusResult(entry.train);
  if (isNarrowScreen()) setPanelCollapsed(true);
}

function unambiguousEntry(found) {
  const exactStation = found.stations.find((s) => s.exactMatch);
  if (exactStation) return { station: exactStation };
  const running = found.trains.filter((r) => r.state === "running");
  if (!found.stations.length && running.length === 1) return { train: running[0] };
  if (found.stations.length + found.trains.length !== 1) return null;
  return found.stations.length ? { station: found.stations[0] } : { train: found.trains[0] };
}

async function fetchSearch(query) {
  searchController?.abort();
  searchController = new AbortController();
  const res = await fetch(`/api/v1/search?q=${encodeURIComponent(query)}`, { signal: searchController.signal });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const body = await res.json();
  return { stations: body.stations, trains: body.results };
}

async function runSearch({ focusIfUnambiguous }) {
  const query = searchInput.value.trim();
  urlState.write({ q: query });
  if (query.length < SEARCH_MIN_LENGTH) return hideResults();
  try {
    const found = await fetchSearch(query);
    const unambiguous = focusIfUnambiguous ? unambiguousEntry(found) : null;
    if (unambiguous) focusEntry(unambiguous);
    else showResults(found);
  } catch (err) {
    if (err.name !== "AbortError") showResults({ stations: [], trains: [] }, `Błąd wyszukiwania: ${err.message}`);
  }
}

searchForm.addEventListener("submit", (e) => {
  e.preventDefault();
  runSearch({ focusIfUnambiguous: true });
});
searchInput.addEventListener("input", debounce(() => runSearch({ focusIfUnambiguous: false }), SEARCH_DEBOUNCE_MS));
searchInput.addEventListener("keydown", (e) => {
  if (e.key === "Escape") hideResults();
});

const routeDialog = document.getElementById("route-dialog");
const routeTitleEl = document.getElementById("route-title");
const routeSubtitleEl = document.getElementById("route-subtitle");
const routePlatformNoteEl = document.getElementById("route-platform-note");
const routeStopsEl = document.getElementById("route-stops");
let routeDialogTrainId = null;

const STOP_PROGRESS_LABEL = { current: "pociąg na stacji", next: "następna stacja" };
const TIME_BASIS_TITLE = { confirmed: "potwierdzone przez PLK", forecast: "prognoza" };

function delayBadgeHtml(delay, basis) {
  const forecastClass = basis === "forecast" ? " forecast" : "";
  const title = escapeHtml(TIME_BASIS_TITLE[basis]);
  if (delay === 0) return `<span class="delay-badge on-time${forecastClass}" title="${title}">o czasie</span>`;
  const severity = delay < 0 ? "early" : delay >= LATE_THRESHOLD_MIN ? "late" : "slight";
  const text = delay > 0 ? `+${delay} min` : `−${-delay} min`;
  return `<span class="delay-badge ${severity}${forecastClass}" title="${title}">${text}</span>`;
}

function stopTimeHtml(label, scheduled, actual, delay, basis) {
  const labelHtml = `<span class="route-time-label">${label}</span>`;
  if (basis === "schedule" || delay == null) {
    return `<span class="route-time">${labelHtml} ${clockTime(scheduled ?? actual)}</span>`;
  }
  const scheduledHtml = delay !== 0 ? `<s>${clockTime(scheduled)}</s> ` : "";
  return `<span class="route-time">${labelHtml} ${scheduledHtml}${clockTime(actual)} ${delayBadgeHtml(delay, basis)}</span>`;
}

function displayProgress(stops) {
  const firstUpcoming = stops.findIndex((s) => s.progress === "upcoming");
  const trainIsUnderway = stops.some((s) => s.progress !== "upcoming");
  return stops.map((s, i) => (i === firstUpcoming && trainIsUnderway ? "next" : s.progress));
}

function routeStopHtml(stop, progress, index, count) {
  const arrival = index === 0 ? "" : stopTimeHtml("przyj.", stop.scheduledArrival, stop.arrival,
    stop.arrivalDelayMinutes, stop.timeBasis);
  const departure = index === count - 1 ? "" : stopTimeHtml("odj.", stop.scheduledDeparture, stop.departure,
    stop.departureDelayMinutes, stop.timeBasis);
  const label = STOP_PROGRESS_LABEL[progress];
  return `<li class="route-stop ${progress}">
    <span class="route-dot" aria-hidden="true"></span>
    <span class="route-stop-name">${escapeHtml(stop.name)} ${platformHtml(stop)}${label ? `<span class="route-stop-label">${label}</span>` : ""}</span>
    <span class="route-stop-times">${arrival}${departure}</span>
  </li>`;
}

function renderRouteDialog(detail) {
  const summary = detail.summary;
  routeTitleEl.textContent = [summary.category, summary.number, summary.name].filter(Boolean).join(" ");
  routeSubtitleEl.textContent = `${summary.origin} → ${summary.destination} · ${summary.carrier ?? ""}`;
  routePlatformNoteEl.textContent = detail.stops.some(platformText) ? PLATFORM_NOTE : "";
  const progress = displayProgress(detail.stops);
  routeStopsEl.innerHTML = detail.stops
    .map((stop, i) => routeStopHtml(stop, progress[i], i, detail.stops.length))
    .join("");
}

async function fetchTrainDetail(trainId) {
  const res = await fetch(`/api/v1/trains/${encodeURIComponent(trainId)}`,
    { signal: AbortSignal.timeout(ROUTE_TIMEOUT_MS) });
  return res.ok ? res.json() : null;
}

async function loadRouteWithFeedback(trainId) {
  loadingRouteTrainId = trainId;
  failedRouteTrainId = null;
  redrawRouteButtons();
  const detail = await fetchTrainDetail(trainId).catch(() => null);
  if (loadingRouteTrainId !== trainId) return null;
  loadingRouteTrainId = null;
  if (!detail?.summary) {
    failedRouteTrainId = trainId;
    statusEl.textContent = "Nie udało się pobrać trasy pociągu.";
  }
  redrawRouteButtons();
  return detail;
}

async function openRouteDialog(trainId) {
  if (trainId === loadingRouteTrainId) return;
  const detail = await loadRouteWithFeedback(trainId);
  if (!detail?.summary) return;
  routeDialogTrainId = trainId;
  renderRouteDialog(detail);
  routeDialog.showModal();
  routeStopsEl.querySelector(".current, .next")?.scrollIntoView({ block: "center" });
}

async function refreshRouteDialog() {
  if (!routeDialog.open || !routeDialogTrainId) return;
  const detail = await fetchTrainDetail(routeDialogTrainId);
  if (!detail?.summary || !routeDialog.open) return;
  const scrollTop = routeStopsEl.scrollTop;
  renderRouteDialog(detail);
  routeStopsEl.scrollTop = scrollTop;
}

function bindDialogClosing(dialog) {
  dialog.querySelector(".dialog-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog) dialog.close();
  });
}

document.querySelectorAll(".app-dialog").forEach(bindDialogClosing);
routeDialog.addEventListener("close", () => { routeDialogTrainId = null; });
document.addEventListener("click", (e) => {
  const button = e.target.closest(".route-button");
  if (button) openRouteDialog(button.dataset.trainId);
});

async function focusSharedStation(stationId) {
  const res = await fetch(`/api/v1/stations/${encodeURIComponent(stationId)}`);
  if (res.ok) focusStation(await res.json());
  else urlState.write({ station: null });
}

async function focusSharedTrain(trainId) {
  const res = await fetch(`/api/v1/trains/${encodeURIComponent(trainId)}`);
  const summary = res.ok ? (await res.json()).summary : null;
  if (summary) focusResult(summary);
  else urlState.write({ train: null });
}

async function focusSharedObject(shared, keepView) {
  if (shared.trainId) await focusSharedTrain(shared.trainId);
  else await focusSharedStation(shared.stationId);
  if (keepView && shared.view) map.setView([shared.view.lat, shared.view.lon], shared.view.zoom, { animate: false });
}

function start() {
  const shared = urlState.read();
  const keepView = takeKeepViewFlag();
  searchInput.value = shared.query;
  if (shared.view) map.setView([shared.view.lat, shared.view.lon], shared.view.zoom, { animate: false });
  urlState.write(viewParams());
  map.on("moveend", () => urlState.write(viewParams()));
  map.on("moveend", debounce(refresh, MOVE_DEBOUNCE_MS));
  refresh();
  if (shared.follow) startFollowing(shared.follow);
  else if (shared.trainId || shared.stationId) focusSharedObject(shared, keepView);
  else if (shared.query) runSearch({ focusIfUnambiguous: !shared.view });
  const linkFocusesSomething = Boolean(shared.follow || shared.trainId || shared.stationId);
  if (linkFocusesSomething || keepView) watchUserLocation();
  else startFramingUser(AUTO_LOCATE_TIMEOUT_MS);
}

function registerServiceWorker() {
  if (!("serviceWorker" in navigator)) return;
  navigator.serviceWorker.register("sw.js").catch((err) => console.warn("Service worker nie został zarejestrowany:", err));
}

window.addEventListener("offline", () => { statusEl.textContent = "Brak połączenia z internetem – dane nie są aktualne."; });
window.addEventListener("online", () => refresh());

const PANEL_COLLAPSED_KEY = "trainspotter.panelCollapsed";
const NARROW_SCREEN_QUERY = window.matchMedia("(max-width: 600px)");
const panelEl = document.getElementById("panel");
const panelToggle = document.getElementById("panel-toggle");

function isNarrowScreen() {
  return NARROW_SCREEN_QUERY.matches;
}

function readStoredPanelCollapsed() {
  try {
    const stored = localStorage.getItem(PANEL_COLLAPSED_KEY);
    return stored === null ? null : stored === "true";
  } catch {
    return null;
  }
}

function storePanelCollapsed(collapsed) {
  try {
    localStorage.setItem(PANEL_COLLAPSED_KEY, String(collapsed));
  } catch {
    // Storage may be blocked; remembering the panel state is optional.
  }
}

function setPanelCollapsed(collapsed) {
  panelEl.classList.toggle("collapsed", collapsed);
  panelToggle.setAttribute("aria-expanded", String(!collapsed));
}

panelToggle.addEventListener("click", () => {
  const collapsed = !panelEl.classList.contains("collapsed");
  setPanelCollapsed(collapsed);
  storePanelCollapsed(collapsed);
});

setPanelCollapsed(readStoredPanelCollapsed() ?? isNarrowScreen());
const installDialog = document.getElementById("install-dialog");
const IS_APPLE_MOBILE = /iPad|iPhone|iPod/.test(navigator.userAgent)
  || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const INSTALL_ICON_SVG = `<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none"
  stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
  <path d="M12 3v11M7.5 9.5 12 14l4.5-4.5M5 15v4a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-4"/></svg>`;
let deferredInstallPrompt = null;

function runsAsInstalledApp() {
  return window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
}

function canOfferInstall() {
  return !runsAsInstalledApp() && (deferredInstallPrompt !== null || IS_APPLE_MOBILE);
}

async function installApp() {
  if (!deferredInstallPrompt) {
    installDialog.showModal();
    return;
  }
  const installPrompt = deferredInstallPrompt;
  deferredInstallPrompt = null;
  await installPrompt.prompt();
  await installPrompt.userChoice;
  updateInstallButton();
}

const InstallControl = L.Control.extend({
  options: { position: "bottomleft" },
  onAdd() {
    const button = L.DomUtil.create("button", "map-button");
    button.type = "button";
    button.title = "Zainstaluj aplikację";
    button.setAttribute("aria-label", "Zainstaluj aplikację");
    button.innerHTML = INSTALL_ICON_SVG;
    L.DomEvent.disableClickPropagation(button);
    button.addEventListener("click", installApp);
    return button;
  },
});
const installControl = new InstallControl().addTo(map);

function trackAttributionHeight() {
  const attribution = map.attributionControl.getContainer();
  const publishHeight = () => {
    document.documentElement.style.setProperty("--attribution-height", `${attribution.offsetHeight}px`);
  };
  new ResizeObserver(publishHeight).observe(attribution);
  publishHeight();
}

trackAttributionHeight();

function updateInstallButton() {
  installControl.getContainer().hidden = !canOfferInstall();
}

window.addEventListener("beforeinstallprompt", (e) => {
  // Suppress Chrome's own install banner; the map button offers install instead.
  e.preventDefault();
  deferredInstallPrompt = e;
  updateInstallButton();
  forgetAppUse();
});
window.addEventListener("appinstalled", () => {
  deferredInstallPrompt = null;
  updateInstallButton();
  rememberAppUse();
  offerOpeningLinksInApp();
});
updateInstallButton();

const APP_LAST_USED_KEY = "trainspotter.appLastUsed";
const OPEN_IN_APP_HINT_DISMISSED_KEY = "trainspotter.openInAppHintDismissed";
const OPEN_IN_APP_HINT_SHOWN_IN_APP_KEY = "trainspotter.openInAppHintShownInApp";
const RECENT_APP_USE_MS = 30 * 24 * 60 * 60 * 1000;
const openInAppHint = document.getElementById("open-in-app-hint");

function readStorage(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    return;
  }
}

function rememberAppUse() {
  writeStorage(APP_LAST_USED_KEY, String(Date.now()));
}

function forgetAppUse() {
  openInAppHint.hidden = true;
  try {
    localStorage.removeItem(APP_LAST_USED_KEY);
  } catch {
    return;
  }
}

function appUsedRecently() {
  const lastUsed = Number(readStorage(APP_LAST_USED_KEY));
  return lastUsed > 0 && Date.now() - lastUsed < RECENT_APP_USE_MS;
}

async function relatedAppInstalled() {
  if (!navigator.getInstalledRelatedApps) return false;
  try {
    const apps = await navigator.getInstalledRelatedApps();
    return apps.some((app) => app.platform === "webapp");
  } catch {
    return false;
  }
}

const COPY_SETTINGS_URL_LABEL = "Kopiuj adres ustawień";
const COPY_FEEDBACK_MS = 4000;
const copySettingsUrlButton = document.getElementById("copy-settings-url");

function browserAppsSettingsUrl() {
  const ua = navigator.userAgent;
  if (/Edg\//.test(ua)) return "edge://apps";
  if (/Vivaldi\//.test(ua)) return "vivaldi://apps";
  if (navigator.brave) return "brave://apps";
  return "chrome://apps";
}

function browserTabSteps(settingsUrl) {
  return `Aby linki do Trainspottera otwierały się w aplikacji zamiast w przeglądarce, otwórz stronę
    <code>${settingsUrl}</code>, przejdź do ustawień aplikacji Trainspotter i włącz opcję otwierania
    obsługiwanych linków. Tę stronę otworzysz w aplikacji ikoną w pasku adresu.`;
}

function appWindowSteps(settingsUrl) {
  return `Aby linki do Trainspottera otwierały się w tym oknie zamiast w przeglądarce, otwórz ustawienia
    aplikacji z jej menu (⋮) albo wpisz w przeglądarce <code>${settingsUrl}</code> i przejdź do ustawień
    Trainspottera, a potem włącz opcję otwierania obsługiwanych linków.`;
}

function selectSettingsUrl() {
  const range = document.createRange();
  range.selectNodeContents(openInAppHint.querySelector("code"));
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

async function copySettingsUrl(settingsUrl) {
  if (await copyToClipboard(settingsUrl).catch(() => false)) {
    copySettingsUrlButton.textContent = "Skopiowano – wklej w pasek adresu";
  } else {
    selectSettingsUrl();
    copySettingsUrlButton.textContent = "Zaznaczono – skopiuj Ctrl+C";
  }
  setTimeout(() => { copySettingsUrlButton.textContent = COPY_SETTINGS_URL_LABEL; }, COPY_FEEDBACK_MS);
}

function showOpenInAppHint(steps) {
  const settingsUrl = browserAppsSettingsUrl();
  document.getElementById("open-in-app-steps").innerHTML = steps(settingsUrl);
  copySettingsUrlButton.onclick = () => copySettingsUrl(settingsUrl);
  openInAppHint.hidden = false;
}

async function offerOpeningLinksInApp() {
  if (readStorage(OPEN_IN_APP_HINT_DISMISSED_KEY)) return;
  if (runsAsInstalledApp()) {
    if (readStorage(OPEN_IN_APP_HINT_SHOWN_IN_APP_KEY)) return;
    writeStorage(OPEN_IN_APP_HINT_SHOWN_IN_APP_KEY, "true");
    showOpenInAppHint(appWindowSteps);
    return;
  }
  if (!(await relatedAppInstalled()) && !appUsedRecently()) return;
  showOpenInAppHint(browserTabSteps);
}

openInAppHint.querySelector(".dialog-close").addEventListener("click", () => {
  openInAppHint.hidden = true;
  writeStorage(OPEN_IN_APP_HINT_DISMISSED_KEY, "true");
});
window.matchMedia("(display-mode: standalone)").addEventListener("change", (e) => {
  if (!e.matches) return;
  openInAppHint.hidden = true;
  rememberAppUse();
  offerOpeningLinksInApp();
});
if (runsAsInstalledApp()) rememberAppUse();
offerOpeningLinksInApp();

async function applyManifestBranding() {
  const manifest = await fetch("manifest.webmanifest").then((res) => res.json()).catch(() => null);
  if (!manifest) return;
  document.title = manifest.short_name;
  document.querySelector('meta[name="theme-color"]').content = manifest.theme_color;
}

applyManifestBranding();
registerServiceWorker();
start();
