/* Delhi Live Bus Tracker – front end.
 * One WebSocket subscribed to the current viewport; buses are interpolated between reports
 * so they glide instead of jumping. All feed-derived text is inserted with textContent. */
'use strict';

const $ = (id) => document.getElementById(id);
// Apple system colours: red / orange / green / grey
const SPEED_COLOR = ['case', ['==', ['get', 'kph'], -1], '#8e8e93',
  ['<', ['get', 'kph'], 5], '#ff453a', ['<', ['get', 'kph'], 15], '#ff9f0a', '#30d158'];
const ACCENT = '#0a84ff';

const map = new maplibregl.Map({
  container: 'map',
  center: [77.209, 28.6139],
  zoom: 11,
  maxZoom: 18,
  attributionControl: { compact: true },
  style: {
    version: 8,
    sources: {
      base: {
        type: 'raster', tileSize: 256, maxzoom: 19,
        // OpenStreetMap's public tile server needs no key but has a usage policy
        // (https://operations.osmfoundation.org/policies/tiles/): fine for demos; use your own tile
        // provider (MapTiler, Stadia, self-hosted) for production traffic.
        tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
        attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors · Bus data: <a href="https://delhi.transportstack.in/">Delhi Transport Stack</a> (DTC / DoT)',
      },
    },
    layers: [{ id: 'base', type: 'raster', source: 'base' }],
  },
});
// Phones: put the zoom / locate buttons at the top right, clear of the bottom sheets.
const IS_PHONE = () => matchMedia('(max-width: 700px)').matches;
const CTRL_POS = IS_PHONE() ? 'top-right' : 'bottom-right';
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), CTRL_POS);
map.addControl(new maplibregl.GeolocateControl({ positionOptions: { enableHighAccuracy: true }, trackUserLocation: true,
  showAccuracyCircle: false }), CTRL_POS);
/* Camera padding so things centre in the part of the map that is not covered by a bottom sheet. */
function viewPad() {
  const none = { top: 0, bottom: 0, left: 0, right: 0 };
  if (!IS_PHONE()) return none;
  const h = (id) => { const e = $(id); return e && !e.hidden ? e.getBoundingClientRect().height + 14 : 0; };
  const bottom = Math.min(Math.max(h('planner'), h('panel')) + h('tracker'), window.innerHeight * 0.62);
  return { top: Math.round($('topbar').getBoundingClientRect().bottom + 8), bottom: Math.round(bottom), left: 0, right: 0 };
}

/* ---------------------------------------------------------------- theme (light / dark) */
const isDark = () => document.documentElement.dataset.theme === 'dark';
function paintBase() {
  if (!map.getLayer('base')) return;
  const d = isDark();
  // Dark mode: dim and desaturate the OSM raster tiles so buses and stops stand out.
  map.setPaintProperty('base', 'raster-brightness-max', d ? 0.34 : 1);
  map.setPaintProperty('base', 'raster-saturation', d ? -0.7 : -0.25); // calmer map: the buses are the colour
  map.setPaintProperty('base', 'raster-contrast', d ? 0.3 : 0.05);
  map.setPaintProperty('stops', 'circle-stroke-color', d ? '#d1d1d6' : '#1d1d1f');
  map.setPaintProperty('stops', 'circle-color', d ? '#000' : '#fff');
}
function setTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem('theme', t); } catch (_) { /* storage blocked */ }
  const m = document.querySelector('meta[name=theme-color]'); if (m) m.content = t === 'dark' ? '#000000' : '#f5f5f7';
  paintBase();
}
$('theme').onclick = () => setTheme(isDark() ? 'light' : 'dark');

/* count-up animation for the headline numbers */
const tweens = new WeakMap();
function setNumber(el, value, fmt = (v) => String(Math.round(v))) {
  const from = parseFloat(el.dataset.v ?? value), to = value;
  el.dataset.v = to;
  if (Number.isNaN(from) || from === to || matchMedia('(prefers-reduced-motion: reduce)').matches) { el.textContent = fmt(to); return; }
  cancelAnimationFrame(tweens.get(el)); const t0 = performance.now();
  const step = (t) => {
    const k = Math.min(1, (t - t0) / 450), e = 1 - (1 - k) ** 3;
    el.textContent = fmt(from + (to - from) * e);
    if (k < 1) tweens.set(el, requestAnimationFrame(step));
  };
  tweens.set(el, requestAnimationFrame(step));
}

