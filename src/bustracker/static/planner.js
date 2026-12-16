/* Trip planner, bus finder and live trip tracker.
 * Loaded after app.js and relies on its globals: map, buses, $, el, selectStop, pickHandler.
 * All server/geocoder-provided text goes through textContent (the `h` helper), never innerHTML. */
'use strict';

/* ---------------------------------------------------------------- helpers */
const h = (tag, props = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e[k] = v;
    else e.setAttribute(k, v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) e.append(k);
  return e;
};
const ico = (n) => h('i', { class: 'ic', 'data-ic': n });
const fmtDur = (s) => {
  const m = Math.round(s / 60);
  if (m < 1) return '<1 min';
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')} min`;
};
const fmtClock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
const fmtKm = (m) => (m < 950 ? `${Math.round(m / 10) * 10} m` : `${(m / 1000).toFixed(1)} km`);

function toast(msg, kind = '') {
  const t = h('div', { class: 'toast ' + kind, text: msg });
  $('toasts').append(t);
  setTimeout(() => t.remove(), kind === 'important' ? 9000 : 4500);
}

/* ---------------------------------------------------------------- map layers */
const KIND_COLOR = ['match', ['get', 'kind'], 'board', '#0a84ff', 'alight', '#ff453a', 'bus', '#30d158', '#334155'];
map.on('load', () => {
  const empty = { type: 'FeatureCollection', features: [] };
  for (const id of ['plan-line', 'plan-walk', 'plan-stops', 'finder-line']) map.addSource(id, { type: 'geojson', data: empty });
  map.addLayer({ id: 'finder-line', type: 'line', source: 'finder-line',
    paint: { 'line-color': ['get', 'color'], 'line-width': 4, 'line-opacity': 0.7 } }, 'bus-sel');
  map.addLayer({ id: 'plan-walk', type: 'line', source: 'plan-walk',
    paint: { 'line-color': '#64748b', 'line-width': 3, 'line-dasharray': [1.5, 1.5] } }, 'bus-sel');
  map.addLayer({ id: 'plan-line', type: 'line', source: 'plan-line',
    paint: { 'line-color': '#0a84ff', 'line-width': 5, 'line-opacity': 0.9 } }, 'bus-sel');
  map.addLayer({ id: 'plan-stops', type: 'circle', source: 'plan-stops',
    paint: { 'circle-radius': ['match', ['get', 'kind'], 'stop', 3.5, 7], 'circle-color': KIND_COLOR,
      'circle-stroke-color': '#fff', 'circle-stroke-width': 2 } }, 'bus-sel');
});
const setSrc = (id, data) => map.getSource(id) && map.getSource(id).setData(data);
const FC = (features) => ({ type: 'FeatureCollection', features });
const line = (coords, props = {}) => ({ type: 'Feature', geometry: { type: 'LineString', coordinates: coords }, properties: props });
const pt = (lon, lat, props) => ({ type: 'Feature', geometry: { type: 'Point', coordinates: [lon, lat] }, properties: props });
function clearPlanLayers() {
  for (const s of ['plan-line', 'plan-walk', 'plan-stops', 'finder-line']) setSrc(s, FC([]));
}
function fitTo(coords, pad = 80) {
  if (!coords.length) return;
  const b = coords.reduce((bb, c) => bb.extend(c), new maplibregl.LngLatBounds(coords[0], coords[0]));
  if (IS_PHONE()) {
    const v = viewPad();
    map.fitBounds(b, { padding: { top: v.top + 12, bottom: v.bottom + 12, left: 28, right: 28 }, maxZoom: 16, duration: 700 });
    return;
  }
  const left = !$('planner').hidden ? 410 : pad;
  map.fitBounds(b, { padding: { top: 110, bottom: 160, left, right: pad }, maxZoom: 16, duration: 700 });
}

/* ---------------------------------------------------------------- planner drawer */
const PL = { from: null, to: null, markers: {}, results: null, selKey: null, timer: null };

function openPlanner(tab) {
  $('planner').hidden = false;
  document.body.classList.add('planner-open');
  $('btn-plan').setAttribute('aria-expanded', 'true');
  if (tab) switchTab(tab);
}
function closePlanner() {
  $('planner').hidden = true;
  $('fare').hidden = true;
  document.body.classList.remove('planner-open');
  $('btn-plan').setAttribute('aria-expanded', 'false');
}
$('btn-plan').onclick = () => ($('planner').hidden ? openPlanner() : closePlanner());
$('pl-close').onclick = closePlanner;

function switchTab(name) {
  for (const b of document.querySelectorAll('.tabs button')) b.classList.toggle('on', b.dataset.tab === name);
  $('pane-plan').hidden = name !== 'plan';
  $('pane-find').hidden = name !== 'find';
  clearPlanLayers();
  updateFare();
  if (name === 'plan' && PL.results && PL.selKey) drawOption(PL.results.options.find((o) => o.key === PL.selKey), false);
}
for (const b of document.querySelectorAll('.tabs button')) b.onclick = () => switchTab(b.dataset.tab);

