"""美股深层情绪四维纵深引擎（绝不修改主 7 维打分公式，绝不输出仓位/买卖建议）。

覆盖四大正交深层情绪维度（全部基于实测可用官方/免费数据源，带 20 分钟原子本地缓存）：
  1. positioning     筹码与仓位出清层（CTA 趋势仓位 + Vol-Control 机械杠杆系数 + CFTC 官方期货净头寸 + SOXL/SOXS & TQQQ/SQQQ 杠杆 ETF 美元成交比）
  2. options_micro   期权微观结构层（CNN/CBOE 5日 Equity Put/Call Ratio + ^VIX9D/^VIX/^VIX3M/^VIX6M 四点曲面 + ^SKEW 尾部偏度 + SPY 近3期权链 BS 净 Gamma & Put/Call Wall）
  3. internal_breadth 市场内部广度与 90% 投降日层（NYSE 52w 净新高新低 + McClellan 广度 + 50 只核心龙头 % Above MA50/MA200 + 近 10 日 90% 投降日/反攻日检测）
  4. narrative_reflex 叙事拥挤度与「利空钝化」反身性层（CNBC / MarketWatch / Google News RSS 恐惧叙事聚类 + 赫芬达尔拥挤度 + 跳空低开反包/VIX 逆势回落钝化监测）
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from src.us_daily import preferred_daily

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DEEP_CACHE_FILE = DATA_DIR / ".deep_sentiment_cache.json"
DEEP_CACHE_TTL_SEC = 1200  # 20 分钟原子磁盘缓存（重计算含 50 股广度 + 期权链 + CFTC + RSS）
CN_TZ = ZoneInfo("Asia/Shanghai")
ET_TZ = ZoneInfo("America/New_York")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

# 精选 50 只覆盖标普 500 全部 11 大行业与半导体核心链的高流动性龙头（用于内部广度与 90% 投降日/反攻日检测）
CORE_50_UNIVERSE = [
    # 科技与半导体 (14)
    "AAPL", "MSFT", "NVDA", "AVGO", "AMD", "TSM", "AMAT", "LRCX", "KLAC", "MU", "QCOM", "TXN", "ORCL", "CRM",
    # 互联网与通信 (5)
    "GOOGL", "META", "NFLX", "TMUS", "DIS",
    # 金融 (7)
    "JPM", "BAC", "WFC", "GS", "MS", "BRK-B", "V",
    # 可选与必选消费 (8)
    "AMZN", "TSLA", "HD", "MCD", "COST", "WMT", "PG", "KO",
    # 医疗健康 (6)
    "LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO",
    # 工业、能源、材料、公用、地产 (10)
    "CAT", "GE", "HON", "UNP", "XOM", "CVX", "LIN", "NEE", "PLD", "AMT",
]

NEWS_RSS_FEEDS = [
    ("CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("GoogleNews", "https://news.google.com/rss/search?q=S%26P+500+OR+Nasdaq+OR+VIX+OR+semiconductor+when:2d&hl=en-US&gl=US&ceid=US:en"),
]

NARRATIVE_THEMES = {
    "tariff_trade": ("关税与贸易摩擦", r"\b(tariff|tariffs|trade war|duties|sanction|export control|retaliat)\w*\b"),
    "rates_inflation": ("美债利率与通胀担忧", r"\b(inflation|cpi|pce|yield|yields|treasury|fed|fomc|rate hike|higher for longer|stagflation|powell)\w*\b"),
    "ai_semi_bubble": ("AI 资本开支与半导体估值", r"\b(nvidia|nvda|semiconductor|chip|chips|ai bubble|ai spend|capex|tech selloff|datacenter)\w*\b"),
    "recession_jobs": ("衰退与就业降温", r"\b(recession|slowdown|layoff|unemployment|payroll|gdp|consumer weak|hard landing|contraction)\w*\b"),
    "liquidity_crash": ("流动性紧缩与恐慌抛售", r"\b(selloff|sell-off|plunge|crash|panic|rout|bear market|correction|volatility|vix|margin call|carry trade|default)\w*\b"),
}

FEAR_KEYWORDS_RE = re.compile(
    r"\b(selloff|sell-off|plunge|plunges|crash|panic|rout|tumble|slump|fear|fears|recession|stagflation|bubble|"
    r"tariff|tariffs|warning|bear market|correction|drop|drops|sink|sinks|slide|slides|risk|crisis|turmoil|downturn)\b",
    flags=re.I,
)


def _clean_f(v, ndigits: int | None = None):
    if v is None:
        return None
    try:
        f = float(v)
    except Exception:
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, ndigits) if ndigits is not None else f


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


# ==============================================================================
# 通用数据拉取辅助：CNN 7 子项 + CFTC 官方周报 + Yahoo 批量行情
# ==============================================================================
def _fetch_cnn_subindicators() -> dict:
    """一次性提取 CNN Fear & Greed JSON 内嵌的官方底层子指标（5日 Equity PCR、McClellan 广度、52w 新高新低等）。"""
    out = {}
    try:
        r = requests.get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata/", headers=HTTP_HEADERS, timeout=10)
        r.raise_for_status()
        data = r.json()
        for k in ("put_call_options", "stock_price_strength", "stock_price_breadth", "junk_bond_demand", "safe_haven_demand"):
            node = data.get(k)
            if isinstance(node, dict):
                pts = node.get("data") or []
                last_y = pts[-1].get("y") if pts else None
                out[k] = {
                    "score": _clean_f(node.get("score"), 1),
                    "rating": str(node.get("rating") or ""),
                    "value": _clean_f(last_y, 3),
                }
    except Exception as e:
        log.warning("CNN 底层子指标拉取失败: %s", e)
    return out


def _fetch_cftc_cot() -> dict:
    """拉取 CFTC 官方 FinFutWk.txt 周度持仓报告，解析标普 500、纳指 100 与 VIX 期货杠杆基金净头寸。"""
    out = {}
    try:
        r = requests.get("https://www.cftc.gov/dea/newcot/FinFutWk.txt", headers=HTTP_HEADERS, timeout=12)
        r.raise_for_status()
        targets = {
            "E-MINI S&P 500 - CHICAGO MERCANTILE": "sp500",
            "NASDAQ MINI - CHICAGO MERCANTILE": "nasdaq",
            "VIX FUTURES - CBOE FUTURES": "vix",
        }
        for ln in r.text.splitlines():
            for prefix, key in targets.items():
                if prefix in ln and key not in out:
                    parts = [p.strip().strip('"') for p in ln.split(",")]
                    if len(parts) < 16:
                        continue
                    oi = float(parts[7])
                    am_l, am_s = float(parts[11]), float(parts[12])
                    lf_l, lf_s = float(parts[14]), float(parts[15])
                    lf_net = lf_l - lf_s
                    am_net = am_l - am_s
                    out[key] = {
                        "report_date": parts[2],
                        "open_interest": int(oi),
                        "asset_mgr_net": int(am_net),
                        "lev_fund_net": int(lf_net),
                        "lev_fund_net_pct_oi": round(100.0 * lf_net / max(oi, 1.0), 1),
                    }
    except Exception as e:
        log.warning("CFTC COT 周度持仓拉取失败: %s", e)
    return out


def _batch_download_1y(symbols: list[str]) -> dict[str, pd.DataFrame]:
    """高效批量拉取 2 年日线（优先接入 Gangtise 0 点官方日线，再由 Yahoo 补齐其余标的及缺失成交量，确保 60 日曲线全程具备满 252 日 52w 回看期）。"""
    out: dict[str, pd.DataFrame] = {}
    uniq = list(dict.fromkeys(symbols))
    if not uniq:
        return out

    # 1) 优先尝试 Gangtise 官方 0 点日线（覆盖 SPY/QQQ/SOXX 等核心 ETF，Yahoo 故障时仍可保障价格）
    gt_frames: dict[str, pd.DataFrame] = {}
    try:
        gt_frames = preferred_daily(uniq, "2y", adjusted=True) or {}
        for sym, gdf in gt_frames.items():
            if gdf is not None and not gdf.empty and "Close" in gdf.columns:
                sub = gdf.dropna(subset=["Close"]).copy()
                if not sub.empty:
                    sub.index = pd.to_datetime(sub.index).tz_localize(None)
                    out[sym] = sub
    except Exception as e:
        log.debug("深层情绪 Gangtise 日线优先拉取跳过: %s", e)

    # 2) 对 Gangtise 未覆盖标的及需要成交量的标的批量拉取 Yahoo 2 年日线
    need_yahoo = [s for s in uniq if s not in out or "Volume" not in out[s].columns]
    if need_yahoo:
        try:
            raw = yf.download(need_yahoo, period="2y", group_by="ticker", auto_adjust=True, progress=False, threads=True)
            if raw is not None and not raw.empty:
                def _extract_sub(sym: str) -> pd.DataFrame | None:
                    if isinstance(raw.columns, pd.MultiIndex):
                        if sym not in set(raw.columns.get_level_values(0)):
                            return None
                        s_df = raw[sym]
                    elif len(need_yahoo) == 1:
                        s_df = raw
                    else:
                        return None
                    s_df = s_df.dropna(subset=["Close"]).copy()
                    if s_df.empty:
                        return None
                    s_df.index = pd.to_datetime(s_df.index).tz_localize(None)
                    return s_df

                for sym in need_yahoo:
                    ydf = _extract_sub(sym)
                    if ydf is None:
                        continue
                    if sym in out:
                        # 保留 Gangtise 主源 OHLC 价格，仅按日期补齐 Volume（如 Yahoo 缺失则不覆盖价格）
                        if "Volume" in ydf.columns:
                            merged = out[sym].copy()
                            merged["Volume"] = ydf["Volume"].reindex(merged.index)
                            out[sym] = merged
                    else:
                        out[sym] = ydf
        except Exception as e:
            log.warning("深层情绪 Yahoo 批量行情拉取失败（保留 Gangtise 已得标的）: %s", e)
    return out


# ==============================================================================
# 维度 1：筹码与仓位出清层（Positioning & Forced Selling）
# ==============================================================================
def compute_positioning_layer(frames: dict[str, pd.DataFrame], cot_data: dict) -> dict:
    # 1) CTA 多周期趋势仓位估算（SPY/QQQ/SOXX 相对 20/50/100/200 日均线信号，范围 -100% ~ +100%）
    cta_signals = []
    cta_by_symbol = []
    for sym in ("SPY", "QQQ", "SOXX"):
        df = frames.get(sym)
        if df is None or len(df) < 50:
            continue
        c = df["Close"].dropna()
        px = float(c.iloc[-1])
        wins = [20, 50, 100, 200]
        votes = []
        windows = []
        for w in wins:
            if len(c) >= w:
                ma = float(c.tail(w).mean())
                above = px > ma
                votes.append(1.0 if above else -1.0)
                windows.append({"window": w, "above": bool(above), "gap_pct": round((px / ma - 1.0) * 100.0, 1) if ma > 0 else None})
        if votes:
            sig = sum(votes) / len(votes)
            cta_signals.append(sig)
            cta_by_symbol.append({"symbol": sym, "score_pct": round(100.0 * sig, 1), "windows": windows})
    cta_score_pct = round(100.0 * sum(cta_signals) / len(cta_signals), 1) if cta_signals else None

    # 2) Vol-Control 波动率目标基金机械杠杆估算（标普 10% 目标年化波 / 当前 20 日实现波 RV20）
    spy_df = frames.get("SPY")
    rv20_pct = None
    vol_ctrl_lev = None
    vol_ctrl_5d_chg = None
    if spy_df is not None and len(spy_df) >= 30:
        rets = spy_df["Close"].pct_change().dropna()
        rv_series = rets.rolling(20).std() * (252.0 ** 0.5) * 100.0
        rv_valid = rv_series.dropna()
        if not rv_valid.empty:
            rv20_pct = round(float(rv_valid.iloc[-1]), 1)
            vol_ctrl_lev = round(max(0.25, min(1.50, 10.0 / max(rv20_pct, 5.0))), 2)
            if len(rv_valid) >= 6:
                prev_rv = float(rv_valid.iloc[-6])
                prev_lev = max(0.25, min(1.50, 10.0 / max(prev_rv, 5.0)))
                vol_ctrl_5d_chg = round((vol_ctrl_lev - prev_lev) * 100.0, 1)  # 百分点变化

    # 3) 3x 杠杆 ETF 散户筹码流向比（SOXL vs SOXS、TQQQ vs SQQQ 的美元成交额对比及相对 20d 放量倍数）
    def _lev_etf_pair(bull_sym: str, bear_sym: str) -> dict | None:
        bdf = frames.get(bull_sym)
        sdf = frames.get(bear_sym)
        if bdf is None or sdf is None or bdf.empty or sdf.empty:
            return None
        b_dv = (bdf["Close"] * bdf["Volume"]).dropna()
        s_dv = (sdf["Close"] * sdf["Volume"]).dropna()
        if b_dv.empty or s_dv.empty:
            return None
        b_last = float(b_dv.iloc[-1])
        s_last = float(s_dv.iloc[-1])
        b_ma20 = float(b_dv.tail(20).mean()) or 1.0
        s_ma20 = float(s_dv.tail(20).mean()) or 1.0
        bear_share_pct = round(100.0 * s_last / max(b_last + s_last, 1.0), 1)
        return {
            "pair": f"{bull_sym}/{bear_sym}",
            "bull_dollar_vol_b": round(b_last / 1e9, 2),
            "bear_dollar_vol_b": round(s_last / 1e9, 2),
            "bear_share_pct": bear_share_pct,
            "bull_vol_ratio_20d": round(b_last / b_ma20, 2),
            "bear_vol_ratio_20d": round(s_last / s_ma20, 2),
        }

    semi_lev = _lev_etf_pair("SOXL", "SOXS")
    ndx_lev = _lev_etf_pair("TQQQ", "SQQQ")

    # 客观出清状态判断
    sp_cot = cot_data.get("sp500") or {}
    vix_cot = cot_data.get("vix") or {}
    signals = []
    if cta_score_pct is not None and cta_score_pct <= -40:
        signals.append("CTA 趋势仓位已深度转空")
    if vol_ctrl_lev is not None and vol_ctrl_lev <= 0.65:
        signals.append(f"Vol-Control 杠杆被迫压低至 {vol_ctrl_lev:.2f}x（机械去杠杆深水区）")
    if sp_cot.get("lev_fund_net_pct_oi") is not None and sp_cot["lev_fund_net_pct_oi"] <= -8.0:
        signals.append(f"CFTC 标普杠杆基金净空达 {sp_cot['lev_fund_net_pct_oi']:.1f}% OI")
    if semi_lev and semi_lev["bear_share_pct"] >= 32.0:
        signals.append(f"反指 SOXS 成交占比升至 {semi_lev['bear_share_pct']:.1f}%（空头情绪拥挤）")

    if len(signals) >= 3:
        status_tag = "筹码深度出清"
    elif len(signals) >= 1:
        status_tag = "机械去杠杆进行中"
    else:
        status_tag = "仓位结构平稳"

    summary = "；".join(signals) + "。" if signals else "CTA 趋势与波动率目标杠杆均未触及强平深水区，杠杆资金暂未出现极端投降。"

    return {
        "status_tag": status_tag,
        "summary": summary,
        "cta_score_pct": cta_score_pct,
        "cta_by_symbol": cta_by_symbol,
        "rv20_pct": rv20_pct,
        "vol_ctrl_leverage": vol_ctrl_lev,
        "vol_ctrl_5d_chg_pts": vol_ctrl_5d_chg,
        "cot_sp500": sp_cot,
        "cot_nasdaq": cot_data.get("nasdaq") or {},
        "cot_vix": vix_cot,
        "semi_lev_etf": semi_lev,
        "ndx_lev_etf": ndx_lev,
    }


# ==============================================================================
# 维度 2：期权微观结构与做市商 Gamma 层（Options Microstructure）
# ==============================================================================
def _compute_spy_gex_and_walls(spot_px: float | None) -> dict:
    """读取 SPY 近 3 个到期日期权链，优先使用 IBKR OPRA 真实 Greeks（未开启或异常时自动降级 Yahoo BS 估算）计算做市商净 Gamma（GEX）及 Put/Call 墙。"""
    if not spot_px or spot_px <= 0:
        return {}
    now_d = datetime.now(ET_TZ).date()
    exps: list[str] = []
    occ_records: list[dict] = []

    try:
        t = yf.Ticker("SPY")
        exps = list(t.options[:3])
        for exp_str in exps:
            chain = t.option_chain(exp_str)
            for side, df_opt in (("call", chain.calls), ("put", chain.puts)):
                if df_opt is None or df_opt.empty:
                    continue
                for r in df_opt.to_dict(orient="records"):
                    k = _clean_f(r.get("strike"))
                    oi = _clean_f(r.get("openInterest")) or 0.0
                    iv = _clean_f(r.get("impliedVolatility")) or 0.0
                    if not k or oi <= 0:
                        continue
                    if not (spot_px * 0.85 <= k <= spot_px * 1.15):
                        continue
                    occ_records.append({
                        "exp": exp_str,
                        "side": side,
                        "strike": k,
                        "oi": oi,
                        "yf_iv": iv,
                    })
    except Exception as e:
        log.debug("Yahoo SPY 期权链拉取失败（若有 IBKR 将直连 OPRA）: %s", e)

    # 若 Yahoo 盘后/节假日将 OI 清零，自动从 Nasdaq OPRA 公开接口补齐近 3 期官方 OCC 持仓量（仅在 IBKR 可用时，避免单测外网依赖）
    if exps and not occ_records:
        try:
            from src.ibkr_options import fetch_nasdaq_occ_records, is_ibkr_available

            if is_ibkr_available():
                for exp_str in exps:
                    occ_records.extend(fetch_nasdaq_occ_records("SPY", exp_str, float(spot_px)))
        except Exception as e:
            log.debug("Nasdaq OCC 持仓补齐失败: %s", e)

    # 1) 优先走本地只读 IBKR OPRA 真实 Greeks（Gateway 未开启时 <5ms 返回 None）
    try:
        from src.ibkr_options import fetch_ibkr_spy_gex_and_walls

        ibkr_res = fetch_ibkr_spy_gex_and_walls(
            spot_px=spot_px,
            occ_exps=exps or None,
            occ_records=occ_records or None,
        )
        if ibkr_res and ibkr_res.get("gamma_contracts_used", 0) > 0:
            return ibkr_res
    except Exception as e:
        log.debug("IBKR OPRA SPY GEX 回退 Yahoo: %s", e)

    # 2) 自动降级：沿用 Yahoo 期权链 + Black-Scholes Gamma 估算
    if not exps:
        return {}
    try:
        net_gex_m = 0.0
        gamma_contracts_used = 0
        put_oi_by_strike: dict[float, float] = {}
        call_oi_by_strike: dict[float, float] = {}
        total_put_oi = 0.0
        total_call_oi = 0.0
        flip_inputs: list[tuple[str, float, float, float, float]] = []

        for r in occ_records:
            exp_str = r["exp"]
            side = r["side"]
            k = r["strike"]
            oi = r["oi"]
            iv = r["yf_iv"]
            dte = max(1, (datetime.strptime(exp_str, "%Y-%m-%d").date() - now_d).days)
            t_yr = dte / 365.0
            sqrt_t = math.sqrt(t_yr)

            if side == "call":
                total_call_oi += oi
                call_oi_by_strike[k] = call_oi_by_strike.get(k, 0.0) + oi
            else:
                total_put_oi += oi
                put_oi_by_strike[k] = put_oi_by_strike.get(k, 0.0) + oi

            if 0.05 <= iv <= 2.5:
                d1 = (math.log(spot_px / k) + 0.5 * iv * iv * t_yr) / (iv * sqrt_t)
                gamma = _norm_pdf(d1) / (spot_px * iv * sqrt_t)
                # 标准做市商假定：客户多买入 Put、卖出 Covered Call => 做市商净空 Put Gamma、净多 Call Gamma
                dollar_gex = gamma * oi * 100.0 * (spot_px ** 2) * 0.01 / 1e6  # 单位：$M per 1% move
                net_gex_m += dollar_gex if side == "call" else -dollar_gex
                gamma_contracts_used += 1
                flip_inputs.append((side, k, oi, t_yr, iv))

        below_puts = {k: v for k, v in put_oi_by_strike.items() if k <= spot_px}
        above_calls = {k: v for k, v in call_oi_by_strike.items() if k >= spot_px}
        put_wall = max(below_puts.items(), key=lambda x: x[1])[0] if below_puts else None
        call_wall = max(above_calls.items(), key=lambda x: x[1])[0] if above_calls else None
        near_pcr_oi = round(total_put_oi / max(total_call_oi, 1.0), 2) if total_call_oi > 0 else None
        from src.ibkr_options import estimate_gamma_flip

        gamma_flip = estimate_gamma_flip(float(spot_px), flip_inputs) if gamma_contracts_used >= 4 else None
        dist_to_flip_pct = round((float(spot_px) / gamma_flip - 1.0) * 100.0, 2) if (gamma_flip and gamma_flip > 0) else None

        if gamma_contracts_used == 0:
            gex_val = None
            regime = "隐波缺失，Gamma 数据不足"
        else:
            gex_val = round(net_gex_m, 1)
            regime = "负 Gamma（放大杀跌波动）" if net_gex_m < -50.0 else ("正 Gamma（做市商压制波动）" if net_gex_m > 50.0 else "中性 Gamma 临界区")
        return {
            "expirations": exps,
            "spot": round(float(spot_px), 2),
            "net_gex_million": gex_val,
            "gamma_contracts_used": gamma_contracts_used,
            "gamma_regime": regime,
            "gamma_flip": gamma_flip,
            "dist_to_flip_pct": dist_to_flip_pct,
            "put_wall": round(put_wall, 1) if put_wall else None,
            "call_wall": round(call_wall, 1) if call_wall else None,
            "near_oi_pcr": near_pcr_oi,
            "source": "yahoo",
        }
    except Exception as e:
        log.warning("SPY 期权链 GEX 计算失败: %s", e)
        return {}


def compute_options_micro_layer(frames: dict[str, pd.DataFrame], cnn_subs: dict, raw_metrics: dict) -> dict:
    def _last(sym: str) -> float | None:
        df = frames.get(sym)
        if df is None or df.empty:
            return None
        return _clean_f(df["Close"].dropna().iloc[-1], 2)

    vix9d = _last("^VIX9D")
    vix = _clean_f(raw_metrics.get("vix"), 2) or _last("^VIX")
    vix3m = _clean_f(raw_metrics.get("vix3m"), 2) or _last("^VIX3M")
    vix6m = _last("^VIX6M")
    skew = _last("^SKEW")

    vix9d_vix_ratio = round(vix9d / vix, 3) if (vix9d and vix and vix > 0) else None
    pcr_node = cnn_subs.get("put_call_options") or {}
    equity_pcr_5d = pcr_node.get("value")
    equity_pcr_score = pcr_node.get("score")

    spy_spot = _clean_f(raw_metrics.get("spy_last")) or _last("SPY")
    gex_info = _compute_spy_gex_and_walls(spy_spot)

    alerts = []
    if vix9d_vix_ratio is not None and vix9d_vix_ratio >= 1.05:
        alerts.append(f"9日超短波倒挂 ({vix9d_vix_ratio:.2f}x)，短期 0DTE/事件对冲拥挤")
    if equity_pcr_5d is not None and equity_pcr_5d >= 0.85:
        alerts.append(f"5日个股 Put/Call 比达 {equity_pcr_5d:.3f}（极端抢购看跌保护）")
    if gex_info.get("net_gex_million") is not None and gex_info["net_gex_million"] < -50:
        alerts.append(f"SPY 做市商处于负 Gamma（{gex_info['net_gex_million']:+.0f}M），盘中波动放大")
    if skew is not None and skew >= 145:
        alerts.append(f"SKEW 尾部偏度偏高 ({skew:.1f})，机构仍在定价黑天鹅尾部")

    status_tag = "期权对冲极度拥挤" if len(alerts) >= 2 else ("期权防御升温" if len(alerts) == 1 else "期权微观平稳")
    summary = "；".join(alerts) + "。" if alerts else "短期波动率曲面、个股认沽比与做市商 Gamma 整体处于均衡状态。"

    return {
        "status_tag": status_tag,
        "summary": summary,
        "curve": {
            "vix9d": vix9d,
            "vix": vix,
            "vix3m": vix3m,
            "vix6m": vix6m,
            "vix9d_vix_ratio": vix9d_vix_ratio,
        },
        "skew": skew,
        "equity_pcr_5d": equity_pcr_5d,
        "equity_pcr_score": equity_pcr_score,
        "gex": gex_info,
    }


# ==============================================================================
# 维度 3：市场内部广度与「90% 投降日 / 反攻日」层（Internal Breadth & Capitulation）
# ==============================================================================
def compute_internal_breadth_layer(core_frames: dict[str, pd.DataFrame], cnn_subs: dict) -> dict:
    above_ma50 = 0
    above_ma200 = 0
    valid_ma200 = 0
    near_52w_low = 0
    valid_stocks = 0

    # 构建最近 12 个共同交易日的上涨/下跌家数与上涨/下跌成交量占比，精准检测 90% 投降日、反攻日与量价分歧日
    daily_stats: dict[str, dict] = {}
    for sym in CORE_50_UNIVERSE:
        df = core_frames.get(sym)
        if df is None or len(df) < 60:
            continue
        c = df["Close"].dropna()
        v = df["Volume"].fillna(0.0) if "Volume" in df.columns else pd.Series(0.0, index=df.index)
        if len(c) < 60:
            continue
        valid_stocks += 1
        last_px = float(c.iloc[-1])
        ma50 = float(c.tail(50).mean())
        low_52w = float(c.tail(252).min())
        if last_px > ma50:
            above_ma50 += 1
        if len(c) >= 200:
            valid_ma200 += 1
            if last_px > float(c.tail(200).mean()):
                above_ma200 += 1
        if low_52w > 0 and last_px <= low_52w * 1.03:
            near_52w_low += 1

        rets = c.pct_change().dropna().tail(12)
        for dt_idx, ret_val in rets.items():
            ds = dt_idx.strftime("%Y-%m-%d")
            st = daily_stats.setdefault(ds, {"up_cnt": 0, "dn_cnt": 0, "up_vol": 0.0, "dn_vol": 0.0})
            vol_val = float(v.loc[dt_idx]) if dt_idx in v.index else 0.0
            dollar_v = vol_val * float(c.loc[dt_idx])
            if ret_val > 0:
                st["up_cnt"] += 1
                st["up_vol"] += dollar_v
            elif ret_val < 0:
                st["dn_cnt"] += 1
                st["dn_vol"] += dollar_v

    nyse_strength = cnn_subs.get("stock_price_strength") or {}
    nyse_mcclellan = cnn_subs.get("stock_price_breadth") or {}
    safe_haven = cnn_subs.get("safe_haven_demand") or {}

    # 覆盖率门禁：至少 20 只龙头有效才执行内部广度分类，杜绝行情断流时 0/50 误报「内部深度超卖」
    if valid_stocks < 20:
        return {
            "insufficient_data": True,
            "status_tag": "广度数据不足",
            "summary": f"有效行情样本仅 {valid_stocks}/{len(CORE_50_UNIVERSE)} 只，数据不足暂停内部广度与投降日判定。",
            "sample_size": valid_stocks,
            "pct_above_ma50": None,
            "pct_above_ma200": None,
            "pct_near_52w_low": None,
            "nyse_net_52w_hl_pct": nyse_strength.get("value"),
            "nyse_mcclellan": nyse_mcclellan.get("value"),
            "safe_haven_20d_spread_pct": safe_haven.get("value"),
            "capitulation_days_10d": [],
            "thrust_days_10d": [],
            "divergent_days_10d": [],
            "daily_10d": [],
            "latest_day": None,
        }

    pct_above_ma50 = round(100.0 * above_ma50 / valid_stocks, 1)
    pct_above_ma200 = round(100.0 * above_ma200 / valid_ma200, 1) if valid_ma200 >= 15 else None
    pct_near_52w_low = round(100.0 * near_52w_low / valid_stocks, 1)

    sorted_days = sorted(daily_stats.keys())[-10:]
    cap_days_90: list[dict] = []
    thrust_days_90: list[dict] = []
    divergent_days_10d: list[dict] = []
    daily_series: list[dict] = []
    latest_day_breadth = None
    for ds in sorted_days:
        st = daily_stats[ds]
        tot_cnt = st["up_cnt"] + st["dn_cnt"]
        tot_vol = st["up_vol"] + st["dn_vol"]
        if tot_cnt < 25 or tot_vol <= 0:
            continue
        dn_vol_pct = round(100.0 * st["dn_vol"] / tot_vol, 1)
        up_vol_pct = round(100.0 * st["up_vol"] / tot_vol, 1)
        dn_cnt_pct = round(100.0 * st["dn_cnt"] / tot_cnt, 1)
        up_cnt_pct = round(100.0 * st["up_cnt"] / tot_cnt, 1)
        cap_hit = dn_vol_pct >= 88.0 or dn_cnt_pct >= 88.0
        thr_hit = up_vol_pct >= 88.0 or up_cnt_pct >= 88.0
        is_divergent = bool(cap_hit and thr_hit)
        day_obj = {
            "date": ds,
            "down_vol_pct": dn_vol_pct,
            "up_vol_pct": up_vol_pct,
            "down_cnt_pct": dn_cnt_pct,
            "up_cnt_pct": up_cnt_pct,
            "divergent": is_divergent,
        }
        latest_day_breadth = day_obj
        daily_series.append(day_obj)
        if is_divergent:
            divergent_days_10d.append(day_obj)
        elif cap_hit:
            cap_days_90.append(day_obj)
        elif thr_hit:
            thrust_days_90.append(day_obj)

    ma200_txt = f"{pct_above_ma200:.0f}%" if pct_above_ma200 is not None else "数据不足"
    if cap_days_90 and thrust_days_90 and thrust_days_90[-1]["date"] > cap_days_90[-1]["date"]:
        status_tag = "投降后现反攻信号"
        summary = (
            f"核心 50 强仅 {pct_above_ma50:.0f}% 站上 50 日线；近 10 日先于 {cap_days_90[-1]['date']} 触发极端抛售日，"
            f"随后于 {thrust_days_90[-1]['date']} 出现 {thrust_days_90[-1]['up_vol_pct']:.0f}% 上涨成交额反攻。"
        )
    elif pct_above_ma50 <= 28.0 or cap_days_90:
        status_tag = "内部深度超卖"
        cap_txt = f"近 10 日捕获 {len(cap_days_90)} 次 90% 级投降抛售日（最近 {cap_days_90[-1]['date']}）" if cap_days_90 else "暂未出现单日 90% 无差别投降日"
        summary = f"50 大龙头仅 {pct_above_ma50:.0f}% 站上 50 日线、{ma200_txt} 站上 200 日线；{cap_txt}。"
    elif divergent_days_10d:
        status_tag = "家数与成交额分歧"
        summary = f"近 10 日出现 {len(divergent_days_10d)} 次家数与成交额极端背离（最近 {divergent_days_10d[-1]['date']}），50 大龙头 {pct_above_ma50:.0f}% 站上 50 日线。"
    else:
        status_tag = "内部广度分化"
        summary = (
            f"50 大龙头 {pct_above_ma50:.0f}% 位于 50 日线上方、{ma200_txt} 位于 200 日线上方，"
            f"NYSE 52 周净新高新低为 {nyse_strength.get('value') or 0:+.2f}%。"
        )

    return {
        "insufficient_data": False,
        "status_tag": status_tag,
        "summary": summary,
        "sample_size": valid_stocks,
        "pct_above_ma50": pct_above_ma50,
        "pct_above_ma200": pct_above_ma200,
        "pct_near_52w_low": pct_near_52w_low,
        "nyse_net_52w_hl_pct": nyse_strength.get("value"),
        "nyse_mcclellan": nyse_mcclellan.get("value"),
        "safe_haven_20d_spread_pct": safe_haven.get("value"),
        "capitulation_days_10d": cap_days_90,
        "thrust_days_10d": thrust_days_90,
        "divergent_days_10d": divergent_days_10d,
        "daily_10d": daily_series,
        "latest_day": latest_day_breadth,
    }


# ==============================================================================
# 维度 4：叙事拥挤度与「利空钝化」反身性层（Narrative & Bad-News-Good-Reaction）
# ==============================================================================
def _fetch_market_headlines() -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for src_name, url in NEWS_RSS_FEEDS:
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=8)
            r.raise_for_status()
            titles = re.findall(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", r.text, flags=re.S)
            for raw_t in titles[1:16]:
                t = html.unescape(re.sub(r"<[^>]+>", "", raw_t)).strip()
                t = " ".join(t.split())
                if len(t) < 18:
                    continue
                low = t.lower()
                if low in seen:
                    continue
                seen.add(low)
                items.append({"source": src_name, "title": t})
        except Exception as e:
            log.debug("RSS 头条 %s 拉取失败: %s", src_name, e)
    return items[:40]


def compute_narrative_reflex_layer(frames: dict[str, pd.DataFrame], headlines: list[dict] | None = None) -> dict:
    news_list = headlines if headlines is not None else _fetch_market_headlines()
    theme_counts: dict[str, int] = {k: 0 for k in NARRATIVE_THEMES}
    fear_hits = 0
    matched_titles = 0

    for item in news_list:
        t = item["title"]
        if FEAR_KEYWORDS_RE.search(t):
            fear_hits += 1
        any_theme = False
        for tk, (_, pat) in NARRATIVE_THEMES.items():
            if re.search(pat, t, flags=re.I):
                theme_counts[tk] += 1
                any_theme = True
        if any_theme:
            matched_titles += 1

    total_news = len(news_list)
    fear_density_pct = round(100.0 * fear_hits / max(total_news, 1), 1) if total_news > 0 else 0.0

    # 赫芬达尔叙事拥挤度指数 (HHI: 0–100%，越高代表全市场媒体聚焦在单一恐慌主线)
    theme_sum = sum(theme_counts.values())
    if theme_sum > 0:
        hhi = sum((cnt / theme_sum) ** 2 for cnt in theme_counts.values())
        concentration_pct = round(100.0 * hhi, 1)
    else:
        concentration_pct = 0.0

    ranked_themes = sorted(
        [
            {
                "key": k,
                "label": NARRATIVE_THEMES[k][0],
                "count": cnt,
                "share_pct": round(100.0 * cnt / max(theme_sum, 1), 1) if theme_sum > 0 else 0.0,
            }
            for k, cnt in theme_counts.items()
            if cnt > 0
        ],
        key=lambda x: x["count"],
        reverse=True,
    )
    dominant_theme = ranked_themes[0]["label"] if ranked_themes else "分散无单一恐慌主线"

    # 客观「利空钝化（Bad News, Good Reaction）」近 5 日盘面行为检测：
    # 1) 跳空低开收阳反包（Gap-Down Green Reversal）：开盘低于昨收 >= 0.4%，收盘高于开盘且收复半数以上缺口
    # 2) 跌不动且隐波逆势回落（Vol Crush on Soft Tape）：SPY/SOXX 日跌幅 <= 0% 但 VIX 逆势下跌 >= 2%
    gap_reversals = 0
    vol_crush_days = 0
    checked_syms = ["SPY", "QQQ", "SOXX", "NVDA", "MSFT", "AAPL"]
    for sym in checked_syms:
        df = frames.get(sym)
        if df is None or len(df) < 7:
            continue
        sub = df.tail(6)
        for i in range(1, len(sub)):
            prev_c = float(sub["Close"].iloc[i - 1])
            o = float(sub["Open"].iloc[i])
            c = float(sub["Close"].iloc[i])
            if prev_c > 0 and (o / prev_c - 1.0) <= -0.004 and c > o and (c - o) >= 0.5 * (prev_c - o):
                gap_reversals += 1

    spy_df = frames.get("SPY")
    vix_df = frames.get("^VIX")
    if spy_df is not None and vix_df is not None:
        common = pd.DataFrame({
            "spy_ret": spy_df["Close"].pct_change(),
            "vix_ret": vix_df["Close"].pct_change(),
        }).dropna().tail(5)
        for _, r in common.iterrows():
            if float(r["spy_ret"]) <= 0.001 and float(r["vix_ret"]) <= -0.02:
                vol_crush_days += 1

    # 综合钝化评级
    if (gap_reversals >= 4 or vol_crush_days >= 2) and fear_density_pct >= 25.0:
        reflex_tag = "显现利空钝化特征"
        reflex_note = f"媒体恐惧词密度 {fear_density_pct:.0f}%，但近 5 日核心权重大盘出现 {gap_reversals} 次跳空低开反包、{vol_crush_days} 日跌势中 VIX 逆势回落，资金开始对利空免疫。"
    elif gap_reversals >= 2 or vol_crush_days >= 1:
        reflex_tag = "初现承接抗跌"
        reflex_note = f"近 5 日录得 {gap_reversals} 次龙头跳空低开收阳反包与 {vol_crush_days} 次弱势降波，叙事主线聚焦「{dominant_theme}」。"
    else:
        reflex_tag = "尚未见利空钝化"
        reflex_note = f"近 5 日跳空低开反包 {gap_reversals} 次、弱势降波 {vol_crush_days} 次，市场对「{dominant_theme}」类负面催化仍具敏感性。"

    return {
        "status_tag": reflex_tag,
        "summary": reflex_note,
        "headlines_scanned": total_news,
        "fear_density_pct": fear_density_pct,
        "concentration_pct": concentration_pct,
        "dominant_theme": dominant_theme,
        "themes": ranked_themes[:4],
        "gap_reversals_5d": gap_reversals,
        "vol_crush_days_5d": vol_crush_days,
        "sample_headlines": [h["title"] for h in news_list[:4]],
    }


# ==============================================================================
# 维度 5：SPY + 巨无霸「最后堡垒」补跌共振 与 SOXL 3x 损耗引擎
# ==============================================================================
FORTRESS_LEADERS = [
    ("AAPL", "苹果"),
    ("MSFT", "微软"),
    ("BRK-B", "伯克希尔"),
    ("GOOGL", "谷歌"),
    ("AMZN", "亚马逊"),
    ("COST", "好市多"),
]


def _calc_rsi14(series: pd.Series) -> float | None:
    s = series.dropna()
    if len(s) < 16:
        return None
    delta = s.diff().dropna()
    gain = delta.clip(lower=0.0).rolling(14).mean()
    loss = (-delta.clip(upper=0.0)).rolling(14).mean()
    last_l = float(loss.iloc[-1])
    last_g = float(gain.iloc[-1])
    if last_l == 0:
        return 100.0
    rs = last_g / last_l
    return round(100.0 - 100.0 / (1.0 + rs), 1)


def _fetch_yf_occ_pcr(symbol: str, exp_str: str, spot: float) -> float | None:
    """盘后 IBKR OI 暂缺时，仅按相同到期日补充 OCC 持仓 Put/Call 比。"""
    if not exp_str or not spot or spot <= 0:
        return None
    try:
        t = yf.Ticker(symbol)
        if exp_str not in list(t.options):
            return None
        chain = t.option_chain(exp_str)
        put_oi = 0.0
        call_oi = 0.0
        for side, df_opt in (("call", chain.calls), ("put", chain.puts)):
            if df_opt is None or df_opt.empty:
                continue
            for r in df_opt.to_dict(orient="records"):
                k = _clean_f(r.get("strike"))
                oi = _clean_f(r.get("openInterest")) or 0.0
                if k and oi > 0 and spot * 0.85 <= k <= spot * 1.15:
                    if side == "call":
                        call_oi += oi
                    else:
                        put_oi += oi
        if call_oi > 0:
            return round(put_oi / max(call_oi, 1.0), 2)
    except Exception:
        pass
    try:
        from src.ibkr_options import fetch_nasdaq_occ_pcr

        return fetch_nasdaq_occ_pcr(symbol, exp_str, spot)
    except Exception:
        return None


def _fetch_symbol_opt_temp(symbol: str, label: str, spot: float | None) -> dict:
    """读取单个标的最近一个常规到期日（单期限，过滤 <4 天超短末日期权噪音）的平值隐波（ATM IV）与持仓 Put/Call 比，并披露各自到期日与剩余天数。"""
    base = {"symbol": symbol, "label": label, "spot": _clean_f(spot, 2), "atm_iv_pct": None, "oi_pcr": None, "exp": None, "dte": None, "source": "yahoo"}
    if not spot or spot <= 0:
        return base
    try:
        t = yf.Ticker(symbol)
        all_exps = list(t.options)
        if not all_exps:
            return base
        now_d = datetime.now(ET_TZ).date()
        clean_exps = [e for e in all_exps if (datetime.strptime(e, "%Y-%m-%d").date() - now_d).days >= 4]
        exp_str = (clean_exps or all_exps)[0]
        dte = max(0, (datetime.strptime(exp_str, "%Y-%m-%d").date() - now_d).days)
        ivs: list[float] = []
        put_oi = 0.0
        call_oi = 0.0
        chain = t.option_chain(exp_str)
        for side, df_opt in (("call", chain.calls), ("put", chain.puts)):
            if df_opt is None or df_opt.empty:
                continue
            for r in df_opt.to_dict(orient="records"):
                k = _clean_f(r.get("strike"))
                oi = _clean_f(r.get("openInterest")) or 0.0
                iv = _clean_f(r.get("impliedVolatility")) or 0.0
                if not k:
                    continue
                if spot * 0.85 <= k <= spot * 1.15 and oi > 0:
                    if side == "call":
                        call_oi += oi
                    else:
                        put_oi += oi
                if spot * 0.94 <= k <= spot * 1.06 and 0.08 <= iv <= 2.5 and oi >= 5:
                    ivs.append(iv * 100.0)
        atm_iv = round(float(np.median(ivs)), 1) if ivs else None
        oi_pcr = round(put_oi / max(call_oi, 1.0), 2) if call_oi > 0 else None
        base.update({"atm_iv_pct": atm_iv, "oi_pcr": oi_pcr, "exp": exp_str, "dte": dte})
    except Exception as e:
        log.debug("期权跨品种温度 %s 拉取失败: %s", symbol, e)
    return base


def compute_soxl_resonance_layer(
    frames: dict[str, pd.DataFrame],
    raw_metrics: dict,
    fetch_options: bool = True,
) -> dict:
    """计算「SPY + 巨无霸最后堡垒补跌共振」、「SOXL 3x 波动损耗仪」与「期权跨品种温度」。"""
    def _stock_stat(sym: str, name: str) -> dict | None:
        df = frames.get(sym)
        if df is None or len(df) < 30:
            return None
        c = df["Close"].dropna()
        if len(c) < 30:
            return None
        last_px = float(c.iloc[-1])
        hi52 = float(c.tail(252).max())
        dd52 = (last_px / hi52 - 1.0) * 100.0 if hi52 > 0 else 0.0
        ma50 = float(c.tail(50).mean()) if len(c) >= 50 else None
        vs50 = (last_px / ma50 - 1.0) * 100.0 if (ma50 and ma50 > 0) else None
        # 严格满 200 个交易日才判定 200 日均线，杜绝 30 天短序列误报「跌破 200 日线」
        if len(c) >= 200:
            ma200 = float(c.tail(200).mean())
            vs200 = round((last_px / ma200 - 1.0) * 100.0, 1) if ma200 > 0 else None
            below_ma200: bool | None = bool(last_px < ma200)
        else:
            vs200 = None
            below_ma200 = None
        chg20 = (last_px / float(c.iloc[-21]) - 1.0) * 100.0 if len(c) >= 21 and float(c.iloc[-21]) > 0 else None
        broken = (dd52 <= -12.0) or (below_ma200 is True)
        return {
            "symbol": sym,
            "name": name,
            "last": round(last_px, 2),
            "high_52w": round(hi52, 2),
            "dd_52w_pct": round(dd52, 2),
            "vs_ma50_pct": round(vs50, 1) if vs50 is not None else None,
            "vs_ma200_pct": vs200,
            "chg_20d_pct": round(chg20, 1) if chg20 is not None else None,
            "below_ma200": below_ma200,
            "broken": bool(broken),
        }

    spy_stat = _stock_stat("SPY", "标普 500")
    soxx_stat = _stock_stat("SOXX", "费城半导体")
    leaders: list[dict] = []
    for sym, nm in FORTRESS_LEADERS:
        st = _stock_stat(sym, nm)
        if st:
            leaders.append(st)

    aapl_stat = next((x for x in leaders if x["symbol"] == "AAPL"), None)
    broken_cnt = sum(1 for x in leaders if x["broken"])
    below200_cnt = sum(1 for x in leaders if x["below_ma200"] is True)

    # 近 20 日「压舱石巨头 vs SPY」平均相关性（识别 Correlation -> 1 全面共振）
    avg_corr_20d = None
    spy_df = frames.get("SPY")
    if spy_df is not None and len(spy_df) >= 25:
        spy_ret = spy_df["Close"].pct_change().dropna().tail(20)
        corrs = []
        for sym, _ in FORTRESS_LEADERS:
            ldf = frames.get(sym)
            if ldf is None or len(ldf) < 25:
                continue
            l_ret = ldf["Close"].pct_change().dropna()
            joined = pd.concat([spy_ret.rename("spy"), l_ret.rename("l")], axis=1, sort=False).dropna().tail(20)
            if len(joined) >= 12 and float(joined["spy"].std()) > 0 and float(joined["l"].std()) > 0:
                cv = float(joined["spy"].corr(joined["l"]))
                if math.isfinite(cv):
                    corrs.append(cv)
        if corrs:
            avg_corr_20d = round(sum(corrs) / len(corrs), 2)

    spy_dd_pct = _clean_f(raw_metrics.get("spy_dd_pct"))
    spy_dd_val = round(spy_dd_pct * 100.0, 2) if spy_dd_pct is not None else (spy_stat["dd_52w_pct"] if spy_stat else None)
    soxx_dd_pct = _clean_f(raw_metrics.get("soxx_dd_pct"))
    soxx_dd_val = round(soxx_dd_pct * 100.0, 2) if soxx_dd_pct is not None else (soxx_stat["dd_52w_pct"] if soxx_stat else None)
    aapl_dd_val = aapl_stat["dd_52w_pct"] if aapl_stat else None
    div_gap = round((soxx_dd_val or 0.0) - (spy_dd_val or 0.0), 1) if (soxx_dd_val is not None and spy_dd_val is not None) else None

    fortress_insufficient = (spy_stat is None and len(leaders) < 3)
    aapl_broken = bool(aapl_stat and aapl_stat["broken"])
    if fortress_insufficient:
        stage = None
        stage_tag = "共振数据不足"
        stage_summary = "未能获取足够的标普与权重巨头日线样本，暂停共振阶段判定。"
    elif (spy_dd_val is not None and spy_dd_val <= -10.0) and (aapl_broken or broken_cnt >= 4):
        stage = 3
        stage_tag = "全面共振出清期"
        stage_summary = (
            f"标普回撤 {spy_dd_val:.1f}%、苹果回撤 {aapl_dd_val if aapl_dd_val is not None else 0:.1f}%，"
            f"6 大压舱石已有 {broken_cnt}/6 只破位补跌，全市场进入无差别共振出清。"
        )
    elif (spy_dd_val is not None and spy_dd_val <= -7.5) and (broken_cnt >= 3 or (aapl_dd_val is not None and aapl_dd_val <= -10.0)):
        stage = 2
        stage_tag = "权重松动传导期"
        stage_summary = (
            f"6 大压舱石已有 {broken_cnt}/6 只走弱破位，标普回撤 {spy_dd_val:.1f}%，调整正从高弹性芯片向核心权重传导。"
        )
    elif soxx_dd_val is not None and soxx_dd_val <= -20.0:
        stage = 1
        stage_tag = "分化背离期（高 Beta 单边回调）"
        if aapl_stat and aapl_stat["vs_ma200_pct"] is not None:
            aapl_txt = f"苹果仅回撤 {aapl_dd_val:.2f}%（距 200 日线 {aapl_stat['vs_ma200_pct']:+.1f}%）"
        elif aapl_stat:
            aapl_txt = f"苹果仅回撤 {aapl_dd_val:.2f}%"
        else:
            aapl_txt = "苹果数据待补"
        stage_summary = (
            f"半导体已深跌 {soxx_dd_val:.1f}%，但标普回撤 {spy_dd_val if spy_dd_val is not None else 0:.1f}%、{aapl_txt}，"
            f"6 大压舱石仅 {broken_cnt}/6 只破位，尚未形成大盘与巨头全面共振。"
        )
    else:
        stage = 0
        stage_tag = "大盘与权重整体平稳"
        stage_summary = "标普、苹果等压舱石与半导体均未出现显著深跌，市场结构平稳。"

    # 2) SOXL 本体状态与 3x 波动损耗速率仪
    soxl_df = frames.get("SOXL")
    soxx_df = frames.get("SOXX")
    soxl_tel: dict = {}
    if soxl_df is not None and len(soxl_df) >= 25:
        sc = soxl_df["Close"].dropna()
        slast = float(sc.iloc[-1])
        shi52 = float(sc.tail(252).max())
        sdd52 = round((slast / shi52 - 1.0) * 100.0, 2) if shi52 > 0 else None
        schg1 = round((slast / float(sc.iloc[-2]) - 1.0) * 100.0, 2) if len(sc) >= 2 and float(sc.iloc[-2]) > 0 else None
        schg20 = round((slast / float(sc.iloc[-21]) - 1.0) * 100.0, 1) if len(sc) >= 21 and float(sc.iloc[-21]) > 0 else None
        srsi = _calc_rsi14(sc)

        soxx_rv20 = None
        soxx_rv60 = None
        ann_vol_drag = None
        ann_fin_drag = -10.0  # 约 2x 联邦基金利率 + 0.95% 管理费
        mon_tot_drag = None
        lin3x_20d = None
        path_drag_20d = None
        if soxx_df is not None and len(soxx_df) >= 25:
            xc = soxx_df["Close"].dropna()
            xrets = xc.pct_change().dropna()
            if len(xrets) >= 20:
                rv20 = float(xrets.tail(20).std()) * (252.0 ** 0.5)
                soxx_rv20 = round(rv20 * 100.0, 1)
                # 精确几何复利波动损耗率：exp(-3*sigma^2) - 1；月度总损耗含约 10% 年化融资/管理费
                ann_vol_drag = round(math.expm1(-3.0 * (rv20 ** 2)) * 100.0, 1)
                mon_tot_drag = round(math.expm1((-3.0 * (rv20 ** 2) - 0.10) / 12.0) * 100.0, 1)
            if len(xrets) >= 60:
                soxx_rv60 = round(float(xrets.tail(60).std()) * (252.0 ** 0.5) * 100.0, 1)
            if len(xc) >= 21 and float(xc.iloc[-21]) > 0:
                x20 = (float(xc.iloc[-1]) / float(xc.iloc[-21]) - 1.0) * 100.0
                lin3x_20d = round(3.0 * x20, 1)
                if schg20 is not None:
                    path_drag_20d = round(schg20 - lin3x_20d, 1)

        if soxx_rv20 is not None and soxx_rv20 >= 48.0:
            drag_regime = "高波剧烈磨损区"
        elif soxx_rv20 is not None and soxx_rv20 >= 32.0:
            drag_regime = "中度波动损耗区"
        else:
            drag_regime = "波动收敛低损耗区"

        soxl_tel = {
            "last": round(slast, 2),
            "high_52w": round(shi52, 2),
            "dd_52w_pct": sdd52,
            "chg_1d_pct": schg1,
            "chg_20d_pct": schg20,
            "rsi14": srsi,
            "soxx_rv20_pct": soxx_rv20,
            "soxx_rv60_pct": soxx_rv60,
            "annual_vol_drag_pct": ann_vol_drag,
            "annual_financing_drag_pct": ann_fin_drag,
            "monthly_total_drag_pct": mon_tot_drag,
            "linear_3x_20d_pct": lin3x_20d,
            "path_drag_20d_pct": path_drag_20d,
            "drag_regime": drag_regime,
        }

    # 3) 近 60 交易日 SPY / AAPL / SOXX / SOXL 归一化 52w 回撤曲线（严格按满 252 日滚窗，杜绝旧高点缺失导致 0% 失真）
    curve_60d: list[dict] = []
    if spy_df is not None and soxx_df is not None:
        dd_cols = {}
        for k, sym in (("spy_dd", "SPY"), ("aapl_dd", "AAPL"), ("soxx_dd", "SOXX"), ("soxl_dd", "SOXL")):
            df_s = frames.get(sym)
            if df_s is not None and len(df_s) >= 252:
                cs = df_s["Close"].dropna()
                if len(cs) >= 252:
                    rhi = cs.rolling(252, min_periods=252).max()
                    dd_cols[k] = ((cs / rhi - 1.0) * 100.0).round(2)
        if "spy_dd" in dd_cols and "soxx_dd" in dd_cols:
            cdf = pd.DataFrame(dd_cols).dropna(subset=["spy_dd", "soxx_dd"]).tail(60)
            for dt_idx, row in cdf.iterrows():
                curve_60d.append({
                    "date": dt_idx.strftime("%Y-%m-%d"),
                    "spy_dd": _clean_f(row.get("spy_dd"), 1),
                    "aapl_dd": _clean_f(row.get("aapl_dd"), 1),
                    "soxx_dd": _clean_f(row.get("soxx_dd"), 1),
                    "soxl_dd": _clean_f(row.get("soxl_dd"), 1),
                })

    # 4) 期权跨品种恐慌温度对比（SPY vs AAPL vs SMH vs SOXL；优先 IBKR OPRA，未开启自动降级 Yahoo）
    opt_items: list[dict] = []
    if fetch_options:
        symbols_meta = [("SPY", "标普大盘"), ("AAPL", "苹果权重"), ("SMH", "半导体基准"), ("SOXL", "3x 半导体")]
        spot_map = {
            "SPY": _clean_f(raw_metrics.get("spy_last")) or (spy_stat["last"] if spy_stat else None),
            "AAPL": aapl_stat["last"] if aapl_stat else None,
            "SMH": _clean_f(frames["SMH"]["Close"].dropna().iloc[-1], 2) if frames.get("SMH") is not None and not frames["SMH"].empty else None,
            "SOXL": soxl_tel.get("last"),
        }
        ibkr_items: dict[str, dict] = {}
        try:
            from src.ibkr_options import fetch_ibkr_cross_symbol_temp

            ibkr_items = fetch_ibkr_cross_symbol_temp(
                symbols_meta=symbols_meta,
                spots=spot_map,
                occ_pcr_fetcher=_fetch_yf_occ_pcr,
            ) or {}
        except Exception as e:
            log.debug("IBKR OPRA 跨品种期权温度回退 Yahoo: %s", e)

        for sym, lbl in symbols_meta:
            ib_it = ibkr_items.get(sym)
            if ib_it and ib_it.get("atm_iv_pct") is not None:
                opt_items.append(ib_it)
            else:
                opt_items.append(_fetch_symbol_opt_temp(sym, lbl, spot_map.get(sym)))

    opt_temp_source = "ibkr_opra" if any(str(x.get("source", "")).startswith("ibkr") for x in opt_items) else "yahoo"

    spy_iv = next((x["atm_iv_pct"] for x in opt_items if x["symbol"] == "SPY"), None)
    aapl_iv = next((x["atm_iv_pct"] for x in opt_items if x["symbol"] == "AAPL"), None)
    aapl_pcr = next((x["oi_pcr"] for x in opt_items if x["symbol"] == "AAPL"), None)
    smh_iv = next((x["atm_iv_pct"] for x in opt_items if x["symbol"] == "SMH"), None)
    smh_spy_iv_ratio = round(smh_iv / spy_iv, 2) if (smh_iv and spy_iv and spy_iv > 0) else None

    if spy_iv is not None and aapl_iv is not None and spy_iv >= 26.0 and aapl_iv >= 32.0 and (aapl_pcr is None or aapl_pcr >= 1.0):
        opt_temp_tag = "大盘与权重同步恐慌对冲"
        opt_temp_note = f"SPY 平值隐波 {spy_iv:.1f}%、AAPL {aapl_iv:.1f}%（PCR {aapl_pcr or 0:.2f}）同步抬升，机构正对大盘核心底仓全面避险。"
    elif smh_iv is not None and spy_iv is not None and (smh_iv >= 40.0 or (smh_spy_iv_ratio or 0) >= 1.8):
        opt_temp_tag = "局部芯片恐慌（大盘/苹果偏稳）"
        opt_temp_note = (
            f"SMH 平值隐波高达 {smh_iv:.1f}%（为 SPY {spy_iv:.1f}% 的 {smh_spy_iv_ratio or 0:.2f} 倍），"
            f"而 AAPL 隐波 {aapl_iv if aapl_iv is not None else 0:.1f}%（PCR {aapl_pcr if aapl_pcr is not None else 0:.2f}），恐慌仍高度集中在半导体端。"
        )
    else:
        opt_temp_tag = "跨品种隐波相对平稳"
        opt_temp_note = "SPY、AAPL 与半导体期权平值隐波整体处于常态区间。"

    return {
        "fortress": {
            "insufficient_data": fortress_insufficient,
            "stage": stage,
            "stage_tag": stage_tag,
            "summary": stage_summary,
            "broken_count": broken_cnt,
            "below_ma200_count": below200_cnt,
            "total_leaders": len(leaders),
            "avg_corr_20d": avg_corr_20d,
            "spy_dd_pct": spy_dd_val,
            "aapl_dd_pct": aapl_dd_val,
            "aapl_last": aapl_stat["last"] if aapl_stat else None,
            "aapl_vs_ma200_pct": aapl_stat["vs_ma200_pct"] if aapl_stat else None,
            "soxx_dd_pct": soxx_dd_val,
            "divergence_gap_pct": div_gap,
            "leaders": leaders,
        },
        "soxl_telemetry": soxl_tel,
        "resonance_curve_60d": curve_60d,
        "options_cross_temp": {
            "status_tag": opt_temp_tag,
            "summary": opt_temp_note,
            "smh_spy_iv_ratio": smh_spy_iv_ratio,
            "source": opt_temp_source,
            "items": opt_items,
        },
    }


# ==============================================================================
# 维度 6：双向人性钟摆（-100 绝望 ↔ +100 亢奋）与「虚拟普通人 vs 华尔街对手盘」行为镜像
# 纯客观行为金融学状态机 + 11 年历史实证统计，绝不输出任何买卖指令或仓位建议
# ==============================================================================
_PENDULUM_HIST_MEM: dict = {"mtime": 0.0, "data": None}

EMOTION_CYCLE_STAGES = [
    ("despair", "绝望投降", -100, -70),
    ("panic", "恐慌踩踏", -70, -50),
    ("whipsaw", "拉锯内耗", -50, -28),
    ("anxiety", "怀疑观望", -28, -12),
    ("balanced", "理性分歧", -12, 12),
    ("fomo_chase", "踏空追涨", 12, 35),
    ("complacency", "高位自满", 35, 55),
    ("euphoria", "盲目自信", 55, 75),
    ("mania", "极致亢奋", 75, 100),
]


def _lin_bipolar(val: float | None, low_x: float, mid_x: float, high_x: float, invert: bool = False) -> float | None:
    """将单指标线性映射到 [-100, +100]（mid_x -> 0；invert=False 时越高压近 +100，invert=True 时越低近 +100）。"""
    if val is None or not math.isfinite(val):
        return None
    v = float(val)
    if v >= mid_x:
        span = max(abs(high_x - mid_x), 1e-6)
        raw = min(100.0, 100.0 * (v - mid_x) / span)
    else:
        span = max(abs(mid_x - low_x), 1e-6)
        raw = max(-100.0, -100.0 * (mid_x - v) / span)
    return round(-raw if invert else raw, 1)


def _compute_pendulum_historical_proof() -> dict:
    """基于 2015–2026 本地真实日线库统计双向人性钟摆代理分在绝望/分歧/亢奋三区间的远期 SPY 与 SOXL 客观表现。"""
    bt_p = DATA_DIR / "backtest_history.csv"
    ref_p = DATA_DIR / "analog_extra_history.csv"
    cur_m = tuple((str(p), p.stat().st_mtime_ns) for p in (bt_p, ref_p) if p.exists())
    if _PENDULUM_HIST_MEM["data"] is not None and _PENDULUM_HIST_MEM["mtime"] == cur_m:
        return _PENDULUM_HIST_MEM["data"]

    if not ref_p.exists():
        return {}
    try:
        rdf = pd.read_csv(ref_p)
        rdf["date"] = rdf["date"].astype(str)
        if bt_p.exists():
            bdf = pd.read_csv(bt_p)[["Date", "vix", "hy_spread", "fear_greed"]].rename(columns={"Date": "date"})
            bdf["date"] = bdf["date"].astype(str)
            df = rdf.merge(bdf, on="date", how="left")
        else:
            df = rdf.copy()
            for col in ("vix", "hy_spread", "fear_greed"):
                df[col] = np.nan

        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
        df = df.replace([np.inf, -np.inf], np.nan)
        # 计算 SPY 相对 200 日线乖离，构造对称双向历史代理分（-100 绝望 ↔ +100 亢奋）
        spy_s = pd.to_numeric(df["spy"], errors="coerce")
        spy_ma200 = spy_s.rolling(200, min_periods=200).mean()
        spy_vs200 = (spy_s / spy_ma200 - 1.0) * 100.0

        vix_s = pd.to_numeric(df["vix"], errors="coerce")
        fg_s = pd.to_numeric(df["fear_greed"], errors="coerce")
        spy_dd = pd.to_numeric(df["spy_dd"], errors="coerce") * 100.0
        soxx_dd = pd.to_numeric(df["soxx_dd"], errors="coerce") * 100.0
        hy_s = pd.to_numeric(df["hy_spread"], errors="coerce")

        # 各代理子项对称映射到 [-100, +100]
        c_vix = ((18.0 - vix_s) / np.where(vix_s >= 18.0, 17.0, 6.0) * 100.0).clip(-100.0, 100.0)
        c_fg = ((fg_s - 50.0) * 2.2).clip(-100.0, 100.0)
        c_trend = ((spy_vs200 - 3.0) / np.where(spy_vs200 >= 3.0, 12.0, 15.0) * 100.0).clip(-100.0, 100.0)
        c_dd = (((spy_dd + 5.0) * 0.6 + (soxx_dd + 10.0) * 0.4) * 5.0).clip(-100.0, 100.0)
        c_hy = ((3.8 - hy_s) / np.where(hy_s >= 3.8, 2.5, 1.0) * 100.0).clip(-100.0, 100.0)

        factors = pd.concat([c_vix, c_fg, c_trend, c_dd, c_hy], axis=1)
        df["factor_count"] = factors.count(axis=1)
        df["pend_proxy"] = factors.mean(axis=1, skipna=False)

        def _bucket_stats(sub: pd.DataFrame, key: str, label: str, rule: str) -> dict:
            def _med_win(col: str):
                s = pd.to_numeric(sub[col], errors="coerce").dropna() * 100.0
                if s.empty:
                    return None, None, 0
                return round(float(s.median()), 1), round(100.0 * float((s > 0).mean()), 0), int(len(s))

            spy60_m, spy60_w, n60 = _med_win("spy_fwd60")
            spy1y_m, spy1y_w, n1y = _med_win("spy_fwd252")
            soxl60_m, _, n_soxl60 = _med_win("soxl_fwd60")
            soxl1y_m, soxl1y_w, n_soxl1y = _med_win("soxl_fwd252")
            mae60_s = pd.to_numeric(sub["soxl_dd60"], errors="coerce").dropna() * 100.0
            soxl_mae_med = round(float(mae60_s.median()), 1) if not mae60_s.empty else None
            return {
                "key": key,
                "label": label,
                "rule": rule,
                "days": int(len(sub)),
                "coverage_counts": {"5": int(len(sub))},
                "n_spy_60d": n60,
                "n_spy_1y": n1y,
                "n_soxl_60d": n_soxl60,
                "n_soxl_1y": n_soxl1y,
                "n_soxl_mae60": int(len(mae60_s)),
                "spy_60d_med": spy60_m,
                "spy_1y_med": spy1y_m,
                "spy_1y_win": spy1y_w,
                "soxl_60d_med": soxl60_m,
                "soxl_1y_med": soxl1y_m,
                "soxl_1y_win": soxl1y_w,
                "soxl_mae60_med": soxl_mae_med,
                "n_1y": n1y,
            }

        valid = df[df["pend_proxy"].notna()]
        buckets = [
            _bucket_stats(valid[valid["pend_proxy"] <= -45.0], "despair", "绝望恐慌区", "钟摆 <= -45"),
            _bucket_stats(valid[(valid["pend_proxy"] > -45.0) & (valid["pend_proxy"] < 45.0)], "neutral", "理性分歧区", "-45 ~ +45"),
            _bucket_stats(valid[valid["pend_proxy"] >= 45.0], "euphoria", "贪婪亢奋区", "钟摆 >= +45"),
        ]
        result = {
            "sample_days": int(len(valid)),
            "source_days": int(len(df)),
            "excluded_partial_days": int(len(df) - len(valid)),
            "available_factor_counts": {str(k): int(v) for k, v in df["factor_count"].value_counts().items()},
            "coverage_policy": "五项代理因子齐全的交易日才参与分组，各持有期使用该标的已满期的样本。",
            "buckets": buckets,
        }
        _PENDULUM_HIST_MEM["mtime"] = cur_m
        _PENDULUM_HIST_MEM["data"] = result
        return result
    except Exception as e:
        log.warning("人性钟摆 11 年历史实证计算失败: %s", e)
        return {}


def compute_human_pendulum_layer(
    positioning: dict,
    options_micro: dict,
    internal_breadth: dict,
    narrative_reflex: dict,
    soxl_resonance: dict,
    raw_metrics: dict,
) -> dict:
    """构建双向人性钟摆（-100 绝望 ↔ +100 亢奋）与「虚拟普通人 vs 华尔街对手盘」状态机。"""
    fort = (soxl_resonance or {}).get("fortress") or {}
    soxl_tel = (soxl_resonance or {}).get("soxl_telemetry") or {}
    opt_temp = (soxl_resonance or {}).get("options_cross_temp") or {}

    vix = _clean_f(raw_metrics.get("vix"))
    fg = _clean_f(raw_metrics.get("fear_greed"))
    hy = _clean_f(raw_metrics.get("hy_spread"))
    spy_dd = _clean_f(fort.get("spy_dd_pct"))
    if spy_dd is None and raw_metrics.get("spy_dd_pct") is not None:
        spy_dd = round(float(raw_metrics["spy_dd_pct"]) * 100.0, 2)
    soxx_dd = _clean_f(fort.get("soxx_dd_pct"))
    if soxx_dd is None and raw_metrics.get("soxx_dd_pct") is not None:
        soxx_dd = round(float(raw_metrics["soxx_dd_pct"]) * 100.0, 2)
    aapl_dd = _clean_f(fort.get("aapl_dd_pct"))
    soxl_dd = _clean_f(soxl_tel.get("dd_52w_pct"))
    soxx_rv20 = _clean_f(soxl_tel.get("soxx_rv20_pct"))

    if internal_breadth.get("insufficient_data") and fort.get("insufficient_data") and vix is None:
        return {
            "insufficient_data": True,
            "pendulum_score": None,
            "zone_tag": "人性数据不足",
            "summary": "底层行情样本不足，暂停人性钟摆与散户行为推演。",
            "dimensions": [],
            "persona": {},
            "wall_street": {},
            "historical_proof": {},
        }

    # --- 1) 4 项正交人性行为维度（各自映射至 -100 绝望 ↔ +100 亢奋） ---
    # D1: 赌性杠杆偏向（3x 杠杆 ETF 空头成交占比 + 半导体/大盘劈叉）
    semi_lev = (positioning or {}).get("semi_lev_etf") or {}
    ndx_lev = (positioning or {}).get("ndx_lev_etf") or {}
    bear_shares = [x["bear_share_pct"] for x in (semi_lev, ndx_lev) if x.get("bear_share_pct") is not None]
    avg_bear_share = sum(bear_shares) / len(bear_shares) if bear_shares else None
    d1_parts = [p for p in (
        _lin_bipolar(avg_bear_share, 8.0, 20.0, 38.0, invert=True),
        _lin_bipolar(fort.get("divergence_gap_pct"), -35.0, 0.0, 20.0, invert=False),
    ) if p is not None]
    d1_val = round(sum(d1_parts) / len(d1_parts), 1) if d1_parts else None

    # D2: 期权暴富幻想 vs 末日保命（5 日个股 PCR + VIX + 9d/30d 期限比）
    pcr = _clean_f((options_micro or {}).get("equity_pcr_5d"))
    r9 = _clean_f(((options_micro or {}).get("curve") or {}).get("vix9d_vix_ratio"))
    d2_parts = [p for p in (
        _lin_bipolar(pcr, 0.48, 0.68, 0.95, invert=True),
        _lin_bipolar(vix, 12.0, 18.0, 35.0, invert=True),
        _lin_bipolar(r9, 0.85, 0.96, 1.15, invert=True),
    ) if p is not None]
    d2_val = round(sum(d2_parts) / len(d2_parts), 1) if d2_parts else None

    # D3: FOMO 追涨 vs 均线绝望（CNN F&G + 50 强站上 50 日线 + 大盘/芯片回撤）
    ma50_pct = _clean_f((internal_breadth or {}).get("pct_above_ma50"))
    d3_parts = [p for p in (
        _lin_bipolar(fg, 10.0, 50.0, 88.0, invert=False),
        _lin_bipolar(ma50_pct, 15.0, 52.0, 88.0, invert=False),
        _lin_bipolar(spy_dd, -22.0, -4.0, 0.0, invert=False),
    ) if p is not None]
    d3_val = round(sum(d3_parts) / len(d3_parts), 1) if d3_parts else None

    # D4: 车上挤满人 vs 杠杆清空（Vol-Control + CTA + CFTC 标普净仓 + HY OAS）
    vc_lev = _clean_f((positioning or {}).get("vol_ctrl_leverage"))
    cta_sc = _clean_f((positioning or {}).get("cta_score_pct"))
    cot_sp_oi = _clean_f(((positioning or {}).get("cot_sp500") or {}).get("lev_fund_net_pct_oi"))
    d4_parts = [p for p in (
        _lin_bipolar(vc_lev, 0.35, 0.85, 1.35, invert=False),
        cta_sc,
        _lin_bipolar(cot_sp_oi, -12.0, 0.0, 12.0, invert=False),
        _lin_bipolar(hy, 2.7, 3.8, 6.2, invert=True),
    ) if p is not None]
    d4_val = round(sum(d4_parts) / len(d4_parts), 1) if d4_parts else None

    dims = [
        {"key": "leverage", "label": "赌性杠杆偏向", "score": d1_val, "note": f"3x空头占比 {avg_bear_share:.1f}%" if avg_bear_share is not None else "--"},
        {"key": "options", "label": "期权暴富 / 保命", "score": d2_val, "note": f"PCR {pcr:.3f} · VIX {vix:.1f}" if (pcr and vix) else "--"},
        {"key": "fomo", "label": "FOMO / 均线痛感", "score": d3_val, "note": f"恐贪 {fg:.0f} · 站上MA50 {ma50_pct:.0f}%" if (fg is not None and ma50_pct is not None) else "--"},
        {"key": "crowd", "label": "机构拥挤 / 清仓", "score": d4_val, "note": f"VolCtrl {vc_lev:.2f}x · CTA {cta_sc:+.0f}%" if (vc_lev and cta_sc is not None) else "--"},
    ]
    valid_scores = [d["score"] for d in dims if d["score"] is not None]
    pendulum_score = round(sum(valid_scores) / len(valid_scores), 1) if valid_scores else 0.0

    # 独立拆出「芯片端钟摆」vs「大盘/苹果端钟摆」，让结构撕裂一眼可见
    chip_parts = [p for p in (
        _lin_bipolar(soxx_dd, -42.0, -10.0, 0.0, invert=False),
        _lin_bipolar(soxl_dd, -85.0, -25.0, 0.0, invert=False),
        _lin_bipolar(semi_lev.get("bear_share_pct"), 10.0, 22.0, 36.0, invert=True),
    ) if p is not None]
    chip_pendulum = round(sum(chip_parts) / len(chip_parts), 1) if chip_parts else None

    broad_parts = [p for p in (
        _lin_bipolar(spy_dd, -22.0, -5.0, 0.0, invert=False),
        _lin_bipolar(aapl_dd, -25.0, -5.0, 0.0, invert=False),
        _lin_bipolar(fort.get("aapl_vs_ma200_pct"), -15.0, 3.0, 18.0, invert=False),
    ) if p is not None]
    broad_pendulum = round(sum(broad_parts) / len(broad_parts), 1) if broad_parts else None

    # --- 2) 反身性拐点侦测（「绝望生希望」vs「亢奋见衰败」vs「结构撕裂」） ---
    gap_rev = int((narrative_reflex or {}).get("gap_reversals_5d") or 0)
    vol_cr = int((narrative_reflex or {}).get("vol_crush_days_5d") or 0)
    caps = (internal_breadth or {}).get("capitulation_days_10d") or []
    thrusts = (internal_breadth or {}).get("thrust_days_10d") or []
    has_cap_then_thrust = bool(caps and thrusts and thrusts[-1]["date"] > caps[-1]["date"])
    fort_stage = fort.get("stage")
    broken_cnt = int(fort.get("broken_count") or 0)

    if pendulum_score <= -45.0 and fort_stage == 3 and (gap_rev >= 3 or vol_cr >= 1 or has_cap_then_thrust):
        inflection_tag = "绝望中孕育希望（共振见底信号）"
        inflection_tone = "calm"
    elif fort_stage == 1 and chip_pendulum is not None and broad_pendulum is not None and (broad_pendulum - chip_pendulum) >= 45.0:
        inflection_tag = "结构撕裂：芯片端绝望 vs 苹果大盘自满"
        inflection_tone = "warning"
    elif pendulum_score >= 45.0 and ((ma50_pct is not None and ma50_pct < 55.0) or broken_cnt >= 2 or (r9 or 0) >= 1.03):
        inflection_tag = "亢奋中现衰败迹象（顶部派发警惕）"
        inflection_tone = "panic"
    elif pendulum_score <= -55.0:
        inflection_tag = "全面绝望发酵中（等待企稳拐点）"
        inflection_tone = "panic"
    elif pendulum_score >= 55.0:
        inflection_tag = "贪婪亢奋加速中（边际买盘趋近枯竭）"
        inflection_tone = "panic"
    else:
        inflection_tag = "多空博弈与分歧期"
        inflection_tone = "neutral"

    # --- 3) 虚拟普通人 4 项心理压力（0–100） ---
    # 账面痛感（前景理论 2.25x 非对称痛感）
    dd_blend = abs(min(0.0, spy_dd or 0.0)) * 1.8 + abs(min(0.0, soxx_dd or 0.0)) * 1.6
    pain_score = round(min(100.0, max(0.0, dd_blend + (100.0 - (fg if fg is not None else 50.0)) * 0.25)), 0)

    # 患得患失 / 精神内耗（高波拉锯 + 投降/反攻交替 + 跳空反包震荡）
    whipsaw_raw = (
        min(55.0, max(0.0, ((soxx_rv20 or 25.0) - 22.0) * 0.85))
        + (20.0 if has_cap_then_thrust else (10.0 if caps else 0.0))
        + min(25.0, gap_rev * 4.5)
    )
    whipsaw_score = round(min(100.0, max(0.0, whipsaw_raw)), 0)

    # 踏空焦虑（FOMO）：覆盖两类真实踏空——① 牛市/权重不跌踏空（高贪婪/低 PCR/苹果等巨头新高）；② 暴力反弹怕错过底部踏空（90% 反攻日 + 高频低开反包）
    bull_fomo = (
        max(0.0, ((fg if fg is not None else 50.0) - 45.0) * 1.4)
        + max(0.0, (0.72 - (pcr or 0.72)) * 160.0)
        + max(0.0, (22.0 - (avg_bear_share or 22.0)) * 2.2)
    )
    aapl_above = max(0.0, float(fort.get("aapl_vs_ma200_pct") or 0.0))
    intact_ratio = max(0.0, (float(fort.get("total_leaders") or 6) - broken_cnt) / max(float(fort.get("total_leaders") or 6), 1.0))
    bounce_and_weight_fomo = (
        (22.0 if thrusts else 0.0)
        + min(18.0, gap_rev * 3.5)
        + min(20.0, aapl_above * 0.9 * intact_ratio)
    )
    fomo_score = round(min(100.0, max(0.0, bull_fomo + bounce_and_weight_fomo)), 0)

    # 叙事催眠度
    fear_dens = float((narrative_reflex or {}).get("fear_density_pct") or 0.0)
    hhi = float((narrative_reflex or {}).get("concentration_pct") or 0.0)
    narrative_grip = round(min(100.0, max(0.0, fear_dens * 1.4 + hhi * 0.9 + (15.0 if (vix or 15) >= 25 else 0.0))), 0)

    # 定位虚拟普通人当前心理周期格
    if whipsaw_score >= 75 and fort_stage == 1:
        cycle_key = "whipsaw"
    elif pendulum_score <= -65:
        cycle_key = "despair"
    elif pendulum_score <= -45:
        cycle_key = "panic"
    elif pendulum_score <= -25:
        cycle_key = "whipsaw" if whipsaw_score >= 55 else "anxiety"
    elif pendulum_score < 12:
        cycle_key = "balanced"
    elif pendulum_score < 35:
        cycle_key = "fomo_chase"
    elif pendulum_score < 55:
        cycle_key = "complacency"
    elif pendulum_score < 75:
        cycle_key = "euphoria"
    else:
        cycle_key = "mania"

    cycle_label = next((lbl for k, lbl, _, _ in EMOTION_CYCLE_STAGES if k == cycle_key), "理性分歧")

    # 生成数据驱动的「普通人真实反应推演」与「常见行为陷阱」（精简直白，一目了然）
    iv_items = {item.get("symbol"): item for item in (opt_temp.get("items") or [])}
    smh_iv = _clean_f(iv_items.get("SMH", {}).get("atm_iv_pct"))
    spy_iv = _clean_f(iv_items.get("SPY", {}).get("atm_iv_pct"))
    gex_m = _clean_f(((options_micro or {}).get("gex") or {}).get("net_gex_million"))
    mon_drag = soxl_tel.get("monthly_total_drag_pct")

    if cycle_key == "whipsaw" and fort_stage == 1:
        monologue = (
            f"「芯片跌了 {abs(soxx_dd or 0):.0f}% 天天急拉急砸，既怕再补跌又怕反弹踏空；苹果几乎没跌（{aapl_dd or 0:.1f}%），心里极度撕扯。」"
        )
        traps = [
            "割芯片低位、追高位苹果/大盘",
            "怕踏空底部，在高波拉锯中频繁追涨杀跌",
        ]
        broad_holder_view = f"大盘/苹果端：SPY {spy_dd or 0:.1f}%、AAPL {aapl_dd or 0:.1f}%，仍处舒适区。"
    elif cycle_key == "fomo_chase":
        monologue = (
            f"「指数一路涨不给深调（恐贪 {fg or 0:.0f}），空仓看别人赚钱比亏钱还难受，怕彻底踏空想赶紧追上去。」"
        )
        traps = [
            "踏空焦虑驱动，在连续拉升后盲目追高",
            "放弃等待共振纪律，情绪化切换高杠杆",
        ]
        broad_holder_view = "大盘/苹果端：赚钱效应扩散，场外资金踏空情绪升温。"
    elif cycle_key in ("despair", "panic"):
        monologue = (
            f"「连苹果（{aapl_dd or 0:.1f}%）和标普（{spy_dd or 0:.1f}%）都撑不住了，只想赶紧清仓离场。」"
        )
        traps = [
            "在 90% 投降日情绪化清仓交出筹码",
            "在极度绝望区高溢价反手追空",
        ]
        broad_holder_view = "大盘/苹果端：避风港防线击穿，恐慌赎回蔓延。"
    elif cycle_key in ("euphoria", "mania", "complacency"):
        monologue = (
            f"「每次小跌都立刻拉起（恐贪 {fg or 0:.0f}、VIX {vix or 0:.1f}），再不上车加杠杆就彻底踏空了。」"
        )
        traps = [
            "满杠杆高位追买 3x 多头与短期 Call",
            "低波自满，忽视广度背离与滞涨",
        ]
        broad_holder_view = "大盘/苹果端：普遍盈利自满，默认回调即新高。"
    else:
        monologue = (
            f"「涨怕踏空、跌怕深调（SPY {spy_dd or 0:.1f}%、VIX {vix or 0:.1f}），多空方向胶着。」"
        )
        traps = [
            "中性区间受单日涨跌干扰频繁交易",
            "锚定历史前高，忽视波动损耗环境",
        ]
        broad_holder_view = "大盘/苹果端：情绪观望，未见极端恐慌或亢奋。"

    # --- 4) 华尔街 / 机构对手盘冷血视角 ---
    if fort_stage == 1 and (soxx_rv20 or 0) >= 45.0:
        ws_mech = "芯片实现波动率偏高"
    elif fort_stage == 3 and pendulum_score <= -50.0:
        ws_mech = "强制去杠杆流动性真空（筹码单向转移）"
    elif pendulum_score >= 55.0:
        ws_mech = "追涨情绪升温，关注高位派发风险"
    else:
        ws_mech = "双向波动观察"
    if gex_m is not None:
        regime = "负 Gamma" if gex_m < -50 else "正 Gamma" if gex_m > 50 else "Gamma 接近中性"
        ws_mech += f" · {regime}（估算）"

    ws_obs = []
    if smh_iv is not None and spy_iv is not None:
        diff = smh_iv - spy_iv
        comparison = f"高 {diff:.1f}" if diff > 0 else f"低 {-diff:.1f}" if diff < 0 else "相差 0.0"
        ws_obs.append(f"平值期权：SMH 隐波 {smh_iv:.1f}%、SPY {spy_iv:.1f}%，前者{comparison} 个百分点（各自采样到期日）。")
    if gex_m is not None or mon_drag is not None:
        g_txt = f"SPY GEX {gex_m:+.0f}M" if gex_m is not None else ""
        d_txt = f"SOXL 月耗 {mon_drag:+.1f}%" if mon_drag is not None else ""
        ws_obs.append(" · ".join(x for x in (g_txt, d_txt) if x))
    ws_obs.append(
        f"大盘筹码：6 压舱石 {broken_cnt}/{fort.get('total_leaders') or 6} 破位 · VolCtrl {vc_lev or 0:.2f}x"
        + ("（核心底仓已踩踏）" if fort_stage == 3 else "（核心底仓未踩踏）")
    )

    zone_tag = (
        "极致绝望区" if pendulum_score <= -60
        else "悲观内耗区" if pendulum_score <= -25
        else "理性分歧区" if pendulum_score < 25
        else "乐观追涨区" if pendulum_score < 60
        else "极致亢奋区"
    )

    return {
        "insufficient_data": False,
        "pendulum_score": pendulum_score,
        "chip_pendulum": chip_pendulum,
        "broad_pendulum": broad_pendulum,
        "zone_tag": zone_tag,
        "inflection_tag": inflection_tag,
        "inflection_tone": inflection_tone,
        "summary": f"双向人性钟摆当前读数 {pendulum_score:+.1f}（{zone_tag}），{inflection_tag}。",
        "dimensions": dims,
        "persona": {
            "cycle_key": cycle_key,
            "cycle_label": cycle_label,
            "stages": [{"key": k, "label": lbl, "active": k == cycle_key} for k, lbl, _, _ in EMOTION_CYCLE_STAGES],
            "pressures": [
                {"key": "pain", "label": "账面痛感", "score": pain_score, "tone": "panic" if pain_score >= 65 else "warn" if pain_score >= 35 else "calm"},
                {"key": "whipsaw", "label": "患得患失内耗", "score": whipsaw_score, "tone": "panic" if whipsaw_score >= 65 else "warn" if whipsaw_score >= 35 else "calm"},
                {"key": "fomo", "label": "踏空焦虑", "score": fomo_score, "tone": "panic" if fomo_score >= 65 else "warn" if fomo_score >= 35 else "calm"},
                {"key": "narrative", "label": "叙事催眠度", "score": narrative_grip, "tone": "warn" if narrative_grip >= 50 else "calm"},
            ],
            "monologue": monologue,
            "traps": traps,
            "broad_holder_view": broad_holder_view,
        },
        "wall_street": {
            "mechanism_tag": ws_mech,
            "observations": ws_obs,
        },
        "historical_proof": _compute_pendulum_historical_proof(),
    }


# ==============================================================================
# 统一缓存与入口（支持非阻塞 stale-while-revalidate，保障本地与线上代理毫秒响应）
# ==============================================================================
_DEEP_LOCK = threading.Lock()
_DEEP_REFRESHING = False
_DEEP_RETRY_SEC = 120
_DEEP_LAST_FAILURE: tuple[Path, float, dict] | None = None


def _read_cache_entry() -> tuple[float, dict | None]:
    if not DEEP_CACHE_FILE.exists():
        return 0.0, None
    try:
        def reject_nonfinite(token):
            raise ValueError(f"non-finite cache value {token}")

        cached = json.loads(DEEP_CACHE_FILE.read_text(encoding="utf-8"), parse_constant=reject_nonfinite)
        ts = float(cached.get("ts") or 0.0)
        payload = cached.get("payload")
        if isinstance(payload, dict) and payload and math.isfinite(ts):
            hp = payload.get("human_pendulum")
            if payload.get("pendulum_version") != 2 or not isinstance(hp, dict) or not hp:
                payload["human_pendulum"] = {**(hp if isinstance(hp, dict) else {}),
                                             "historical_proof": _compute_pendulum_historical_proof(),
                                             "wall_street": {}}
                ts = 0  # 旧版对手盘解释等待重新计算，历史代理可离线重算。
            return ts, payload
    except Exception:
        pass
    return 0.0, None


def _compute_and_save_deep(raw_metrics: dict) -> dict:
    now_ts = time.time()
    extra_syms = ["SPY", "QQQ", "SOXX", "SMH", "SOXL", "SOXS", "TQQQ", "SQQQ", "^VIX", "^VIX9D", "^VIX3M", "^VIX6M", "^SKEW"]
    all_syms = list(dict.fromkeys(extra_syms + CORE_50_UNIVERSE))
    frames = _batch_download_1y(all_syms)
    cnn_subs = _fetch_cnn_subindicators()
    cot_data = _fetch_cftc_cot()

    positioning = compute_positioning_layer(frames=frames, cot_data=cot_data)
    options_micro = compute_options_micro_layer(frames=frames, cnn_subs=cnn_subs, raw_metrics=raw_metrics)
    internal_breadth = compute_internal_breadth_layer(core_frames=frames, cnn_subs=cnn_subs)
    narrative_reflex = compute_narrative_reflex_layer(frames=frames)
    soxl_resonance = compute_soxl_resonance_layer(frames=frames, raw_metrics=raw_metrics, fetch_options=True)
    human_pendulum = compute_human_pendulum_layer(
        positioning=positioning,
        options_micro=options_micro,
        internal_breadth=internal_breadth,
        narrative_reflex=narrative_reflex,
        soxl_resonance=soxl_resonance,
        raw_metrics=raw_metrics,
    )

    updated_str = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "updated_at": updated_str,
        "pendulum_version": 2,
        "cached": False,
        "stale": False,
        "updating": False,
        "positioning": positioning,
        "options_micro": options_micro,
        "internal_breadth": internal_breadth,
        "narrative_reflex": narrative_reflex,
        "soxl_resonance": soxl_resonance,
        "human_pendulum": human_pendulum,
    }

    # 覆盖率校验：行情断流或有效样本不足时绝不覆写上次有效缓存，直接回退展示上次有效读数及时间
    coverage_ok = (
        len(frames) >= 20
        and "SPY" in frames
        and not internal_breadth.get("insufficient_data")
        and not soxl_resonance.get("fortress", {}).get("insufficient_data")
    )
    if not coverage_ok:
        log.warning("深层情绪行情覆盖率不足（有效标的 %d），拒绝覆写缓存", len(frames))
        _, old_payload = _read_cache_entry()
        if old_payload is not None:
            return {**old_payload, "cached": True, "stale": True, "updating": False}
        return {**payload, "stale": True}

    try:
        DEEP_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DEEP_CACHE_FILE.with_name(f".deep_sentiment_cache.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"ts": now_ts, "payload": payload}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(DEEP_CACHE_FILE)
    except Exception as e:
        log.warning("写入深层情绪缓存失败: %s", e)
        return {**payload, "persistence_failed": True}
    return payload


def _retry_view(cached: dict | None) -> dict | None:
    # Caller holds _DEEP_LOCK. Use the disk observation date even after a failed refresh.
    failure = _DEEP_LAST_FAILURE
    if failure is None or failure[0] != DEEP_CACHE_FILE:
        return None
    _, failed_at, partial = failure
    remaining = math.ceil(failed_at + _DEEP_RETRY_SEC - time.time())
    if remaining <= 0:
        return None
    if partial.get("persistence_failed"):
        return {**partial, "cached": True, "cache_source": "memory", "updating": False,
                "retry_after_seconds": remaining}
    return {**(cached or partial), "cached": cached is not None, "stale": True, "updating": False,
            "refresh_failed_at": failed_at, "retry_after_seconds": remaining}


def _start_background_refresh(raw_metrics: dict) -> None:
    global _DEEP_REFRESHING
    with _DEEP_LOCK:
        if _DEEP_REFRESHING or _retry_view(None) is not None:
            return
        _DEEP_REFRESHING = True

    metrics_copy = dict(raw_metrics or {})

    def _worker() -> None:
        global _DEEP_REFRESHING, _DEEP_LAST_FAILURE
        result = {}
        try:
            result = _compute_and_save_deep(metrics_copy)
        except Exception as e:
            log.warning("深层情绪后台刷新失败: %s", e)
        finally:
            with _DEEP_LOCK:
                if not result or result.get("stale") or result.get("persistence_failed"):
                    _DEEP_LAST_FAILURE = (DEEP_CACHE_FILE, time.time(), result)
                else:
                    _DEEP_LAST_FAILURE = None
                _DEEP_REFRESHING = False

    threading.Thread(target=_worker, name="deep-sentiment-refresh", daemon=True).start()


def get_deep_sentiment(
    raw_metrics: dict,
    force_refresh: bool = False,
    non_blocking: bool = False,
) -> dict:
    """获取四大深层情绪层快照（20 分钟原子本地缓存；non_blocking=True 时毫秒返回并后台更新）。"""
    now_ts = time.time()
    cache_ts, cached_payload = _read_cache_entry()
    is_fresh = cached_payload is not None and 0 <= now_ts - cache_ts < DEEP_CACHE_TTL_SEC

    if not force_refresh and is_fresh and cached_payload is not None:
        return {**cached_payload, "cached": True, "updating": False}

    if non_blocking:
        _start_background_refresh(raw_metrics)
        with _DEEP_LOCK:
            retry_view = _retry_view(cached_payload)
        if retry_view is not None:
            return retry_view
        if cached_payload is not None:
            return {**cached_payload, "cached": True, "stale": not is_fresh, "updating": True}
        return {"updating": True}

    try:
        return _compute_and_save_deep(raw_metrics)
    except Exception as e:
        log.exception("深层情绪层实时计算失败，尝试回退旧缓存: %s", e)
        if cached_payload is not None:
            return {**cached_payload, "cached": True, "stale": True, "updating": False}
        return {}