/* ---------------------------------------------------------------- state */
const buses = new Map(); // id -> {lat,lon,fromLat,fromLon,toLat,toLon,t0,dur,bearing,kph,route,ts,seen}
let selectedBus = null, selectedStop = null, routeFilter = null, panelTimer = null, panelToken = 0;
let mode = 'live';
const routeNames = new Map(); // route_id -> short name, for tooltips
let pickHandler = null; // set by planner.js while the user is choosing a point on the map

function upsert(row, snapshot) {
  const [id, lat, lon, bearing, speed, route, ts] = row;
  const now = performance.now();
  let b = buses.get(id);
  const kph = speed == null ? -1 : speed * 3.6;
  if (!b) {
    buses.set(id, { lat, lon, fromLat: lat, fromLon: lon, toLat: lat, toLon: lon, t0: now, dur: 1,
      bearing: bearing ?? 0, kph, route, ts, seen: now });
    return;
  }
  const interval = Math.min(20000, Math.max(3000, (ts - b.ts) * 1000 || 10000));
  b.fromLat = b.lat; b.fromLon = b.lon; b.toLat = lat; b.toLon = lon;
  b.t0 = now; b.dur = interval;
  if (bearing != null) b.bearing = bearing;
  b.kph = kph; b.route = route; b.ts = ts; b.seen = now;
}

/* ---------------------------------------------------------------- map layers */
function arrowImage() {  // drawn at 2x and registered with pixelRatio 2, so it stays crisp on retina screens
  const s = 80, c = document.createElement('canvas'); c.width = c.height = s;
  const g = c.getContext('2d');
  g.fillStyle = '#fff'; g.beginPath(); g.moveTo(s / 2, 16); g.lineTo(s - 24, s - 20); g.lineTo(s / 2, s - 32);
  g.lineTo(24, s - 20); g.closePath(); g.fill();
  return g.getImageData(0, 0, s, s);
}

map.on('load', () => {
  map.addImage('arrow', arrowImage(), { pixelRatio: 2 });
  const empty = { type: 'FeatureCollection', features: [] };
  for (const id of ['buses', 'route-line', 'route-stops', 'stops']) map.addSource(id, { type: 'geojson', data: empty });

  map.addLayer({ id: 'route-line', type: 'line', source: 'route-line',
    paint: { 'line-color': ACCENT, 'line-width': 3.5, 'line-opacity': .9 } });
  map.addLayer({ id: 'stops', type: 'circle', source: 'stops', minzoom: 11,
    paint: { 'circle-radius': ['interpolate', ['linear'], ['zoom'], 11, 1.6, 13.5, 3.2, 17, 7], 'circle-color': '#fff',
      'circle-stroke-color': '#1d1d1f', 'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 11, .5, 14, 1.25] } });
  map.addLayer({ id: 'route-stops', type: 'circle', source: 'route-stops',
    paint: { 'circle-radius': 4.5, 'circle-color': ACCENT, 'circle-stroke-color': '#fff', 'circle-stroke-width': 1.5 } });
  map.addLayer({ id: 'bus-sel', type: 'circle', source: 'buses', filter: ['==', ['get', 'id'], ''],
    paint: { 'circle-radius': 14, 'circle-color': 'rgba(10,132,255,.14)', 'circle-stroke-color': ACCENT, 'circle-stroke-width': 1.5 } });
  map.addLayer({ id: 'bus-dot', type: 'circle', source: 'buses',
    paint: { 'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 3.5, 13, 7, 17, 11], 'circle-color': SPEED_COLOR,
      'circle-stroke-color': '#fff', 'circle-stroke-width': 1.25 } });
  map.addLayer({ id: 'bus-arrow', type: 'symbol', source: 'buses', minzoom: 11.5,
    layout: { 'icon-image': 'arrow', 'icon-rotate': ['get', 'bearing'], 'icon-rotation-alignment': 'map',
      'icon-allow-overlap': true, 'icon-ignore-placement': true,
      'icon-size': ['interpolate', ['linear'], ['zoom'], 11.5, .35, 17, .7] } });

  // One click handler with explicit priority (bus > route stop > stop). Per-layer handlers would
  // fire once per overlapping layer and race each other.
  map.on('click', (e) => {
    if (pickHandler && pickHandler(e)) return;
    const tol = matchMedia('(pointer: coarse)').matches ? 16 : 6; // fingers are fat
    const hit = (layers) => map.queryRenderedFeatures(
      [[e.point.x - tol, e.point.y - tol], [e.point.x + tol, e.point.y + tol]], { layers });
    let f = hit(['bus-dot', 'bus-arrow']);
    if (f.length) return selectBus(f[0].properties.id);
    f = hit(['route-stops', 'stops']);
    if (f.length) return selectStop(f[0].properties.id);
  });
  for (const l of ['bus-dot', 'stops', 'route-stops']) {
    map.on('mouseenter', l, () => (map.getCanvas().style.cursor = 'pointer'));
    map.on('mouseleave', l, () => (map.getCanvas().style.cursor = ''));
  }
  // Stop name on hover (desktop); tapping a stop opens its arrivals panel.
  const tip = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10, className: 'stop-tip' });
  map.on('mousemove', 'stops', (e) => {
    const f = e.features && e.features[0];
    if (!f) return;
    tip.setLngLat(f.geometry.coordinates).setText(f.properties.name).addTo(map);
  });
  map.on('mouseleave', 'stops', () => tip.remove());
  const toggle = document.getElementById('stops-toggle');
  if (toggle) toggle.addEventListener('change', () =>
    map.setLayoutProperty('stops', 'visibility', toggle.checked ? 'visible' : 'none'));
  // Bus tooltip on hover: route number and speed.
  const busTip = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 14, className: 'bus-tip' });
  map.on('mousemove', 'bus-dot', (e) => {
    const f = e.features && e.features[0]; if (!f) return;
    const { route, kph } = f.properties;
    const name = routeNames.get(route) || route || 'Bus';
    const node = document.createElement('span');
    const b = document.createElement('b'); b.textContent = name;
    node.append(b, document.createTextNode(kph >= 0 ? ` · ${Math.round(kph)} km/h` : ' · speed n/a'));
    busTip.setLngLat(f.geometry.coordinates).setDOMContent(node).addTo(map);
  });
  map.on('mouseleave', 'bus-dot', () => busTip.remove());
  paintBase();
  map.on('moveend', onViewChange);
  loadRoutes(); loadStops(); connect(); requestAnimationFrame(frame);
});

