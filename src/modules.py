"""US Panic Monitor 五大扩展监测模组引擎（纯客观市场微观结构与宏观压力监测，绝不输出任何仓位/金额/买卖建议）。

包含 5 个核心模组：
  1. analog_matcher     历史最相似截面匹配器（2015–2026 标准化加权距离匹配 Top 5 + 20d/60d/1y 远期表现）
  2. phase_clock        「左侧急杀 vs 右侧企稳」四象限阶段时钟（峰值追踪 + VIX 回撤 + 期限解倒挂 + 下影线承接）
  3. sector_breadth     板块分化与市场广度雷达（SPY/QQQ/SOXX/IGV/IWM 52w 回撤/RSI14/MA200 + RSP/SPY 等权广度）
  4. cross_asset_stress 跨资产流动性病灶诊断（MOVE 美债波、10Y 收益率、USD/JPY 套息、DXY 美元、股债金同跌检测）
  5. catalyst_radar     高危宏观事件与期权交割倒计时（FOMC、CPI、非农 NFP、月度期权交割、四巫日、法定休市）
"""
from __future__ import annotations

import calendar
import json
import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

from src.us_daily import INDEX, latest_closed_session, preferred_daily
from src.us_fallback import FallbackResult, fetch_us_fallback

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
MODULES_CACHE_FILE = DATA_DIR / ".modules_cache.json"
ANALOG_REF_FILE = DATA_DIR / "analog_extra_history.csv"
ET_TZ = ZoneInfo("America/New_York")

MODULES_CACHE_TTL_SEC = 900  # 15 分钟本地缓存，保证首屏毫秒级加载

_ANALOG_DF_MEM: dict = {"mtime": 0.0, "df": None}

SECTOR_SPECS = [
    ("SPY", "标普 500", "美股大盘核心基准"),
    ("QQQ", "纳指 100", "大型科技权重核心"),
    ("SOXX", "费城半导体", "AI 算力与半导体高弹性"),
    ("IGV", "北美软件", "企业软件与应用云"),
    ("IWM", "罗素 2000", "本土中小盘内生景气"),
]

MACRO_TICKERS = ["^MOVE", "^TNX", "JPY=X", "DX-Y.NYB", "UUP", "GLD", "TLT"]
CLOCK_TICKERS = ["^VIX", "^VIX3M"]


def _clean_num(val, ndigits: int | None = None):
    if val is None:
        return None
    try:
        f = float(val)
    except Exception:
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, ndigits) if ndigits is not None else f


