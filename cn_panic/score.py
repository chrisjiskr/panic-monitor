"""A 股双引擎打分模块：
  - 引擎 A [急跌踩踏]：七维分段线性插值（含 IM 期指年化贴水率与宽基期权隐波）
  - 引擎 B [地量绝望]：四维分段线性插值（带地量分位分级门禁 + 8 年回测磨底确认度）
  - 一致性四态平滑概率分布：锚定总分消除双峰撕裂，二元与四态概率严格求和为 100%
"""
from __future__ import annotations

from cn_panic.confirmation import finite_value

LEVEL_RANK = {
    "CALM": 0,
    "WARNING": 1,
    "PANIC": 2,
    "EXTREME": 3,
}


def _interp_score(value: float, points: list[tuple[float, float]]) -> float:
    if value <= points[0][0]:
        return float(points[0][1])
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if value <= x1:
            t = (value - x0) / (x1 - x0)
            return float(y0 + t * (y1 - y0))
    return float(points[-1][1])


def score_qvix(qvix: float | None) -> float | None:
    qvix = finite_value(qvix)
    if qvix is None:
        return None
    return _interp_score(float(qvix), [
        (15.0, 0.0),
        (20.0, 25.0),
        (24.0, 50.0),
        (32.0, 80.0),
        (45.0, 100.0),
    ])


def score_im_basis(basis_ann_pct: float | None) -> float | None:
    """中证 1000 股指期货（IM）主力活跃合约年化基差率（%，贴水为负数，如 -20.7 表示年化贴水 20.7%）。
    常态对冲/分红贴水约 -6% ~ -9%（0分）；雪球集中敲入与负 Gamma 踩踏时贴水急剧走阔至 -20% ~ -35%+。
    """
    basis_ann_pct = finite_value(basis_ann_pct)
    if basis_ann_pct is None:
        return None
    discount = max(0.0, -float(basis_ann_pct))
    return _interp_score(discount, [
        (8.0, 0.0),     # 年化贴水 <= 8%：常态基差
        (12.0, 25.0),   # 年化贴水 12%：对冲盘偏紧
        (16.0, 50.0),   # 年化贴水 16%：显著贴水走阔
        (22.0, 80.0),   # 年化贴水 22%：雪球敲入区对冲抛压沉重
        (30.0, 100.0),  # 年化贴水 >= 30%：2024-02 级极端基差踩踏
    ])


def score_hs300_dd(drawdown_pct: float | None) -> float | None:
    drawdown_pct = finite_value(drawdown_pct)
    if drawdown_pct is None:
        return None
    return _interp_score(abs(float(drawdown_pct)), [
        (0.06, 0.0),
        (0.12, 30.0),
        (0.16, 50.0),
        (0.24, 80.0),
        (0.38, 100.0),
    ])


def score_zz1000_dd(drawdown_pct: float | None) -> float | None:
    drawdown_pct = finite_value(drawdown_pct)
    if drawdown_pct is None:
        return None
    return _interp_score(abs(float(drawdown_pct)), [
        (0.10, 0.0),
        (0.18, 30.0),
        (0.22, 50.0),
        (0.32, 80.0),
        (0.48, 100.0),
    ])


def score_new_low_pct(pct: float | None) -> float | None:
    """全 A 创 60 日新低股票占比（如 0.12 表示 12%）。"""
    pct = finite_value(pct)
    if pct is None:
        return None
    return _interp_score(float(pct), [
        (0.02, 0.0),
        (0.08, 30.0),
        (0.12, 50.0),
        (0.25, 80.0),
        (0.45, 100.0),
    ])


def score_sse_pcr(pcr: float | None) -> float | None:
    """上交所期权认沽/认购成交量比（PCR 越高代表避险/恐慌抛压越重）。"""
    pcr = finite_value(pcr)
    if pcr is None:
        return None
    return _interp_score(float(pcr), [
        (0.70, 0.0),
        (0.85, 25.0),
        (0.95, 50.0),
        (1.15, 80.0),
        (1.40, 100.0),
    ])


