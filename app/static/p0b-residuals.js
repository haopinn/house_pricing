(() => {
  const layer = 'backtest-residuals';
  const toggle = document.querySelector(`#map-layers [value="${layer}"]`);
  const options = document.querySelector('#residual-options');
  const model = document.querySelector('#residual-model');
  const status = document.querySelector('#residual-status');
  const names = { extra_trees: 'Extra Trees', kriging: 'Ridge＋Kriging' };
  const countText = new Intl.NumberFormat('zh-Hant-TW');
  let collection = null;
  const isActive = () => toggle.checked && collection !== null;

  function details(properties) {
    const content = document.createElement('section');
    content.className = 'residual-popup';
    const title = document.createElement('h2');
    title.textContent = properties.county + properties.town;
    const summary = document.createElement('p');
    summary.textContent = `2023 回測・${countText.format(properties.n)} 筆・萬元／坪`;
    const table = document.createElement('table');
    const header = table.createTHead().insertRow();
    for (const label of ['模型', 'MAE', '殘差中位數']) {
      const cell = document.createElement('th');
      cell.scope = 'col';
      cell.textContent = label;
      header.append(cell);
    }
    const body = table.createTBody();
    for (const [key, name] of Object.entries(names)) {
      const row = body.insertRow();
      const median = properties[`${key}_median`];
      row.insertCell().textContent = name;
      row.insertCell().textContent = properties[`${key}_mae`].toFixed(2);
      row.insertCell().textContent = `${median > 0 ? '+' : ''}${median.toFixed(2)}`;
    }
    const note = document.createElement('p');
    note.textContent = '正殘差表示低估';
    content.append(title, summary, table, note);
    return content;
  }

  function attach(map, onVisibilityChange) {
    let loading = false;
    const popup = new maplibregl.Popup({ maxWidth: '310px' });
    const fill = () => ['step', ['get', `${model.value}_mae`],
      '#d7efea', 5, '#93cbbf', 10, '#4d9c8d', 20, '#14594e'];
    map.addSource(layer, { type: 'geojson', data: { type: 'FeatureCollection', features: [] } });
    map.addLayer({
      id: layer, source: layer, type: 'fill', layout: { visibility: 'none' },
      paint: { 'fill-color': fill(), 'fill-opacity': 0.76, 'fill-outline-color': '#356258' },
    }, 'transactions');

    const render = () => {
      options.hidden = !toggle.checked;
      map.setLayoutProperty(layer, 'visibility', isActive() ? 'visible' : 'none');
      if (!isActive()) popup.remove();
      onVisibilityChange();
    };
    async function toggleLayer() {
      render();
      if (!toggle.checked || collection || loading) return;
      loading = true;
      status.textContent = '正在載入回測圖層…';
      try {
        const response = await fetch('/static/backtest-residuals.geojson', { cache: 'no-store' });
        if (!response.ok) throw new Error('residual layer unavailable');
        const data = await response.json();
        map.getSource(layer).setData(data);
        collection = data;
        const meta = data.metadata;
        status.textContent = `顯示 ${countText.format(meta.n_displayed)} 筆。少於 ${meta.min_district_rows} 筆的區域不著色。`;
      } catch {
        status.textContent = '回測圖層無法載入。';
      } finally {
        loading = false;
        render();
      }
    }

    toggle.addEventListener('change', toggleLayer);
    model.addEventListener('change', () => map.setPaintProperty(layer, 'fill-color', fill()));
    map.on('click', layer, (event) => {
      if (window.pinInvestigation?.isActive()) return;
      const properties = event.features?.[0]?.properties;
      if (properties) popup.setLngLat(event.lngLat).setDOMContent(details(properties)).addTo(map);
    });
    map.on('mouseenter', layer, () => { map.getCanvas().style.cursor = 'pointer'; });
    map.on('mouseleave', layer, () => { map.getCanvas().style.cursor = ''; });
    toggleLayer();
  }

  window.backtestResiduals = { attach, isActive };
})();
