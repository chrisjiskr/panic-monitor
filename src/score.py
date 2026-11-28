"""恐慌打分 - 七维加权 + 分段线性插值 + 滞回防抖状态机 + BUY 确定度。
每个维度先通过分段线性插值映射到 0-100 子分（越恐慌越高，消除阈值边界跳变），
再按权重加权。缺失维度（API 失败）自动跳过，权重在剩余维度间归一。
"""
from __future__ import annotations

import math


LEVEL_RANK = {
    "CALM": 0,
    "WARNING": 1,
    "BUY": 2,
    "DOUBLEDOWN": 3,
}


def finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _interp_score(value: float, points: list[tuple[float, float]]) -> float | None:
    """分段线性插值。points = [(x0, y0), (x1, y1), ...] 按 x 升序。
    低于首点取首点分，高于末点取末点分，中间线性插值。
    """
    value = finite_number(value)
    if value is None:
        return None
    if value <= points[0][0]:
        return float(points[0][1])
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if value <= x1:
            t = (value - x0) / (x1 - x0)
            return float(y0 + t * (y1 - y0))
    return float(points[-1][1])


def score_vix(vix: float) -> float:
    return _interp_score(vix, [
        (15.0, 0.0),
        (20.0, 25.0),
        (25.0, 50.0),
        (30.0, 75.0),
        (40.0, 90.0),
        (50.0, 100.0),
    ])


def score_vix_term(ratio: float | None) -> float | None:
    """VIX / VIX3M 期限结构比值：
    <=0.85 正常升水 (0)；1.00 倒挂临界 (55)；1.10 明显倒挂 (80)；>=1.25 极端恐慌倒挂 (100)。
    """
    if ratio is None:
        return None
    return _interp_score(ratio, [
        (0.85, 0.0),
        (0.95, 30.0),
        (1.00, 55.0),
        (1.10, 80.0),
        (1.25, 100.0),
    ])


def score_drawdown(drawdown_pct: float) -> float:
    """SPY 52w 回撤（负数，如 -0.15 = -15%），越深越恐慌。"""
    abs_dd = abs(drawdown_pct)
    return _interp_score(abs_dd, [
        (0.05, 0.0),
        (0.10, 25.0),
        (0.15, 50.0),
        (0.20, 75.0),
        (0.30, 90.0),
        (0.45, 100.0),
    ])


def score_tech_drawdown(drawdown_pct: float | None) -> float | None:
    """SOXX / QQQ 52w 回撤（半导体波动更大，锚点比 SPY 放宽约 1.5 倍）。"""
    if drawdown_pct is None:
        return None
    abs_dd = abs(drawdown_pct)
    return _interp_score(abs_dd, [
        (0.08, 0.0),
        (0.15, 25.0),
        (0.22, 50.0),
        (0.30, 75.0),
        (0.40, 90.0),
        (0.55, 100.0),
    ])


def score_vvix(vvix: float | None) -> float | None:
    if vvix is None:
        return None
    return _interp_score(vvix, [
        (90.0, 0.0),
        (110.0, 25.0),
        (130.0, 50.0),
        (150.0, 75.0),
        (180.0, 100.0),
    ])


def score_hy_spread(hy: float | None, hy_20d_change: float | None = None) -> float | None:
    """高收益债信用利差动态打分：绝对水位与近 20 交易日扩张幅度取较高值。
    - 绝对水位：(2.8%→0, 3.8%→25, 4.8%→50, 6.5%→75, 9.0%→100)
    - 20 日扩张：(+0.20%→0, +0.50%→35, +0.90%→70, +1.50%→100)
    """
    hy = finite_number(hy)
    hy_20d_change = finite_number(hy_20d_change)
    if hy is None:
        return None
    level_score = _interp_score(float(hy), [
        (2.8, 0.0),
        (3.8, 25.0),
        (4.8, 50.0),
        (6.5, 75.0),
        (9.0, 100.0),
    ])
    if hy_20d_change is None:
        return level_score
    exp_score = _interp_score(float(hy_20d_change), [
        (0.20, 0.0),
        (0.50, 35.0),
        (0.90, 70.0),
        (1.50, 100.0),
    ])
    return max(level_score, exp_score)


