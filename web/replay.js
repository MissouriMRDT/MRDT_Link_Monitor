'use strict';
/* MRDT Link Replay. Everything comes from one /api/session response: series with one value per poll,
   plus the report replay.py computed. `cur` is the playback position as a slot number. */

const $ = (s, el = document) => el.querySelector(s);
const STATES = {
  good: { name: 'Good', color: '#22c55e', cls: 'good' },
  degraded: { name: 'Degraded', color: '#eab308', cls: 'warn' },
  lost: { name: 'Lost', color: '#ef4444', cls: 'bad' },
};
const NO_DATA = '#6b7280';
const SMOOTH_S = 10; // loss and airtime jump around every second; the charts average over this
const TRAFFIC_S = 3; // RouterOS sometimes repeats its counters for one poll, which reads as 0 and then double

let D, cur = 0, playing = false, windowS = 0, lastFrame = 0, shown = -1;
let map, rover, trackPts = [];
const charts = [];

// ---------- formatting ----------
const isNum = (v) => typeof v === 'number' && isFinite(v);
const fmt = (v, d = 0, unit = '') => (isNum(v) ? v.toFixed(d) + unit : '–');
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
function fmtDur(s) {
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return h ? `${h}h ${String(m).padStart(2, '0')}m` : m ? `${m}m ${String(x).padStart(2, '0')}s` : `${x}s`;
}
// Times are shown in the time zone the session was recorded in, whatever this computer uses.
const isoAt = (t) => new Date((t + D.utc_offset_s) * 1000).toISOString();
const clockAt = (t) => isoAt(t).slice(11, 19);
const timeOf = (i) => D.t0 + i * D.step;
const slotOf = (t) => Math.max(0, Math.min(D.n - 1, Math.round((t - D.t0) / D.step)));
const bandColor = (b) => getComputedStyle(document.body).getPropertyValue('--b' + (D.band_names.indexOf(b) % 3)).trim();
const sw = (color) => `<i class="sw" style="background:${color}"></i>`;
function rssiColor(v) { // same scale as the live dashboard
  if (!isNum(v)) return NO_DATA;
  return `hsl(${Math.round(Math.max(0, Math.min(1, (v + 90) / 40)) * 125)}, 85%, 48%)`;
}
function smooth(a, seconds = SMOOTH_S) {
  const k = Math.max(1, Math.round(seconds / D.step)), out = new Array(a.length);
  let sum = 0, n = 0;
  for (let i = 0; i < a.length; i++) {
    if (isNum(a[i])) { sum += a[i]; n++; }
    if (i >= k && isNum(a[i - k])) { sum -= a[i - k]; n--; }
    out[i] = n ? Math.max(0, sum / n) : null;
  }
  return out;
}

// ---------- totals ----------
function buildTiles() {
  const r = D.report, names = D.band_names;
  const worst = r.outages.reduce((a, o) => (!a || o.seconds > a.seconds ? o : a), null);
  const tiles = [
    ['Good link', fmt(r.state_pct.good, 0, '%'), `${fmtDur(r.state_s.good)} of ${fmtDur(r.scored_s)}`],
    ['Link lost', fmtDur(r.state_s.lost), worst ? `${r.outages.length} outages, longest ${fmtDur(worst.seconds)}` : 'no outages of 3s or more'],
    ...names.map((b) => [`${sw(bandColor(b))}${esc(b)} share of data`, fmt(r.usage[b].share_pct, 1, '%'),
      `linked ${fmt(r.usage[b].linked_pct, 0, '%')}, carrying ${fmt(r.usage[b].carrying_pct, 0, '%')} of the time`]),
    ['Rover telemetry received', fmt(r.telemetry_pct, 0, '%'), isNum(D.telemetry_rate) ? `of GPS packets, normally ${fmt(D.telemetry_rate)} per second` : 'no GPS packets logged'],
  ];
  $('#tiles').innerHTML = tiles.map(([k, v, d]) => `<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`).join('');
}