/* ---- departure time */
const whenInput = $('pl-when');
function roundedLocalISO(ms) {
  const d = new Date(ms); d.setMinutes(Math.ceil(d.getMinutes() / 5) * 5, 0, 0);
  const z = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
  return z.toISOString().slice(0, 16);
}
for (const r of document.querySelectorAll('input[name=when]')) {
  r.onchange = () => {
    const later = document.querySelector('input[name=when]:checked').value === 'later';
    whenInput.disabled = !later;
    if (later) {
      whenInput.min = roundedLocalISO(Date.now());
      whenInput.max = roundedLocalISO(Date.now() + 47 * 3600e3);
      if (!whenInput.value) whenInput.value = roundedLocalISO(Date.now() + 30 * 60e3);
    }
  };
}

/* ---- places: bus stops only. Type to search, focus an empty field for stops near the map centre,
   📍 lists the stops nearest to you, 🗺 snaps a map click to the nearest stop. */
let ALLSTOPS = null, LOWER = null; // LOWER: lower-cased names, computed once for fast typing // [[id, name, lat, lon], ...] from /api/stops/all (compact, cached)
async function loadAllStops() {
  if (ALLSTOPS) return ALLSTOPS;
  try { ALLSTOPS = await fetchAllStops(); LOWER = ALLSTOPS.map((s) => s[1].toLowerCase()); } catch (_) { /* offline or still loading */ }
  return ALLSTOPS;
}
const distM = (aLat, aLon, bLat, bLon) => {
  const dy = (bLat - aLat) * 111320, dx = (bLon - aLon) * 111320 * Math.cos(aLat * Math.PI / 180);
  return Math.hypot(dx, dy);
};
const toPlace = (s, from) => ({ id: s[0], label: s[1], lat: s[2], lon: s[3], d: from ? distM(from.lat, from.lon, s[2], s[3]) : null });
function nearestStops(all, at, n = 8, maxM = 1500) {
  return all.map((s) => toPlace(s, at)).filter((s) => s.d <= maxM).sort((a, b) => a.d - b.d).slice(0, n);
}
function searchStops(all, q, at, n = 8) {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = [];
  for (let i = 0; i < all.length; i++) {
    const s = all[i], name = LOWER ? LOWER[i] : s[1].toLowerCase();
    if (words.every((w) => name.includes(w))) hits.push({ ...toPlace(s, at), starts: name.startsWith(words[0]) ? 0 : 1 });
  }
  return hits.sort((a, b) => a.starts - b.starts || a.d - b.d).slice(0, n);
}
const mapCentre = () => { const c = map.getCenter(); return { lat: c.lat, lon: c.lng }; };

function setPoint(kind, p, { fit = true } = {}) {
  PL[kind] = { id: p.id, lat: p.lat, lon: p.lon, label: p.label };
  $(`pl-${kind}`).value = p.label;
  let mk = PL.markers[kind];
  if (!mk) {
    mk = new maplibregl.Marker({ color: kind === 'from' ? '#30d158' : '#ff453a' });
    PL.markers[kind] = mk;
  }
  mk.setLngLat([p.lon, p.lat]).addTo(map);
  if (fit) {
    const pts = ['from', 'to'].filter((k) => PL[k]).map((k) => [PL[k].lon, PL[k].lat]);
    pts.length === 2 ? fitTo(pts) : map.easeTo({ center: pts[0], zoom: Math.max(map.getZoom(), 14), padding: viewPad() });
  }
  PL.results = null; PL.selKey = null;
}

function showStopList(kind, items, heading) {
  const sug = $(`pl-${kind}-sug`);
  const choose = (f) => { sug.hidden = true; sug.replaceChildren(); setPoint(kind, f); };
  const rows = items.map((f) => h('li', {
    tabindex: '0', onclick: () => choose(f), onkeydown: (ev) => ev.key === 'Enter' && choose(f),
  }, ico('pin'), ` ${f.label}` + (f.d == null ? '' : ` · ${fmtKm(f.d)}`)));
  sug.replaceChildren(...(heading ? [h('li', { class: 'none', text: heading })] : []), ...rows);
  sug.hidden = false;
  return rows.length;
}