/* Animation loop. Re-sending every bus to the map renderer is the most expensive thing the page does, so it is
 * adaptive: it measures what a redraw costs and spaces redraws so drawing never takes more than ~15 % of the main
 * thread (the planner, typing and taps stay responsive even with thousands of buses). Feature objects are reused. */
let lastDraw = 0, inView = 0, drawCost = 0, drawGap = 100;
function frame(t) {
  requestAnimationFrame(frame);
  if (document.hidden || t - lastDraw < drawGap) return;
  lastDraw = t;
  const src = map.getSource('buses'); if (!src) return;
  const t0 = performance.now(), now = t0, feats = [], bb = map.getBounds();
  const w = bb.getWest(), e = bb.getEast(), s = bb.getSouth(), n = bb.getNorth();
  inView = 0;
  for (const [id, b] of buses) {
    if (now - b.seen > 150000) { buses.delete(id); continue; }
    const p = Math.min(1, (now - b.t0) / b.dur);
    b.lat = b.fromLat + (b.toLat - b.fromLat) * p;
    b.lon = b.fromLon + (b.toLon - b.fromLon) * p;
    if (routeFilter && b.route !== routeFilter) continue;
    if (b.lon >= w && b.lon <= e && b.lat >= s && b.lat <= n) inView++;
    let f = b.f;
    if (!f) f = b.f = { type: 'Feature', geometry: { type: 'Point', coordinates: [0, 0] }, properties: { id, bearing: 0, kph: 0, route: '' } };
    f.geometry.coordinates[0] = b.lon; f.geometry.coordinates[1] = b.lat;
    f.properties.bearing = b.bearing; f.properties.kph = b.kph; f.properties.route = b.route || '';
    feats.push(f);
  }
  src.setData({ type: 'FeatureCollection', features: feats });
  setNumber($('n-view'), inView);
  if (selectedBus && map.getLayer('bus-sel')) map.setPaintProperty('bus-sel', 'circle-radius', 14 + 1.6 * Math.sin(t / 300));
  drawCost = drawCost ? 0.7 * drawCost + 0.3 * (performance.now() - t0) : performance.now() - t0;
  drawGap = Math.min(700, Math.max(100, drawCost * 6));
}