def score_fear_greed(fg: dict | None) -> float | None:
    """F&G Index: 0=极度恐惧, 100=极度贪婪。我们要反转。"""
    value = finite_number(fg.get("score")) if isinstance(fg, dict) else None
    if value is None:
        return None
    inverted = 100.0 - value
    return _interp_score(inverted, [
        (30.0, 0.0),
        (50.0, 20.0),
        (60.0, 40.0),
        (70.0, 60.0),
        (80.0, 80.0),
        (95.0, 100.0),
    ])


def compute_panic_score(metrics: dict, weights: dict) -> dict:
    """加权汇总。返回 {total, breakdown, missing}。"""
    tech_dd = metrics.get("tech_drawdown")
    tech_dd_pct = tech_dd.get("drawdown_pct") if isinstance(tech_dd, dict) else tech_dd

    spy_dd = (metrics.get("drawdown") or {}).get("drawdown_pct")
    hy_change = finite_number(metrics.get("hy_spread_20d_change"))
    credit_score = score_hy_spread(metrics.get("hy_spread"), hy_change)
    archived_credit = finite_number(metrics.get("hy_archived_score"))
    if hy_change is None and credit_score is not None and archived_credit is not None and 0 <= archived_credit <= 100:
        credit_score = max(credit_score, archived_credit)
    breakdown = {
        "vix": (
            score_vix(metrics["vix"]) if metrics.get("vix") is not None else None,
            float(weights.get("vix", 0)),
        ),
        "vix_term": (
            score_vix_term(metrics.get("vix_term_ratio")),
            float(weights.get("vix_term", 0)),
        ),
        "drawdown": (
            score_drawdown(spy_dd) if spy_dd is not None else None,
            float(weights.get("drawdown", 0)),
        ),
        "tech_drawdown": (
            score_tech_drawdown(tech_dd_pct),
            float(weights.get("tech_drawdown", 0)),
        ),
        "vvix": (
            score_vvix(metrics.get("vvix")),
            float(weights.get("vvix", 0)),
        ),
        "hy_spread": (
            credit_score,
            float(weights.get("hy_spread", 0)),
        ),
        "fear_greed": (
            score_fear_greed(metrics.get("fear_greed")),
            float(weights.get("fear_greed", 0)),
        ),
    }

    # 只把配置了正权重的维度纳入计算和缺失判定
    active = {k: v for k, v in breakdown.items() if v[1] > 0}
    available = {k: v for k, v in active.items() if v[0] is not None}
    missing = [k for k, v in active.items() if v[0] is None]
    active_weight_sum = sum(w for _, w in active.values()) or 100.0
    total_weight = sum(w for _, w in available.values())
    weighted_sum = sum(s * w for s, w in available.values())
    total = weighted_sum / total_weight if total_weight else 0.0

    # 核心有效性门禁：必须具备 VIX 与 SPY 回撤，且有效权重覆盖率 >= 75%
    weight_coverage = total_weight / active_weight_sum
    critical_ok = (
        breakdown["vix"][0] is not None
        and breakdown["drawdown"][0] is not None
        and weight_coverage >= 0.75
    )
    proxy_total = round(total, 1) if total_weight else None
    if not critical_ok and total > 45.0:
        total = 45.0

    return {
        "total": round(total, 1),
        "proxy_total": proxy_total,
        "breakdown": {
            k: {"score": (None if s is None else round(s, 1)), "weight": w}
            for k, (s, w) in breakdown.items()
        },
        "missing": missing,
        "weight_coverage": round(weight_coverage, 3),
        "critical_ok": critical_ok,
    }


def trigger_level(total: float, thresholds: dict) -> str:
    if total >= thresholds.get("doubledown", 78):
        return "DOUBLEDOWN"
    if total >= thresholds.get("buy", 68):
        return "BUY"
    if total >= thresholds.get("warning", 58):
        return "WARNING"
    return "CALM"