function wirePlaceField(kind) {
  const input = $(`pl-${kind}`), sug = $(`pl-${kind}-sug`);
  const hide = () => { sug.hidden = true; sug.replaceChildren(); };
  let retryTimer;
  const refresh = async () => {
    const q = input.value.trim();
    const all = await loadAllStops();
    if (!all) {  // the server loads the route data in the background after it wakes up; keep trying by ourselves
      sug.replaceChildren(h('li', { class: 'none', text: 'Loading Delhi bus stops… this list fills in by itself.' }));
      sug.hidden = false; clearTimeout(retryTimer); retryTimer = setTimeout(() => document.activeElement === input && refresh(), 3000); return;
    }
    clearTimeout(retryTimer);
    const at = mapCentre();
    if (q.length === 0) return void showStopList(kind, nearestStops(all, at, 8, 4000), 'Bus stops near the map centre');
    const found = searchStops(all, q, at);
    if (!showStopList(kind, found)) {
      sug.replaceChildren(h('li', { class: 'none', text: 'No bus stop matches. Try part of a stop name.' }));
      sug.hidden = false;
    }
  };
  let timer;
  input.addEventListener('input', () => { PL[kind] = null; clearTimeout(timer); timer = setTimeout(refresh, 180); });
  input.addEventListener('focus', () => { if (!PL[kind]) refresh(); });
  input.addEventListener('keydown', async (e) => {
    if (e.key === 'Escape') return hide();
    if (e.key === 'ArrowDown') { const f = sug.querySelector('li[tabindex]'); if (f) { e.preventDefault(); f.focus(); } return; }
    if (e.key !== 'Enter') return;
    e.preventDefault();
    if (!input.value.trim()) return refresh();
    clearTimeout(timer);
    await refresh(); // never pick from a stale list: search for what is typed now
    const first = sug.querySelector('li[tabindex]');
    if (first) first.click();
  });
  sug.addEventListener('keydown', (e) => {
    const cur = document.activeElement;
    if (e.key === 'ArrowDown' && cur.nextElementSibling) { e.preventDefault(); cur.nextElementSibling.focus(); }
    if (e.key === 'ArrowUp') { e.preventDefault(); (cur.previousElementSibling && cur.previousElementSibling.tabIndex >= 0 ? cur.previousElementSibling : input).focus(); }
  });
  document.addEventListener('click', (e) => { if (!sug.contains(e.target) && e.target !== input) hide(); });
  $(`pl-${kind}-map`).onclick = () => {
    toast(`Click the map near your ${kind === 'from' ? 'boarding stop' : 'destination stop'} — it snaps to the nearest bus stop`);
    map.getCanvas().classList.add('picking');
    pickHandler = async (ev) => {
      pickHandler = null; map.getCanvas().classList.remove('picking');
      const all = await loadAllStops();
      const near = all && nearestStops(all, { lat: ev.lngLat.lat, lon: ev.lngLat.lng }, 1, 500)[0];
      if (near) setPoint(kind, near, { fit: false });
      else toast('No bus stop within 500 m of that spot. Click closer to a stop.', 'bad');
      return true;
    };
  };
}
wirePlaceField('from'); wirePlaceField('to');

function locate() {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error('This browser has no location support.'));
    navigator.geolocation.getCurrentPosition(
      (p) => resolve({ lat: p.coords.latitude, lon: p.coords.longitude, acc: p.coords.accuracy }),
      (e) => reject(new Error(e.code === 1 ? 'Location permission was denied.' : 'Could not get your location.')),
      { enableHighAccuracy: true, timeout: 12000, maximumAge: 10000 });
  });
}
$('pl-from-gps').onclick = async () => {
  try {
    const p = await locate();
    const all = await loadAllStops();
    if (!all) return toast('Bus stops are still loading — try again in a moment.', 'bad');
    const near = nearestStops(all, p, 8, 1500);
    if (!near.length) return toast('No bus stop within 1.5 km of your location.', 'bad');
    map.easeTo({ center: [p.lon, p.lat], zoom: Math.max(map.getZoom(), 15), padding: viewPad() });
    showStopList('from', near, 'Bus stops nearest to you — pick one');
  } catch (e) { toast(e.message, 'bad'); }
};
$('pl-swap').onclick = () => {
  const a = PL.from, b = PL.to;
  PL.from = PL.to = null;
  if (b) setPoint('from', b, { fit: false }); else $('pl-from').value = '';
  if (a) setPoint('to', a, { fit: false }); else $('pl-to').value = '';
};

/* ---- run the planner */
async function runPlan(silent = false) {
  if (!PL.from || !PL.to) {
    if (!silent) toast('Pick a boarding stop and a destination stop from the lists first.', 'bad');
    return;
  }
  const later = document.querySelector('input[name=when]:checked').value === 'later';
  let depart = 'now';
  if (later) {
    const t = new Date(whenInput.value).getTime();
    if (!t) { if (!silent) toast('Pick a departure time.', 'bad'); return; }
    depart = Math.round(t / 1000);
  }
  const route = $('pl-route').value.trim();
  const q = `from=${PL.from.lat},${PL.from.lon}&to=${PL.to.lat},${PL.to.lon}&depart=${depart}` + (route ? `&route=${encodeURIComponent(route)}` : '');
  if (!silent) $('pl-results').replaceChildren(h('div', { class: 'note', text: 'Finding buses…' }));
  let res;
  try {
    const r = await fetch('/api/plan?' + q);
    if (!r.ok) {
      const msg = (await r.json().catch(() => ({}))).detail;
      if (!silent) $('pl-results').replaceChildren(h('div', { class: 'note warn', text: typeof msg === 'string' ? msg : 'Could not plan this trip.' }));
      return;
    }
    res = await r.json();
  } catch (_) {
    if (!silent) $('pl-results').replaceChildren(h('div', { class: 'note warn', text: 'Network error — try again.' }));
    return;
  }
  PL.results = res;
  renderResults(res, silent);
}
$('pl-go').onclick = () => runPlan(false);

function renderResults(res, silent) {
  const box = $('pl-results');
  const kids = [];
  kids.push(h('div', { class: 'note', text: res.mode === 'now'
    ? 'Leaving now · based on live bus positions'
    : `Leaving ${new Date(res.depart_ts * 1000).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })} · estimates from typical traffic at that hour` }));
  if (res.walk_only) {
    kids.push(h('div', { class: 'note' }, ico('walk'), ` Walking: ${fmtDur(res.walk_only.duration_s)} (${fmtKm(res.walk_only.distance_m)})`
      + (res.walk_only.faster_than_bus ? ' — faster than the bus' : '')));
  }
  for (const n of res.notes) kids.push(h('div', { class: 'note warn', text: n }));
  for (const o of res.options) kids.push(optionCard(o, res));
  box.replaceChildren(...kids);
  if (!silent && res.options.length && !PL.selKey) showOption(res.options[0]);
  if (!silent && matchMedia('(max-width: 700px)').matches) box.scrollIntoView({ block: 'start', behavior: 'smooth' }); // phones: jump to the results
  updateFare();
}

