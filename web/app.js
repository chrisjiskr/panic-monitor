/* US Panic Monitor 苹果极简风格交互模块（纯恐慌监测，绝无仓位建议） */
(function () {
  "use strict";

  const publicView = document.currentScript?.hasAttribute("data-public-view");
  const PALETTE = {
    CALM: "#248A3D",
    WARNING: "#FF9500",
    PANIC: "#FF3B30",
    EXTREME: "#9E0B1A",
    BLUE: "#0071E3",
    INK: "#1D1D1F",
    MUTED: "#6E6E73",
    HAIRLINE: "#E5E5EA",
  };

  let state = {
    snapshot: null,
    history: null,
    chartMode: "daily_2026",
    chartSubMode: "default",
    tableMode: "recent",
    autoRefresh: false,
    autoTimer: null,
    simValues: null,
    simPreset: "live",
    chartPoints: [],
  };

  function roundSum100(vals) {
    const floors = vals.map((v) => Math.floor(v));
    let rem = 100 - floors.reduce((a, b) => a + b, 0);
    const idx = [0, 1, 2, 3].sort((a, b) => (vals[b] - floors[b]) - (vals[a] - floors[a]));
    for (let k = 0; k < Math.max(0, rem); k++) floors[idx[k]] += 1;
    return floors;
  }

  function levelPillClass(lv) {
    const u = String(lv || "CALM").toUpperCase();
    if (u === "EXTREME" || u === "DOUBLEDOWN") return "pill-extreme";
    if (u === "PANIC" || u === "BUY") return "pill-panic";
    if (u === "WARNING") return "pill-warning";
    return "pill-calm";
  }

  function scoreColor(score, th) {
    if (score >= (th?.extreme || 78)) return PALETTE.EXTREME;
    if (score >= (th?.panic || 68)) return PALETTE.PANIC;
    if (score >= (th?.warning || 58)) return PALETTE.WARNING;
    return PALETTE.CALM;
  }

  function buildHeroSentence(snap) {
    const tot = snap.score.total;
    const th = snap.thresholds;
    const lv = snap.score.display_level;
    if (snap.score.valid === false) {
      const missing = snap.factors.filter(f => snap.score.missing.includes(f.key)).map(f => f.name);
      return "行情数据不足，暂停评级。" + (missing.length ? "待补：" + missing.join("、") + "。" : "");
    }
    if (snap.score.hysteresis_active) {
      const [label, threshold] = {WARNING: ["警戒", th.warning], PANIC: ["恐慌", th.panic], EXTREME: ["极端", th.extreme]}[lv];
      return `${tot.toFixed(1)} 分，低于 ${threshold} 分${label}线 ${(threshold - tot).toFixed(1)} 分。上一轮${label}仍保留，跌破 ${threshold - th.hysteresis} 分才降级。`;
    }
    if (lv === "EXTREME") return `${tot.toFixed(1)} 分，已高于 ${th.extreme} 极端线 ${(tot - th.extreme).toFixed(1)} 分，请关注尾盘确认状态。`;
    if (lv === "PANIC") return `${tot.toFixed(1)} 分，已越过 ${th.panic} 恐慌线，距 ${th.extreme} 极端线差 ${(th.extreme - tot).toFixed(1)} 分。`;
    if (lv === "WARNING") return `${tot.toFixed(1)} 分，处于警戒区间，距 ${th.panic} 恐慌线尚差 ${(th.panic - tot).toFixed(1)} 分。`;
    return `${tot.toFixed(1)} 分，距 ${th.warning} 警戒线差 ${(th.warning - tot).toFixed(1)} 分（距 ${th.panic} 恐慌线差 ${(th.panic - tot).toFixed(1)} 分）。`;
  }

  let lastSoxlPrice = null;
  function updateSoxlTickerBar(q, fallbackSessionLabel = "") {
    const bar = document.getElementById("soxlLivePill");
    if (!bar || !q || !dsNum(q.last)) return;
    const px = q.last;
    const chg = dsNum(q.chg_pct) ? q.chg_pct : null;
    const abs = dsNum(q.chg_abs) ? q.chg_abs : null;

    const pxEl = document.getElementById("soxlTkPrice");
    const chgEl = document.getElementById("soxlTkChg");
    const sessEl = document.getElementById("soxlTkSess");
    const metaEl = document.getElementById("soxlTkMeta");
    const timeEl = document.getElementById("soxlTkTime");

    if (pxEl) {
      pxEl.textContent = `$${px.toFixed(2)}`;
      if (lastSoxlPrice !== null && px !== lastSoxlPrice) {
        pxEl.classList.remove("flash-up", "flash-down");
        void pxEl.offsetWidth;
        pxEl.classList.add(px > lastSoxlPrice ? "flash-up" : "flash-down");
      }
      lastSoxlPrice = px;
    }
    if (chgEl) {
      const pctTxt = chg != null ? `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%` : "--";
      const absTxt = abs != null ? ` (${abs >= 0 ? "+" : "-"}$${Math.abs(abs).toFixed(2)})` : "";
      chgEl.textContent = `${pctTxt}${absTxt}`;
    }
    if (sessEl) sessEl.textContent = q.session_label || fallbackSessionLabel || "24h 全时段";
    if (metaEl) {
      const parts = [];
      if (dsNum(q.bid) && dsNum(q.ask)) parts.push(`买 $${q.bid.toFixed(2)} / 卖 $${q.ask.toFixed(2)}`);
      if (dsNum(q.day_low) && dsNum(q.day_high)) parts.push(`区间 $${q.day_low.toFixed(2)}–$${q.day_high.toFixed(2)}`);
      if (dsNum(q.dd_52w_pct)) parts.push(`52w ${q.dd_52w_pct.toFixed(1)}%`);
      metaEl.textContent = parts.join(" · ") || "IBKR 24h 全时段实时";
    }
    if (timeEl) {
      const tStr = q.ts_cn || (q.updated_at ? q.updated_at.slice(11, 19) : "");
      timeEl.textContent = tStr ? `${tStr} 实时` : "3s 实时";
    }
    bar.classList.toggle("is-up", chg != null && chg > 0);
    bar.classList.toggle("is-down", chg != null && chg < 0);
    bar.hidden = false;

    if (state.soxlLive && Array.isArray(state.soxlLive.bars) && state.soxlLive.bars.length) {
      state.soxlLive.last = px;
      if (chg != null) state.soxlLive.chg_pct = chg;
      if (dsNum(q.bid)) state.soxlLive.bid = q.bid;
      if (dsNum(q.ask)) state.soxlLive.ask = q.ask;
      const lastBar = state.soxlLive.bars[state.soxlLive.bars.length - 1];
      if (lastBar) {
        lastBar.price = px;
        if (px > lastBar.high) lastBar.high = px;
        if (px < lastBar.low) lastBar.low = px;
      }
      if (state.chartMode === "soxl_24h") drawChart(-1);
    }
  }

  let soxlQuoteTimer = null;
  async function pollSoxlFastQuote() {
    if (document.visibilityState === "hidden") return;
    try {
      const r = await fetch("/api/soxl/quote", { cache: "no-store" });
      if (!r.ok) return;
      const q = await r.json();
      if (q && dsNum(q.last)) updateSoxlTickerBar(q);
    } catch {
      /* ignore transient poll error */
    }
  }

  function startSoxlFastPolling() {
    if (soxlQuoteTimer) return;
    pollSoxlFastQuote();
    soxlQuoteTimer = setInterval(pollSoxlFastQuote, 3000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") pollSoxlFastQuote();
    });
  }

  function renderHero(snap) {
    const s = snap.session;
    const h = snap.health;
    const tot = snap.score.total;
    const lv = snap.score.display_level;
    const valid = snap.score.valid !== false;
    const reg = snap.regime;
    const rm = snap.raw_metrics || {};

    document.getElementById("sessionLabel").textContent = s.status_label;
    document.getElementById("marketDateLabel").textContent = `交易日 ${snap.market_date}`;
    document.getElementById("clockLabel").textContent = `美东 ${s.now_et.slice(11, 16)} ${s.et_tz_abbr}，北京时间 ${s.now_cn.slice(11, 16)}`;

    document.getElementById("heroScoreNum").textContent = valid ? tot.toFixed(1) : "—";
    const badge = document.getElementById("heroLevelBadge");
    badge.textContent = !valid ? "待数据" : snap.score.hysteresis_active ? `${lv}（滞回保持）` : lv;
    badge.className = `level-pill ${valid ? levelPillClass(lv) : "pill-proxy"}`;

    document.getElementById("heroSummary").textContent = buildHeroSentence(snap);

    const needle = document.getElementById("specNeedle");
    needle.hidden = !valid;
    needle.style.left = `${Math.max(0, Math.min(100, tot))}%`;
    needle.style.borderColor = scoreColor(tot, snap.thresholds);

    // 1) 首屏格 3：优先展示 IBKR OPRA 做市商净 Gamma + 跨品种隐波比，缺数时回退展示警戒/恐慌分档权重
    const gexHero = snap.deep_sentiment?.options_micro?.gex || {};
    const optHero = snap.deep_sentiment?.soxl_resonance?.options_cross_temp || {};
    const binLbl = document.getElementById("heroBinaryLabel");
    if (dsNum(gexHero.net_gex_million)) {
      if (binLbl) binLbl.textContent = String(gexHero.source || "").startsWith("ibkr") ? "SPY 做市商 Gamma · IBKR OPRA" : "SPY 做市商 Gamma · 期权墙";
      const g = gexHero.net_gex_million;
      document.getElementById("heroBinaryVal").textContent = `${g < 0 ? "-" : "+"}$${Math.abs(Math.round(g))}M`;
      const ratioTxt = dsNum(optHero.smh_spy_iv_ratio) ? ` · SMH/SPY ${optHero.smh_spy_iv_ratio.toFixed(2)}x` : "";
      const wallTxt = dsNum(gexHero.put_wall) && dsNum(gexHero.call_wall) ? ` · 墙 ${Math.round(gexHero.put_wall)}/${Math.round(gexHero.call_wall)}` : "";
      document.getElementById("heroBinarySub").textContent = `${g < -50 ? "负 Gamma 放大波动" : g > 50 ? "正 Gamma 压制波动" : "中性 Gamma"}${ratioTxt}${wallTxt}`;
    } else if (valid) {
      if (binLbl) binLbl.textContent = "警戒及恐慌分档权重";
      const [ci, wi, pi, ei] = roundSum100([reg.calm, reg.warning, reg.panic, reg.extreme]);
      const warnUp = wi + pi + ei;
      const panicUp = pi + ei;
      document.getElementById("heroBinaryVal").textContent = `警戒及以上 ${warnUp}%`;
      document.getElementById("heroBinarySub").textContent = `其中恐慌及以上 ${panicUp}% · 平静 ${ci}%`;
    } else {
      document.getElementById("heroBinaryVal").textContent = "待数据";
      document.getElementById("heroBinarySub").textContent = "";
    }

    // 2) 首屏直接对照 SPY 标普 / AAPL 苹果 / SOXL 52w 回撤（SOXL 优先接入 24h 全时段实时价）
    const sr = snap.deep_sentiment?.soxl_resonance || {};
    const fort = sr.fortress || {};
    const soxlTel = sr.soxl_telemetry || {};
    const soxlLive = snap.soxl_live || null;
    const ibSoxl = snap.ibkr_pulse?.equities?.SOXL || null;
    const liveSoxlPx = dsNum(soxlLive?.last) ? soxlLive.last : (dsNum(ibSoxl?.last) ? ibSoxl.last : soxlTel.last);
    const liveSoxlChg = dsNum(soxlLive?.chg_pct) ? soxlLive.chg_pct : (dsNum(ibSoxl?.chg_pct) ? ibSoxl.chg_pct : null);
    const liveSoxlDd = dsNum(soxlLive?.dd_52w_pct) ? soxlLive.dd_52w_pct : soxlTel.dd_52w_pct;

    const pill = document.getElementById("soxlLivePill");
    if (pill) {
      if (dsNum(liveSoxlPx)) {
        updateSoxlTickerBar({
          ...(soxlLive || {}),
          last: liveSoxlPx,
          chg_pct: liveSoxlChg,
          dd_52w_pct: liveSoxlDd,
          bid: soxlLive?.bid ?? ibSoxl?.bid,
          ask: soxlLive?.ask ?? ibSoxl?.ask,
        }, s.is_extended ? "全时段 24h" : "实时");
      } else {
        pill.hidden = true;
      }
    }

    const spyDdStr = rm.spy_dd_pct != null ? `${(rm.spy_dd_pct * 100).toFixed(1)}%` : "--";
    const aaplDdStr = fort.aapl_dd_pct != null ? `${fort.aapl_dd_pct.toFixed(1)}%` : null;
    const soxlDdStr = liveSoxlDd != null ? `${liveSoxlDd.toFixed(1)}%` : null;
    const soxxDdStr = rm.soxx_dd_pct != null ? `${(rm.soxx_dd_pct * 100).toFixed(1)}%` : "--";
    document.getElementById("heroDrawdownPair").textContent =
      aaplDdStr && soxlDdStr
        ? `SPY ${spyDdStr} · AAPL ${aaplDdStr} · SOXL ${soxlDdStr}`
        : `SPY ${spyDdStr} / SOXX ${soxxDdStr}`;
    const spyAbs = Math.abs(rm.spy_dd_pct || 0);
    const pxParts = [];
    if (liveSoxlPx != null) {
      const chgTag = dsNum(liveSoxlChg) ? ` (${liveSoxlChg >= 0 ? "+" : ""}${liveSoxlChg.toFixed(1)}%)` : "";
      pxParts.push(`SOXL $${liveSoxlPx.toFixed(2)}${chgTag}`);
    }
    if (fort.aapl_last != null) pxParts.push(`AAPL $${fort.aapl_last.toFixed(2)}`);
    if (!pxParts.length && rm.spy_last) pxParts.push(`SPY $${rm.spy_last.toFixed(2)}`);
    const pxPrefix = pxParts.length ? `${pxParts.join(" · ")} · ` : "";
    document.getElementById("heroDrawdownSub").textContent =
      !Number.isFinite(rm.spy_dd_pct) ? "SPY 回撤待补" : spyAbs >= 0.10
        ? `${pxPrefix}SPY 已达 -10% 共振门槛`
        : `${pxPrefix}SPY 距 -10% 门槛差 ${((0.10 - spyAbs) * 100).toFixed(2)}%`;

    // 3) 确认度与波动率节奏（扩展时段附带夜盘期货 ES/NQ 参考涨跌）
    document.getElementById("heroConfVal").textContent = valid ? `确认度 ${snap.confirmation.confidence.toFixed(1)}%` : "确认度待数据";
    const fut = snap.futures || {};
    const futParts = [];
    if (fut["ES=F"] && fut["ES=F"].change_pct != null) {
      futParts.push(`ES ${fut["ES=F"].change_pct >= 0 ? "+" : ""}${fut["ES=F"].change_pct.toFixed(2)}%`);
    }
    if (fut["NQ=F"] && fut["NQ=F"].change_pct != null) {
      futParts.push(`NQ ${fut["NQ=F"].change_pct >= 0 ? "+" : ""}${fut["NQ=F"].change_pct.toFixed(2)}%`);
    }
    const baseHint = rm.vix == null ? "VIX 待补" : snap.score.vix_hint;
    const futIsIbkr = fut["ES=F"]?.source === "ibkr_cme" || fut["NQ=F"]?.source === "ibkr_cme";
    const futSuffix = futParts.length && (s.is_extended || futIsIbkr)
      ? ` · ${futIsIbkr ? "CME 实时" : "期货"} ${futParts.join(" / ")}`
      : "";
    document.getElementById("heroVixHint").textContent = `${baseHint}${futSuffix}`;

    const sm = snap.source_meta || {};
    const srcTxt = sm.provenance_recorded === false ? "历史采样未记录来源" : sm.fallback_count > 0
      ? `${sm.fallback_count} 项备用源`
      : sm.total_present > 0 ? `${sm.primary_count ?? 0}/${sm.total_present} 主源` : "数据源待核对";
    const healthValue = document.getElementById("heroHealthVal");
    const scanInfo = document.getElementById("heroScanSub");
    const crossItems = snap.modules?.cross_asset_stress?.items || [];
    const fedLiq = crossItems.find((x) => x.key === "fed_net_liquidity");
    const slowBear = crossItems.find((x) => x.key === "slow_bear_grind");
    if (fedLiq && fedLiq.display) {
      const sbTxt = slowBear ? ` · ${slowBear.tag === "慢熊磨底预警" ? "慢熊预警" : "慢熊 " + slowBear.display}` : "";
      healthValue.textContent = `净流动性 ${fedLiq.display}`;
      scanInfo.textContent = `${fedLiq.tag || ""}${sbTxt} · ${srcTxt}`;
    } else if (h && !publicView) {
      const pushTxt = h.bark_configured ? "Bark 就绪" : "桌面提醒";
      const lastScan = h.last_scan_cn ? h.last_scan_cn.slice(5, 16) : "--";
      healthValue.textContent = h.daemon_status || "扫描状态待核对";
      scanInfo.textContent = `${srcTxt} · 最近扫描 ${lastScan} · ${pushTxt}`;
    } else {
      healthValue.textContent = snap.market_date || "日期待核对";
      scanInfo.textContent = srcTxt;
    }
  }

  function renderProbabilitiesAndConfirm(snap) {
    if (snap.score.valid === false) {
      for (const id of ["binarySummaryPill", "probCalm", "probWarn", "probPanic", "probExt", "confBigNum"]) {
        document.getElementById(id).textContent = "—";
      }
      document.getElementById("probStackedBar").replaceChildren();
      document.getElementById("confirmCheckList").replaceChildren();
      document.getElementById("confProgressFill").style.transform = "scaleX(0)";
      document.getElementById("confGapLine").textContent = "行情数据不足，暂停确认。";
      return;
    }
    const reg = snap.regime;
    const [ci, wi, pi, ei] = roundSum100([reg.calm, reg.warning, reg.panic, reg.extreme]);
    document.getElementById("binarySummaryPill").textContent = `警戒及以上 ${wi + pi + ei}%（恐慌及以上 ${pi + ei}%）`;

    const segs = [
      { pct: reg.calm, col: PALETTE.CALM, name: "CALM" },
      { pct: reg.warning, col: PALETTE.WARNING, name: "WARNING" },
      { pct: reg.panic, col: PALETTE.PANIC, name: "PANIC" },
      { pct: reg.extreme, col: PALETTE.EXTREME, name: "EXTREME" },
    ];
    document.getElementById("probStackedBar").innerHTML = segs
      .filter((s) => s.pct > 0)
      .map((s) => `<div class="prob-seg" style="flex:${s.pct};background:${s.col}" title="${s.name} ${s.pct}%"></div>`)
      .join("");

    document.getElementById("probCalm").textContent = `${ci}%`;
    document.getElementById("probWarn").textContent = `${wi}%`;
    document.getElementById("probPanic").textContent = `${pi}%`;
    document.getElementById("probExt").textContent = `${ei}%`;

    const cf = snap.confirmation;
    document.getElementById("confBigNum").textContent = `${cf.confidence.toFixed(1)}%`;
    document.getElementById("confProgressFill").style.transform = `scaleX(${Math.max(0, Math.min(1, cf.confidence / 100))})`;
    document.getElementById("confGapLine").textContent = `${cf.gap_summary}（美东 ${snap.session.close_lock_et} 尾盘锁定）`;

    document.getElementById("confirmCheckList").innerHTML = cf.checks
      .map((c) => {
        const toneCls = c.ok ? "cf-pass" : c.progress_pct >= 60 ? "cf-warn" : "cf-wait";
        const pct = Math.max(0, Math.min(100, Number(c.progress_pct) || 0));
        return `<div class="filter-row">
          <div class="filter-row-top">
            <span class="filter-name">
              <span class="${c.ok ? "filter-status-pass" : "filter-status-wait"}">${c.ok ? "已达标" : "未达标"}</span>
              ${dsEsc(c.label)}
            </span>
            <span class="filter-vals"><strong>${dsEsc(c.current)}</strong> / ${dsEsc(c.target)}</span>
          </div>
          <div class="confirm-track" role="progressbar" aria-valuenow="${pct.toFixed(0)}" aria-valuemin="0" aria-valuemax="100">
            <div class="confirm-fill ${toneCls}" style="width:${pct.toFixed(1)}%"></div>
            <span class="confirm-target" title="100% 达标线"></span>
          </div>
        </div>`;
      })
      .join("");
  }

  function renderFactors(snap) {
    const covPct = Math.round((snap.score.weight_coverage ?? 0) * 100);
    const sm = snap.source_meta || {};
    const fbCount = sm.fallback_count || 0;
    if (sm.provenance_recorded === false) {
      document.getElementById("coverageMeta").textContent = `历史采样未记录来源 · 权重覆盖 ${covPct}%`;
    } else if (snap.score.missing && snap.score.missing.length > 0) {
      document.getElementById("coverageMeta").textContent = `权重覆盖 ${covPct}%（缺项 ${snap.score.missing.join("、")}）`;
    } else if (snap.session?.is_extended) {
      const active = snap.extended_active || [];
      document.getElementById("coverageMeta").textContent = (active.length ? "采样时取得扩展报价：" + active.join("、") : "未取得新鲜扩展报价，显示最近可用读数") + " · 权重覆盖 " + covPct + "%";
    } else if (fbCount > 0) {
      document.getElementById("coverageMeta").textContent = `${fbCount} 项备用源接管（权重覆盖 ${covPct}%）`;
    } else {
      document.getElementById("coverageMeta").textContent = sm.total_present > 0 ? `${sm.primary_count ?? 0}/${sm.total_present} 主源（权重覆盖 ${covPct}%）` : `来源待核对 · 权重覆盖 ${covPct}%`;
    }

    // 七维贡献堆叠条（按 weighted_points 占 100 分比例）
    const contribEl = document.getElementById("factorContribBar");
    if (contribEl) {
      const valid = snap.score.valid !== false;
      const totPts = valid ? Number(snap.score.total || 0) : 0;
      const segTone = (sub) => (sub >= 78 ? "cseg-ext" : sub >= 68 ? "cseg-panic" : sub >= 58 ? "cseg-warn" : sub >= 30 ? "cseg-blue" : "cseg-calm");
      const segsHtml = (snap.factors || [])
        .filter((f) => valid && f.sub_score != null && Number(f.weighted_points) > 0)
        .map((f) => {
          const wp = Number(f.weighted_points) || 0;
          const pctW = Math.max(0, Math.min(100, wp));
          return `<span class="contrib-seg ${segTone(f.sub_score)}" style="width:${pctW.toFixed(2)}%" title="${dsEsc(f.name)}：子分 ${f.sub_score.toFixed(1)}，贡献 ${wp.toFixed(1)}/${f.max_points} 分"></span>`;
        })
        .join("");
      const shortMap = {
        vix: "VIX",
        fear_greed: "恐贪",
        drawdown: "SPY回撤",
        vix_term: "期限结构",
        tech_drawdown: "SOXX回撤",
        hy_spread: "HY利差",
        vvix: "VVIX",
      };
      const legendHtml = (snap.factors || [])
        .map((f) => {
          const sub = f.sub_score != null ? f.sub_score : 0;
          const wpTxt = valid && f.sub_score != null ? `+${Number(f.weighted_points).toFixed(1)}` : "--";
          const shortName = shortMap[f.key] || String(f.name || "").split(" ")[0];
          return `<span class="contrib-item"><i class="contrib-dot ${segTone(sub)}"></i>${dsEsc(shortName)} <strong>${wpTxt}</strong></span>`;
        })
        .join("");
      contribEl.innerHTML = `<div class="contrib-head">
          <span class="viz-title">七维贡献堆叠条</span>
          <span class="viz-note">${valid ? `合计 ${totPts.toFixed(1)} / 100 分` : "数据待补"}</span>
        </div>
        <div class="contrib-track" role="img" aria-label="七维因子加权贡献堆叠条">${segsHtml}</div>
        <div class="contrib-legend">${legendHtml}</div>`;
    }

    document.getElementById("factorsGrid").innerHTML = snap.factors
      .map((f) => {
        const hasSub = f.sub_score != null && Number.isFinite(f.sub_score);
        const sub = hasSub ? f.sub_score : null;
        const tone = sub != null ? (sub >= 68 ? "num-neg" : "") : "";
        const srcBadgeHtml = f.source_badge ? `<span class="ft-source-pill">${dsEsc(f.source_badge)}</span>` : "";
        const meter = meterHtml({
          min: 0,
          max: 100,
          value: sub,
          zones: [
            { to: 58, tone: "calm" },
            { to: 68, tone: "warn" },
            { to: 78, tone: "panic" },
            { to: 100, tone: "ext" },
          ],
          ticks: [
            { at: 0, label: "0" },
            { at: 58, label: "58" },
            { at: 68, label: "68" },
            { at: 78, label: "78" },
            { at: 100, label: "100" },
          ],
          valueText: hasSub ? `${sub.toFixed(1)} 分` : "N/A",
          tone,
        });
        return `<article class="factor-tile">
          <div class="ft-head">
            <span class="ft-name">${dsEsc(f.name)}</span>
            <span class="ft-weight">权重 ${f.weight}%</span>
          </div>
          ${srcBadgeHtml}
          <div class="ft-val-row">
            <span class="ft-val">${dsEsc(f.display_val)}</span>
            <span class="ft-pts">贡献 <strong>${snap.score.valid === false || !hasSub ? "--" : f.weighted_points.toFixed(1)}</strong>/${f.max_points}</span>
          </div>
          ${meter}
          <div class="ft-meta">${dsEsc(f.tag)}</div>
          <div class="ft-sub">${dsEsc(f.detail)}</div>
        </article>`;
      })
      .join("");
  }

  // ---------- 五大扩展监测模组渲染 ----------
  function fmtSignedPct(v, digits = 1) {
    if (v == null || isNaN(v)) return "--";
    return `${v >= 0 ? "+" : ""}${Number(v).toFixed(digits)}%`;
  }

  function renderExtendedModules(snap) {
    const mods = snap.modules;
    const missing = mods?.updating ? "正在后台更新。" : "暂缺。";
    document.getElementById("modulesAsOf").textContent = [
      mods?.updated_at && "板块数据更新于 " + mods.updated_at,
      !mods ? "扩展模块数据暂缺" : mods.updating ? "正在后台更新" : mods.stale ? "等待更新" : ""
    ].filter(Boolean).join(" · ");
    document.getElementById("benchmarkCloses").textContent = (mods?.benchmarks || []).map(
      b => Number.isFinite(b.close) ? b.name + " " + b.close.toLocaleString("zh-CN") + " 点（" + b.date + " · " + b.source + "）" : b.name + " 收盘待补"
    ).join("　");

    // 模组 2：四象限阶段时钟（默认仅展示当前所处阶段，悬停或点击展示全部 4 阶段）
    const pc = mods?.phase_clock;
    if (pc) {
      const passCnt = Number(pc.pass_count) || 0;
      const evPips = Array.from({ length: 4 }, (_, i) => `<span class="sq-pip${i < passCnt ? " sq-pass" : ""}"></span>`).join("");
      document.getElementById("phasePassBadge").innerHTML = `<span class="badge-with-pips">企稳证据 ${passCnt}/4 <span class="sq-pips" aria-hidden="true">${evPips}</span></span>`;
      document.getElementById("phaseDiagnosisText").textContent = pc.diagnosis;

      const phases = pc.phases || [];
      const activeIdx = Math.max(0, phases.findIndex((p) => p.active));
      const stageItems = phases.map((p, idx) => ({
        num: `阶段 0${p.index}`,
        title: p.title,
        desc: p.desc,
        active: Boolean(p.active),
        done: activeIdx >= 0 && idx < activeIdx,
        tone: p.index === 2 ? "stage-panic" : p.index === 3 ? "stage-warn" : p.index === 4 ? "stage-calm" : "stage-accent",
      }));
      document.getElementById("phaseStepsGrid").innerHTML = stagePeekHtml({
        items: stageItems,
        current: stageItems[activeIdx] || stageItems[0],
        activeIdx,
        cols: 1,
        surfaceCls: "stage-peek-on-tint",
      });

      document.getElementById("phaseChecksList").innerHTML = (pc.checks || [])
        .map(
          (c) => `<div class="check-kv-row">
            <span class="check-kv-left">
              <span class="${c.ok ? "filter-status-pass" : "filter-status-wait"}">${c.ok ? "已满足" : "观察中"}</span>
              ${dsEsc(c.label)}
            </span>
            <span class="check-kv-val">${dsEsc(c.value)}</span>
          </div>`
        )
        .join("");
    } else {
      for (const id of ["phasePassBadge", "phaseStepsGrid", "phaseChecksList"]) document.getElementById(id).replaceChildren();
      document.getElementById("phaseDiagnosisText").textContent = "阶段判断数据" + missing;
    }

    // 模组 5：高危宏观事件与期权交割倒计时（28 天横向时间轴）
    const cr = mods?.catalyst_radar;
    if (cr) {
      document.getElementById("catalystRiskBadge").textContent = cr.calendar_expiring_soon
        ? "日历即将过期"
        : cr.imminent_event_risk
          ? "临近高危催化"
          : "未来 28 天日历";
      document.getElementById("catalystVolNote").textContent = cr.event_vol_note;

      const tlEl = document.getElementById("catalystTimeline");
      const immPill = document.getElementById("imminentCatalystPill");
      if (immPill) {
        const soonEv = (cr.events || []).find((ev) => Number.isFinite(ev.days_left) && ev.days_left >= 0 && ev.days_left <= 5 && (ev.impact === "high" || ev.days_left <= 1));
        if (soonEv) {
          immPill.hidden = false;
          immPill.className = `imminent-pill${soonEv.days_left <= 2 && soonEv.impact === "high" ? " is-urgent" : ""}`;
          immPill.textContent = `临近催化：${soonEv.title}（${soonEv.countdown}）`;
        } else {
          immPill.hidden = true;
        }
      }
      if (tlEl) {
        const evs28 = (cr.events || [])
          .filter((ev) => Number.isFinite(ev.days_left) && ev.days_left >= 0 && ev.days_left <= 28)
          .sort((a, b) => a.days_left - b.days_left);
        let prevPct = -99;
        let stagger = 0;
        const dotsHtml = evs28
          .map((ev) => {
            const leftPct = Math.max(2, Math.min(98, (ev.days_left / 28) * 100));
            if (leftPct - prevPct < 6.5) {
              stagger = stagger === 0 ? 1 : stagger === 1 ? -1 : 0;
            } else {
              stagger = 0;
            }
            prevPct = leftPct;
            const staggerCls = stagger === 1 ? " cat-dot-up" : stagger === -1 ? " cat-dot-dn" : "";
            const dotCls =
              ev.days_left <= 2 && ev.impact === "high"
                ? "cat-dot cat-dot-soon"
                : ev.impact === "high"
                  ? "cat-dot cat-dot-high"
                  : "cat-dot";
            const tip = `${ev.title} (${ev.date}, ${ev.countdown})`;
            return `<span class="${dotCls}${staggerCls}" style="left:${leftPct.toFixed(1)}%" title="${dsEsc(tip)}" aria-label="${dsEsc(tip)}"></span>`;
          })
          .join("");
        const ticksHtml = [0, 7, 14, 21, 28]
          .map((d) => {
            const cls = d === 0 ? " tick-first" : d === 28 ? " tick-last" : "";
            return `<span class="meter-tick${cls}" style="left:${((d / 28) * 100).toFixed(1)}%">${d === 0 ? "今天" : `${d} 天`}</span>`;
          })
          .join("");
        tlEl.innerHTML = `<div class="cat-tl-track">${dotsHtml}</div><div class="meter-ticks">${ticksHtml}</div>`;
      }

      document.getElementById("catalystEventsList").innerHTML = (cr.events || [])
        .map((ev) => {
          const badgeCls =
            ev.days_left <= 2 && ev.impact === "high"
              ? "countdown-badge countdown-soon"
              : ev.impact === "high"
                ? "countdown-badge countdown-high"
                : "countdown-badge";
          return `<div class="event-row">
            <div class="event-main">
              <span class="event-title">${dsEsc(ev.title)}</span>
              <span class="event-meta">${dsEsc(ev.date)} · ${dsEsc(ev.category)}</span>
            </div>
            <span class="${badgeCls}">${dsEsc(ev.countdown)}</span>
          </div>`;
        })
        .join("");
    } else {
      for (const id of ["catalystRiskBadge", "catalystTimeline", "catalystEventsList"]) document.getElementById(id)?.replaceChildren();
      document.getElementById("catalystVolNote").textContent = "催化日历" + missing;
    }

    // 模组 3：板块分化与市场广度
    const sb = mods?.sector_breadth;
    if (sb) {
      document.getElementById("breadthRegimeTag").textContent = sb.regime_tag;
      const sp20 = sb.rsp_spy_20d_pct != null ? fmtSignedPct(sb.rsp_spy_20d_pct, 2) : "--";
      document.getElementById("breadthSpreadNote").textContent = `RSP/SPY 20日广度差 ${sp20}`;
      document.getElementById("breadthDiagnosisText").textContent = sb.diagnosis;

      document.getElementById("sectorBreadthList").innerHTML = (sb.sectors || [])
        .map((s) => {
          const pillCls =
            s.tone === "panic"
              ? "pill-panic"
              : s.tone === "warning"
                ? "pill-warning"
                : s.tone === "calm"
                  ? "pill-calm"
                  : "";
          const ddCls = s.dd_52w_pct <= -15 ? "num-neg" : "";
          const rsiTxt = s.rsi14 != null ? s.rsi14.toFixed(1) : "--";
          const pxTxt = s.price_display || (Number.isFinite(s.last) ? `$${s.last.toFixed(2)}` : "价格待补");
          const ddTxt = Number.isFinite(s.dd_52w_pct) ? s.dd_52w_pct.toFixed(1) + "%" : "—";
          return `<div class="sector-row">
            <div class="sector-left">
              <div class="sector-title-line">
                <span class="sector-sym">${s.symbol}</span>
                <span class="sector-cn">${s.name} · ${pxTxt}</span>
              </div>
              <span class="sector-sub">RSI(14) ${rsiTxt} · 距200日线 ${fmtSignedPct(s.vs_ma200_pct, 1)} · 5日 ${fmtSignedPct(s.chg_5d_pct, 1)}</span>
              <span class="dd-track" aria-hidden="true"><span class="dd-fill dd-${s.tone || "calm"}" style="width:${Number.isFinite(s.dd_52w_pct) ? Math.min(100, Math.abs(s.dd_52w_pct) / 50 * 100).toFixed(1) : 0}%"></span><span class="dd-mark" style="left:20%"></span><span class="dd-mark" style="left:40%"></span></span>
            </div>
            <div class="sector-metrics">
              <strong class="sector-dd ${ddCls}">${ddTxt}</strong>
              <span class="level-pill ${pillCls || "pill-calm"}">${s.state_tag}</span>
            </div>
          </div>`;
        })
        .join("");
    } else {
      for (const id of ["breadthRegimeTag", "breadthSpreadNote", "sectorBreadthList"]) document.getElementById(id).replaceChildren();
      document.getElementById("breadthDiagnosisText").textContent = "板块广度数据" + missing;
    }

    // 模组 4：跨资产流动性病灶诊断（顶部 5 格警报方格 + 每项状态点与迷你横条）
    const ca = mods?.cross_asset_stress;
    if (ca) {
      const sc = Number(ca.stress_count) || 0;
      const tc = Math.max(1, Number(ca.total_checks) || 5);
      const pipCls = sc >= 3 ? "sq-panic" : "sq-warn";
      const stPips = Array.from({ length: tc }, (_, i) => `<span class="sq-pip${i < sc ? " " + pipCls : ""}"></span>`).join("");
      document.getElementById("crossStressBadge").innerHTML = `<span class="badge-with-pips">压力警报 ${sc}/${tc} <span class="sq-pips" aria-hidden="true">${stPips}</span></span>`;
      document.getElementById("crossDiagnosisText").textContent = `${ca.primary_cause}。${ca.summary}`;
      document.getElementById("crossAssetList").innerHTML = (ca.items || [])
        .map((it) => {
          const stateCls = it.is_proxy ? "st-proxy" : it.stress ? "st-warn" : "st-calm";
          const barW = it.is_proxy ? 45 : it.stress ? 88 : 28;
          return `<div class="cross-row">
            <div class="cross-left">
              <span class="cross-name">${dsEsc(it.name)}</span>
              <span class="cross-sub">${dsEsc(it.sub)}</span>
            </div>
            <div class="cross-right">
              <div class="cross-val-line">
                <span class="cross-dot ${stateCls}" aria-hidden="true"></span>
                <span class="cross-val">${dsEsc(it.display)}</span>
                <span class="level-pill ${it.is_proxy ? "pill-proxy" : it.stress ? "pill-warning" : "pill-calm"}">${dsEsc(it.tag)}</span>
              </div>
              <span class="cross-mini-track" aria-hidden="true"><span class="cross-mini-fill ${stateCls}" style="width:${barW}%"></span></span>
            </div>
          </div>`;
        })
        .join("");
    } else {
      for (const id of ["crossStressBadge", "crossAssetList"]) document.getElementById(id).replaceChildren();
      document.getElementById("crossDiagnosisText").textContent = "跨资产数据" + missing;
    }

    // 模组 1：历史最相似截面匹配 Top 5（显式展示匹配维度数与各期限有效样本数，数据不足时诚实提示）
    const am = mods?.analog_matcher;
    if (am) {
      if (am.insufficient_data || !am.matches || am.matches.length === 0) {
        document.getElementById("analogSampleMeta").textContent = "数据不足";
        document.getElementById("anaTopSim").textContent = "数据不足";
        document.getElementById("anaTopDate").textContent = am.feature_note || "有效输入维度不足，暂不匹配";
        document.getElementById("anaSpy60d").textContent = "--";
        document.getElementById("anaSpy20d").textContent = "有效样本 0";
        document.getElementById("anaSpy1y").textContent = "--";
        document.getElementById("anaSpyWin1y").textContent = "有效样本 0";
        document.getElementById("anaSoxx1y").textContent = "--";
        document.getElementById("anaWorst20d").textContent = "--";
        document.getElementById("analogTableBody").innerHTML =
          `<tr><td colspan="9">${am.feature_note || "当前有效输入指标不足，无法执行相似历史匹配。"}</td></tr>`;
      } else {
        const sm = am.summary || {};
        document.getElementById("analogSampleMeta").textContent =
          `检索 ${am.sample_days || 0} 日 · 输入 ${am.input_dims || 7}/${am.total_dims || 7} 维`;
        document.getElementById("anaTopSim").textContent =
          sm.top_similarity_pct != null ? `${sm.top_similarity_pct.toFixed(1)}%` : "--%";
        document.getElementById("anaTopDate").textContent = am.matches[0]
          ? `${am.matches[0].date}（${am.matches[0].dims_label || "7/7 维"}）`
          : "历史先例";

        const el60 = document.getElementById("anaSpy60d");
        el60.textContent = `${fmtSignedPct(sm.spy_avg_60d_pct, 1)} / ${fmtSignedPct(sm.spy_avg_1y_pct, 1)}`;
        el60.className = `bm-num ${(sm.spy_avg_1y_pct || 0) >= 0 ? "num-pos" : "num-neg"}`;
        document.getElementById("anaSpy20d").textContent =
          `标普 1年 ${sm.spy_pos_1y ?? 0}/${sm.spy_n_1y ?? 0} 为正 · 60日 ${sm.spy_pos_60d ?? 0}/${sm.spy_n_60d ?? 0} 为正`;

        const elMae = document.getElementById("anaSpy1y");
        elMae.textContent = sm.soxl_worst_mae60_pct != null ? `${sm.soxl_worst_mae60_pct.toFixed(1)}%` : "--";
        elMae.className = `bm-num ${(sm.soxl_worst_mae60_pct || 0) < 0 ? "num-neg" : ""}`;
        document.getElementById("anaSpyWin1y").textContent =
          `同期标普 20日最深续跌 ${sm.worst_20d_dd_pct != null ? sm.worst_20d_dd_pct.toFixed(1) + "%" : "--"}`;

        const elSoxl = document.getElementById("anaSoxx1y");
        elSoxl.textContent = fmtSignedPct(sm.soxl_avg_1y_pct, 1);
        elSoxl.className = `bm-num ${(sm.soxl_avg_1y_pct || 0) >= 0 ? "num-pos" : "num-neg"}`;
        document.getElementById("anaWorst20d").textContent =
          `SOXL 60日均值 ${fmtSignedPct(sm.soxl_avg_60d_pct, 1)} · 1年 ${sm.soxl_pos_1y ?? 0}/${sm.soxl_n_1y ?? 0} 为正`;

        const fmtCellRet = (v) => {
          if (v == null || isNaN(v)) return `<td class="ret-cell-na">--</td>`;
          const cls = v >= 0 ? "ret-cell-pos" : "ret-cell-neg";
          return `<td class="${cls}">${fmtSignedPct(v, 1)}</td>`;
        };
        const resBadge = (tag) => {
          const cls = tag === "全面共振" ? "res-badge-full" : tag === "局部科技回调" ? "res-badge-local" : "res-badge-calm";
          return `<span class="res-badge-inline ${cls}">${dsEsc(tag || "震荡")}</span>`;
        };

        document.getElementById("analogTableBody").innerHTML = am.matches
          .map((m) => {
            const simW = Math.max(0, Math.min(100, Number(m.similarity_pct) || 0));
            return `<tr>
              <td><strong>${dsEsc(m.date)}</strong>${resBadge(m.resonance_tag)}<span class="era-sub">${dsEsc(m.era)}</span></td>
              <td>
                <div class="sim-cell">
                  <strong>${simW.toFixed(1)}%</strong>
                  <span class="sim-bar-track" aria-hidden="true"><span class="sim-bar-fill" style="width:${simW.toFixed(1)}%"></span></span>
                  <span class="era-sub">匹配 ${dsEsc(m.dims_label || "7/7 维")}</span>
                </div>
              </td>
              <td>${m.vix != null ? m.vix.toFixed(1) : "--"}</td>
              <td class="num-neg">${m.spy_dd_pct != null ? m.spy_dd_pct.toFixed(1) + "%" : "--"}</td>
              <td class="${(m.aapl_dd_pct ?? 0) <= -12 ? "num-neg" : ""}">${m.aapl_dd_pct != null ? m.aapl_dd_pct.toFixed(1) + "%" : "--"}</td>
              <td class="num-neg">${m.soxx_dd_pct != null ? m.soxx_dd_pct.toFixed(1) + "%" : "--"}</td>
              ${fmtCellRet(m.spy_fwd_1y_pct)}
              ${fmtCellRet(m.soxl_mae_60d_pct)}
              ${fmtCellRet(m.soxl_fwd_1y_pct)}
            </tr>`;
          })
          .join("");
      }
    } else {
      for (const id of ["anaTopSim", "anaTopDate", "anaSpy60d", "anaSpy20d", "anaSpy1y", "anaSpyWin1y", "anaSoxx1y", "anaWorst20d", "analogTableBody"]) document.getElementById(id).replaceChildren();
      document.getElementById("analogSampleMeta").textContent = "相似历史数据" + missing;
    }
  }

  // ---------- 深层情绪四维雷达（纯 HTML/SVG 可视化，零外部依赖） ----------
  function dsEsc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  const dsNum = (v) => typeof v === "number" && Number.isFinite(v);
  const dsClamp = (v) => Math.max(0, Math.min(1, v));
  const dsSigned = (v, d = 1, suf = "") => (dsNum(v) ? `${v > 0 ? "+" : v < 0 ? "-" : ""}${Math.abs(v).toFixed(d)}${suf}` : "--");

  function deepStatusPill(tag) {
    if (!tag) return "pill-proxy";
    if (tag === "显现利空钝化特征") return "pill-calm";
    if (/(深度出清|极度|拥挤|深度超卖)/.test(tag)) return "pill-panic";
    if (/(去杠杆|升温|分化|初现|尚未|反攻)/.test(tag)) return "pill-warning";
    return "pill-calm";
  }

  function vizBlock(title, note, body) {
    return `<div class="viz-block"><div class="viz-head"><span class="viz-title">${dsEsc(title)}</span>${
      note ? `<span class="viz-note">${dsEsc(note)}</span>` : ""
    }</div>${body}</div>`;
  }

  // 分区刻度条：zones = [{ to, tone }]，tone 为 calm / warn / panic / neutral
  function meterHtml({ min, max, value, zones = [], ticks = [], valueText = "--", tone = "" }) {
    const pct = (v) => dsClamp((v - min) / (max - min)) * 100;
    let prev = min;
    const segs = zones
      .map((z) => {
        const end = Math.min(z.to, max);
        const w = ((end - prev) / (max - min)) * 100;
        prev = end;
        return `<span class="meter-zone zone-${z.tone}" style="width:${w.toFixed(2)}%"></span>`;
      })
      .join("");
    let marker = "";
    if (dsNum(value)) {
      const p = pct(value);
      const edge = p < 12 ? " edge-l" : p > 88 ? " edge-r" : "";
      marker = `<span class="meter-marker" style="left:${p.toFixed(2)}%"><span class="meter-marker-label${edge} ${tone}">${dsEsc(valueText)}</span></span>`;
    }
    const tickHtml = ticks
      .map((t) => {
        const edge = t.at <= min ? " tick-first" : t.at >= max ? " tick-last" : "";
        return `<span class="meter-tick${edge}" style="left:${pct(t.at).toFixed(2)}%">${dsEsc(t.label)}</span>`;
      })
      .join("");
    return `<div class="meter"><div class="meter-bar">${segs}${marker}</div><div class="meter-ticks">${tickHtml}</div></div>`;
  }

  // 以 0 为中轴的双向条
  function divergeRow(label, value, range, text) {
    const w = dsNum(value) ? dsClamp(Math.abs(value) / range) * 50 : 0;
    const neg = (value ?? 0) < 0;
    const style = neg ? `right:50%;width:${w.toFixed(2)}%` : `left:50%;width:${w.toFixed(2)}%`;
    return `<div class="dv-row"><span class="dv-label">${dsEsc(label)}</span><div class="dv-track"><span class="dv-axis"></span><span class="dv-fill ${
      neg ? "dv-neg" : "dv-pos"
    }" style="${style}"></span></div><span class="dv-val ${dsNum(value) ? (neg ? "num-neg" : "num-pos") : ""}">${dsEsc(text)}</span></div>`;
  }

  // 百分比条 + 警戒刻线
  function pctRow(label, pct, mark, tone) {
    const w = dsNum(pct) ? dsClamp(pct / 100) * 100 : 0;
    return `<div class="dv-row"><span class="dv-label">${dsEsc(label)}</span><div class="pct-track"><span class="pct-fill tone-${tone}" style="width:${w.toFixed(1)}%"></span>${
      dsNum(mark) ? `<span class="pct-mark" style="left:${mark}%"></span>` : ""
    }</div><span class="dv-val">${dsNum(pct) ? pct.toFixed(0) + "%" : "--"}</span></div>`;
  }

  function splitRow(e) {
    const bear = dsNum(e.bear_share_pct) ? e.bear_share_pct : 0;
    const bull = 100 - bear;
    return `<div class="split-row">
      <div class="split-head"><span class="dv-label">${dsEsc(e.pair)}</span><span class="split-meta">多 $${(e.bull_dollar_vol_b ?? 0).toFixed(2)}B · 空 $${(e.bear_dollar_vol_b ?? 0).toFixed(2)}B</span></div>
      <div class="split-track"><span class="split-bull" style="width:${bull.toFixed(1)}%"></span><span class="split-bear" style="width:${bear.toFixed(1)}%"></span><span class="split-thr" style="left:68%"></span></div>
      <div class="split-foot"><span>做多 ${bull.toFixed(1)}%</span><span class="${bear >= 32 ? "num-neg" : ""}">做空 ${bear.toFixed(1)}%</span></div>
    </div>`;
  }

  function ctaMatrixHtml(rows) {
    const wins = [20, 50, 100, 200];
    const head = `<span class="cta-cell cta-colhead"></span>${wins.map((w) => `<span class="cta-cell cta-colhead">${w} 日</span>`).join("")}<span class="cta-cell cta-colhead">信号</span>`;
    const body = rows
      .map((r) => {
        const cells = wins
          .map((w) => {
            const it = (r.windows || []).find((x) => x.window === w);
            if (!it) return `<span class="cta-cell cta-na">--</span>`;
            return `<span class="cta-cell ${it.above ? "cta-up" : "cta-dn"}">${dsSigned(it.gap_pct, 1, "%")}</span>`;
          })
          .join("");
        const sc = r.score_pct;
        return `<span class="cta-cell cta-rowhead">${dsEsc(r.symbol)}</span>${cells}<span class="cta-cell cta-score ${sc <= -40 ? "num-neg" : sc >= 40 ? "num-pos" : ""}">${dsSigned(sc, 0, "%")}</span>`;
      })
      .join("");
    return `<div class="cta-matrix" role="table" aria-label="CTA 趋势矩阵">${head}${body}</div>`;
  }

  function termCurveSvg(curve) {
    const pts = [["9 日", curve.vix9d], ["30 日", curve.vix], ["3 个月", curve.vix3m], ["6 个月", curve.vix6m]].filter((p) => dsNum(p[1]));
    if (pts.length < 2) return `<p class="tile-note">波动率曲面数据待同步</p>`;
    const W = 320, H = 136, pl = 18, pr = 18, pt = 30, pb = 28;
    const vals = pts.map((p) => p[1]);
    let lo = Math.min(...vals), hi = Math.max(...vals);
    const pad = Math.max(0.8, (hi - lo) * 0.3);
    lo -= pad;
    hi += pad;
    const x = (i) => pl + (i / (pts.length - 1)) * (W - pl - pr);
    const y = (v) => pt + (1 - (v - lo) / (hi - lo)) * (H - pt - pb);
    const inv = dsNum(curve.vix9d) && dsNum(curve.vix) && curve.vix9d > curve.vix;
    const anchor = (i) => (i === 0 ? "start" : i === pts.length - 1 ? "end" : "middle");
    const line = pts.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
    const area = `${line} L${x(pts.length - 1).toFixed(1)},${H - pb} L${x(0).toFixed(1)},${H - pb} Z`;
    const marks = pts
      .map(
        (p, i) =>
          `<circle class="term-dot${inv ? " inv" : ""}" cx="${x(i).toFixed(1)}" cy="${y(p[1]).toFixed(1)}" r="4"/>` +
          `<text class="svg-val" x="${x(i).toFixed(1)}" y="${(y(p[1]) - 10).toFixed(1)}" text-anchor="${anchor(i)}">${p[1].toFixed(2)}</text>` +
          `<text class="svg-axis" x="${x(i).toFixed(1)}" y="${H - 8}" text-anchor="${anchor(i)}">${p[0]}</text>`
      )
      .join("");
    return `<svg class="term-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="VIX 期限结构曲线">
      <line class="svg-base" x1="${pl}" x2="${W - pr}" y1="${H - pb}" y2="${H - pb}"/>
      <path class="${inv ? "term-area-inv" : "term-area"}" d="${area}"/>
      <path class="term-line${inv ? " inv" : ""}" d="${line}"/>${marks}</svg>`;
  }

  function priceLadderHtml(pw, spot, cw, flip) {
    if (!dsNum(pw) || !dsNum(cw) || !dsNum(spot)) return `<p class="tile-note">期权墙数据待同步</p>`;
    const vals = [pw, spot, cw];
    if (dsNum(flip)) vals.push(flip);
    const lo = Math.min(...vals) * 0.985;
    const hi = Math.max(...vals) * 1.015;
    const pos = (v) => ((v - lo) / (hi - lo)) * 100;
    const pin = (cls, at, title, val, sub) =>
      `<span class="ladder-pin ${cls}" style="left:${pos(at).toFixed(2)}%"><span class="pin-label"><b>${title}</b><span>${val}</span>${sub ? `<em>${sub}</em>` : ""}</span></span>`;
    const flipPin = dsNum(flip)
      ? pin("pin-flip", flip, "翻转线", `$${flip.toFixed(0)}`, dsSigned((flip / spot - 1) * 100, 1, "%"))
      : "";
    const pwDist = ((pw / spot - 1) * 100).toFixed(1);
    const cwDist = ((cw / spot - 1) * 100).toFixed(1);
    const flipDesc = dsNum(flip)
      ? `<li><strong>Gamma 翻转线 $${flip.toFixed(1)}（${spot >= flip ? "现价在其上方" : "现价已跌破其下方"}）</strong>：站稳其上做市商高抛低吸压制振幅；跌破其下转入负 Gamma，做市商顺势追杀放大日内波动。</li>`
      : "";
    return `<div class="ladder"><div class="ladder-track">
      <span class="ladder-range" style="left:${pos(pw).toFixed(2)}%;width:${(pos(cw) - pos(pw)).toFixed(2)}%"></span>
      ${pin("pin-put", pw, "Put 墙", `$${pw.toFixed(0)}`, dsSigned((pw / spot - 1) * 100, 1, "%"))}
      ${flipPin}
      ${pin("pin-spot", spot, "现价", `$${spot.toFixed(1)}`, "")}
      ${pin("pin-call", cw, "Call 墙", `$${cw.toFixed(0)}`, dsSigned((cw / spot - 1) * 100, 1, "%"))}
    </div></div>
    <ul class="wall-guide">
      <li><strong>Put 墙 $${pw.toFixed(0)}（${pwDist}%）</strong>：看跌持仓最密集区；临近时做市商平仓托底形成第一支撑，若放量有效跌破易触发对冲卖压放大（破墙踩踏）。</li>
      ${flipDesc}
      <li><strong>Call 墙 $${cw.toFixed(0)}（+${cwDist}%）</strong>：看涨持仓压顶区；逼近时做市商逢高减仓常形成短线强阻力，放量突破则易引发轧空加速。</li>
    </ul>`;
  }

  function breadthColumnsHtml(days) {
    if (!days || !days.length) return `<p class="tile-note">逐日广度序列待下一轮扫描</p>`;
    const cols = days
      .map((d) => {
        const div = Boolean(d.divergent);
        const cap = !div && (d.down_vol_pct >= 88 || d.down_cnt_pct >= 88);
        const thr = !div && (d.up_vol_pct >= 88 || d.up_cnt_pct >= 88);
        const cls = div ? "bc-div" : cap ? "bc-cap" : thr ? "bc-thr" : "";
        const flag = div ? "分歧" : cap ? "投降" : thr ? "反攻" : "";
        return `<div class="bc-col ${cls}" title="${dsEsc(d.date)} 上涨成交 ${d.up_vol_pct}% / 下跌成交 ${d.down_vol_pct}%（下跌家数 ${d.down_cnt_pct}%）">
          <span class="bc-bar"><span class="bc-up" style="height:${dsClamp(d.up_vol_pct / 100) * 100}%"></span><span class="bc-dn" style="height:${dsClamp(d.down_vol_pct / 100) * 100}%"></span></span>
          <span class="bc-flag">${flag}</span><span class="bc-date">${dsEsc(String(d.date).slice(8))}</span></div>`;
      })
      .join("");
    return `<div class="bc-chart">${cols}</div><div class="bc-legend"><span><i class="swatch-up"></i>上涨成交额占比</span><span><i class="swatch-dn"></i>下跌成交额占比</span></div>`;
  }

  function pipsRow(label, n, max, thr) {
    const cnt = dsNum(n) ? n : 0;
    const pips = Array.from({ length: max }, (_, i) => `<span class="pip${i < cnt ? " on" : ""}${i === thr - 1 ? " thr" : ""}"></span>`).join("");
    return `<div class="dv-row"><span class="dv-label">${dsEsc(label)}</span><span class="pips">${pips}</span><span class="dv-val">${cnt} 次</span></div>`;
  }

  function renderDeepSentiment(snap) {
    const ds = snap?.deep_sentiment;
    const metaEl = document.getElementById("deepSentimentMeta");
    if (!metaEl) return;
    const loading = ds?.updating;
    const retry = ds?.refresh_failed_at ? `上次刷新失败，${Math.max(0, Math.ceil(ds.retry_after_seconds || 0))} 秒后可重试` : "";
    const updated = ds?.updated_at ? (ds.stale ? ds.cached === false ? "最近尝试 " : "上次有效 " : "更新 ") + ds.updated_at.slice(5, 16) : "";
    const hasData = Boolean(ds?.positioning || ds?.options_micro || ds?.internal_breadth || ds?.narrative_reflex);
    metaEl.textContent = [hasData ? updated : "四维深层数据待同步", loading ? "后台刷新中" : retry || (ds?.stale ? "行情待更新" : hasData ? "20 分钟缓存" : "")].filter(Boolean).join(" · ");
    if (!hasData) {
      for (const prefix of ["dsPos", "dsOpt", "dsBreadth", "dsNarr"]) {
        const status = document.getElementById(prefix + "Status");
        status.textContent = "待数据";
        status.className = "level-pill pill-proxy";
        document.getElementById(prefix + "Summary").replaceChildren();
        document.getElementById(prefix + "Viz").replaceChildren();
      }
      document.querySelectorAll("#dsStrip .level-pill").forEach(el => {
        el.textContent = "待数据";
        el.className = "level-pill pill-proxy";
      });
      renderSoxlResonance(snap);
      renderHumanPendulum(snap);
      return;
    }

    const pos = ds.positioning || {};
    const opt = ds.options_micro || {};
    const br = ds.internal_breadth || {};
    const nr = ds.narrative_reflex || {};

    const hpLayer = ds.human_pendulum || {};
    const hpStripMeta = {
      status_tag: dsNum(hpLayer.pendulum_score)
        ? `${hpLayer.stage_label || "钟摆"} (${hpLayer.pendulum_score >= 0 ? "+" : ""}${hpLayer.pendulum_score.toFixed(0)})`
        : "测算中",
    };
    const stripItems = [
      ["人性钟摆", hpStripMeta, "pendulum"],
      ["期权与 L2", opt, "soxl-opt"],
      ["广度与 TICK", br, "breadth"],
      ["筹码与宏观", pos, "positioning"],
      ["叙事与催化", nr, "narrative"],
    ];
    const activeDeepTab = state.activeDeepTab || "pendulum";
    document.getElementById("dsStrip").innerHTML = stripItems
      .map(
        ([name, l, tabKey]) =>
          `<button class="ds-strip-cell ds-strip-btn${tabKey === activeDeepTab ? " is-active" : ""}" data-jump-deep="${tabKey}" role="tab" aria-selected="${tabKey === activeDeepTab ? "true" : "false"}" type="button"><span class="fact-label">${name}</span><span class="level-pill ${deepStatusPill(l.status_tag)}">${dsEsc(l.status_tag || "待同步")}</span></button>`
      )
      .join("");

    const setHead = (pillId, sumId, layer) => {
      const pill = document.getElementById(pillId);
      pill.textContent = layer.status_tag || "待同步";
      pill.className = `level-pill ${deepStatusPill(layer.status_tag)}`;
      document.getElementById(sumId).textContent = layer.summary || "数据待同步";
    };

    // 1) 筹码与仓位出清
    setHead("dsPosStatus", "dsPosSummary", pos);
    let h = "";
    if (pos.cta_by_symbol?.length) {
      h += vizBlock("CTA 趋势矩阵：现价距均线", `综合 ${dsSigned(pos.cta_score_pct, 0, "%")}`, ctaMatrixHtml(pos.cta_by_symbol));
    } else if (dsNum(pos.cta_score_pct)) {
      h += vizBlock("CTA 趋势仓位", "", divergeRow("综合信号", pos.cta_score_pct, 100, dsSigned(pos.cta_score_pct, 0, "%")));
    }
    const lev = pos.vol_ctrl_leverage;
    h += vizBlock(
      "Vol-Control 机械杠杆",
      `RV20 ${dsNum(pos.rv20_pct) ? pos.rv20_pct.toFixed(1) + "%" : "--"} · 5 日 ${dsSigned(pos.vol_ctrl_5d_chg_pts, 1, "pt")}`,
      meterHtml({
        min: 0.25, max: 1.5, value: lev,
        zones: [{ to: 0.65, tone: "panic" }, { to: 1.0, tone: "warn" }, { to: 1.5, tone: "calm" }],
        ticks: [{ at: 0.25, label: "0.25x" }, { at: 0.65, label: "0.65x 去杠杆线" }, { at: 1.0, label: "1.0x" }, { at: 1.5, label: "1.5x" }],
        valueText: dsNum(lev) ? `${lev.toFixed(2)}x` : "--",
        tone: dsNum(lev) && lev <= 0.65 ? "num-neg" : "",
      })
    );
    const cotRows = [["标普 E-Mini", pos.cot_sp500], ["纳指 Mini", pos.cot_nasdaq], ["VIX 期货", pos.cot_vix]]
      .map(([n, c]) => divergeRow(n, c?.lev_fund_net_pct_oi, 25, dsSigned(c?.lev_fund_net_pct_oi, 1, "%")))
      .join("");
    h += vizBlock("CFTC 杠杆基金净仓（占持仓量）", pos.cot_sp500?.report_date ? `周报 ${pos.cot_sp500.report_date}` : "", cotRows);
    const levEtfs = [pos.semi_lev_etf, pos.ndx_lev_etf].filter(Boolean);
    if (levEtfs.length) h += vizBlock("3x 杠杆 ETF 成交额多空占比", "虚线为 32% 空头拥挤线", levEtfs.map(splitRow).join(""));
    const ibEq = snap.ibkr_pulse?.equities;
    if (ibEq && Object.keys(ibEq).length) {
      const shSyms = ["SPY", "QQQ", "SOXL", "SMH", "HYG"].filter((k) => ibEq[k] && dsNum(ibEq[k].shortable_shares));
      if (shSyms.length) {
        const fmtSh = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(2)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(0)}K` : String(n));
        const shCells = shSyms
          .map((k) => {
            const it = ibEq[k];
            const tight = it.shortable_status === "极度紧缺" ? "num-neg" : "";
            return `<div class="stat-cell"><span class="fact-label">${k} · ${dsEsc(it.shortable_status)}</span><strong class="${tight}">${fmtSh(it.shortable_shares)}</strong></div>`;
          })
          .join("");
        h += vizBlock(
          "IBKR 融券可借股数（空头拥挤度）",
          `IBKR 实时 Tick 236 · ${dsEsc((snap.ibkr_pulse?.updated_at || "").slice(11, 16))}`,
          `<div class="stat-trio">${shCells}</div>`
        );
      }
    }
    document.getElementById("dsPosViz").innerHTML = h;

    // 2) 期权微观结构
    setHead("dsOptStatus", "dsOptSummary", opt);
    const curve = opt.curve || {};
    const gex = opt.gex || {};
    const r9 = curve.vix9d_vix_ratio;
    h = vizBlock("VIX 期限结构", dsNum(r9) ? `9 日 / 30 日 ${r9.toFixed(2)}x${r9 >= 1.05 ? " 前端倒挂" : ""}` : "", termCurveSvg(curve));
    const g = gex.net_gex_million;
    const gexSrc = String(gex.source || "").startsWith("ibkr") ? " · IBKR OPRA" : "";
    h += vizBlock(
      "SPY 做市商净 Gamma",
      `${gex.gamma_regime || ""}${gexSrc}`,
      divergeRow("每 1% 波动", g, 4000, dsNum(g) ? `${g < 0 ? "-" : "+"}$${Math.abs(Math.round(g))}M` : "--")
    );
    const flipTag = dsNum(gex.gamma_flip) ? ` · 翻转线 $${gex.gamma_flip.toFixed(0)}` : "";
    h += vizBlock(
      "期权墙、Gamma 翻转线与机制影响",
      `近 3 期到期${dsNum(gex.near_oi_pcr) ? ` · 持仓 PCR ${gex.near_oi_pcr.toFixed(2)}` : ""}${flipTag}`,
      priceLadderHtml(gex.put_wall, gex.spot ?? snap.raw_metrics?.spy_last, gex.call_wall, gex.gamma_flip)
    );
    const pcr = opt.equity_pcr_5d;
    h += vizBlock(
      "5 日个股 Put/Call",
      "",
      meterHtml({
        min: 0.4, max: 1.2, value: pcr,
        zones: [{ to: 0.65, tone: "neutral" }, { to: 0.85, tone: "warn" }, { to: 1.2, tone: "panic" }],
        ticks: [{ at: 0.4, label: "0.40" }, { at: 0.65, label: "0.65" }, { at: 0.85, label: "0.85 恐慌线" }, { at: 1.2, label: "1.20" }],
        valueText: dsNum(pcr) ? pcr.toFixed(3) : "--",
        tone: dsNum(pcr) && pcr >= 0.85 ? "num-neg" : "",
      })
    );
    h += vizBlock(
      "SKEW 尾部偏度",
      "",
      meterHtml({
        min: 110, max: 160, value: opt.skew,
        zones: [{ to: 130, tone: "neutral" }, { to: 145, tone: "warn" }, { to: 160, tone: "panic" }],
        ticks: [{ at: 110, label: "110" }, { at: 130, label: "130" }, { at: 145, label: "145 尾部警戒" }, { at: 160, label: "160" }],
        valueText: dsNum(opt.skew) ? opt.skew.toFixed(1) : "--",
        tone: dsNum(opt.skew) && opt.skew >= 145 ? "num-neg" : "",
      })
    );
    const ibLiq = snap.ibkr_pulse?.liquidity;
    if (ibLiq && (ibLiq.SPY || ibLiq.QQQ)) {
      const liqCells = ["SPY", "QQQ"]
        .filter((k) => ibLiq[k])
        .map((k) => {
          const it = ibLiq[k];
          const sp = dsNum(it.spread_bps) ? `${it.spread_bps.toFixed(2)} bps` : "--";
          const dp = dsNum(it.total_depth_shares) && it.total_depth_shares > 0 ? ` · ${it.total_depth_shares} 股` : "";
          const imb = dsNum(it.imbalance_pct) ? ` · 盘口 ${it.imbalance_pct >= 0 ? "+" : ""}${it.imbalance_pct.toFixed(0)}%` : "";
          const warnCls = it.liquidity_tag === "流动性紧张" ? "num-neg" : "";
          return `<div class="stat-cell"><span class="fact-label">${k} 点差 / L2 深度</span><strong class="${warnCls}">${sp}${dp}</strong><span class="fact-sub">${dsEsc(it.liquidity_tag || "")}${imb}</span></div>`;
        })
        .join("");
      h += vizBlock("盘口微结构与 L2 流动性", "IBKR NBBO + SMART L2", `<div class="stat-trio">${liqCells}</div>`);
    }
    document.getElementById("dsOptViz").innerHTML = h;

    // 3) 内部广度与 90% 投降日
    setHead("dsBreadthStatus", "dsBreadthSummary", br);
    const tone50 = (v, lo, mid) => (!dsNum(v) ? "neutral" : v <= lo ? "panic" : v <= mid ? "warn" : "calm");
    const lowTone = (v) => (!dsNum(v) ? "neutral" : v >= 15 ? "panic" : v >= 8 ? "warn" : "calm");
    h = vizBlock(
      "核心 50 强均线站位",
      `样本 ${br.sample_size ?? "--"} 只 · 刻线为超卖参考`,
      pctRow("站上 50 日线", br.pct_above_ma50, 30, tone50(br.pct_above_ma50, 30, 50)) +
        pctRow("站上 200 日线", br.pct_above_ma200, 35, tone50(br.pct_above_ma200, 35, 55)) +
        pctRow("近 52 周新低", br.pct_near_52w_low, 15, lowTone(br.pct_near_52w_low))
    );
    const days = br.daily_10d || [];
    h += vizBlock(
      "近 10 日成交额广度",
      days.length ? `${days[0].date.slice(5)} 至 ${days[days.length - 1].date.slice(5)} · 88% 以上标记` : "",
      breadthColumnsHtml(days)
    );
    const hl = br.nyse_net_52w_hl_pct;
    const sh = br.safe_haven_20d_spread_pct;
    h += vizBlock(
      "NYSE 全市场",
      "CNN 官方子指标",
      `<div class="stat-trio">
        <div class="stat-cell"><span class="fact-label">52 周净新高</span><strong class="${dsNum(hl) && hl < -3 ? "num-neg" : ""}">${dsSigned(hl, 2, "%")}</strong></div>
        <div class="stat-cell"><span class="fact-label">McClellan 广度</span><strong>${dsNum(br.nyse_mcclellan) ? br.nyse_mcclellan.toFixed(1) : "--"}</strong></div>
        <div class="stat-cell"><span class="fact-label">20 日股债避险差</span><strong class="${dsNum(sh) && sh < 0 ? "num-neg" : ""}">${dsSigned(sh, 2, "%")}</strong></div>
      </div>`
    );
    const ibBr = snap.ibkr_pulse?.nyse_breadth;
    if (ibBr && (ibBr.tick || ibBr.trin)) {
      const tk = ibBr.tick || {};
      const tr = ibBr.trin || {};
      const tkVal = dsNum(tk.live) ? tk.live : tk.close;
      const trVal = dsNum(tr.live) ? tr.live : tr.close;
      const tkExt = dsNum(tk.low) && dsNum(tk.high) ? `区间 ${tk.low.toFixed(0)} / +${tk.high.toFixed(0)}` : "";
      const trExt = dsNum(tr.high) ? `盘中高 ${tr.high.toFixed(2)}` : "";
      h += vizBlock(
        "NYSE 官方盘中广度（TICK / TRIN）",
        `${dsEsc(ibBr.status_tag || "")} · IBKR NYSE${tk.date ? ` (${dsEsc(tk.date)})` : ""}`,
        `<div class="stat-trio">
          <div class="stat-cell"><span class="fact-label">TICK-NYSE</span><strong class="${dsNum(tk.low) && tk.low <= -1000 ? "num-neg" : ""}">${dsNum(tkVal) ? (tkVal >= 0 ? "+" : "") + tkVal.toFixed(0) : "--"}</strong><span class="fact-sub">${tkExt}</span></div>
          <div class="stat-cell"><span class="fact-label">TRIN 阿姆氏</span><strong class="${dsNum(trVal) && trVal >= 2.0 ? "num-neg" : ""}">${dsNum(trVal) ? trVal.toFixed(2) : "--"}</strong><span class="fact-sub">${trExt}</span></div>
        </div>`
      );
    }
    document.getElementById("dsBreadthViz").innerHTML = h;

    // 4) 叙事拥挤度与利空钝化
    setHead("dsNarrStatus", "dsNarrSummary", nr);
    const fd = nr.fear_density_pct;
    const hhi = nr.concentration_pct;
    h = vizBlock(
      "媒体情绪强度",
      `扫描 ${nr.headlines_scanned ?? 0} 条海外头条`,
      pctRow("恐惧词密度", fd, 25, !dsNum(fd) ? "neutral" : fd >= 25 ? "panic" : fd >= 15 ? "warn" : "calm") +
        pctRow("叙事拥挤度", hhi, 35, !dsNum(hhi) ? "neutral" : hhi >= 35 ? "panic" : hhi >= 25 ? "warn" : "calm")
    );
    const themes = (nr.themes || []).slice(0, 4);
    const themeHtml = themes.length
      ? themes
          .map(
            (t) => `<div class="theme-bar-item"><div class="theme-bar-head"><span class="theme-bar-name">${dsEsc(t.label)}</span><span class="theme-bar-pct">${t.share_pct.toFixed(0)}% · ${t.count} 条</span></div><div class="theme-bar-track"><span class="theme-bar-fill" style="width:${Math.max(4, Math.min(100, t.share_pct))}%"></span></div></div>`
          )
          .join("")
      : `<p class="tile-note">当前无单一主导恐慌叙事</p>`;
    h += vizBlock("恐慌叙事主题", nr.dominant_theme ? `主线：${nr.dominant_theme}` : "", `<div class="theme-bars">${themeHtml}</div>`);
    h += vizBlock(
      "利空钝化计数（近 5 日）",
      "描边格为钝化门槛",
      pipsRow("低开反包", nr.gap_reversals_5d, 12, 4) + pipsRow("VIX 逆势回落", nr.vol_crush_days_5d, 5, 2)
    );
    const heads = (nr.sample_headlines || []).slice(0, 3);
    if (heads.length) {
      h += vizBlock("最新头条", "英文原文", `<ul class="headline-list">${heads.map((t) => `<li class="headline-item">${dsEsc(t)}</li>`).join("")}</ul>`);
    }
    document.getElementById("dsNarrViz").innerHTML = h;
    renderSoxlResonance(snap);
    renderHumanPendulum(snap);
  }

  // ---------- 双向人性钟摆与虚拟散户镜像渲染 ----------
  function renderHumanPendulum(snap) {
    const hp = snap?.deep_sentiment?.human_pendulum;
    const gaugeEl = document.getElementById("hpGaugeBox");
    if (!gaugeEl) return;
    if (!hp || hp.insufficient_data || !dsNum(hp.pendulum_score)) {
      for (const id of ["hpInflectionPill", "hpPersonaBadge", "hpWsMechBadge"]) {
        const badge = document.getElementById(id);
        badge.textContent = "待数据";
        badge.className = "level-pill pill-proxy";
      }
      gaugeEl.replaceChildren();
      document.getElementById("hpPersonaViz").replaceChildren();
      document.getElementById("hpWsViz").replaceChildren();
      document.getElementById("hpMonologueBox").replaceChildren();
      return;
    }

    const infPill = document.getElementById("hpInflectionPill");
    infPill.textContent = hp.inflection_tag || hp.zone_tag;
    infPill.className = `level-pill ${hp.inflection_tone === "calm" ? "pill-calm" : hp.inflection_tone === "panic" ? "pill-panic" : hp.inflection_tone === "warning" ? "pill-warning" : "pill-proxy"}`;

    // 双向钟摆刻度尺（-100 到 +100）+ 芯片端 / 大盘苹果端双点拆解
    const toPct = (v) => dsClamp((v + 100) / 200) * 100;
    const mainP = toPct(hp.pendulum_score);
    const edge = mainP < 24 ? " edge-l" : mainP > 76 ? " edge-r" : "";
    const mainTone = hp.pendulum_score <= -45 || hp.pendulum_score >= 60 ? "num-neg" : "";
    const chipDot = dsNum(hp.chip_pendulum)
      ? `<span class="hp-split-dot hp-dot-chip" style="left:${toPct(hp.chip_pendulum).toFixed(1)}%" title="芯片端钟摆 ${dsSigned(hp.chip_pendulum, 1)}"></span>`
      : "";
    const broadDot = dsNum(hp.broad_pendulum)
      ? `<span class="hp-split-dot hp-dot-broad" style="left:${toPct(hp.broad_pendulum).toFixed(1)}%" title="大盘/苹果端钟摆 ${dsSigned(hp.broad_pendulum, 1)}"></span>`
      : "";

    gaugeEl.innerHTML = `<div class="hp-gauge-wrap">
      <div class="hp-gauge-bar">
        <span class="hp-zone-despair"></span>
        <span class="hp-zone-fear"></span>
        <span class="hp-zone-mid"></span>
        <span class="hp-zone-greed"></span>
        <span class="hp-zone-mania"></span>
        <span class="hp-zero-axis"></span>
        ${chipDot}${broadDot}
        <span class="meter-marker" style="left:${mainP.toFixed(1)}%">
          <span class="meter-marker-label${edge} ${mainTone}">${dsSigned(hp.pendulum_score, 1)}（${dsEsc(hp.zone_tag)}）</span>
        </span>
      </div>
      <div class="meter-ticks">
        <span class="meter-tick tick-first" style="left:0%">-100<em class="tick-word"> 极致绝望</em></span>
        <span class="meter-tick" style="left:25%">-50<em class="tick-word"> 恐慌</em></span>
        <span class="meter-tick" style="left:50%">0<em class="tick-word"> 分歧</em></span>
        <span class="meter-tick" style="left:75%">+50<em class="tick-word"> 乐观</em></span>
        <span class="meter-tick tick-last" style="left:100%">+100<em class="tick-word"> 极致亢奋</em></span>
      </div>
      <div class="hp-split-legend">
        <span><i class="sw-line-soxx"></i>芯片端钟摆 <strong>${dsSigned(hp.chip_pendulum, 1)}</strong></span>
        <span><i class="sw-line-aapl"></i>大盘 / 苹果端钟摆 <strong>${dsSigned(hp.broad_pendulum, 1)}</strong></span>
        <span>黑色竖标为全市场综合钟摆读数</span>
      </div>
    </div>`;

    const persona = hp.persona || {};

    // 左卡：虚拟普通人心理镜像（四维心理压力）
    const pBadge = document.getElementById("hpPersonaBadge");
    pBadge.textContent = `当前心理：${persona.cycle_label || "--"}`;
    pBadge.className = `level-pill ${hp.pendulum_score <= -45 || hp.pendulum_score >= 60 ? "pill-panic" : "pill-warning"}`;

    const pressRows = (persona.pressures || [])
      .map((pr) => pctRow(pr.label, pr.score, 65, pr.tone))
      .join("");
    document.getElementById("hpPersonaViz").innerHTML = vizBlock("四维心理压力", "刻线 65 过载", pressRows);

    // 右卡：华尔街 / 机构对手盘视角（钟摆四维拆解）
    const ws = hp.wall_street || {};
    const wsBadge = document.getElementById("hpWsMechBadge");
    wsBadge.textContent = ws.mechanism_tag || "监测中";
    wsBadge.className = `level-pill ${ws.mechanism_tag?.includes("收割") || ws.mechanism_tag?.includes("派发") ? "pill-warning" : ws.mechanism_tag?.includes("真空") ? "pill-panic" : "pill-calm"}`;

    const dimRows = (hp.dimensions || [])
      .map((d) => divergeRow(d.label, d.score, 100, dsSigned(d.score, 0)))
      .join("");
    document.getElementById("hpWsViz").innerHTML = vizBlock("钟摆四维拆解", "左绝望 · 右亢奋", dimRows);

    // 底部紧凑卡：普通人独白与易踩陷阱
    const trapsChips = (persona.traps || []).map((t) => `<span class="trap-chip">${dsEsc(t)}</span>`).join("");
    document.getElementById("hpMonologueBox").innerHTML =
      `<div class="persona-quote">${dsEsc(persona.monologue || "")}</div>` +
      `<div class="trap-chips">${trapsChips}</div>` +
      `<p class="persona-broad-note">${dsEsc(persona.broad_holder_view || "")}</p>`;
  }

  // ---------- 标普 + 权重共振与 SOXL 监测渲染 ----------
  function resonanceCurveSvg(curve) {
    if (!curve || curve.length < 5) return `<p class="tile-note">近 60 日共振曲线待同步</p>`;
    const W = 360, H = 180, pl = 38, pr = 14, pt = 14, pb = 26;
    const allVals = [];
    curve.forEach((d) => {
      if (dsNum(d.spy_dd)) allVals.push(d.spy_dd);
      if (dsNum(d.aapl_dd)) allVals.push(d.aapl_dd);
      if (dsNum(d.soxx_dd)) allVals.push(d.soxx_dd);
    });
    const minV = Math.min(-15, Math.floor((Math.min(...allVals) - 4) / 10) * 10);
    const maxV = 0;
    const x = (i) => pl + (i / (curve.length - 1)) * (W - pl - pr);
    const y = (v) => pt + ((maxV - Math.min(maxV, Math.max(minV, v))) / (maxV - minV)) * (H - pt - pb);
    const pathFor = (key) => {
      let dStr = "";
      curve.forEach((ptObj, i) => {
        if (!dsNum(ptObj[key])) return;
        dStr += `${dStr ? "L" : "M"}${x(i).toFixed(1)},${y(ptObj[key]).toFixed(1)} `;
      });
      return dStr;
    };
    const ticks = [0, -10, Math.round(minV / 2), minV].filter((v, i, arr) => v >= minV && arr.indexOf(v) === i);
    const gridSvg = ticks
      .map((tv) => {
        const yy = y(tv).toFixed(1);
        const cls = tv === -10 ? "res-thr-line" : "res-grid";
        return `<line class="${cls}" x1="${pl}" x2="${W - pr}" y1="${yy}" y2="${yy}"/><text class="svg-axis" x="${pl - 6}" y="${(Number(yy) + 3).toFixed(1)}" text-anchor="end">${tv}%</text>`;
      })
      .join("");
    const xLabels = [0, Math.floor(curve.length / 2), curve.length - 1]
      .map((idx, pos) => {
        const anchor = pos === 0 ? "start" : pos === 2 ? "end" : "middle";
        return `<text class="svg-axis" x="${x(idx).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}">${dsEsc(String(curve[idx].date).slice(5))}</text>`;
      })
      .join("");
    const last = curve[curve.length - 1];
    return `<svg class="res-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="近 60 交易日 SPY、AAPL 与 SOXX 52周回撤共振曲线">
      ${gridSvg}
      <path class="res-line-soxx" d="${pathFor("soxx_dd")}"/>
      <path class="res-line-spy" d="${pathFor("spy_dd")}"/>
      <path class="res-line-aapl" d="${pathFor("aapl_dd")}"/>
      ${xLabels}
    </svg>
    <div class="res-legend">
      <span><i class="sw-line-aapl"></i>AAPL <strong>${dsNum(last.aapl_dd) ? last.aapl_dd.toFixed(1) + "%" : "--"}</strong></span>
      <span><i class="sw-line-spy"></i>SPY <strong>${dsNum(last.spy_dd) ? last.spy_dd.toFixed(1) + "%" : "--"}</strong></span>
      <span><i class="sw-line-soxx"></i>SOXX <strong>${dsNum(last.soxx_dd) ? last.soxx_dd.toFixed(1) + "%" : "--"}</strong></span>
      <span>虚线：-10% 标普共振线</span>
    </div>`;
  }

  // ---------- 单阶段聚焦卡（默认仅展示当前所处阶段，悬停或点击浮层查看其余阶段） ----------
  function stagePeekHtml({ items, current, activeIdx = -1, cols = 1, surfaceCls = "" }) {
    if (!items || !items.length || !current) return "";
    const tone = current.tone || "stage-accent";
    const dotsHtml = items
      .map((it, idx) => {
        const cls = it.active ? ` is-active ${it.tone || tone}` : it.done || (activeIdx >= 0 && idx < activeIdx) ? " is-done" : "";
        return `<span class="stage-dot${cls}"></span>`;
      })
      .join("");
    const popoverCards = items
      .map((it) => {
        const tag = it.active ? " · 当前所处" : it.done ? " · 已走过" : "";
        const cls = it.active ? ` is-active ${it.tone || tone}` : it.done ? " is-done" : "";
        return `<div class="stage-peek-item${cls}">
          <span class="stage-peek-num">${dsEsc(it.num)}${tag}</span>
          <strong class="stage-peek-title">${dsEsc(it.title)}</strong>
          <span class="stage-peek-desc">${dsEsc(it.desc)}</span>
        </div>`;
      })
      .join("");
    const gridCls = cols === 3 ? " stage-peek-grid-3" : "";
    return `<div class="stage-peek ${surfaceCls}" tabindex="0" role="button" aria-expanded="false" aria-label="${dsEsc(current.num)} ${dsEsc(current.title)}，悬停或点击查看全部 ${items.length} 个阶段">
      <div class="stage-peek-current ${tone}">
        <div class="stage-peek-head">
          <span class="stage-peek-num">${dsEsc(current.num)} · 当前所处</span>
          <span class="stage-peek-meta">
            <span class="stage-dots" aria-hidden="true">${dotsHtml}</span>
            <span class="stage-peek-hint">悬停查看全部 ${items.length} 阶段</span>
          </span>
        </div>
        <div class="stage-peek-main">
          <strong class="stage-peek-title">${dsEsc(current.title)}</strong>
          <span class="stage-peek-desc">${dsEsc(current.desc)}</span>
        </div>
      </div>
      <div class="stage-peek-popover${gridCls}" role="region" aria-label="全部阶段对照">
        ${popoverCards}
      </div>
    </div>`;
  }

  function renderSoxlResonance(snap) {
    const sr = snap?.deep_sentiment?.soxl_resonance;
    const metaEl = document.getElementById("resonanceMeta");
    if (!metaEl) return;
    if (!sr || !sr.fortress) {
      for (const id of ["resFortressStatus", "resDragStatus", "resOptTempStatus"]) {
        const badge = document.getElementById(id);
        badge.textContent = "待数据";
        badge.className = "level-pill pill-proxy";
      }
      for (const id of ["resStageBar", "resFortressSummary", "resFortressViz", "resCurveNote", "resCurveViz",
                        "resDragSummary", "resDragViz", "resOptTempSummary", "resOptTempViz"]) {
        document.getElementById(id).replaceChildren();
      }
      metaEl.textContent = snap?.deep_sentiment?.updating ? "后台更新中" : "共振数据待同步";
      return;
    }

    const fort = sr.fortress;
    const soxl = sr.soxl_telemetry || {};
    const optT = sr.options_cross_temp || {};
    metaEl.textContent = `${fort.stage_tag || "监测中"} · 压舱石破位 ${fort.broken_count ?? 0}/${fort.total_leaders ?? 6}`;

    // 顶部大盘权重共振阶段（默认仅展示当前所处阶段，变动自动切换，悬停或点击显示全部 3 阶段）
    const stages = [
      { id: 1, num: "阶段 01", title: "分化背离期（高 Beta 单边回调）", desc: "芯片与纳指率先深跌，但标普未破 -10%、苹果等压舱石仍抗跌。", tone: "stage-warn" },
      { id: 2, num: "阶段 02", title: "权重松动传导期", desc: "半数压舱石开始走弱或跌破 200 日线，调整向标普指数传导。", tone: "stage-warn" },
      { id: 3, num: "阶段 03", title: "全面共振出清期（Correlation → 1）", desc: "标普达标且苹果等避风港同步破位补跌，全市场无差别出清。", tone: "stage-panic" },
    ].map((st) => ({ ...st, active: fort.stage === st.id, done: fort.stage > st.id }));
    const activeIdx = stages.findIndex((st) => st.active);
    const currentStage =
      activeIdx >= 0
        ? stages[activeIdx]
        : { num: "阶段 00", title: "常态平稳期（无共振警报）", desc: "标普、芯片与 6 大压舱石均未触发深度回调门槛。", tone: "stage-calm" };
    document.getElementById("resStageBar").innerHTML = stagePeekHtml({
      items: stages,
      current: currentStage,
      activeIdx,
      cols: 3,
    });

    // 卡 1：最后堡垒 6 大压舱石补跌雷达
    const fPill = document.getElementById("resFortressStatus");
    fPill.textContent = `破位 ${fort.broken_count ?? 0}/${fort.total_leaders ?? 6}`;
    fPill.className = `level-pill ${fort.stage >= 3 ? "pill-panic" : fort.stage >= 1 ? "pill-warning" : "pill-calm"}`;
    document.getElementById("resFortressSummary").textContent = fort.summary || "--";

    const leaderRows = (fort.leaders || [])
      .map((l) => {
        const ddAbs = Math.abs(l.dd_52w_pct || 0);
        const wPct = Math.min(100, (ddAbs / 35) * 100);
        const fillCls = l.broken ? "dd-panic" : ddAbs >= 8 ? "dd-warning" : "dd-calm";
        const isAapl = l.symbol === "AAPL";
        const maCls = l.below_ma200 === true ? " is-broken" : l.below_ma200 == null ? " is-na" : "";
        const maTxt = l.below_ma200 === true ? "破 200日线" : l.below_ma200 == null ? "MA200 待补" : `MA200 ${dsSigned(l.vs_ma200_pct, 0, "%")}`;
        return `<div class="fortress-row">
          <div class="fortress-name">
            <span class="fortress-sym${isAapl ? " fortress-aapl" : ""}">${dsEsc(l.symbol)}</span>
            <span class="fortress-cn">${dsEsc(l.name)}</span>
          </div>
          <span class="dd-track" aria-hidden="true">
            <span class="dd-fill ${fillCls}" style="width:${wPct.toFixed(1)}%"></span>
            <span class="dd-mark" style="left:34.3%" title="-12% 补跌参考线"></span>
          </span>
          <span class="fortress-dd${l.broken ? " num-neg" : ""}">${l.dd_52w_pct.toFixed(1)}%</span>
          <span class="fortress-ma${maCls}">${maTxt}</span>
        </div>`;
      })
      .join("");
    document.getElementById("resFortressViz").innerHTML =
      vizBlock("6 大压舱石 52w 回撤（刻线 -12%）", "苹果蓝色标注", leaderRows) +
      vizBlock(
        "共振与劈叉核心读数",
        "相关性趋近 1.0 代表全面共振",
        `<div class="stat-trio">
          <div class="stat-cell"><span class="fact-label">SOXX / SPY 劈叉差</span><strong class="${(fort.divergence_gap_pct ?? 0) <= -15 ? "num-neg" : ""}">${dsSigned(fort.divergence_gap_pct, 1, "%")}</strong></div>
          <div class="stat-cell"><span class="fact-label">20日巨头相关性</span><strong>${dsNum(fort.avg_corr_20d) ? fort.avg_corr_20d.toFixed(2) : "--"}</strong></div>
          <div class="stat-cell"><span class="fact-label">跌破 200 日线</span><strong>${fort.below_ma200_count ?? 0} / ${fort.total_leaders ?? 6}</strong></div>
        </div>`
      );

    // 卡 2：60 日共振劈叉曲线
    document.getElementById("resCurveNote").textContent =
      dsNum(fort.aapl_dd_pct) && dsNum(fort.soxx_dd_pct)
        ? `苹果 ${fort.aapl_dd_pct.toFixed(1)}% vs 芯片 ${fort.soxx_dd_pct.toFixed(1)}%`
        : "52w 回撤对比";
    document.getElementById("resCurveViz").innerHTML = vizBlock(
      "近 60 交易日 52w 回撤轨迹",
      "同步下穿 -10% 虚线为全面共振",
      resonanceCurveSvg(sr.resonance_curve_60d || [])
    );

    // 卡 3：SOXL 3x 波动损耗与路径磨损仪
    const dPill = document.getElementById("resDragStatus");
    dPill.textContent = soxl.drag_regime || "监测中";
    dPill.className = `level-pill ${soxl.drag_regime === "高波剧烈磨损区" ? "pill-panic" : soxl.drag_regime === "中度波动损耗区" ? "pill-warning" : "pill-calm"}`;
    const rv20 = soxl.soxx_rv20_pct;
    document.getElementById("resDragSummary").textContent =
      dsNum(rv20)
        ? `当前 SOXX 20日实现波动率 ${rv20.toFixed(1)}%（60日 ${dsNum(soxl.soxx_rv60_pct) ? soxl.soxx_rv60_pct.toFixed(1) + "%" : "--"}），折合 SOXL 月度复利损耗约 ${dsSigned(soxl.monthly_total_drag_pct, 1, "%")}。`
        : "正在核算 SOXL 波动率损耗。";

    const dragKpiHtml = `<div class="stat-trio">
      <div class="stat-cell"><span class="fact-label">SOXL 现价 / 回撤</span><strong class="num-neg">${dsNum(soxl.last) ? `$${soxl.last.toFixed(2)}` : "--"} (${dsNum(soxl.dd_52w_pct) ? soxl.dd_52w_pct.toFixed(1) + "%" : "--"})</strong></div>
      <div class="stat-cell"><span class="fact-label">折合月度总损耗</span><strong class="${(soxl.monthly_total_drag_pct ?? 0) <= -6 ? "num-neg" : ""}">${dsSigned(soxl.monthly_total_drag_pct, 1, "%")}/月</strong></div>
      <div class="stat-cell"><span class="fact-label">SOXL RSI(14)</span><strong>${dsNum(soxl.rsi14) ? soxl.rsi14.toFixed(1) : "--"}</strong></div>
    </div>`;

    const rvMeter = meterHtml({
      min: 15,
      max: 100,
      value: rv20,
      zones: [
        { to: 32, tone: "calm" },
        { to: 48, tone: "warn" },
        { to: 100, tone: "panic" },
      ],
      ticks: [
        { at: 15, label: "15%" },
        { at: 32, label: "32%" },
        { at: 48, label: "48% 高耗" },
        { at: 100, label: "100%+" },
      ],
      valueText: dsNum(rv20) ? `RV20 ${rv20.toFixed(1)}%` : "--",
      tone: dsNum(rv20) && rv20 >= 48 ? "num-neg" : "",
    });
    const pathRows =
      divergeRow("SOXL 20日", soxl.chg_20d_pct, 100, dsSigned(soxl.chg_20d_pct, 1, "%")) +
      divergeRow("3x 理论值", soxl.linear_3x_20d_pct, 100, dsSigned(soxl.linear_3x_20d_pct, 1, "%")) +
      divergeRow("路径偏离", soxl.path_drag_20d_pct, 30, dsSigned(soxl.path_drag_20d_pct, 1, "%"));

    document.getElementById("resDragViz").innerHTML =
      vizBlock("SOXL 本体与损耗核心读数", "含约 10% 年化融资及费率", dragKpiHtml) +
      vizBlock("SOXX 20日实现波动率（损耗引擎）", `年化纯波动损耗 ${dsSigned(soxl.annual_vol_drag_pct, 1, "%")}`, rvMeter) +
      vizBlock("近 20 日路径效率对照", "正值代表单边顺向复利，负值代表震荡磨损", pathRows);

    // 卡 4：期权跨品种恐慌温度对比
    const oPill = document.getElementById("resOptTempStatus");
    oPill.textContent = optT.status_tag || "监测中";
    oPill.className = `level-pill ${optT.status_tag === "大盘与权重同步恐慌对冲" ? "pill-panic" : optT.status_tag?.includes("局部") ? "pill-warning" : "pill-calm"}`;
    document.getElementById("resOptTempSummary").textContent = optT.summary || "--";

    const optItems = optT.items || [];
    const maxIv = Math.max(80, ...optItems.map((x) => (x.symbol === "SOXL" ? 0 : x.atm_iv_pct || 0)));
    const ivRows = optItems
      .map((it) => {
        const iv = it.atm_iv_pct;
        // 对 SOXL (3x) 按 1/3 标尺归一化到同一条可视化槽宽并标注真实 IV%，避免压扁 SPY/AAPL
        const normVal = dsNum(iv) ? (it.symbol === "SOXL" ? Math.min(100, (iv / 3 / maxIv) * 100) : Math.min(100, (iv / maxIv) * 100)) : 0;
        const tone = !dsNum(iv) ? "neutral" : (it.symbol === "SPY" && iv >= 26) || (it.symbol === "AAPL" && iv >= 32) || (it.symbol === "SMH" && iv >= 45) || (it.symbol === "SOXL" && iv >= 130) ? "panic" : iv >= 25 ? "warn" : "calm";
        const expTag = it.exp ? `${String(it.exp).slice(5)}${dsNum(it.dte) ? ` · ${it.dte}天` : ""}` : "到期日待补";
        const moveTag = dsNum(it.implied_move_pct) ? ` · 预期 ±${it.implied_move_pct.toFixed(1)}%` : "";
        return `<div class="iv-row">
          <div><span class="iv-sym">${dsEsc(it.symbol)}</span><span class="iv-lbl">${dsEsc(it.label)} · ${dsEsc(expTag)}${moveTag}</span></div>
          <div class="pct-track"><span class="pct-fill tone-${tone}" style="width:${normVal.toFixed(1)}%"></span></div>
          <span class="iv-num${tone === "panic" ? " num-neg" : ""}">${dsNum(iv) ? iv.toFixed(1) + "%" : "--"}</span>
          <span class="iv-pcr">PCR ${dsNum(it.oi_pcr) ? it.oi_pcr.toFixed(2) : "--"}</span>
        </div>`;
      })
      .join("");
    const optSrc = String(optT.source || "").startsWith("ibkr") ? " · IBKR OPRA" : "";
    document.getElementById("resOptTempViz").innerHTML = vizBlock(
      "各标的独立单期限平值隐波（ATM IV）与 PCR",
      `SMH/SPY ${dsNum(optT.smh_spy_iv_ratio) ? optT.smh_spy_iv_ratio.toFixed(2) + "x" : "--"}${optSrc}`,
      ivRows || `<p class="tile-note">期权链温度待同步</p>`
    );
  }

  // ---------- 苹果极简高分屏 Canvas 走势图 ----------
  function historyScorePoint(row) {
    return {total: row.score_valid === false ? null : row.total, proxy: row.proxy_total, coverage: row.weight_coverage};
  }

  function getActiveSeries() {
    if (!state.history) return [];
    const mode = state.chartMode;
    const sub = state.chartSubMode;
    if (mode === "daily_2026") {
      return (state.history.daily_2026 || []).map((d) => ({
        breakBefore: d.breakBefore,
        xLabel: d.date,
        tickLabel: d.date,
        ...historyScorePoint(d),
        subVal: sub === "soxl" ? d.soxl : d.vix,
        subName: sub === "soxl" ? "SOXL ($)" : sub === "resonance" ? "共振回撤 (SPY / AAPL / SOXX)" : "VIX",
        dd: d.drawdown_pct,
        aapl_dd: d.aapl_dd,
        soxx_dd: d.tech_drawdown_pct,
        soxl: d.soxl,
        level: d.level,
      }));
    }
    if (mode === "intraday") {
      return (state.history.intraday || []).map((d, i, rows) => ({
        breakBefore: d.breakBefore || i > 0 && (d.ts_et.slice(0, 10) !== rows[i - 1].ts_et.slice(0, 10) ||
          Date.parse(d.ts_et.replace(" ", "T") + "Z") - Date.parse(rows[i - 1].ts_et.replace(" ", "T") + "Z") > 600000),
        xLabel: `${d.ts_et.slice(5, 16)} ET`,
        tickLabel: d.ts_et.slice(5, 16),
        ...historyScorePoint(d),
        subVal: d.vix,
        subName: "VIX",
        dd: d.drawdown_pct,
        soxx_dd: d.tech_drawdown_pct,
        level: d.level,
      }));
    }
    const full = state.history.full_history || [];
    const sliced = mode === "y3" ? full.slice(-756) : full;
    return sliced.map((d) => ({
      breakBefore: d.breakBefore,
      xLabel: d.date,
      tickLabel: d.date,
      ...historyScorePoint(d),
      subVal: sub === "soxl" ? d.soxl : d.spy,
      subName: sub === "soxl" ? "SOXL ($)" : sub === "resonance" ? "共振回撤 (SPY / AAPL / SOXX)" : "SPY ($)",
      dd: d.drawdown_pct,
      aapl_dd: d.aapl_dd,
      soxx_dd: d.soxx_dd,
      soxl: d.soxl,
      level: d.level,
    }));
  }

  async function loadSoxlLive(force = false) {
    try {
      const r = await fetch(`/api/soxl/live${force ? "?force=1" : ""}`, { cache: "no-store" });
      if (!r.ok) return;
      const d = await r.json();
      if (d && Array.isArray(d.bars) && d.bars.length) {
        state.soxlLive = d;
        if (state.chartMode === "soxl_24h") drawChart(-1);
      }
    } catch {
      /* ignore transient fetch error */
    }
  }

  function drawSoxl24hChart(ctx, W, H, hoverIdx) {
    const gapNote = document.getElementById("intradayGap");
    if (gapNote) gapNote.hidden = true;
    const coverage = document.getElementById("historyCoverage");
    const sl = state.soxlLive;
    const bars = sl?.bars || [];
    state.chartPoints = bars;

    if (!bars.length) {
      if (coverage) coverage.textContent = "正在加载 SOXL 24 小时全时段分时序列（夜盘 / 盘前 / 正盘 / 盘后）…";
      document.getElementById("subChartLegend").innerHTML = `<span class="swatch sw-blue"></span>SOXL 全时段分时`;
      loadSoxlLive(false);
      return;
    }

    const chgStr = dsNum(sl.chg_pct) ? `${sl.chg_pct >= 0 ? "+" : ""}${sl.chg_pct.toFixed(2)}%` : "--";
    const baStr = dsNum(sl.bid) && dsNum(sl.ask) ? ` · 买 $${sl.bid.toFixed(2)} / 卖 $${sl.ask.toFixed(2)}` : "";
    const rngStr = dsNum(sl.day_low) && dsNum(sl.day_high) ? ` · 区间 $${sl.day_low.toFixed(2)}–$${sl.day_high.toFixed(2)}` : "";
    if (coverage) {
      coverage.textContent = `SOXL 全时段 $${sl.last.toFixed(2)}（${chgStr}${baStr}${rngStr}）· 当前 ${sl.session_label || ""} · ${bars.length} 根 5m K 线（${sl.source_label || "24h"}，紫=夜盘 · 蓝=盘前 · 白=正盘 · 橙=盘后）`;
    }
    document.getElementById("subChartLegend").innerHTML =
      `<span class="swatch sw-blue"></span>SOXL 全时段（昨收 ${dsNum(sl.prev_close) ? "$" + sl.prev_close.toFixed(2) : "--"}）`;

    const padL = 52, padR = 16, padT = 18, padB = 28;
    const plotW = W - padL - padR;
    const topH = Math.round((H - padT - padB) * 0.78);
    const botTop = padT + topH + 14;
    const botH = Math.max(24, H - padB - botTop);

    const prices = bars.map((b) => b.price);
    if (dsNum(sl.prev_close)) prices.push(sl.prev_close);
    let minP = Math.min(...prices);
    let maxP = Math.max(...prices);
    const padP = Math.max(0.25, (maxP - minP) * 0.12);
    minP -= padP;
    maxP += padP;

    const xAt = (i) => padL + (bars.length === 1 ? plotW / 2 : (i / (bars.length - 1)) * plotW);
    const yAt = (p) => padT + topH - ((p - minP) / Math.max(maxP - minP, 1e-6)) * topH;

    // 1) 按交易时段铺柔和底色（夜盘=淡紫、盘前=淡蓝、正盘=纯白、盘后=淡橙）
    const sessColors = {
      overnight: "rgba(88, 86, 214, 0.08)",
      premarket: "rgba(0, 113, 227, 0.07)",
      regular: "rgba(255, 255, 255, 0)",
      afterhours: "rgba(255, 149, 0, 0.08)",
    };
    let segStart = 0;
    for (let i = 1; i <= bars.length; i++) {
      if (i === bars.length || bars[i].session !== bars[segStart].session) {
        const col = sessColors[bars[segStart].session];
        if (col && col !== "rgba(255, 255, 255, 0)") {
          const x0 = segStart === 0 ? padL : 0.5 * (xAt(segStart - 1) + xAt(segStart));
          const x1 = i === bars.length ? padL + plotW : 0.5 * (xAt(i - 1) + xAt(i));
          ctx.fillStyle = col;
          ctx.fillRect(x0, padT, Math.max(1, x1 - x0), topH);
        }
        segStart = i;
      }
    }

    // 2) 水平价格网格线
    ctx.font = "11px -apple-system, sans-serif";
    ctx.textAlign = "right";
    for (let g = 0; g <= 4; g++) {
      const val = minP + ((maxP - minP) * g) / 4;
      const py = yAt(val);
      ctx.beginPath();
      ctx.strokeStyle = PALETTE.GRID;
      ctx.lineWidth = 1;
      ctx.moveTo(padL, py);
      ctx.lineTo(padL + plotW, py);
      ctx.stroke();
      ctx.fillStyle = PALETTE.MUTED;
      ctx.fillText(`$${val.toFixed(2)}`, padL - 6, py + 4);
    }

    // 3) 昨收参考虚线
    if (dsNum(sl.prev_close) && sl.prev_close >= minP && sl.prev_close <= maxP) {
      const yPrev = yAt(sl.prev_close);
      ctx.beginPath();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(110, 110, 115, 0.65)";
      ctx.lineWidth = 1.2;
      ctx.moveTo(padL, yPrev);
      ctx.lineTo(padL + plotW, yPrev);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#6e6e73";
      ctx.textAlign = "right";
      ctx.fillText(`昨收 $${sl.prev_close.toFixed(2)}`, padL + plotW - 4, yPrev - 5);
    }

    // 4) SOXL 全时段价格曲线与渐变填充
    const isUp = !dsNum(sl.prev_close) || sl.last >= sl.prev_close;
    const strokeCol = isUp ? "#248a3d" : "#d70015";
    const fillGrad = ctx.createLinearGradient(0, padT, 0, padT + topH);
    fillGrad.addColorStop(0, isUp ? "rgba(36, 138, 61, 0.18)" : "rgba(215, 0, 21, 0.16)");
    fillGrad.addColorStop(1, "rgba(255, 255, 255, 0)");

    ctx.beginPath();
    bars.forEach((b, i) => {
      const px = xAt(i), py = yAt(b.price);
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    });
    ctx.strokeStyle = strokeCol;
    ctx.lineWidth = 2.2;
    ctx.lineJoin = "round";
    ctx.stroke();

    ctx.lineTo(xAt(bars.length - 1), padT + topH);
    ctx.lineTo(xAt(0), padT + topH);
    ctx.closePath();
    ctx.fillStyle = fillGrad;
    ctx.fill();

    // 最新价高亮实心点
    const lx = xAt(bars.length - 1), ly = yAt(bars[bars.length - 1].price);
    ctx.beginPath();
    ctx.arc(lx, ly, 4.5, 0, Math.PI * 2);
    ctx.fillStyle = strokeCol;
    ctx.fill();
    ctx.strokeStyle = "#FFFFFF";
    ctx.lineWidth = 2;
    ctx.stroke();

    // 5) 底部成交量柱
    const maxVol = Math.max(1, ...bars.map((b) => b.volume || 0));
    const barW = Math.max(1.2, Math.min(4, plotW / bars.length - 0.6));
    bars.forEach((b, i) => {
      if (!b.volume) return;
      const vh = (b.volume / maxVol) * botH;
      ctx.fillStyle = b.session === "overnight" ? "rgba(88, 86, 214, 0.35)" : "rgba(29, 29, 31, 0.22)";
      ctx.fillRect(xAt(i) - barW / 2, botTop + botH - vh, barW, vh);
    });

    // 6) X 轴时间刻度（北京时间）
    ctx.fillStyle = PALETTE.MUTED;
    const maxTicks = Math.max(2, Math.min(6, Math.floor(plotW / 120) + 1));
    const tickCount = Math.min(maxTicks, bars.length);
    for (let t = 0; t < tickCount; t++) {
      const idx = tickCount === 1 ? 0 : Math.round((t / (tickCount - 1)) * (bars.length - 1));
      ctx.textAlign = t === 0 ? "left" : t === tickCount - 1 ? "right" : "center";
      ctx.fillText(`${bars[idx].ts_cn} 京`, xAt(idx), H - 8);
    }

    // 7) 十字准星
    if (hoverIdx >= 0 && hoverIdx < bars.length) {
      const hp = bars[hoverIdx];
      const hx = xAt(hoverIdx), hy = yAt(hp.price);
      ctx.beginPath();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "rgba(29, 29, 31, 0.28)";
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, botTop + botH);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath();
      ctx.arc(hx, hy, 5, 0, Math.PI * 2);
      ctx.fillStyle = strokeCol;
      ctx.fill();
      ctx.strokeStyle = "#FFFFFF";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  }

  function drawChart(hoverIdx = -1) {
    const canvas = document.getElementById("mainChart");
    const container = document.getElementById("canvasContainer");
    if (!canvas || !container) return;

    const dpr = window.devicePixelRatio || 1;
    const rect = container.getBoundingClientRect();
    const W = rect.width;
    const H = rect.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);

    if (state.chartMode === "soxl_24h") {
      drawSoxl24hChart(ctx, W, H, hoverIdx);
      return;
    }

    const pts = getActiveSeries();
    state.chartPoints = pts;
    const gapNote = document.getElementById("intradayGap");
    const gaps = state.history?.intraday_gaps || [];
    gapNote.hidden = state.chartMode !== "intraday" || !gaps.length;
    if (!gapNote.hidden) {
      const recent = gaps.slice(-3).map(g => g.day + " " + g.from_et + " 至 " + g.to_et);
      gapNote.textContent = "常规交易时段存在采样缺口（美东时间）：" + recent.join("；") +
        (gaps.length > 3 ? "。显示最近 3 段，共 " + gaps.length + " 段。" : "。");
    }
    const observed = pts.filter(p => Number.isFinite(p.total)).length;
    const proxy = pts.filter(p => !Number.isFinite(p.total) && Number.isFinite(p.proxy)).length;
    const coverage = document.getElementById("historyCoverage");
    if (coverage) coverage.textContent = pts.length ? `本视图 ${pts.length} 条记录。蓝线为正式分 ${observed} 条，灰点为代理分 ${proxy} 条，余 ${pts.length - observed - proxy} 条无可用分数。正式分要求 VIX、SPY 回撤齐备及有效权重至少 75%。` : "该时段暂无记录。";
    if (!pts.length) return;

    document.getElementById("subChartLegend").innerHTML =
      `<span class="swatch sw-ink"></span>下轨：${pts[0].subName}`;

    const padL = 44, padR = 16, padT = 16, padB = 28;
    const topH = Math.round((H - padT - padB) * 0.64);
    const gapH = 22;
    const botTop = padT + topH + gapH;
    const botH = H - padB - botTop;
    const plotW = W - padL - padR;

    const xAt = (i) => padL + (pts.length === 1 ? plotW / 2 : (i / (pts.length - 1)) * plotW);
    const yScore = (s) => padT + topH - (Math.max(0, Math.min(100, s)) / 100) * topH;

    // 柔和分区带
    [
      [78, 100, "rgba(158, 11, 26, 0.05)"],
      [68, 78, "rgba(255, 59, 48, 0.04)"],
      [58, 68, "rgba(255, 149, 0, 0.04)"],
    ].forEach(([s0, s1, fill]) => {
      ctx.fillStyle = fill;
      ctx.fillRect(padL, yScore(s1), plotW, yScore(s0) - yScore(s1));
    });

    ctx.font = "11px -apple-system, sans-serif";
    ctx.textAlign = "right";
    [0, 25, 58, 68, 78, 100].forEach((yv) => {
      const py = yScore(yv);
      ctx.beginPath();
      if (yv === 58 || yv === 68 || yv === 78) {
        ctx.setLineDash([4, 4]);
        ctx.strokeStyle = yv === 78 ? "rgba(158, 11, 26, 0.45)" : yv === 68 ? "rgba(255, 59, 48, 0.45)" : "rgba(255, 149, 0, 0.5)";
      } else {
        ctx.setLineDash([]);
        ctx.strokeStyle = PALETTE.HAIRLINE;
      }
      ctx.moveTo(padL, py);
      ctx.lineTo(padL + plotW, py);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = yv >= 58 ? PALETTE.INK : PALETTE.MUTED;
      ctx.fillText(String(yv), padL - 8, py + 4);
    });

    // 恐慌总分渐变面积与 Apple Blue 折线
    const grad = ctx.createLinearGradient(0, padT, 0, padT + topH);
    grad.addColorStop(0, "rgba(0, 113, 227, 0.16)");
    grad.addColorStop(1, "rgba(0, 113, 227, 0.0)");

    // Keep both unavailable samples and unrecorded sessions out of strict score lines.
    for (let start = 0; start < pts.length;) {
      if (!Number.isFinite(pts[start].total)) { start++; continue; }
      let end = start;
      while (end + 1 < pts.length && !pts[end + 1].breakBefore && Number.isFinite(pts[end + 1].total)) end++;
      ctx.beginPath();
      ctx.moveTo(xAt(start), yScore(pts[start].total));
      for (let i = start + 1; i <= end; i++) ctx.lineTo(xAt(i), yScore(pts[i].total));
      ctx.strokeStyle = PALETTE.BLUE;
      ctx.lineWidth = 2;
      ctx.stroke();
      if (start === end) {
        ctx.beginPath();
        ctx.arc(xAt(start), yScore(pts[start].total), 2, 0, 2 * Math.PI);
        ctx.fillStyle = PALETTE.BLUE;
      } else {
        ctx.lineTo(xAt(end), padT + topH);
        ctx.lineTo(xAt(start), padT + topH);
        ctx.closePath();
        ctx.fillStyle = grad;
      }
      ctx.fill();
      start = end + 1;
    }

    ctx.fillStyle = PALETTE.MUTED;
    for (let i = 0; i < pts.length; i++) {
      if (!Number.isFinite(pts[i].total) && Number.isFinite(pts[i].proxy)) {
        ctx.fillRect(xAt(i) - 1, yScore(pts[i].proxy) - 1, 2, 2);
      }
    }

    pts.forEach((p, i) => {
      if (p.total >= 68) {
        ctx.beginPath();
        ctx.arc(xAt(i), yScore(p.total), pts.length > 500 ? 2 : 3.2, 0, Math.PI * 2);
        ctx.fillStyle = p.total >= 78 ? PALETTE.EXTREME : PALETTE.PANIC;
        ctx.fill();
      }
    });

    // 下轨：支持默认 / SOXL 价格 / 共振回撤叠加（SPY 墨黑 + AAPL 蓝 + SOXX 红）
    ctx.strokeStyle = PALETTE.HAIRLINE;
    ctx.beginPath();
    ctx.moveTo(padL, botTop);
    ctx.lineTo(padL + plotW, botTop);
    ctx.moveTo(padL, botTop + botH);
    ctx.lineTo(padL + plotW, botTop + botH);
    ctx.stroke();

    if (state.chartSubMode === "resonance" && state.chartMode !== "intraday") {
      const allDd = [];
      pts.forEach((p) => {
        if (p.dd != null) allDd.push(p.dd * 100);
        if (p.aapl_dd != null) allDd.push(p.aapl_dd * 100);
        if (p.soxx_dd != null) allDd.push(p.soxx_dd * 100);
      });
      const dMin = allDd.length ? Math.min(-15, Math.floor((Math.min(...allDd) - 3) / 10) * 10) : -50;
      const yDd = (pct) => botTop + ((0 - Math.min(0, Math.max(dMin, pct))) / Math.max(1e-6, 0 - dMin)) * botH;

      // -10% 标普共振参考虚线
      const y10 = yDd(-10);
      ctx.beginPath();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(255, 149, 0, 0.55)";
      ctx.moveTo(padL, y10);
      ctx.lineTo(padL + plotW, y10);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = PALETTE.MUTED;
      ctx.fillText("0%", padL - 8, botTop + 9);
      ctx.fillText(`${dMin.toFixed(0)}%`, padL - 8, botTop + botH);

      const drawOverlay = (key, color, lw) => {
        ctx.beginPath();
        let st = false;
        pts.forEach((p, i) => {
          const raw = p[key];
          if (raw == null || isNaN(raw)) {
            st = false;
            return;
          }
          const px = xAt(i), py = yDd(raw * 100);
          if (!st || p.breakBefore) {
            ctx.moveTo(px, py);
            st = true;
          } else {
            ctx.lineTo(px, py);
          }
        });
        ctx.strokeStyle = color;
        ctx.lineWidth = lw;
        ctx.stroke();
      };
      drawOverlay("soxx_dd", PALETTE.PANIC, 1.4);
      drawOverlay("dd", PALETTE.INK, 1.6);
      drawOverlay("aapl_dd", PALETTE.BLUE, 1.6);
    } else {
      const validSubs = pts.map((p) => p.subVal).filter((v) => v != null && !isNaN(v));
      const subMin = validSubs.length ? Math.min(...validSubs) * 0.97 : 0;
      const subMax = validSubs.length ? Math.max(...validSubs) * 1.03 : 100;
      const ySub = (v) => botTop + botH - ((v - subMin) / Math.max(1e-6, subMax - subMin)) * botH;

      ctx.fillStyle = PALETTE.MUTED;
      ctx.fillText(subMax.toFixed(0), padL - 8, botTop + 9);
      ctx.fillText(subMin.toFixed(0), padL - 8, botTop + botH);

      ctx.beginPath();
      let started = false;
      pts.forEach((p, i) => {
        if (p.subVal == null || isNaN(p.subVal)) {
          started = false;
          return;
        }
        const px = xAt(i), py = ySub(p.subVal);
        if (!started || p.breakBefore) {
          ctx.moveTo(px, py);
          started = true;
        } else {
          ctx.lineTo(px, py);
        }
      });
      ctx.strokeStyle = state.chartSubMode === "soxl" ? PALETTE.PANIC : PALETTE.MUTED;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }

    // X 轴日期（自适应画布宽度防重叠，首尾两端贴边对齐防裁切）
    ctx.fillStyle = PALETTE.MUTED;
    const maxTicks = Math.max(2, Math.min(6, Math.floor(plotW / 110) + 1));
    const tickCount = Math.min(maxTicks, pts.length);
    for (let t = 0; t < tickCount; t++) {
      const idx = tickCount === 1 ? 0 : Math.round((t / (tickCount - 1)) * (pts.length - 1));
      if (t === 0) ctx.textAlign = "left";
      else if (t === tickCount - 1) ctx.textAlign = "right";
      else ctx.textAlign = "center";
      ctx.fillText(pts[idx].tickLabel || pts[idx].xLabel, xAt(idx), H - 8);
    }

    // 十字准星
    if (hoverIdx >= 0 && hoverIdx < pts.length) {
      const hp = pts[hoverIdx];
      const hx = xAt(hoverIdx);
      const hoverScore = Number.isFinite(hp.total) ? hp.total : hp.proxy;

      ctx.beginPath();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "rgba(29, 29, 31, 0.25)";
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, botTop + botH);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.beginPath();
      if (!Number.isFinite(hoverScore)) return;
      ctx.arc(hx, yScore(hoverScore), 5, 0, Math.PI * 2);
      ctx.fillStyle = Number.isFinite(hp.total) ? scoreColor(hp.total, state.snapshot?.thresholds) : PALETTE.MUTED;
      ctx.fill();
      ctx.strokeStyle = "#FFFFFF";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  }

  function bindChartHover() {
    const canvas = document.getElementById("mainChart");
    const tip = document.getElementById("chartTooltip");
    const container = document.getElementById("canvasContainer");

    canvas.addEventListener("mousemove", (e) => {
      const pts = state.chartPoints;
      if (!pts.length) return;
      const rect = container.getBoundingClientRect();
      const padL = state.chartMode === "soxl_24h" ? 52 : 44, padR = 16;
      const plotW = rect.width - padL - padR;
      const relX = Math.max(0, Math.min(plotW, e.clientX - rect.left - padL));
      const idx = pts.length === 1 ? 0 : Math.round((relX / plotW) * (pts.length - 1));
      const p = pts[idx];
      drawChart(idx);

      if (state.chartMode === "soxl_24h") {
        const sl = state.soxlLive || {};
        const chg = dsNum(sl.prev_close) && sl.prev_close > 0 ? ((p.price / sl.prev_close - 1) * 100) : null;
        const dd52 = dsNum(sl.high_52w) && sl.high_52w > 0 ? ((p.price / sl.high_52w - 1) * 100) : null;
        tip.innerHTML = `
          <div style="font-weight:600;margin-bottom:4px">北京 ${dsEsc(p.ts_cn)} · 美东 ${dsEsc(p.ts_et)}</div>
          <div>时段：<strong>${dsEsc(p.session_label || p.session)}</strong></div>
          <div>SOXL：<strong>$${p.price.toFixed(2)}</strong>${chg != null ? `（较昨收 ${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%）` : ""}</div>
          ${dd52 != null ? `<div>距 52w 高点：<strong>${dd52.toFixed(1)}%</strong></div>` : ""}
        `;
      } else {
        const ddStr = p.dd != null ? `${(p.dd * 100).toFixed(2)}%` : "--";
        const aaplStr = p.aapl_dd != null ? `${(p.aapl_dd * 100).toFixed(1)}%` : "--";
        const soxxStr = p.soxx_dd != null ? `${(p.soxx_dd * 100).toFixed(1)}%` : "--";
        const soxlStr = p.soxl != null ? `$${p.soxl.toFixed(2)}` : "--";
        const subStr = p.subVal != null ? p.subVal.toFixed(2) : "--";
        const extraLines =
          state.chartSubMode === "resonance" && state.chartMode !== "intraday"
            ? `<div>SPY / AAPL / SOXX：<strong>${ddStr} / ${aaplStr} / ${soxxStr}</strong></div><div>SOXL 价格：<strong>${soxlStr}</strong></div>`
            : `<div>${p.subName}：<strong>${subStr}</strong></div><div>SPY 52w 回撤：<strong>${ddStr}</strong></div>`;
        tip.innerHTML = `
          <div style="font-weight:600;margin-bottom:4px">${p.xLabel}</div>
          <div>${Number.isFinite(p.total) ? `正式评分 <strong>${p.total.toFixed(1)}</strong>（${dsEsc(p.level)}）` : `正式评分待数据 · 代理 ${Number.isFinite(p.proxy) ? p.proxy.toFixed(1) : "—"}`}</div>
          <div>有效权重 ${Number.isFinite(p.coverage) ? (p.coverage * 100).toFixed(0) + "%" : "待核对"}</div>
          ${extraLines}
        `;
      }
      tip.hidden = false;
      const leftPos = e.clientX - rect.left + 16 + 205 > rect.width ? e.clientX - rect.left - 210 : e.clientX - rect.left + 16;
      tip.style.left = `${Math.max(8, leftPos)}px`;
      tip.style.top = `${Math.max(12, e.clientY - rect.top - 24)}px`;
    });

    canvas.addEventListener("mouseleave", () => {
      tip.hidden = true;
      drawChart(-1);
    });

    window.addEventListener("resize", () => drawChart(-1));
  }

  // ---------- 情景压力测试沙盘 ----------
  const SIM_SLIDERS = [
    { key: "vix", label: "VIX 波动率", min: 12, max: 65, step: 0.5, fmt: (v) => v.toFixed(1) },
    { key: "fear_greed", label: "CNN 恐贪指数", min: 2, max: 90, step: 1, fmt: (v) => v.toFixed(0) },
    { key: "spy_dd", label: "SPY 52w 回撤", min: -45, max: 0, step: 0.5, fmt: (v) => `${v.toFixed(1)}%` },
    { key: "vix_term", label: "VIX / VIX3M", min: 0.80, max: 1.35, step: 0.01, fmt: (v) => `${v.toFixed(2)}x` },
    { key: "soxx_dd", label: "SOXX 半导体回撤", min: -60, max: 0, step: 0.5, fmt: (v) => `${v.toFixed(1)}%` },
    { key: "hy_spread", label: "HY 信用利差", min: 2.5, max: 9.5, step: 0.05, fmt: (v) => `${v.toFixed(2)}%` },
    { key: "hy_change", label: "HY 20 日变化", min: -2, max: 4, step: 0.05, fmt: v => dsSigned(v, 2, "pt") },
    { key: "vvix", label: "VVIX 尾波", min: 80, max: 190, step: 1, fmt: (v) => v.toFixed(0) },
  ];

  const PRESETS = {
    nov20: { vix: 35.89, fear_greed: 9.7, spy_dd: -11.75, vix_term: 1.16, soxx_dd: -43.56, hy_spread: 3.76, vvix: 138.0 },
    apr2025: { vix: 45.3, fear_greed: 6.0, spy_dd: -18.9, vix_term: 1.21, soxx_dd: -39.5, hy_spread: 4.65, vvix: 158.0 },
    mar2020: { vix: 62.0, fear_greed: 3.0, spy_dd: -33.8, vix_term: 1.30, soxx_dd: -38.0, hy_spread: 8.80, vvix: 185.0 },
  };

  let simOrigin = 'live', simRevision = 0, simTimer, simRequest;
  function liveSimDefaults(snap) {
    const m = snap.raw_metrics || {};
    return {
      vix: m.vix, fear_greed: m.fear_greed, spy_dd: Number.isFinite(m.spy_dd_pct) ? m.spy_dd_pct * 100 : null,
      vix_term: m.vix_term_ratio, soxx_dd: Number.isFinite(m.soxx_dd_pct) ? m.soxx_dd_pct * 100 : null,
      hy_spread: m.hy_spread, vvix: m.vvix, hy_change: m.hy_spread_20d_change, hy_archived_score: m.hy_archived_score,
    };
  }

  function presentUsSimulation(result, note) {
    const valid = result?.valid && Number.isFinite(result.score);
    document.getElementById("simTotalScore").textContent = valid ? result.score.toFixed(1) : "—";
    const badge = document.getElementById("simLevelBadge");
    badge.textContent = valid ? result.level : "待数据";
    badge.className = "level-pill " + (valid ? levelPillClass(result.level) : "pill-proxy");
    document.getElementById("simProbText").textContent = valid ? result.regime.summary : "—";
    document.getElementById("simConfText").textContent = valid && Number.isFinite(result.confidence) ? result.confidence.toFixed(1) + "%" : "—";
    const delta = valid && Number.isFinite(state.snapshot.score.total) ? result.score - state.snapshot.score.total : null;
    document.getElementById("simDeltaText").textContent = [
      delta != null ? `较实盘 ${delta >= 0 ? "+" : ""}${delta.toFixed(1)} 分。` : "",
      result && !valid ? "核心指标或权重覆盖不足。" : "", note,
    ].join("");
  }

  function evaluateSandbox() {
    if (!state.snapshot || !state.simValues) return;
    const revision = ++simRevision;
    clearTimeout(simTimer);
    simRequest?.abort();
    const snapshot = state.snapshot;
    if (state.simPreset === "live") {
      presentUsSimulation({valid: snapshot.score.valid, level: snapshot.score.display_level, score: snapshot.score.total,
        confidence: snapshot.confirmation.confidence, regime: snapshot.regime}, "本次采样的等级与确认度。");
      return;
    }
    const params = new URLSearchParams();
    for (const {key} of SIM_SLIDERS) {
      if (Number.isFinite(state.simValues[key])) params.set(key, state.simValues[key]);
    }
    if ((simOrigin === "live" || simOrigin === "spy10") && snapshot.score.internal_level) {
      params.set("previous", snapshot.score.internal_level);
    }
    const carryCredit = !Number.isFinite(state.simValues.hy_change) && Number.isFinite(state.simValues.hy_archived_score);
    if (carryCredit) params.set("hy_archived_score", state.simValues.hy_archived_score);
    const creditNote = Number.isFinite(state.simValues.hy_change)
      ? `HY 20 日变化 ${dsSigned(state.simValues.hy_change, 2, " 个百分点")}。`
      : carryCredit ? "缺 HY 20 日变化原值，沿用该次记录的信用扩张贡献。" : "缺 HY 20 日变化，信用项仅计绝对利差。";
    presentUsSimulation(null, "正在测算…");
    simTimer = setTimeout(async () => {
      const request = new AbortController();
      simRequest = request;
      try {
        const response = await fetch("/api/simulate?" + params, {signal: request.signal});
        if (!response.ok) throw new Error("simulation");
        const result = await response.json();
        if (revision === simRevision) presentUsSimulation(result, "单日情景，连续性从本次起算。" + creditNote);
      } catch {
        if (revision === simRevision) presentUsSimulation(null, "本次测算不可用，请重新选择情景或调整输入。");
      }
    }, 120);
  }

  function renderSandboxSliders() {
    const box = document.getElementById("slidersList");
    const base = liveSimDefaults(state.snapshot);
    document.querySelector('[data-preset="spy10"]').disabled = ![base.vix, base.fear_greed].every(Number.isFinite);
    box.innerHTML = SIM_SLIDERS.map((s) => {
      const val = state.simValues[s.key];
      const available = Number.isFinite(val), label = available ? s.fmt(val) : "缺数据";
      return `<div class="slider-row">
        <label class="slider-label" for="inp_${s.key}">${s.label}</label>
        <input id="inp_${s.key}" type="range" min="${available ? Math.min(s.min, val) : s.min}" max="${available ? Math.max(s.max, val) : s.max}" step="${s.step}" value="${available ? val : (s.min + s.max) / 2}" aria-valuetext="${label}" data-skey="${s.key}" />
        <span class="slider-val" id="sval_${s.key}">${label}</span>
      </div>`;
    }).join("");

    box.querySelectorAll('input[type="range"]').forEach((inp) => {
      inp.addEventListener("input", (e) => {
        const k = e.target.dataset.skey;
        const v = Number(e.target.value);
        state.simPreset = "custom";
        if (k === "hy_spread" && Number.isFinite(state.simValues.hy_spread) && Number.isFinite(state.simValues.hy_change)) {
          state.simValues.hy_change = state.simValues.hy_change + v - state.simValues.hy_spread;
          const change = state.simValues.hy_change, range = document.getElementById("inp_hy_change");
          range.min = Math.min(Number(range.min), change);
          range.max = Math.max(Number(range.max), change);
          range.value = change;
          const text = SIM_SLIDERS.find(x => x.key === "hy_change").fmt(change);
          document.getElementById("sval_hy_change").textContent = text;
          range.setAttribute("aria-valuetext", text);
        }
        state.simValues[k] = v;
        const spec = SIM_SLIDERS.find((x) => x.key === k);
        document.getElementById(`sval_${k}`).textContent = spec.fmt(v);
        inp.setAttribute("aria-valuetext", spec.fmt(v));
        document.querySelectorAll("#presetBar .preset-pill").forEach((b) => b.classList.remove("active"));
        evaluateSandbox();
      });
    });
    evaluateSandbox();
  }

  // ---------- 11 年回测与近期记录表 ----------
  function renderTable() {
    if (!state.history) return;
    const bm = state.history.benchmark;
    document.getElementById("bmTriggers").textContent =
      `${bm.strict_triggers} 次（独立危机 ${bm.independent_episodes ?? bm.strict_triggers} 轮）`;
    document.getElementById("bmEvents").textContent = bm.strict_events || "在可验证样本中未触发";
    document.getElementById("bm60d").textContent = fmtSignedPct(bm.avg_60d_pct, 1);
    document.getElementById("bm60dSub").textContent =
      `${bm.pos_60d_label || "--"} · 20日均值 ${fmtSignedPct(bm.avg_20d_pct, 1)}（n=${bm.n_20d ?? "—"}）`;
    document.getElementById("bm1y").textContent = fmtSignedPct(bm.avg_1y_pct, 1);
    document.getElementById("bm1ySub").textContent =
      `${bm.pos_1y_label || "--"} · ${bm.episode_pos_1y_label || ""}`;
    document.getElementById("bmDd").textContent = Number.isFinite(bm.worst_20d_dd_pct) ? `${fmtSignedPct(bm.worst_20d_dd_pct)}（中位 ${fmtSignedPct(bm.median_20d_dd_pct)}，n=${bm.n_dd20 ?? "—"}）` : "无满期样本";
    document.getElementById("bmRange").textContent =
      `1年统计截止 ${bm.stat_1y_cutoff || "待核对"} · 应有 ${bm.expected_sessions ?? "—"} 个交易日，已记录 ${bm.trading_days} 日。其中正式 ${bm.valid_days ?? "—"} 日、覆盖不足 ${bm.proxy_days ?? "—"} 日，另缺 ${bm.missing_sessions ?? "—"} 日。`;

    const thead = document.getElementById("dataTableHead");
    const tbody = document.getElementById("dataTableBody");

    if (state.tableMode === "ledger") {
      thead.innerHTML = `<tr>
        <th>市场</th><th>触发日期</th><th>实盘信号</th><th>+5 日</th><th>+20 日（最深续跌）</th><th>+60 日（最深续跌）</th><th>已观测</th>
      </tr>`;
      if (!state.ledger) {
        tbody.innerHTML = `<tr><td colspan="7">正在读取实盘信号复盘账本…</td></tr>`;
        fetch("/api/ledger")
          .then((r) => (r.ok ? r.json() : null))
          .then((d) => {
            state.ledger = d || { us: [], cn: [] };
            if (state.tableMode === "ledger") renderTable();
          })
          .catch(() => {
            state.ledger = { us: [], cn: [] };
            if (state.tableMode === "ledger") renderTable();
          });
        return;
      }
      const rows = [
        ...(state.ledger.us_events || state.ledger.us || []).map((e) => ({ mkt: "美股 (SPY)", date: e.date, title: e.title, stats: e.spy || {} })),
        ...(state.ledger.cn_events || state.ledger.cn || []).map((e) => ({ mkt: "A股 (1000)", date: e.date, title: e.title, stats: e.zz1000 || e.hs300 || {} })),
      ].sort((a, b) => String(b.date || "").localeCompare(String(a.date || "")));
      const fmtWin = (w, withMae) => {
        if (!w || w.ret_pct == null) return `<td class="ret-cell-na">未满期</td>`;
        const cls = w.ret_pct >= 0 ? "ret-cell-pos" : "ret-cell-neg";
        const mae = withMae && w.mae_pct != null ? ` (${w.mae_pct.toFixed(1)}%)` : "";
        return `<td class="${cls}">${w.ret_pct >= 0 ? "+" : ""}${w.ret_pct.toFixed(1)}%${mae}</td>`;
      };
      tbody.innerHTML = rows.length
        ? rows
            .map(
              (r) => `<tr>
              <td><span class="level-pill pill-proxy">${dsEsc(r.mkt)}</span></td>
              <td>${dsEsc(r.date)}</td>
              <td><strong>${dsEsc(r.title)}</strong></td>
              ${fmtWin(r.stats.d5, false)}
              ${fmtWin(r.stats.d20, true)}
              ${fmtWin(r.stats.d60, true)}
              <td>${r.stats.observed_sessions != null ? r.stats.observed_sessions + " 交易日" : "--"}</td>
            </tr>`
            )
            .join("")
        : `<tr><td colspan="7">截至当前尚无实盘触发记录，后续每次真实触发将自动在此追踪 +5 / +20 / +60 交易日结果。</td></tr>`;
      return;
    }

    if (state.tableMode === "recent") {
      thead.innerHTML = `<tr>
        <th>日期</th><th>总分</th><th>状态</th><th>确认度</th><th>VIX</th><th>期限比</th><th>SPY回撤</th><th>SOXX回撤</th><th>F&amp;G</th>
      </tr>`;
      const rows = [...(state.history.daily_2026 || [])].reverse().slice(0, 30);
      tbody.innerHTML = rows
        .map(
          (r) => `<tr>
          <td>${r.date}</td>
          <td><strong>${Number.isFinite(r.total) ? r.total.toFixed(1) : "—"}</strong>${!Number.isFinite(r.total) && Number.isFinite(r.proxy_total) ? " · 代理 " + r.proxy_total.toFixed(1) : ""}</td>
          <td><span class="level-pill ${Number.isFinite(r.total) ? levelPillClass(r.level) : "pill-proxy"}">${Number.isFinite(r.total) ? dsEsc(r.level) : "覆盖不足"}</span></td>
          <td>${r.confidence != null ? r.confidence.toFixed(1) + "%" : "--"}</td>
          <td>${r.vix != null ? r.vix.toFixed(2) : "--"}</td>
          <td>${r.vix_term_ratio != null ? r.vix_term_ratio.toFixed(2) + "x" : "--"}</td>
          <td class="num-neg">${r.drawdown_pct != null ? (r.drawdown_pct * 100).toFixed(2) + "%" : "--"}</td>
          <td class="num-neg">${r.tech_drawdown_pct != null ? (r.tech_drawdown_pct * 100).toFixed(2) + "%" : "--"}</td>
          <td>${r.fear_greed != null ? r.fear_greed.toFixed(1) : "--"}</td>
        </tr>`
        )
        .join("");
    } else {
      thead.innerHTML = `<tr>
        <th>历史恐慌事件与共振类型</th><th>触发日</th><th>原峰值</th><th>AAPL回撤</th><th>SPY 1年</th><th>SOXL 60d续跌</th><th>SOXL 60日</th><th>SOXL 1年</th>
      </tr>`;
      const evs = [...(state.history.events || [])].reverse();
      const fmtRet = (v) =>
        v != null
          ? `<td class="${v >= 0 ? "ret-cell-pos" : "ret-cell-neg"}">${v >= 0 ? "+" : ""}${v.toFixed(1)}%</td>`
          : `<td class="ret-cell-na">--</td>`;
      tbody.innerHTML = evs
        .map((e) => {
          const badgeCls = e.resonance_tag === "全面共振" ? "res-badge-full" : e.resonance_tag === "局部科技回调" ? "res-badge-local" : "res-badge-calm";
          const badge = e.resonance_tag ? `<span class="res-badge-inline ${badgeCls}">${dsEsc(e.resonance_tag)}</span>` : "";
          return `<tr>
            <td><strong>${dsEsc(e.name)}</strong>${badge}</td>
            <td>${dsEsc(e.start)}</td>
            <td>${e.legacy_peak.toFixed(1)}</td>
            <td class="${(e.aapl_dd_pct ?? 0) <= -12 ? "num-neg" : ""}">${e.aapl_dd_pct != null ? e.aapl_dd_pct.toFixed(1) + "%" : "--"}</td>
            ${fmtRet(e.ret_1y_pct)}
            ${fmtRet(e.soxl_mae_60d_pct)}
            ${fmtRet(e.soxl_ret_60d_pct)}
            ${fmtRet(e.soxl_ret_1y_pct)}
          </tr>`;
        })
        .join("");
    }
  }

  async function followModules(snapshot) {
    for (let delay = 2000; state.snapshot === snapshot; delay = Math.min(delay * 2, 30000)) {
      const retry = snapshot.deep_sentiment?.retry_after_seconds || 0;
      const wait = !snapshot.modules?.updating && !snapshot.deep_sentiment?.updating && retry > 0 ? (retry + 1) * 1000 : delay;
      await new Promise(resolve => setTimeout(resolve, wait));
      if (state.snapshot !== snapshot) return;
      try {
        const response = await fetch("/api/snapshot");
        if (!response.ok) return;
        const latest = await response.json();
        if (state.snapshot !== snapshot) return;
        let stillUpdating = false;
        if (latest.modules) {
          snapshot.modules = latest.modules;
          renderExtendedModules(snapshot);
          if (latest.modules.updating) stillUpdating = true;
        }
        if (latest.deep_sentiment) {
          snapshot.deep_sentiment = latest.deep_sentiment;
          renderDeepSentiment(snapshot);
          renderHero(snapshot);
          if (latest.deep_sentiment.updating || latest.deep_sentiment.retry_after_seconds > 0) stillUpdating = true;
        }
        if (!stillUpdating) return;
      } catch { return; }
    }
  }

  let historyRequest = null;
  function refreshHistory() {
    if (historyRequest) return historyRequest;
    const messages = document.querySelectorAll(".history-feedback");
    for (const box of messages) box.querySelector("button").disabled = true;
    historyRequest = (async () => {
      try {
        const response = await fetch("/api/history", {cache: "no-cache", signal: AbortSignal.timeout(20000)});
        if (!response.ok) throw new Error("历史数据读取失败");
        const history = await response.json();
        if (!history.benchmark || !Array.isArray(history.full_history) || !Array.isArray(history.intraday) ||
            !Array.isArray(history.daily_2026) || !Array.isArray(history.events)) throw new Error("历史数据不完整");
        state.history = history;
        renderTable();
        drawChart();
        for (const box of messages) box.hidden = true;
      } catch {
        for (const box of messages) {
          box.querySelector("span").textContent = state.history ? "历史数据刷新失败，保留上次读数。" : "历史数据暂时无法读取。";
          box.hidden = false;
        }
      } finally {
        for (const box of messages) box.querySelector("button").disabled = false;
        historyRequest = null;
      }
    })();
    return historyRequest;
  }

  async function loadAll(useLiveRefresh = false) {
    const btn = document.getElementById("refreshBtn");
    const navBtn = document.getElementById("navRefreshBtn");
    const lbl = document.getElementById("refreshLabel");
    if (btn.disabled) return;
    const histPromise = refreshHistory();
    try {
      btn.disabled = true;
      navBtn.disabled = true;
      lbl.textContent = useLiveRefresh && !publicView ? "正在拉取实盘..." : "加载中...";

      const snapPromise = useLiveRefresh && !publicView
        ? fetch("/api/refresh", { method: "POST" }).then((r) => r.json())
        : fetch("/api/snapshot", { cache: "no-store" }).then((r) => r.json());
      const snap = await snapPromise;
      if (!snap.score) throw new Error("快照读取失败");
      state.snapshot = snap;
      if (state.simPreset === "live") state.simValues = liveSimDefaults(snap);
      renderHero(snap);
      renderProbabilitiesAndConfirm(snap);
      renderFactors(snap);
      renderExtendedModules(snap);
      renderDeepSentiment(snap);
      renderSandboxSliders();
      if (state.chartMode === "soxl_24h") loadSoxlLive(useLiveRefresh && !publicView);
      drawChart(-1);
      if (snap.modules?.updating || snap.deep_sentiment?.updating || snap.deep_sentiment?.retry_after_seconds > 0) followModules(snap);

    } catch (err) {
      console.error("加载失败:", err);
      document.getElementById("heroSummary").textContent = `数据加载异常：${err.message}`;
    } finally {
      await histPromise;
      btn.disabled = false;
      navBtn.disabled = false;
      lbl.textContent = publicView ? "刷新读数" : "立即刷新实盘";
    }
  }

  function renderLedgerPanel() {
    const tbody = document.getElementById("ledgerTableBody");
    const meta = document.getElementById("ledgerSummaryMeta");
    if (!tbody) return;
    if (!state.ledger) {
      tbody.innerHTML = `<tr><td colspan="7">正在读取实盘信号复盘账本…</td></tr>`;
      fetch("/api/ledger")
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          state.ledger = d || { us_events: [], cn_events: [] };
          renderLedgerPanel();
        })
        .catch(() => {
          state.ledger = { us_events: [], cn_events: [] };
          renderLedgerPanel();
        });
      return;
    }
    const rows = [
      ...(state.ledger.us_events || state.ledger.us || []).map((e) => ({ mkt: "美股 (SPY)", date: e.date, title: e.title, stats: e.spy || {} })),
      ...(state.ledger.cn_events || state.ledger.cn || []).map((e) => ({ mkt: "A股 (1000)", date: e.date, title: e.title, stats: e.zz1000 || e.hs300 || {} })),
    ].sort((a, b) => String(b.date || "").localeCompare(String(a.date || "")));
    if (meta) meta.textContent = `美股 ${state.ledger.us_event_count ?? 0} 条 · A股 ${state.ledger.cn_event_count ?? 0} 条`;
    const fmtWin = (w, withMae) => {
      if (!w || w.ret_pct == null) return `<td class="ret-cell-na">未满期</td>`;
      const cls = w.ret_pct >= 0 ? "ret-cell-pos" : "ret-cell-neg";
      const mae = withMae && w.mae_pct != null ? ` (${w.mae_pct.toFixed(1)}%)` : "";
      return `<td class="${cls}">${w.ret_pct >= 0 ? "+" : ""}${w.ret_pct.toFixed(1)}%${mae}</td>`;
    };
    tbody.innerHTML = rows.length
      ? rows
          .map(
            (r) => `<tr>
            <td><span class="level-pill pill-proxy">${dsEsc(r.mkt)}</span></td>
            <td>${dsEsc(r.date)}</td>
            <td><strong>${dsEsc(r.title)}</strong></td>
            ${fmtWin(r.stats.d5, false)}
            ${fmtWin(r.stats.d20, true)}
            ${fmtWin(r.stats.d60, true)}
            <td>${r.stats.observed_sessions != null ? r.stats.observed_sessions + " 交易日" : "当日"}</td>
          </tr>`
          )
          .join("")
      : `<tr><td colspan="7">截至当前尚无实盘触发记录，后续每次真实触发将自动在此追踪 +5 / +20 / +60 交易日结果。</td></tr>`;
  }

  function switchLabTab(labName, tabKey) {
    if (labName === "deep") {
      state.activeDeepTab = tabKey;
      document.querySelectorAll("#dsStrip [data-jump-deep]").forEach((b) => {
        const on = b.dataset.jumpDeep === tabKey;
        b.classList.toggle("is-active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
    } else {
      document.querySelectorAll("#historyLabTabs .seg-btn").forEach((b) => {
        const on = b.dataset.tab === tabKey;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      if (tabKey === "ledger") renderLedgerPanel();
    }
    document.querySelectorAll(`.tab-panel[data-lab="${labName}"]`).forEach((p) => {
      p.hidden = p.dataset.panel !== tabKey;
    });
  }

  function syncSubModeButtons() {
    const isIntra = state.chartMode === "intraday";
    const isSoxl24 = state.chartMode === "soxl_24h";
    document.querySelectorAll("#subModeTabs .seg-btn").forEach((b) => {
      const subKey = b.dataset.sub;
      const unavailable = isSoxl24 || (isIntra && subKey !== "default");
      b.disabled = unavailable;
      b.title = isSoxl24 ? "SOXL 全时段模式已内置成交量下轨" : unavailable ? "盘中实时序列仅包含 VIX 下轨" : "";
      const activeKey = isIntra || isSoxl24 ? "default" : state.chartSubMode;
      b.classList.toggle("active", subKey === activeKey);
    });
  }

  function initControls() {
    const dsStripEl = document.getElementById("dsStrip");
    if (dsStripEl) {
      dsStripEl.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-jump-deep]");
        if (btn) switchLabTab("deep", btn.dataset.jumpDeep);
      });
    }
    // 点击 / 触屏展开阶段浮层（桌面端支持悬停，移动端点击展开，点外部或 Esc 关闭）
    document.addEventListener("click", (e) => {
      const peek = e.target.closest(".stage-peek");
      if (peek && !e.target.closest(".stage-peek-popover")) {
        const nextOpen = !peek.classList.contains("is-open");
        document.querySelectorAll(".stage-peek.is-open").forEach((el) => {
          el.classList.remove("is-open");
          el.setAttribute("aria-expanded", "false");
        });
        if (nextOpen) {
          peek.classList.add("is-open");
          peek.setAttribute("aria-expanded", "true");
        }
        return;
      }
      if (!peek) {
        document.querySelectorAll(".stage-peek.is-open").forEach((el) => {
          el.classList.remove("is-open");
          el.setAttribute("aria-expanded", "false");
        });
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll(".stage-peek.is-open").forEach((el) => {
          el.classList.remove("is-open");
          el.setAttribute("aria-expanded", "false");
        });
        if (document.activeElement?.classList?.contains("stage-peek")) {
          document.activeElement.blur();
        }
      }
    });
    document.querySelectorAll("#historyLabTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchLabTab("history", btn.dataset.tab));
    });
    const immBtn = document.getElementById("imminentCatalystPill");
    if (immBtn) {
      immBtn.addEventListener("click", () => {
        switchLabTab("deep", "narrative");
        document.getElementById("deep-lab")?.scrollIntoView({ behavior: "smooth" });
      });
    }
    document.querySelectorAll("[data-retry-history]").forEach(btn => btn.addEventListener("click", refreshHistory));
    if (publicView) document.getElementById("navRefreshBtn").textContent = "刷新读数";
    document.getElementById("refreshBtn").addEventListener("click", () => loadAll(true));
    document.getElementById("navRefreshBtn").addEventListener("click", () => loadAll(true));

    const autoBtn = document.getElementById("autoRefreshBtn");
    autoBtn.addEventListener("click", () => {
      state.autoRefresh = !state.autoRefresh;
      autoBtn.classList.toggle("active", state.autoRefresh);
      autoBtn.textContent = state.autoRefresh ? "自动刷新：60秒" : "自动刷新：关";
      if (state.autoTimer) clearInterval(state.autoTimer);
      if (state.autoRefresh) {
        state.autoTimer = setInterval(() => loadAll(true), 60000);
      }
    });

    const soxlPillBtn = document.getElementById("soxlLivePill");
    if (soxlPillBtn) {
      const openSoxl24 = () => {
        state.chartMode = "soxl_24h";
        document.querySelectorAll("#chartTabs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === "soxl_24h"));
        syncSubModeButtons();
        loadSoxlLive(false);
        drawChart(-1);
        document.getElementById("trends")?.scrollIntoView({ behavior: "smooth" });
      };
      soxlPillBtn.addEventListener("click", openSoxl24);
      soxlPillBtn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openSoxl24();
        }
      });
    }
    startSoxlFastPolling();

    document.querySelectorAll("#chartTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#chartTabs .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.chartMode = btn.dataset.mode;
        syncSubModeButtons();
        if (state.chartMode === "soxl_24h" && !state.soxlLive) loadSoxlLive(false);
        drawChart(-1);
      });
    });

    document.querySelectorAll("#subModeTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.chartSubMode = btn.dataset.sub;
        syncSubModeButtons();
        drawChart(-1);
      });
    });
    syncSubModeButtons();

    document.querySelectorAll("#tableTabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#tableTabs .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.tableMode = btn.dataset.tbl;
        renderTable();
      });
    });

    document.getElementById("resetSimBtn").addEventListener("click", () => {
      if (!state.snapshot) return;
      simOrigin = state.simPreset = "live";
      state.simValues = liveSimDefaults(state.snapshot);
      document.querySelectorAll("#presetBar .preset-pill").forEach((b) => b.classList.toggle("active", b.dataset.preset === "live"));
      renderSandboxSliders();
    });

    document.querySelectorAll("#presetBar .preset-pill").forEach((chip) => {
      chip.addEventListener("click", () => {
        if (!state.snapshot) return;
        document.querySelectorAll("#presetBar .preset-pill").forEach((b) => b.classList.remove("active"));
        chip.classList.add("active");
        const key = chip.dataset.preset;
        simOrigin = state.simPreset = key;
        if (key === "live") {
          state.simValues = liveSimDefaults(state.snapshot);
        } else if (key === "spy10") {
          const base = liveSimDefaults(state.snapshot);
          state.simValues = { ...base, spy_dd: -10.5, vix: Math.max(28.5, base.vix), fear_greed: Math.min(12, base.fear_greed) };
        } else if (PRESETS[key]) {
          state.simValues = { ...PRESETS[key] };
        }
        renderSandboxSliders();
      });
    });

    bindChartHover();
    initScrollSpy();
  }

  function initScrollSpy() {
    const links = Array.from(document.querySelectorAll(".nav-links a[href^='#']"));
    const sections = links.map((a) => document.querySelector(a.getAttribute("href"))).filter(Boolean);
    if (!sections.length || typeof IntersectionObserver === "undefined") return;
    const setActive = (id) => {
      links.forEach((a) => a.classList.toggle("is-current", a.getAttribute("href") === `#${id}`));
    };
    setActive(sections[0].id);
    const io = new IntersectionObserver(
      (entries) => {
        const visible = entries.filter((e) => e.isIntersecting).sort((a, b) => b.intersectionRatio - a.intersectionRatio);
        if (visible.length) setActive(visible[0].target.id);
      },
      { rootMargin: "-20% 0px -65% 0px", threshold: [0, 0.15, 0.4] }
    );
    sections.forEach((sec) => io.observe(sec));
  }

  document.addEventListener("DOMContentLoaded", () => {
    initControls();
    loadAll(false);
  });
})();
