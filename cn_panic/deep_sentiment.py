"""A 股深度情绪引擎：双向人性钟摆、虚拟散户镜像、6 大权重压舱石补跌雷达与 28 日催化日历。

设计原则：
  - 纯客观监测，绝不输出买卖、仓位或金额建议；
  - 独立模块，绝不修改 cn_panic/score.py、confirmation.py、rounds.py 或推送逻辑；
  - 非阻塞磁盘缓存（stale-while-revalidate，20 分钟 TTL），确保公网代理 8 秒超时内毫秒级响应；
  - 严格覆盖率与完整回看期校验：数据不足不误判、不覆盖上次有效缓存。
"""
from __future__ import annotations

import calendar
import json
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from cn_panic.confirmation import finite_value, is_session
from cn_panic.data import session_on_or_after
from cn_panic.round_feed import last_close

log = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
CACHE_FILE = ROOT / "data" / ".cn_deep_sentiment_cache.json"
CACHE_TTL_SEC = 1200  # 20 分钟缓存
FETCH_TIMEOUT = 6

# A 股 6 大权重压舱石：(腾讯代码, 展示代码, 简称, 是否核心避风港锚)
CN_FORTRESS_LEADERS = (
    ("sh510880", "510880", "红利ETF", True),
    ("sh510050", "510050", "上证50", False),
    ("sh600519", "600519", "贵州茅台", False),
    ("sh601398", "601398", "工商银行", False),
    ("sz300750", "300750", "宁德时代", False),
    ("sh600036", "600036", "招商银行", False),
)
CN_BENCHMARKS = (
    ("sh000300", "HS300", "沪深300"),
    ("sh000852", "ZZ1000", "中证1000"),
)

_REFRESH_LOCK = threading.Lock()
_REFRESH_IN_FLIGHT = False


def _clamp(v: float, lo: float = -100.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, float(v)))