def score_erp(erp_pct: float | None) -> float | None:
    """股债性价比（%，如 6.09 表示 6.09%），越高越具底部极端便宜特征。"""
    erp_pct = finite_value(erp_pct)
    if erp_pct is None:
        return None
    return _interp_score(float(erp_pct), [
        (3.5, 0.0),
        (4.5, 25.0),
        (5.2, 50.0),
        (6.2, 80.0),
        (7.2, 100.0),
    ])


def compute_cn_panic_score(metrics: dict, weights: dict) -> dict:
    hs300_dd = metrics.get("hs300", {}).get("drawdown_pct") if isinstance(metrics.get("hs300"), dict) else metrics.get("hs300_dd")
    zz1000_dd = metrics.get("zz1000", {}).get("drawdown_pct") if isinstance(metrics.get("zz1000"), dict) else metrics.get("zz1000_dd")

    if finite_value(metrics.get("qvix")) is not None:
        vol_val = metrics.get("qvix")
        vol_source: str | None = metrics.get("qvix_source") or "QVIX"
    elif finite_value(metrics.get("rv20")) is not None:
        vol_val = metrics.get("rv20")
        vol_source = "RV20"
    else:
        vol_val = None
        vol_source = None

    im_basis = (
        metrics.get("im_basis", {}).get("basis_ann_pct")
        if isinstance(metrics.get("im_basis"), dict)
        else metrics.get("im_basis_ann_pct")
    )

    s_vol = score_qvix(vol_val)
    s_zz1000 = score_zz1000_dd(zz1000_dd)

    breakdown = {
        "zz1000_dd": (s_zz1000, float(weights.get("zz1000_dd", 0))),
        "qvix": (s_vol, float(weights.get("qvix", 0))),
        "im_basis": (score_im_basis(im_basis), float(weights.get("im_basis", 0))),
        "sse_pcr": (score_sse_pcr(metrics.get("sse_pcr")), float(weights.get("sse_pcr", 0))),
        "hs300_dd": (score_hs300_dd(hs300_dd), float(weights.get("hs300_dd", 0))),
        "new_low_pct": (score_new_low_pct(metrics.get("new_low_pct")), float(weights.get("new_low_pct", 0))),
        "erp": (score_erp(metrics.get("erp")), float(weights.get("erp", 0))),
    }

    active = {k: v for k, v in breakdown.items() if v[1] > 0}
    available = {k: v for k, v in active.items() if v[0] is not None}
    missing = [k for k, v in active.items() if v[0] is None]
    total_weight = sum(w for _, w in available.values()) or 1.0
    total = sum(s * w for s, w in available.values()) / total_weight if available else 0.0

    # 硬门禁：缺少核心维度（中证 1000 回撤或任何波动率源）时强制封顶 40.0 (CALM)
    critical_ok = (s_zz1000 is not None) and (s_vol is not None)
    capped_missing_core = not critical_ok
    if capped_missing_core and total > 40.0:
        total = 40.0

    return {
        "total": round(total, 1),
        "breakdown": {
            k: {"score": (None if s is None else round(s, 1)), "weight": w}
            for k, (s, w) in breakdown.items()
        },
        "missing": missing,
        "vol_source": vol_source,
        "capped_missing_core": capped_missing_core,
        "critical_ok": critical_ok,
    }


def trigger_level(total: float, thresholds: dict) -> str:
    if total >= thresholds.get("extreme", 74):
        return "EXTREME"
    if total >= thresholds.get("panic", 62):
        return "PANIC"
    if total >= thresholds.get("warning", 55):
        return "WARNING"
    return "CALM"


def effective_level_with_hysteresis(total: float, prev_level: str | None, thresholds: dict) -> str:
    raw = trigger_level(total, thresholds)
    prev = (prev_level or "CALM").strip().upper()
    if prev not in LEVEL_RANK or LEVEL_RANK[raw] >= LEVEL_RANK[prev]:
        return raw

    h = float(thresholds.get("hysteresis", 5))
    ext_th = float(thresholds.get("extreme", 74))
    panic_th = float(thresholds.get("panic", 62))
    warn_th = float(thresholds.get("warning", 55))

    if prev == "EXTREME":
        if total >= ext_th - h:
            return "EXTREME"
        if total >= panic_th - h:
            return "PANIC"
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"
    if prev == "PANIC":
        if total >= panic_th - h:
            return "PANIC"
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"
    if prev == "WARNING":
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"
    return "CALM"


