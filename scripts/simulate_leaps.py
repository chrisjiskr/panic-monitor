"""LEAPS 模拟回测 - 用 BSM 模型给历史触发事件定价。

输入：
  data/backtest_triggers.csv   触发事件
  data/backtest_history.csv    每日 spy/vix

逻辑：
  对每个触发日，按 OTM% × 持有期 grid 跑：
    entry: BSM(S, K=S*(1+otm), T=18m, sigma=VIX*term_factor)
    exit:  BSM(S', K, T-hold, sigma=VIX'*term_factor)
  比较 ITM (otm=-10%/-5%) / ATM (0%) / OTM (+5%/+10%/+15%/+20%) 的回报曲线

简化假设：
  1. VIX (30d ATM IV) → LEAPS IV 用 term_factor=0.85 调整 (长端 IV 较平)
  2. 不考虑 bid-ask spread / 提前止盈 / 分批
  3. T <= 0 时 exit_price = max(S - K, 0)（到期内涵价值）
  → 结果是粗估，看相对优劣，不看绝对数字
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bsm_call(S: float, K: float, T: float, r: float, sigma: float) -> float:
    """Black-Scholes call price. T in years."""
    if T <= 0:
        return max(S - K, 0.0)
    if sigma <= 0:
        return max(S - K * math.exp(-r * T), 0.0)
    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma * sigma / 2) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    return S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)


def simulate(
    triggers_csv: Path,
    history_csv: Path,
    leaps_T_years: float = 1.5,
    holds_days: tuple[int, ...] = (365, 540),
    otm_grid: tuple[float, ...] = (-0.10, -0.05, 0.0, 0.05, 0.10, 0.15, 0.20),
    r: float = 0.04,
    iv_term_factor: float = 0.85,
) -> pd.DataFrame:
    triggers = pd.read_csv(triggers_csv)
    history = pd.read_csv(history_csv, index_col=0, parse_dates=True)

    rows = []
    for _, ev in triggers.iterrows():
        start = pd.Timestamp(ev["start"])
        if start not in history.index:
            # 找最近的交易日
            future = history[history.index >= start]
            if future.empty:
                continue
            start = future.index[0]
        spy0 = float(history.loc[start, "spy"])
        vix0 = float(history.loc[start, "vix"])
        sigma0 = vix0 / 100 * iv_term_factor

        for otm in otm_grid:
            K = spy0 * (1 + otm)
            entry = bsm_call(spy0, K, leaps_T_years, r, sigma0)
            if entry <= 0.01:
                continue
            for hold in holds_days:
                target_date = start + pd.Timedelta(days=hold)
                future = history[history.index >= target_date]
                if future.empty:
                    continue
                exit_idx = future.index[0]
                spy_exit = float(history.loc[exit_idx, "spy"])
                vix_exit = float(history.loc[exit_idx, "vix"])
                T_left = leaps_T_years - hold / 365.25
                sigma_exit = vix_exit / 100 * iv_term_factor
                exit_price = bsm_call(spy_exit, K, T_left, r, sigma_exit)
                rows.append({
                    "event": ev["start"],
                    "peak_score": ev.get("peak_score"),
                    "otm_pct": round(otm * 100, 0),
                    "hold_days": hold,
                    "spy_chg_pct": round((spy_exit / spy0 - 1) * 100, 1),
                    "vix_entry": round(vix0, 1),
                    "vix_exit": round(vix_exit, 1),
                    "K": round(K, 2),
                    "spy0": round(spy0, 2),
                    "spy_exit": round(spy_exit, 2),
                    "entry_price": round(entry, 2),
                    "exit_price": round(exit_price, 2),
                    "leaps_ret_pct": round((exit_price / entry - 1) * 100, 1),
                })

    return pd.DataFrame(rows)


def main() -> int:
    data_dir = ROOT / "data"
    df = simulate(
        triggers_csv=data_dir / "backtest_triggers.csv",
        history_csv=data_dir / "backtest_history.csv",
    )

    if df.empty:
        print("无可模拟事件")
        return 1

    out_path = data_dir / "leaps_simulation.csv"
    df.to_csv(out_path, index=False)
    print(f"明细写入: {out_path}  ({len(df)} 行)")

    # 汇总：每个 OTM% × 持有期，平均 / 中位 / 最差
    print("\n" + "=" * 78)
    print("  汇总：各 OTM% × 持有期的 LEAPS 回报 (%)")
    print("  -10% = ITM (深度实值)   0% = ATM   +20% = 深度 OTM")
    print("=" * 78)

    summary = df.pivot_table(
        values="leaps_ret_pct",
        index="otm_pct",
        columns="hold_days",
        aggfunc=["mean", "median", "min", "max", "count"],
    )
    print(summary.round(1).to_string())

    # 1 年持有：每事件 × OTM 详细
    print("\n" + "=" * 78)
    print("  1 年持有：各事件 LEAPS 回报 (%)（横向对比 ITM vs OTM）")
    print("=" * 78)
    d1 = df[df["hold_days"] == 365].pivot_table(
        values="leaps_ret_pct", index="event", columns="otm_pct"
    )
    d1.columns = [f"{int(c):+d}%" for c in d1.columns]
    print(d1.round(1).to_string())

    # ~1.5 年持有：每事件 × OTM 详细
    print("\n" + "=" * 78)
    print("  18 个月持有：各事件 LEAPS 回报 (%)（接近到期）")
    print("=" * 78)
    d2 = df[df["hold_days"] == 540].pivot_table(
        values="leaps_ret_pct", index="event", columns="otm_pct"
    )
    d2.columns = [f"{int(c):+d}%" for c in d2.columns]
    print(d2.round(1).to_string())

    # 关键洞察：找出最优 OTM 档（按 1y 平均回报）
    print("\n" + "=" * 78)
    print("  按平均回报排名（1 年持有）")
    print("=" * 78)
    rank = df[df["hold_days"] == 365].groupby("otm_pct")["leaps_ret_pct"].agg(["mean", "median", "min", "count"]).round(1)
    rank = rank.sort_values("mean", ascending=False)
    print(rank.to_string())

    return 0


if __name__ == "__main__":
    sys.exit(main())