/* ---------------------------------------------------------------- websocket */
let ws, retry = 0, lastMsg = 0, subTimer = null;
function setStatus(ok, text) {
  $('dot').className = 'dot ' + (ok ? 'on' : 'off'); $('status').textContent = text;
}
function connect() {
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
  ws.onopen = () => { retry = 0; lastMsg = Date.now(); setStatus(true, 'live'); sendSub(); };
  ws.onmessage = (ev) => {
    lastMsg = Date.now();
    const m = JSON.parse(ev.data);
    if (m.t === 'hello') {
      mode = m.mode;
      setStatus(true, mode === 'sim' ? 'live (simulated)' : 'live');
    } else if (m.t === 's') {
      const ids = new Set(m.v.map((r) => r[0]));
      for (const id of buses.keys()) if (!ids.has(id)) buses.delete(id);
      m.v.forEach((r) => upsert(r, true));
    } else if (m.t === 'd') {
      m.v.forEach((r) => upsert(r, false));
      m.r.forEach((id) => buses.delete(id));
    }
  };
  ws.onclose = () => {
    setStatus(false, 'reconnecting…');
    setTimeout(connect, Math.min(15000, 1000 * 2 ** retry++) * (0.8 + Math.random() * 0.4));
  };
  ws.onerror = () => ws.close();
}
function sendSub() {
  if (!ws || ws.readyState !== 1) return;
  const b = map.getBounds();
  ws.send(JSON.stringify({ op: 'sub', bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()],
    routes: routeFilter ? [routeFilter] : null }));
}
setInterval(() => {
  if (ws && ws.readyState === 1) {
    ws.send('{"op":"ping"}');
    if (Date.now() - lastMsg > 45000) ws.close();
  }
}, 20000);

/* ---------------------------------------------------------------- viewport -> data */
let stopsTimer;
function onViewChange() {
  clearTimeout(subTimer); subTimer = setTimeout(sendSub, 250);
}
// All stops are loaded once (compact, gzipped) and drawn as a single layer. The static data loads
// in the background on the server, so retry until it is there.
let stopsLoaded = false, stopsPromise = null;
// One download + parse of the stop list, shared by the map layer and the planner (it used to happen twice).
function fetchAllStops() {
  if (!stopsPromise) stopsPromise = fetch('/api/stops/all').then((r) => (r.ok ? r.json() : null))
    .then((d) => { if (!d || !d.stops.length) throw new Error('stops not ready'); return d.stops; })
    .catch((err) => { stopsPromise = null; throw err; });
  return stopsPromise;
}
async function loadStops(attempt = 0) {
  if (stopsLoaded) return;
  try {
    const stops = await fetchAllStops();
    stopsLoaded = true;
    map.getSource('stops').setData({ type: 'FeatureCollection', features: stops.map((s) => ({
      type: 'Feature', geometry: { type: 'Point', coordinates: [s[3], s[2]] }, properties: { id: s[0], name: s[1] } })) });
    return;
  } catch (_) { /* the server is still loading the route data: retry below */ }
  if (attempt < 120) setTimeout(() => loadStops(attempt + 1), 3000);
}
async function loadRoutes(attempt = 0) {
  let routes = [];
  try { const r = await fetch('/api/routes'); if (r.ok) routes = (await r.json()).routes; } catch (_) { /* retry */ }
  if (!routes.length) { if (attempt < 40) setTimeout(() => loadRoutes(attempt + 1), 5000); return; }
  for (const rt of routes) routeNames.set(rt.route_id, rt.short_name || rt.route_id);
}

/* ---------------------------------------------------------------- panels */
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
function fmtEta(s) { return s < 45 ? 'Due' : s < 90 ? '1 min' : Math.round(s / 60) + ' min'; }
function fmtRange(lo, hi) { return lo < 45 && hi < 90 ? '' : `${Math.max(1, Math.round(lo / 60))}–${Math.max(1, Math.round(hi / 60))} min`; }
function etaCell(s, lo, hi) {
  const td = el('td', 'eta'); const t = el('span', s < 45 ? 'due' : '', fmtEta(s)); td.appendChild(t);
  const r = fmtRange(lo, hi); if (r) td.appendChild(el('small', '', r)); return td;
}
function openPanel() { $('panel').hidden = false; }
function closePanel() {
  panelToken++; $('panel').hidden = true; selectedBus = selectedStop = null; clearInterval(panelTimer);
  map.setFilter('bus-sel', ['==', ['get', 'id'], '']);
  for (const s of ['route-line', 'route-stops']) map.getSource(s).setData({ type: 'FeatureCollection', features: [] });
}
$('close').onclick = closePanel;

