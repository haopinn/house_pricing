// Multi-turn question panel inside the pin panel. The server keeps the conversation state; this script only
// sends the pinned point and renders the answer, chart and evidence. All nodes are built with createElement,
// createElementNS and textContent.
(() => {
  'use strict';

  const ASK_SVG_NS = 'http://www.w3.org/2000/svg';
  const ASK_W = 320;
  const ASK_H = 200;
  const ASK_INK = '#192a2d';
  const ASK_MUTED = '#465853';
  const ASK_GRID = '#d6e0db';
  const ASK_SCOPE_COLOR = { nearby: '#1f5f9e', district: '#8b4326' };
  const ASK_FIELD_NAMES = {
    analysis: '分析', months: '期間', building_types: '屋型', radius_m: '半徑', budget_wan: '預算',
    area_ping: '坪數', age_years: '屋齡', rooms: '房數', pin: '位置',
  };
  const ASK_NO_RUN = '本輪沒有執行查詢';

  const askForm = document.querySelector('#ask-form');
  const askInput = document.querySelector('#ask-input');
  const askSubmit = document.querySelector('#ask-submit');
  const askReset = document.querySelector('#ask-reset');
  const askStatus = document.querySelector('#ask-status');
  const askLog = document.querySelector('#ask-log');

  let askThreadId = null;
  let askRequest = null;

  // ---- DOM helpers ----

  function askEl(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function askSvgEl(name, attrs = {}) {
    const el = document.createElementNS(ASK_SVG_NS, name);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
    return el;
  }

  function askSvgText(x, y, text, attrs = {}) {
    const el = askSvgEl('text', { x, y, fill: ASK_MUTED, 'font-size': 11, ...attrs });
    el.textContent = text;
    return el;
  }

  function askTitled(el, text) {
    const title = askSvgEl('title');
    title.textContent = text;
    el.append(title);
    return el;
  }

  function askTable(head, rows) {
    const table = askEl('table');
    const thead = askEl('thead');
    const headRow = askEl('tr');
    for (const heading of head) {
      const th = askEl('th', heading);
      th.scope = 'col';
      headRow.append(th);
    }
    thead.append(headRow);
    const tbody = askEl('tbody');
    for (const row of rows) {
      const line = askEl('tr');
      for (const cell of row) line.append(askEl('td', String(cell)));
      tbody.append(line);
    }
    table.append(thead, tbody);
    const wrap = askEl('div', null, 'ask-table');
    wrap.append(table);
    const details = askEl('details');
    details.append(askEl('summary', '圖表資料'), wrap);
    return details;
  }

  // ---- chart helpers shared by every chart kind ----

  function askNum(value) {
    return Number(value).toLocaleString('zh-Hant-TW', { maximumFractionDigits: 2 });
  }

  function askSvg(title) {
    return askSvgEl('svg', { viewBox: `0 0 ${ASK_W} ${ASK_H}`, width: '100%', role: 'img', 'aria-label': title,
      class: 'ask-plot' });
  }

  // Padding in viewBox units; the top leaves room for a legend and the unit label when needed.
  function askPadding(legend) {
    return { l: 44, r: 12, t: legend ? 36 : 22, b: 30 };
  }

  // Linear scale from a data domain to a pixel range.
  function askLinear(d0, d1, r0, r1) {
    const span = d1 - d0 || 1;
    return (v) => r0 + ((v - d0) * (r1 - r0)) / span;
  }

  // About four round ticks that cover [lo, hi].
  function askTicks(lo, hi, count = 4) {
    if (lo === hi) {
      lo -= 1;
      hi += 1;
    }
    const raw = (hi - lo) / count;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const ticks = [];
    for (let k = Math.floor(lo / step); k <= Math.ceil(hi / step); k += 1) {
      ticks.push(Number((k * step).toPrecision(12)));
    }
    return ticks;
  }

  // Gridlines, y tick labels, axis lines and the unit written once above the y axis.
  function askAxes(svg, pad, ticks, yAt, format, unit) {
    const right = ASK_W - pad.r;
    const bottom = ASK_H - pad.b;
    for (const tick of ticks) {
      const y = yAt(tick);
      svg.append(askSvgEl('line', { x1: pad.l, x2: right, y1: y, y2: y, stroke: ASK_GRID, 'stroke-width': 1 }));
      svg.append(askSvgText(pad.l - 6, y, format(tick), { 'text-anchor': 'end', dy: '0.32em' }));
    }
    svg.append(askSvgEl('line', { x1: pad.l, x2: pad.l, y1: pad.t, y2: bottom, stroke: ASK_GRID, 'stroke-width': 1 }));
    svg.append(askSvgEl('line', { x1: pad.l, x2: right, y1: bottom, y2: bottom, stroke: ASK_GRID, 'stroke-width': 1 }));
    svg.append(askSvgText(pad.l, pad.t - 6, unit, { 'text-anchor': 'start' }));
  }

  function askColor(item) {
    return ASK_SCOPE_COLOR[item.scope] || ASK_MUTED;
  }

  function askLegend(series, pad) {
    const group = askSvgEl('g');
    let x = pad.l;
    for (const item of series) {
      group.append(askSvgEl('rect', { x, y: 4, width: 9, height: 9, fill: askColor(item) }));
      group.append(askSvgText(x + 13, 12, item.name, { fill: ASK_INK }));
      x += 13 + item.name.length * 12 + 16;
    }
    return group;
  }

  // ---- chart kinds ----

  function askLineChart(chart) {
    const original = chart.series || [];
    // District first so the nearby line and dots sit on top.
    const series = [...original].sort((a, b) => (a.scope === 'nearby') - (b.scope === 'nearby'));
    const all = original.flatMap((item) => item.values).filter((v) => v != null);
    if (!all.length) return [askEl('p', '各季樣本不足，不計中位數', 'ask-note')];

    const xs = chart.x || [];
    const n = xs.length;
    const pad = askPadding(series.length > 1);
    const ticks = askTicks(Math.min(...all), Math.max(...all));
    const yAt = askLinear(ticks[0], ticks[ticks.length - 1], ASK_H - pad.b, pad.t);
    const xAt = (i) => (n > 1 ? pad.l + (i * (ASK_W - pad.l - pad.r)) / (n - 1) : (pad.l + ASK_W - pad.r) / 2);

    const svg = askSvg(chart.title);
    if (series.length > 1) svg.append(askLegend(series, pad));
    askAxes(svg, pad, ticks, yAt, askNum, '萬元/坪');
    const step = Math.max(1, Math.ceil(n / 5));
    xs.forEach((label, i) => {
      if (i % step === 0) svg.append(askSvgText(xAt(i), ASK_H - pad.b + 14, label, { 'text-anchor': 'middle' }));
    });

    for (const item of series) {
      const color = askColor(item);
      // A null value ends the current run; a single value between nulls only gets a dot.
      let d = '';
      let open = false;
      item.values.forEach((v, i) => {
        if (v == null) {
          open = false;
          return;
        }
        d += `${open ? 'L' : 'M'}${xAt(i)} ${yAt(v)}`;
        open = true;
      });
      if (d) {
        svg.append(askSvgEl('path', { d, fill: 'none', stroke: color, 'stroke-width': 2, 'stroke-linejoin': 'round' }));
      }
      item.values.forEach((v, i) => {
        if (v == null) return;
        const cx = xAt(i);
        const cy = yAt(v);
        svg.append(askSvgEl('circle', { cx, cy, r: 4, fill: color, stroke: '#fff', 'stroke-width': 2 }));
        const hit = askSvgEl('circle', { cx, cy, r: 9, fill: 'transparent' });
        svg.append(askTitled(hit, `${item.name} ${xs[i]}：中位數 ${askNum(v)} 萬元/坪，n ${item.n?.[i] ?? '—'}`));
      });
    }

    const head = ['季度'];
    for (const item of original) head.push(`${item.name} n`, `${item.name} 中位數（萬元/坪）`);
    const rows = xs.map((label, i) => [label, ...original.flatMap((item) => [
      item.n?.[i] ?? '—',
      item.values[i] == null ? '—' : askNum(item.values[i]),
    ])]);
    return [svg, askTable(head, rows)];
  }

  function askEcdfChart(chart) {
    const points = chart.points || [];
    if (!points.length) return [askEl('p', '樣本不足', 'ask-note')];
    const pad = askPadding(false);
    const xMax = Math.max(1, chart.budget_wan ?? 0, ...points.map(([price]) => price));
    const xTicks = askTicks(0, xMax);
    const xAt = askLinear(xTicks[0], xTicks[xTicks.length - 1], pad.l, ASK_W - pad.r);
    const yAt = askLinear(0, 1, ASK_H - pad.b, pad.t);
    const percent = (v) => `${Math.round(v * 100)}%`;

    const svg = askSvg(chart.title);
    askAxes(svg, pad, [0, 0.25, 0.5, 0.75, 1], yAt, percent, '累積占比');
    for (const tick of xTicks) {
      svg.append(askSvgText(xAt(tick), ASK_H - pad.b + 14, askNum(tick), { 'text-anchor': 'middle' }));
    }
    svg.append(askSvgText(ASK_W - pad.r, ASK_H - 4, '萬元', { 'text-anchor': 'end' }));

    const d = points.map(([price, share], i) => `${i ? 'L' : 'M'}${xAt(price)} ${yAt(share)}`).join('');
    svg.append(askSvgEl('path', { d, fill: 'none', stroke: askColor(chart), 'stroke-width': 2,
      'stroke-linejoin': 'round' }));

    if (chart.budget_wan != null) {
      const x = xAt(chart.budget_wan);
      const onRight = x > (pad.l + ASK_W - pad.r) / 2;
      const share = chart.share == null ? '' : ` ${percent(chart.share)}`;
      svg.append(askSvgEl('line', { x1: x, x2: x, y1: pad.t, y2: ASK_H - pad.b, stroke: ASK_MUTED,
        'stroke-width': 1, 'stroke-dasharray': '4 3' }));
      svg.append(askSvgText(onRight ? x - 4 : x + 4, pad.t + 12, `${askNum(chart.budget_wan)} 萬元以內${share}`,
        { 'text-anchor': onRight ? 'end' : 'start', fill: ASK_INK }));
    }

    const rows = points.map(([price, share]) => [askNum(price), percent(share)]);
    return [svg, askTable(['價格（萬元）', '累積占比'], rows)];
  }

  // Dispatch by chart kind. Add a kind by adding one entry here.
  const ASK_CHARTS = { line: askLineChart, ecdf: askEcdfChart };

  function askChart(chart) {
    if (!chart || !Object.hasOwn(ASK_CHARTS, chart.kind)) return null;
    const figure = askEl('figure', null, 'ask-chart');
    figure.append(askEl('figcaption', chart.title));
    figure.append(...ASK_CHARTS[chart.kind](chart));
    return figure;
  }

  // ---- evidence ----

  function askPre(text) {
    const pre = askEl('pre');
    pre.append(askEl('code', text));
    return pre;
  }

  function askSqlList(entries) {
    const wrap = askEl('div');
    if (!entries.length) {
      wrap.append(askEl('p', ASK_NO_RUN));
      return wrap;
    }
    for (const entry of entries) {
      wrap.append(askEl('p', entry.name, 'ask-caption'));
      wrap.append(askPre(entry.sql));
      wrap.append(askPre(JSON.stringify(entry.params, null, 2)));
    }
    return wrap;
  }

  function askSteps(steps) {
    const ol = askEl('ol');
    for (const step of steps) ol.append(askEl('li', `${step.node}　${step.ms} ms　${step.status}`));
    return ol;
  }

  function askItems(items) {
    const dl = askEl('dl', null, 'ask-items');
    for (const item of items) {
      dl.append(askEl('dt', item.label));
      const value = item.origin ? `${item.value}（${item.origin}）` : String(item.value);
      dl.append(askEl('dd', value));
    }
    return dl;
  }

  function askEvidence(sections) {
    const details = askEl('details', null, 'ask-evidence');
    details.append(askEl('summary', 'Analysis Evidence'));
    for (const section of sections || []) {
      details.append(askEl('h4', section.title));
      if (Array.isArray(section.sql)) details.append(askSqlList(section.sql));
      if (Array.isArray(section.steps)) details.append(askSteps(section.steps));
      if (Array.isArray(section.items)) details.append(askItems(section.items));
    }
    return details;
  }

  // ---- one turn ----

  function askEntry(data, question) {
    const li = askEl('li');
    li.append(askEl('p', `第 ${data.turn} 輪：${question}`, 'ask-question'));
    li.append(askEl('p', data.answer, 'ask-answer'));
    const changed = data.changed || [];
    if (changed.length) {
      li.append(askEl('p', `本輪修改：${changed.map((field) => ASK_FIELD_NAMES[field] || field).join('、')}`,
        'ask-changed'));
    }
    const chart = askChart(data.chart);
    if (chart) li.append(chart);
    li.append(askEvidence(data.evidence));
    return li;
  }

  async function askSend(event) {
    event.preventDefault();
    const point = window.pinInvestigation?.pin();
    if (!point) {
      askStatus.textContent = '請先在地圖落釘，再提問。';
      return;
    }
    const question = askInput.value.trim();
    if (!question) {
      askStatus.textContent = '請輸入問題。';
      return;
    }
    const controller = new AbortController();
    askRequest = controller;
    askSubmit.disabled = true;
    askStatus.textContent = '正在查詢…';
    let data = null;
    try {
      const response = await fetch('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          thread_id: askThreadId,
          question,
          longitude: point.lng,
          latitude: point.lat,
        }),
        cache: 'no-store',
        signal: controller.signal,
      });
      const body = await response.json().catch(() => ({}));
      if (controller.signal.aborted) return;
      if (!response.ok) {
        askStatus.textContent = typeof body.detail === 'string' ? body.detail : '無法取得答案。';
        return;
      }
      data = body;
    } catch (error) {
      if (error.name !== 'AbortError' && !controller.signal.aborted) {
        askStatus.textContent = '無法連線到問答服務。';
      }
    } finally {
      if (askRequest === controller) {
        askRequest = null;
        askSubmit.disabled = false;
      }
    }
    if (!data) return;
    askThreadId = data.thread_id;
    if (askInput.value.trim() === question) askInput.value = '';
    askStatus.textContent = '';
    askLog.prepend(askEntry(data, question));
  }

  askForm.addEventListener('submit', askSend);

  // Enter submits; Shift+Enter inserts a newline; Enter while an IME is composing is left alone.
  askInput.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!askSubmit.disabled) askForm.requestSubmit();
  });

  askReset.addEventListener('click', () => {
    askRequest?.abort();
    askRequest = null;
    askSubmit.disabled = false;
    askThreadId = null;
    askLog.replaceChildren();
    askStatus.textContent = '';
  });
})();
