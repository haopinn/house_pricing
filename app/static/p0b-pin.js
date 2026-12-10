// Pin investigation UI: one draggable marker, a 1 km result layer kept apart from village selection, and a
// quarterly chart. Results are invalidated by a version counter whenever the pin or a field changes.
const PIN_EMPTY = { type: 'FeatureCollection', features: [] };
const toggleButton = document.querySelector('#pin-toggle');
const pinPanel = document.querySelector('#pin-panel');
const pinForm = document.querySelector('#pin-form');
const pinMarket = document.querySelector('#pin-market');
const pinType = document.querySelector('#pin-type');
const pinAge = document.querySelector('#pin-age');
const pinAgeLabel = document.querySelector('#pin-age-label');
const pinStatus = document.querySelector('#pin-status');
const pinSubmit = document.querySelector('#pin-submit');
const pinQuarters = document.querySelector('#pin-quarters');
const pinChart = document.querySelector('#pin-chart');
const pinCenter = document.querySelector('#pin-center');
const pinClear = document.querySelector('#pin-clear');

let pinMap = null;
let pinOn = false;
let pinMarker = null;
let pinLngLat = null;
let pinVersion = 0;
let pinRequest = null;
let chartResult = { quarters: [], estimate: null };

function pinText(value) {
  return Number(value).toLocaleString('zh-Hant-TW', { maximumFractionDigits: 20 });
}

function setPinStatus(message) {
  pinStatus.textContent = message;
}

function clearResults() {
  pinMap?.getSource('pin-points')?.setData(PIN_EMPTY);
  pinMap?.getSource('pin-range')?.setData(PIN_EMPTY);
  pinQuarters.replaceChildren();
  chartResult = { quarters: [], estimate: null };
  drawChart([], null);
}

// Any change to the pin or inputs cancels the in-flight request and removes the old result.
function invalidate(message) {
  pinVersion += 1;
  pinRequest?.abort();
  pinRequest = null;
  pinSubmit.disabled = false;
  clearResults();
  if (message) setPinStatus(message);
}

function placeMarker(lngLat) {
  pinLngLat = lngLat.wrap();
  if (!pinMarker) {
    const element = document.createElement('div');
    element.className = 'investigation-marker';
    element.setAttribute('role', 'img');
    element.setAttribute('aria-label', '落釘調查點');
    pinMarker = new maplibregl.Marker({ element, draggable: true }).setLngLat(pinLngLat).addTo(pinMap);
    pinMarker.on('dragstart', () => invalidate('正在移動圖釘。'));
    pinMarker.on('dragend', () => {
      pinLngLat = pinMarker.getLngLat().wrap();
      invalidate('已移動落釘位置，請重新送出查詢。');
    });
  } else {
    pinMarker.setLngLat(pinLngLat);
  }
  invalidate('已落釘，請按送出查詢。');
}

function setPinOn(on) {
  pinOn = on;
  toggleButton.setAttribute('aria-pressed', String(on));
  pinPanel.hidden = !on;
  document.body.classList.toggle('pin-on', on);
  pinMap?.getCanvas().style.setProperty('cursor', on ? 'crosshair' : '');
  if (!on) {
    invalidate('');
    pinMarker?.remove();
    pinMarker = null;
    pinLngLat = null;
    setPinStatus('');
  } else if (!pinLngLat) {
    setPinStatus('點地圖放置落釘位置，或按「用地圖中心」。');
  }
}

function syncAgeField() {
  const resale = pinMarket.value === 'resale';
  pinAgeLabel.hidden = !resale;
  pinAge.disabled = !resale;
  pinAge.required = resale;
}

function readBody() {
  const area = Number(document.querySelector('#pin-area').value);
  const roomsText = document.querySelector('#pin-rooms').value;
  const rooms = Number(roomsText);
  const age = Number(pinAge.value);
  const resale = pinMarket.value === 'resale';
  if (!(Number.isFinite(area) && area > 0)) return null;
  if (!(roomsText && Number.isInteger(rooms) && rooms >= 0)) return null;
  if (resale && !(Number.isFinite(age) && age >= 0 && pinAge.value !== '')) return null;
  return {
    longitude: pinLngLat.lng,
    latitude: pinLngLat.lat,
    market: pinMarket.value,
    building_type: pinType.value,
    area_ping: area,
    rooms,
    age_years: resale ? age : null,
  };
}