function buildReport() {
  const r = D.report, names = D.band_names;
  const tag = { good: 'Good', warn: 'Watch', bad: 'Problem', info: 'Note' };
  $('#findings').innerHTML = r.findings.map((f) => `<li><span class="tag ${f.level}">${tag[f.level]}</span><span>${esc(f.text)}</span>${
    isNum(f.i) ? `<button class="ghost" data-i="${f.i}">${clockAt(timeOf(f.i))}</button>` : '<span></span>'}</li>`).join('');

  const rows = [
    ['Share of data', (u) => fmt(u.share_pct, 1, '%')], ['Time linked', (u) => fmt(u.linked_pct, 0, '%')],
    ['Time carrying traffic', (u) => fmt(u.carrying_pct, 0, '%')],
    ['Rover to base', (u) => fmt(u.mb_to_base, 1, ' MB')], ['Base to rover', (u) => fmt(u.mb_to_rover, 1, ' MB')],
    ['Average when carrying', (u) => fmt(u.avg_mbps, 2, ' Mbps')], ['Peak (3s average)', (u) => fmt(u.peak_mbps, 1, ' Mbps')],
    ['Airtime, average', (u) => fmt(u.air_avg_pct, 1, '%')], ['Airtime, 95th percentile', (u) => fmt(u.air_p95_pct, 1, '%')],
    ['PHY rate when carrying, median', (u) => fmt(u.rate_median, 0, ' Mbps')],
    ['Signal at base, median', (u) => fmt(u.rssi_median, 0, ' dBm')], ['Signal at base, weakest', (u) => fmt(u.rssi_min, 0, ' dBm')],
  ];
  $('#usage').innerHTML = `<thead><tr><th></th>${names.map((b) => `<th>${sw(bandColor(b))}${esc(b)}</th>`).join('')}</tr></thead><tbody>${
    rows.map(([k, f]) => `<tr><td>${k}</td>${names.map((b) => `<td>${f(r.usage[b])}</td>`).join('')}</tr>`).join('')}</tbody>`;

  $('#by-rssi').innerHTML = names.map((b) => `<div class="rssi-group"><h3>${sw(bandColor(b))}${esc(b)}</h3>${
    r.by_rssi[b].map((x) => `<div class="rssi-bar" title="${fmt(x.loss_pct, 1)}% loss over ${fmtDur(x.seconds)}, median PHY rate ${fmt(x.rate_mbps)} Mbps">
      <span>${x.from} to ${x.to} dBm</span><span class="track"><i style="width:${x.loss_pct}%;background:${bandColor(b)}"></i></span>
      <span>${fmt(x.loss_pct, 0, '%')} <span class="t">in ${fmtDur(x.seconds)}</span></span></div>`).join('') || '<p class="hint">Hardly carried any traffic.</p>'}</div>`).join('');

  $('#outage-note').textContent = `Every ping lost for 3s or more. Distance is ${D.base_known ? 'from the base station' : 'from the start of the GPS log'}, at the last known position.`;
  $('#outages').innerHTML = `<thead><tr><th>Start</th><th>Length</th>${names.map((b) => `<th>${esc(b)} dBm</th>`).join('')}<th>Distance</th></tr></thead><tbody>${
    r.outages.map((o) => `<tr data-i="${o.i}"><td>${clockAt(timeOf(o.i))}</td><td>${fmtDur(o.seconds)}</td>${
      names.map((b) => `<td>${fmt(o.rssi[b])}</td>`).join('')}<td>${fmt(o.dist_m, 0, ' m')}</td></tr>`).join('')}</tbody>`;

  $('#events').innerHTML = D.events.map((e) => `<li class="${esc(e.level)}" data-i="${slotOf(e.t)}"><time>${clockAt(e.t)}</time>${esc(e.text)}</li>`).join('');
  for (const id of ['#findings', '#outages', '#events']) {
    $(id).addEventListener('click', (e) => { const el = e.target.closest('[data-i]'); if (el) seek(+el.dataset.i); });
  }
}