/* One card per journey, direct or with a change. Arrival time and fare are small print inside the card. */
const legsOf = (o) => o.legs || [o];
const inr = (n) => '₹' + n;
function legBusLine(leg, res, arriveIn) {
  const live = leg.live && res.mode === 'now';
  return live
    ? h('li', { 'data-ic': 'bus', class: 'live', text: `Bus ${leg.route_name} arrives at the stop in ${fmtDur(arriveIn + leg.wait_s)}` + (leg.wait_s > 30 ? ` (you'd wait ~${fmtDur(leg.wait_s)})` : ' — go now') })
    : h('li', { 'data-ic': 'bus', class: 'est', text: `Bus ${leg.route_name}: no live bus to catch — expect ~${fmtDur(leg.wait_s)} wait (estimate)` });
}
function optionCard(o, res) {
  const legs = legsOf(o), many = legs.length > 1;
  const wait = o.wait_s + (o.wait2_s || 0);
  const walk = o.board.walk_s + o.alight.walk_s + (many ? o.transfer.walk_s : 0);
  const startTs = o.arrive_ts - o.total_s;
  const early = startTs + walk + wait + o.ride_low_s, late = startTs + walk + wait + o.ride_high_s;
  const steps = [h('li', { 'data-ic': 'walk', text: `Walk ${fmtDur(o.board.walk_s)} (${fmtKm(o.board.walk_m)}) to ${o.board.name}` })];
  legs.forEach((leg, i) => {
    if (i > 0) {
      const x = o.transfer;
      steps.push(h('li', { 'data-ic': 'repeat', class: 'chg', text: x.same_stop ? `Change buses at ${x.name}`
        : `Change buses: walk ${fmtDur(x.walk_s)} (${fmtKm(x.walk_m)}) from ${x.name} to ${x.to_name}` }));
    }
    steps.push(legBusLine(leg, res, i === 0 ? leg.board.walk_s : 0));
    steps.push(h('li', { 'data-ic': 'clock', text: `Ride ${many ? 'bus ' + leg.route_name + ' ' : ''}${fmtDur(leg.ride_s)}${many ? '' : ` (${fmtDur(leg.ride_low_s)}–${fmtDur(leg.ride_high_s)})`}, ${leg.stops} stops → get off at ${leg.alight.name}` }));
  });
  steps.push(h('li', { 'data-ic': 'walk', text: `Walk ${fmtDur(o.alight.walk_s)} (${fmtKm(o.alight.walk_m)}) to your destination` }));
  if (!many && !(o.live && res.mode === 'now') && res.mode === 'now' && o.next_buses.length) {
    steps.push(h('li', { 'data-ic': 'dot', text: `Buses on this route: ${o.next_buses.map((b) => fmtDur(b.eta_s)).join(', ')} from the stop` }));
  }
  const badges = [];
  legs.forEach((leg, i) => { if (i) badges.push(h('i', { class: 'ic arrow', 'data-ic': 'repeat' })); badges.push(h('span', { class: 'badge', text: leg.route_name })); });
  const small = [h('div', { class: 'fine' }, `Reach ${PL.to ? PL.to.label : 'destination'} by `, h('b', { text: fmtClock(o.arrive_ts) + (o.estimate ? ' (est.)' : '') }),
    ` · likely ${fmtClock(early)}–${fmtClock(late)}`)];
  if (o.fare) small.push(h('div', { class: 'fine', title: 'Approximate, from the published DTC distance slabs. The data feed has no fares and does not say which buses are AC.' },
    ico('rupee'), ` Fare about ${inr(o.fare.non_ac)} non-AC · ${inr(o.fare.ac)} AC`));
  const trackBtns = legs.map((leg) => leg.live && res.mode === 'now' && h('button', { class: 'primary', onclick: () => startTracking({
    vid: leg.vehicle_id, dest: leg.alight.stop_id, destName: leg.alight.name, routeName: leg.route_name, headsign: leg.headsign }) },
    ico('bell'), many ? ` Track ${leg.route_name}` : ' Track this bus'));
  return h('div', { class: 'card' + (o.key === PL.selKey ? ' sel' : ''), 'data-key': o.key },
    h('div', { class: 'top' },
      h('div', { class: 'ttl' }, ...badges, many ? h('small', { class: 'chg', text: '1 change' }) : ` → ${o.headsign || ''}`),
      h('div', { class: 'total' }, `${fmtDur(o.total_s)}`, h('small', { text: `arrive ${fmtClock(o.arrive_ts)}${o.estimate ? ' (est.)' : ''}` }))),
    ...small,
    h('ul', { class: 'steps' }, ...steps),
    h('div', { class: 'btns' }, h('button', { text: 'Show on map', onclick: () => showOption(o) }), ...trackBtns));
}

