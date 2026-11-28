(() => {
  'use strict';
  const names = { hs300: '沪深 300', zz1000: '中证 1000' };
  const counts = [20, 60, 120, 'all'];
  const fmt = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const axisFmt = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 });
  const controllers = new WeakMap();
  const svgNS = 'http://www.w3.org/2000/svg';
  const format = value => Number.isFinite(value) ? fmt.format(value) : '—';
  const gap = v => v && Number.isFinite(v.close) && Number.isFinite(v.ma20) && v.ma20 > 0 ? v.close - v.ma20 : null;
  const percent = value => Math.abs(value) < 0.005 && value !== 0 ? '<0.01%' : Math.abs(value).toFixed(2) + '%';

  function distance(values) {
    const delta = gap(values);
    if (delta === null) return Number.isFinite(values?.close) ? '20 日线待补' : '收盘待补';
    if (delta === 0) return '持平均线';
    return (delta > 0 ? '高于均线 ' : '低于均线 ') + percent(delta / values.ma20 * 100);
  }

  function el(tag, attrs = {}, text) {
    const node = document.createElement(tag);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (text != null) node.textContent = text;
    return node;
  }
  function svgEl(tag, attrs = {}, text) {
    const node = document.createElementNS(svgNS, tag);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (text != null) node.textContent = text;
    return node;
  }

  function initialize(root) {
    root.classList.add('cn-market-panel');
    const message = el('p', {class:'cn-market-status'});
    const body = el('div', {class:'cn-market-body'});
    const cards = el('div', {class:'cn-market-assets', role:'group', 'aria-label':'选择图表指数'});
    const controls = el('div', {class:'cn-market-toolbar'});
    const legend = el('div', {class:'cn-market-legend'});
    const solid = el('span', {class:'cn-market-line-key'}, '收盘');
    const dashed = el('span', {class:'cn-market-ma-key'}, '20 日均线');
    const watchKey = el('span', {class:'cn-market-watch-key'}, '观察窗起点');
    legend.append(solid, dashed, watchKey, el('span', {class:'cm-key-mark'}, '候选修复'),
      el('span', {class:'cm-key-false'}, '20 日假底'));
    const periods = el('div', {class:'cn-market-periods', role:'group', 'aria-label':'选择指数图交易日范围'});
    controls.append(legend, periods);
    const graph = svgEl('svg', {class:'cn-market-graph', role:'group'});
    const plot = el('div', {class:'cn-market-plot'});
    plot.append(graph);
    const inspector = el('div', {class:'cn-market-inspector'});
    const dayText = el('strong'), closeText = el('span'), maText = el('span'), diffText = el('span');
    inspector.append(dayText, closeText, maText, diffText);
    const rangeWrap = el('label', {class:'cn-market-scrub'});
    const range = el('input', {type:'range', min:'0', step:'1', 'aria-label':'查看交易日指数收盘及均线'});
    rangeWrap.append(el('span', {}, '查看交易日'), range);
    const review = window.CNMarketEvents.create(el, selectEvent);
    body.append(cards, controls, plot, inspector, rangeWrap, review.root);
    root.replaceChildren(message, body);

    const assetControls = {};
    const periodControls = new Map();
    let data, asset = 'hs300', period = 'all', pinnedDay = null, points = [];
    let selectedDate = null, visibleEvents = [], selected = null;
    let width = 800, geom = null, cursor, closeDot, maDot;

    for (const [key, label] of Object.entries(names)) {
      const button = el('button', {type:'button', class:'cn-market-asset', 'data-asset':key});
      const heading = el('span', {class:'cn-market-name'}, label);
      const amount = el('strong', {class:'cn-market-close'}), relative = el('span', {class:'cn-market-distance'});
      button.append(heading, amount, relative);
      button.addEventListener('click', () => {
        if (asset !== key) {asset = key; refresh();}
      });
      assetControls[key] = {button, amount, relative};
      cards.append(button);
    }
    for (const n of counts) {
      const button = el('button', {type:'button', 'data-period':String(n)}, n === 'all' ? '全部历史' : n + ' 日');
      button.addEventListener('click', () => {
        if (period !== n) {period = n; refresh();}
      });
      periods.append(button);
      periodControls.set(n, button);
    }

    function selectEvent(date, fromGraph = false) {
      if (!data.candidates?.some(m => m.date === date)) return;
      if (!points.some(p => p.date === date)) period = 'all';
      selectedDate = date;
      pinnedDay = date;
      refresh();
      if (fromGraph) review.reveal();
    }

    function inspect(index) {
      const point = points[index];
      if (!point || !geom) return;
      const pair = point[asset] || {};
      const delta = gap(pair);
      dayText.textContent = point.date + (point.watch_start ? ' · 观察窗起点' : '');
      closeText.textContent = '收盘 ' + format(pair.close);
      maText.textContent = '20 日线 ' + format(pair.ma20);
      diffText.textContent = delta === null ? '' : delta === 0 ? '与均线持平' :
        (delta > 0 ? '高 ' : '低 ') + format(Math.abs(delta)) + ' 点';
      range.value = index;
      range.setAttribute('aria-valuetext', [dayText.textContent, names[asset], closeText.textContent, maText.textContent, diffText.textContent].filter(Boolean).join('，'));
      const x = geom.toX(index);
      cursor.setAttribute('x1', x);
      cursor.setAttribute('x2', x);
      for (const [dot,val] of [[closeDot,pair.close],[maDot,pair.ma20]]) {
        dot.setAttribute('visibility', Number.isFinite(val) ? 'visible' : 'hidden');
        if (Number.isFinite(val)) {
          dot.setAttribute('cx', x);
          dot.setAttribute('cy', geom.toY(val));
        }
      }
    }

    function pick(index) {
      if (!points.length) return;
      const i = Math.min(points.length-1, Math.max(0,index));
      pinnedDay = i === points.length - 1 ? null : points[i].date;
      inspect(i);
    }
    range.addEventListener('input', () => pick(Number(range.value)));
    function pickPointer(e) {
      if (!geom || !points.length || e.target.closest('[data-repair-date]')) return;
      const bounds = graph.getBoundingClientRect();
      if (!bounds.width) return;
      const x = (e.clientX - bounds.left) * width / bounds.width;
      pick(Math.round((x - geom.left) / geom.plotWidth * (points.length - 1)));
    }
    graph.addEventListener('pointermove', e => {if (e.pointerType === 'mouse') pickPointer(e);});
    graph.addEventListener('click', pickPointer);

    function drawEvents(top, bottom) {
      const positions = new Map(points.map((p,i) => [p.date,i]));
      const placed = [];
      for (const mark of [...visibleEvents].reverse()) {
        const i = positions.get(mark.date);
        const price = points[i]?.[asset]?.close;
        if (!Number.isFinite(price)) continue;
        const x = geom.toX(i), anchor = geom.toY(price);
        // Keep nearby dates independently selectable on narrow screens.
        let y = anchor, best = -1;
        const options = [anchor];
        for (let d = 8; d < bottom - top; d += 8) options.push(anchor-d, anchor+d);
        for (const candidate of options) {
          if (candidate < top+8 || candidate > bottom-8) continue;
          const separation = placed.reduce((n,p)=>Math.min(n,Math.hypot(x-p.x,candidate-p.y)),Infinity);
          if (separation > best) {best = separation; y = candidate;}
          if (separation >= 32) break;
        }
        placed.push({x,y});
        if (y !== anchor) graph.append(svgEl('line',{class:'cm-leader',x1:x,x2:x,y1:anchor,y2:y}),
          svgEl('circle',{class:'cm-leader-tip',cx:x,cy:anchor,r:2}));
        const fail = mark.classification === 'false_bottom';
        const pending = ['immature','missing'].includes(mark.classification);
        const label = mark.date+' · '+(fail ? '20 日假底' : '候选修复')+'，查看触发依据和后续表现';
        const marker = svgEl('g', {class:'cm-marker',role:'button',tabindex:'0','data-repair-date':mark.date,
          'data-state':fail ? 'false' : pending ? 'pending':'candidate', 'aria-label':label,
          'aria-pressed':String(selected?.date===mark.date),transform:'translate('+x+' '+y+')'});
        marker.append(svgEl('title',{},label), svgEl('circle',{class:'cm-hit',r:14}),
          svgEl('circle',{class:'cm-ring',r:10}),
          fail ? svgEl('path',{class:'cm-glyph',d:'M 0 -7.5 L 7.5 0 L 0 7.5 L -7.5 0 Z'}) : svgEl('circle',{class:'cm-glyph',r:5.5}));
        if (fail && width >= 650) {
          const roomRight = x < width - 90;
          marker.append(svgEl('text',{class:'cm-mark-label',x:roomRight ? 9 : -9,y:-8,
            'text-anchor':roomRight ? 'start' : 'end'}, mark.date));
        }
        marker.addEventListener('click', e=>{e.stopPropagation(); selectEvent(mark.date,true);});
        marker.addEventListener('keydown', e=>{
          if (e.key !== 'Enter' && e.key !== ' ') return;
          e.preventDefault(); selectEvent(mark.date,true);
          graph.querySelector('[data-repair-date="'+mark.date+'"]')?.focus({preventScroll:true});
        });
        graph.append(marker);
      }
    }

    function draw() {
      if (!points.length) return;
      width = Math.max(220, Math.round(plot.getBoundingClientRect().width || 800));
      const height = period === 'all' ? (width < 520 ? 240 : 278) : (width < 520 ? 190 : 224);
      const left = 50, right = 12, top = 16, bottom = height - 32;
      const plotWidth = width - left - right;
      const observed = [];
      for (const point of points) for (const key of ['close','ma20']) {
        const value = point[asset]?.[key];
        if (Number.isFinite(value)) observed.push(value);
      }
      graph.replaceChildren();
      graph.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
      graph.setAttribute('height', height);
      graph.setAttribute('aria-label', names[asset] + '收盘和 20 日均线，' + points[0].date + ' 至 ' + points.at(-1).date);
      const low = observed.length ? Math.min(...observed) : 0;
      const high = observed.length ? Math.max(...observed) : 1;
      const margin = Math.max((high-low)*0.08, high*0.001, 1);
      const min = low - margin, max = high + margin;
      const toX = index => left + (points.length === 1 ? 0.5 : index / (points.length - 1)) * plotWidth;
      const toY = value => top + (max-value) / (max-min) * (bottom-top);
      geom = {left, plotWidth, toX, toY};
      if (observed.length) {
        for (let n = 0; n <= 3; n++) {
          const price = min + (max-min)*n/3, y = toY(price);
          graph.append(svgEl('line',{class:'cn-market-grid',x1:left,x2:width-right,y1:y,y2:y}),
            svgEl('text',{class:'cn-market-axis',x:left-6,y:y+4,'text-anchor':'end'},axisFmt.format(price)));
        }
      } else {
        graph.append(svgEl('text', {class:'cn-market-axis',x:(width+left-right)/2,y:height/2,'text-anchor':'middle'}, '区间内暂无该指数收盘记录'));
      }
      const longRange = period === 'all' && points.length > 260;
      const tickCount = longRange ? Math.min(7,Math.max(3,Math.floor(plotWidth/94))) : width > 470 ? 3 : 2;
      const ticks = new Set(Array.from({length:tickCount}, (_,i)=>Math.round(i*(points.length-1)/(tickCount-1))));
      for (const i of ticks) graph.append(svgEl('text',{class:'cn-market-axis',x:toX(i),y:height-7,
        'text-anchor':points.length===1?'middle':i===0?'start':i===points.length-1?'end':'middle'},longRange ? points[i].date.slice(0,7) : points[i].date.slice(5)));
      for (const [i,p] of points.entries()) {
        if (!p.watch_start) continue;
        const x = toX(i);
        const marker = svgEl('path',{class:'cn-market-marker',d:'M '+(x-4)+' '+(bottom+8)+' L '+x+' '+(bottom+1)+' L '+(x+4)+' '+(bottom+8)+' Z'});
        marker.append(svgEl('title',{},p.date + ' 地量观察窗起点'));
        graph.append(marker);
      }
      for (const field of ['ma20','close']) {
        const path = [];
        let last = false;
        for (const [i,p] of points.entries()) {
          const val = p[asset]?.[field];
          if (!Number.isFinite(val)) {last = false; continue;}
          const x=toX(i), y=toY(val);
          path.push((last ? 'L' : 'M') + x.toFixed(2) + ' ' + y.toFixed(2));
          if (!last && !Number.isFinite(points[i+1]?.[asset]?.[field])) {
            graph.append(svgEl('circle',{class:'cn-market-dot-'+field,cx:x,cy:y,r:2.4}));
          }
          last = true;
        }
        graph.append(svgEl('path', {class:'cn-market-series cn-market-series-'+field,d:path.join(' ')}));
      }
      cursor=svgEl('line',{class:'cn-market-cursor',y1:top,y2:bottom});
      maDot=svgEl('circle',{class:'cn-market-dot-ma20',r:3.6});
      closeDot=svgEl('circle',{class:'cn-market-dot-close',r:3.8});
      graph.append(cursor,maDot,closeDot);
      drawEvents(top,bottom);
      let index = pinnedDay === null ? points.length-1 : points.findIndex(p => p.date === pinnedDay);
      if (index<0) {pinnedDay=null; index=points.length-1;}
      inspect(index);
    }

    function refresh() {
      const history = Array.isArray(data?.points) ? data.points : [];
      body.hidden = !history.length;
      if (!history.length) {
        message.textContent = '暂无已核验的双指数收盘记录。';
        points=[]; geom=null;
        return;
      }
      const latest = history.at(-1);
      let above = 0, complete = 0;
      for (const key of Object.keys(names)) {
        const values = latest[key], el = assetControls[key];
        const delta = gap(values);
        if (delta !== null) {complete++; if (delta>0) above++;}
        el.button.setAttribute('aria-pressed', String(key === asset));
        el.amount.textContent = format(values?.close);
        el.relative.textContent = distance(values);
      }
      const joint = complete !== 2 ? '两项指数的收盘或均线待补' :
        ['两项指数均未站上 20 日线','一项指数站上 20 日线','两项指数均站上 20 日线'][above];
      const stale = data.expected_close && data.as_of < data.expected_close ? ' · '+data.expected_close+' 收盘待更新' : '';
      message.textContent = (data.as_of || latest.date)+' 正式收盘 · '+joint+stale;
      points = period === 'all' ? history : history.slice(-period);
      for (const [n,button] of periodControls) {
        button.setAttribute('aria-pressed',String(n===period));
        if (n === 'all') {button.hidden = !data.full_history; continue;}
        const previousPeriod = counts[counts.indexOf(n)-1] || 0;
        button.hidden = history.length <= previousPeriod;
        button.textContent = Math.min(history.length,n) + ' 日';
      }
      if (periodControls.get(period)?.hidden) {
        period = counts.find(n => typeof n === 'number' && n >= history.length) || 60;
        return refresh();
      }
      const marks = Array.isArray(data.candidates) ? data.candidates : [];
      visibleEvents = marks.filter(m=>m.date>=points[0].date && m.date<=latest.date);
      selected = visibleEvents.find(m=>m.date === selectedDate) || visibleEvents[0] || null;
      if (selected && !selectedDate) {selectedDate = selected.date; pinnedDay = selected.date;}
      review.root.hidden = !data.full_history;
      if (data.full_history) review.update(marks, visibleEvents.length, selected, data.candidate_as_of);
      range.max = points.length-1; range.disabled = points.length < 2;
      watchKey.hidden = !points.some(p=>p.watch_start);
      draw();
    }
    if (window.ResizeObserver) new ResizeObserver(() => {
      if (points.length && Math.round(plot.getBoundingClientRect().width) !== width) draw();
    }).observe(plot);
    return incoming => { data = incoming; refresh(); };
  }

  window.CNMarket = {render(root, data) {
    if (!root) return;
    if (!controllers.has(root)) controllers.set(root, initialize(root));
    controllers.get(root)(data);
  }};
})();
