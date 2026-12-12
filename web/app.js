'use strict';
/* MRDT Link Monitor dashboard. Data: /api/state, /api/history, /api/track, live updates over /api/events (SSE). */

const $ = (s, el = document) => el.querySelector(s);
const LINK_COLORS = { '900MHz': '#f59e0b', '2.4GHz': '#3b82f6', '5.8GHz': '#c084fc' };
const SIDE_COLORS = { rover: '#3b82f6', base: '#f97316' };
// One link: color rover vs base. Several links: color by link, base station dashed.
function seriesColor(r) { return S.links.length === 1 ? SIDE_COLORS[r.side] || '#888' : LINK_COLORS[r.link] || '#888'; }
LINK_COLORS['5GHz'] = '#c084fc'; LINK_COLORS['6GHz'] = '#22d3ee'; LINK_COLORS['60GHz'] = '#f472b6';
const FIX_NAMES = { 0: 'No fix', 1: 'Dead reckoning', 2: '2D', 3: '3D', 4: '3D+DR', 5: 'Time only' };
const DEFAULT_CENTER = [37.951988, -91.784514]; // Phelps Health / old Miner golf course, Rolla MO
const MAX_HISTORY_S = 1800;

const S = {
  radios: [], byName: {}, links: [], latest: {}, gps: {}, base: null, antenna: null,
  windowS: 300, clockOffset: 0, started: 0, rc: {}, track: [], trackLayer: null,
  series: {}, charts: {}, settingBase: false,
};
const serverNow = () => Date.now() / 1000 + S.clockOffset;

// ---------- formatting ----------
const isNum = (v) => typeof v === 'number' && isFinite(v);
function fmt(v, d = 0, unit = '') { return isNum(v) ? v.toFixed(d) + unit : '–'; }
function fmtDur(s) {
  if (!isNum(s)) return '–';
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h >= 24) return `${Math.floor(h / 24)}d ${h % 24}h`;
  if (h) return `${h}h ${String(m).padStart(2, '0')}m`;
  if (m) return `${m}m ${String(sec).padStart(2, '0')}s`;
  return `${sec}s`;
}
function fmtDist(m) { return !isNum(m) ? '–' : m >= 1000 ? (m / 1000).toFixed(2) + ' km' : m.toFixed(m < 100 ? 1 : 0) + ' m'; }
function timeStr(t) { const d = new Date(t * 1000); return d.toLocaleTimeString([], { hour12: false }); }
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
function grade(v, good, warn, higherIsBetter = true) {
  if (!isNum(v)) return 'v-off';
  if (higherIsBetter) return v >= good ? 'v-good' : v >= warn ? 'v-warn' : 'v-bad';
  return v <= good ? 'v-good' : v <= warn ? 'v-warn' : 'v-bad';
}
const rssiGrade = (v) => grade(v, -65, -78);
function sumNull(a, b) { return isNum(a) || isNum(b) ? (a || 0) + (b || 0) : null; }

// ---------- geo ----------
function haversine(a, b, c, d) {
  const R = 6371008.8, r = Math.PI / 180, dp = (c - a) * r, dl = (d - b) * r;
  const x = Math.sin(dp / 2) ** 2 + Math.cos(a * r) * Math.cos(c * r) * Math.sin(dl / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(x));
}
function bearing(a, b, c, d) {
  const r = Math.PI / 180, y = Math.sin((d - b) * r) * Math.cos(c * r);
  const x = Math.cos(a * r) * Math.sin(c * r) - Math.sin(a * r) * Math.cos(c * r) * Math.cos((d - b) * r);
  return (Math.atan2(y, x) / r + 360) % 360;
}
function destination(lat, lon, brg, dist) {
  const R = 6371008.8, r = Math.PI / 180, d = dist / R, t = brg * r, p1 = lat * r, l1 = lon * r;
  const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(t));
  const l2 = l1 + Math.atan2(Math.sin(t) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
  return [p2 / r, l2 / r];
}

async function getJSON(url) { const r = await fetch(url, { cache: 'no-store' }); return r.json(); }
async function postJSON(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return r.json();
}

// ---------- top bar ----------
function setPill(id, cls, text) {
  const el = $('#pill-' + id); if (!el) return;
  el.querySelector('.dot').className = 'dot ' + (cls || '');
  el.querySelector('b').textContent = text;
}

