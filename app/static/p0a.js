const mapNode = document.querySelector('#map');
const mapStatus = document.querySelector('#map-status');
const layerControls = document.querySelector('#map-layers');
const insights = document.querySelector('#insights');
const coverageNode = document.querySelector('#coverage');
const quartersBody = document.querySelector('#quarters');
const answer = document.querySelector('#answer');
const buttons = Array.from(document.querySelectorAll('button[data-question]'));
const compact = window.matchMedia('(max-width: 48rem)').matches;
const TAIPEI_CENTER = [121.5235, 25.0633];
insights.open = !compact;

let revision = document.body.dataset.revision;
let latestPoints = JSON.parse(document.querySelector('#points').textContent);
let map = null;
let busy = false;
let askVersion = 0;

function mapUnavailable(message) {
  mapStatus.textContent = message + ' 摘要與問答仍可使用。';
  mapNode.hidden = true;
  layerControls.hidden = true;
}

function setPoints(points) {
  latestPoints = points;
  map?.getSource('transactions')?.setData(points);
}

// One result updates the map source and the panel together, before its answer is shown.
function applyUpdate(update) {
  setPoints(update.points);
  mapStatus.textContent = `${update.points.features.length} 筆已定位成交`;
  coverageNode.textContent = update.panel.coverage;
  quartersBody.replaceChildren(...update.panel.quarters.map((row) => {
    const tr = document.createElement('tr');
    const quarter = document.createElement('th');
    quarter.scope = 'row';
    quarter.textContent = `Q${row.quarter}`;
    const n = document.createElement('td');
    n.textContent = String(row.n);
    const median = document.createElement('td');
    median.textContent = row.median;
    tr.append(quarter, n, median);
    return tr;
  }));
}

function buildMap() {
  try {
    const hasPoints = latestPoints.features.length > 0;
    const bounds = hasPoints ? new maplibregl.LngLatBounds() : null;
    if (bounds) for (const point of latestPoints.features) bounds.extend(point.geometry.coordinates);
    const options = {
      container: mapNode,
      attributionControl: { compact: false },
      fadeDuration: 0,
      style: {
        version: 8,
        sources: {
          basemap: {
            type: 'raster',
            tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
            tileSize: 256,
            maxzoom: 19,
            attribution: '© <a href="https://www.openstreetmap.org/copyright" rel="noreferrer">OpenStreetMap</a> contributors',
          },
          transactions: { type: 'geojson', data: latestPoints, cluster: true, clusterRadius: 44, clusterMaxZoom: 17 },
        },
        layers: [
          { id: 'canvas', type: 'background', paint: { 'background-color': '#e7efe9' } },
          { id: 'basemap', source: 'basemap', type: 'raster' },
          { id: 'transactions', source: 'transactions', type: 'circle', filter: ['!', ['has', 'point_count']], paint: {
            'circle-radius': 4,
            'circle-color': '#8b4326',
            'circle-opacity': 0.9,
            'circle-stroke-color': '#fff',
            'circle-stroke-width': 0.65,
          } },
          { id: 'clusters', source: 'transactions', type: 'circle', filter: ['has', 'point_count'], paint: {
            'circle-color': ['step', ['get', 'point_count'], '#147967', 12, '#145c58', 35, '#173d4a'],
            'circle-radius': ['step', ['get', 'point_count'], 14, 12, 19, 35, 25, 100, 30],
            'circle-stroke-color': '#fff',
            'circle-stroke-width': 2,
          } },
          { id: 'cluster-count', source: 'transactions', type: 'symbol', filter: ['has', 'point_count'], layout: {
            'text-field': ['to-string', ['get', 'point_count']],
            'text-font': ['Arial Bold'],
            'text-size': 13,
            'text-allow-overlap': true,
            'text-ignore-placement': true,
          }, paint: { 'text-color': '#fff' } },
        ],
      },
    };
    if (bounds) {
      options.bounds = bounds;
      options.fitBoundsOptions = {
        padding: compact
          ? { top: 178, right: 32, bottom: 72, left: 32 }
          : { top: 64, right: insights.offsetWidth + 24, bottom: 40, left: 282 },
        maxZoom: 15,
      };
    } else {
      options.center = TAIPEI_CENTER;
      options.zoom = 12;
    }
    map = new maplibregl.Map(options);
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), compact ? 'top-right' : 'bottom-left');
    map.once('load', () => {
      if (mapNode.hidden) return;
      const points = layerControls.querySelector('[value="transactions"]');
      const density = layerControls.querySelector('[value="density"]');
      const source = map.getSource('transactions');
      source.setData(latestPoints);
      const showPoints = () => map.setLayoutProperty('transactions', 'visibility', points.checked ? 'visible' : 'none');
      const groupPoints = () => source.setClusterOptions({ cluster: density.checked });
      showPoints();
      if (!density.checked) groupPoints();
      points.addEventListener('change', showPoints);
      density.addEventListener('change', groupPoints);
      map.on('click', 'clusters', async (event) => {
        const cluster = event.features?.[0];
        if (!cluster) return;
        try {
          const zoom = await source.getClusterExpansionZoom(cluster.properties.cluster_id);
          if (density.checked) map.easeTo({ center: cluster.geometry.coordinates, zoom });
        } catch {
          // A zoom or layer change can discard a cluster during lookup.
        }
      });
      map.on('mouseenter', 'clusters', () => { map.getCanvas().style.cursor = 'pointer'; });
      map.on('mouseleave', 'clusters', () => { map.getCanvas().style.cursor = ''; });
      layerControls.hidden = false;
      mapNode.dataset.ready = 'true';
    });
    map.on('error', (event) => {
      if (event.sourceId === 'basemap') {
        mapStatus.textContent = 'OpenStreetMap 底圖無法載入。';
      } else {
        mapUnavailable('無法載入地圖。');
      }
    });
  } catch {
    mapUnavailable('此瀏覽器無法顯示地圖。');
  }
}

for (const button of buttons) {
  button.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    const version = ++askVersion;
    for (const preset of buttons) preset.setAttribute('aria-disabled', 'true');
    answer.textContent = '正在查詢…';
    try {
      const response = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question_id: button.dataset.question, revision }),
      });
      const result = await response.json();
      if (version !== askVersion) return;
      if (!response.ok) {
        answer.textContent = typeof result.detail === 'string' ? result.detail : '無法取得答案。';
        return;
      }
      if (result.revision !== revision && result.update) applyUpdate(result.update);
      revision = result.revision;
      answer.textContent = result.answer;
    } catch {
      if (version === askVersion) answer.textContent = '無法連線到問答服務。';
    } finally {
      if (version === askVersion) {
        busy = false;
        for (const preset of buttons) preset.removeAttribute('aria-disabled');
      }
    }
  });
}

buildMap();
