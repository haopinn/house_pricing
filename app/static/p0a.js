const features = JSON.parse(document.querySelector('#points').textContent);
const mapNode = document.querySelector('#map');
const mapStatus = document.querySelector('#map-status');
const layerControls = document.querySelector('#map-layers');
const insights = document.querySelector('#insights');
const compact = window.matchMedia('(max-width: 48rem)').matches;
insights.open = !compact;

function mapUnavailable(message) {
  mapStatus.textContent = message + ' 季度表和報表仍可使用。';
  mapNode.hidden = true;
  layerControls.hidden = true;
}

if (!features.features.length) {
  mapUnavailable('沒有已匹配的門牌點。');
} else {
  try {
    const bounds = new maplibregl.LngLatBounds();
    for (const point of features.features) bounds.extend(point.geometry.coordinates);
    const map = new maplibregl.Map({
      container: mapNode,
      attributionControl: { compact: false },
      bounds,
      fitBoundsOptions: {
        padding: compact
          ? { top: 178, right: 32, bottom: 72, left: 32 }
          : { top: 64, right: insights.offsetWidth + 24, bottom: 40, left: 282 },
        maxZoom: 15,
      },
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
          transactions: { type: 'geojson', data: features, cluster: true, clusterRadius: 44, clusterMaxZoom: 17 },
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
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), compact ? 'top-right' : 'bottom-left');
    map.once('load', () => {
      if (mapNode.hidden) return;
      const points = layerControls.querySelector('[value="transactions"]');
      const density = layerControls.querySelector('[value="density"]');
      const source = map.getSource('transactions');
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

const buttons = Array.from(document.querySelectorAll('button[data-question]'));
const answer = document.querySelector('#answer');
let busy = false;
for (const button of buttons) {
  button.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    for (const preset of buttons) preset.setAttribute('aria-disabled', 'true');
    answer.textContent = '正在查詢…';
    try {
      const response = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question_id: button.dataset.question }),
      });
      const result = await response.json();
      answer.textContent = response.ok ? result.answer :
        (typeof result.detail === 'string' ? result.detail : '無法取得答案。');
    } catch {
      answer.textContent = '無法連線到問答服務。';
    } finally {
      busy = false;
      for (const preset of buttons) preset.removeAttribute('aria-disabled');
    }
  });
}