def _interp(val: float, pts: list[tuple[float, float]]) -> float:
    if val <= pts[0][0]:
        return float(pts[0][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if val <= x1:
            t = (val - x0) / (x1 - x0) if x1 != x0 else 0.0
            return float(y0 + t * (y1 - y0))
    return float(pts[-1][1])


def _fetch_tencent_daily(code: str, count: int = 340) -> pd.Series | None:
    """从腾讯免费日 K 接口拉取前复权收盘价序列（指数自动回退 day 键）。"""
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{count},qfq"
    try:
        resp = requests.get(
            url,
            timeout=FETCH_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        node = (payload.get("data") or {}).get(code) or {}
        rows = node.get("qfqday") or node.get("day") or []
        if not rows:
            return None
        dates, closes = [], []
        for r in rows:
            if not isinstance(r, list) or len(r) < 3:
                continue
            d_str = str(r[0]).strip()
            c_val = finite_value(r[2])
            if len(d_str) == 10 and c_val is not None and c_val > 0:
                dates.append(d_str)
                closes.append(c_val)
        if len(closes) < 20:
            return None
        s = pd.Series(closes, index=dates, dtype=float)
        return s[~s.index.duplicated(keep="last")].sort_index()
    except Exception as exc:
        log.debug("Tencent kline failed for %s: %s", code, exc)
        return None


def _fetch_yf_daily(tc_code: str) -> pd.Series | None:
    """Yahoo Finance 备用日线拉取（仅在腾讯接口失败时触发）。"""
    try:
        import yfinance as yf
    except Exception:
        return None
    suffix = ".SS" if tc_code.startswith("sh") else ".SZ"
    ticker = tc_code[2:] + suffix
    try:
        df = yf.download(ticker, period="2y", interval="1d", progress=False, auto_adjust=True)
        if df is None or df.empty:
            return None
        close = df["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
        close = close.dropna()
        if len(close) < 20:
            return None
        close.index = [idx.strftime("%Y-%m-%d") for idx in close.index]
        return close[~close.index.duplicated(keep="last")].sort_index()
    except Exception as exc:
        log.debug("yfinance fallback failed for %s: %s", tc_code, exc)
        return None


def fetch_cn_daily_map(codes: list[str] | None = None) -> dict[str, pd.Series]:
    """批量拉取 A 股压舱石与基准指数日线收盘价。"""
    targets = codes or [c for c, *_ in CN_FORTRESS_LEADERS] + [c for c, *_ in CN_BENCHMARKS]
    out: dict[str, pd.Series] = {}
    for code in targets:
        s = _fetch_tencent_daily(code)
        if s is None or len(s) < 252 + 59:
            fb = _fetch_yf_daily(code)
            if fb is not None and len(fb) > (len(s) if s is not None else 0):
                s = fb
        if s is not None and len(s) >= 20:
            out[code] = s
    return out


def compute_cn_resonance_layer(series_map: dict[str, pd.Series]) -> dict[str, Any]:
    """计算 A 股 6 大权重压舱石补跌雷达、3 阶段共振状态与近 60 日三线回撤曲线。"""
    leaders = []
    returns_20d: dict[str, pd.Series] = {}
    broken_count = 0
    below_ma200_count = 0
    div_dd_pct: float | None = None

    def drawdown(series: pd.Series | None) -> float | None:
        if series is None or len(series) < 252:
            return None
        window = pd.to_numeric(series.iloc[-252:], errors="coerce")
        if not (np.isfinite(window) & (window > 0)).all():
            return None
        return round((float(window.iloc[-1]) / float(window.max()) - 1) * 100, 2)

    hs300 = series_map.get("sh000300")
    zz1000 = series_map.get("sh000852")
    hs300_dd = drawdown(hs300)
    zz1000_dd = drawdown(zz1000)
    benchmark_aligned = (hs300_dd is not None and zz1000_dd is not None
                         and hs300.index[-1] == zz1000.index[-1])
    for tc_code, sym, name, is_anchor in CN_FORTRESS_LEADERS:
        s = series_map.get(tc_code)
        dd_pct = drawdown(s)
        if dd_pct is None or (benchmark_aligned and s.index[-1] != hs300.index[-1]):
            continue
        last = float(s.iloc[-1])
        ma200 = float(s.iloc[-200:].mean())
        below_ma200 = last < ma200
        vs_ma200_pct = round((last / ma200 - 1.0) * 100.0, 1)
        broken = dd_pct <= -12.0 or below_ma200
        if broken:
            broken_count += 1
        if below_ma200 is True:
            below_ma200_count += 1
        if is_anchor:
            div_dd_pct = dd_pct

        ret = s.pct_change().dropna().iloc[-20:]
        if len(ret) >= 15 and float(ret.std()) > 0:
            returns_20d[sym] = ret

        leaders.append({
            "code": tc_code,
            "symbol": sym,
            "name": name,
            "is_anchor": is_anchor,
            "last": round(last, 2),
            "dd_52w_pct": dd_pct,
            "below_ma200": below_ma200,
            "vs_ma200_pct": vs_ma200_pct,
            "broken": broken,
        })

    if len(leaders) < 4 or not benchmark_aligned:
        return {
            "insufficient_data": True,
            "coverage": len(leaders),
            "total_leaders": len(CN_FORTRESS_LEADERS),
            "stage": 0,
            "stage_tag": "权重数据待同步",
            "leaders": leaders,
            "resonance_curve_60d": [],
        }

    # 20 日巨头平均相关性
    avg_corr_20d: float | None = None
    if len(returns_20d) >= 3:
        df_ret = pd.DataFrame(returns_20d).dropna()
        if len(df_ret) >= 12:
            valid_cols = [c for c in df_ret.columns if float(df_ret[c].std()) > 1e-12]
            if len(valid_cols) >= 3:
                corr = df_ret[valid_cols].corr().values
                n = len(valid_cols)
                off_diag = [float(corr[i, j]) for i in range(n) for j in range(i + 1, n) if math.isfinite(corr[i, j])]
                if off_diag:
                    avg_corr_20d = round(sum(off_diag) / len(off_diag), 2)

    div_gap = round(zz1000_dd - hs300_dd, 2)

    # 3 阶段共振分类
    if (hs300_dd is not None and hs300_dd <= -12.0) and (
        broken_count >= 4 or (div_dd_pct is not None and div_dd_pct <= -10.0 and broken_count >= 3)
    ):
        stage, stage_tag = 3, "阶段 03 · 大小盘全面共振出清"
        summary = f"沪深300（{hs300_dd:.1f}%）与 {broken_count}/{len(leaders)} 压舱石同步破位，进入全市场无差别出清。"
    elif broken_count >= 3 or ((hs300_dd is not None and hs300_dd <= -10.0) and broken_count >= 2):
        stage, stage_tag = 2, "阶段 02 · 权重松动传导期"
        summary = f"{broken_count}/{len(leaders)} 压舱石转弱破位，调整正从小盘向核心权重与沪深300传导。"
    elif (zz1000_dd is not None and zz1000_dd <= -12.0) or (div_gap is not None and div_gap <= -8.0):
        stage, stage_tag = 1, "阶段 01 · 分化背离（小盘单边承压）"
        summary = f"中证1000（{zz1000_dd:.1f}%）显著弱于沪深300（{hs300_dd:.1f}%），红利/权重端仅 {broken_count}/{len(leaders)} 破位。"
    else:
        stage, stage_tag = 0, "阶段 00 · 常态平稳"
        summary = f"沪深300 与中证1000 均未触发深跌门槛，压舱石破位 {broken_count}/{len(leaders)}。"

    # 近 60 交易日三线（沪深300 / 红利ETF / 中证1000）52w 回撤共振曲线
    curve: list[dict[str, Any]] = []
    s_hs = series_map.get("sh000300")
    s_zz = series_map.get("sh000852")
    s_div = series_map.get("sh510880")
    if s_hs is not None and s_zz is not None and s_div is not None:
        df = pd.DataFrame({"hs300": s_hs, "div": s_div, "zz1000": s_zz})
        df = df.where(np.isfinite(df) & (df > 0))
        dd_df = (df / df.rolling(252, min_periods=252).max() - 1.0) * 100.0
        for dt_idx, r in dd_df.dropna().tail(60).iterrows():
            curve.append({
                "date": str(dt_idx),
                "hs300_dd": round(float(r["hs300"]), 2),
                "div_dd": round(float(r["div"]), 2),
                "zz1000_dd": round(float(r["zz1000"]), 2),
            })

    return {
        "insufficient_data": False,
        "as_of": str(hs300.index[-1]),
        "coverage": len(leaders),
        "total_leaders": len(CN_FORTRESS_LEADERS),
        "broken_count": broken_count,
        "below_ma200_count": below_ma200_count,
        "hs300_dd_pct": hs300_dd,
        "zz1000_dd_pct": zz1000_dd,
        "div_dd_pct": div_dd_pct,
        "divergence_gap_pct": div_gap,
        "avg_corr_20d": avg_corr_20d,
        "stage": stage,
        "stage_tag": stage_tag,
        "summary": summary,
        "leaders": leaders,
        "resonance_curve_60d": curve,
    }


def compute_cn_human_pendulum(
    row: dict[str, Any],
    engines: dict[str, Any] | None = None,
    resonance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算 A 股双向人性钟摆（-100 极致绝望 ~ +100 极致亢奋）与虚拟散户镜像。

    完全基于已采集的实时指标与可选压舱石缓存纯内存计算（<1ms），零网络阻塞。
    """
    zz_dd = finite_value(row.get("zz1000_dd"))
    hs_dd = finite_value(row.get("hs300_dd"))
    qvix = finite_value(row.get("qvix"))
    rv20 = finite_value(row.get("rv20"))
    vol = qvix if qvix is not None else rv20
    im_basis = finite_value(row.get("im_basis_ann_pct"))
    pcr = finite_value(row.get("sse_pcr"))
    erp = finite_value(row.get("erp"))
    vol_pctile = finite_value(row.get("vol_drought_pctile"))
    new_low = finite_value(row.get("new_low_pct"))

    # 盘中两端回撤同时决定杠杆代理、波动方向、痛感与大小盘分化。
    # 日线雷达计算的是距收盘峰值的回撤，不能替代缺失的盘中指数读数。
    if zz_dd is None or hs_dd is None or not (-1 < zz_dd <= 0 and -1 < hs_dd <= 0) or (pcr is None and vol is None):
        return {
            "insufficient_data": True,
            "pendulum_score": None,
            "zone_tag": "行情待同步",
        }

    zz_dd_pct, hs_dd_pct = zz_dd * 100.0, hs_dd * 100.0
    radar = resonance if resonance and not resonance.get("insufficient_data") else {}
    div_dd_pct = finite_value(radar.get("div_dd_pct"))
    broken_cnt = radar.get("broken_count")
    total_leaders = radar.get("coverage") or radar.get("total_leaders") or len(CN_FORTRESS_LEADERS)

    # 1) 杠杆与基差偏向（-100 雪球敲入深度贴水 ~ +100 贴水收窄/升水亢奋）
    if im_basis is not None:
        dim_basis = _interp(im_basis, [(-28.0, -95.0), (-20.0, -75.0), (-14.0, -40.0), (-8.0, 0.0), (-3.0, 45.0), (2.0, 85.0)])
    else:
        dim_basis = _interp(abs(zz_dd_pct), [(4.0, 45.0), (12.0, 0.0), (24.0, -55.0), (38.0, -90.0)])

    # 2) 期权保命 / 暴富情绪（高 PCR + 高波=恐慌保命；低 PCR=买 Call 追涨）
    opt_parts = []
    if pcr is not None:
        opt_parts.append(_interp(pcr, [(0.62, 80.0), (0.78, 35.0), (0.92, 0.0), (1.12, -55.0), (1.35, -90.0)]))
    if vol is not None:
        # 波动率偏高时需结合回撤方向区分「恐慌急杀」与「放量逼空」
        if zz_dd_pct <= -12.0:
            opt_parts.append(_interp(vol, [(14.0, 15.0), (20.0, -15.0), (28.0, -60.0), (40.0, -92.0)]))
        else:
            opt_parts.append(_interp(vol, [(13.0, -10.0), (18.0, 20.0), (26.0, 55.0), (35.0, 75.0)]))
    dim_options = sum(opt_parts) / len(opt_parts) if opt_parts else 0.0

    # 3) 踏空 / 量能痛感（地量+新低=绝望磨底；高量能分位+低回撤=放量踏空追高）
    flow_parts = []
    if vol_pctile is not None:
        flow_parts.append(_interp(vol_pctile, [(5.0, -90.0), (18.0, -60.0), (45.0, 0.0), (75.0, 55.0), (92.0, 90.0)]))
    if new_low is not None:
        flow_parts.append(_interp(new_low * 100.0, [(1.0, 45.0), (5.0, 5.0), (15.0, -50.0), (35.0, -92.0)]))
    if zz_dd_pct is not None:
        flow_parts.append(_interp(abs(zz_dd_pct), [(4.0, 60.0), (12.0, 10.0), (22.0, -45.0), (36.0, -90.0)]))
    dim_flow = sum(flow_parts) / len(flow_parts) if flow_parts else 0.0

    # 4) 权重与估值锚（高 ERP + 权重破位=绝望低估；低 ERP + 压舱石完好=蓝筹自满）
    val_parts = []
    if erp is not None:
        val_parts.append(_interp(erp, [(3.2, 80.0), (4.5, 35.0), (5.3, 0.0), (6.2, -55.0), (7.2, -90.0)]))
    if hs_dd_pct is not None:
        val_parts.append(_interp(abs(hs_dd_pct), [(3.0, 65.0), (10.0, 10.0), (18.0, -45.0), (30.0, -90.0)]))
    if broken_cnt is not None:
        intact_ratio = 1.0 - (broken_cnt / max(1, total_leaders))
        val_parts.append(_interp(intact_ratio, [(0.15, -80.0), (0.50, -15.0), (0.83, 45.0), (1.0, 72.0)]))
    dim_weight = sum(val_parts) / len(val_parts) if val_parts else 0.0

    pendulum_score = round(_clamp(0.25 * dim_basis + 0.25 * dim_options + 0.30 * dim_flow + 0.20 * dim_weight), 1)

    # 双点拆解：小盘中证1000端 vs 大盘红利权重端
    smallcap_pendulum = round(_clamp(0.45 * dim_basis + 0.55 * dim_flow), 1)
    weight_pendulum = round(_clamp(dim_weight), 1)
    split_gap = weight_pendulum - smallcap_pendulum

    if pendulum_score <= -55:
        zone_tag = "极致绝望区"
    elif pendulum_score <= -22:
        zone_tag = "恐慌磨底区"
    elif pendulum_score < 22:
        zone_tag = "震荡分歧区"
    elif pendulum_score < 55:
        zone_tag = "乐观升温区"
    else:
        zone_tag = "极致亢奋区"

    if split_gap >= 35 and smallcap_pendulum <= -25:
        inflection_tag = "结构撕裂：小盘承压 vs 权重护盘"
        inflection_tone = "warning"
    elif pendulum_score <= -55:
        inflection_tag = "双向极值：绝望出清区"
        inflection_tone = "calm"
    elif pendulum_score >= 55:
        inflection_tag = "双向极值：亢奋过热区"
        inflection_tone = "panic"
    elif pendulum_score <= -22:
        inflection_tag = "左侧承压：磨底观察中"
        inflection_tone = "warning"
    elif pendulum_score >= 22:
        inflection_tag = "右侧升温：防踏空追高"
        inflection_tone = "warning"
    else:
        inflection_tag = "多空均衡：无极端拐点"
        inflection_tone = "proxy"

    # 四维散户心理压力（0-100%）
    pain = round(_clamp(
        _interp(abs(zz_dd_pct), [(4.0, 8.0), (14.0, 40.0), (24.0, 75.0), (36.0, 98.0)]) * 0.65
        + _interp(abs(hs_dd_pct), [(3.0, 5.0), (12.0, 40.0), (22.0, 80.0), (32.0, 98.0)]) * 0.35,
        0.0, 100.0,
    ), 1)

    whipsaw = round(_clamp(
        _interp(vol or 18.0, [(12.0, 18.0), (20.0, 48.0), (28.0, 78.0), (38.0, 95.0)]) * 0.55
        + _interp(abs(split_gap), [(10.0, 15.0), (30.0, 55.0), (55.0, 92.0)]) * 0.45,
        0.0, 100.0,
    ), 1)

    # 双源踏空焦虑：牛市放量追涨 FOMO + 权重抗跌/反弹踏空焦虑
    bull_fomo = 0.0
    if vol_pctile is not None and vol_pctile >= 55.0:
        bull_fomo += _interp(vol_pctile, [(55.0, 12.0), (75.0, 48.0), (92.0, 78.0)])
    if pcr is not None and pcr <= 0.85:
        bull_fomo += _interp(pcr, [(0.62, 28.0), (0.75, 16.0), (0.85, 0.0)])
    if zz_dd_pct > -8.0:
        bull_fomo += 18.0

    defensive_fomo = 0.0
    if broken_cnt is not None and broken_cnt <= 2 and (div_dd_pct is not None and div_dd_pct > -6.0):
        defensive_fomo += 30.0
    if split_gap >= 25:
        defensive_fomo += _interp(split_gap, [(25.0, 12.0), (50.0, 28.0)])
    if (vol_pctile is not None and 25.0 <= vol_pctile <= 65.0) and (hs_dd_pct is not None and hs_dd_pct > -10.0):
        defensive_fomo += 16.0

    fomo = round(_clamp(bull_fomo + defensive_fomo, 0.0, 100.0), 1)

    # 地量麻木 / 亢奋催眠度
    if pendulum_score < 0:
        numbness = round(_clamp(
            _interp(vol_pctile if vol_pctile is not None else 40.0, [(5.0, 92.0), (18.0, 72.0), (45.0, 32.0), (75.0, 10.0)]) * 0.6
            + _interp(erp if erp is not None else 5.0, [(4.2, 15.0), (5.5, 50.0), (6.8, 88.0)]) * 0.4,
            0.0, 100.0,
        ), 1)
        fourth_label = "地量麻木度"
    else:
        numbness = round(_clamp(_interp(pendulum_score, [(0.0, 22.0), (35.0, 58.0), (75.0, 94.0)]), 0.0, 100.0), 1)
        fourth_label = "叙事催眠度"

    def _tone(v: float) -> str:
        return "panic" if v >= 70 else "warn" if v >= 45 else "calm"

    # 散户心理标签、1 句精简独白与 2 个紧凑陷阱标签
    if pendulum_score <= -55:
        cycle_label = "绝望割肉"
        monologue = f"「中证1000 回撤 {abs(zz_dd_pct):.1f}%、成交冷清，越看账户越想彻底清仓离场。」"
        traps = ["在极致缩量与高 ERP 底部割肉", "把短期流动性踩踏当成永久基本面崩塌"]
        mech_tag = "雪球基差贴水 + 筹码深度出清" if (im_basis is not None and im_basis <= -16.0) else "地量惜售磨底 + 长线资金承接"
    elif split_gap >= 35 and smallcap_pendulum <= -25:
        cycle_label = "撕裂内耗"
        monologue = f"「小盘跌了 {abs(zz_dd_pct):.1f}% 天天洗盘，红利和权重几乎没跌，割小追大又怕两边挨打。」"
        traps = ["割低位小盘、追高位红利权重", "怕踏空反弹，在缩量拉锯中频繁换仓"]
        mech_tag = "权重红利托底 + 大小盘结构撕裂"
    elif pendulum_score <= -22:
        cycle_label = "磨底煎熬"
        monologue = "「跌下去又拉起来，拉完又阴跌缩量，既怕再破新低又怕卖在起涨前夜。」"
        traps = ["无量反抽时冲动追高", "阴跌磨底失去耐心在修复前夜离场"]
        mech_tag = "量化高波洗盘 + 存量博弈磨底"
    elif pendulum_score >= 55:
        cycle_label = "踏空追涨"
        monologue = "「放量涨停刷屏，再不上车就彻底踏空牛市了，回调就是送钱。」"
        traps = ["在高成交额分位与低 ERP 处追高加杠杆", "忽视权重滞涨与期权过热信号"]
        mech_tag = "放量情绪升温 + 杠杆资金派发窗口"
    elif fomo >= 50:
        cycle_label = "踏空焦虑"
        monologue = "「大盘和权重稳步走强、成交温和放大，手里的现金越拿越慌，总想追热点。」"
        traps = ["因踏空焦虑追买高位情绪票", "忽视指数回撤与基差保护垫"]
        mech_tag = "权重稳步抬升 + 踏空资金轮动"
    else:
        cycle_label = "理性分歧"
        monologue = "「涨跌都不极端，多空各有道理，看多怕套、看空怕踏空。」"
        traps = ["在无明显赔率区频繁折腾", "把常规震荡当成单边大趋势"]
        mech_tag = "多空均衡博弈"

    hs_str = f"{hs_dd_pct:.1f}%" if hs_dd_pct is not None else "--"
    div_str = f"{div_dd_pct:.1f}%" if div_dd_pct is not None else "--"
    weight_note = (
        f"权重/红利端：沪深300 {hs_str}、红利ETF {div_str}（压舱石破位 {broken_cnt}/{total_leaders}）。"
        if broken_cnt is not None
        else f"大盘端：沪深300 52w 回撤 {hs_str}，ERP {erp:.2f}%。" if erp is not None
        else f"大盘端：沪深300 52w 回撤 {hs_str}。"
    )

    return {
        "insufficient_data": False,
        "pendulum_score": pendulum_score,
        "smallcap_pendulum": smallcap_pendulum,
        "weight_pendulum": weight_pendulum,
        "zone_tag": zone_tag,
        "inflection_tag": inflection_tag,
        "inflection_tone": inflection_tone,
        "dimensions": [
            {"key": "basis", "label": "杠杆与基差偏向", "score": round(dim_basis, 1)},
            {"key": "options", "label": "期权保命 / 暴富", "score": round(dim_options, 1)},
            {"key": "flow", "label": "踏空 / 量能痛感", "score": round(dim_flow, 1)},
            {"key": "weight", "label": "权重与估值锚", "score": round(dim_weight, 1)},
        ],
        "persona": {
            "cycle_label": cycle_label,
            "monologue": monologue,
            "traps": traps,
            "weight_holder_view": weight_note,
            "pressures": [
                {"key": "pain", "label": "账面痛感", "score": pain, "tone": _tone(pain)},
                {"key": "whipsaw", "label": "患得患失内耗", "score": whipsaw, "tone": _tone(whipsaw)},
                {"key": "fomo", "label": "踏空焦虑", "score": fomo, "tone": _tone(fomo)},
                {"key": "numbness", "label": fourth_label, "score": numbness, "tone": _tone(numbness)},
            ],
        },
        "wall_street": {
            "mechanism_tag": mech_tag,
        },
    }


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first_wd, _ = calendar.monthrange(year, month)
    offset = (weekday - first_wd) % 7
    return date(year, month, 1 + offset + (n - 1) * 7)


def compute_cn_catalyst_calendar(today: date | None = None) -> dict[str, Any]:
    """计算未来 28 天 A 股核心宏观与交割催化日历（纯规则零网络调用）。"""
    ref = today or datetime.now(CN_TZ).date()
    end = ref + timedelta(days=28)
    events: list[dict[str, Any]] = []

    months = {(ref.year, ref.month)}
    nxt = (ref.replace(day=1) + timedelta(days=32)).replace(day=1)
    months.add((nxt.year, nxt.month))

    for y, m in sorted(months):
        # 1) 中金所股指期货（IF/IC/IM）交割日：每月第 3 个周五
        fut_d = session_on_or_after(_nth_weekday(y, m, 4, 3))
        events.append({"date": fut_d, "title": "股指期货交割日 (IF/IC/IM)", "category": "衍生品交割", "impact": "high"})
        # 2) 上交所 ETF 期权到期日：每月第 4 个周三
        opt_d = session_on_or_after(_nth_weekday(y, m, 2, 4))
        events.append({"date": opt_d, "title": "50/300ETF 期权到期日", "category": "衍生品交割", "impact": "high"})
        # 3) LPR 报价日：每月 20 日（遇休市顺延）
        lpr_d = session_on_or_after(date(y, m, 20))
        events.append({"date": lpr_d, "title": "中国 LPR 利率报价", "category": "货币政策", "impact": "medium"})
        # 4) 官方制造业 PMI：每月最后一天
        last_dom = calendar.monthrange(y, m)[1]
        pmi_d = date(y, m, last_dom)
        events.append({"date": pmi_d, "title": "官方制造业 PMI 公布", "category": "宏观数据", "impact": "medium"})
        # 5) 财报/业绩预告窗口
        if m in (1, 4, 8, 10):
            rep_d = date(y, m, min(28, last_dom))
            label = {1: "年报业绩预告截止", 4: "年报与一季报收官", 8: "中报披露收官", 10: "三季报披露收官"}[m]
            events.append({"date": rep_d, "title": label, "category": "财报窗口", "impact": "high"})

    upcoming = []
    for ev in sorted((ev for ev in events if ev["date"] is not None), key=lambda x: x["date"]):
        d_left = (ev["date"] - ref).days
        if 0 <= d_left <= 28:
            cd = "今天" if d_left == 0 else "明天" if d_left == 1 else f"{d_left} 天后"
            upcoming.append({
                "date": ev["date"].isoformat(),
                "title": ev["title"],
                "category": ev["category"],
                "impact": ev["impact"],
                "days_left": d_left,
                "countdown": cd,
            })

    imminent = next((e for e in upcoming if e["days_left"] <= 3 and e["impact"] == "high"), None)
    return {
        "as_of": ref.isoformat(),
        "imminent": imminent,
        "events": upcoming[:8],
    }


def _load_disk_cache(cache_path: Path) -> dict[str, Any] | None:
    def invalid_literal(raw):
        raise ValueError(f"non-finite cache value: {raw}")

    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"), parse_constant=invalid_literal)
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    stamp = finite_value(data.get("ts"))
    res = data.get("cn_resonance")
    if stamp is None or stamp <= 0 or not isinstance(res, dict):
        return None
    if type(res.get("stage")) is not int or res["stage"] not in range(4):
        return None

    def numeric(value: object) -> bool:
        return type(value) in (int, float) and math.isfinite(value)

    if not isinstance(res.get("leaders"), list) or not all(
        isinstance(leader, dict) and numeric(leader.get("dd_52w_pct")) and isinstance(leader.get("symbol"), str)
        for leader in res["leaders"]
    ):
        return None
    if res.get("insufficient_data") is not False:
        return None
    coverage = res.get("coverage")
    if type(coverage) is not int or not 4 <= coverage <= len(CN_FORTRESS_LEADERS) or len(res["leaders"]) != coverage:
        return None
    if type(res.get("broken_count")) is not int or not 0 <= res["broken_count"] <= coverage:
        return None
    for key in ("hs300_dd_pct", "zz1000_dd_pct"):
        pct = res.get(key)
        if not numeric(pct) or not -100 < pct <= 0:
            return None
    if not isinstance(res.get("resonance_curve_60d"), list) or not all(
        isinstance(point, dict) and isinstance(point.get("date"), str)
        and all(numeric(point.get(key)) for key in ("hs300_dd", "zz1000_dd", "div_dd"))
        for point in res["resonance_curve_60d"]
    ):
        return None
    return data


def _radar_current(radar: dict | None, now: datetime) -> bool:
    if not radar or radar.get("insufficient_data"):
        return False
    # Legacy caches dated the curve instead of the radar itself.
    curve = radar.get("resonance_curve_60d") or []
    stamp = radar.get("as_of") or (curve[-1]["date"] if curve else None)
    try:
        day = date.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    return day == last_close(now) or (day == now.date() and is_session(day) is True)


def _save_disk_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache_path)
    except OSError as exc:
        log.warning("Failed to save CN deep sentiment cache: %s", exc)


def refresh_cn_resonance_cache(cache_path: Path = CACHE_FILE) -> dict[str, Any]:
    """同步拉取压舱石日线并更新磁盘缓存（数据不足时绝不覆盖上次有效缓存）。"""
    series_map = fetch_cn_daily_map()
    res = compute_cn_resonance_layer(series_map)
    now = datetime.now(CN_TZ)
    if not _radar_current(res, now):
        existing = _load_disk_cache(cache_path)
        if existing and not (existing.get("cn_resonance") or {}).get("insufficient_data"):
            return {**existing, "stale": True, "updating": False}
        return {"updated_at": now.isoformat(), "ts": time.time(), "cn_resonance": res, "stale": True, "updating": False}

    payload = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "ts": time.time(),
        "cn_resonance": res,
        "stale": False,
        "updating": False,
    }
    _save_disk_cache(cache_path, payload)
    return payload


def _trigger_bg_refresh(cache_path: Path) -> None:
    global _REFRESH_IN_FLIGHT
    with _REFRESH_LOCK:
        if _REFRESH_IN_FLIGHT:
            return
        _REFRESH_IN_FLIGHT = True

    def _worker() -> None:
        global _REFRESH_IN_FLIGHT
        try:
            refresh_cn_resonance_cache(cache_path)
        except Exception as exc:
            log.warning("Background CN resonance refresh failed: %s", exc)
        finally:
            with _REFRESH_LOCK:
                _REFRESH_IN_FLIGHT = False

    threading.Thread(target=_worker, name="cn-deep-sentiment-refresh", daemon=True).start()


def compute_cn_intraday_pulse(rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """检测盘中 IM 基差暴力逆转与宽基急拉逼空脉冲（纯内存分析当日分钟序列，零网络调用）。"""
    if not rows or len(rows) < 2:
        return {"active": False, "level": "none", "tag": "盘中平稳"}

    # Only the continuous run of the latest known contract is comparable.
    contract = rows[-1].get("im_contract")
    basis_vals = []
    if contract and finite_value(rows[-1].get("im_basis_ann_pct")) is not None:
        for row in reversed(rows):
            if row.get("im_contract") != contract:
                break
            value = finite_value(row.get("im_basis_ann_pct"))
            if value is not None:
                basis_vals.append(value)
        basis_vals.reverse()
    hs_dds = [v for r in rows if (v := finite_value(r.get("hs300_dd"))) is not None and -0.95 < v <= 0.0]
    zz_dds = [v for r in rows if (v := finite_value(r.get("zz1000_dd"))) is not None and -0.95 < v <= 0.0]

    basis_min = min(basis_vals) if basis_vals else None
    basis_now = basis_vals[-1] if basis_vals else None
    basis_swing = round(basis_now - basis_min, 2) if (basis_min is not None and basis_now is not None) else None
    flipped_premium = bool(basis_min is not None and basis_now is not None and basis_min <= -8.0 and basis_now >= 0.0)

    hs_rebound = round(((1.0 + hs_dds[-1]) / (1.0 + min(hs_dds)) - 1.0) * 100.0, 2) if len(hs_dds) >= 2 and finite_value(rows[-1].get("hs300_dd")) == hs_dds[-1] else None
    zz_rebound = round(((1.0 + zz_dds[-1]) / (1.0 + min(zz_dds)) - 1.0) * 100.0, 2) if len(zz_dds) >= 2 and finite_value(rows[-1].get("zz1000_dd")) == zz_dds[-1] else None

    is_squeeze = (
        (basis_swing is not None and basis_swing >= 12.0 and (flipped_premium or (zz_rebound or 0.0) >= 2.5))
        or (zz_rebound is not None and zz_rebound >= 3.5)
        or (hs_rebound is not None and hs_rebound >= 2.2)
    )
    is_rebound = (
        (basis_swing is not None and basis_swing >= 6.0)
        or (zz_rebound is not None and zz_rebound >= 1.8)
        or (hs_rebound is not None and hs_rebound >= 1.2)
    )

    if is_squeeze:
        level, tag = "squeeze", "盘中逼空脉冲 · 基差暴力逆转" if flipped_premium else "盘中逼空脉冲"
    elif is_rebound:
        level, tag = "rebound", "盘中急拉异动 · 基差收窄" if (basis_swing or 0) >= 6.0 else "盘中宽基急拉异动"
    else:
        return {
            "active": False,
            "level": "none",
            "tag": "盘中平稳",
            "basis_min": basis_min,
            "basis_now": basis_now,
            "basis_swing": basis_swing,
            "hs300_rebound_pct": hs_rebound,
            "zz1000_rebound_pct": zz_rebound,
        }

    parts = []
    if basis_min is not None and basis_now is not None and basis_swing is not None and basis_swing >= 4.0:
        flip_txt = "并转升水" if flipped_premium else ""
        parts.append(f"IM 年化基差由盘中低点 {basis_min:+.1f}% 拉升至 {basis_now:+.1f}%（+{basis_swing:.1f}pt{flip_txt}）")
    idx_parts = []
    if zz_rebound is not None and zz_rebound >= 0.5:
        idx_parts.append(f"中证1000 较日内低点 +{zz_rebound:.1f}%")
    if hs_rebound is not None and hs_rebound >= 0.5:
        idx_parts.append(f"沪深300 +{hs_rebound:.1f}%")
    if idx_parts:
        parts.append("，".join(idx_parts))

    return {
        "active": True,
        "level": level,
        "tag": tag,
        "summary": "；".join(parts) + "。" if parts else tag,
        "basis_min": basis_min,
        "basis_now": basis_now,
        "basis_swing": basis_swing,
        "flipped_premium": flipped_premium,
        "hs300_rebound_pct": hs_rebound,
        "zz1000_rebound_pct": zz_rebound,
    }


def evaluate_cn_overheat(
    row: dict[str, Any],
    resonance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """评估 A 股右侧「亢奋过热」状态（放量高分位 + 紧贴新高 + 估值偏贵/期货升水/期权偏热）。"""
    vol_pctile = finite_value(row.get("vol_drought_pctile"))
    hs_dd = finite_value(row.get("hs300_dd"))
    zz_dd = finite_value(row.get("zz1000_dd"))
    erp = finite_value(row.get("erp"))
    im_basis = finite_value(row.get("im_basis_ann_pct"))
    pcr = finite_value(row.get("sse_pcr"))

    if vol_pctile is None or hs_dd is None:
        return {
            "active": False,
            "level": "UNKNOWN",
            "hit_count": 0,
            "total_checks": 4,
            "checks": [],
            "summary": "成交量分位或沪深 300 回撤缺失，暂不判定过热状态。",
        }

    checks = [
        {"key": "vol_surge", "label": "放量过热 (成交量分位 >= 88%)", "ok": vol_pctile >= 88.0, "value": f"{vol_pctile:.0f}%"},
        {"key": "near_high", "label": "大盘紧贴新高 (沪深300回撤 >= -5%)", "ok": hs_dd >= -0.05, "value": f"{hs_dd * 100:.1f}%"},
        {
            "key": "val_or_basis",
            "label": "低保护垫或升水亢奋 (ERP <= 4.3% 或 IM 升水 >= 0%)",
            "ok": (erp is not None and erp <= 4.3) or (im_basis is not None and im_basis >= 0.0),
            "value": f"ERP {erp:.2f}%" if erp is not None else (f"IM {im_basis:+.1f}%" if im_basis is not None else "缺"),
        },
        {
            "key": "pcr_or_smallcap",
            "label": "看涨拥挤或小盘新高 (PCR <= 0.72 或 中证1000回撤 >= -5%)",
            "ok": (pcr is not None and pcr <= 0.72) or (zz_dd is not None and zz_dd >= -0.05),
            "value": f"PCR {pcr:.2f}" if pcr is not None else (f"1000 {zz_dd * 100:.1f}%" if zz_dd is not None else "缺"),
        },
    ]
    hits = sum(1 for c in checks if c["ok"])
    if hits >= 3:
        level, active = "OVERHEAT", True
        summary = f"触发 {hits}/4 项 A 股亢奋过热特征（量能分位 {vol_pctile:.0f}% · 沪深300 {hs_dd * 100:.1f}%），注意情绪过热。"
    elif hits == 2:
        level, active = "ELEVATED", False
        summary = f"满足 {hits}/4 项偏热特征，交投偏活跃但未达极端过热。"
    else:
        level, active = "CALM", False
        summary = f"仅满足 {hits}/4 项偏热特征，无右侧过热警报。"

    return {
        "active": active,
        "level": level,
        "hit_count": hits,
        "total_checks": len(checks),
        "checks": checks,
        "summary": summary,
    }


def get_cn_deep_sentiment(
    row: dict[str, Any],
    engines: dict[str, Any] | None = None,
    *,
    intraday_rows: list[dict[str, Any]] | None = None,
    data_dir: Path | None = None,
    now: datetime | None = None,
    allow_bg_refresh: bool = False,
) -> dict[str, Any]:
    """返回 A 股深度情绪快照（人性钟摆 + 压舱石共振 + 28 日催化 + 盘中脉冲异动 + 右侧过热）。

    - 严格非阻塞：仅读本地缓存并在 allow_bg_refresh=True 且过期时后台刷新；
    - 绝不向单元测试传入的 tmp_path 写入任何文件。
    """
    cache_path = (Path(data_dir) / ".cn_deep_sentiment_cache.json") if data_dir is not None else CACHE_FILE
    cached = _load_disk_cache(cache_path)
    current = now or datetime.now(CN_TZ)
    age = current.timestamp() - float(cached["ts"]) if cached else math.inf
    expired = not 0 <= age < CACHE_TTL_SEC
    resonance = (cached or {}).get("cn_resonance")
    stale = expired or bool((cached or {}).get("stale")) or not _radar_current(resonance, current)
    updating = False

    if allow_bg_refresh and stale:
        _trigger_bg_refresh(cache_path)
        updating = True

    ref_day = current.date()
    pendulum = compute_cn_human_pendulum(row, engines, None if stale else resonance)
    catalysts = compute_cn_catalyst_calendar(ref_day)
    intraday_pulse = compute_cn_intraday_pulse(intraday_rows)
    overheat = evaluate_cn_overheat(row, None if stale else resonance)
    try:
        from cn_panic.chips_macro import get_cn_chips_macro

        chips_macro = get_cn_chips_macro(data_dir=data_dir, allow_bg_refresh=allow_bg_refresh)
    except Exception:
        chips_macro = None

    return {
        "updated_at": (cached or {}).get("updated_at"),
        "stale": stale,
        "updating": updating or _REFRESH_IN_FLIGHT,
        "human_pendulum": pendulum,
        "cn_resonance": resonance,
        "catalysts": catalysts,
        "intraday_pulse": intraday_pulse,
        "overheat": overheat,
        "chips_macro": chips_macro,
    }