// ---------- link cards ----------
const ROWS = [
  ['Host ping', (s) => s.reachable ? [fmt(s.host_ping_ms, 1, ' ms'), grade(s.host_ping_ms, 30, 150, false)] : ['NO API', 'v-bad']],
  ['RSSI', (s) => [rssiHTML(s.rssi_dbm), rssiGrade(s.rssi_dbm), true]],
  ['Chains ch0 / ch1', (s) => [`${fmt(s.rssi_ch0_dbm)} / ${fmt(s.rssi_ch1_dbm)}`, '']],
  ['Peer hears us', (s) => [fmt(s.tx_rssi_dbm, 0, ' dBm'), rssiGrade(s.tx_rssi_dbm)]],
  ['SNR / noise', (s) => [`${fmt(s.snr_db, 0, ' dB')} / ${fmt(s.noise_floor_dbm)}`, grade(s.snr_db, 25, 15)]],
  ['CCQ tx / rx', (s) => [`${fmt(s.tx_ccq_pct, 0, '%')} / ${fmt(s.rx_ccq_pct, 0, '%')}`, grade(s.tx_ccq_pct, 80, 50)]],
  ['PHY rate tx / rx', (s) => [`${fmt(s.tx_rate_mbps, 0)} / ${fmt(s.rx_rate_mbps, 0)} Mbps`, '']],
  ['Traffic rx / tx', (s) => [`${fmt(s.wl_rx_mbps, 2)} / ${fmt(s.wl_tx_mbps, 2)} Mbps`, '']],
  ['Est. capacity', (s) => [fmt(s.p_throughput_mbps, 1, ' Mbps'), '']],
  ['TX retries', (s) => [fmt(s.tx_retry_pct, 1, '%'), grade(s.tx_retry_pct, 10, 30, false)]],
  ['Drops rx / tx / queue', (s) => [`${fmt(s.wl_rx_drop)} / ${fmt(s.wl_tx_drop)} / ${fmt(s.wl_tx_queue_drop)}`,
    (s.wl_rx_drop || 0) + (s.wl_tx_drop || 0) + (s.wl_tx_queue_drop || 0) > 0 ? 'v-warn' : '']],
  ['Air ping / loss (device)', (s) => [`${fmt(s.peer_ping_avg_ms, 1, ' ms')} / ${fmt(s.peer_ping_loss_pct, 0, '%')}`,
    grade(s.peer_ping_loss_pct, 0, 34, false)]],
  ['API RTT', (s) => [fmt(s.api_rtt_ms, 0, ' ms'), '']],
  ['Connected for', (s) => [fmtDur(s.reg_uptime_s), '']],
  ['Interface / freq / width', (s) => [`${esc(s.iface || '')} ${fmt(s.frequency_mhz)} ${esc(s.channel_width || '')}`, '']],
  ['TX power', (s) => [fmt(s.tx_power_dbm, 0, ' dBm'), '']],
  ['CPU / temp / V', (s) => [`${fmt(s.cpu_load_pct, 0, '%')} / ${fmt(s.temperature_c, 0, '°C')} / ${fmt(s.voltage_v, 1)}`, '']],
  ['Status', (s) => [esc(s.status || (s.reachable ? '' : 'unreachable')), '']],
];

const ALWAYS_ROWS = new Set(['RSSI', 'PHY rate tx / rx', 'Traffic rx / tx', 'Air ping / loss (device)', 'Connected for', 'Status']);

function rssiHTML(v) {
  if (!isNum(v)) return '–';
  const pct = Math.max(0, Math.min(100, (v + 95) / 50 * 100));
  return `${v.toFixed(0)} dBm<span class="rssibar"><i style="width:${pct}%;background:${rssiColor(v)}"></i></span>`;
}