// ---------- values at the playback position ----------
function lastKnown(a, i, back = Infinity) {
  for (let k = i; k >= 0 && i - k <= back; k--) if (a[k] !== null) return [a[k], i - k];
  return [null, 0];
}
function updateNow(i) {
  const st = STATES[D.state[i]], names = D.band_names, g = D.gps;
  const meter = (v, color) => (isNum(v) ? `${v.toFixed(1)}%<span class="meter"><i style="width:${Math.min(100, v)}%;background:${color}"></i></span>` : '–');
  const rows = [
    ['In use', (b, x) => (D.active[i] === b ? '<b>carrying</b>' : x.reg[i] ? 'idle' : '–')],
    ['Link', (b, x) => (x.reg[i] === null ? '–' : x.reg[i] ? 'up' : '<span class="v-bad">down</span>')],
    ['Signal at base', (b, x) => fmt(x.rssi[i], 0, ' dBm')],
    ['Signal at rover', (b, x) => fmt(x.rssi_rover[i], 0, ' dBm')],
    ['Rover to base', (b, x) => fmt(x.to_base[i], 2, ' Mbps')],
    ['Base to rover', (b, x) => fmt(x.to_rover[i], 2, ' Mbps')],
    ['PHY rate to base', (b, x) => fmt(x.rate_to_base[i], 0, ' Mbps')],
    ['Airtime (minimum)', (b, x) => meter(x.air[i], bandColor(b))],
    ['Receive errors', (b, x) => fmt(x.rx_err[i])],
  ];
  const [dist, age] = lastKnown(g.dist, i);
  const volt = lastKnown(D.rover.volt, i, 60)[0], temp = lastKnown(D.rover.temp, i, 60)[0];
  const device = [
    ['Ping loss between radios', fmt(D.loss[i], 0, '%')], ['Ping time', fmt(D.ping[i], 1, ' ms')],
    ['Rover telemetry received', isNum(D.telemetry[i]) ? fmt(D.telemetry[i] * 100, 0, '%') : '–'],
    [D.base_known ? 'Distance to base' : 'Distance from start', fmt(dist, 0, ' m') + (age * D.step > 3 ? ` (${fmtDur(age * D.step)} old)` : '')],
    ['Rover radio supply / temp', `${fmt(volt, 1, ' V')} / ${fmt(temp, 0, ' °C')}`],
  ];
  $('#now').innerHTML = `<div class="state"><h3>${clockAt(timeOf(i))}</h3><span class="badge ${st ? st.cls : ''}">${st ? st.name : 'No data'}</span>${
    i < D.start ? '<span class="hint" style="margin:0">Setup, not scored</span>' : ''}</div>
    <table class="data"><thead><tr><th></th>${names.map((b) => `<th>${sw(bandColor(b))}${esc(b)}</th>`).join('')}</tr></thead><tbody>${
      rows.map(([k, f]) => `<tr><td>${k}</td>${names.map((b) => `<td>${f(b, D.bands[b])}</td>`).join('')}</tr>`).join('')}</tbody></table>
    <table class="data" style="margin-top:10px"><tbody>${device.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join('')}</tbody></table>`;
}