def despair_effective_level(metrics: dict, score: dict, previous: str | None, thresholds: dict) -> str:
    """Apply the intraday despair caps to both the score and the carried-forward grade."""
    if not score["critical_ok"]:
        return "UNKNOWN"
    if score["capped_mild_vol"] or score["capped_not_bear"]:
        level = trigger_level(score["total"], thresholds)
    else:
        level = effective_level_with_hysteresis(score["total"], previous, thresholds)
    volume = finite_value(metrics.get("vol_drought_pctile"))
    if volume is not None and volume > 35:
        return "CALM"
    if volume is not None and volume > 20 and level in {"PANIC", "EXTREME"}:
        return "WARNING"
    return level


def _single_score_probs(s: float, thresholds: dict) -> tuple[float, float, float, float]:
    """分段线性连续概率核（各节点严格非负且求和恒等于 100%）：
    - s <= 25:        (100,  0,  0,  0) -> 100% CALM
    - s = warn_th:    ( 50, 50,  0,  0) -> 警戒线精确对应 50% CALM / 50% 恐慌分界
    - s = mid_wp:     ( 15, 70, 15,  0) -> WARNING 区间中心峰值
    - s = panic_th:   (  0, 50, 50,  0) -> PANIC 线精确对应 WARNING/PANIC 50%/50%
    - s = mid_pe:     (  0, 15, 70, 15) -> PANIC 区间中心峰值
    - s = ext_th:     (  0,  0, 50, 50) -> EXTREME 线精确对应 PANIC/EXTREME 50%/50%
    - s >= ext_ceil:  (  0,  0,  0,100) -> 100% EXTREME
    """
    warn_th = float(thresholds.get("warning", 55))
    panic_th = float(thresholds.get("panic", 62))
    ext_th = float(thresholds.get("extreme", 74))
    calm_floor = min(25.0, warn_th - 10.0)
    mid_wp = 0.5 * (warn_th + panic_th)
    mid_pe = 0.5 * (panic_th + ext_th)
    ext_ceil = max(ext_th + 14.0, 90.0)

    knots: list[tuple[float, tuple[float, float, float, float]]] = [
        (calm_floor, (100.0, 0.0, 0.0, 0.0)),
        (warn_th, (50.0, 50.0, 0.0, 0.0)),
        (mid_wp, (15.0, 70.0, 15.0, 0.0)),
        (panic_th, (0.0, 50.0, 50.0, 0.0)),
        (mid_pe, (0.0, 15.0, 70.0, 15.0)),
        (ext_th, (0.0, 0.0, 50.0, 50.0)),
        (ext_ceil, (0.0, 0.0, 0.0, 100.0)),
    ]

    val = float(s)
    if val <= knots[0][0]:
        return knots[0][1]
    for (x0, v0), (x1, v1) in zip(knots, knots[1:]):
        if val <= x1:
            t = (val - x0) / max(1e-6, x1 - x0)
            return (
                v0[0] + t * (v1[0] - v0[0]),
                v0[1] + t * (v1[1] - v0[1]),
                v0[2] + t * (v1[2] - v0[2]),
                v0[3] + t * (v1[3] - v0[3]),
            )
    return knots[-1][1]


def _round_sum_100(vals: list[float]) -> list[int]:
    floors = [int(v) for v in vals]
    rem = 100 - sum(floors)
    order = sorted(range(len(vals)), key=lambda i: vals[i] - floors[i], reverse=True)
    for i in order[:max(0, rem)]:
        floors[i] += 1
    return floors


