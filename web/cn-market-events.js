(() => {
  'use strict';
  const assets = [['hs300', '沪深 300'], ['zz1000', '中证 1000']];
  const labels = {stable:'均线企稳', formal:'正式修复先触发', both:'均线企稳与正式修复同日'};
  const verdicts = {false_bottom:'20 日假底', no_breach:'20 日收盘跌幅未达 5%', immature:'20 日观察中', missing:'收盘数据待补'};
  const pct = n => Number.isFinite(n) ? (Math.abs(n) < 0.005 ? '0.00' : (n < 0 ? '−' : '+') + Math.abs(n).toFixed(2)) + '%' : '待补';
  const price = n => Number.isFinite(n) ? n.toLocaleString('zh-CN', {minimumFractionDigits:2, maximumFractionDigits:2}) : '待补';

  function create(el, choose) {
    const root = el('section', {class:'cm-review', 'aria-labelledby':'cm-review-title'});
    const head = el('div', {class:'cm-review-head'});
    const title = el('h3', {id:'cm-review-title'}, '候选修复复盘');
    const select = el('select', {'aria-label':'选择候选修复日期'});
    select.addEventListener('change', () => {if (select.value) choose(select.value);});
    head.append(title, select);
    const status = el('p', {class:'cm-method'});
    const failures = el('div', {class:'cm-failures', role:'group', 'aria-label':'单独查看假底'});
    const detail = el('article', {class:'cm-case', 'aria-labelledby':'cm-case-heading'});
    const announcement = el('span', {class:'cm-sr-only', role:'status'});
    root.append(head, status, failures, detail, announcement);
    let menuKey = null;

    function table(horizon, interval) {
      const block = el('section', {class:'cm-horizon', 'data-horizon':horizon});
      const cap = el('div', {class:'cm-horizon-head'});
      cap.append(el('h5', {}, horizon+' 个交易日'));
      block.append(cap);
      if (!interval?.end_date) {
        block.append(el('p', {class:'cm-method'}, '已过 '+(interval?.sessions ?? 0)+' / '+horizon+' 个交易日，期满后计算。'));
        return block;
      }
      cap.append(el('span', {}, '至 '+interval.end_date));
      const equal = interval.equal_weight;
      const total = el('p', {class:'cm-equal'});
      total.append(el('span', {}, '两指数等权涨跌'), el('strong', {'data-field':'equal-return'}, pct(equal?.return_pct)));
      block.append(total);
      const grid = el('table', {class:'cm-outcomes', 'aria-label':horizon+' 个交易日分指数表现'});
      const header = grid.createTHead().insertRow();
      for (const t of ['指标', ...assets.map(a=>a[1])]) header.append(el('th', {scope:'col'}, t));
      const rows = grid.createTBody();
      for (const [field, label] of [['return_pct','期末涨跌'],['close_low','收盘最深跌幅'],['intraday_low','盘中最深跌幅']]) {
        const row = rows.insertRow();
        row.append(el('th', {scope:'row'}, label));
        for (const [key] of assets) {
          const item = interval.assets?.[key]?.[field];
          const td = el('td', {'data-asset-key':key, 'data-field':field});
          td.append(el('span', {}, pct(field === 'return_pct' ? item : item?.pct)));
          if (item?.date) td.append(el('small', {}, item.date));
          row.append(td);
        }
      }
      block.append(grid);
      const trough = equal?.close_low;
      block.append(el('p', {class:'cm-basket-low'}, '等权组合收盘最深跌幅 '+pct(trough?.pct)+(trough?.date ? ' · '+trough.date : '')));
      return block;
    }

    function explain(mark) {
      const body = el('div', {class:'cm-why'});
      for (const round of mark.rounds) {
        const stable = ['stable','both'].includes(round.via);
        const formal = ['formal','both'].includes(round.via);
        const delay = Number.isFinite(round.wait) ? '，至标记日经过 '+round.wait+' 个交易日' : '';
        body.append(el('p', {class:'cm-round'}, '本轮地量警戒始于 '+round.round_start+delay+'。'));
        if (stable) {
          const cross = round.cross_date ? round.cross_date+' 两指数共同站上 20 日均线' : '本轮两指数共同站上 20 日均线';
          body.append(el('p', {}, cross+'，到标记日仍在均线上方，两条均线均不低于 5 个交易日前。'));
        }
        if (formal) {
          const windows = mark.formal_windows.map(w => w.date+'（标记时为窗内第 '+w.elapsed+' 个交易日）').join('、');
          const before = assets.filter(([key]) => mark.evidence[key].previous_above === false).map(a=>a[1]).join('、');
          body.append(el('p', {}, (windows ? '地量确认窗起于 '+windows+'。' : '地量确认后开启了正式观察窗。')+
            (before ? '前一交易日，'+before+' 未站上 20 日线。' : '')+'标记日两指数首次在窗内共同收复 20 日线。'));
        }
        if (round.first_pending) body.append(el('p', {class:'cm-method'}, '本轮较早的收盘数据尚待补齐，首次标记日期仍待核实。'));
      }
      const evidence = el('div', {class:'cm-evidence'});
      for (const [key, name] of assets) {
        const info = mark.evidence[key];
        const item = el('div', {});
        item.append(el('strong', {},name), el('span', {},'收盘 '+price(info.close)+' · 20 日线 '+price(info.ma20)),
          el('span', {}, '均线 5 日变动 '+pct(info.ma_change_pct)));
        evidence.append(item);
      }
      body.append(evidence);
      return body;
    }

    function renderCase(mark) {
      const heading = el('div', {class:'cm-case-head'});
      heading.append(el('h4', {id:'cm-case-heading'}, mark.date+' · '+[...new Set(mark.rounds.map(r=>labels[r.via]))].join('、')),
        el('span', {class:'cm-verdict', 'data-classification':mark.classification}, verdicts[mark.classification]));
      const origin = mark.origin === 'replay' ? '历史回放' : '看板记录';
      const basis = mark.entry_date
        ? mark.entry_date+' 开盘为第 1 日，沪深 300 '+price(mark.opening.hs300)+' 点，中证 1000 '+price(mark.opening.zz1000)+' 点。'
        : '等待下一交易日的正式日线。';
      detail.replaceChildren(heading, explain(mark));
      if (mark.classification === 'false_bottom') {
        const breaches = Object.entries(mark.outcomes['20'].breaches)
          .map(([a,d])=>assets.find(([k])=>k===a)[1]+' 于 '+d+' 触及 5% 跌幅');
        detail.append(el('p', {class:'cm-breach'}, '事后识别为假底。'+breaches.join('，')+'。'));
      }
      detail.append(el('p', {class:'cm-entry'}, origin+' · '+basis));
      const holding = el('div', {class:'cm-horizons'});
      for (const h of [20,60]) holding.append(table(h,mark.outcomes[h]));
      detail.append(holding, el('p', {class:'cm-method cm-foot'}, '跌幅均相对次日开盘，期间始终高于开盘时记为 0%。等权组合在开盘各占一半，持有至期末。'));
      detail.dataset.date = mark.date;
    }

    function update(marks, visible, selected, asOf) {
      const failed = marks.filter(m=>m.classification==='false_bottom').sort((a,b)=>a.date.localeCompare(b.date));
      const newKey = JSON.stringify(marks.map(m=>[m.date,m.classification]));
      if (menuKey !== newKey) {
        select.replaceChildren(el('option', {value:''}, '选择历史标记'));
        for (const m of marks) select.append(el('option', {value:m.date}, m.date+(m.classification==='false_bottom'?' · 假底':'')));
        failures.replaceChildren(el('strong', {}, '单独查看假底'));
        for (const m of failed) {
          const btn = el('button', {type:'button','data-false-date':m.date}, m.date);
          btn.addEventListener('click',()=>choose(m.date));
          failures.append(btn);
        }
        menuKey = newKey;
      }
      failures.hidden = !failed.length;
      select.disabled = !marks.length;
      select.value = selected?.date || '';
      for (const b of failures.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b.dataset.falseDate===selected?.date));
      status.textContent = asOf
        ? '记录截至 '+asOf+'，共 '+marks.length+' 个标记，当前区间 '+visible+' 个。任一指数在次日开盘起的 20 个交易日内，收盘跌幅达到 5%，事后标为假底。'
        : '候选修复记录暂未取得。';
      if (selected) {
        detail.hidden = false; renderCase(selected);
      } else {
        detail.hidden = true; detail.replaceChildren(); delete detail.dataset.date;
      }
      if (selected?.date !== announcement.dataset.date) {
        announcement.textContent = selected ? '已选 '+selected.date+'，'+verdicts[selected.classification] : '';
        announcement.dataset.date = selected?.date || '';
      }
    }
    return {root, update, reveal() {
      const h = detail.querySelector('h4');
      if (h && h.getBoundingClientRect().top > window.innerHeight - 45) h.scrollIntoView({block:'start',behavior:'instant'});
    }};
  }
  window.CNMarketEvents = {create};
})();