/* Total fare of the selected trip, big, bottom right. Both bus types are shown: the feed doesn't say which is AC. */
function updateFare() {
  const box = $('fare');
  const o = PL.results && PL.results.options.find((x) => x.key === PL.selKey);
  const show = o && o.fare && !$('planner').hidden && !$('pane-plan').hidden;
  box.hidden = !show;
  if (!show) return;
  const f = o.fare, legs = legsOf(o);
  $('fare-big').textContent = f.non_ac === f.ac ? inr(f.ac) : `${inr(f.non_ac)} – ${inr(f.ac)}`;
  $('fare-sub').textContent = (legs.length > 1
    ? `${legs.length} buses: ` + legs.map((l) => `${l.route_name} ${l.fare.non_ac === l.fare.ac ? inr(l.fare.ac) : inr(l.fare.non_ac) + '–' + inr(l.fare.ac)}`).join(' + ')
    : `Bus ${o.route_name}`) + ' · non-AC – AC';
}

function showOption(o) {
  PL.selKey = o.key;
  for (const c of document.querySelectorAll('#pl-results .card')) c.classList.toggle('sel', c.dataset.key === o.key);
  drawOption(o, true);
  updateFare();
}
function drawOption(o, fit) {
  if (!o) return;
  const walkLegs = [];
  if (PL.from) walkLegs.push(line([[PL.from.lon, PL.from.lat], [o.board.lon, o.board.lat]]));
  if (PL.to) walkLegs.push(line([[o.alight.lon, o.alight.lat], [PL.to.lon, PL.to.lat]]));
  setSrc('plan-walk', FC(walkLegs));
  if (o.legs) {
    const [a, b] = o.legs;
    walkLegs.push(line([[a.alight.lon, a.alight.lat], [b.board.lon, b.board.lat]]));
    setSrc('plan-walk', FC(walkLegs));
    setSrc('plan-line', FC([line(a.shape), line(b.shape)]));
    setSrc('plan-stops', FC([pt(o.board.lon, o.board.lat, { kind: 'board' }), pt(a.alight.lon, a.alight.lat, { kind: 'alight' }),
      pt(b.board.lon, b.board.lat, { kind: 'board' }), pt(o.alight.lon, o.alight.lat, { kind: 'alight' })]));
  } else {
    setSrc('plan-line', FC([line(o.shape)]));
    setSrc('plan-stops', FC([pt(o.board.lon, o.board.lat, { kind: 'board' }), pt(o.alight.lon, o.alight.lat, { kind: 'alight' })]));
  }
  if (fit) fitTo([...(o.legs ? o.legs.flatMap((l) => l.shape) : o.shape), ...(PL.from ? [[PL.from.lon, PL.from.lat]] : []), ...(PL.to ? [[PL.to.lon, PL.to.lat]] : [])]);
}
// "Leave now" results go stale quickly: refresh every 20 s while the planner is open.
setInterval(() => {
  if (!$('planner').hidden && !$('pane-plan').hidden && PL.results && PL.results.mode === 'now') runPlan(true);
}, 20000);

/* ---------------------------------------------------------------- bus finder */
const DIR_COLORS = ['#0a84ff', '#ff9f0a'];
async function showRoute(key) {
  const box = $('fd-results');
  if (!key) return;
  const r = await fetch('/api/routes/' + encodeURIComponent(key));
  if (!r.ok) { box.replaceChildren(h('div', { class: 'note warn', text: `No bus numbered “${key}”.` })); return; }
  const d = await r.json();
  const kids = [h('div', { class: 'note', text: `${d.route.short_name || d.route.route_id}: ${d.route.long_name || ''}` })];
  const lines = [], stops = [], all = [];
  d.directions.forEach((dir, i) => {
    const color = DIR_COLORS[i % 2];
    lines.push(line(dir.shape, { color }));
    dir.shape.forEach((c) => all.push(c));
    if (i === 0) dir.stops.forEach((s) => stops.push(pt(s.lon, s.lat, { kind: 'stop' })));
    kids.push(h('div', { class: 'dirhead' }, h('i', { style: `background:${color}` }), `→ ${dir.headsign || 'Direction ' + (i + 1)}`, h('small', { text: `· ${dir.buses.length} bus${dir.buses.length === 1 ? '' : 'es'} running` })));
    if (!dir.buses.length) kids.push(h('div', { class: 'note', text: 'No buses currently reporting in this direction.' }));
    for (const b of dir.buses) {
      kids.push(h('div', { class: 'busrow', onclick: () => map.easeTo({ center: [b.lon, b.lat], zoom: Math.max(map.getZoom(), 14), padding: viewPad() }) },
        h('div', { class: 'grow' }, `${b.vehicle_id} · ${b.speed_kph == null ? '–' : b.speed_kph + ' km/h'}`,
          h('small', { text: `${Math.round(b.progress * 100)}% of route${b.next_stop ? ' · next: ' + b.next_stop : ''}` })),
        h('button', { text: 'Track', onclick: (ev) => { ev.stopPropagation(); startTracking({ vid: b.vehicle_id, routeName: d.route.short_name, headsign: dir.headsign }); } })));
    }
  });
  box.replaceChildren(...kids);
  clearPlanLayers();
  setSrc('finder-line', FC(lines));
  setSrc('plan-stops', FC(stops));
  fitTo(all);
}
/* "411" finds 411UP, 411DOWN, 411A … : the server matches partial numbers, we list what it found. */
const fdSug = $('fd-sug'), fdInput = $('fd-route');
let fdTimer = null, fdSeq = 0;
async function searchRoutes(q) {
  const my = ++fdSeq;
  try {
    const r = await fetch('/api/routes/search?q=' + encodeURIComponent(q) + '&limit=30');
    if (!r.ok) return null;
    const d = await r.json();
    return my === fdSeq ? d.routes : null;
  } catch (_) { return null; }
}
const routeRow = (r) => h('div', { class: 'busrow', tabindex: '0', onclick: () => pickRoute(r),
  onkeydown: (ev) => ev.key === 'Enter' && pickRoute(r) },
  h('div', { class: 'grow' }, h('span', { class: 'badge', text: r.short_name || r.route_id }),
    h('small', { text: ` ${r.long_name && r.long_name !== r.short_name ? r.long_name + ' · ' : ''}${r.buses ? r.buses + ' live' : 'no live bus now'}` })));
