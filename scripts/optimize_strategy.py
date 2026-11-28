"""策略优化 - 跑参数 grid，对比不同过滤 + 持有期 + strike 组合。

跑 4 个维度的网格：
  1. min_peak_score    50/70/75/80/85
  2. min_duration      1/3/5 天
  3. min_drawdown      -5%/-10%/-15%
  4. hold_days         365/540/730
  5. strike (otm_pct)  -15%/-10%/-5%/0/+5/+10
"""
from __future__ import annotations

import math
import sys
from itertools import product
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bsm_call(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if T <= 0:
        return max(S - K, 0.0)
    if sigma <= 0:
        return max(S - K * math.exp(-r * T), 0.0)
    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma * sigma / 2) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    return S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)


def filter_events(
    triggers: pd.DataFrame,
    history: pd.DataFrame,
    min_peak: float,
    min_duration: int,
    min_drawdown_abs: float,
) -> pd.DataFrame:
    """过滤事件：peak / 持续天数 / 当时 SPY 距 52w 高点回撤。"""
    out = triggers.copy()
    out = out[out["peak_score"] >= min_peak]
    out = out[out["trigger_days"] >= min_duration]

    def has_dd(start_str):
        start = pd.Timestamp(start_str)
        future = history[history.index >= start]
        if future.empty:
            return False
        return abs(future.iloc[0]["drawdown_pct"]) >= min_drawdown_abs

    out = out[out["start"].apply(has_dd)]
    return out


def simulate_event(
    start: pd.Timestamp,
    spy0: float,
    vix0: float,
    history: pd.DataFrame,
    otm_pct: float,
    leaps_T_years: float,
    hold_days: int,
    r: float = 0.04,
    iv_factor: float = 0.85,
) -> float | None:
    K = spy0 * (1 + otm_pct)
    sigma0 = vix0 / 100 * iv_factor
    entry = bsm_call(spy0, K, leaps_T_years, r, sigma0)
    if entry <= 0.01:
        return None
    target = start + pd.Timedelta(days=hold_days)
    fut = history[history.index >= target]
    if fut.empty:
        return None
    spy_exit = float(fut.iloc[0]["spy"])
    vix_exit = float(fut.iloc[0]["vix"])
    T_left = leaps_T_years - hold_days / 365.25
    sigma_exit = vix_exit / 100 * iv_factor
    exit_price = bsm_call(spy_exit, K, T_left, r, sigma_exit)
    return (exit_price / entry - 1) * 100


def run_strategy(
    triggers: pd.DataFrame,
    history: pd.DataFrame,
    min_peak: float,
    min_duration: int,
    min_dd: float,
    hold_days: int,
    otm_pct: float,
    leaps_T: float = 1.5,
) -> dict:
    events = filter_events(triggers, history, min_peak, min_duration, min_dd)
    if events.empty:
        return {"n": 0}
    rets = []
    for _, ev in events.iterrows():
        start = pd.Timestamp(ev["start"])
        if start not in history.index:
            fut = history[history.index >= start]
            if fut.empty:
                continue
            start = fut.index[0]
        spy0 = float(history.loc[start, "spy"])
        vix0 = float(history.loc[start, "vix"])
        r = simulate_event(start, spy0, vix0, history, otm_pct, leaps_T, hold_days)
        if r is not None:
            rets.append(r)
    if not rets:
        return {"n": 0}
    s = pd.Series(rets)
    return {
        "n": len(rets),
        "mean": round(s.mean(), 1),
        "median": round(s.median(), 1),
        "min": round(s.min(), 1),
        "max": round(s.max(), 1),
        "win_rate": round((s > 0).mean() * 100, 1),
        "sharpe_like": round(s.mean() / (s.std() or 1), 2),
    }


