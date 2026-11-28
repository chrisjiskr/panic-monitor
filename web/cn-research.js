(() => {
  'use strict';

  const mounted = new WeakMap();
  const signals = { stampede: '急跌预警', despair: '地量确认', repair: '价格修复' };
  const indices = { hs300: '沪深 300', zz1000: '中证 1000' };
  const periods = { 5: '5 日', 20: '20 日', 60: '60 日' };
  const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1, minimumFractionDigits: 1 });

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function percent(value, signed = true) {
    if (!Number.isFinite(value)) return '—';
    const sign = signed && value > 0 ? '+' : value < 0 ? '−' : '';
    return sign + number.format(Math.abs(value)) + '%';
  }

  function options(label, choices, field, panel) {
    const group = el('fieldset', 'cr-control');
    group.append(el('legend', 'cr-control-label', label));
    const buttons = el('div', 'cr-switch');
    for (const [key, text] of Object.entries(choices)) {
      const button = el('button', '', text);
      button.type = 'button';
      button.dataset.field = field;
      button.dataset.value = key;
      button.setAttribute('aria-pressed', String(panel[field] === key));
      button.addEventListener('click', () => {
        if (panel[field] === key) return;
        panel[field] = key;
        buttons.querySelectorAll('button').forEach(item => item.setAttribute('aria-pressed', String(item === button)));
        panel.openDate = null;
        panel.showAll = false;
        paint(panel);
      });
      buttons.append(button);
    }
    group.append(buttons);
    return group;
  }

  function compareSignals(panel) {
    const group = el('fieldset', 'cr-compare');
    group.append(el('legend', '', '三类信号对照'));
    const key = el('div', 'cr-compare-key');
    key.setAttribute('aria-hidden', 'true');
    key.append(el('span', '', '选择信号'), el('span', '', '期末收益中位数'), el('span', '', '上涨 / 完整样本'));
    group.append(key);
    const buttons = Object.entries(signals).map(([signal, label]) => {
      const button = el('button', 'cr-compare-row');
      button.type = 'button';
      button.dataset.field = 'signal';
      button.dataset.value = signal;
      button.append(el('span', 'cr-signal-name', label), el('strong', 'cr-compare-median'), el('span', 'cr-compare-wins'));
      button.addEventListener('click', () => {
        if (panel.signal === signal) return;
        panel.signal = signal;
        panel.showAll = false;
        panel.openDate = null;
        paint(panel);
      });
      group.append(button);
      return button;
    });
    group.addEventListener('keydown', event => {
      const i = buttons.indexOf(event.target);
      if (i < 0) return;
      const last = buttons.length - 1;
      const dest = { ArrowDown: (i + 1) % buttons.length, ArrowUp: (i + last) % buttons.length, Home: 0, End: last };
      if (!(event.key in dest)) return;
      event.preventDefault();
      const selected = buttons[dest[event.key]];
      selected.focus();
      selected.click();
    });
    return group;
  }

  function updateComparison(panel) {
    for (const button of panel.compare.querySelectorAll('button')) {
      const signal = button.dataset.value;
      const group = panel.data?.groups?.[signal];
      const events = Array.isArray(group?.events) ? group.events : null;
      const complete = events?.map(event => event.outcomes?.[panel.index]?.[panel.days])
        .filter(outcome => Number.isFinite(outcome?.return_pct));
      const wins = complete?.filter(outcome => typeof outcome.up === 'boolean' ? outcome.up : outcome.return_pct > 0).length;
      const median = percent(group?.stats?.[panel.index]?.[panel.days]?.median_return_pct);
      const tally = complete?.length ? wins + ' / ' + complete.length + ' 次' : events ? '0 次完整' : '—';
      button.setAttribute('aria-pressed', String(panel.signal === signal));
      button.querySelector('.cr-compare-median').textContent = median;
      const winCell = button.querySelector('.cr-compare-wins');
      winCell.replaceChildren(el('span', '', tally));
      if (complete?.length) winCell.append(el('small', '', percent(100 * wins / complete.length, false)));
      button.setAttribute('aria-label', signals[signal] + '，期末收益中位数 ' + median + '，' +
        (complete?.length ? complete.length + ' 个完整样本中有 ' + wins + ' 次上涨' : '暂无完整样本') + '，查看历次信号');
    }
  }

  function create(root) {
    root.classList.add('cr-panel');
    const archive = el('p', 'cr-archive');
    const filters = el('div', 'cr-controls');
    const chart = el('div', 'cr-content');
    const panel = { root, filters, chart, archive, signal: 'repair', index: 'hs300', days: '20', openDate: null,
      showAll: false, signature: null, data: null };
    filters.append(options('指数', indices, 'index', panel),
      options('观察期（交易日）', periods, 'days', panel));
    panel.compare = compareSignals(panel);
    root.replaceChildren(archive, filters, panel.compare, chart);
    if (typeof ResizeObserver === 'function') {
      const observer = new ResizeObserver(() => {
        for (const canvas of chart.querySelectorAll('details[open] canvas')) canvas.drawPath?.();
      });
      observer.observe(root);
    }
    mounted.set(root, panel);
    return panel;
  }

  function addStat(list, label, value, note) {
    const pair = el('div');
    pair.append(el('dt', '', label), el('dd', '', value));
    if (note) pair.append(el('dd', 'cr-stat-note', note));
    list.append(pair);
  }

  function bound(values) {
    const max = Math.max(1, ...values.filter(Number.isFinite).map(Math.abs));
    const factor = 10 ** Math.floor(Math.log10(max));
    return ([1, 2, 5, 10].find(step => step * factor >= max) || 10) * factor;
  }

  function scaleAxis(scale) {
    const labels = el('div', 'cr-axis');
    labels.setAttribute('aria-hidden', 'true');
    labels.append(el('span', '', '−' + scale + '%'), el('span', '', '0'), el('span', '', '+' + scale + '%'));
    return labels;
  }

  function comparisonBar(result, scale) {
    const plot = el('div', 'cr-bars');
    plot.setAttribute('aria-hidden', 'true');
    if (!result) return plot;
    for (const [field, name] of [['return_pct','return'], ['adverse_pct','adverse']]) {
      const value = result[field];
      if (!Number.isFinite(value)) continue;
      const bar = el('i', 'cr-bar cr-' + name);
      const pos = 50 * value / scale;
      bar.style.left = (50 + Math.min(0, pos)) + '%';
      bar.style.width = Math.abs(pos) + '%';
      if (value === 0) bar.classList.add('cr-at-zero');
      plot.append(bar);
    }
    return plot;
  }

  function pathChart(values, horizon, label) {
    const figure = el('figure', 'cr-path');
    const path = (Array.isArray(values) ? values : []).slice(0, Number(horizon) + 1);
    if (!path.some((v, index) => index > 0 && Number.isFinite(v))) return figure;
    const canvas = el('canvas');
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', label + '，每日收盘相对信号日的涨跌幅');
    figure.append(canvas);
    const min = Math.min(0, ...path.filter(Number.isFinite));
    const max = Math.max(0, ...path.filter(Number.isFinite));
    // Share the vertical scale across all points on this path. Leave space around a flat line.
    const padding = Math.max(0.15, (max - min) * 0.15);
    const low = min - padding, high = max + padding;
    const painter = () => {
      const width = canvas.clientWidth, height = canvas.clientHeight;
      if (!width || !height) return;
      const ratio = Math.min(window.devicePixelRatio || 1, 3);
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      const left = 51, right = width - 5, top = 8, bottom = height - 24;
      const x = i => left + i / Number(horizon) * (right - left);
      const y = v => top + (high - v) / (high - low) * (bottom - top);
      ctx.font = '11px -apple-system, BlinkMacSystemFont, sans-serif';
      ctx.fillStyle = '#515154';
      ctx.strokeStyle = '#adb0b5';
      ctx.setLineDash([3, 3]); ctx.beginPath(); ctx.moveTo(left, y(0)); ctx.lineTo(right, y(0)); ctx.stroke();
      ctx.setLineDash([]);
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      ctx.fillText('0%', left - 6, y(0));
      if (Math.abs(y(max) - y(0)) > 13) ctx.fillText(percent(max), left - 6, y(max));
      if (Math.abs(y(min) - y(0)) > 13) ctx.fillText(percent(min), left - 6, y(min));
      ctx.textBaseline = 'bottom';
      ctx.textAlign = 'left'; ctx.fillText('信号日', left, height);
      ctx.textAlign = 'right'; ctx.fillText('第 ' + horizon + ' 日', right + 2, height);
      ctx.strokeStyle = '#0066bd'; ctx.fillStyle = ctx.strokeStyle;
      ctx.lineWidth = 2;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      let previous = false;
      path.forEach((v, i) => {
        if (!Number.isFinite(v)) { previous = false; return; }
        if (previous) ctx.lineTo(x(i), y(v)); else ctx.moveTo(x(i), y(v));
        previous = true;
      });
      ctx.stroke();
      path.forEach((v,i) => {
        if (Number.isFinite(v) && (!Number.isFinite(path[i-1]) || !Number.isFinite(path[i+1]))) {
          ctx.beginPath(); ctx.arc(x(i), y(v), 2, 0, 2 * Math.PI); ctx.fill();
        }
      });
    };
    canvas.drawPath = painter;
    return figure;
  }

  function legend() {
    const key = el('div', 'cr-key');
    for (const [style, text] of [['return','期末收益'], ['adverse','途中最低收益']]) {
      const item = el('span');
      const line = el('i', 'cr-key-' + style);
      line.setAttribute('aria-hidden', 'true');
      item.append(line, text);
      key.append(item);
    }
    return key;
  }

  function eventRow(panel, event, scale) {
    const row = el('details', 'cr-event');
    row.dataset.date = event.date;
    const result = event.outcomes?.[panel.index]?.[panel.days];
    const coverage = event.coverage?.[panel.index]?.[panel.days];
    const summary = el('summary', 'cr-event-grid');
    const date = el('span', 'cr-date', event.date);
    const end = el('span', 'cr-end', percent(result?.return_pct));
    const dip = el('span', 'cr-dip', percent(result?.adverse_pct));
    const unavailable = coverage === 'immature' ? '未满 ' + panel.days + ' 日' : '收盘数据待补';
    summary.setAttribute('aria-label', event.date + '，' + (result
      ? '期末收益 ' + end.textContent + '，途中最低收益 ' + dip.textContent : unavailable) + '，查看逐日走势');
    summary.append(date, comparisonBar(result, scale), end, dip);
    if (!result) summary.append(el('small', 'cr-incomplete', unavailable));

    const detail = el('div', 'cr-details');
    const facts = [];
    if (event.round_start && event.round_start !== event.date) facts.push('风险轮起点 ' + event.round_start);
    if (panel.signal === 'repair' && event.trigger_dates?.length) facts.push('关联地量确认日 ' + event.trigger_dates.join('、'));
    if (result?.end_date) facts.push('期末交易日 ' + result.end_date);
    if (!result) facts.push(unavailable);
    if (facts.length) detail.append(el('p', 'cr-detail-facts', facts.join('　·　')));
    const figure = pathChart(event.paths?.[panel.index], panel.days, indices[panel.index] + ' ' + event.date);
    if (figure.childElementCount) detail.append(figure);
    row.append(summary, detail);
    row.open = panel.openDate === event.date;
    row.addEventListener('toggle', () => {
      if (!row.isConnected) return;
      if (!row.open) {
        if (panel.openDate === event.date) panel.openDate = null;
        return;
      }
      for (const other of panel.chart.querySelectorAll('details[open]')) {
        if (other !== row) other.open = false;
      }
      panel.openDate = event.date;
      const canvas = figure.querySelector('canvas');
      if (canvas) requestAnimationFrame(canvas.drawPath);
    });
    return row;
  }

  function drawResults(panel, events) {
    const container = el('div', 'cr-results');
    const header = el('div', 'cr-results-heading');
    header.append(el('h3', '', signals[panel.signal] + '的历次表现'), legend());
    container.append(header);
    if (!events.length) {
      container.append(el('p', 'cr-empty', '此类信号在研究区间内没有可核实的记录。'));
      return container;
    }
    const values = events.flatMap(e => {
      const result = e.outcomes?.[panel.index]?.[panel.days];
      return result ? [result.return_pct, result.adverse_pct] : [];
    });
    const scale = bound(values);
    const columns = el('div', 'cr-head cr-event-grid');
    columns.append(el('span', 'cr-date', '信号日'), scaleAxis(scale),
      el('span', 'cr-end', '期末收益'), el('span', 'cr-dip', '途中最低'));
    container.append(columns);
    const list = el('div', 'cr-events');
    const limit = 8;
    for (const event of events.slice(0, panel.showAll ? events.length : limit)) list.append(eventRow(panel, event, scale));
    container.append(list);
    if (events.length > limit) {
      const more = el('button', 'cr-more', panel.showAll ? '收起早期记录' : '查看其余 ' + (events.length - limit) + ' 次');
      more.type = 'button';
      more.setAttribute('aria-expanded', String(panel.showAll));
      more.addEventListener('click', () => {
        panel.showAll = !panel.showAll;
        paint(panel);
        panel.chart.querySelector('.cr-more')?.focus({preventScroll: true});
      });
      container.append(more);
    }
    return container;
  }

  function paint(panel) {
    const frozen = panel.data?.start_date && panel.data?.through_date;
    panel.archive.hidden = !frozen;
    panel.archive.textContent = frozen ? '历史复盘使用已核验的冻结归档，起始于 ' + panel.data.start_date + '，收盘截至 ' + panel.data.through_date + '。' : '';
    updateComparison(panel);
    const group = panel.data?.groups?.[panel.signal];
    if (!group || !Array.isArray(group.events)) {
      panel.chart.replaceChildren(el('p', 'cr-empty', '历史复盘数据暂缺。'));
      return;
    }
    const stats = group.stats?.[panel.index]?.[panel.days] || {};
    const total = group.events.length;
    const usable = Number.isInteger(stats.n) ? stats.n : null;
    const sample = usable != null ? usable + ' / ' + total : '—';
    const benchmark = panel.data.baseline?.[panel.index]?.[panel.days];
    const summary = el('dl', 'cr-stats');
    addStat(summary, '途中最低收益中位数', percent(stats.median_adverse_pct));
    addStat(summary, '同期基准收益中位数', percent(benchmark?.median_return_pct));
    addStat(summary, '完整样本 / 信号数', sample, usable != null && usable > 0 && usable < 10 ? '完整样本不足 10 次' : null);

    const intro = el('p', 'cr-definition', group.definition);
    const info = el('div', 'cr-context');
    if (Number.isInteger(benchmark?.n)) {
      info.append(el('p', '', '同期基准以每个有效交易日的收盘为起点，覆盖 ' + benchmark.n + ' 段完整的 ' + panel.days + ' 日观察期。'));
    }
    info.append(el('p', '', '从信号日收盘起算。途中最低收益取期内各日收盘相对起点的最低值，含起点 0%。不同信号的观察期可能重叠。'));
    panel.chart.replaceChildren(intro, summary, drawResults(panel, group.events), info);
  }

  function render(root, data) {
    if (!root) return;
    const panel = mounted.get(root) || create(root);
    const signature = JSON.stringify(data ?? null);
    if (panel.signature === signature) return;
    panel.signature = signature;
    panel.data = data;
    paint(panel);
  }

  window.CNResearch = { render };
})();