// ---------- charts ----------
function themeColors() {
  const cs = getComputedStyle(document.body);
  return { grid: cs.getPropertyValue('--line').trim(), text: cs.getPropertyValue('--muted').trim(), ink: cs.getPropertyValue('--text').trim() };
}
function buildCharts() {
  const names = D.band_names, per = (f) => names.map((b) => ({ label: b, band: b, values: f(D.bands[b]) }));
  const both = (x) => x.to_base.map((v, i) => (v === null && x.to_rover[i] === null ? null : (v || 0) + (x.to_rover[i] || 0)));
  const defs = [
    { name: 'Signal at base', unit: 'dBm', d: 0, series: per((x) => x.rssi), y: { suggestedMin: -95, suggestedMax: -20 } },
    { name: 'Traffic', unit: `Mbps, ${TRAFFIC_S}s average`, d: 2, series: per((x) => smooth(both(x), TRAFFIC_S)), y: { min: 0 } },
    { name: 'Airtime', unit: `%, minimum, ${SMOOTH_S}s average`, d: 1, series: per((x) => smooth(x.air)), y: { min: 0, suggestedMax: 20 } },
    { name: 'PHY rate to base', unit: 'Mbps', d: 0, series: per((x) => x.rate_to_base), y: { min: 0 } },
    { name: 'Ping loss', unit: `%, ${SMOOTH_S}s average`, d: 0, series: [{ label: 'Ping loss', values: smooth(D.loss) }], y: { min: 0, max: 100 } },
  ];
  const c = themeColors();
  for (const def of defs) {
    const row = document.createElement('div');
    row.className = 'chart-row';
    row.innerHTML = `<div class="name">${def.name}<small>${def.unit}</small></div><div class="plot"><canvas></canvas><div class="cursor"></div></div>`;
    $('#charts').appendChild(row);
    const last = def === defs[defs.length - 1];
    const color = (s) => (s.band ? bandColor(s.band) : themeColors().ink);
    const chart = new Chart($('canvas', row), {
      type: 'line',
      data: { datasets: def.series.map((s) => ({ label: s.label, data: s.values.map((y, i) => ({ x: i, y })), borderColor: color(s), backgroundColor: color(s) })) },
      options: {
        animation: false, responsive: true, maintainAspectRatio: false, parsing: false, normalized: true,
        interaction: { mode: 'index', axis: 'x', intersect: false },
        elements: { point: { radius: 0, hitRadius: 0, hoverRadius: 4 }, line: { borderWidth: 1.6, tension: 0 } },
        plugins: { legend: { display: false }, tooltip: { callbacks: {
          title: (it) => (it.length ? clockAt(timeOf(it[0].parsed.x)) : ''),
          label: (it) => ` ${it.dataset.label}: ${fmt(it.parsed.y, def.d)} ${def.unit.split(',')[0]}` } } },
        scales: {
          x: { type: 'linear', min: 0, max: D.n - 1, afterFit: (ax) => { ax.paddingLeft = 0; ax.paddingRight = 20; }, // same plot width in every chart
            grid: { color: c.grid },
            ticks: { display: last, color: c.text, maxTicksLimit: 10, maxRotation: 0, callback: (v) => clockAt(timeOf(v)).slice(0, windowS === 180 ? 8 : 5) } },
          y: { ...def.y, afterFit: (ax) => { ax.width = 46; }, grid: { color: c.grid }, ticks: { color: c.text, maxTicksLimit: 4 } },
        },
        onClick: (e) => seek(chart.scales.x.getValueForPixel(e.x)),
      },
    });
    chart.seriesColor = () => chart.data.datasets.forEach((ds, k) => { ds.borderColor = ds.backgroundColor = color(def.series[k]); });
    charts.push({ chart, line: $('.cursor', row) });
  }
  $('#chart-legend').innerHTML = names.map((b) => `<span>${sw(bandColor(b))}${esc(b)}</span>`).join('');
}
function chartWindow(i) {
  if (!windowS) return [0, D.n - 1];
  const w = windowS / D.step, a = Math.max(0, Math.min(D.n - 1 - w, i - w / 2));
  return [a, Math.min(D.n - 1, a + w)];
}
function updateCharts(i) {
  const [min, max] = chartWindow(i);
  for (const { chart, line } of charts) {
    const x = chart.options.scales.x;
    if (x.min !== min || x.max !== max) { x.min = min; x.max = max; chart.update('none'); }
    const area = chart.chartArea;
    line.style.left = chart.scales.x.getPixelForValue(i) + 'px';
    line.style.height = (area.bottom - area.top) + 'px';
  }
}

// ---------- strips ----------
function drawStrip(id, colorOf) {
  const c = $(id), w = c.width = Math.max(1, Math.round(c.clientWidth * devicePixelRatio)), h = c.height = Math.round(12 * devicePixelRatio);
  const ctx = c.getContext('2d');
  for (let x = 0; x < w; x++) { // one column covers several slots: show the most common color
    const a = Math.floor(x / w * D.n), b = Math.max(a + 1, Math.floor((x + 1) / w * D.n)), seen = {};
    let best = null;
    for (let i = a; i < b; i++) { const k = colorOf(i); if (k) { seen[k] = (seen[k] || 0) + 1; if (!best || seen[k] > seen[best]) best = k; } }
    if (best) { ctx.fillStyle = best; ctx.fillRect(x, 0, 1, h); }
  }
}
function drawStrips() {
  const colors = Object.fromEntries(D.band_names.map((b) => [b, bandColor(b)]));
  drawStrip('#strip-state', (i) => STATES[D.state[i]]?.color);
  drawStrip('#strip-band', (i) => colors[D.active[i]]);
  $('#strip-legend').innerHTML = [...Object.values(STATES).map((s) => [s.color, s.name]), ...D.band_names.map((b) => [colors[b], b])]
    .map(([c, n]) => `<span>${sw(c)}${esc(n)}</span>`).join('');
}