function pickRoute(r) { fdSug.hidden = true; fdInput.value = r.short_name || r.route_id; showRoute(r.route_id); }
function listRoutes(routes, q) {
  const box = $('fd-results');
  if (!routes.length) { box.replaceChildren(h('div', { class: 'note warn', text: `No bus matches “${q}”. Try just the number, like 411.` })); return; }
  box.replaceChildren(h('div', { class: 'note', text: routes.length === 1 ? 'Found:' : `${routes.length} buses match “${q}” — pick one:` }), ...routes.map(routeRow));
}
async function findBus() {
  const q = fdInput.value.trim(); fdSug.hidden = true;
  if (!q) return;
  const routes = await searchRoutes(q);
  if (routes == null) { $('fd-results').replaceChildren(h('div', { class: 'note warn', text: 'Route data is still loading — try again in a moment.' })); return; }
  routes.length === 1 ? pickRoute(routes[0]) : listRoutes(routes, q);
}
fdInput.addEventListener('input', () => {
  clearTimeout(fdTimer);
  const q = fdInput.value.trim();
  if (!q) { fdSug.hidden = true; return; }
  fdTimer = setTimeout(async () => {
    const routes = await searchRoutes(q);
    if (!routes) return;
    fdSug.replaceChildren(...routes.slice(0, 8).map((r) => h('li', { tabindex: '0', onclick: () => pickRoute(r),
      onkeydown: (ev) => ev.key === 'Enter' && pickRoute(r), text: `${r.short_name || r.route_id}${r.buses ? ' · ' + r.buses + ' live' : ''}` })));
    fdSug.hidden = !routes.length;
  }, 160);
});
fdInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') findBus(); else if (e.key === 'Escape') fdSug.hidden = true; });
$('fd-go').onclick = findBus;

// "Which bus am I on?": nearest live bus to the rider's GPS position
$('fd-here').onclick = async () => {
  const box = $('fd-results');
  try {
    const me = await locate();
    const near = [];
    for (const [id, b] of buses) {
      const dy = (b.lat - me.lat) * 111000, dx = (b.lon - me.lon) * 111000 * Math.cos(me.lat * Math.PI / 180);
      const d = Math.hypot(dx, dy);
      if (d <= 150) near.push({ id, b, d });
    }
    near.sort((a, b) => a.d - b.d);
    map.easeTo({ center: [me.lon, me.lat], zoom: 16, padding: viewPad() });
    if (!near.length) {
      box.replaceChildren(h('div', { class: 'note warn', text: `No bus within 150 m of you${me.acc > 100 ? ` (your location is only accurate to ~${Math.round(me.acc)} m)` : ''}.` }));
      return;
    }
    box.replaceChildren(h('div', { class: 'note', text: 'Buses next to you — pick yours:' }),
      ...near.slice(0, 4).map(({ id, b, d }) => h('div', { class: 'busrow' },
        h('div', { class: 'grow' }, `${id}${b.route ? ' · route ' + b.route : ''}`, h('small', { text: `${Math.round(d)} m away` })),
        h('button', { text: "I'm on this", onclick: () => startTracking({ vid: id }) }))));
  } catch (e) { toast(e.message, 'bad'); }
};

/* ---------------------------------------------------------------- live trip tracker */
const TR = { vid: null, dest: null, destName: '', routeName: '', headsign: '', poll: null, tick: null, data: null,
  fired: new Set(), lastSummary: 0, lastOk: 0, lostSince: 0, wake: null, loadedStops: false };

function saveTrack() {
  if (!TR.vid) return localStorage.removeItem('bt.track');
  localStorage.setItem('bt.track', JSON.stringify({ vid: TR.vid, dest: TR.dest, destName: TR.destName, routeName: TR.routeName,
    headsign: TR.headsign, interval: $('tr-int').value, notify: $('tr-notify').checked, voice: $('tr-voice').checked, follow: $('tr-follow').checked }));
}

function announce(msg, important = false) {
  toast(msg, important ? 'important' : '');
  if ($('tr-notify').checked && 'Notification' in window && Notification.permission === 'granted') {
    try { new Notification('Delhi Bus Tracker', { body: msg, tag: 'bt-track', renotify: true }); } catch (_) { /* some mobile browsers need a service worker */ }
  }
  if (important && navigator.vibrate) navigator.vibrate([200, 100, 200]);
  if ($('tr-voice').checked && 'speechSynthesis' in window) {
    speechSynthesis.cancel(); speechSynthesis.speak(new SpeechSynthesisUtterance(msg));
  }
}