def effective_level_with_hysteresis(
    total: float,
    prev_level: str | None,
    thresholds: dict,
) -> str:
    """带滞回缓冲区的等级状态机：
    升级按原阈值立即触发；降级必须跌破 (对应阈值 - hysteresis) 才下调，
    防止分数在临界点小幅震荡导致反复降级与重弹通知。
    """
    raw = trigger_level(total, thresholds)
    prev = (prev_level or "CALM").strip().upper()
    if prev not in LEVEL_RANK:
        return raw

    if LEVEL_RANK[raw] >= LEVEL_RANK[prev]:
        return raw

    h = float(thresholds.get("hysteresis", 5))
    dd_th = float(thresholds.get("doubledown", 78))
    buy_th = float(thresholds.get("buy", 68))
    warn_th = float(thresholds.get("warning", 58))

    if prev == "DOUBLEDOWN":
        if total >= dd_th - h:
            return "DOUBLEDOWN"
        if total >= buy_th - h:
            return "BUY"
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"

    if prev == "BUY":
        if total >= buy_th - h:
            return "BUY"
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"

    if prev == "WARNING":
        if total >= warn_th - h:
            return "WARNING"
        return "CALM"

    return "CALM"


def format_vix_momentum_hint(vix_change_pct: float | None) -> str:
    """根据 VIX 较昨日涨跌幅生成左侧/右侧节奏提示。"""
    if vix_change_pct is None:
        return "VIX 变化未知"
    pct = vix_change_pct * 100
    if pct >= 3.0:
        return f"VIX 上冲 {pct:+.1f}%，谨慎接飞刀"
    if pct <= -3.0:
        return f"VIX 回落 {pct:+.1f}%，左侧转右侧"
    return f"VIX 持平 {pct:+.1f}%"


def compute_buy_confidence(
    metrics: dict,
    score: dict,
    filters_result: dict,
    filters_cfg: dict,
) -> dict:
    """将 4 项入场过滤条件平滑合成为 0%-100% 的 BUY 确定度。

    权重：
      - 恐慌总分进度 35%（min_peak_score-20 → min_peak_score）
      - 连续达标天数 30%（0 → min_duration_days）
      - SPY 回撤进度 20%（min_spy_dd-6% → min_spy_dd）
      - VIX 恐慌进度 15%（min_vix-7 → min_vix）
    """
    min_score = float(filters_cfg.get("min_peak_score", 68))
    min_vix = float(filters_cfg.get("min_vix", 25))
    min_dd = float(filters_cfg.get("min_spy_drawdown", 0.10))
    n_req = max(1, int(filters_cfg.get("min_duration_days", 3)))

    p_score = _interp_score(float(score["total"]), [(max(0.0, min_score - 20.0), 0.0), (min_score, 100.0)])
    p_vix = _interp_score(float(metrics["vix"]), [(max(10.0, min_vix - 7.0), 0.0), (min_vix, 100.0)])
    abs_dd = abs(float(metrics["drawdown"]["drawdown_pct"]))
    p_dd = _interp_score(abs_dd, [(max(0.0, min_dd - 0.06), 0.0), (min_dd, 100.0)])

    dur_str = str(filters_result.get("duration", {}).get("value", "0/3"))
    try:
        cur_days = int(dur_str.split("/")[0])
    except Exception:
        cur_days = 0
    p_dur = min(100.0, (cur_days / n_req) * 100.0)

    conf = 0.35 * p_score + 0.30 * p_dur + 0.20 * p_dd + 0.15 * p_vix
    if filters_result.get("all_pass"):
        conf = 100.0

    gaps = []
    if not filters_result.get("peak_score", {}).get("ok"):
        gaps.append(f"总分差{min_score - float(score['total']):.1f}")
    if not filters_result.get("vix", {}).get("ok"):
        gaps.append(f"VIX未达{min_vix:.0f}")
    if not filters_result.get("spy_drawdown", {}).get("ok"):
        gaps.append(f"SPY回撤未达{min_dd*100:.0f}%")
    if not filters_result.get("duration", {}).get("ok"):
        gaps.append(f"连续天数{dur_str}")

    return {
        "confidence": round(conf, 1),
        "parts": {
            "score": round(p_score, 1),
            "duration": round(p_dur, 1),
            "spy_drawdown": round(p_dd, 1),
            "vix": round(p_vix, 1),
        },
        "gap_summary": "全部达标" if not gaps else "差: " + " / ".join(gaps),
    }