def compute_regime_distribution(
    total: float | None,
    thresholds: dict,
    breakdown: dict | None = None,
    anchor_weight: float = 0.70,
) -> dict:
    """一致性平滑四态概率分布（凸组合严格求和为 100%）：
    - 保留各子因子独立加权投票明细（contributions）；
    - 将总分连续核（70% 权重）与子因子加权投票（30% 权重）做凸组合融合，
      并在 total < warning 时将越级跳入 EXTREME 的离散票平滑回收到 WARNING，
      彻底消除“总分 CALM 却报 58% EXTREME、中间 0% WARNING”的双峰撕裂假象。
    """
    if total is None:
        return {"calm": None, "warning": None, "panic": None, "extreme": None, "panic_total": None,
                "summary": "核心数据不足", "binary_summary": "待有效数据", "contributions": {}}

    weighted_contributions: dict[str, dict] = {}
    avail = {
        k: v for k, v in (breakdown or {}).items()
        if v.get("score") is not None and float(v.get("weight", 0)) > 0
    }

    c_anchor, w_anchor, p_anchor, e_anchor = _single_score_probs(total, thresholds)

    if avail:
        tw = sum(float(v["weight"]) for v in avail.values()) or 1.0
        cv = wv = pv = ev = 0.0
        for k, v in avail.items():
            s = float(v["score"])
            wt = float(v["weight"])
            eff_w = wt / tw
            ci, wi, pi, ei = _single_score_probs(s, thresholds)
            cv += ci * eff_w
            wv += wi * eff_w
            pv += pi * eff_w
            ev += ei * eff_w
            weighted_contributions[k] = {
                "score": round(s, 1),
                "weight": round(wt, 1),
                "eff_weight_pct": round(eff_w * 100.0, 1),
                "weighted_points": round(s * eff_w, 2),
                "max_points": round(eff_w * 100.0, 1),
                "panic_prob": round(100.0 - ci, 1),
            }

        a = min(1.0, max(0.0, float(anchor_weight)))
        c = a * c_anchor + (1.0 - a) * cv
        w = a * w_anchor + (1.0 - a) * wv
        p = a * p_anchor + (1.0 - a) * pv
        e = a * e_anchor + (1.0 - a) * ev

        # 协同一致性约束：当总分处于 CALM 区间（< warning）时，把跨两级孤立投给 EXTREME/PANIC 的尾巴平滑折回 WARNING
        warn_th = float(thresholds.get("warning", 55))
        if float(total) < warn_th:
            w += e + 0.5 * p
            p *= 0.5
            e = 0.0
            # 确保 total < warn_th 时二元 CALM 概率 >= 51%（与 CALM 等级严格自洽）
            if c < 51.0:
                shift = min(w + p, 51.0 - c)
                c += shift
                if w >= shift:
                    w -= shift
                else:
                    rem_s = shift - w
                    w = 0.0
                    p = max(0.0, p - rem_s)
    else:
        c, w, p, e = c_anchor, w_anchor, p_anchor, e_anchor

    c_i, w_i, p_i, e_i = _round_sum_100([c, w, p, e])
    binary_summary = f"{c_i}% CALM / {100 - c_i}% 恐慌"
    active = [f"{val}% {name}" for name, val in [("CALM", c_i), ("WARNING", w_i), ("PANIC", p_i), ("EXTREME", e_i)] if val > 0]

    return {
        "calm": round(c, 1),
        "warning": round(w, 1),
        "panic": round(p, 1),
        "extreme": round(e, 1),
        "panic_total": round(100.0 - c, 1),
        "binary_summary": binary_summary,
        "summary": " / ".join(active) if active else "100% CALM",
        "contributions": weighted_contributions,
    }