def _patch_series_with_intraday(frames: dict[str, pd.DataFrame], symbols: list[str]) -> None:
    """当 Yahoo 隔夜清算窗口导致末行 Close=NaN 时，一次性用 5d/1h 收盘补齐当日真实收盘与高低点。"""
    need_syms = []
    for sym in symbols:
        df = frames.get(sym)
        if df is None or df.empty:
            continue
        last_row = df.iloc[-1]
        if pd.isna(last_row.get("Close")):
            need_syms.append(sym)
    if not need_syms:
        return

    try:
        intra = yf.download(
            need_syms,
            period="5d",
            interval="1h",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
        if intra is None or intra.empty:
            return
        for sym in need_syms:
            sub = intra[sym] if (isinstance(intra.columns, pd.MultiIndex) and sym in intra.columns.get_level_values(0)) else (intra if len(need_syms) == 1 else None)
            if sub is None or sub.empty or "Close" not in sub.columns:
                continue
            valid = sub.dropna(subset=["Close"])
            if valid.empty:
                continue
            last_dt_str = valid.index[-1].strftime("%Y-%m-%d")
            day_bars = valid[valid.index.strftime("%Y-%m-%d") == last_dt_str]
            if day_bars.empty:
                continue
            df = frames[sym].copy()
            df.index = pd.to_datetime(df.index).tz_localize(None)
            ts = pd.Timestamp(last_dt_str)
            row_vals = {
                "Open": float(day_bars["Open"].dropna().iloc[0]) if "Open" in day_bars and not day_bars["Open"].dropna().empty else float(day_bars["Close"].iloc[0]),
                "High": float(day_bars["High"].dropna().max()) if "High" in day_bars and not day_bars["High"].dropna().empty else float(day_bars["Close"].max()),
                "Low": float(day_bars["Low"].dropna().min()) if "Low" in day_bars and not day_bars["Low"].dropna().empty else float(day_bars["Close"].min()),
                "Close": float(day_bars["Close"].iloc[-1]),
            }
            if ts in df.index:
                for col, v in row_vals.items():
                    if col in df.columns and pd.isna(df.loc[ts, col]):
                        df.loc[ts, col] = v
            else:
                new_row = pd.DataFrame([row_vals], index=[ts])
                df = pd.concat([df, new_row]).sort_index()
            frames[sym] = df
    except Exception as e:
        log.warning("1h 补齐日线末行空值失败: %s", e)


def _fetch_extended_frames() -> tuple[dict[str, pd.DataFrame], dict[str, FallbackResult]]:
    """合并拉取全部板块、广度、跨资产与波动率标的近 2 年复权日线，并返回备用源元信息字典 `fb_meta`（用于识别异尺度代理）。"""
    all_syms = [s[0] for s in SECTOR_SPECS] + ["RSP"] + MACRO_TICKERS + CLOCK_TICKERS
    unique_syms = list(dict.fromkeys(all_syms))
    out: dict[str, pd.DataFrame] = {}
    fb_meta: dict[str, FallbackResult] = {}

    out.update(preferred_daily(unique_syms, "2y", adjusted=True))
    for sym, frame in out.items():
        fb_meta[sym] = FallbackResult(frame, "gangtise_daily", "Gangtise 日线", True)
    out.update(preferred_daily(INDEX, "5d", adjusted=False))
    for sym in INDEX:
        if sym in out:
            fb_meta[sym] = FallbackResult(out[sym], "gangtise_daily", "Gangtise 日线", True)
    missing = [s for s in [*unique_syms, *INDEX] if s not in out]
    raw = None
    try:
        raw = yf.download(
            missing,
            period="2y",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
    except Exception as e:
        log.warning("扩展模组 Yahoo 批量拉取失败 (%s)，将启用多源容灾接管...", e)
    if raw is not None and not raw.empty and isinstance(raw.columns, pd.MultiIndex):
        lvl0 = set(raw.columns.get_level_values(0))
        for sym in missing:
            if sym in lvl0:
                sub = raw[sym].dropna(how="all").copy()
                if not sub.empty:
                    sub.index = pd.to_datetime(sub.index).tz_localize(None)
                    out[sym] = sub

    etf_like = [s[0] for s in SECTOR_SPECS] + ["RSP", "GLD", "TLT", "UUP"]
    vix_df = out.get("^VIX")
    if vix_df is not None and not vix_df["Close"].dropna().empty:
        latest_us_dt = pd.Timestamp(vix_df["Close"].dropna().index[-1]).normalize()
        for sym in etf_like:
            if sym in fb_meta:
                continue
            df = out.get(sym)
            if df is None or df.empty:
                continue
            valid_c = df["Close"].dropna()
            if valid_c.empty or pd.Timestamp(valid_c.index[-1]).normalize() < latest_us_dt:
                if latest_us_dt not in df.index:
                    df = df.copy()
                    df.loc[latest_us_dt, ["Open", "High", "Low", "Close"]] = np.nan
                    out[sym] = df.sort_index()

    _patch_series_with_intraday(out, [s for s in etf_like if s not in fb_meta])

    for sym in list(out.keys()):
        cleaned = out[sym].dropna(subset=["Close"])
        if not cleaned.empty:
            out[sym] = cleaned
        else:
            out.pop(sym, None)

    for sym in unique_syms:
        if sym not in out or len(out[sym]) < 5:
            fb = fetch_us_fallback(sym, period="2y")
            if fb is not None and not fb.df.empty:
                log.info("扩展模组备用源 [%s] 已自动补齐 %s (%d 行, same_scale=%s)", fb.source, sym, len(fb.df), fb.same_scale)
                out[sym] = fb.df
                fb_meta[sym] = fb
    return out, fb_meta


# ==============================================================================
# 模组 1：历史最相似截面匹配器（Historical Analog Matcher）
# ==============================================================================
HISTORICAL_REGIME_NOTES = [
    ("2015-08-18", "2015-09-30", "2015 人民币汇改与全球闪崩"),
    ("2016-01-04", "2016-02-25", "2016 原油暴跌与衰退恐慌底"),
    ("2018-02-02", "2018-04-10", "2018 Volmageddon 波动率挤仓"),
    ("2018-10-10", "2019-01-10", "2018 美联储缩表与贸易摩擦底"),
    ("2020-02-24", "2020-05-15", "2020 新冠疫情全球流动性冲击"),
    ("2020-09-03", "2020-11-06", "2020 大选前科技高估值回调"),
    ("2022-01-15", "2022-03-20", "2022 加息预期升温与俄乌初期"),
    ("2022-04-20", "2022-07-15", "2022 激进加息杀估值熊市一浪"),
    ("2022-09-13", "2022-11-10", "2022 通胀见顶与半导体周期大底"),
    ("2023-03-08", "2023-03-31", "2023 硅谷银行区域性银行业风波"),
    ("2024-07-24", "2024-08-15", "2024 日元套息平仓与半导体急挫"),
    ("2025-03-25", "2025-05-05", "2025 对等关税冲击急跌底"),
]


def _lookup_era_label(dt_str: str) -> str:
    for s, e, label in HISTORICAL_REGIME_NOTES:
        if s <= dt_str <= e:
            return label
    yr = dt_str[:4]
    mo = int(dt_str[5:7])
    q = (mo - 1) // 3 + 1
    return f"{yr} Q{q} 历史波动截面"


def _load_analog_universe() -> pd.DataFrame:
    bt_p = DATA_DIR / "backtest_history.csv"
    sc_p = DATA_DIR / "scores.csv"
    ref_p = ANALOG_REF_FILE

    mtimes = [p.stat().st_mtime for p in (bt_p, sc_p, ref_p) if p.exists()]
    cur_m = max(mtimes) if mtimes else 0.0
    if _ANALOG_DF_MEM["df"] is not None and _ANALOG_DF_MEM["mtime"] == cur_m:
        return _ANALOG_DF_MEM["df"]

    rows: dict[str, dict] = {}
    if bt_p.exists():
        bdf = pd.read_csv(bt_p)
        for r in bdf.to_dict(orient="records"):
            d = str(r["Date"])
            rows[d] = {
                "date": d,
                "vix": _clean_num(r.get("vix")),
                "vvix": _clean_num(r.get("vvix")),
                "spy_dd": _clean_num(r.get("drawdown_pct")),
                "hy_spread": _clean_num(r.get("hy_spread")),
                "fear_greed": _clean_num(r.get("fear_greed")),
                "vix_term": None,
                "soxx_dd": None,
            }

    if sc_p.exists():
        sdf = pd.read_csv(sc_p)
        for r in sdf.to_dict(orient="records"):
            d = str(r["date"])
            base = rows.get(d, {"date": d})
            rows[d] = {
                "date": d,
                "vix": _clean_num(r.get("vix")) or base.get("vix"),
                "vvix": _clean_num(r.get("vvix")) or base.get("vvix"),
                "spy_dd": _clean_num(r.get("drawdown_pct")) if pd.notna(r.get("drawdown_pct")) else base.get("spy_dd"),
                "hy_spread": _clean_num(r.get("hy_spread")) or base.get("hy_spread"),
                "fear_greed": _clean_num(r.get("fear_greed")) or base.get("fear_greed"),
                "vix_term": _clean_num(r.get("vix_term_ratio")),
                "soxx_dd": _clean_num(r.get("tech_drawdown_pct")),
            }

    if not rows:
        return pd.DataFrame()
    univ = pd.DataFrame(list(rows.values())).sort_values("date").reset_index(drop=True)
    if ref_p.exists():
        rdf = pd.read_csv(ref_p)
        rdf["date"] = rdf["date"].astype(str)
        univ = univ.merge(rdf, on="date", how="left", suffixes=("", "_ref"))
        univ["spy_dd"] = univ["spy_dd"].combine_first(univ["spy_dd_ref"])
        univ["soxx_dd"] = univ["soxx_dd"].combine_first(univ["soxx_dd_ref"])
        calc_term = univ["vix"] / univ["vix3m"].replace(0, np.nan)
        univ["vix_term"] = univ["vix_term"].combine_first(calc_term)

    univ = univ.dropna(subset=["vix", "spy_dd"]).reset_index(drop=True)
    _ANALOG_DF_MEM["mtime"] = cur_m
    _ANALOG_DF_MEM["df"] = univ
    return univ


def compute_analog_matcher(raw_metrics: dict, market_date: str) -> dict:
    univ = _load_analog_universe()
    if univ.empty:
        return {"insufficient_data": True, "matches": [], "summary": {}, "feature_note": "历史参考库为空"}

    try:
        cutoff_dt = (datetime.strptime(market_date[:10], "%Y-%m-%d") - timedelta(days=25)).strftime("%Y-%m-%d")
    except Exception:
        cutoff_dt = "2026-10-25"

    cand = univ[univ["date"] <= cutoff_dt].copy()
    if "spy_fwd20" in cand.columns:
        cand = cand[cand["spy_fwd20"].notna()].copy()
    if cand.empty:
        return {"insufficient_data": True, "matches": [], "summary": {}, "feature_note": "无可用历史样本"}

    feature_specs = [
        ("vix", raw_metrics.get("vix"), 0.24),
        ("spy_dd", raw_metrics.get("spy_dd_pct"), 0.22),
        ("soxx_dd", raw_metrics.get("soxx_dd_pct"), 0.18),
        ("vix_term", raw_metrics.get("vix_term_ratio"), 0.12),
        ("fear_greed", raw_metrics.get("fear_greed"), 0.10),
        ("hy_spread", raw_metrics.get("hy_spread"), 0.09),
        ("vvix", raw_metrics.get("vvix"), 0.05),
    ]
    total_dims = len(feature_specs)
    avail_input_dims = sum(
        1 for _, v, _ in feature_specs
        if v is not None and not (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))
    )
    # 严防空指标或核心指标缺失时 total_w=0 算出零距离、100% 假完美相似！至少需要 3 项有效输入且包含大盘或波动率
    has_core_input = (raw_metrics.get("vix") is not None) or (raw_metrics.get("spy_dd_pct") is not None)
    if avail_input_dims < 3 or not has_core_input:
        return {
            "insufficient_data": True,
            "input_dims": avail_input_dims,
            "total_dims": total_dims,
            "sample_days": int(len(cand)),
            "matches": [],
            "summary": {},
            "feature_note": f"当前有效输入仅 {avail_input_dims}/{total_dims} 项，数据不足无法执行相似匹配",
        }

    sq_dist = np.zeros(len(cand), dtype=float)
    total_w = np.zeros(len(cand), dtype=float)
    matched_cnt = np.zeros(len(cand), dtype=int)
    for col, target_val, w in feature_specs:
        if target_val is None or (isinstance(target_val, float) and (math.isnan(target_val) or math.isinf(target_val))) or col not in cand.columns:
            continue
        col_vals = pd.to_numeric(cand[col], errors="coerce").values
        valid_mask = ~np.isnan(col_vals)
        if valid_mask.sum() < 50:
            continue
        mu = float(np.nanmean(col_vals))
        sd = float(np.nanstd(col_vals)) or 1.0
        z_diff = (col_vals - float(target_val)) / sd
        sq_dist += np.where(valid_mask, w * (z_diff ** 2), 0.0)
        total_w += np.where(valid_mask, w, 0.0)
        matched_cnt += valid_mask.astype(int)

    cand["matched_dims"] = matched_cnt
    cand["total_w"] = total_w
    # 仅保留至少匹配 3 项有效维度的历史候选行，杜绝权重过低行的虚假零距离
    cand = cand[(cand["matched_dims"] >= 3) & (cand["total_w"] >= 0.35)].copy()
    if cand.empty:
        return {
            "insufficient_data": True,
            "input_dims": avail_input_dims,
            "total_dims": total_dims,
            "sample_days": 0,
            "matches": [],
            "summary": {},
            "feature_note": "无满足最低有效维度门槛的历史样本",
        }

    # 直接基于过滤后行的列重算标准化距离，保证索引严格对齐
    cand_sq = np.zeros(len(cand), dtype=float)
    cand_tw = np.zeros(len(cand), dtype=float)
    for col, target_val, w in feature_specs:
        if target_val is None or (isinstance(target_val, float) and (math.isnan(target_val) or math.isinf(target_val))) or col not in univ.columns:
            continue
        ref_vals = pd.to_numeric(univ[col], errors="coerce").values
        if (~np.isnan(ref_vals)).sum() < 50:
            continue
        mu = float(np.nanmean(ref_vals))
        sd = float(np.nanstd(ref_vals)) or 1.0
        c_vals = pd.to_numeric(cand[col], errors="coerce").values
        vm = ~np.isnan(c_vals)
        cand_sq += np.where(vm, w * (((c_vals - float(target_val)) / sd) ** 2), 0.0)
        cand_tw += np.where(vm, w, 0.0)

    cand["dist"] = np.sqrt(cand_sq / cand_tw)
    cand = cand.sort_values("dist")

    picked: list[dict] = []
    picked_dates: list[date] = []
    for r in cand.to_dict(orient="records"):
        d_obj = datetime.strptime(str(r["date"])[:10], "%Y-%m-%d").date()
        if any(abs((d_obj - pd_dt).days) < 45 for pd_dt in picked_dates):
            continue
        picked_dates.append(d_obj)
        sim_pct = round(100.0 * math.exp(-0.55 * float(r["dist"])), 1)
        m_dims = int(r.get("matched_dims", avail_input_dims))
        spy_dd_v = _clean_num(r["spy_dd"] * 100.0, 1) if pd.notna(r.get("spy_dd")) else None
        aapl_dd_v = _clean_num(r["aapl_dd"] * 100.0, 1) if pd.notna(r.get("aapl_dd")) else None
        soxx_dd_v = _clean_num(r["soxx_dd"] * 100.0, 1) if pd.notna(r.get("soxx_dd")) else None
        soxl_dd_v = _clean_num(r["soxl_dd"] * 100.0, 1) if pd.notna(r.get("soxl_dd")) else None
        if (spy_dd_v is not None and spy_dd_v <= -10.0) and (aapl_dd_v is not None and aapl_dd_v <= -12.0):
            res_tag = "全面共振"
        elif soxx_dd_v is not None and soxx_dd_v <= -20.0:
            res_tag = "局部科技回调"
        else:
            res_tag = "温和震荡"

        picked.append({
            "date": str(r["date"]),
            "era": _lookup_era_label(str(r["date"])),
            "resonance_tag": res_tag,
            "similarity_pct": sim_pct,
            "matched_dims": m_dims,
            "total_dims": total_dims,
            "dims_label": f"{m_dims}/{total_dims} 维",
            "vix": _clean_num(r.get("vix"), 2),
            "vix_term": _clean_num(r.get("vix_term"), 2),
            "spy_dd_pct": spy_dd_v,
            "aapl_dd_pct": aapl_dd_v,
            "soxx_dd_pct": soxx_dd_v,
            "soxl_dd_pct": soxl_dd_v,
            "hy_spread": _clean_num(r.get("hy_spread"), 2),
            "spy_fwd_20d_pct": _clean_num(r["spy_fwd20"] * 100.0, 1) if pd.notna(r.get("spy_fwd20")) else None,
            "spy_fwd_60d_pct": _clean_num(r["spy_fwd60"] * 100.0, 1) if pd.notna(r.get("spy_fwd60")) else None,
            "spy_fwd_1y_pct": _clean_num(r["spy_fwd252"] * 100.0, 1) if pd.notna(r.get("spy_fwd252")) else None,
            "spy_dd_20d_pct": _clean_num(r["spy_dd20"] * 100.0, 1) if pd.notna(r.get("spy_dd20")) else None,
            "soxx_fwd_60d_pct": _clean_num(r["soxx_fwd60"] * 100.0, 1) if pd.notna(r.get("soxx_fwd60")) else None,
            "soxx_fwd_1y_pct": _clean_num(r["soxx_fwd252"] * 100.0, 1) if pd.notna(r.get("soxx_fwd252")) else None,
            "soxl_mae_60d_pct": (
                _clean_num(min(0.0, float(r["soxl_dd60"])) * 100.0, 1)
                if (pd.notna(r.get("soxl_dd60")) and pd.notna(r.get("soxl_fwd60")))
                else None
            ),
            "soxl_fwd_60d_pct": _clean_num(r["soxl_fwd60"] * 100.0, 1) if pd.notna(r.get("soxl_fwd60")) else None,
            "soxl_fwd_1y_pct": _clean_num(r["soxl_fwd252"] * 100.0, 1) if pd.notna(r.get("soxl_fwd252")) else None,
        })
        if len(picked) >= 5:
            break

    def _stat(key: str):
        vals = [m[key] for m in picked if m.get(key) is not None]
        if not vals:
            return None, 0, 0, None
        pos = sum(1 for x in vals if x > 0)
        return round(sum(vals) / len(vals), 1), pos, len(vals), round(100.0 * pos / len(vals), 0)

    spy20_avg, spy20_pos, spy20_n, _ = _stat("spy_fwd_20d_pct")
    spy60_avg, spy60_pos, spy60_n, spy60_win = _stat("spy_fwd_60d_pct")
    spy1y_avg, spy1y_pos, spy1y_n, spy1y_win = _stat("spy_fwd_1y_pct")
    soxx60_avg, _, soxx60_n, _ = _stat("soxx_fwd_60d_pct")
    soxx1y_avg, soxx1y_pos, soxx1y_n, _ = _stat("soxx_fwd_1y_pct")
    soxl60_avg, soxl60_pos, soxl60_n, _ = _stat("soxl_fwd_60d_pct")
    soxl1y_avg, soxl1y_pos, soxl1y_n, _ = _stat("soxl_fwd_1y_pct")

    dd20_vals = [m["spy_dd_20d_pct"] for m in picked if m.get("spy_dd_20d_pct") is not None]
    worst_dd20 = round(min(dd20_vals), 1) if dd20_vals else None
    soxl_mae_vals = [m["soxl_mae_60d_pct"] for m in picked if m.get("soxl_mae_60d_pct") is not None]
    soxl_worst_mae60 = round(min(soxl_mae_vals), 1) if soxl_mae_vals else None

    return {
        "insufficient_data": False,
        "input_dims": avail_input_dims,
        "total_dims": total_dims,
        "sample_days": int(len(cand)),
        "matches": picked,
        "summary": {
            "top_similarity_pct": picked[0]["similarity_pct"] if picked else None,
            "top_dims_label": picked[0]["dims_label"] if picked else None,
            "spy_avg_20d_pct": spy20_avg,
            "spy_n_20d": spy20_n,
            "spy_pos_20d": spy20_pos,
            "spy_avg_60d_pct": spy60_avg,
            "spy_n_60d": spy60_n,
            "spy_pos_60d": spy60_pos,
            "spy_win_60d_pct": spy60_win,
            "spy_avg_1y_pct": spy1y_avg,
            "spy_n_1y": spy1y_n,
            "spy_pos_1y": spy1y_pos,
            "spy_win_1y_pct": spy1y_win,
            "soxx_avg_60d_pct": soxx60_avg,
            "soxx_n_60d": soxx60_n,
            "soxx_avg_1y_pct": soxx1y_avg,
            "soxx_n_1y": soxx1y_n,
            "soxx_pos_1y": soxx1y_pos,
            "soxl_avg_60d_pct": soxl60_avg,
            "soxl_n_60d": soxl60_n,
            "soxl_pos_60d": soxl60_pos,
            "soxl_avg_1y_pct": soxl1y_avg,
            "soxl_n_1y": soxl1y_n,
            "soxl_pos_1y": soxl1y_pos,
            "soxl_worst_mae60_pct": soxl_worst_mae60,
            "worst_20d_dd_pct": worst_dd20,
        },
    }


# ==============================================================================
# 模组 2：「左侧急杀 vs 右侧企稳」四象限阶段时钟（Panic Phase Clock）
# ==============================================================================
def compute_phase_clock(raw_metrics: dict, current_total: float, frames: dict[str, pd.DataFrame]) -> dict:
    sc_p = DATA_DIR / "scores.csv"
    peak_10d = current_total
    peak_10d_date = ""
    score_3d_chg = 0.0
    term_5d_peak = raw_metrics.get("vix_term_ratio") or 1.0

    if sc_p.exists():
        sdf = pd.read_csv(sc_p).sort_values("date").tail(10)
        if not sdf.empty:
            idx_max = sdf["total"].idxmax()
            peak_10d = max(float(sdf.loc[idx_max, "total"]), current_total)
            peak_10d_date = str(sdf.loc[idx_max, "date"])
            if len(sdf) >= 4:
                score_3d_chg = round(current_total - float(sdf["total"].iloc[-4]), 1)
            if "vix_term_ratio" in sdf.columns and not sdf["vix_term_ratio"].dropna().empty:
                term_5d_peak = max(float(sdf["vix_term_ratio"].tail(5).max()), term_5d_peak)

    vix_now = float(raw_metrics.get("vix") or 20.0)
    vix_5d_high = vix_now
    vix_df = frames.get("^VIX")
    if vix_df is not None and not vix_df.empty:
        tail5 = vix_df.tail(5)
        h_col = tail5["High"].dropna() if "High" in tail5 else pd.Series(dtype=float)
        c_col = tail5["Close"].dropna()
        vix_5d_high = max(
            vix_now,
            float(h_col.max()) if not h_col.empty else vix_now,
            float(c_col.max()) if not c_col.empty else vix_now,
        )

    vix_pullback_pct = (vix_now / vix_5d_high - 1.0) * 100.0 if vix_5d_high > 0 else 0.0
    cur_term = float(raw_metrics.get("vix_term_ratio") or 0.95)
    term_drop = cur_term - term_5d_peak

    # 计算 SPY 与 SOXX 最新交易日下影线比例：(min(Open, Close) - Low) / (High - Low)
    def _lower_wick_pct(sym: str) -> float:
        df = frames.get(sym)
        if df is None or df.empty:
            return 0.0
        r = df.iloc[-1]
        o, h, l, c = r.get("Open"), r.get("High"), r.get("Low"), r.get("Close")
        if any(pd.isna(x) for x in (o, h, l, c)) or (h - l) <= 1e-6:
            return 0.0
        body_floor = min(float(o), float(c))
        return round(max(0.0, (body_floor - float(l)) / (float(h) - float(l))) * 100.0, 1)

    spy_wick = _lower_wick_pct("SPY")
    soxx_wick = _lower_wick_pct("SOXX")
    best_wick = max(spy_wick, soxx_wick)

    # 4 项右侧企稳证据检测
    ev_vix_cool = vix_pullback_pct <= -12.0
    ev_term_ease = (cur_term < 1.0) or (term_drop <= -0.06)
    ev_score_recede = (peak_10d >= 58.0) and ((peak_10d - current_total) >= 5.0)
    ev_wick_support = best_wick >= 32.0

    # 四象限客观归类
    if peak_10d < 56.0 and current_total < 55.0 and vix_now < 24.0:
        active_idx = 0
        phase_key = "dormant"
        phase_name = "平静蓄势区"
        diagnosis = f"近 10 日峰值仅 {peak_10d:.1f} 分，VIX 处于 {vix_now:.1f} 常态低波水位，尚未出现恐慌加速冲击。"
    elif (peak_10d >= 58.0 or vix_5d_high >= 28.0) and vix_pullback_pct <= -12.0 and current_total <= peak_10d - 4.0:
        active_idx = 3
        phase_key = "stabilizing"
        phase_name = "波动率退潮（右侧降温）"
        diagnosis = (
            f"近 10 日曾冲高至 {peak_10d:.1f} 分（{peak_10d_date}），当前 VIX 较 5 日高点 {vix_5d_high:.2f} 已回落 "
            f"{abs(vix_pullback_pct):.1f}%，期限倒挂比收敛至 {cur_term:.2f}x，急跌脉冲正在退潮。"
        )
    elif current_total >= 68.0 or (vix_now >= 32.0 and cur_term >= 1.10):
        active_idx = 2
        phase_key = "climax"
        phase_name = "极致宣泄（高潮区）"
        diagnosis = f"总分 {current_total:.1f} 与隐波期限比 {cur_term:.2f}x 同步处于极端倒挂宣泄区，情绪出清剧烈。"
    else:
        active_idx = 1
        phase_key = "accelerating"
        phase_name = "恐慌升温（左侧波动）"
        diagnosis = f"当前总分 {current_total:.1f}、VIX {vix_now:.2f}（期限比 {cur_term:.2f}x），波动率偏高但尚未完成峰值退潮确认。"

    phases = [
        {"index": 1, "key": "dormant", "title": "平静蓄势", "desc": "低波常态，期限正常升水", "active": active_idx == 0},
        {"index": 2, "key": "accelerating", "title": "恐慌加速", "desc": "隐波急升，左侧波动放大", "active": active_idx == 1},
        {"index": 3, "key": "climax", "title": "极致宣泄", "desc": "深幅倒挂，流动性集中抛售", "active": active_idx == 2},
        {"index": 4, "key": "stabilizing", "title": "波动率退潮", "desc": "峰值回落，期限解倒挂企稳", "active": active_idx == 3},
    ]

    checks = [
        {
            "label": "VIX 较 5 日高点回撤",
            "value": f"{vix_pullback_pct:+.1f}%（高点 {vix_5d_high:.2f}）",
            "ok": bool(ev_vix_cool),
        },
        {
            "label": "期限倒挂缓解幅度",
            "value": f"{cur_term:.2f}x（较峰值 {term_drop:+.2f}）",
            "ok": bool(ev_term_ease),
        },
        {
            "label": "总分较 10 日峰值回落",
            "value": f"当前 {current_total:.1f} / 峰值 {peak_10d:.1f}",
            "ok": bool(ev_score_recede),
        },
        {
            "label": "日内下影线承接力度",
            "value": f"SPY {spy_wick:.0f}%，SOXX {soxx_wick:.0f}%",
            "ok": bool(ev_wick_support),
        },
    ]

    return {
        "phase_key": phase_key,
        "phase_name": phase_name,
        "active_index": active_idx + 1,
        "diagnosis": diagnosis,
        "phases": phases,
        "checks": checks,
        "pass_count": sum(1 for c in checks if c["ok"]),
    }


# ==============================================================================
# 模组 3：板块分化与市场广度雷达（Sector Capitulation & Breadth）
# ==============================================================================
def _wilder_rsi14(closes: pd.Series) -> float | None:
    s = closes.dropna()
    if len(s) < 16:
        return None
    delta = s.diff().dropna()
    up = delta.clip(lower=0.0)
    down = -delta.clip(upper=0.0)
    roll_up = up.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    roll_down = down.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = roll_up.iloc[-1] / max(float(roll_down.iloc[-1]), 1e-9)
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def compute_sector_breadth(
    frames: dict[str, pd.DataFrame],
    raw_metrics: dict,
    fb_meta: dict[str, FallbackResult] | None = None,
) -> dict:
    sectors = []
    dd_map: dict[str, float] = {}
    fb_meta = fb_meta or {}

    for sym, cn_name, role_desc in SECTOR_SPECS:
        df = frames.get(sym)
        if df is None or df.empty:
            continue
        closes = df["Close"].dropna()
        highs = df["High"].dropna() if "High" in df else closes
        if closes.empty:
            continue
        fb_info = fb_meta.get(sym)
        is_proxy = bool(fb_info and not fb_info.same_scale)
        last_px = float(closes.iloc[-1])
        w52_slice = highs.tail(252)
        high_52w = max(float(w52_slice.max()), last_px)

        # 仅当非异尺度代理时，才复用主面板的现价显示；异尺度代理（如 IXIC.O 23733 点代理 QQQ）显式标注指数点位不加 $
        if sym == "SPY" and raw_metrics.get("spy_dd_pct") is not None and not is_proxy:
            dd_pct = float(raw_metrics["spy_dd_pct"]) * 100.0
            if raw_metrics.get("spy_last"):
                last_px = float(raw_metrics["spy_last"])
        elif sym == "SOXX" and raw_metrics.get("soxx_dd_pct") is not None and not is_proxy:
            dd_pct = float(raw_metrics["soxx_dd_pct"]) * 100.0
            if raw_metrics.get("soxx_last"):
                last_px = float(raw_metrics["soxx_last"])
        else:
            dd_pct = (last_px / high_52w - 1.0) * 100.0

        dd_map[sym] = dd_pct
        rsi14 = _wilder_rsi14(closes)
        ma200 = float(closes.tail(200).mean()) if len(closes) >= 120 else float(closes.mean())
        vs_ma200_pct = (last_px / ma200 - 1.0) * 100.0 if ma200 > 0 else 0.0
        chg_5d_pct = (last_px / float(closes.iloc[-6]) - 1.0) * 100.0 if len(closes) >= 6 else 0.0

        if dd_pct <= -30.0 or (rsi14 is not None and rsi14 <= 30.0):
            state_tag = "深度出清"
            tone = "panic"
        elif dd_pct <= -15.0 or (rsi14 is not None and rsi14 <= 38.0):
            state_tag = "显著回调"
            tone = "warning"
        elif dd_pct <= -8.0:
            state_tag = "温和回撤"
            tone = "neutral"
        else:
            state_tag = "高位稳健"
            tone = "calm"

        price_display = f"{last_px:.1f} 点（{fb_info.label}）" if is_proxy and fb_info else f"${last_px:.2f}"
        sectors.append({
            "symbol": sym,
            "name": cn_name,
            "role": role_desc,
            "last": round(last_px, 2),
            "price_display": price_display,
            "is_proxy": is_proxy,
            "proxy_label": fb_info.label if (is_proxy and fb_info) else None,
            "source": fb_info.source if fb_info else "yahoo",
            "dd_52w_pct": round(dd_pct, 2),
            "chg_5d_pct": round(chg_5d_pct, 2),
            "rsi14": rsi14,
            "vs_ma200_pct": round(vs_ma200_pct, 1),
            "state_tag": state_tag,
            "tone": tone,
        })

    # RSP / SPY 等权 vs 市值加权市场广度差（仅当两者同尺度时计算，避免 RSP vs SPX 指数混算）
    rsp_df = frames.get("RSP")
    spy_df = frames.get("SPY")
    rsp_proxy = bool(fb_meta.get("RSP") and not fb_meta["RSP"].same_scale)
    spy_proxy = bool(fb_meta.get("SPY") and not fb_meta["SPY"].same_scale)
    spread_20d = None
    spread_60d = None
    if rsp_df is not None and spy_df is not None and not (rsp_proxy or spy_proxy):
        rc = rsp_df["Close"].dropna()
        sc = spy_df["Close"].dropna()
        common = pd.DataFrame({"rsp": rc, "spy": sc}).dropna()
        if len(common) >= 21:
            r20 = float(common["rsp"].iloc[-1] / common["rsp"].iloc[-21] - 1.0)
            s20 = float(common["spy"].iloc[-1] / common["spy"].iloc[-21] - 1.0)
            spread_20d = round((r20 - s20) * 100.0, 2)
        if len(common) >= 61:
            r60 = float(common["rsp"].iloc[-1] / common["rsp"].iloc[-61] - 1.0)
            s60 = float(common["spy"].iloc[-1] / common["spy"].iloc[-61] - 1.0)
            spread_60d = round((r60 - s60) * 100.0, 2)

    spy_dd = dd_map.get("SPY", -5.0)
    soxx_dd = dd_map.get("SOXX", -10.0)
    iwm_dd = dd_map.get("IWM", -10.0)
    below_ma200_cnt = sum(1 for s in sectors if s["vs_ma200_pct"] < 0)

    if spy_dd <= -15.0 and iwm_dd <= -18.0 and below_ma200_cnt >= 4:
        regime_tag = "系统性全面普跌"
        diagnosis = (
            f"5 大核心宽基与行业中有 {below_ma200_cnt}/5 跌破 200 日年线，标普回撤 {spy_dd:.1f}%、"
            f"罗素中小盘回撤 {iwm_dd:.1f}%，属于泥沙俱下的系统性出清结构。"
        )
    elif (soxx_dd - spy_dd) <= -18.0 and spy_dd > -12.0:
        regime_tag = "局部高弹性赛道独立出清"
        breadth_note = (
            f"等权标普 RSP 近 20 日跑赢市值标普 {spread_20d:+.2f}%，" if (spread_20d is not None and spread_20d > 0) else ""
        )
        diagnosis = (
            f"结构极度分化：半导体 SOXX 已深跌 {soxx_dd:.1f}%，而标普 500 仅回撤 {spy_dd:.1f}%；"
            f"{breadth_note}抛压集中于高 Beta 科技硬件，非全市场系统性崩盘。"
        )
    elif spread_20d is not None and spread_20d <= -2.5 and iwm_dd <= spy_dd - 6.0:
        regime_tag = "权重护盘与中小盘背离"
        diagnosis = f"指数表面抗跌（SPY {spy_dd:.1f}%），但等权 RSP 近 20 日跑输市值加权 {spread_20d:.2f}%，内部广度走弱。"
    else:
        regime_tag = "均衡轮动回调"
        diagnosis = f"标普回撤 {spy_dd:.1f}%，半导体回撤 {soxx_dd:.1f}%，{below_ma200_cnt}/5 指数位于 200 日均线下方，广度结构相对均衡。"

    return {
        "regime_tag": regime_tag,
        "diagnosis": diagnosis,
        "below_ma200_count": below_ma200_cnt,
        "total_sectors": len(sectors),
        "rsp_spy_20d_pct": spread_20d,
        "rsp_spy_60d_pct": spread_60d,
        "sectors": sectors,
    }


# ==============================================================================
# 模组 4：跨资产「病灶诊断」模组（Cross-Asset Macro Stress）
# ==============================================================================
def compute_cross_asset_stress(
    frames: dict[str, pd.DataFrame],
    raw_metrics: dict,
    fb_meta: dict[str, FallbackResult] | None = None,
) -> dict:
    fb_meta = fb_meta or {}

    def _series_stat(sym: str):
        df = frames.get(sym)
        if df is None or df.empty:
            return None, None, None
        c = df["Close"].dropna()
        if c.empty:
            return None, None, None
        cur = float(c.iloc[-1])
        chg5_pct = (cur / float(c.iloc[-6]) - 1.0) * 100.0 if len(c) >= 6 else 0.0
        chg5_abs = cur - float(c.iloc[-6]) if len(c) >= 6 else 0.0
        return cur, chg5_pct, chg5_abs

    move_v, move_chg5_pct, _ = _series_stat("^MOVE")
    move_is_proxy = bool(fb_meta.get("^MOVE") and fb_meta["^MOVE"].is_proxy)
    tnx_v, _, tnx_chg5_abs = _series_stat("^TNX")
    jpy_v, jpy_chg5_pct, _ = _series_stat("JPY=X")
    dxy_v, dxy_chg5_pct, _ = _series_stat("DX-Y.NYB")
    if dxy_v is None:
        dxy_v, dxy_chg5_pct, _ = _series_stat("UUP")
    gld_v, gld_chg5_pct, _ = _series_stat("GLD")
    tlt_v, tlt_chg5_pct, _ = _series_stat("TLT")
    _, spy_chg5_pct, _ = _series_stat("SPY")

    tnx_bps_5d = round((tnx_chg5_abs or 0.0) * 100.0, 1) if tnx_v is not None else None
    hy_oas = raw_metrics.get("hy_spread")
    hy_chg20 = raw_metrics.get("hy_spread_20d_change")

    dash_for_cash = bool(
        spy_chg5_pct is not None and tlt_chg5_pct is not None and gld_chg5_pct is not None
        and spy_chg5_pct <= -2.0 and tlt_chg5_pct <= -1.2 and gld_chg5_pct <= -1.5
    )

    if move_is_proxy:
        move_item = {
            "key": "move",
            "name": "MOVE 美债隐波指数",
            "display": f"≈{move_v:.1f}" if move_v is not None else "N/A",
            "sub": "代理估算（TLT 20日实现波），不参与压力计数",
            "tag": "代理估算",
            "stress": False,
            "is_proxy": True,
            "excluded_from_count": True,
        }
    else:
        move_item = {
            "key": "move",
            "name": "MOVE 美债隐波指数",
            "display": f"{move_v:.1f}" if move_v is not None else "N/A",
            "sub": f"5日变动 {move_chg5_pct:+.1f}%（>120 为债市失序线）" if move_chg5_pct is not None else "美国国债期权隐含波动率",
            "tag": "债市剧烈动荡" if (move_v or 0) >= 125 else ("温和偏高" if (move_v or 0) >= 105 else "债市波动平稳"),
            "stress": (move_v or 0) >= 120,
            "is_proxy": False,
            "excluded_from_count": False,
        }

    items = [
        move_item,
        {
            "key": "tnx",
            "name": "10Y 美债收益率",
            "display": f"{tnx_v:.2f}%" if tnx_v is not None else "N/A",
            "sub": f"5日变动 {tnx_bps_5d:+.1f} bps" if tnx_bps_5d is not None else "全球无风险资产定价锚",
            "tag": "利率急升杀估值" if (tnx_bps_5d or 0) >= 18 or (tnx_v or 0) >= 4.75 else "利率节奏受控",
            "stress": (tnx_bps_5d or 0) >= 18 or (tnx_v or 0) >= 4.85,
            "is_proxy": False,
            "excluded_from_count": False,
        },
        {
            "key": "usdjpy",
            "name": "USD / JPY 套息汇率",
            "display": f"{jpy_v:.2f}" if jpy_v is not None else "N/A",
            "sub": f"5日变动 {jpy_chg5_pct:+.2f}%（负值代表日元急升）" if jpy_chg5_pct is not None else "全球套息交易风向标",
            "tag": "套息平仓冲击" if (jpy_chg5_pct or 0) <= -2.5 else "套息资金平稳",
            "stress": (jpy_chg5_pct or 0) <= -2.5,
            "is_proxy": False,
            "excluded_from_count": False,
        },
        {
            "key": "dxy",
            "name": "DXY 美元指数",
            "display": f"{dxy_v:.2f}" if dxy_v is not None else "N/A",
            "sub": f"5日变动 {dxy_chg5_pct:+.2f}%" if dxy_chg5_pct is not None else "离岸美元流动性松紧",
            "tag": "美元流动性抽紧" if (dxy_chg5_pct or 0) >= 1.5 else "美元汇率平稳",
            "stress": (dxy_chg5_pct or 0) >= 1.5,
            "is_proxy": False,
            "excluded_from_count": False,
        },
        {
            "key": "safe_haven",
            "name": "避险资产共振（TLT / GLD）",
            "display": (
                f"债 {tlt_chg5_pct:+.1f}% / 金 {gld_chg5_pct:+.1f}%"
                if (tlt_chg5_pct is not None and gld_chg5_pct is not None)
                else "N/A"
            ),
            "sub": "近 5 交易日长债与黄金涨跌幅（检测股债金无差别抛售）",
            "tag": "现金挤兑警报" if dash_for_cash else "未见无差别抛售",
            "stress": dash_for_cash,
            "is_proxy": False,
            "excluded_from_count": False,
        },
    ]

    # 接入美联储净流动性总闸门（FRED 官方 WALCL - TGA - RRP + 2Y 美债，非阻塞缓存）
    try:
        from src.macro_liquidity import get_macro_liquidity
        ml = get_macro_liquidity(allow_bg_refresh=True)
        if ml and not ml.get("insufficient_data"):
            c13 = f" · 13周 {ml['chg_13w_b']:+.0f}B" if ml.get("chg_13w_b") is not None else ""
            d2 = f" · 2Y {ml['dgs2_pct']:.2f}%" if ml.get("dgs2_pct") is not None else ""
            items.append({
                "key": "fed_net_liquidity",
                "name": "美联储净流动性（WALCL−TGA−RRP）",
                "display": f"${ml['net_liquidity_t']:.2f}T",
                "sub": f"4周 {ml['chg_4w_b']:+.0f}B{c13}{d2}（{ml.get('as_of', '')}）",
                "tag": ml["regime_tag"],
                "stress": bool(ml.get("stress")),
                "is_proxy": False,
                "excluded_from_count": True,
            })
    except Exception:
        pass

    # 轻量「慢熊磨底」辅助视角（识别 2022 式 VIX<30 但长期处于 200 日线下方的温和阴跌，不改变 7 维总分与阈值）
    spy_df = frames.get("SPY")
    if spy_df is not None and len(spy_df) >= 210:
        spy_c = spy_df["Close"].dropna()
        if len(spy_c) >= 210:
            ma200 = spy_c.rolling(200).mean()
            below = (spy_c < ma200).iloc[::-1]
            streak = 0
            for flag in below.tolist():
                if flag:
                    streak += 1
                else:
                    break
            spy_dd = raw_metrics.get("spy_dd_pct")
            vix_now = raw_metrics.get("vix")
            is_slow_bear = bool(
                streak >= 30
                and spy_dd is not None and spy_dd <= -0.10
                and (vix_now is None or vix_now < 32.0)
            )
            sb_tag = "慢熊磨底预警" if is_slow_bear else ("年线下方观察" if streak >= 10 else "未见慢熊磨底")
            dd_txt = f"回撤 {spy_dd * 100:.1f}%" if spy_dd is not None else "回撤待补"
            vix_txt = f"VIX {vix_now:.1f}" if vix_now is not None else "VIX 待补"
            items.append({
                "key": "slow_bear_grind",
                "name": "慢熊磨底辅助视角（SPY < 200MA）",
                "display": f"连续 {streak} 天",
                "sub": f"{dd_txt} · {vix_txt}（防备 2022 式低波阴跌，>=30 天且回撤 <=-10% 提示）",
                "tag": sb_tag,
                "stress": is_slow_bear,
                "is_proxy": False,
                "excluded_from_count": True,
            })

    triggers = []
    if dash_for_cash:
        triggers.append("股债金三杀现金挤兑")
    if (jpy_chg5_pct or 0) <= -2.5:
        triggers.append(f"日元 5 日急升 {abs(jpy_chg5_pct):.1f}% 触发套息去杠杆")
    if ((not move_is_proxy) and (move_v or 0) >= 120) or (tnx_bps_5d or 0) >= 18 or (tnx_v or 0) >= 4.80:
        triggers.append(f"10Y 美债利率处于 {tnx_v:.2f}% 高位压制长久期科技估值")
    if (hy_oas or 0) >= 4.8 or (hy_chg20 or 0) >= 0.65:
        triggers.append(f"高收益债利差 {hy_oas:.2f}% 反映实质企业信用压力")

    counted_items = [it for it in items if not it.get("excluded_from_count")]
    stress_cnt = sum(1 for it in counted_items if it["stress"])
    if not triggers:
        primary_cause = "股市内生结构调整（跨资产流动性正常）"
        move_txt = f"MOVE 代理 ≈{move_v:.1f}" if move_is_proxy else f"MOVE 债波 {move_v:.1f}"
        summary = (
            f"{move_txt}、日元汇率 5 日 {jpy_chg5_pct:+.2f}%、信用利差 {hy_oas or 0:.2f}% 均未触发危机阈值，"
            "当前波动主要源于权益市场内部调仓。"
        )
    else:
        primary_cause = "，".join(triggers[:2])
        summary = f"跨资产扫描识别到 {len(triggers)} 项外部宏观病灶：{'；'.join(triggers)}。"

    return {
        "stress_count": stress_cnt,
        "total_checks": len(counted_items),
        "dash_for_cash": dash_for_cash,
        "move_is_proxy": move_is_proxy,
        "primary_cause": primary_cause,
        "summary": summary,
        "items": items,
    }


# ==============================================================================
# 模组 5：高危宏观事件与期权交割倒计时（Catalyst & OpEx Radar）
# 全部日程均于 2026-11-25 逐条对照官方来源核实：
#   - FOMC 议息决议日（次日美东 14:00 公布）：美联储官网 federalreserve.gov/monetarypolicy/fomccalendars.htm
#   - CPI 通胀发布日（美东 08:30 公布）：美国劳工统计局官网 bls.gov/schedule/news_release/cpi.htm
#   - 美股休市与半日市：纽约证券交易所官网 nyse.com/markets/hours-calendars
# ==============================================================================
FOMC_DECISION_DATES = [
    ("2026-12-09", "美联储 FOMC 利率决议与经济预测点阵图", "宏观重磅"),
    ("2027-01-27", "美联储 FOMC 利率决议", "宏观重磅"),
    ("2027-03-17", "美联储 FOMC 利率决议与经济预测点阵图", "宏观重磅"),
    ("2027-04-28", "美联储 FOMC 利率决议", "宏观重磅"),
    ("2027-06-09", "美联储 FOMC 利率决议与经济预测点阵图", "宏观重磅"),
    ("2027-07-28", "美联储 FOMC 利率决议", "宏观重磅"),
    ("2027-09-15", "美联储 FOMC 利率决议与经济预测点阵图", "宏观重磅"),
    ("2027-10-27", "美联储 FOMC 利率决议", "宏观重磅"),
    ("2027-12-08", "美联储 FOMC 利率决议与经济预测点阵图", "宏观重磅"),
]

CPI_RELEASE_DATES = [
    ("2026-12-10", "美国 11 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-01-13", "美国 12 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-02-11", "美国 1 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-03-10", "美国 2 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-04-13", "美国 3 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-05-12", "美国 4 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-06-10", "美国 5 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-07-14", "美国 6 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-08-11", "美国 7 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-09-14", "美国 8 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-10-14", "美国 9 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-11-10", "美国 10 月 CPI 通胀数据发布", "通胀催化"),
    ("2027-12-10", "美国 11 月 CPI 通胀数据发布", "通胀催化"),
]

US_MARKET_HOLIDAYS_NOTES = [
    ("2026-11-26", "美股感恩节全天休市", "休市提醒"),
    ("2026-11-27", "黑色星期五半日市（美东 13:00 提前收盘）", "流动性清淡"),
    ("2026-12-24", "圣诞平安夜半日市（美东 13:00 提前收盘）", "流动性清淡"),
    ("2026-12-25", "美股圣诞节全天休市", "休市提醒"),
    ("2027-01-01", "美股元旦全天休市", "休市提醒"),
    ("2027-01-18", "马丁路德金纪念日休市", "休市提醒"),
    ("2027-02-15", "美国总统日休市", "休市提醒"),
    ("2027-03-26", "耶稣受难日全天休市", "休市提醒"),
    ("2027-05-31", "阵亡将士纪念日休市", "休市提醒"),
    ("2027-06-18", "六月节法定休市（补休）", "休市提醒"),
    ("2027-07-05", "美国独立日法定休市（补休）", "休市提醒"),
    ("2027-09-06", "美国劳动节休市", "休市提醒"),
    ("2027-11-25", "美股感恩节全天休市", "休市提醒"),
    ("2027-11-26", "黑色星期五半日市（美东 13:00 提前收盘）", "流动性清淡"),
    ("2027-12-24", "美股圣诞节法定休市（补休）", "休市提醒"),
]


# 巨头权重与半导体关键财报预计窗口（用于监测可能牵动 SPY + 芯片共振的超级权重事件）
MEGA_CAP_CATALYST_WINDOWS = [
    ("2026-12-03", "Broadcom (AVGO) 季度财报预计窗口", "权重财报"),
    ("2026-12-17", "Micron (MU) 季度财报预计窗口", "权重财报"),
    ("2027-01-28", "Apple / Microsoft / Meta 超级权重财报周（预计）", "权重财报"),
    ("2027-02-04", "Alphabet / Amazon 云厂资本开支财报周（预计）", "权重财报"),
    ("2027-02-24", "NVIDIA (NVDA) 季度财报预计窗口", "权重财报"),
    ("2027-04-29", "Apple / Microsoft / Amazon Q1 权重财报周（预计）", "权重财报"),
    ("2027-05-26", "NVIDIA (NVDA) 季度财报预计窗口", "权重财报"),
    ("2027-07-29", "Apple / Microsoft / Meta Q2 权重财报周（预计）", "权重财报"),
    ("2027-08-25", "NVIDIA (NVDA) 季度财报预计窗口", "权重财报"),
    ("2027-10-28", "Apple / Microsoft / Amazon Q3 权重财报周（预计）", "权重财报"),
    ("2027-11-18", "NVIDIA (NVDA) 季度财报预计窗口", "权重财报"),
]


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    c = calendar.monthcalendar(year, month)
    days = [wk[weekday] for wk in c if wk[weekday] != 0]
    return date(year, month, days[n - 1])


def compute_buyback_window_status(today_et: date) -> dict:
    """测算美股标普 500 企业回购静默期（Buyback Blackout）当前状态与下一个切换节点。

    常规美股财报季静默窗（SEC Rule 10b-18 惯例）：
      - 每年 3/18–4/28、6/18–7/28、9/18–10/28、12/18–次年 1/28 为密集静默期，企业自主回购买盘大幅收缩。
    """
    yr = today_et.year
    windows = [
        (date(yr - 1, 12, 18), date(yr, 1, 28), "Q4 财报季回购静默期"),
        (date(yr, 3, 18), date(yr, 4, 28), "Q1 财报季回购静默期"),
        (date(yr, 6, 18), date(yr, 7, 28), "Q2 财报季回购静默期"),
        (date(yr, 9, 18), date(yr, 10, 28), "Q3 财报季回购静默期"),
        (date(yr, 12, 18), date(yr + 1, 1, 28), "Q4 财报季回购静默期"),
    ]
    for s, e, label in windows:
        if s <= today_et <= e:
            left = (e - today_et).days
            return {
                "in_blackout": True,
                "status": "回购静默期（最大被动买盘缺席）",
                "detail": f"正处于{label}，预计 {e.isoformat()} 财报高峰后重开（还剩 {left} 天）",
                "next_milestone_date": e.isoformat(),
                "next_milestone_title": f"企业回购窗口预计重新开放（{label}结束）",
                "days_left": left,
            }
    upcoming = [(s, label) for s, _, label in windows if s > today_et]
    next_s, next_lbl = upcoming[0]
    days_to = (next_s - today_et).days
    return {
        "in_blackout": False,
        "status": "回购窗口开放（企业买盘在场）" if days_to > 10 else f"静默期临近（T-{days_to} 天）",
        "detail": f"企业回购窗口开放，下轮{next_lbl}预计 {next_s.isoformat()} 开启（T-{days_to} 天）",
        "next_milestone_date": next_s.isoformat(),
        "next_milestone_title": f"美股标普企业进入{next_lbl}（被动买盘收缩）",
        "days_left": days_to,
    }


def _last_weekday_of_month(year: int, month: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def compute_catalyst_radar(raw_metrics: dict, ref_today: date | None = None) -> dict:
    today_et = ref_today or datetime.now(ET_TZ).date()
    horizon_end = today_et + timedelta(days=28)

    # 过期自检：当 FOMC 与 CPI 官方列表最晚日期距今不足 60 天时，主动发出更新提醒
    latest_static_dates = [
        datetime.strptime(ds, "%Y-%m-%d").date()
        for ds, _, _ in (FOMC_DECISION_DATES + CPI_RELEASE_DATES)
    ]
    max_cal_date = max(latest_static_dates)
    days_until_expiry = (max_cal_date - today_et).days
    calendar_expiring_soon = days_until_expiry < 60

    raw_events: list[tuple[date, str, str, str]] = []

    for ds, title, cat in FOMC_DECISION_DATES + CPI_RELEASE_DATES + US_MARKET_HOLIDAYS_NOTES + MEGA_CAP_CATALYST_WINDOWS:
        d_obj = datetime.strptime(ds, "%Y-%m-%d").date()
        if today_et <= d_obj <= horizon_end:
            impact = "high" if cat in ("宏观重磅", "通胀催化", "权重财报") else "info"
            raw_events.append((d_obj, title, cat, impact))

    ym_cursor = [(today_et.year, today_et.month)]
    nxt_m = today_et.month + 1
    nxt_y = today_et.year + (1 if nxt_m > 12 else 0)
    ym_cursor.append((nxt_y, 1 if nxt_m > 12 else nxt_m))

    for yr, mo in ym_cursor:
        # 台积电每月 10 日（遇周末顺延至周一）公布月度营收（全球半导体与苹果供应链高频风向标）
        tsm_dt = date(yr, mo, 10)
        if tsm_dt.weekday() == 5:
            tsm_dt = date(yr, mo, 12)
        elif tsm_dt.weekday() == 6:
            tsm_dt = date(yr, mo, 11)
        if today_et <= tsm_dt <= horizon_end:
            prev_mo = 12 if mo == 1 else mo - 1
            raw_events.append((tsm_dt, f"台积电 (TSM) {prev_mo} 月营收公布（芯片与苹果链风向标）", "权重财报", "medium"))

        nfp_dt = _nth_weekday_of_month(yr, mo, calendar.FRIDAY, 1)
        if today_et <= nfp_dt <= horizon_end:
            prev_mo = 12 if mo == 1 else mo - 1
            raw_events.append((nfp_dt, f"美国 {prev_mo} 月非农就业报告 (NFP)", "就业数据", "high"))

        opex_dt = _nth_weekday_of_month(yr, mo, calendar.FRIDAY, 3)
        if today_et <= opex_dt <= horizon_end:
            if mo in (3, 6, 9, 12):
                raw_events.append((opex_dt, f"{mo} 月美股季度四巫日（股指期货与期权集中交割）", "期权交割", "high"))
            else:
                raw_events.append((opex_dt, f"{mo} 月美股月度期权交割日 (Monthly OpEx)", "期权交割", "medium"))

        # 月末/季末养老金股债再平衡窗口（最后 1 个工作日）
        me_dt = _last_weekday_of_month(yr, mo)
        if today_et <= me_dt <= horizon_end:
            if mo in (3, 6, 9, 12):
                raw_events.append((me_dt, f"Q{mo // 3} 季末养老金股债再平衡截止日", "机构调仓", "medium"))
            else:
                raw_events.append((me_dt, f"{mo} 月末养老金股债再平衡窗口", "机构调仓", "info"))

    buyback = compute_buyback_window_status(today_et)
    bb_dt = datetime.strptime(buyback["next_milestone_date"], "%Y-%m-%d").date()
    if today_et <= bb_dt <= horizon_end:
        raw_events.append((bb_dt, buyback["next_milestone_title"], "企业回购", "medium"))

    raw_events.sort(key=lambda x: (x[0], 0 if x[3] == "high" else 1))

    events_out = []
    imminent_high = None
    for d_obj, title, cat, impact in raw_events[:8]:
        days_left = (d_obj - today_et).days
        if days_left == 0:
            cd_str = "今日发生"
        elif days_left == 1:
            cd_str = "明日"
        else:
            cd_str = f"T-{days_left} 天"
        if impact == "high" and days_left <= 5 and imminent_high is None:
            imminent_high = (title, days_left)
        events_out.append({
            "date": d_obj.strftime("%Y-%m-%d"),
            "title": title,
            "category": cat,
            "impact": impact,
            "days_left": days_left,
            "countdown": cd_str,
        })

    vt = float(raw_metrics.get("vix_term_ratio") or 0.95)
    if imminent_high is not None and vt >= 1.0:
        ev_note = f"未来 {imminent_high[1]} 天内临近「{imminent_high[0]}」，当前 VIX 期限倒挂（{vt:.2f}x）包含事件前避险溢价，警惕事件落地后的隐波回落。"
    elif imminent_high is not None:
        ev_note = f"未来 {imminent_high[1]} 天内将迎来「{imminent_high[0]}」，期权隐含波动率易出现事件驱动抬升。"
    else:
        ev_note = "未来 5 个自然日内无美联储议息、CPI 或四巫日交割，当前隐波水位纯粹反映市场内生供需。"

    if calendar_expiring_soon:
        ev_note = f"【日历数据即将过期，需要更新（剩余 {max(0, days_until_expiry)} 天）】" + ev_note

    return {
        "today_et": today_et.strftime("%Y-%m-%d"),
        "imminent_event_risk": imminent_high is not None,
        "calendar_expiring_soon": calendar_expiring_soon,
        "calendar_valid_until": max_cal_date.strftime("%Y-%m-%d"),
        "days_until_expiry": days_until_expiry,
        "buyback_window": buyback,
        "event_vol_note": f"企业回购：{buyback['status']}（{buyback['detail']}）。" + ev_note,
        "events": events_out,
    }


# ==============================================================================
# 统一缓存与实时组装入口
# ==============================================================================
_refresh_lock = threading.Lock()
_retry_after = 0.0


def _read_module_cache():
    try:
        obj = json.loads(MODULES_CACHE_FILE.read_text(encoding="utf-8"))
        if all(key in obj["market_data"] for key in ("phase_clock","sector_breadth","cross_asset_stress")):
            return obj
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _update_market(raw_metrics, current_total):
    frames, fb_meta = _fetch_extended_frames()
    if not any(sym in frames for sym, *_ in SECTOR_SPECS):
        raise ValueError("未取得板块日线")
    benchmarks = []
    cutoff = latest_closed_session(pd.Timestamp.now(tz="UTC"))
    for sym, name in zip(INDEX, ("标普 500","纳指综合")):
        if sym in frames:
            closes = frames[sym]["Close"].dropna().loc[:cutoff]
            if len(closes):
                benchmarks.append(dict(name=name, date=closes.index[-1].strftime("%Y-%m-%d"),
                                       close=round(float(closes.iloc[-1]),2),
                                       source="Gangtise" if sym in fb_meta else "Yahoo"))
    md = {"phase_clock":compute_phase_clock(raw_metrics,current_total=current_total,frames=frames),
          "sector_breadth":compute_sector_breadth(frames=frames,raw_metrics=raw_metrics,fb_meta=fb_meta),
          "cross_asset_stress":compute_cross_asset_stress(frames=frames,raw_metrics=raw_metrics,fb_meta=fb_meta),
          "benchmarks":benchmarks}
    obj = dict(ts=time.time(), updated_at=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),market_data=md)
    tmp = MODULES_CACHE_FILE.with_name(f".modules_cache.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False),encoding="utf-8")
    tmp.replace(MODULES_CACHE_FILE)
    return obj


def _background_market(metrics,total):
    global _retry_after
    try:
        _update_market(metrics,total)
    except Exception:
        _retry_after = time.monotonic()+60
        log.exception("美股扩展日线更新失败")
    finally:
        _refresh_lock.release()


def get_all_modules(raw_metrics: dict, current_total: float | None, market_date: str, force_refresh: bool = False) -> dict:
    obj = _read_module_cache()
    if current_total is None:
        # Market-wide readings have their own timestamp. A phase or analog needs a valid snapshot.
        cached = obj.get("market_data", {})
        return {k: cached[k] for k in ("sector_breadth", "cross_asset_stress", "benchmarks") if k in cached} | {
            "cached": True, "stale": True, "updated_at": obj.get("updated_at"), "updating": False,
        }
    stale = time.time()-obj.get("ts",0) >= MODULES_CACHE_TTL_SEC or "benchmarks" not in obj.get("market_data",{})
    if force_refresh:
        with _refresh_lock:
            try:
                obj = _update_market(raw_metrics,current_total)
                stale = False
            except Exception:
                log.exception("保留上次美股扩展日线")
                obj = _read_module_cache()
    elif stale and time.monotonic() >= _retry_after and _refresh_lock.acquire(blocking=False):
        threading.Thread(target=_background_market,args=(raw_metrics,current_total),daemon=True).start()
    return {**obj.get("market_data",{}), "cached":not force_refresh or stale,
            "updated_at":obj.get("updated_at"), "stale":stale, "updating":stale and _refresh_lock.locked(),
            "analog_matcher":compute_analog_matcher(raw_metrics,market_date=market_date),
            "catalyst_radar":compute_catalyst_radar(raw_metrics)}