async function startTracking(opts, { resume = false } = {}) {
  stopTracking(true);
  Object.assign(TR, { vid: opts.vid, dest: opts.dest || null, destName: opts.destName || '', routeName: opts.routeName || '',
    headsign: opts.headsign || '', data: null, lostSince: 0, lastSummary: Date.now(), loadedStops: false });
  TR.fired = new Set();
  if (resume) {
    $('tr-int').value = opts.interval ?? '60';
    $('tr-notify').checked = !!opts.notify && 'Notification' in window && Notification.permission === 'granted';
    $('tr-voice').checked = !!opts.voice;
    $('tr-follow').checked = opts.follow !== false;
  }
  $('tracker').hidden = false;
  $('tr-route').textContent = TR.routeName || '…';
  $('tr-title').textContent = TR.headsign ? `→ ${TR.headsign}` : `Bus ${TR.vid}`;
  $('tr-main').className = ''; $('tr-main').replaceChildren(h('span', { text: 'Locating your bus…' }));
  map.setFilter('bus-sel', ['==', ['get', 'id'], TR.vid]);
  saveTrack();
  await loadDestOptions();
  await pollTrack();
  TR.poll = setInterval(pollTrack, 5000);
  TR.tick = setInterval(tickLast, 1000);
  acquireWake();
  if (!resume) announce(`Tracking bus ${TR.routeName ? TR.routeName + ' ' : ''}${TR.vid}${TR.destName ? ' to ' + TR.destName : ''}.`);
}

function stopTracking(quiet = false) {
  clearInterval(TR.poll); clearInterval(TR.tick);
  TR.poll = TR.tick = null;
  if (TR.wake) { TR.wake.release().catch(() => {}); TR.wake = null; }
  const was = TR.vid;
  TR.vid = null; saveTrack();
  $('tracker').hidden = true;
  if (was && !quiet) { toast('Stopped tracking.'); map.setFilter('bus-sel', ['==', ['get', 'id'], '']); }
}
$('tr-stop').onclick = () => stopTracking();

async function loadDestOptions() {
  const sel = $('tr-dest');
  const r = await fetch(`/api/vehicles/${encodeURIComponent(TR.vid)}?stops=80`);
  const opts = [h('option', { value: '', text: '— no destination —' })];
  if (r.ok) {
    const d = await r.json();
    if (d.route_name && !TR.routeName) { TR.routeName = d.route_name; $('tr-route').textContent = d.route_name; }
    if (d.headsign && !TR.headsign) { TR.headsign = d.headsign; $('tr-title').textContent = `→ ${d.headsign}`; }
    for (const s of d.upcoming || []) opts.push(h('option', { value: s.stop_id, text: `${s.name} · ${fmtDur(s.eta_s)}` }));
  }
  if (TR.dest && !opts.some((o) => o.value === TR.dest)) opts.push(h('option', { value: TR.dest, text: TR.destName || TR.dest }));
  sel.replaceChildren(...opts);
  sel.value = TR.dest || '';
}
$('tr-dest').onchange = () => {
  const o = $('tr-dest').selectedOptions[0];
  TR.dest = $('tr-dest').value || null;
  TR.destName = TR.dest ? o.textContent.split(' · ')[0] : '';
  TR.fired = new Set(); saveTrack(); pollTrack();
};

async function pollTrack() {
  if (!TR.vid) return;
  const vid = TR.vid;
  let r;
  try { r = await fetch(`/api/track/${encodeURIComponent(vid)}` + (TR.dest ? `?dest=${encodeURIComponent(TR.dest)}` : '')); }
  catch (_) { return setPill('lost', 'Offline'); }
  if (vid !== TR.vid) return;
  if (r.status === 404) {
    TR.lostSince ||= Date.now();
    const gap = (Date.now() - TR.lostSince) / 1000;
    setPill('lost', 'No signal');
    $('tr-main').className = 'alert';
    $('tr-main').replaceChildren(h('span', { text: 'Lost contact with this bus' }), h('small', { text: 'It stopped reporting. Keeping an eye out…' }));
    if (gap > 60 && !TR.fired.has('lost')) { TR.fired.add('lost'); announce('Lost contact with your bus — it has stopped reporting its position.', true); }
    if (gap > 300) { announce('Tracking ended: the bus is no longer reporting.'); stopTracking(true); }
    return;
  }
  if (!r.ok) return;
  const d = await r.json();
  TR.lostSince = 0; TR.fired.delete('lost');
  TR.data = d; TR.lastOk = Date.now();
  renderTrack(d); trackEvents(d); trackFollow(d);
}

function setPill(kind, text) {
  const p = $('tr-pill'); p.className = 'pill' + (kind === 'live' ? '' : ' ' + kind); p.textContent = text;
}