function buildLinkCards() {
  const wrap = $('#links');
  wrap.innerHTML = '';
  for (const link of S.links) {
    const rover = S.radios.find((r) => r.link === link && r.side === 'rover');
    const base = S.radios.find((r) => r.link === link && r.side === 'base');
    const cols = [rover, base].filter(Boolean);
    const card = document.createElement('div');
    card.className = 'link-card';
    card.style.setProperty('--lc', LINK_COLORS[link] || '#ff7a1a');
    card.dataset.link = link;
    card.innerHTML = `
      <div class="link-head">
        <div class="band">${esc(link)}</div><span class="badge" data-k="badge">–</span>
        <div class="big">
          <div><span>Rover RSSI</span><b data-k="rr">–</b></div>
          <div><span>Base RSSI</span><b data-k="br">–</b></div>
          <div><span>Traffic</span><b data-k="tp">–</b></div>
          <div><span>Air ping</span><b data-k="ap">–</b></div>
        </div>
      </div>
      <table class="m"><thead><tr><th></th>${cols.map((r) => `<th>${r.side === 'rover' ? 'Rover' : 'Base'}<span class="host">${esc(r.host)}</span></th>`).join('')}</tr></thead>
      <tbody>${ROWS.map((row, i) => `<tr><td>${row[0]}</td>${cols.map((r) => `<td data-r="${esc(r.name)}" data-i="${i}">–</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    wrap.appendChild(card);
  }
}

function updateLinkCard(link) {
  const card = document.querySelector(`.link-card[data-link="${CSS.escape(link)}"]`);
  if (!card) return;
  const rover = S.radios.find((r) => r.link === link && r.side === 'rover');
  const base = S.radios.find((r) => r.link === link && r.side === 'base');
  const rs = rover && S.latest[rover.name], bs = base && S.latest[base.name];
  for (const s of [rs, bs]) {
    if (!s) continue;
    const stale = serverNow() - (s.epoch || 0) > 5;
    ROWS.forEach((row, i) => {
      const td = card.querySelector(`td[data-r="${CSS.escape(s.radio)}"][data-i="${i}"]`);
      if (!td) return;
      let [txt, cls, html] = row[1](s);
      if (!s.reachable && i > 0) { txt = '–'; cls = 'v-off'; html = false; }
      td.className = stale ? 'v-off' : cls || '';
      if (html) td.innerHTML = txt; else td.textContent = txt;
    });
  }
  card.querySelectorAll('tbody tr').forEach((tr, i) => {
    if (i === 0 || ALWAYS_ROWS.has(ROWS[i][0])) return;
    const has = [rs, bs].some((s) => s && s.reachable && ROWS[i][1](s)[0].replace(/<[^>]*>/g, '').replace(/–|\/|\s/g, '').length > 0);
    if (has) tr.dataset.seen = '1';
    tr.style.display = tr.dataset.seen || ![rs, bs].some((s) => s && s.reachable) ? '' : 'none';
  });
  const reach = [rs, bs].filter((s) => s && s.reachable);
  const reg = reach.some((s) => s.registered === true);
  const badge = card.querySelector('[data-k="badge"]');
  let txt = 'NO DATA', cls = '';
  if (rs || bs) {
    if (!reach.length) { txt = 'NO API'; cls = 'bad'; }
    else if (reg) {
      const worst = Math.min(...reach.map((s) => isNum(s.rssi_dbm) ? s.rssi_dbm : 0));
      txt = 'LINK UP'; cls = worst >= -78 ? 'good' : 'warn';
      if (reach.length < 2) { txt = 'UP (1 side)'; cls = 'warn'; }
    } else if (reach.some((s) => s.registered === false)) { txt = 'LINK DOWN'; cls = 'bad'; }
    else { txt = 'NO RADIO DATA'; cls = 'warn'; }
  }
  badge.textContent = txt; badge.className = 'badge ' + cls;
  const set = (k, html, c = '') => { const el = card.querySelector(`[data-k="${k}"]`); el.innerHTML = html; el.className = c; };
  set('rr', rs && rs.reachable ? fmt(rs.rssi_dbm, 0) : '–', rs ? rssiGrade(rs.rssi_dbm) : '');
  set('br', bs && bs.reachable ? fmt(bs.rssi_dbm, 0) : '–', bs ? rssiGrade(bs.rssi_dbm) : '');
  const tps = [rs, bs].filter(Boolean).map((s) => sumNull(s.wl_rx_mbps, s.wl_tx_mbps)).filter(isNum);
  set('tp', tps.length ? Math.max(...tps).toFixed(2) + '<small> Mb</small>' : '–');
  const ap = [bs, rs].find((s) => s && isNum(s.peer_ping_avg_ms));
  set('ap', ap ? ap.peer_ping_avg_ms.toFixed(1) + '<small> ms</small>' : '–');
}

// ---------- charts ----------
const CHARTS = [
  { id: 'rssi', canvas: 'c-rssi', val: (s) => s.rssi_dbm, opts: { suggestedMin: -95, suggestedMax: -40 } },
  { id: 'tp', canvas: 'c-tp', val: (s) => sumNull(s.wl_rx_mbps, s.wl_tx_mbps), opts: { min: 0 } },
  { id: 'air', canvas: 'c-air', val: (s) => s.peer_ping_avg_ms, opts: { min: 0 } },
  { id: 'phy', canvas: 'c-phy', val: (s) => s.tx_rate_mbps, opts: { min: 0 } },
];

function chartColors() {
  const cs = getComputedStyle(document.body);
  return { grid: cs.getPropertyValue('--line').trim(), text: cs.getPropertyValue('--muted').trim() };
}

function buildCharts() {
  const c = chartColors();
  for (const def of CHARTS) {
    const datasets = S.radios.map((r) => ({
      label: r.name, data: [], radio: r.name,
      borderColor: seriesColor(r), backgroundColor: seriesColor(r),
      borderDash: r.side === 'base' ? [5, 4] : [], spanGaps: false,
    }));
    S.charts[def.id] = new Chart(document.getElementById(def.canvas), {
      type: 'line',
      data: { datasets },
      options: {
        animation: false, responsive: true, maintainAspectRatio: false, parsing: false, normalized: true,
        interaction: { mode: 'nearest', axis: 'x', intersect: false },
        elements: { point: { radius: 0, hitRadius: 6 }, line: { borderWidth: 1.7, tension: 0 } },
        plugins: { legend: { display: false },
          tooltip: { callbacks: { title: (it) => it.length ? timeStr(it[0].parsed.x) : '' } } },
        scales: {
          x: { type: 'linear', ticks: { color: c.text, maxTicksLimit: 6, callback: (v) => timeStr(v) }, grid: { color: c.grid } },
          y: { ...def.opts, ticks: { color: c.text }, grid: { color: c.grid } },
        },
      },
    });
  }
  $('#chart-legend').innerHTML = S.links.length === 1
    ? `<span><i style="background:${SIDE_COLORS.rover}"></i>${S.links[0]} rover</span><span><i class="dash" style="color:${SIDE_COLORS.base}"></i>${S.links[0]} base station</span>`
    : S.links.map((l) => `<span><i style="background:${LINK_COLORS[l]}"></i>${l}</span>`).join('') +
      `<span><i style="background:#999"></i>rover</span><span><i class="dash" style="color:#999"></i>base station</span>`;
}

function applyChartTheme() {
  const c = chartColors();
  for (const ch of Object.values(S.charts)) {
    for (const ax of Object.values(ch.options.scales)) { ax.ticks.color = c.text; ax.grid.color = c.grid; }
    ch.update('none');
  }
}

function addSample(s) {
  const idx = S.radios.findIndex((r) => r.name === s.radio);
  if (idx < 0) return;
  const cutoff = serverNow() - MAX_HISTORY_S - 30;
  for (const def of CHARTS) {
    const ds = S.charts[def.id].data.datasets[idx];
    const v = s.reachable ? def.val(s) : null;
    const last = ds.data[ds.data.length - 1];
    if (last && s.epoch <= last.x) continue;
    ds.data.push({ x: s.epoch, y: isNum(v) ? v : null });
    while (ds.data.length && ds.data[0].x < cutoff) ds.data.shift();
  }
}

function renderCharts() {
  const now = serverNow();
  for (const ch of Object.values(S.charts)) {
    ch.options.scales.x.min = now - S.windowS;
    ch.options.scales.x.max = now;
    ch.update('none');
  }
}

// ---------- map ----------
let map, roverMarker, accCircle, baseMarker, baseLine, distMarker, antennaLine;

function rssiColor(v) {
  if (!isNum(v)) return '#7a7a7a';
  const t = Math.max(0, Math.min(1, (v + 90) / 40));
  return `hsl(${Math.round(t * 125)}, 85%, 48%)`;
}
function tpColor(v, max) {
  if (!isNum(v)) return '#7a7a7a';
  const t = Math.max(0, Math.min(1, v / Math.max(max, 0.001)));
  return `hsl(${Math.round(t * 125)}, 85%, 48%)`;
}

function initMap(tiles, overlay) {
  map = L.map('map', { preferCanvas: true, maxZoom: 21, zoomControl: true }).setView(DEFAULT_CENTER, 17);
  const bases = {}, overlays = {};
  let firstBase = null;
  for (const t of tiles) {
    const layer = L.tileLayer(t.url, {
      maxNativeZoom: t.maxzoom, minNativeZoom: t.minzoom, maxZoom: 21, attribution: t.attribution || '',
      errorTileUrl: 'data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==',
    });
    if (t.overlay) { overlays[t.name || t.id] = layer; layer.addTo(map); }
    else { bases[t.name || t.id] = layer; if (!firstBase) { firstBase = layer; layer.addTo(map); } }
  }
  if (overlay && overlay.features && overlay.features.length) {
    const ol = L.geoJSON(overlay, {
      style: (f) => ({ color: f.properties?.color || '#ff7a1a', weight: 2, fillOpacity: 0.06 }),
      pointToLayer: (f, ll) => L.circleMarker(ll, { radius: 6, color: f.properties?.color || '#ff7a1a' }),
      onEachFeature: (f, l) => f.properties?.name && l.bindTooltip(esc(f.properties.name)),
    }).addTo(map);
    overlays['Test area overlay'] = ol;
  }
  S.trackLayer = L.layerGroup().addTo(map);
  overlays['Rover track'] = S.trackLayer;
  L.control.layers(bases, overlays, { collapsed: true, position: 'topright' }).addTo(map);
  L.control.scale({ imperial: true, metric: true }).addTo(map);

  if (!tiles.length) {
    const m = $('#map-msg');
    m.innerHTML = 'No cached map tiles yet. On a computer with internet run <code>python cache_tiles.py</code> in the link monitor folder, then reload.';
    m.classList.remove('hidden');
  } else {
    const withBounds = tiles.find((t) => t.bounds);
    if (withBounds) map.fitBounds(withBounds.bounds, { maxZoom: 17 });
  }

  map.on('dragstart', () => { $('#follow').checked = false; });
  map.on('click', (e) => {
    if (!S.settingBase) return;
    S.settingBase = false;
    $('#set-base').classList.remove('armed');
    $('#set-base').textContent = 'Set base station';
    postJSON('/api/base', { lat: e.latlng.lat, lon: e.latlng.lng, source: 'map click' });
  });
}

const ROVER_SVG = `<svg width="34" height="34" viewBox="-17 -17 34 34"><g class="rot">
  <circle r="15" fill="rgba(255,122,26,.25)" stroke="#ff7a1a" stroke-width="1.5"/>
  <path d="M0,-12 L8,9 L0,4 L-8,9 Z" fill="#ff7a1a" stroke="#fff" stroke-width="1.5" stroke-linejoin="round"/></g></svg>`;
const BASE_SVG = `<svg width="30" height="30" viewBox="0 0 30 30"><circle cx="15" cy="15" r="13" fill="#0ea5e9" stroke="#fff" stroke-width="2"/>
  <path d="M15 7 L15 23 M10 23 L20 23 M11 11 Q15 6 19 11 M9 8 Q15 1 21 8" stroke="#fff" stroke-width="2" fill="none" stroke-linecap="round"/></svg>`;

function updateGps(g) {
  S.gps = { ...S.gps, ...g };
  if (!isNum(S.gps.lat) || !isNum(S.gps.lon)) return;
  const ll = [S.gps.lat, S.gps.lon];
  if (!roverMarker) {
    roverMarker = L.marker(ll, { icon: L.divIcon({ className: 'rover-icon', html: ROVER_SVG, iconSize: [34, 34], iconAnchor: [17, 17] }), zIndexOffset: 1000 })
      .addTo(map).bindTooltip('Rover');
    accCircle = L.circle(ll, { radius: 1, color: '#ff7a1a', weight: 1, fillOpacity: 0.08, interactive: false }).addTo(map);
  }
  roverMarker.setLatLng(ll);
  const rot = roverMarker.getElement()?.querySelector('.rot');
  if (rot) rot.setAttribute('transform', `rotate(${isNum(S.gps.heading_deg) ? S.gps.heading_deg : 0})`);
  accCircle.setLatLng(ll);
  accCircle.setRadius(isNum(S.gps.hacc_m) ? Math.max(S.gps.hacc_m, 0.1) : 0.1);
  if ($('#follow').checked) map.panTo(ll, { animate: false });
  updateBaseLine();
}

function setBase(b) {
  S.base = b;
  if (!b) return;
  const ll = [b.lat, b.lon];
  if (!baseMarker) {
    baseMarker = L.marker(ll, { draggable: true, icon: L.divIcon({ className: 'base-icon', html: BASE_SVG, iconSize: [30, 30], iconAnchor: [15, 15] }) })
      .addTo(map).bindTooltip('Base station (drag to move)');
    baseMarker.on('dragend', () => { const p = baseMarker.getLatLng(); postJSON('/api/base', { lat: p.lat, lon: p.lng, source: 'dragged' }); });
  } else baseMarker.setLatLng(ll);
  updateBaseLine();
}

function updateBaseLine() {
  if (!S.base || !isNum(S.gps.lat)) return;
  const a = [S.base.lat, S.base.lon], b = [S.gps.lat, S.gps.lon];
  const d = haversine(a[0], a[1], b[0], b[1]);
  if (!baseLine) {
    baseLine = L.polyline([a, b], { color: '#fff', weight: 2, dashArray: '6 6', opacity: 0.85, interactive: false }).addTo(map);
    distMarker = L.marker(a, { interactive: false, icon: L.divIcon({ className: '', html: '', iconSize: null }) }).addTo(map);
  }
  baseLine.setLatLngs([a, b]);
  distMarker.setLatLng([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]);
  distMarker.setIcon(L.divIcon({ className: '', iconSize: null,
    html: `<div class="leaflet-tooltip dist-label" style="position:relative;transform:translate(-50%,-50%)">${fmtDist(d)}</div>` }));
  updateAntenna();
}

function updateAntenna() {
  if (!S.base || !isNum(S.antenna)) { if (antennaLine) { antennaLine.remove(); antennaLine = null; } return; }
  const len = isNum(S.gps.lat) ? Math.max(80, haversine(S.base.lat, S.base.lon, S.gps.lat, S.gps.lon) * 1.1) : 150;
  const end = destination(S.base.lat, S.base.lon, S.antenna, len);
  const pts = [[S.base.lat, S.base.lon], end];
  if (!antennaLine) antennaLine = L.polyline(pts, { color: '#0ea5e9', weight: 3, opacity: 0.9, interactive: false }).addTo(map).bindTooltip('Antenna pointing');
  else antennaLine.setLatLngs(pts);
}

// ---------- track (coverage map) ----------
function trackValue(p) {
  const radio = $('#track-radio').value, metric = $('#track-metric').value;
  return p[metric] ? p[metric][radio] : null;
}
function trackColor(p, tpMax) {
  return $('#track-metric').value === 'tp' ? tpColor(trackValue(p), tpMax) : rssiColor(trackValue(p));
}
function tpMaxOf() {
  const radio = $('#track-radio').value;
  return Math.max(1, ...S.track.map((p) => (p.tp && isNum(p.tp[radio]) ? p.tp[radio] : 0)));
}
function addTrackPoint(p) {
  const m = L.circleMarker([p.lat, p.lon], { radius: 4.5, stroke: false, fillOpacity: 0.95, fillColor: trackColor(p, tpMaxOf()) });
  m.on('click', () => {
    const rows = S.radios.map((r) => `<tr><td>${esc(r.name)}</td><td style="text-align:right">${fmt(p.r?.[r.name], 0, ' dBm')}</td><td style="text-align:right">${fmt(p.tp?.[r.name], 2, ' Mbps')}</td></tr>`).join('');
    const dist = S.base ? `<br>to base: ${fmtDist(haversine(S.base.lat, S.base.lon, p.lat, p.lon))}` : '';
    m.bindPopup(`<b>${timeStr(p.t)}</b>${dist}<br>±${fmt(p.hacc, 1)} m<table>${rows}</table>`).openPopup();
  });
  p._m = m;
  S.track.push(p);
  m.addTo(S.trackLayer);
}
function recolorTrack() {
  const mx = tpMaxOf();
  for (const p of S.track) p._m.setStyle({ fillColor: trackColor(p, mx) });
  drawLegend();
}
function drawLegend() {
  const tp = $('#track-metric').value === 'tp';
  const stops = Array.from({ length: 6 }, (_, i) => `hsl(${Math.round(i / 5 * 125)},85%,48%)`).join(',');
  $('#legend').innerHTML = `<div>${tp ? 'Throughput' : 'RSSI'} · ${esc($('#track-radio').value)}</div>
    <div class="bar" style="background:linear-gradient(90deg,${stops})"></div>
    <div class="ends"><span>${tp ? '0' : '-90'}</span><span>${tp ? tpMaxOf().toFixed(1) + ' Mbps' : '-50 dBm'}</span></div>`;
}

// ---------- events ----------
function addEvent(e) {
  const li = document.createElement('li');
  li.className = e.level || 'info';
  li.innerHTML = `<time>${timeStr(e.t)}</time>${esc(e.text)}`;
  const ol = $('#events');
  ol.prepend(li);
  while (ol.children.length > 300) ol.lastChild.remove();
}

// ---------- periodic UI refresh ----------
function tick() {
  const now = serverNow();
  if (S.started) $('#session-text').textContent = fmtDur(now - S.started);
  // GPS pill
  const g = S.gps;
  if (isNum(g.lat)) {
    const age = now - (g.epoch || 0);
    let fix = FIX_NAMES[g.fix_type] ?? (isNum(g.fix_type) ? 'fix ' + g.fix_type : 'fix ?');
    if (g.differential) fix += ' diff';
    const parts = [fix];
    if (isNum(g.satellites)) parts.push(g.satellites + ' sats');
    if (isNum(g.hacc_m)) parts.push('±' + g.hacc_m.toFixed(1) + ' m');
    if (age > 3) parts.push(fmtDur(age) + ' old');
    const cls = age > 5 ? 'bad' : (g.fix_type >= 3 && (!isNum(g.hacc_m) || g.hacc_m < 5)) ? 'good' : 'warn';
    setPill('gps', cls, parts.join(' · '));
  }
  if (S.base && isNum(g.lat)) {
    $('#dist-text').textContent = fmtDist(haversine(S.base.lat, S.base.lon, g.lat, g.lon));
    $('#bearing-text').textContent = bearing(S.base.lat, S.base.lon, g.lat, g.lon).toFixed(0) + '°';
  } else if (!S.base) { $('#dist-text').textContent = 'set base'; }
  // RoveComm pill
  const rc = S.rc || {};
  const lastAge = rc.last_packet ? now - rc.last_packet : null;
  if (isNum(lastAge) && lastAge < 3) setPill('rc', 'good', 'receiving');
  else if (String(rc.state || '').startsWith('error')) setPill('rc', 'bad', 'error');
  else if (rc.state === 'disabled') setPill('rc', '', 'off');
  else setPill('rc', 'warn', isNum(lastAge) ? `no data ${fmtDur(lastAge)}` : 'waiting for Nav');
  // Logging pill: the server reports every 5 s whether samples are really reaching the disk
  const h = S.health;
  if (h && h.t) {
    if (now - h.t > 15) setPill('log', 'bad', 'no report');
    else if (!h.log_ok) setPill('log', 'bad', h.dead && h.dead.length ? 'STOPPED: ' + h.dead.join(', ') : 'WRITE FAILED');
    else setPill('log', isNum(h.free_gb) && h.free_gb < 1 ? 'warn' : 'good', 'saving' + (isNum(h.free_gb) ? ` · ${h.free_gb.toFixed(0)} GB free` : ''));
  }
  for (const l of S.links) updateLinkCard(l);
  renderCharts();
}

// ---------- live updates ----------
function connectSSE() {
  const es = new EventSource('/api/events');
  let hadError = false;
  es.onopen = async () => {
    setPill('conn', 'good', 'live');
    if (hadError) { const st = await getJSON('/api/state'); applyState(st); }
  };
  es.onerror = () => { hadError = true; setPill('conn', 'bad', 'reconnecting'); };
  es.addEventListener('radio', (e) => {
    const s = JSON.parse(e.data);
    S.latest[s.radio] = s;
    addSample(s);
  });
  es.addEventListener('gps', (e) => { const g = JSON.parse(e.data); S.rc.last_packet = g.epoch; updateGps(g); });
  es.addEventListener('track', (e) => addTrackPoint(JSON.parse(e.data)));
  es.addEventListener('track_clear', () => { S.trackLayer.clearLayers(); S.track = []; drawLegend(); });
  es.addEventListener('base', (e) => setBase(JSON.parse(e.data)));
  es.addEventListener('antenna', (e) => { S.antenna = JSON.parse(e.data).heading; updateAntenna(); });
  es.addEventListener('health', (e) => { S.health = JSON.parse(e.data); });
  es.addEventListener('event', (e) => addEvent(JSON.parse(e.data)));
  es.addEventListener('radios', (e) => {
    const names = JSON.parse(e.data).map((r) => r.name).join();
    if (names !== S.radios.map((r) => r.name).join()) location.reload();
  });
}

function applyState(st) {
  S.clockOffset = st.now - Date.now() / 1000;
  S.started = st.started;
  S.rc = st.rovecomm || {};
  S.health = st.health;
  Object.assign(S.latest, st.latest || {});
  if (st.gps && isNum(st.gps.lat)) updateGps(st.gps);
  if (st.base) setBase(st.base);
  if (isNum(st.antenna_heading)) { S.antenna = st.antenna_heading; updateAntenna(); }
  $('#logdir').textContent = (st.log_dir || '').split(/[\\/]/).slice(-2).join('/');
  $('#logdir').title = 'Logging to ' + (st.log_dir || '');
}

// ---------- controls ----------
function wireControls() {
  $('#set-base').onclick = () => {
    S.settingBase = !S.settingBase;
    $('#set-base').classList.toggle('armed', S.settingBase);
    $('#set-base').textContent = S.settingBase ? 'Click the map…' : 'Set base station';
  };
  $('#clear-track').onclick = () => postJSON('/api/track/clear', {});
  $('#track-metric').onchange = recolorTrack;
  $('#track-radio').onchange = recolorTrack;
  $('#mark-form').onsubmit = (e) => {
    e.preventDefault();
    const t = $('#mark-text').value.trim() || 'mark';
    postJSON('/api/mark', { text: t });
    $('#mark-text').value = '';
  };
  for (const b of document.querySelectorAll('#window-seg button')) {
    b.onclick = () => {
      document.querySelectorAll('#window-seg button').forEach((x) => x.classList.remove('on'));
      b.classList.add('on'); S.windowS = Number(b.dataset.w); renderCharts();
    };
  }
  $('#theme-btn').onclick = () => {
    document.body.classList.toggle('light');
    try { localStorage.setItem('mrdt-theme', document.body.classList.contains('light') ? 'light' : 'dark'); } catch (e) { /* ignore */ }
    applyChartTheme();
    $('#theme-btn').textContent = document.body.classList.contains('light') ? 'Dark' : 'Light';
  };
  try { if (localStorage.getItem('mrdt-theme') === 'light') { document.body.classList.add('light'); $('#theme-btn').textContent = 'Dark'; } } catch (e) { /* ignore */ }
}

async function init() {
  wireControls();
  const [st, hist, track, tiles, overlay] = await Promise.all([
    getJSON('/api/state'), getJSON('/api/history?seconds=' + MAX_HISTORY_S), getJSON('/api/track'),
    getJSON('/api/tiles'), getJSON('/api/overlay'),
  ]);
  S.radios = st.radios;
  S.links = [...new Set(st.radios.map((r) => r.link))];
  const sel = $('#track-radio');
  sel.innerHTML = S.radios.map((r) => `<option value="${esc(r.name)}">${esc(r.name)}</option>`).join('');
  const rover24 = S.radios.find((r) => r.side === 'rover');
  if (rover24) sel.value = rover24.name;
  buildLinkCards();
  buildCharts();
  initMap(tiles, overlay);
  applyState(st);
  hist.forEach(addSample);
  (st.events || []).forEach(addEvent);
  track.forEach(addTrackPoint);
  drawLegend();
  if (isNum(S.gps.lat) && $('#follow').checked) map.setView([S.gps.lat, S.gps.lon], Math.max(map.getZoom(), 17));
  connectSSE();
  tick();
  setInterval(tick, 1000);
}

init().catch((e) => { console.error(e); setPill('conn', 'bad', 'error: ' + e.message); });