def _single_score_probs(s: float, thresholds: dict) -> tuple[float, float, float, float]:
    """分段线性连续概率核（各节点严格非负且求和恒等于 100%）：
    - s <= 25:       (100,  0,  0,  0) -> 100% CALM
    - s = warn_th:   ( 50, 50,  0,  0) -> 警戒线精确对应 50% CALM / 50% 恐慌分界
    - s = mid_wp:    ( 15, 70, 15,  0) -> WARNING 区间中心峰值
    - s = panic_th:  (  0, 50, 50,  0) -> BUY(PANIC) 线精确对应 WARNING/PANIC 50%/50%
    - s = mid_pe:    (  0, 15, 70, 15) -> PANIC 区间中心峰值
    - s = ext_th:    (  0,  0, 50, 50) -> DOUBLEDOWN(EXTREME) 线精确对应 PANIC/EXTREME 50%/50%
    - s >= ext_ceil: (  0,  0,  0,100) -> 100% EXTREME
    """
    warn_th = float(thresholds.get("warning", 58))
    panic_th = float(thresholds.get("buy", 68))
    ext_th = float(thresholds.get("doubledown", 78))
    calm_floor = min(25.0, warn_th - 10.0)
    mid_wp = 0.5 * (warn_th + panic_th)
    mid_pe = 0.5 * (panic_th + ext_th)
    ext_ceil = max(ext_th + 14.0, 92.0)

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
    """最大余额法取整，保证整数百分比严格相加等于 100%。"""
    floors = [int(v) for v in vals]
    rem = 100 - sum(floors)
    order = sorted(range(len(vals)), key=lambda i: vals[i] - floors[i], reverse=True)
    for i in order[:max(0, rem)]:
        floors[i] += 1
    return floors


def compute_regime_distribution(
    total: float,
    thresholds: dict,
    breakdown: dict | None = None,
    anchor_weight: float = 0.70,
) -> dict:
    """一致性平滑恐慌概率分布（严格相加为 100%，消除 CALM 区间双峰撕裂）。"""
    weighted_contributions: dict[str, dict] = {}
    if breakdown:
        avail = {
            k: v for k, v in breakdown.items()
            if v.get("score") is not None and float(v.get("weight", 0)) > 0
        }
    else:
        avail = {}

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

        warn_th = float(thresholds.get("warning", 58))
        if float(total) < warn_th:
            w += e + 0.5 * p
            p *= 0.5
            e = 0.0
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

    calm = round(c, 1)
    warning = round(w, 1)
    panic = round(p, 1)
    extreme = round(e, 1)

    c_i, w_i, p_i, e_i = _round_sum_100([c, w, p, e])
    panic_total_i = 100 - c_i
    binary_summary = f"{c_i}% CALM / {panic_total_i}% 恐慌"

    parts = [
        ("CALM", c_i),
        ("WARNING", w_i),
        ("PANIC", p_i),
        ("EXTREME", e_i),
    ]
    active = [f"{val}% {name}" for name, val in parts if val > 0]
    summary = " / ".join(active) if active else "100% CALM"

    return {
        "calm": calm,
        "warning": warning,
        "panic": panic,
        "extreme": extreme,
        "panic_total": round(100.0 - calm, 1),
        "binary_summary": binary_summary,
        "summary": summary,
        "contributions": weighted_contributions,
    }