// ---------- map ----------
const ROVER_SVG = `<svg width="34" height="34" viewBox="-17 -17 34 34"><g class="rot">
  <circle r="15" fill="rgba(255,122,26,.25)" stroke="#ff7a1a" stroke-width="1.5"/>
  <path d="M0,-12 L8,9 L0,4 L-8,9 Z" fill="#ff7a1a" stroke="#fff" stroke-width="1.5" stroke-linejoin="round"/></g></svg>`;

function trackModes() {
  return {
    state: { name: 'Link quality', color: (i) => STATES[D.state[i]]?.color || NO_DATA, keys: Object.values(STATES).map((s) => [s.color, s.name]) },
    active: { name: 'Band in use', color: (i) => (D.active[i] ? bandColor(D.active[i]) : NO_DATA), keys: [...D.band_names.map((b) => [bandColor(b), b]), [NO_DATA, 'No traffic']] },
    ...Object.fromEntries(D.band_names.map((b) => ['rssi:' + b, { name: `${b} signal at base`, color: (i) => rssiColor(D.bands[b].rssi[i]) }])),
  };
}
async function buildMap() {
  const [tiles, overlay] = await Promise.all(['/api/tiles', '/api/overlay'].map((u) => fetch(u).then((r) => r.json()).catch(() => null)));
  map = L.map('map', { preferCanvas: true, maxZoom: 21 }).setView([37.951988, -91.784514], 16);
  const bases = {}, overlays = {};
  for (const t of tiles || []) {
    const layer = L.tileLayer(t.url, { maxNativeZoom: t.maxzoom, minNativeZoom: t.minzoom, maxZoom: 21, attribution: t.attribution || '' });
    if (t.overlay) { overlays[t.name || t.id] = layer; layer.addTo(map); } else { if (!Object.keys(bases).length) layer.addTo(map); bases[t.name || t.id] = layer; }
  }
  if (overlay?.features?.length) {
    L.geoJSON(overlay, { style: (f) => ({ color: f.properties?.color || '#ff7a1a', weight: 2, fillOpacity: 0.06 }) }).addTo(map);
  }
  L.control.layers(bases, overlays, { collapsed: true }).addTo(map);
  L.control.scale().addTo(map);

  const g = D.gps;
  let prev = null;
  for (let i = 0; i < D.n; i++) {
    if (g.lat[i] === null) continue;
    const ll = L.latLng(g.lat[i], g.lon[i]);
    if (prev && map.distance(prev.ll, ll) < 0.5 && D.state[i] === prev.state && D.active[i] === prev.active) continue;
    prev = { ll, state: D.state[i], active: D.active[i] };
    const m = L.circleMarker(ll, { radius: 4.5, stroke: false, fillOpacity: 0.9 }).addTo(map);
    m.on('click', () => seek(i));
    trackPts.push({ i, m });
  }
  if (!trackPts.length) {
    $('#map-msg').textContent = 'This session has no GPS positions.';
    $('#map-msg').classList.remove('hidden');
  } else map.fitBounds(L.latLngBounds(trackPts.map((p) => p.m.getLatLng())).pad(0.1), { maxZoom: 19 });
  if (D.base) {
    L.circleMarker([D.base.lat, D.base.lon], { radius: 8, color: '#fff', weight: 2, fillColor: '#0ea5e9', fillOpacity: 1 }).addTo(map)
      .bindTooltip(D.base_known ? 'Base station' : 'Start of GPS log (base station not set)');
  }
  const modes = trackModes();
  $('#track-metric').innerHTML = Object.entries(modes).map(([k, m]) => `<option value="${esc(k)}">${esc(m.name)}</option>`).join('');
  $('#track-metric').addEventListener('change', colorTrack);
  map.on('dragstart', () => { $('#follow').checked = false; });
  colorTrack();
}
function colorTrack() {
  const mode = trackModes()[$('#track-metric').value];
  for (const p of trackPts) p.m.setStyle({ fillColor: mode.color(p.i) });
  $('#legend').innerHTML = `<div>${esc(mode.name)}</div>` + (mode.keys ? mode.keys.map(([c, n]) => `<div>${sw(c)}${esc(n)}</div>`).join('')
    : `<div class="bar" style="background:linear-gradient(90deg,${[-90, -82, -74, -66, -58, -50].map(rssiColor).join(',')})"></div><div class="ends"><span>-90</span><span>-50 dBm</span></div>`);
}
function updateRover(i) {
  const [lat, age] = lastKnown(D.gps.lat, i);
  if (lat === null) { rover?.remove(); rover = null; return; }
  const ll = [lat, D.gps.lon[i - age]];
  if (!rover) rover = L.marker(ll, { interactive: false, zIndexOffset: 1000, icon: L.divIcon({ className: 'rover-icon', html: ROVER_SVG, iconSize: [34, 34], iconAnchor: [17, 17] }) }).addTo(map);
  rover.setLatLng(ll);
  rover.setOpacity(age * D.step > 3 ? 0.45 : 1); // faded = last known position
  rover.getElement()?.querySelector('.rot')?.setAttribute('transform', `rotate(${lastKnown(D.gps.heading, i, 30)[0] || 0})`);
  if ($('#follow').checked) map.panTo(ll, { animate: false });
}