function statusText(data) {
  const market = pinMarket.value === 'presale' ? '預售屋' : '成屋';
  const cutoff = data.latest_trade_date ? `最近成交日 ${data.latest_trade_date}。` : '';
  const counts = `1 公里內已定位${market}成交 ${pinText(data.n)} 筆（${pinText(data.sites)} 處位置）`;
  switch (data.status) {
    case 'ok': {
      const e = data.estimate;
      return `${counts}。今日估價 ${pinText(e.value)} 萬元/坪（80% 單戶預測區間 ${pinText(e.lower)}–${pinText(e.upper)}）。` +
        `統計推估，非正式鑑價。${cutoff}`;
    }
    case 'model_unavailable':
      return `${counts}。此估價尚未通過回測與區間校準。${cutoff}`;
    case 'insufficient_samples':
      return `${counts}，未達 20 處位置，僅顯示歷史。${cutoff}`;
    case 'points_unavailable':
      return `此範圍沒有可定位的${market}成交資料。`;
    default:
      return '落釘調查資料尚未備妥。';
  }
}

function intervalText(row) {
  return row.lower == null ? '—' : `${pinText(row.lower)}–${pinText(row.upper)}`;
}

function renderQuarters(rows) {
  pinQuarters.replaceChildren(...rows.map((row) => {
    const tr = document.createElement('tr');
    const cells = [row.quarter, pinText(row.n), pinText(row.sites),
      row.median == null ? '—' : pinText(row.median), intervalText(row)];
    cells.forEach((text, index) => {
      const cell = document.createElement(index === 0 ? 'th' : 'td');
      if (index === 0) cell.scope = 'row';
      cell.textContent = text;
      tr.append(cell);
    });
    return tr;
  }));
}

// Canvas chart: quarter index on x, 萬元/坪 on y. Gaps break the median line and the band.
function drawChart(quarters, estimate) {
  const ctx = pinChart.getContext('2d');
  const w = pinChart.clientWidth;
  const h = pinChart.clientHeight;
  if (w === 0 || h === 0) return;
  const pixelRatio = window.devicePixelRatio || 1;
  pinChart.width = Math.round(w * pixelRatio);
  pinChart.height = Math.round(h * pixelRatio);
  ctx.scale(pixelRatio, pixelRatio);
  const pad = { l: 40, r: 29, t: 14, b: 35 };
  ctx.clearRect(0, 0, w, h);
  ctx.font = '12px sans-serif';
  const values = quarters.flatMap((q) => [q.lower, q.upper, q.median]).filter((v) => v != null);
  if (estimate) values.push(estimate.lower, estimate.upper, estimate.value);
  if (!quarters.length || !values.length) {
    ctx.fillStyle = '#19382e';
    ctx.fillText('沒有可繪製的季度資料。', pad.l, h / 2);
    return;
  }
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  if (hi === lo) { lo -= 1; hi += 1; }
  const n = quarters.length;
  const plotW = w - pad.l - pad.r;
  const plotH = h - pad.t - pad.b;
  const lastIndex = n - (estimate ? 0 : 1);
  const xAt = (i) => pad.l + (lastIndex ? (i * plotW) / lastIndex : plotW / 2);
  const yAt = (v) => pad.t + ((hi - v) * plotH) / (hi - lo);

  ctx.strokeStyle = '#8a9a92';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(pad.l, pad.t);
  ctx.lineTo(pad.l, h - pad.b);
  ctx.lineTo(w - pad.r, h - pad.b);
  ctx.stroke();
  ctx.fillStyle = '#19382e';
  ctx.textAlign = 'right';
  ctx.fillText(pinText(hi), pad.l - 6, pad.t + 10);
  ctx.fillText(pinText(lo), pad.l - 6, h - pad.b);
  ctx.textAlign = 'center';
  const step = Math.ceil(n / 4);
  quarters.forEach((q, i) => {
    if (i % step === 0 && xAt(lastIndex) - xAt(i) > 45) ctx.fillText(q.quarter, xAt(i), h - pad.b + 16);
  });
  ctx.fillText(estimate ? '今日' : quarters[n - 1].quarter, xAt(lastIndex), h - pad.b + 16);
  ctx.textAlign = 'left';
  ctx.fillText('萬元/坪', pad.l + 4, pad.t + 10);

  // 95% bands: one filled polygon per run of consecutive quarters that have an interval.
  ctx.fillStyle = 'rgba(20, 121, 103, 0.18)';
  let start = -1;
  for (let i = 0; i <= n; i += 1) {
    const ok = i < n && quarters[i].lower != null;
    if (ok && start < 0) start = i;
    if (!ok && start >= 0) {
      if (i === start + 1) {
        const upper = yAt(quarters[start].upper);
        ctx.fillRect(xAt(start) - 4, upper, 8, Math.max(1, yAt(quarters[start].lower) - upper));
      } else {
        ctx.beginPath();
        for (let j = start; j < i; j += 1) ctx.lineTo(xAt(j), yAt(quarters[j].upper));
        for (let j = i - 1; j >= start; j -= 1) ctx.lineTo(xAt(j), yAt(quarters[j].lower));
        ctx.closePath();
        ctx.fill();
      }
      start = -1;
    }
  }

  // Median path: segments break where a quarter has no qualifying data.
  ctx.strokeStyle = '#8b4326';
  ctx.fillStyle = '#8b4326';
  ctx.lineWidth = 2;
  ctx.beginPath();
  let drawing = false;
  quarters.forEach((q, i) => {
    if (q.median == null) { drawing = false; return; }
    if (drawing) ctx.lineTo(xAt(i), yAt(q.median));
    else ctx.moveTo(xAt(i), yAt(q.median));
    drawing = true;
  });
  ctx.stroke();
  quarters.forEach((q, i) => {
    if (q.median == null) return;
    ctx.beginPath();
    ctx.arc(xAt(i), yAt(q.median), 2.5, 0, 2 * Math.PI);
    ctx.fill();
  });

  if (estimate) {
    const x = xAt(lastIndex);
    ctx.strokeStyle = '#b8571f';
    ctx.fillStyle = '#b8571f';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(x, yAt(estimate.lower));
    ctx.lineTo(x, yAt(estimate.upper));
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(x, yAt(estimate.value) - 6);
    ctx.lineTo(x + 6, yAt(estimate.value));
    ctx.lineTo(x, yAt(estimate.value) + 6);
    ctx.lineTo(x - 6, yAt(estimate.value));
    ctx.closePath();
    ctx.fill();
  }
}