def main() -> int:
    data_dir = ROOT / "data"
    triggers = pd.read_csv(data_dir / "backtest_triggers.csv")
    history = pd.read_csv(data_dir / "backtest_history.csv", index_col=0, parse_dates=True)

    # 1) 单维度过滤效果（固定 ITM -10%, 1y 持有）
    print("=" * 90)
    print("  Section 1: 信号过滤效果（ITM -10%, 1 年持有）")
    print("=" * 90)
    base = run_strategy(triggers, history, 0, 1, 0, 365, -0.10)
    print(f"\n  Baseline (无过滤): {base}")

    print("\n  按 peak 过滤:")
    for p in [70, 75, 80, 85]:
        r = run_strategy(triggers, history, p, 1, 0, 365, -0.10)
        print(f"    peak >= {p}: {r}")

    print("\n  按持续天数过滤:")
    for d in [1, 3, 5, 7]:
        r = run_strategy(triggers, history, 0, d, 0, 365, -0.10)
        print(f"    duration >= {d}d: {r}")

    print("\n  按当时回撤过滤:")
    for dd in [0, 0.05, 0.10, 0.15]:
        r = run_strategy(triggers, history, 0, 1, dd, 365, -0.10)
        print(f"    drawdown >= -{int(dd*100)}%: {r}")

    # 2) 组合过滤 × 持有期 × strike
    print("\n" + "=" * 90)
    print("  Section 2: 组合过滤 (peak>=80 AND duration>=3 AND dd>=10%) × 持有期 × strike")
    print("=" * 90)
    rows = []
    for hold, otm in product([365, 540, 730], [-0.15, -0.10, -0.05, 0.0, 0.05, 0.10]):
        r = run_strategy(triggers, history, 80, 3, 0.10, hold, otm)
        rows.append({
            "hold_days": hold,
            "otm_pct": int(otm * 100),
            **r,
        })
    df = pd.DataFrame(rows)
    df.to_csv(data_dir / "optimize_results.csv", index=False)

    pivot_mean = df.pivot_table(values="mean", index="otm_pct", columns="hold_days")
    pivot_n = df.pivot_table(values="n", index="otm_pct", columns="hold_days")
    pivot_min = df.pivot_table(values="min", index="otm_pct", columns="hold_days")
    pivot_win = df.pivot_table(values="win_rate", index="otm_pct", columns="hold_days")

    print("\n  平均回报 (%):")
    print(pivot_mean.round(1).to_string())
    print(f"\n  样本数 (过滤后):")
    print(pivot_n.to_string())
    print("\n  最差回报 (%):")
    print(pivot_min.round(1).to_string())
    print("\n  胜率 (%):")
    print(pivot_win.round(0).to_string())

    # 3) Kelly 加权方案：peak 越高仓位越重
    print("\n" + "=" * 90)
    print("  Section 3: Kelly 加权 - 按 peak 分档加仓 (ITM -10%, 1y)")
    print("=" * 90)
    print("  分档：peak 60-70 -> 25% 仓 / 70-80 -> 50% / 80-90 -> 75% / 90+ -> 100%")
    print("  对比：所有触发都满仓 vs 按 peak 加权")

    # 简化：返回的是 LEAPS 单笔回报，按权重加权
    weights_map = [
        (60, 70, 0.25),
        (70, 80, 0.50),
        (80, 90, 0.75),
        (90, 200, 1.00),
    ]
    flat_rets = []
    weighted_rets = []
    for _, ev in triggers.iterrows():
        start = pd.Timestamp(ev["start"])
        if start not in history.index:
            fut = history[history.index >= start]
            if fut.empty:
                continue
            start = fut.index[0]
        spy0 = float(history.loc[start, "spy"])
        vix0 = float(history.loc[start, "vix"])
        r = simulate_event(start, spy0, vix0, history, -0.10, 1.5, 365)
        if r is None:
            continue
        flat_rets.append(r)
        peak = ev["peak_score"]
        weight = 0
        for lo, hi, w in weights_map:
            if lo <= peak < hi:
                weight = w
                break
        weighted_rets.append(r * weight)

    fs = pd.Series(flat_rets)
    ws = pd.Series(weighted_rets)
    print(f"\n  平铺(每次满仓): mean={fs.mean():.1f}%  std={fs.std():.1f}%  sharpe-like={fs.mean()/(fs.std() or 1):.2f}")
    print(f"  Kelly 加权:    mean={ws.mean():.1f}%  std={ws.std():.1f}%  sharpe-like={ws.mean()/(ws.std() or 1):.2f}")

    # 4) 把 quant_left_value 主仓 + LEAPS 卫星仓的总账户回报算出来
    print("\n" + "=" * 90)
    print("  Section 4: 总账户回报 = 70% SPY 主仓 + 30% LEAPS 卫星仓")
    print("=" * 90)
    print("  假设：30 万本金，平时 70% 持 SPY，30% 现金等弹药")
    print("  触发后：现金的 1/3 进 LEAPS（即总账户的 10%），其余 90% 还是 SPY+现金")
    print("  下面算单次触发后 1y 总账户回报：")

    rows4 = []
    for _, ev in filter_events(triggers, history, 80, 3, 0.10).iterrows():
        start = pd.Timestamp(ev["start"])
        if start not in history.index:
            fut = history[history.index >= start]
            if fut.empty:
                continue
            start = fut.index[0]
        spy0 = float(history.loc[start, "spy"])
        target = start + pd.Timedelta(days=365)
        fut = history[history.index >= target]
        if fut.empty:
            continue
        spy_exit = float(fut.iloc[0]["spy"])
        spy_chg = (spy_exit / spy0 - 1)
        leaps_chg = simulate_event(
            start, spy0, float(history.loc[start, "vix"]), history, -0.10, 1.5, 365,
        )
        if leaps_chg is None:
            continue
        # 总账户：70% SPY * (1 + spy_chg) + 20% 现金 (静止) + 10% LEAPS * (1 + leaps_chg/100)
        # 注意 leaps_chg 是 % 形式
        total = 0.70 * spy_chg + 0.10 * (leaps_chg / 100) + 0.20 * 0.0
        rows4.append({
            "event": ev["start"],
            "peak": ev["peak_score"],
            "spy_1y": round(spy_chg * 100, 1),
            "leaps_1y": round(leaps_chg, 1),
            "total_account_1y": round(total * 100, 2),
        })
    print(f"\n{pd.DataFrame(rows4).to_string(index=False)}")
    if rows4:
        avg = sum(r["total_account_1y"] for r in rows4) / len(rows4)
        print(f"\n  平均总账户 1y 回报: {avg:.1f}% （仅触发后 1 年内，无触发的年没算）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
