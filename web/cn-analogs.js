(() => {
  'use strict';
  const stateByRoot = new WeakMap();
  const assets = ['hs300', 'zz1000'];
  const names = ['沪深 300', '中证 1000'];
  const factors = ['沪深 300 回撤', '中证 1000 回撤', '20 日波动率', '成交量分位', '股权风险溢价'];
  const modes = {watch: '地量观察窗内', all: '全部历史行情'};
  const percent = value => Number.isFinite(value) ? value.toFixed(2).replace('-', '−') + '%' : '待补';
  const loss = (record, asset) => percent(record?.[asset]?.pct);
  function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }
  function svg(tag, attrs, text) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, val] of Object.entries(attrs)) el.setAttribute(key, val);
    if (text != null) el.textContent = text;
    return el;
  }
  function waitLabel(match, mode) {
    if (match.wait === 0) return '匹配当日';
    if (match.wait != null) return match.wait + ' 个交易日';
    if (match.status === 'incomplete') return '资料待齐';
    return mode === 'watch' ? '到期未修复' : '40 日内无记录';
  }
  function plot(graph, record, width) {
    width = Math.max(220, Math.floor(width));
    const left = 43, right = width - 12, top = 24, bottom = 154;
    graph.setAttribute('viewBox', '0 0 ' + width + ' 184');
    const values = assets.flatMap(a => record.paths[a]).filter(Number.isFinite);
    const hi = Math.max(0, ...values), lo = Math.min(0, ...values);
    const rawStep = Math.max(1, (hi - lo) / 4);
    const power = 10 ** Math.floor(Math.log10(rawStep));
    const step = [1, 2, 5, 10].find(v => v * power >= rawStep) * power;
    const max = Math.ceil(hi / step) * step, min = Math.min(max - step, Math.floor(lo / step) * step);
    const x = d => left + (right - left) * d / 40;
    const y = v => bottom - (v - min) / (max - min) * (bottom - top);
    graph.replaceChildren(svg('title', {}, record.date + ' 起两个指数的累计涨跌幅，匹配日收盘为零'));
    for (let v = min; v <= max; v += step) {
      graph.append(svg('line', {x1:left, x2:right, y1:y(v), y2:y(v), class:v === 0 ? 'ca-zero' : 'ca-grid'}),
        svg('text', {x:left-7, y:y(v)+4, 'text-anchor':'end'}, v + '%'));
    }
    for (const t of [0, 10, 20, 30, 40]) {
      graph.append(svg('text', {x:x(t), y:177, 'text-anchor': t === 40 ? 'end' : t === 0 ? 'start' : 'middle'}, t === 0 ? '匹配日' : t + '日'));
    }
    if (record.wait != null) {
      const xx = x(record.wait), nearEnd = record.wait > 33;
      graph.append(svg('line', {x1:xx,x2:xx,y1:18,y2:bottom,class:'ca-repair-line'}),
        svg('text', {x:xx+(nearEnd ? -3 : 3), y:13, 'text-anchor':nearEnd ? 'end' : 'start', class:'ca-repair-text'}, '修复 · 第' + record.wait + '日'));
    }
    for (const asset of assets) {
      let d = '', connected = false;
      record.paths[asset].forEach((v,i) => {
        if (!Number.isFinite(v)) { connected = false; return; }
        d += (connected ? 'L' : 'M') + x(i).toFixed(2) + ' ' + y(v).toFixed(2) + ' ';
        connected = true;
      });
      graph.append(svg('path', {d, class:'ca-path ca-' + asset}));
    }
  }
  function makeDetail(record, ref, mode) {
    const box = node('div', 'ca-detail');
    box.id = 'cnAnalogDetail';
    const heading = node('h3', '', record.date + ' 之后的 40 个交易日');
    const legend = node('div', 'ca-legend');
    assets.forEach((a,i) => legend.append(node('span', 'ca-key-' + a, names[i])));
    const graph = svg('svg', {class:'ca-chart', role:'img'});
    const repair = record.wait != null
      ? record.repair_date + ' 出现价格修复。从匹配日到修复日收盘，沪深 300 最深 ' + loss(record.before_repair, 'hs300') + '，中证 1000 最深 ' + loss(record.before_repair, 'zz1000') + '。'
      : record.status === 'incomplete' ? '修复记录尚待补齐。' : mode === 'watch'
        ? '匹配时已开启的观察窗到期，期间没有出现价格修复。' : '匹配日至随后第 40 个交易日，归档中没有价格修复提醒。';
    const description = node('div', 'ca-case-context');
    description.append(node('p', 'ca-outcome', repair));
    if (record.triggers.length) description.append(node('p', 'ca-meta', '匹配日正在跟踪的地量观察窗始于 ' + record.triggers.join('、') + '。'));
    const comparison = node('table', 'ca-factors');
    comparison.createCaption().textContent = '五项因子对照';
    const header = comparison.createTHead().insertRow();
    ['匹配因子', '当前截面', '历史匹配日'].forEach(label => header.append(node('th', '', label)));
    const body = comparison.createTBody();
    factors.forEach((label,i) => {
      const tr = body.insertRow();
      tr.append(node('th', '', label), node('td', '', percent(ref.values[i])), node('td', '', percent(record.factors[i])));
    });
    const figure = node('div','ca-figure');
    figure.append(heading, legend, graph, description);
    box.append(figure, comparison);
    return {box,graph};
  }
  function render(root, data) {
    let state = stateByRoot.get(root);
    if (!state) {
      state = {manual:null, dates:{}, methodOpen:false};
      stateByRoot.set(root,state);
      root.addEventListener('click', e => {
        const mode = e.target.closest('[data-analog-mode]'), match = e.target.closest('[data-analog-match]');
        if (!mode && !match) return;
        if (mode) state.manual = mode.dataset.analogMode;
        if (match) state.dates[state.manual || state.data.default] = match.dataset.analogMatch;
        render(root,state.data);
      });
      if ('ResizeObserver' in window) {
        state.observer = new ResizeObserver(() => {
          if (state.graph?.isConnected) plot(state.graph,state.record,state.graph.clientWidth);
        });
        state.observer.observe(root);
      }
    }
    const active = document.activeElement, restoreSummary = active === root.querySelector('summary'), focusMode = active?.dataset.analogMode, focusMatch = active?.dataset.analogMatch;
    if (root.querySelector('details')) state.methodOpen = root.querySelector('details').open;
    state.data = data;
    state.graph = null;
    root.className = 'ca-panel';
    if (!data.groups) { root.replaceChildren(node('p','ca-meta',data.reason || '相似行情数据待齐。')); return; }
    const mode = state.manual || data.default, group = data.groups[mode], ref = data.reference;
    const record = group.matches.find(r => r.date === state.dates[mode]) || group.matches[0];
    if (record) state.dates[mode] = record.date;
    const bar = node('div','ca-toolbar'), controls = node('div','cn-market-periods');
    controls.setAttribute('role','group'); controls.setAttribute('aria-label','相似行情匹配范围');
    for (const [k,label] of Object.entries(modes)) {
      const b = node('button','',label); b.type = 'button'; b.dataset.analogMode = k;
      b.setAttribute('aria-pressed', String(k === mode)); controls.append(b);
    }
    bar.append(node('strong','ca-asof',(ref.kind === 'minute' ? '盘中采样' : '收盘截面') + ' · ' + ref.stamp), controls);
    const summary = node('p','ca-meta', '历史归档 ' + data.archive_start + ' 至 ' + data.archive_end + ' · ' + group.n.toLocaleString('zh-CN') + ' 个可比交易日' + (mode === 'watch' ? '，来自 ' + group.round_count + ' 轮地量行情' : '') + ' · 距离越小越相似');
    const listing = node('div','ca-list');
    const labels = ['匹配日','距离','沪深 300','中证 1000','价格修复'];
    const head = node('div','ca-columns ca-head');
    labels.forEach(l => head.append(node('span','',l)));
    listing.append(head);
    for (const r of group.matches) {
      const b = node('button','ca-columns ca-row'); b.type = 'button'; b.dataset.analogMatch = r.date;
      b.setAttribute('aria-pressed',String(r === record)); b.setAttribute('aria-controls','cnAnalogDetail');
      const values = [r.date,r.distance.toFixed(3),loss(r.losses,'hs300'),loss(r.losses,'zz1000'),waitLabel(r,mode)];
      values.forEach((v,i) => {
        const cell = node('span','ca-cell ca-c'+i,v);
        cell.dataset.label = labels[i]; b.append(cell);
      });
      b.setAttribute('aria-label',labels.map((l,i)=>l+' '+values[i]).join('，'));
      listing.append(b);
    }
    root.replaceChildren(bar, summary, node('p','ca-list-title','从匹配日收盘算起，随后 40 个交易日最深跌幅'), listing);
    if (record) {
      const detail = makeDetail(record,ref,mode);
      root.append(detail.box); state.record = record; state.graph = detail.graph;
      plot(detail.graph,record,detail.graph.clientWidth);
    } else root.append(node('p','ca-meta','这个范围内还没有资料完整的历史样本。'));
    const method = node('details','ca-method');
    method.open = state.methodOpen;
    method.append(node('summary','','匹配与修复如何计算'),
      node('p','','以历史日收盘对照当前五因子。两项指数距各自 52 周高点的回撤各占 12.5%，波动率、成交量分位和股权风险溢价各占 25%。按候选历史的标准差调整单位，再取加权距离。'),
      node('p','','匹配日距当前至少 41 个交易日，剔除当前观察轮次；入选日相隔至少 41 个交易日，已开窗的样本按地量风险轮次去重。排名仅使用匹配日当时可见的因子。'),
      node('p','','跌幅取相对匹配日收盘的最低收盘收益。0.00% 表示期间收盘未跌破起点。本站在两个指数收盘均高于各自 20 日均线、且前一个交易日至少一项未站上时确认修复。观察窗模式只追踪匹配时已开启的窗口；全部历史模式查匹配当日至随后 40 个交易日的首次修复。'));
    root.append(method);
    if (restoreSummary) method.querySelector('summary').focus({preventScroll:true});
    if (focusMode || focusMatch) root.querySelector(focusMode ? '[data-analog-mode="'+focusMode+'"]' : '[data-analog-match="'+focusMatch+'"]')?.focus({preventScroll:true});
  }
  window.CNAnalogs = {render};
})();