function renderResult(data) {
  pinMap?.getSource('pin-points')?.setData(data.points);
  pinMap?.getSource('pin-range')?.setData(data.range);
  setPinStatus(statusText(data));
  renderQuarters(data.quarters);
  chartResult = data;
  drawChart(data.quarters, data.estimate);
}

async function submitPin(event) {
  event.preventDefault();
  if (!pinLngLat) {
    invalidate('請先落釘：點地圖放置標記，或按「用地圖中心」。');
    return;
  }
  const body = readBody();
  if (!body) {
    invalidate('請確認面積、房數與屋齡是有效數字（面積大於 0，房數與屋齡不可為負）。');
    return;
  }
  invalidate('正在查詢…');
  const token = pinVersion;
  const controller = new AbortController();
  pinRequest = controller;
  pinSubmit.disabled = true;
  try {
    const response = await fetch('/api/pin-investigation', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      cache: 'no-store',
      signal: controller.signal,
    });
    const data = await response.json().catch(() => ({}));
    if (token !== pinVersion) return;
    if (!response.ok) {
      setPinStatus(typeof data.detail === 'string' ? data.detail : '輸入欄位不符合規定，無法查詢。');
      return;
    }
    renderResult(data);
  } catch (error) {
    if (error.name !== 'AbortError' && token === pinVersion) setPinStatus('無法連線到查詢服務。');
  } finally {
    if (pinRequest === controller) {
      pinRequest = null;
      pinSubmit.disabled = false;
    }
  }
}

window.pinInvestigation = {
  isActive: () => pinOn,
  pin: () => pinLngLat,
  attach(map) {
    pinMap = map;
    map.addSource('pin-points', { type: 'geojson', data: PIN_EMPTY });
    map.addSource('pin-range', { type: 'geojson', data: PIN_EMPTY });
    map.addLayer({ id: 'pin-range-line', source: 'pin-range', type: 'line', paint: {
      'line-color': '#1f5f9e', 'line-width': 2, 'line-dasharray': [3, 2],
    } });
    map.addLayer({ id: 'pin-points', source: 'pin-points', type: 'circle', paint: {
      'circle-radius': ['interpolate', ['linear'], ['get', 'n'], 1, 5, 10, 12],
      'circle-color': '#1f5f9e',
      'circle-opacity': 0.55,
      'circle-stroke-color': '#fff',
      'circle-stroke-width': 0.8,
    } });
    map.on('click', (event) => {
      if (pinOn) placeMarker(event.lngLat);
    });
    toggleButton.disabled = false;
  },
};

toggleButton.addEventListener('click', () => setPinOn(!pinOn));
pinCenter.addEventListener('click', () => {
  if (pinMap) placeMarker(pinMap.getCenter());
});
pinClear.addEventListener('click', () => {
  if (pinMarker) pinMarker.remove();
  pinMarker = null;
  pinLngLat = null;
  invalidate('已清除落釘，請重新落釘。');
});
pinMarket.addEventListener('change', () => {
  syncAgeField();
  invalidate('欄位已變更，請重新送出查詢。');
});
pinForm.addEventListener('input', () => {
  if (pinLngLat) invalidate('欄位已變更，請重新送出查詢。');
});
pinForm.addEventListener('submit', submitPin);
syncAgeField();
new ResizeObserver(() => drawChart(chartResult.quarters, chartResult.estimate)).observe(pinChart);