def compute_cn_panic_confidence(metrics: dict, score: dict, filters_result: dict, filters_cfg: dict) -> dict:
    if not score.get("critical_ok", True):
        return {"confidence": None, "gap_summary": "核心数据不足，等待中证1000回撤及有效波动率"}
    min_score = float(filters_cfg.get("min_peak_score", 62))
    min_qvix = float(filters_cfg.get("min_qvix", 24.0))
    min_dd = float(filters_cfg.get("min_zz1000_drawdown", filters_cfg.get("min_hs300_drawdown", 0.25)))
    n_req = max(1, int(filters_cfg.get("min_duration_days", 3)))

    p_score = _interp_score(float(score["total"]), [(max(0.0, min_score - 20.0), 0.0), (min_score, 100.0)])
    vol_val = filters_result["qvix"]["value"]
    p_qvix = _interp_score(float(vol_val), [(max(10.0, min_qvix - 7.0), 0.0), (min_qvix, 100.0)]) if vol_val is not None else 0.0
    zz_dd = filters_result["zz1000_drawdown"]["value"]
    p_dd = _interp_score(abs(float(zz_dd)), [(max(0.0, min_dd - 0.10), 0.0), (min_dd, 100.0)]) if zz_dd is not None else 0.0

    dur_str = str(filters_result.get("duration", {}).get("value", "0/3"))
    try:
        cur_days = int(dur_str.split("/")[0])
    except Exception:
        cur_days = 0
    p_dur = min(100.0, (cur_days / n_req) * 100.0)

    conf = 0.35 * p_score + 0.30 * p_dur + 0.20 * p_dd + 0.15 * p_qvix
    if filters_result.get("all_pass") and score.get("critical_ok", True):
        conf = 100.0

    gaps = []
    if not filters_result.get("peak_score", {}).get("ok"):
        gaps.append(f"总分差{min_score - float(score['total']):.1f}")
    if not filters_result.get("qvix", {}).get("ok"):
        vol_tag = "波动率(RV20)" if score.get("vol_source") == "RV20" else "QVIX"
        gaps.append(f"{vol_tag}未达{min_qvix:.0f}")
    if not filters_result.get("zz1000_drawdown", {}).get("ok"):
        gaps.append(f"中证1000回撤未达{min_dd*100:.0f}%")
    if not filters_result.get("duration", {}).get("ok"):
        pending = filters_result["duration"].get("pending")
        gaps.append(f"连续天数{dur_str}" + (f"（{pending}）" if pending else ""))

    return {
        "confidence": min(round(conf, 1), 99.9) if gaps else round(conf, 1),
        "gap_summary": "全部达标" if not gaps else "差: " + " / ".join(gaps),
    }


def format_qvix_momentum_hint(
    qvix_change_pct: float | None,
    rv20: float | None = None,
    vol_source: str | None = None,
    qvix_val: float | None = None,
    im_basis_ann_pct: float | None = None,
) -> str:
    parts: list[str] = []
    if qvix_change_pct is not None:
        pct = qvix_change_pct * 100
        q_str = f" {float(qvix_val):.1f}" if qvix_val is not None else ""
        if pct >= 3.0:
            parts.append(f"QVIX{q_str} 上冲{pct:+.1f}%")
        elif pct <= -3.0:
            parts.append(f"QVIX{q_str} 回落{pct:+.1f}%")
        else:
            parts.append(f"QVIX{q_str} ({pct:+.1f}%)")
    elif qvix_val is not None:
        parts.append(f"QVIX {float(qvix_val):.1f}")
    elif vol_source == "RV20" and rv20 is not None:
        parts.append(f"RV20代理 {float(rv20):.1f}%")
    else:
        parts.append("QVIX未知")

    if im_basis_ann_pct is not None:
        parts.append(f"IM年化基差{float(im_basis_ann_pct):+.1f}%")
    return " | ".join(parts)


# ============================================================
# 引擎 B：[地量绝望] 磨底打分（专抓 2018-12 / 2022-10 / 2024-09 低波动缩量阴跌底）
# ============================================================
def score_vol_drought(pctile: float | None) -> float | None:
    """近 5 日均量在过去 1 年中的分位（0-100，越小越地量）。"""
    pctile = finite_value(pctile)
    if pctile is None:
        return None
    inv = 100.0 - float(pctile)  # 5% 分位 -> 95
    return _interp_score(inv, [
        (50.0, 0.0),    # >= 50% 分位：成交正常
        (75.0, 50.0),   # 25% 分位：明显缩量
        (90.0, 85.0),   # 10% 分位：显著地量
        (96.0, 100.0),  # <= 4% 分位：极致地量
    ])