function renderTrack(d) {
  setPill(d.age_s > 60 ? 'stale' : 'live', d.age_s > 60 ? `Signal ${d.age_s}s old` : 'Live');
  if (d.route_name) $('tr-route').textContent = TR.routeName = d.route_name;
  if (d.headsign) $('tr-title').textContent = `→ ${(TR.headsign = d.headsign)}`;
  $('tr-bar').style.width = `${Math.round((d.progress || 0) * 100)}%`;
  const main = $('tr-main'); main.className = '';
  const dest = d.dest;
  if (!d.tracked) {
    main.replaceChildren(h('span', { text: 'Position only' }), h('small', { text: 'This bus is not matched to a route, so stop times are unavailable.' }));
  } else if (d.status === 'ended') {
    main.className = 'ok'; main.replaceChildren(h('span', { text: 'This trip has reached its last stop' }));
  } else if (dest && dest.status === 'arrived') {
    main.className = 'ok'; main.replaceChildren(h('span', {}, ico('bell'), ` Get off now — ${dest.name}`));
  } else if (dest && dest.status === 'passed') {
    main.className = 'alert'; main.replaceChildren(h('span', {}, ico('alert'), ` ${dest.name} has been passed`), h('small', { text: 'Get off at the next stop and take a bus back.' }));
  } else if (dest && dest.status === 'not_on_route') {
    main.className = 'alert'; main.replaceChildren(h('span', { text: "This bus doesn't call at that stop" }));
  } else if (dest) {
    main.replaceChildren(h('span', { text: `${dest.name} in ${fmtDur(dest.eta_s)}` }),
      h('small', { text: `${dest.stops_away} stop${dest.stops_away === 1 ? '' : 's'} · ${fmtKm(dest.distance_m)} · range ${fmtDur(dest.eta_low_s)}–${fmtDur(dest.eta_high_s)}` }));
  } else if (d.next_stop) {
    main.replaceChildren(h('span', { text: `Next: ${d.next_stop.name}` }), h('small', { text: `in ${fmtDur(d.next_stop.eta_s)} — choose where you're getting off to get alerts` }));
  }
  $('tr-next').textContent = d.next_stop ? `Next stop: ${d.next_stop.name} in ${fmtDur(d.next_stop.eta_s)}`
    + (d.speed_kph != null ? ` · ${d.speed_kph} km/h` : '') + (d.final_stop ? ` · ends at ${d.final_stop}` : '') : '';
}

function trackEvents(d) {
  const dest = d.dest, fired = TR.fired, name = dest && dest.name;
  const once = (key, msg, important) => { if (!fired.has(key)) { fired.add(key); announce(msg, important); } };
  if (dest && dest.status === 'ahead') {
    if (dest.stops_away <= 3) once('far', `${dest.stops_away} stop${dest.stops_away === 1 ? '' : 's'} to ${name} — about ${fmtDur(dest.eta_s)}.`);
    if (dest.stops_away <= 1) once('next', `Your stop, ${name}, is next. Get ready to get off.`, true);
  }
  if (dest && dest.status === 'arrived') once('arr', `Arriving at ${name} — get off now.`, true);
  if (dest && dest.status === 'passed') once('miss', `You may have passed ${name}. Get off at the next stop.`, true);
  if (d.status === 'ended') { once('end', 'Your bus has reached its last stop.', true); }
  // regular progress summary every N seconds
  const every = +$('tr-int').value * 1000;
  if (every && Date.now() - TR.lastSummary >= every && d.next_stop && !(dest && dest.status !== 'ahead')) {
    TR.lastSummary = Date.now();
    announce(`Bus ${d.route_name || ''}: next stop ${d.next_stop.name} in ${fmtDur(d.next_stop.eta_s)}`
      + (dest && dest.status === 'ahead' ? ` · ${name} in ${fmtDur(dest.eta_s)} (${dest.stops_away} stops)` : ''));
  }
}

function trackFollow(d) {
  if (!$('tr-follow').checked) return;
  const [, lat, lon] = d.vehicle;
  map.easeTo({ center: [lon, lat], zoom: Math.max(map.getZoom(), 14.5), duration: 1500, padding: viewPad() });
}
map.on('dragstart', () => { if (TR.vid) $('tr-follow').checked = false; });  // user took control of the map

function tickLast() {
  if (!TR.lastOk) return;
  $('tr-last').textContent = `updated ${Math.round((Date.now() - TR.lastOk) / 1000)}s ago`;
}

$('tr-notify').onchange = async () => {
  const box = $('tr-notify');
  if (box.checked) {
    if (!('Notification' in window)) { box.checked = false; return toast('This browser does not support notifications. In-app alerts still work.', 'bad'); }
    if (Notification.permission === 'default') await Notification.requestPermission();
    if (Notification.permission !== 'granted') { box.checked = false; toast('Notifications are blocked in your browser settings. In-app alerts still work.', 'bad'); }
  }
  saveTrack();
};
for (const id of ['tr-int', 'tr-voice', 'tr-follow']) $(id).onchange = saveTrack;

// Keep the screen awake while tracking (mobile browsers pause timers in the background).
async function acquireWake() {
  try { if ('wakeLock' in navigator && TR.vid) TR.wake = await navigator.wakeLock.request('screen'); } catch (_) { /* denied: fine */ }
}
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && TR.vid) { acquireWake(); pollTrack(); } });

// Resume after a page reload.
map.on('load', () => {
  try {
    const saved = JSON.parse(localStorage.getItem('bt.track') || 'null');
    if (saved && saved.vid) startTracking(saved, { resume: true });
  } catch (_) { localStorage.removeItem('bt.track'); }
});
