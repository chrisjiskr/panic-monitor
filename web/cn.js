(() => {
  'use strict';

  const byId = id => document.getElementById(id);
  const engines = {
    stampede: { name: '急跌提醒', description: '集中抛售与雪球基差压力' },
    despair: { name: '地量预警', description: '深跌后的缩量与估值底部' },
  };
  const levels = { CALM: '平静', WARNING: '警戒', PANIC: '恐慌', EXTREME: '极端', UNKNOWN: '待数据' };
  const statuses = { pass: '已达标', fail: '未达标', unknown: '待数据' };
  const chart = byId('cnChart');
  const range = byId('cnChartPoint');

  let snapshot, inFlight = false, automatic = true;
  let period = 'intraday', points = [], selected = 0, positions = [];
  let condEngine = 'stampede', driverEngine = 'stampede', simPreset = 'live', simValues = null;

  function element(tag, cls, text) {
    const item = document.createElement(tag);
    if (cls) item.className = cls;
    if (text != null) item.textContent = text;
    return item;
  }

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const isNum = v => v != null && Number.isFinite(Number(v));
  const clamp = (v, lo = 0, hi = 1) => Math.max(lo, Math.min(hi, v));
  const signed = (v, d = 1, suf = '') => isNum(v) ? `${Number(v) >= 0 ? '+' : ''}${Number(v).toFixed(d)}${suf}` : '--';
  const scoreText = value => Number.isFinite(value) ? value.toFixed(1) : '—';
  const pctText = value => Number.isFinite(value) ? value.toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + '%' : '—';
  const bounded = n => Math.max(0, Math.min(100, n));

  function addDetail(list, label, value) {
    const row = element('div');
    row.append(element('dt', '', label), element('dd', '', value));
    list.append(row);
  }

  function vizBlock(title, note, body) {
    return `<div class="viz-block"><div class="viz-head"><span class="viz-title">${esc(title)}</span>${note ? `<span class="viz-note">${esc(note)}</span>` : ''}</div>${body}</div>`;
  }

  function pctRow(label, v, thr, tone) {
    const w = isNum(v) ? clamp(Number(v) / 100) * 100 : 0;
    const tk = thr != null ? `<span class="pct-thr" style="left:${thr}%" title="警戒线 ${thr}%"></span>` : '';
    return `<div class="dv-row"><span class="dv-label">${esc(label)}</span><div class="pct-track"><span class="pct-fill tone-${tone || 'neutral'}" style="width:${w.toFixed(1)}%"></span>${tk}</div><span class="dv-val">${isNum(v) ? Number(v).toFixed(0) + '%' : '--'}</span></div>`;
  }

  function divergeRow(label, v, lim, txt) {
    const n = isNum(v) ? clamp(Number(v) / lim, -1, 1) : 0;
    const bar = n < 0
      ? `<span class="dv-fill dv-neg" style="right:50%;width:${(-n * 50).toFixed(1)}%"></span>`
      : n > 0 ? `<span class="dv-fill dv-pos" style="left:50%;width:${(n * 50).toFixed(1)}%"></span>` : '';
    return `<div class="dv-row"><span class="dv-label">${esc(label)}</span><div class="dv-track"><span class="dv-zero"></span>${bar}</div><span class="dv-val">${esc(txt)}</span></div>`;
  }

  function stagePeekHtml({ items, current, activeIdx = -1, cols = 3 }) {
    if (!items?.length || !current) return '';
    const tone = current.tone || 'stage-accent';
    const dotsHtml = items.map((it, idx) => {
      const cls = it.active ? ` is-active ${it.tone || tone}` : (it.done || (activeIdx >= 0 && idx < activeIdx)) ? ' is-done' : '';
      return `<span class="stage-dot${cls}"></span>`;
    }).join('');
    const cardsHtml = items.map(it => {
      const tag = it.active ? ' · 当前所处' : it.done ? ' · 已走过' : '';
      const cls = it.active ? ` is-active ${it.tone || tone}` : it.done ? ' is-done' : '';
      return `<div class="stage-peek-item${cls}"><span class="stage-peek-num">${esc(it.num)}${tag}</span><strong class="stage-peek-title">${esc(it.title)}</strong><span class="stage-peek-desc">${esc(it.desc)}</span></div>`;
    }).join('');
    return `<div class="stage-peek" tabindex="0" role="button" aria-expanded="false" aria-label="${esc(current.num)} ${esc(current.title)}，悬停或点击查看全部 ${items.length} 阶段">
      <div class="stage-peek-current ${tone}">
        <div class="stage-peek-head">
          <span class="stage-peek-num">${esc(current.num)} · 当前所处</span>
          <span class="stage-peek-meta"><span class="stage-dots" aria-hidden="true">${dotsHtml}</span><span class="stage-peek-hint">悬停查看全部 ${items.length} 阶段</span></span>
        </div>
        <div class="stage-peek-main"><strong class="stage-peek-title">${esc(current.title)}</strong><span class="stage-peek-desc">${esc(current.desc)}</span></div>
      </div>
      <div class="stage-peek-popover${cols === 3 ? ' stage-peek-grid-3' : ''}" role="region" aria-label="全部阶段对照">${cardsHtml}</div>
    </div>`;
  }

  // ---------- 第 1 屏：双引擎评分卡 ----------
  function scorePanel(key, data, thresholds, round) {
    const panel = element('article', 'cn-engine');
    panel.dataset.engine = key;
    panel.append(element('h2', '', engines[key].name), element('p', 'cn-explainer', engines[key].description));
    const tally = element('div', 'cn-tally');
    const score = data.valid ? data.score : null;
    tally.append(element('strong', '', scoreText(score)), element('small', '', '/ 100'));
    const level = data.valid && levels[data.level] ? data.level : 'UNKNOWN';
    const pill = element('span', 'level-pill pill-' + (level === 'UNKNOWN' ? 'proxy' : level.toLowerCase()),
      level === 'UNKNOWN' ? levels[level] : level + ' · ' + levels[level]);
    tally.append(pill);
    panel.append(tally);
    const boundaries = [0, thresholds.warning, thresholds.panic, thresholds.extreme, 100];
    if (boundaries.every(Number.isFinite)) {
      const scale = element('div', 'cn-scale');
      scale.setAttribute('aria-hidden', 'true');
      ['calm', 'warn', 'panic', 'ext'].forEach((zone, index) => {
        const part = element('i', 'spec-zone zone-' + zone);
        part.style.flex = String(boundaries[index + 1] - boundaries[index]);
        scale.append(part);
      });
      if (Number.isFinite(score)) {
        const needle = element('i', 'spec-needle');
        needle.style.left = bounded(score) + '%';
        scale.append(needle);
      }
      panel.append(scale);
    }
    let summary;
    if (!data.valid) summary = '等待有效行情';
    else if (data.all_pass) summary = '当前确认条件全部达标';
    else if (level === 'CALM') summary = '当前低于警戒级别';
    else if (key === 'despair') {
      const volume = data.conditions?.find(c => c.key === 'vol_drought' && c.status === 'fail');
      summary = volume ? `缩量观察中 · 成交量分位 ${volume.value_text}（需 ${volume.required_text}）` : '缩量观察中，当前尚未全确认';
    } else summary = '急跌观察中，当前尚未全确认';
    panel.append(element('p', 'cn-round-summary', summary));
    const details = element('dl', 'cn-round-details');
    if (round?.active) {
      addDetail(details, '本轮首次预警', round.start_date || '待核对');
      if (round.confirmed_date) addDetail(details, '首次全确认', round.confirmed_date);
    } else {
      addDetail(details, '预警轮次', round ? '暂无进行中的轮次' : '轮次待同步');
    }
    panel.append(details);
    return panel;
  }

  // ---------- 第 2 屏：A 股双向人性钟摆与散户镜像 ----------
  function renderCnPendulum(ds) {
    const hp = ds?.human_pendulum;
    const gaugeEl = byId('cnHpGaugeBox');
    if (!gaugeEl) return;
    const infPill = byId('cnHpInflectionPill');
    if (!hp || hp.insufficient_data || !isNum(hp.pendulum_score)) {
      infPill.textContent = hp?.zone_tag || '行情待同步';
      infPill.className = 'level-pill pill-proxy';
      gaugeEl.innerHTML = '<p class="tile-note">等待有效 A 股行情数据后生成人性钟摆。</p>';
      for (const id of ['cnHpPersonaBadge', 'cnHpWsBadge']) {
        byId(id).textContent = '待数据';
        byId(id).className = 'level-pill pill-proxy';
      }
      byId('cnHpPersonaViz').replaceChildren();
      byId('cnHpWsViz').replaceChildren();
      byId('cnHpMonologueBox').replaceChildren();
      return;
    }

    infPill.textContent = hp.inflection_tag || hp.zone_tag;
    infPill.className = `level-pill ${hp.inflection_tone === 'calm' ? 'pill-calm' : hp.inflection_tone === 'panic' ? 'pill-panic' : hp.inflection_tone === 'warning' ? 'pill-warning' : 'pill-proxy'}`;

    const toPct = v => clamp((Number(v) + 100) / 200) * 100;
    const mainP = toPct(hp.pendulum_score);
    const edge = mainP < 24 ? ' edge-l' : mainP > 76 ? ' edge-r' : '';
    const mainTone = hp.pendulum_score <= -45 || hp.pendulum_score >= 55 ? 'num-neg' : '';
    const smDot = isNum(hp.smallcap_pendulum)
      ? `<span class="hp-split-dot hp-dot-chip" style="left:${toPct(hp.smallcap_pendulum).toFixed(1)}%" title="中证1000/小盘端 ${signed(hp.smallcap_pendulum, 1)}"></span>` : '';
    const wtDot = isNum(hp.weight_pendulum)
      ? `<span class="hp-split-dot hp-dot-broad" style="left:${toPct(hp.weight_pendulum).toFixed(1)}%" title="沪深300/红利权重端 ${signed(hp.weight_pendulum, 1)}"></span>` : '';

    gaugeEl.innerHTML = `<div class="hp-gauge-wrap">
      <div class="hp-gauge-bar">
        <span class="hp-zone-despair"></span><span class="hp-zone-fear"></span><span class="hp-zone-mid"></span><span class="hp-zone-greed"></span><span class="hp-zone-mania"></span>
        <span class="hp-zero-axis"></span>${smDot}${wtDot}
        <span class="meter-marker" style="left:${mainP.toFixed(1)}%"><span class="meter-marker-label${edge} ${mainTone}">${signed(hp.pendulum_score, 1)}（${esc(hp.zone_tag)}）</span></span>
      </div>
      <div class="meter-ticks">
        <span class="meter-tick tick-first" style="left:0%">-100<em class="tick-word"> 极致绝望</em></span>
        <span class="meter-tick" style="left:25%">-50<em class="tick-word"> 恐慌</em></span>
        <span class="meter-tick" style="left:50%">0<em class="tick-word"> 分歧</em></span>
        <span class="meter-tick" style="left:75%">+50<em class="tick-word"> 乐观</em></span>
        <span class="meter-tick tick-last" style="left:100%">+100<em class="tick-word"> 极致亢奋</em></span>
      </div>
      <div class="hp-split-legend">
        <span><i class="sw-line-soxx"></i>中证1000 / 小盘端 <strong>${signed(hp.smallcap_pendulum, 1)}</strong></span>
        <span><i class="sw-line-aapl"></i>沪深300 / 红利权重端 <strong>${signed(hp.weight_pendulum, 1)}</strong></span>
        <span>黑色竖标为全市场综合钟摆读数</span>
      </div>
    </div>`;

    const persona = hp.persona || {};
    const pBadge = byId('cnHpPersonaBadge');
    pBadge.textContent = `当前心理：${persona.cycle_label || '--'}`;
    pBadge.className = `level-pill ${hp.pendulum_score <= -45 || hp.pendulum_score >= 55 ? 'pill-panic' : 'pill-warning'}`;
    const pressRows = (persona.pressures || []).map(pr => pctRow(pr.label, pr.score, 65, pr.tone)).join('');
    byId('cnHpPersonaViz').innerHTML = vizBlock('四维心理压力', '刻线 65 过载', pressRows);

    const ws = hp.wall_street || {};
    const wsBadge = byId('cnHpWsBadge');
    wsBadge.textContent = ws.mechanism_tag || '监测中';
    wsBadge.className = `level-pill ${ws.mechanism_tag?.includes('撕裂') || ws.mechanism_tag?.includes('派发') ? 'pill-warning' : ws.mechanism_tag?.includes('贴水') ? 'pill-panic' : 'pill-calm'}`;
    const dimRows = (hp.dimensions || []).map(d => divergeRow(d.label, d.score, 100, signed(d.score, 0))).join('');
    byId('cnHpWsViz').innerHTML = vizBlock('钟摆四维拆解', '左绝望 · 右亢奋', dimRows);

    const chips = (persona.traps || []).map(t => `<span class="trap-chip">${esc(t)}</span>`).join('');
    byId('cnHpMonologueBox').innerHTML =
      `<div class="persona-quote">${esc(persona.monologue || '')}</div>` +
      `<div class="trap-chips">${chips}</div>` +
      `<p class="persona-broad-note">${esc(persona.weight_holder_view || '')}</p>`;
  }

  // ---------- 第 3 屏：修复与共振中枢 ----------
  function renderCnCurveSvg(curve) {
    if (!curve || curve.length < 5) return '<p class="tile-note">近 60 日三线回撤曲线后台同步中…</p>';
    const W = 360, H = 180, pl = 38, pr = 14, pt = 14, pb = 26;
    const vals = [];
    curve.forEach(d => {
      if (isNum(d.hs300_dd)) vals.push(d.hs300_dd);
      if (isNum(d.div_dd)) vals.push(d.div_dd);
      if (isNum(d.zz1000_dd)) vals.push(d.zz1000_dd);
    });
    const minV = Math.min(-18, Math.floor((Math.min(...vals) - 4) / 10) * 10);
    const x = i => pl + (i / (curve.length - 1)) * (W - pl - pr);
    const y = v => pt + ((0 - Math.min(0, Math.max(minV, v))) / (0 - minV)) * (H - pt - pb);
    const pathFor = key => curve.reduce((acc, p, i) => isNum(p[key]) ? acc + `${acc ? 'L' : 'M'}${x(i).toFixed(1)},${y(p[key]).toFixed(1)} ` : acc, '');
    const ticks = [0, -12, Math.round(minV / 2), minV].filter((v, i, a) => v >= minV && a.indexOf(v) === i);
    const grid = ticks.map(tv => {
      const yy = y(tv).toFixed(1);
      return `<line class="${tv === -12 ? 'res-thr-line' : 'res-grid'}" x1="${pl}" x2="${W - pr}" y1="${yy}" y2="${yy}"/><text class="svg-axis" x="${pl - 6}" y="${(Number(yy) + 3).toFixed(1)}" text-anchor="end">${tv}%</text>`;
    }).join('');
    const xLabels = [0, Math.floor(curve.length / 2), curve.length - 1].map((idx, pos) =>
      `<text class="svg-axis" x="${x(idx).toFixed(1)}" y="${H - 6}" text-anchor="${pos === 0 ? 'start' : pos === 2 ? 'end' : 'middle'}">${esc(String(curve[idx].date).slice(5))}</text>`
    ).join('');
    const last = curve[curve.length - 1];
    return `<svg class="res-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="近 60 交易日沪深300、红利ETF 与中证1000 52周回撤曲线">
      ${grid}<path class="res-line-soxx" d="${pathFor('zz1000_dd')}"/><path class="res-line-spy" d="${pathFor('hs300_dd')}"/><path class="res-line-aapl" d="${pathFor('div_dd')}"/>${xLabels}
    </svg>
    <div class="res-legend">
      <span><i class="sw-line-aapl"></i>红利ETF <strong>${isNum(last.div_dd) ? last.div_dd.toFixed(1) + '%' : '--'}</strong></span>
      <span><i class="sw-line-spy"></i>沪深300 <strong>${isNum(last.hs300_dd) ? last.hs300_dd.toFixed(1) + '%' : '--'}</strong></span>
      <span><i class="sw-line-soxx"></i>中证1000 <strong>${isNum(last.zz1000_dd) ? last.zz1000_dd.toFixed(1) + '%' : '--'}</strong></span>
      <span>虚线：-12% 共振线</span>
    </div>`;
  }

  function renderCnResonance(ds) {
    const res = ds?.cn_resonance;
    const metaEl = byId('cnResonanceMeta');
    const stageBar = byId('cnResStageBar');
    const immEl = byId('cnImminentCatalyst');

    // 28 日催化日历与顶部临近提示
    const cal = ds?.catalysts;
    if (immEl) {
      if (cal?.imminent) {
        immEl.hidden = false;
        immEl.className = `imminent-pill${cal.imminent.days_left <= 1 ? ' is-urgent' : ''}`;
        immEl.textContent = `临近催化：${cal.imminent.title}（${cal.imminent.countdown}）`;
      } else {
        immEl.hidden = true;
      }
    }
    const catBox = byId('cnCatalystStrip');
    catBox?.replaceChildren();
    if (catBox && cal?.events?.length) {
      catBox.innerHTML = `<div class="viz-head"><span class="viz-title">未来 28 日 A 股催化窗口</span><span class="viz-note">交割 · 政策 · 财报</span></div>` +
        cal.events.slice(0, 4).map(e => `<div class="cn-cat-row"><span><strong>${esc(e.title)}</strong> · ${esc(e.date.slice(5))}</span><span class="cn-cat-cd${e.impact === 'high' ? ' is-high' : ''}">${esc(e.countdown)}</span></div>`).join('');
    }

    if (!res || res.insufficient_data) {
      metaEl.textContent = ds?.updating ? '压舱石后台拉取中…' : '权重共振待同步';
      stageBar.innerHTML = '';
      byId('cnFortressStatus').textContent = '待数据';
      byId('cnFortressStatus').className = 'level-pill pill-proxy';
      byId('cnFortressSummary').replaceChildren();
      byId('cnCurveNote').textContent = '待数据';
      byId('cnFortressViz').innerHTML = '<p class="tile-note">6 大权重压舱石日线后台同步中，约 10 秒后自动刷新。</p>';
      byId('cnCurveViz').innerHTML = '';
      return;
    }

    const coverage = res.coverage ?? res.leaders?.length ?? 0;
    const freshness = ds.stale ? `上次有效 ${ds.updated_at?.slice(5, 16) || ""}${ds.updating ? " · 刷新中" : " · 待更新"} · ` : "";
    metaEl.textContent = `${freshness}${res.stage_tag} · 覆盖 ${coverage}/${res.total_leaders} · 压舱石破位 ${res.broken_count}/${coverage}`;
    const stages = [
      { id: 1, num: '阶段 01', title: '分化背离期（小盘单边承压）', desc: '中证1000 率先深跌，但沪深300 未深破、红利与大行权重仍抗跌护盘。', tone: 'stage-warn' },
      { id: 2, num: '阶段 02', title: '权重松动传导期', desc: '半数核心权重转弱或破 200 日线，调整向沪深300 与宽基传导。', tone: 'stage-warn' },
      { id: 3, num: '阶段 03', title: '大小盘全面共振出清期', desc: '沪深300 达标且红利/核心压舱石同步补跌破位，全市场无差别出清。', tone: 'stage-panic' },
    ].map(st => ({ ...st, active: res.stage === st.id, done: res.stage > st.id }));
    const activeIdx = stages.findIndex(st => st.active);
    const current = activeIdx >= 0
      ? stages[activeIdx]
      : { num: '阶段 00', title: '常态平稳期（无共振警报）', desc: '两指数与已有覆盖的权重数据尚未触发共振门槛。', tone: 'stage-calm' };
    stageBar.innerHTML = stagePeekHtml({ items: stages, current, activeIdx, cols: 3 });

    const fPill = byId('cnFortressStatus');
    fPill.textContent = `${ds.stale ? "上次" : ""}破位 ${res.broken_count}/${coverage}`;
    fPill.className = `level-pill ${res.stage >= 3 ? 'pill-panic' : res.stage >= 1 ? 'pill-warning' : 'pill-calm'}`;
    byId('cnFortressSummary').textContent = res.summary || '';

    const rows = (res.leaders || []).map(l => {
      const ddAbs = Math.abs(l.dd_52w_pct || 0);
      const wPct = Math.min(100, (ddAbs / 35) * 100);
      const fillCls = l.broken ? 'dd-panic' : ddAbs >= 8 ? 'dd-warning' : 'dd-calm';
      const maCls = l.below_ma200 === true ? ' is-broken' : l.below_ma200 == null ? ' is-na' : '';
      const maTxt = l.below_ma200 === true ? '破 200日线' : l.below_ma200 == null ? 'MA200 待补' : `MA200 ${signed(l.vs_ma200_pct, 0, '%')}`;
      return `<div class="fortress-row">
        <div class="fortress-name"><span class="fortress-sym${l.is_anchor ? ' fortress-aapl' : ''}">${esc(l.symbol)}</span><span class="fortress-cn">${esc(l.name)}</span></div>
        <span class="dd-track" aria-hidden="true"><span class="dd-fill ${fillCls}" style="width:${wPct.toFixed(1)}%"></span><span class="dd-mark" style="left:34.3%" title="-12% 补跌参考线"></span></span>
        <span class="fortress-dd${l.broken ? ' num-neg' : ''}">${l.dd_52w_pct.toFixed(1)}%</span>
        <span class="fortress-ma${maCls}">${maTxt}</span>
      </div>`;
    }).join('');
    byId('cnFortressViz').innerHTML =
      vizBlock('6 大压舱石 52w 回撤（刻线 -12%）', '红利ETF 蓝色标注', rows) +
      vizBlock('大小盘劈叉核心读数', '相关性趋近 1.0 为全面共振', `<div class="stat-trio">
        <div class="stat-cell"><span class="fact-label">1000 / 300 劈叉差</span><strong class="${(res.divergence_gap_pct ?? 0) <= -10 ? 'num-neg' : ''}">${signed(res.divergence_gap_pct, 1, '%')}</strong></div>
        <div class="stat-cell"><span class="fact-label">20日权重相关性</span><strong>${isNum(res.avg_corr_20d) ? res.avg_corr_20d.toFixed(2) : '--'}</strong></div>
        <div class="stat-cell"><span class="fact-label">跌破 200 日线</span><strong>${res.below_ma200_count ?? "—"} / ${(res.leaders || []).filter(l => typeof l.below_ma200 === "boolean").length}</strong></div>
      </div>`);

    byId('cnCurveNote').textContent = isNum(res.div_dd_pct) && isNum(res.zz1000_dd_pct)
      ? `红利 ${res.div_dd_pct.toFixed(1)}% vs 1000 ${res.zz1000_dd_pct.toFixed(1)}%` : '52w 回撤对比';
    byId('cnCurveViz').innerHTML = vizBlock('近 60 交易日三线回撤轨迹', '同步下穿 -12% 虚线为全面共振', renderCnCurveSvg(res.resonance_curve_60d));
  }

  function renderConditions() {
    const box = byId('cnConditions');
    if (!box || !snapshot?.engines) return;
    const data = snapshot.engines[condEngine];
    const conditions = data.conditions || [];
    const pass = conditions.filter(c => c.status === 'pass').length;
    const progress = data.valid ? data.progress : null;
    const pct = Number.isFinite(progress) ? bounded(progress) : 0;
    const listHtml = conditions.map(c => {
      const ok = c.status === 'pass';
      const fillCls = ok ? 'cf-pass' : c.status === 'fail' ? 'cf-warn' : 'cf-wait';
      const w = ok ? 100 : c.status === 'unknown' ? 0 : 42;
      return `<div class="cn-cond-item">
        <div class="cn-cond-top">
          <span class="cn-cond-name"><span class="${ok ? 'filter-status-pass' : 'filter-status-wait'}">${statuses[c.status] || statuses.unknown}</span>${esc(c.label)}</span>
          <span class="cn-cond-vals"><strong>${esc(c.value_text)}</strong> / ${esc(c.required_text)}</span>
        </div>
        <div class="confirm-track"><div class="confirm-fill ${fillCls}" style="width:${w}%"></div><span class="confirm-target"></span></div>
      </div>`;
    }).join('');
    box.innerHTML = `<div class="cn-cond-head">
        <span class="tile-note">${engines[condEngine].name} · ${pass} / ${conditions.length} 项达标</span>
        <strong class="cn-cond-pct${condEngine === 'despair' ? ' is-despair' : ''}">${pctText(progress)}</strong>
      </div>
      <div class="meter-track"><div class="meter-fill" style="transform:scaleX(${(pct / 100).toFixed(3)})"></div><div class="meter-mark-80" title="80% 提醒线"></div></div>
      <div class="cn-cond-list">${listHtml}</div>`;
  }

  // ---------- 价格修复与候选修复 ----------
  const priceText = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  function watchCard(watch) {
    const card = element('div', 'cn-watch');
    card.dataset.trigger = watch.trigger_date || '';
    const head = element('div', 'cn-watch-heading');
    head.append(element('h3', '', (watch.trigger_date || '待核对') + ' 地量全确认'));
    const pending = watch.data_pending === true;
    let label = { watching: '等待价格修复', repaired: '价格已修复', expired: '观察已到期' }[watch.status] || '状态待核对';
    if (pending) label = watch.status === 'expired' ? '期满待核验' : '待补收盘数据';
    head.append(element('span', 'level-pill ' + (pending ? 'pill-warning' : watch.status === 'repaired' ? 'pill-calm' : 'pill-proxy'), label));
    card.append(head);
    const details = element('dl', 'cn-round-details');
    if (Number.isInteger(watch.elapsed_sessions)) addDetail(details, '窗口已过', watch.elapsed_sessions + ' / 40 交易日');
    if (watch.checked_through) addDetail(details, '核验至', watch.checked_through);
    if (watch.status === 'repaired' && watch.repair_date) addDetail(details, '首次修复', watch.repair_date);
    if (details.children.length) card.append(details);
    const prices = element('div', 'cn-repair-prices');
    for (const [key, name] of [['hs300', '沪深 300'], ['zz1000', '中证 1000']]) {
      const values = watch.indices?.[key];
      if (!watch.checked_through || !Number.isFinite(values?.close) || !Number.isFinite(values?.ma20)) continue;
      const row = element('div', 'cn-repair-index');
      row.append(element('strong', '', name), element('span', '', '收 ' + priceText.format(values.close)),
        element('span', '', 'MA20 ' + priceText.format(values.ma20)));
      prices.append(row);
    }
    if (prices.children.length) card.append(prices);
    return card;
  }

  function renderRepair(rounds) {
    const fallback = rounds?.repair;
    const windows = Array.isArray(rounds?.watches) ? rounds.watches : (fallback?.status === 'watching' || fallback?.data_pending ? [fallback] : []);
    const completed = rounds?.last_completed_watch || (fallback && !fallback.data_pending && ['repaired', 'expired'].includes(fallback.status) ? fallback : null);
    const verified = Array.isArray(rounds?.watches) || Boolean(fallback);
    byId('cnWatchList').replaceChildren(...windows.map(w => { const li = element('li'); li.append(watchCard(w)); return li; }));
    const stPill = byId('cnRepairState');
    stPill.textContent = windows.length ? `${windows.length} 个观察窗跟踪中` : !verified ? '轮次待同步' : completed ? '当前无跟踪窗口' : '等待地量全确认';
    stPill.className = `level-pill ${windows.length ? 'pill-warning' : 'pill-proxy'}`;
    const history = byId('cnWatchHistory');
    history.hidden = !completed;
    byId('cnLastCompletedWatch').replaceChildren(...(completed ? [watchCard(completed)] : []));
    if (completed) {
      history.querySelector('summary').textContent = `最近结束的观察窗 · ${completed.trigger_date} · ${completed.status === 'repaired' ? '已修复' : '已到期'}`;
    }
  }

  function renderCandidate(panel) {
    const tracking = byId('cnCandidateTracking'), marks = byId('cnCandidateMarks');
    const history = byId('cnCandidateHistory'), status = byId('cnCandidateStatus');
    if (!tracking || !marks || !history || !status) return;
    tracking.replaceChildren();
    marks.replaceChildren();
    history.hidden = !panel?.marks?.length;
    if (!panel) { status.textContent = '候选记录待同步'; return; }
    status.textContent = `核验至 ${panel.close_through || '—'} · ${panel.tracking.length ? panel.tracking.length + ' 轮待标记' : '无待标记轮次'}`;
    for (const r of panel.tracking) {
      const row = element('li', 'cn-watch');
      row.append(element('h3', 'cn-watch-note', r.round_start + ' 地量风险轮 · 尚未标记'));
      tracking.append(row);
    }
    const reasons = { stable: '均线企稳', formal: '正式修复先到', both: '两项同日满足' };
    for (const mark of panel.marks) {
      const row = element('li', 'cn-watch');
      const head = element('div', 'cn-watch-heading');
      head.append(element('h3', '', mark.date), element('span', 'level-pill pill-proxy', mark.origin === 'replay' ? '历史回放' : '收盘跟踪'));
      row.append(head);
      for (const r of mark.rounds) {
        const info = element('dl', 'cn-round-details');
        addDetail(info, '风险轮', r.round_start);
        addDetail(info, '触发方式', reasons[r.via] || '待核验');
        row.append(info);
      }
      marks.append(row);
    }
    if (panel.marks.length) {
      byId('cnCandidateHistoryTitle').textContent = `查看 ${panel.marks.length} 个历史候选标记 · 最近 ${panel.marks[0].date}`;
    }
  }

  // ---------- 本地提醒投递 ----------
  const channelNames = { desktop: '桌面', bark: 'Bark', telegram: 'Telegram', feishu: '飞书', mobile_config: '手机配置' };
  const deliveryNames = { pending: '待提交', sending: '提交中', retry: '待重试', unknown: '送达未知', submitted: '已提交' };
  function renderDelivery(delivery, legacy) {
    const status = byId('cnDeliveryStatus'), list = byId('cnDeliveryEvents'), last = byId('cnLastAlert');
    const pending = Array.isArray(delivery?.outstanding) ? delivery.outstanding : [];
    const latest = delivery?.recent?.[0];
    const events = [...pending];
    if (latest && !events.some(e => e.id === latest.id)) events.push(latest);
    const loadingError = delivery?.unavailable || !delivery;
    status.textContent = loadingError ? '待同步' : delivery.unknown_count > 0 ? `${delivery.unknown_count} 项未知` : pending.length ? `${pending.length} 条待处理` : events.length ? '正常' : '暂无记录';
    status.dataset.attention = String(loadingError || pending.length > 0 || (delivery?.unknown_count || 0) > 0);
    list.replaceChildren(...events.map(ev => {
      const item = element('li', 'cn-event');
      item.append(element('h3', '', ev.title || 'A 股提醒'));
      const channels = element('ul', 'cn-channel-list');
      for (const ch of ev.channels || []) {
        const row = element('li', 'cn-channel');
        row.dataset.status = ch.status;
        row.append(element('strong', '', channelNames[ch.name] || ch.name || '渠道'), element('span', '', deliveryNames[ch.status] || '待核对'));
        channels.append(row);
      }
      item.append(channels);
      return item;
    }));
    last.hidden = !legacy || events.length > 0;
    last.textContent = last.hidden ? '' : `历史提醒 ${legacy.time} · ${legacy.label}`;
  }

  // ---------- A 股真实筹码与离岸人民币宏观压舱 ----------
  function renderCnChipsMacro(cm) {
    const grid = byId('cnChipsMacroGrid');
    const meta = byId('cnChipsMacroMeta');
    if (!grid) return;
    if (!cm || !cm.available_count) {
      grid.innerHTML = `<p class="cn-module-note">筹码与宏观压舱数据同步中…</p>`;
      return;
    }
    const cells = [];
    if (cm.margin) {
      const m = cm.margin;
      const n1 = Number.isFinite(m.net_buy_1d_yi) ? `${m.net_buy_1d_yi >= 0 ? '+' : ''}${m.net_buy_1d_yi.toFixed(0)}亿` : '--';
      const pct = Number.isFinite(m.margin_pct_float) ? `占流通 ${m.margin_pct_float.toFixed(2)}%` : '';
      cells.push(`<div class="stat-cell"><span class="fact-label">两融余额 · ${esc(m.status_tag || '')}</span><strong>${m.margin_balance_trillion.toFixed(2)}万亿</strong><span class="fact-sub">日净买 ${n1} · ${pct}</span></div>`);
    }
    if (cm.etf_flows) {
      const ef = cm.etf_flows;
      const tot = Number.isFinite(ef.total_net_flow_yi) ? `${ef.total_net_flow_yi >= 0 ? '+' : ''}${ef.total_net_flow_yi.toFixed(1)}亿` : '--';
      const cls = ef.total_net_flow_yi >= 30 ? 'num-pos' : ef.total_net_flow_yi <= -30 ? 'num-neg' : '';
      cells.push(`<div class="stat-cell"><span class="fact-label">核心宽基 ETF 净申赎</span><strong class="${cls}">${tot}</strong><span class="fact-sub">${esc(ef.status_tag || '')} (${esc((ef.date || '').slice(5))})</span></div>`);
    }
    if (cm.limits) {
      const lm = cm.limits;
      const cls = lm.limit_down_count >= 60 ? 'num-neg' : lm.limit_up_count >= 140 ? 'num-pos' : '';
      cells.push(`<div class="stat-cell"><span class="fact-label">涨停 / 跌停 · 连板高度</span><strong class="${cls}">${lm.limit_up_count} / ${lm.limit_down_count}</strong><span class="fact-sub">最高 ${lm.max_consecutive_boards} 板 · ${esc(lm.status_tag || '')}</span></div>`);
    }
    if (cm.usdcnh) {
      const fx = cm.usdcnh;
      const c20 = Number.isFinite(fx.chg_20d_pct) ? `20日 ${fx.chg_20d_pct >= 0 ? '+' : ''}${fx.chg_20d_pct.toFixed(2)}%` : '';
      const cls = fx.last >= 7.28 ? 'num-neg' : '';
      cells.push(`<div class="stat-cell"><span class="fact-label">离岸人民币 USD/CNH</span><strong class="${cls}">${fx.last.toFixed(4)}</strong><span class="fact-sub">${esc(fx.status_tag || '')}${c20 ? ' · ' + c20 : ''}</span></div>`);
    }
    if (meta) meta.textContent = `上交所 / 东财 / 离岸外汇 · ${cm.updated_at ? cm.updated_at.slice(5, 16) : ''}`;
    grid.innerHTML = cells.join('') || `<p class="cn-module-note">筹码与宏观压舱数据待同步</p>`;
  }

  // ---------- 第 4 屏：因子贡献堆叠条 + 明细 ----------
  function renderDrivers() {
    const container = byId('cnDrivers');
    const stackEl = byId('cnDriverStack');
    const group = snapshot?.contributions?.[driverEngine];
    container.replaceChildren();
    if (!group?.factors?.length) {
      if (stackEl) stackEl.replaceChildren();
      container.append(element('p', 'cn-module-note', group?.unavailable || '等待可核对的因子数据。'));
      return;
    }
    const measured = group.factors.filter(f => Number.isFinite(f.points));
    const first = measured[0];

    if (stackEl) {
      const segs = measured.filter(f => f.points > 0).map((f, i) => {
        const cls = i === 0 ? 'cseg-panic' : i === 1 ? 'cseg-warn' : i === 2 ? 'cseg-blue' : 'cseg-calm';
        return `<span class="contrib-seg ${cls}" style="width:${Math.min(100, f.points).toFixed(2)}%" title="${esc(f.label)} +${f.points.toFixed(1)}"></span>`;
      }).join('');
      const legend = measured.map((f, i) => {
        const cls = i === 0 ? 'cseg-panic' : i === 1 ? 'cseg-warn' : i === 2 ? 'cseg-blue' : 'cseg-calm';
        return `<span class="contrib-item"><i class="contrib-dot ${cls}"></i>${esc(f.label)} <strong>+${f.points.toFixed(1)}</strong></span>`;
      }).join('');
      stackEl.innerHTML = `<div class="contrib-head"><span class="viz-title">${engines[driverEngine].name} · 因子贡献堆叠条</span><span class="viz-note">合计 ${scoreText(group.total)} / 100 分</span></div><div class="contrib-track">${segs}</div><div class="contrib-legend">${legend}</div>`;
    }

    const head = element('div', 'cn-driver-head');
    head.append(element('h3', '', first?.points > 0 ? first.label + '贡献最高' : '本次各项贡献均为零'),
      element('span', '', `${measured.length} / ${group.factors.length} 项有数据`));
    container.append(head);
    const list = element('ul', 'cn-driver-list');
    const max = Math.max(10, Math.ceil((first?.points || 0) / 10) * 10);
    for (const f of group.factors) {
      const li = element('li', 'cn-driver-row');
      const track = element('div', 'cn-driver-track');
      const available = Number.isFinite(f.points);
      if (available) {
        const fill = element('span', 'cn-driver-bar');
        fill.style.width = (100 * f.points / max) + '%';
        track.append(fill);
      } else li.classList.add('is-missing');
      li.append(element('span', 'cn-driver-name', f.label), track, element('strong', '', available ? f.points.toFixed(2) + ' 分' : '缺数据'));
      list.append(li);
    }
    container.append(list);
    if (group.cap_reason) {
      container.append(element('p', 'cn-module-note', `门禁提示：${group.cap_reason}，封顶后 ${scoreText(group.total)} 分。`));
    }
    container.dataset.engine = driverEngine;
  }

  // ---------- 第 5 屏 Tab 4：A 股双引擎压力测试沙盘 ----------
  const CN_SLIDERS = [
    { key: 'zz1000_dd', label: '中证 1000 回撤', min: -50, max: 0, step: 0.5, fmt: v => `${v.toFixed(1)}%` },
    { key: 'hs300_dd', label: '沪深 300 回撤', min: -40, max: 0, step: 0.5, fmt: v => `${v.toFixed(1)}%` },
    { key: 'qvix', label: '期权隐波 QVIX', min: 0, max: 60, step: 0.1 },
    { key: 'rv20', label: '20 日实现波动率', min: 0, max: 60, step: 0.1 },
    { key: 'im_basis_ann_pct', label: 'IM 年化基差', min: -40, max: 10, step: 0.1 },
    { key: 'sse_pcr', label: '期权 PCR', min: 0, max: 2, step: 0.01, fmt: v => v.toFixed(2) },
    { key: 'vol_drought_pctile', label: '成交量 1 年分位', min: 0, max: 100, step: 0.1 },
    { key: 'erp', label: '沪深 300 ERP', min: 0, max: 10, step: 0.1 },
    { key: 'new_low_pct', label: '三大指数样本 60 日新低占比', min: 0, max: 100, step: 0.1 },
  ];
  const scaleFor = key => ['zz1000_dd', 'hs300_dd', 'new_low_pct'].includes(key) ? 100 : 1;
  const CN_PRESETS = {
    feb2024: { zz1000_dd: -38.5, hs300_dd: -24.5, qvix: 36, im_basis_ann_pct: -31, sse_pcr: 1.32, vol_drought_pctile: 58, erp: 6.4 },
    sep2024: { zz1000_dd: -33, hs300_dd: -23.5, qvix: 16.5, im_basis_ann_pct: -11.5, sse_pcr: 0.96, vol_drought_pctile: 6, erp: 6.6 },
    oct2018: { zz1000_dd: -44, hs300_dd: -29, qvix: 32, sse_pcr: 1.18, vol_drought_pctile: 11, erp: 6.9 },
  };
  let scenarioTimer, scenarioRequest, scenarioRevision = 0, scenarioBase = 'live';

  function cnLiveSimDefaults(snap) {
    const displayed = new Map((snap?.factors || []).map(f => [f.key, f.value]));
    return Object.fromEntries(CN_SLIDERS.map(({key}) => {
      const raw = snap?.sandbox_inputs?.[key];
      const value = snap?.sandbox_inputs ? (Number.isFinite(raw) ? raw * scaleFor(key) : null) : displayed.get(key);
      return [key, Number.isFinite(value) ? value : null];
    }));
  }

  function showCnSimulation(result, note) {
    for (const [key, id] of [['stampede', 'cnSimStampede'], ['despair', 'cnSimDespair']]) {
      const data = result?.[key];
      const valid = data?.valid && Number.isFinite(data.score);
      const level = valid && levels[data.level] ? data.level : 'UNKNOWN';
      byId(id).textContent = valid ? scoreText(data.score) : '—';
      const badge = byId(id + 'Pill');
      badge.textContent = level === 'UNKNOWN' ? '待数据' : level;
      badge.className = 'level-pill pill-' + (level === 'UNKNOWN' ? 'proxy' : level.toLowerCase());
    }
    if (result) {
      const gate = result.single_day;
      note += gate == null ? ' 地量单日条件缺数据。' : gate ? ' 地量单日条件达标。' : ' 地量单日条件未同时达标。';
      if (result.despair.cap_reason) note += ' ' + result.despair.cap_reason + '，封顶 ' + scoreText(result.despair.score) + ' 分。';
    }
    byId('cnSimNote').textContent = note;
  }

  function evaluateCnSandbox() {
    const revision = ++scenarioRevision;
    clearTimeout(scenarioTimer);
    scenarioRequest?.abort();
    if (simPreset === 'live') {
      const engines = snapshot?.engines;
      if (!engines) { showCnSimulation(null, '等待实盘快照。'); return; }
      const gates = (engines.despair.conditions || []).filter(c => ['peak_score', 'vol_drought', 'erp'].includes(c.key));
      const single = gates.length === 3 && gates.every(g => g.status !== 'unknown') ? gates.every(g => g.status === 'pass') : null;
      showCnSimulation({...engines, despair: {...engines.despair, cap_reason: snapshot.contributions?.despair?.cap_reason}, single_day: single}, '当前实盘采样。');
      return;
    }
    const params = new URLSearchParams();
    for (const {key} of CN_SLIDERS) {
      if (Number.isFinite(simValues[key])) params.set(key, simValues[key] / scaleFor(key));
    }
    if (scenarioBase === 'live') {
      for (const key of Object.keys(engines)) {
        if (snapshot?.engines?.[key]?.level) params.set('prev_' + key, snapshot.engines[key].level);
      }
    }
    const note = scenarioBase === 'live' ? '从实盘等级推演下一次采样。' :
      '历史背景情景假设，按单次输入分级。' + (scenarioBase === 'oct2018' ? '2018 年 IM 尚未上市。' : '');
    showCnSimulation(null, '正在测算…');
    scenarioTimer = setTimeout(async () => {
      const request = new AbortController();
      scenarioRequest = request;
      try {
        const res = await fetch('/api/cn/simulate?' + params, {signal: request.signal});
        if (!res.ok) throw new Error('simulation');
        const result = await res.json();
        if (revision === scenarioRevision) showCnSimulation(result, note);
      } catch {
        if (revision === scenarioRevision) showCnSimulation(null, '本次测算不可用，请重新选择情景或调整输入。');
      }
    }, 120);
  }

  function renderCnSandbox() {
    const box = byId('cnSlidersList');
    if (!box || !simValues) return;
    box.innerHTML = CN_SLIDERS.map(s => {
      const value = simValues[s.key], available = Number.isFinite(value);
      const fmt = s.fmt || (v => v.toFixed(1) + '%');
      const disabled = scenarioBase === 'oct2018' && s.key === 'im_basis_ann_pct';
      const label = available ? fmt(value) : disabled ? '未上市' : '缺数据';
      return `<div class="slider-row">
        <label class="slider-label" for="cn_inp_${s.key}">${s.label}</label>
        <input id="cn_inp_${s.key}" type="range" min="${available ? Math.min(s.min, value) : s.min}" max="${available ? Math.max(s.max, value) : s.max}" step="${s.step}" value="${available ? value : (s.min + s.max) / 2}" data-cn-skey="${s.key}" aria-valuetext="${label}" ${disabled ? 'disabled' : ''} />
        <span class="slider-val" id="cn_sval_${s.key}">${label}</span>
      </div>`;
    }).join('');
    box.querySelectorAll('input[type="range"]').forEach(inp => {
      inp.addEventListener('input', () => {
        const spec = CN_SLIDERS.find(s => s.key === inp.dataset.cnSkey), value = Number(inp.value);
        simPreset = 'custom';
        simValues[spec.key] = value;
        const label = spec.fmt ? spec.fmt(value) : value.toFixed(1) + '%';
        byId('cn_sval_' + spec.key).textContent = label;
        inp.setAttribute('aria-valuetext', label);
        document.querySelectorAll('#cnPresetBar .preset-pill').forEach(b => b.classList.remove('active'));
        evaluateCnSandbox();
      });
    });
    evaluateCnSandbox();
  }

  // ---------- 主渲染入口 ----------
  function render(snap) {
    byId('cnSession').textContent = snap.session.label;
    byId('cnDate').textContent = '交易日 ' + (snap.market_date || '—');
    byId('cnAsOf').textContent = '采样 ' + (snap.as_of ? snap.as_of.slice(11) : '—');
    const thresholds = snap.thresholds;
    const pulse = snap.deep_sentiment?.intraday_pulse;
    const pulseEl = byId('cnPulseBanner');
    if (pulseEl) {
      if (pulse?.active) {
        pulseEl.hidden = false;
        pulseEl.classList.toggle('is-squeeze', pulse.level === 'squeeze');
        const pTag = byId('cnPulseTag');
        pTag.textContent = pulse.tag || '盘中异动';
        pTag.className = `level-pill ${pulse.level === 'squeeze' ? 'pill-panic' : 'pill-warning'}`;
        byId('cnPulseText').textContent = pulse.summary || '';
      } else {
        pulseEl.hidden = true;
      }
    }
    byId('cnScores').replaceChildren(...Object.keys(engines).map(key => scorePanel(key, snap.engines[key], thresholds, snap.rounds?.engines?.[key])));
    byId('cnThresholds').textContent = `分级线 ${thresholds.warning} 警戒 · ${thresholds.panic} 恐慌 · ${thresholds.extreme} 极端（降级缓冲 ${thresholds.hysteresis} 分）`;

    renderCnPendulum(snap.deep_sentiment);
    renderCnResonance(snap.deep_sentiment);
    renderCnChipsMacro(snap.deep_sentiment?.chips_macro);
    renderConditions();
    renderRepair(snap.rounds);
    renderCandidate(snap.candidate_repairs);

    const factors = new Map(snap.factors.map(f => [f.key, f]));
    const cm = snap.deep_sentiment?.chips_macro || {};
    const hsDd = factors.get('hs300_dd')?.value_text || '—';
    const zzDd = factors.get('zz1000_dd')?.value_text || '—';
    const volVal = factors.get(snap.vol_source?.toLowerCase())?.value_text || '—';
    const droughtVal = factors.get('vol_drought_pctile')?.value_text || '—';
    const etfVal = cm.etf_flows && Number.isFinite(cm.etf_flows.total_net_flow_yi)
      ? `${cm.etf_flows.total_net_flow_yi >= 0 ? '+' : ''}${cm.etf_flows.total_net_flow_yi.toFixed(1)}亿`
      : null;
    const limVal = cm.limits ? `涨停 ${cm.limits.limit_up_count} / 跌停 ${cm.limits.limit_down_count}` : null;
    const fxSub = cm.usdcnh ? `汇率 ${cm.usdcnh.last.toFixed(4)}` : '';
    const mgSub = cm.margin && Number.isFinite(cm.margin.net_buy_1d_yi)
      ? `两融日净买 ${cm.margin.net_buy_1d_yi >= 0 ? '+' : ''}${cm.margin.net_buy_1d_yi.toFixed(0)}亿`
      : '';
    const heroCells = [
      ['沪深 300 / 中证 1000 回撤', `${hsDd} / ${zzDd}`, '距 52 周最高点'],
      ['隐波 / 成交量分位', `${volVal} · ${droughtVal}`, snap.vol_source === 'QVIX' ? '期权隐波 + 5日均量分位' : '实现波代理 + 5日均量分位'],
      etfVal
        ? ['核心宽基 ETF 净申赎', etfVal, `${cm.etf_flows.status_tag || '上交所官方'} · ${mgSub}`]
        : ['急跌波动率指标', volVal, '期权隐波 / 实现波'],
      limVal
        ? ['涨跌停广度与离岸汇率', limVal, `最高 ${cm.limits.max_consecutive_boards} 板 · ${fxSub}`]
        : ['成交量分位', droughtVal, '近 5 日均量 1 年分位'],
    ];
    byId('cnHighlights').replaceChildren(...heroCells.map(([label, val, note]) => {
      const item = element('div', 'hero-fact');
      item.append(element('span', 'fact-label', label), element('strong', 'fact-value', val), element('span', 'fact-sub', note));
      return item;
    }));
    byId('cnFactors').replaceChildren(...snap.factors.map(factor => {
      const row = element('tr');
      const label = element('th', '', factor.label); label.scope = 'row';
      row.append(label, element('td', '', factor.value_text), element('td', '', factor.detail || '—'));
      return row;
    }));

    const link = byId('cnExport');
    link.hidden = snap.downloads.excel !== '/api/cn/download/excel';
    if (link.hidden) link.removeAttribute('href'); else link.href = snap.downloads.excel;
    renderDelivery(snap.delivery, snap.last_alert);
    renderDrivers();
    if (simPreset === 'live' || !simValues) {
      simValues = cnLiveSimDefaults(snap);
      renderCnSandbox();
    }
    const degraded = Object.values(snap.engines).some(engine => !engine.valid);
    setStatus(snap.freshness.label, degraded || ['stale', 'empty', 'calendar_unknown'].includes(snap.freshness.state));
    configureChart();
  }

  function setStatus(message, alert) {
    const status = byId('cnStatus');
    status.textContent = message;
    status.dataset.alert = String(alert);
    const flag = byId('cnDataFlag');
    flag.hidden = !alert;
    if (alert) flag.textContent = message;
  }

  // ---------- 双引擎评分走势 Canvas ----------
  function sourceChanged(i) {
    const before = points[i - 1]?.vol_source, after = points[i]?.vol_source;
    return before && after && before !== after;
  }
  function configureChart(keepSelection = true) {
    const previous = keepSelection && selected < points.length - 1 ? points[selected]?.time : null;
    points = snapshot?.history?.[period] || [];
    const oldIndex = previous ? points.findIndex(p => p.time === previous) : -1;
    selected = oldIndex >= 0 ? oldIndex : Math.max(0, points.length - 1);
    range.max = String(Math.max(0, points.length - 1));
    range.disabled = points.length < 2;
    byId('cnChartPeriod').textContent = !points.length ? '此区间暂无实盘记录。' : period === 'intraday'
      ? `${points[0].time.slice(0, 10)} · ${points.length} 次盘中采样`
      : `${points[0].time} 至 ${points[points.length - 1].time} · ${points.length} 个交易日`;
    const changes = [];
    if (period === 'intraday') {
      for (let i = 1; i < points.length; i++) {
        if (sourceChanged(i)) changes.push(`${points[i].time.slice(11, 16)} 由 ${points[i - 1].vol_source} 切为 ${points[i].vol_source}`);
      }
    }
    const changeNote = byId('cnSourceChange');
    changeNote.hidden = !changes.length;
    changeNote.textContent = changes.length ? '急跌波动率来源：' + changes.join('，') : '';
    renderChart();
  }

  function renderChart() {
    const point = points[selected];
    byId('cnPointTime').textContent = point?.time || '—';
    byId('cnPointA').textContent = scoreText(point?.stampede);
    byId('cnPointB').textContent = scoreText(point?.despair);
    range.value = String(selected);
    const width = chart.clientWidth, height = chart.clientHeight;
    if (width < 2 || height < 2) return;
    const ctx = chart.getContext('2d');
    if (!ctx) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    const pw = Math.round(width * dpr), ph = Math.round(height * dpr);
    if (chart.width !== pw || chart.height !== ph) { chart.width = pw; chart.height = ph; }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const values = points.flatMap(p => [p.stampede, p.despair]).filter(Number.isFinite);
    byId('cnChartEmpty').hidden = values.length > 0;
    positions = [];
    if (!values.length) return;

    const x0 = 30, x1 = width - 9, y0 = 12, y1 = height - 28;
    const min = Math.min(...values), max = Math.max(...values);
    const step = Math.max(5, Math.ceil((max - min + 4) / 20) * 5);
    const lower = Math.max(0, Math.floor((min - 2) / step) * step);
    const upper = Math.min(100, Math.ceil((max + 2) / step) * step);
    const y = v => y1 - (v - lower) / (upper - lower) * (y1 - y0);
    const timeMs = p => Date.parse(p.time.replace(' ', 'T') + '+08:00');
    const times = period === 'intraday' ? points.map(timeMs) : points.map((_, i) => i);
    const extent = times[times.length - 1] - times[0];
    positions = times.map(t => extent ? x0 + (t - times[0]) / extent * (x1 - x0) : (x0 + x1) / 2);

    ctx.font = '12px -apple-system, BlinkMacSystemFont, sans-serif';
    ctx.textAlign = 'right'; ctx.textBaseline = 'middle'; ctx.lineWidth = 1;
    for (let tick = lower; tick <= upper; tick += step) {
      const h = y(tick);
      ctx.strokeStyle = '#dcdce1';
      ctx.beginPath(); ctx.moveTo(x0, h); ctx.lineTo(x1, h); ctx.stroke();
      ctx.fillStyle = '#55555a'; ctx.fillText(String(tick), x0 - 7, h);
    }
    const fmtT = i => period === 'intraday' ? points[i].time.slice(11, 16) : points[i].time.slice(5);
    const labels = points.length === 1 ? [0] : [0, Math.floor((points.length - 1) / 2), points.length - 1];
    let labelRight = -Infinity;
    for (const i of [...new Set(labels)]) {
      const lbl = fmtT(i), lw = ctx.measureText(lbl).width;
      const xx = Math.min(width - lw, Math.max(0, positions[i] - lw / 2));
      if (xx < labelRight + 10) continue;
      ctx.textAlign = 'left'; ctx.fillText(lbl, xx, y1 + 17);
      labelRight = xx + lw;
    }
    ctx.strokeStyle = '#838389'; ctx.setLineDash([2, 4]);
    ctx.beginPath(); ctx.moveTo(positions[selected], y0); ctx.lineTo(positions[selected], y1); ctx.stroke();
    const palette = getComputedStyle(chart);
    for (const [key, prop] of [['stampede', '--cn-blue'], ['despair', '--cn-teal']]) {
      const color = palette.getPropertyValue(prop).trim();
      ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineJoin = 'round'; ctx.lineWidth = 2.6;
      ctx.setLineDash(key === 'despair' ? [7, 4] : []);
      ctx.beginPath();
      let lastIndex = -1;
      for (let i = 0; i < points.length; i++) {
        const val = points[i][key];
        if (!Number.isFinite(val)) continue;
        const cont = lastIndex === i - 1 && i > 0 && (period === 'daily' ? !points[i].break_before :
          times[i] - times[lastIndex] <= 5 * 60000 && (key !== 'stampede' || !sourceChanged(i)));
        if (cont) ctx.lineTo(positions[i], y(val));
        else { ctx.moveTo(positions[i], y(val)); ctx.fillRect(positions[i] - 1.4, y(val) - 1.4, 2.8, 2.8); }
        lastIndex = i;
      }
      ctx.stroke(); ctx.setLineDash([]);
      if (Number.isFinite(point[key])) {
        ctx.beginPath(); ctx.arc(positions[selected], y(point[key]), 4, 0, Math.PI * 2); ctx.fill();
        ctx.lineWidth = 1.5; ctx.strokeStyle = '#fff'; ctx.stroke();
      }
    }
  }
  function selectPoint(index) {
    if (index === selected || !points[index]) return;
    selected = index; renderChart();
  }
  function pointFromPointer(event) {
    if (!positions.length) return;
    const x = event.clientX - chart.getBoundingClientRect().left;
    let nearest = 0;
    for (let i = 1; i < positions.length; i++) if (Math.abs(x - positions[i]) < Math.abs(x - positions[nearest])) nearest = i;
    selectPoint(nearest);
  }
  chart.addEventListener('pointerdown', pointFromPointer);
  chart.addEventListener('pointermove', e => { if (e.pointerType === 'mouse' || e.buttons) pointFromPointer(e); });
  range.addEventListener('input', () => selectPoint(Number(range.value)));
  if ('ResizeObserver' in window) new ResizeObserver(renderChart).observe(byId('cnPlot'));
  else window.addEventListener('resize', renderChart);

  // ---------- 交互控制（Tab、阶段浮层、Scroll-Spy） ----------
  document.querySelectorAll('#cnCondTabs [data-cond]').forEach(btn => {
    btn.addEventListener('click', () => {
      condEngine = btn.dataset.cond;
      document.querySelectorAll('#cnCondTabs [data-cond]').forEach(b => {
        const on = b === btn;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', String(on));
      });
      renderConditions();
    });
  });

  document.querySelectorAll('#factors [data-driver]').forEach(btn => {
    btn.addEventListener('click', () => {
      driverEngine = btn.dataset.driver;
      document.querySelectorAll('#factors [data-driver]').forEach(b => {
        const on = b === btn; b.classList.toggle('active', on); b.setAttribute('aria-pressed', String(on));
      });
      renderDrivers();
    });
  });

  document.querySelectorAll('#history [data-period]').forEach(btn => {
    btn.addEventListener('click', () => {
      period = btn.dataset.period;
      document.querySelectorAll('#history [data-period]').forEach(b => {
        const on = b === btn; b.classList.toggle('active', on); b.setAttribute('aria-pressed', String(on));
      });
      configureChart(false);
    });
  });

  document.querySelectorAll('#cnDeepTabs [data-cn-deep]').forEach(btn => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.cnDeep;
      document.querySelectorAll('#cnDeepTabs [data-cn-deep]').forEach(b => {
        const on = b === btn; b.classList.toggle('active', on); b.setAttribute('aria-selected', String(on));
      });
      document.querySelectorAll('[data-cn-deep-panel]').forEach(p => { p.hidden = p.dataset.cnDeepPanel !== key; });
    });
  });

  let cnLedgerLoaded = false;
  function loadCnLedger() {
    const tbody = byId('cnLedgerBody');
    const meta = byId('cnLedgerMeta');
    if (!tbody || cnLedgerLoaded) return;
    cnLedgerLoaded = true;
    fetch('/api/ledger')
      .then(r => (r.ok ? r.json() : null))
      .then(d => {
        const data = d || { us_events: [], cn_events: [] };
        const rows = [
          ...(data.cn_events || []).map(e => ({ mkt: 'A股 (1000)', date: e.date, title: e.title, stats: e.zz1000 || e.hs300 || {} })),
          ...(data.us_events || []).map(e => ({ mkt: '美股 (SPY)', date: e.date, title: e.title, stats: e.spy || {} })),
        ].sort((a, b) => String(b.date || '').localeCompare(String(a.date || '')));
        if (meta) meta.textContent = `A股 ${data.cn_event_count ?? 0} 条 · 美股 ${data.us_event_count ?? 0} 条`;
        const fmtWin = (w, withMae) => {
          if (!w || w.ret_pct == null) return '<td class="ret-cell-na">未满期</td>';
          const cls = w.ret_pct >= 0 ? 'ret-cell-pos' : 'ret-cell-neg';
          const mae = withMae && w.mae_pct != null ? ` (${w.mae_pct.toFixed(1)}%)` : '';
          return `<td class="${cls}">${w.ret_pct >= 0 ? '+' : ''}${w.ret_pct.toFixed(1)}%${mae}</td>`;
        };
        tbody.innerHTML = rows.length
          ? rows.map(r => `<tr>
              <td><span class="level-pill pill-proxy">${esc(r.mkt)}</span></td>
              <td>${esc(r.date)}</td>
              <td><strong>${esc(r.title)}</strong></td>
              ${fmtWin(r.stats.d5, false)}
              ${fmtWin(r.stats.d20, true)}
              ${fmtWin(r.stats.d60, true)}
              <td>${r.stats.observed_sessions != null ? r.stats.observed_sessions + ' 交易日' : '当日'}</td>
            </tr>`).join('')
          : '<tr><td colspan="7">截至当前尚无实盘触发记录，后续每次真实触发将自动在此追踪 +5 / +20 / +60 交易日结果。</td></tr>';
      })
      .catch(() => { cnLedgerLoaded = false; tbody.innerHTML = '<tr><td colspan="7">实盘复盘账本读取失败，请稍后重试。</td></tr>'; });
  }

  document.querySelectorAll('#cnLabTabs [data-cn-tab]').forEach(btn => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.cnTab;
      document.querySelectorAll('#cnLabTabs [data-cn-tab]').forEach(b => {
        const on = b === btn; b.classList.toggle('active', on); b.setAttribute('aria-selected', String(on));
      });
      document.querySelectorAll('[data-cn-panel]').forEach(p => { p.hidden = p.dataset.cnPanel !== key; });
      if (key === 'ledger') loadCnLedger();
      const targetPanel = analysisPanels.find(p => p.tab === key);
      if (targetPanel && !targetPanel.loadedDay) loadAnalysis(targetPanel, false);
      window.dispatchEvent(new Event('resize'));
    });
  });

  document.querySelectorAll('#cnPresetBar .preset-pill').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.cnPreset;
      scenarioBase = simPreset = k;
      document.querySelectorAll('#cnPresetBar .preset-pill').forEach(b => b.classList.toggle('active', b === btn));
      simValues = k === 'live' ? cnLiveSimDefaults(snapshot) : { ...CN_PRESETS[k] };
      renderCnSandbox();
    });
  });
  byId('cnResetSimBtn')?.addEventListener('click', () => {
    scenarioBase = simPreset = 'live';
    document.querySelectorAll('#cnPresetBar .preset-pill').forEach(b => b.classList.toggle('active', b.dataset.cnPreset === 'live'));
    simValues = cnLiveSimDefaults(snapshot);
    renderCnSandbox();
  });

  // 单阶段聚焦卡触屏/点击切换与 Esc 关闭
  document.addEventListener('click', e => {
    const peek = e.target.closest('.stage-peek');
    if (peek && !e.target.closest('.stage-peek-popover')) {
      const next = !peek.classList.contains('is-open');
      document.querySelectorAll('.stage-peek.is-open').forEach(el => { el.classList.remove('is-open'); el.setAttribute('aria-expanded', 'false'); });
      if (next) { peek.classList.add('is-open'); peek.setAttribute('aria-expanded', 'true'); }
      return;
    }
    if (!peek) document.querySelectorAll('.stage-peek.is-open').forEach(el => { el.classList.remove('is-open'); el.setAttribute('aria-expanded', 'false'); });
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') document.querySelectorAll('.stage-peek.is-open').forEach(el => { el.classList.remove('is-open'); el.setAttribute('aria-expanded', 'false'); });
  });

  // Scroll-Spy 吸顶导航高亮
  (function initScrollSpy() {
    const links = Array.from(document.querySelectorAll('.nav-links a[href^="#"]'));
    const sections = links.map(a => document.querySelector(a.getAttribute('href'))).filter(Boolean);
    if (!sections.length || typeof IntersectionObserver === 'undefined') return;
    const setActive = id => links.forEach(a => a.classList.toggle('is-current', a.getAttribute('href') === `#${id}`));
    setActive(sections[0].id);
    const io = new IntersectionObserver(entries => {
      const vis = entries.filter(e => e.isIntersecting).sort((a, b) => b.intersectionRatio - a.intersectionRatio);
      if (vis.length) setActive(vis[0].target.id);
    }, { rootMargin: '-20% 0px -65% 0px', threshold: [0, 0.15, 0.4] });
    sections.forEach(sec => io.observe(sec));
  })();

  // ---------- 异步加载（优先首屏主看板与可见 Tab，隐藏 Tab 延迟加载减少首屏并发争抢） ----------
  const analysisPanels = [
    { tab: 'market', url: '/api/cn/market/history', id: 'cnMarket', component: 'CNMarket' },
    { tab: 'analogs', url: '/api/cn/analogs', id: 'cnAnalog', component: 'CNAnalogs', lazy: true },
    { tab: 'research', url: '/api/cn/research', id: 'cnResearch', component: 'CNResearch', archived: true, lazy: true },
  ];
  let idlePrefetched = false;
  function scheduleLazyPanels() {
    if (idlePrefetched) return;
    idlePrefetched = true;
    const run = () => {
      for (const p of analysisPanels) {
        if (p.lazy && !p.loadedDay && !p.loading) loadAnalysis(p, false);
      }
    };
    if ('requestIdleCallback' in window) window.requestIdleCallback(run, { timeout: 2500 });
    else setTimeout(run, 1500);
  }
  const shanghaiDay = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai' });
  async function loadAnalysis(panel, manual) {
    const day = shanghaiDay.format(new Date());
    if (panel.loading || (panel.archived && !manual && panel.loadedDay === day)) return;
    panel.loading = true;
    const root = byId(panel.id + 'Panel'), error = byId(panel.id + 'Error');
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(panel.url, { cache: 'no-cache', signal: controller.signal });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const data = await response.json();
      if (!data || data.unavailable) throw new Error('Data unavailable');
      window[panel.component].render(root, data);
      panel.loadedDay = day;
      error.hidden = true;
    } catch {
      if (!panel.loadedDay) root.replaceChildren();
      error.textContent = panel.loadedDay ? '暂未取得新数据，保留上次读数。' : '数据暂不可用，可点击“刷新读数”重试。';
      error.hidden = false;
    } finally {
      clearTimeout(timer);
      panel.loading = false;
    }
  }

  async function refresh(manual = false) {
    if (inFlight) return;
    inFlight = true;
    const activeTab = document.querySelector('#cnLabTabs [data-cn-tab].active')?.dataset.cnTab || 'market';
    const button = byId('cnRefresh'), navBtn = byId('cnNavRefresh');
    button.disabled = true; if (navBtn) navBtn.disabled = true;
    button.textContent = '读取中…';
    const abort = new AbortController();
    const timeout = setTimeout(() => abort.abort(), 15000);
    try {
      const response = await fetch('/api/cn/dashboard', { cache: 'no-store', signal: abort.signal });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const next = await response.json();
      if (next.market !== 'CN' || !next.engines?.stampede || !next.engines?.despair) throw new Error('Unexpected dashboard');
      snapshot = next;
      render(next);
      const visiblePanel = analysisPanels.find(p => p.tab === activeTab);
      if (visiblePanel) loadAnalysis(visiblePanel, manual);
      scheduleLazyPanels();
      if (next.deep_sentiment?.updating) setTimeout(() => refresh(false), 6000);
    } catch {
      if (!snapshot) {
        byId('cnSession').textContent = '时段待核对';
        byId('cnChartPeriod').textContent = '等待可用的实盘记录。';
      }
      setStatus(snapshot ? '读取失败，当前显示上次采样。' : '读取失败，请刷新重试。', true);
    } finally {
      clearTimeout(timeout);
      inFlight = false;
      button.disabled = false; if (navBtn) navBtn.disabled = false;
      button.textContent = '刷新读数';
    }
  }

  byId('cnRefresh').addEventListener('click', () => refresh(true));
  byId('cnNavRefresh')?.addEventListener('click', () => refresh(true));
  byId('cnAuto').addEventListener('click', event => {
    automatic = !automatic;
    event.currentTarget.setAttribute('aria-pressed', String(automatic));
    event.currentTarget.textContent = automatic ? '自动刷新：60秒' : '自动刷新：关';
    if (automatic) refresh();
  });
  setInterval(() => { if (automatic && !document.hidden) refresh(); }, 60000);
  document.addEventListener('visibilitychange', () => { if (automatic && !document.hidden) refresh(); });
  byId('cnScores').replaceChildren(...Object.keys(engines).map(key => scorePanel(key, { valid: false }, {})));
  refresh();
})();