def score_low_vol_compression(vol: float | None) -> float | None:
    """波动率压缩程度（跌麻了、无人割肉：实现波动率/隐波越低分越高）。"""
    vol = finite_value(vol)
    if vol is None:
        return None
    inv = 40.0 - float(vol)
    return _interp_score(inv, [
        (14.0, 0.0),    # vol >= 26: 高波动急跌，不属于低波动磨底
        (20.0, 40.0),   # vol = 20
        (24.0, 75.0),   # vol = 16: 低波动磨底
        (27.0, 100.0),  # vol <= 13: 极度低波动绝望区
    ])


def compute_cn_despair_score(metrics: dict, weights: dict) -> dict:
    """计算引擎 B [地量绝望] 得分与明细（8 年历史回测校准）：
    - 硬门禁 1（数据完整）：缺 vol_drought_pctile、两指数回撤均缺失或有效维度 < 2 -> 强制封顶 40.0 (CALM)，critical_ok=False。
    - 安全门 2（深度回撤）：沪深 300 回撤 < 12% 且中证 1000 回撤 < 20% -> 封顶 40.0 (CALM)，杜绝牛市高位缩量误报。
    - 安全门 3（地量真实性）：
        * 近 5 日均量分位 > 35%（量能充沛）-> 封顶 48.0 (CALM)；
        * 近 5 日均量分位 20% ~ 35%（仅温和缩量，未进 <=20% 地量区）-> 封顶 60.0 (WARNING)，禁止越级升入 PANIC/EXTREME。
    """
    hs300_dd = metrics.get("hs300", {}).get("drawdown_pct") if isinstance(metrics.get("hs300"), dict) else metrics.get("hs300_dd")
    zz1000_dd = metrics.get("zz1000", {}).get("drawdown_pct") if isinstance(metrics.get("zz1000"), dict) else metrics.get("zz1000_dd")

    hs300_dd = finite_value(hs300_dd)
    zz1000_dd = finite_value(zz1000_dd)
    s_hs = score_hs300_dd(hs300_dd)
    s_zz = score_zz1000_dd(zz1000_dd)
    deep_dd_vals = [x for x in (s_hs, s_zz) if x is not None]
    s_deep_dd = max(deep_dd_vals) if deep_dd_vals else None

    # 低波动压缩优先考察 20 日实现波动率 RV20（反映现货真实振幅枯竭），缺失时回退 qvix
    vol_val = metrics.get("rv20") if finite_value(metrics.get("rv20")) is not None else metrics.get("qvix")
    vd_pct = metrics.get("vol_drought_pctile")
    s_vol_drought = score_vol_drought(vd_pct)

    breakdown = {
        "vol_drought": (s_vol_drought, float(weights.get("vol_drought", 0))),
        "deep_dd": (s_deep_dd, float(weights.get("deep_dd", 0))),
        "erp": (score_erp(metrics.get("erp")), float(weights.get("erp", 0))),
        "low_vol": (score_low_vol_compression(vol_val), float(weights.get("low_vol", 0))),
    }

    active = {k: v for k, v in breakdown.items() if v[1] > 0}
    available = {k: v for k, v in active.items() if v[0] is not None}
    missing = [k for k, v in active.items() if v[0] is None]
    total_weight = sum(w for _, w in available.values()) or 1.0
    total = sum(s * w for s, w in available.values()) / total_weight if available else 0.0

    # 任一指数证实深跌即可。若唯一可用的指数未达标，另一指数缺失，深跌门槛仍未知。
    in_bear_zone = (
        (hs300_dd is not None and abs(hs300_dd) >= 0.12)
        or (zz1000_dd is not None and abs(zz1000_dd) >= 0.20)
    )
    drawdown_known = in_bear_zone or (hs300_dd is not None and zz1000_dd is not None)
    critical_ok = s_vol_drought is not None and drawdown_known and len(available) >= 2
    capped_missing_core = not critical_ok
    if capped_missing_core and total > 40.0:
        total = 40.0

    # 安全门 2：必须是深度下跌后的缩量，非深跌区最高只给 40 分
    capped_not_bear = False
    if not in_bear_zone and total > 40.0:
        total = 40.0
        capped_not_bear = True

    # 安全门 3：量能分位未进 <=20% 地量区时，限制最高等级为 WARNING (60.0) 或 CALM (48.0)
    capped_mild_vol = False
    if critical_ok and in_bear_zone and vd_pct is not None:
        vd_f = float(vd_pct)
        if vd_f > 35.0 and total > 48.0:
            total = 48.0
            capped_mild_vol = True
        elif vd_f > 20.0 and total > 60.0:
            total = 60.0
            capped_mild_vol = True

    return {
        "total": round(total, 1),
        "breakdown": {
            k: {"score": (None if s is None else round(s, 1)), "weight": w}
            for k, (s, w) in breakdown.items()
        },
        "missing": missing,
        "capped_not_bear": capped_not_bear,
        "capped_mild_vol": capped_mild_vol,
        "capped_missing_core": capped_missing_core,
        "critical_ok": critical_ok,
    }