/* If the planner has a start and/or destination stop, show when THIS bus gets you there. */
function tripOnBus(d) {
  if (typeof PL === 'undefined' || !PL.to) return null;
  const find = (p) => p && p.id != null ? d.upcoming.find((s) => s.stop_id === String(p.id)) : null;
  const a = find(PL.from), b = find(PL.to);
  const box = el('div', 'eta-sum');
  const lines = [];
  if (!b) {
    box.appendChild(el('div', 'eta-lbl', 'Your trip'));
    box.appendChild(el('div', 'eta-sub', `This bus doesn't reach ${PL.to.label} on its remaining route.`));
    return box;
  }
  if (PL.from && !a) lines.push(`It has already passed ${PL.from.label}, so you can't board it there.`);
  else if (a && b.eta_s <= a.eta_s) { box.appendChild(el('div', 'eta-lbl', 'Your trip')); box.appendChild(el('div', 'eta-sub', `This bus reaches ${PL.to.label} before ${PL.from.label}.`)); return box; }
  box.appendChild(el('div', 'eta-lbl', a ? 'Your trip on this bus · tentative' : 'Tentative arrival'));
  box.appendChild(el('div', 'eta-big', fmtClock(Date.now() / 1000 + b.eta_s)));
  if (a) lines.push(`Board at ${PL.from.label} in ${fmtDur(a.eta_s)}`);
  lines.push(`Reaches ${PL.to.label} in ${fmtDur(b.eta_s)}` + (b.eta_low_s != null ? ` (${fmtDur(b.eta_low_s)}–${fmtDur(b.eta_high_s)})` : ''));
  if (a) lines.push(`Ride time ${fmtDur(b.eta_s - a.eta_s)}`);
  for (const l of lines) box.appendChild(el('div', 'eta-sub', l));
  return box;
}

async function selectBus(id) {
  closePanel(); selectedBus = id; openPanel();
  const token = ++panelToken;
  map.setFilter('bus-sel', ['==', ['get', 'id'], id]);
  const refresh = async () => {
    const r = await fetch('/api/vehicles/' + encodeURIComponent(id) + '?stops=100');
    const d = r.ok ? await r.json() : null;
    if (token !== panelToken) return; // a newer selection superseded this response
    const body = document.createDocumentFragment();
    if (!d) { body.appendChild(el('div', 'empty', 'This vehicle is no longer reporting.')); $('panel-body').replaceChildren(body); return; }
    const h = el('h2'); h.appendChild(el('span', 'badge', d.route_name || d.route_id || '?'));
    h.appendChild(document.createTextNode(d.headsign ? '→ ' + d.headsign : 'Bus ' + id)); body.appendChild(h);
    body.appendChild(el('div', 'meta', `Vehicle ${id}` + (d.tracked ? ` · ${Math.round(d.progress * 100)}% of trip` : '')));
    const ride = el('button', 'primary wide', "I'm on this bus — track it");
    ride.onclick = () => startTracking({ vid: id, routeName: d.route_name, headsign: d.headsign });
    body.appendChild(ride);
    if (!d.tracked) { body.appendChild(el('div', 'empty', 'No trip match – arrival predictions unavailable.')); $('panel-body').replaceChildren(body); return; }
    const trip = tripOnBus(d); if (trip) body.appendChild(trip);
    const tb = el('table');
    for (const s of d.upcoming.slice(0, 15)) {
      const tr = el('tr'); const td = el('td'); td.appendChild(document.createTextNode(s.name));
      td.appendChild(el('span', 'sn', (s.distance_m / 1000).toFixed(1) + ' km away')); tr.appendChild(td);
      tr.appendChild(etaCell(s.eta_s, s.eta_low_s, s.eta_high_s));
      tr.style.cursor = 'pointer'; tr.onclick = () => selectStop(s.stop_id); tb.appendChild(tr);
    }
    body.appendChild(d.upcoming.length ? tb : el('div', 'empty', 'Final stop reached.'));
    $('panel-body').replaceChildren(body);
    map.getSource('route-line').setData({ type: 'Feature', geometry: { type: 'LineString', coordinates: d.shape }, properties: {} });
    map.getSource('route-stops').setData({ type: 'FeatureCollection', features: d.upcoming.map((s) => ({
      type: 'Feature', geometry: { type: 'Point', coordinates: [s.lon, s.lat] }, properties: { id: s.stop_id } })) });
  };
  await refresh(); panelTimer = setInterval(refresh, 5000);
}