// ---------- playback ----------
function render() {
  const i = Math.round(cur);
  if (i === shown) return;
  shown = i;
  $('#seek').value = i;
  $('#clock').textContent = clockAt(timeOf(i));
  updateNow(i); updateCharts(i); updateRover(i);
}
function seek(i) { if (isNum(i)) { cur = Math.max(0, Math.min(D.n - 1, Math.round(i))); render(); } }
function setPlaying(on) {
  playing = on;
  if (on && cur >= D.n - 1) cur = D.start;
  $('#play').textContent = on ? '❚❚' : '▶';
  $('#play').setAttribute('aria-label', on ? 'Pause' : 'Play');
  lastFrame = performance.now();
  if (on) requestAnimationFrame(frame);
}
function frame(now) {
  if (!playing) return;
  cur = Math.min(D.n - 1, cur + (now - lastFrame) / 1000 * +$('#speed').value / D.step);
  lastFrame = now;
  render();
  if (cur >= D.n - 1) setPlaying(false); else requestAnimationFrame(frame);
}

function applyTheme(light) {
  document.body.classList.toggle('light', light);
  $('#theme-btn').textContent = light ? 'Dark' : 'Light';
  const c = themeColors();
  for (const { chart } of charts) {
    for (const ax of Object.values(chart.options.scales)) { ax.grid.color = c.grid; ax.ticks.color = c.text; }
    chart.seriesColor();
    chart.update('none');
  }
}

async function main() {
  D = await fetch('/api/session').then((r) => r.json());
  document.title = `${D.name} · MRDT Link Replay`;
  $('#p-name').textContent = D.name;
  $('#p-date').textContent = isoAt(D.t0).slice(0, 10);
  $('#p-scored').textContent = `${clockAt(timeOf(D.start))} to ${clockAt(timeOf(D.n - 1))}`;
  $('#seek').max = D.n - 1;
  buildTiles(); buildReport(); buildCharts(); drawStrips();
  await buildMap();
  seek(D.start);

  $('#play').addEventListener('click', () => setPlaying(!playing));
  $('#seek').addEventListener('input', (e) => seek(+e.target.value));
  for (const c of document.querySelectorAll('.strip-row canvas')) c.addEventListener('click', (e) => seek(e.offsetX / c.clientWidth * (D.n - 1)));
  $('#window').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b) return;
    windowS = +b.dataset.w;
    for (const x of $('#window').children) x.classList.toggle('on', x === b);
    updateCharts(shown);
  });
  $('#theme-btn').addEventListener('click', () => applyTheme(!document.body.classList.contains('light')));
  addEventListener('resize', () => { drawStrips(); requestAnimationFrame(() => updateCharts(shown)); });
  addEventListener('keydown', (e) => {
    if (e.target.matches('input, select, button')) return;
    if (e.key === ' ') { e.preventDefault(); setPlaying(!playing); }
    if (e.key === 'ArrowLeft') seek(cur - 5 / D.step);
    if (e.key === 'ArrowRight') seek(cur + 5 / D.step);
  });
}
main().catch((e) => { $('#p-name').textContent = 'failed to load'; console.error(e); });