def compute_cn_despair_confidence(
    metrics: dict,
    despair: dict,
    despair_filters_res: dict,
    despair_filters_cfg: dict,
) -> dict:
    """引擎 B [地量绝望] 0%-100% 磨底确认度（8 年回测四条件平滑合成）。"""
    if not despair.get("critical_ok", True):
        return {"confidence": None, "gap_summary": "核心数据不足，等待有效量能与回撤"}
    min_score = float(despair_filters_cfg.get("min_peak_score", 66))
    max_vp = float(despair_filters_cfg.get("max_vol_drought_pctile", 18.0))
    min_erp = float(despair_filters_cfg.get("min_erp", 5.6))
    n_req = max(1, int(despair_filters_cfg.get("min_duration_days", 3)))

    p_score = _interp_score(float(despair["total"]), [(max(0.0, min_score - 20.0), 0.0), (min_score, 100.0)])

    vd_pct = metrics.get("vol_drought_pctile")
    p_vd = (
        _interp_score(45.0 - float(vd_pct), [(0.0, 0.0), (45.0 - max_vp, 100.0)])
        if vd_pct is not None
        else 0.0
    )

    erp_v = finite_value(metrics.get("erp"))
    p_erp = _interp_score(float(erp_v), [(max(3.5, min_erp - 1.4), 0.0), (min_erp, 100.0)]) if erp_v is not None else 0.0

    dur_str = str(despair_filters_res.get("duration", {}).get("value", f"0/{n_req}"))
    try:
        cur_days = int(dur_str.split("/")[0])
    except Exception:
        cur_days = 0
    p_dur = min(100.0, (cur_days / n_req) * 100.0)

    conf = 0.35 * p_score + 0.30 * p_vd + 0.20 * p_dur + 0.15 * p_erp
    if despair_filters_res.get("all_pass") and despair.get("critical_ok", True):
        conf = 100.0

    gaps = []
    if not despair_filters_res.get("peak_score", {}).get("ok"):
        gaps.append(f"总分差{min_score - float(despair['total']):.1f}")
    if not despair_filters_res.get("vol_drought", {}).get("ok"):
        if vd_pct is not None:
            gaps.append(f"量能{float(vd_pct):.0f}%未进{max_vp:.0f}%地量区")
        else:
            gaps.append("量能分位未知")
    if not despair_filters_res.get("erp", {}).get("ok"):
        gaps.append("ERP未知" if erp_v is None else f"ERP未达{min_erp:.1f}%")
    if not despair_filters_res.get("duration", {}).get("ok"):
        pending = despair_filters_res["duration"].get("pending")
        gaps.append(f"连续天数{dur_str}" + (f"（{pending}）" if pending else ""))

    return {
        "confidence": min(round(conf, 1), 99.9) if gaps else round(conf, 1),
        "gap_summary": "全部达标" if not gaps else "差: " + " / ".join(gaps),
    }