async function selectStop(id) {
  const keepRoute = selectedBus;
  clearInterval(panelTimer); selectedStop = id; selectedBus = keepRoute; openPanel();
  const token = ++panelToken;
  const refresh = async () => {
    const r = await fetch(`/api/stops/${encodeURIComponent(id)}/arrivals`);
    const d = r.ok ? await r.json() : null;
    if (token !== panelToken) return;
    const body = document.createDocumentFragment();
    if (!d) { body.appendChild(el('div', 'empty', 'Stop not found.')); $('panel-body').replaceChildren(body); return; }
    body.appendChild(el('h2', '', d.stop.name)); body.appendChild(el('div', 'meta', 'Stop ' + d.stop.stop_id + ' · predicted arrivals'));
    const tb = el('table');
    for (const a of d.arrivals) {
      const tr = el('tr'); const td = el('td');
      td.appendChild(el('span', 'badge', a.route_name));
      td.appendChild(document.createTextNode(a.headsign ? '→ ' + a.headsign : ''));
      td.appendChild(el('span', 'sn', `${a.stops_away} stop${a.stops_away === 1 ? '' : 's'} away · ${(a.distance_m / 1000).toFixed(1)} km`));
      tr.appendChild(td); tr.appendChild(etaCell(a.eta_s, a.eta_low_s, a.eta_high_s));
      tr.style.cursor = 'pointer'; tr.onclick = () => selectBus(a.vehicle_id); tb.appendChild(tr);
    }
    body.appendChild(d.arrivals.length ? tb : el('div', 'empty', 'No approaching buses right now.'));
    $('panel-body').replaceChildren(body);
  };
  await refresh(); panelTimer = setInterval(refresh, 5000);
}

/* ---------------------------------------------------------------- header stats */
function setBanner(text, kind) {
  const b = $('sim-banner');
  b.hidden = !text; b.textContent = text || ''; b.dataset.kind = kind || '';
}
async function pollStats() {
  try {
    const s = await (await fetch('/api/stats')).json();
    mode = s.mode;
    // Say plainly what the data is, and what is missing, instead of showing a quietly empty map.
    if (s.mode === 'sim') setBanner('Simulated fleet — no OTD API key configured. Positions are synthetic.', 'sim');
    else if (s.static_status === 'error') setBanner(`Route data failed to load (${s.static_error}). Retrying…`, 'bad');
    else if (s.static_status === 'loading') setBanner('Loading Delhi route data… live positions are shown; arrivals and trip planning follow shortly.', 'info');
    else if (s.static_status === 'missing') setBanner('Live positions only — no static GTFS configured, so stops, arrivals and planning are off.', 'info');
    else if (s.feed && s.feed.last_error && (s.feed.last_ok_age_s == null || s.feed.last_ok_age_s > 60)) setBanner(`Live feed unavailable: ${s.feed.last_error}`, 'bad');
    else if (s.vehicles === 0 && (s.feed_age_s == null || s.feed_age_s > 90)) setBanner('Waiting for live bus data…', 'info');
    else setBanner('', '');
    $('status').textContent = ws && ws.readyState === 1 ? (s.mode === 'sim' ? 'live (simulated)' : 'live') : $('status').textContent;
  } catch (_) { /* transient */ }
}
pollStats(); setInterval(pollStats, 10000);

/* ---------------------------------------------------------------- keyboard shortcuts */
document.addEventListener('keydown', (e) => {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement && document.activeElement.tagName);
  if (e.key === '/' && !typing && !e.ctrlKey && !e.metaKey) { e.preventDefault(); openPlanner(); switchTab('find'); $('fd-route').focus(); }
  else if (e.key === 'Escape' && !typing && !$('panel').hidden) closePanel();
});
