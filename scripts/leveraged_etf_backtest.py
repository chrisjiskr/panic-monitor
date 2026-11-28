"""杠杆 ETF 回测 - SOXL / TQQQ / SPXL 在历史触发事件上的表现。

对每个触发事件：
  - 计算单点入场后 6m / 1y / 18m / 2y 的回报
  - 计算持有期间最大回撤（用户最关心的）
  - 模拟分批入场（每跌 -15% 加一档）vs 单点入场
  - 加止损模拟（跌穿 -50% 平仓）
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def fetch_close(symbol: str, start: str) -> pd.Series:
    df = yf.download(symbol, start=start, progress=False, auto_adjust=True)
    if df.empty:
        return pd.Series(dtype=float, name=symbol)
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s.name = symbol
    return s.dropna()


def simulate_single_entry(series: pd.Series, entry_date: pd.Timestamp, hold_days: int) -> dict | None:
    fut1 = series[series.index >= entry_date]
    if fut1.empty:
        return None
    entry_price = float(fut1.iloc[0])
    entry_idx = fut1.index[0]

    target = entry_idx + pd.Timedelta(days=hold_days)
    fut2 = series[series.index >= target]
    if fut2.empty:
        # 用最后可用日期
        if len(series) == 0:
            return None
        exit_idx = series.index[-1]
        exit_price = float(series.iloc[-1])
        actual_hold = (exit_idx - entry_idx).days
    else:
        exit_idx = fut2.index[0]
        exit_price = float(fut2.iloc[0])
        actual_hold = hold_days

    # 期间最大回撤
    period = series.loc[entry_idx:exit_idx]
    cummax = period.cummax()
    dd_series = period / cummax - 1
    max_dd = float(dd_series.min())
    max_dd_date = dd_series.idxmin()

    return {
        "entry": round(entry_price, 2),
        "exit": round(exit_price, 2),
        "ret_pct": round((exit_price / entry_price - 1) * 100, 1),
        "max_dd_pct": round(max_dd * 100, 1),
        "max_dd_date": max_dd_date.strftime("%Y-%m-%d"),
        "actual_hold_days": actual_hold,
    }


def simulate_layered_entry(
    series: pd.Series,
    trigger_date: pd.Timestamp,
    hold_days: int,
    layers: list[float] = (0.0, -0.15, -0.30, -0.50),
    layer_weights: list[float] = (0.25, 0.25, 0.25, 0.25),
) -> dict | None:
    """分批入场：从 trigger 价向下每跌一档加一份仓位。
    layers: 相对 trigger 价的回撤百分比（0 = 立刻买）。
    layer_weights: 各层占总仓的比例。
    """
    fut = series[series.index >= trigger_date]
    if fut.empty:
        return None
    trigger_price = float(fut.iloc[0])
    trigger_idx = fut.index[0]

    target = trigger_idx + pd.Timedelta(days=hold_days)
    period_end = series[series.index >= target]
    if period_end.empty:
        period_end_idx = series.index[-1]
    else:
        period_end_idx = period_end.index[0]

    period = series.loc[trigger_idx:period_end_idx]

    fills = []
    next_layer = 0
    for date, px in period.items():
        if next_layer >= len(layers):
            break
        target_px = trigger_price * (1 + layers[next_layer])
        if px <= target_px or next_layer == 0:
            fills.append((date, float(px), layer_weights[next_layer]))
            next_layer += 1

    # 没填完的层：默认在 trigger 价填（不强求触底）
    while next_layer < len(layers):
        fills.append((trigger_idx, trigger_price, layer_weights[next_layer]))
        next_layer += 1

    avg_cost = sum(p * w for _, p, w in fills) / sum(w for _, _, w in fills)
    exit_price = float(series.loc[period_end_idx])

    period_after_first_fill = series.loc[fills[0][0]:period_end_idx]
    cummax = period_after_first_fill.cummax()
    dd_series = period_after_first_fill / cummax - 1
    max_dd = float(dd_series.min())

    return {
        "trigger_price": round(trigger_price, 2),
        "avg_cost": round(avg_cost, 2),
        "exit": round(exit_price, 2),
        "fills_filled": len([f for f in fills if f[0] != trigger_idx]) + (1 if fills[0][0] == trigger_idx else 0),
        "ret_pct": round((exit_price / avg_cost - 1) * 100, 1),
        "max_dd_pct": round(max_dd * 100, 1),
    }


def main() -> int:
    data_dir = ROOT / "data"
    triggers = pd.read_csv(data_dir / "backtest_triggers.csv")
    print(f"加载 {len(triggers)} 个历史触发事件")

    print("\n拉 ETF 价格 (2015 起，可能要 1-2 分钟) ...")
    series_dict = {}
    for sym in ["SPY", "QQQ", "TQQQ", "SOXL", "SOXX", "SPXL"]:
        s = fetch_close(sym, "2015-01-01")
        print(f"  {sym}: {len(s)} 行 ({s.index.min().date() if len(s) else 'N/A'} ~ {s.index.max().date() if len(s) else 'N/A'})")
        series_dict[sym] = s

    # =========================================================
    # Section 1: 单点入场，全部事件
    # =========================================================
    print("\n" + "=" * 90)
    print("  Section 1: 单点入场，所有 10 个触发事件")
    print("=" * 90)

    rows = []
    for _, ev in triggers.iterrows():
        start = pd.Timestamp(ev["start"])
        for sym, series in series_dict.items():
            if series.empty:
                continue
            for hold in [180, 365, 540, 730]:
                r = simulate_single_entry(series, start, hold)
                if r is None:
                    continue
                rows.append({
                    "event": ev["start"],
                    "peak": ev["peak_score"],
                    "symbol": sym,
                    "hold_days": hold,
                    **r,
                })
    df = pd.DataFrame(rows)
    df.to_csv(data_dir / "leveraged_etf_backtest.csv", index=False)

    print("\n  各标的 × 持有期 平均回报 (%)：")
    print(df.pivot_table(values="ret_pct", index="symbol", columns="hold_days").round(1).to_string())

    print("\n  各标的 × 持有期 最差回报 (%)：")
    print(df.pivot_table(values="ret_pct", index="symbol", columns="hold_days", aggfunc="min").round(1).to_string())

    print("\n  各标的 × 持有期 期间最大回撤 (%, 越小越糟)：")
    print(df.pivot_table(values="max_dd_pct", index="symbol", columns="hold_days", aggfunc="min").round(1).to_string())

    # =========================================================
    # Section 2: 过滤后高质量信号（peak >= 80 AND duration >= 3）
    # =========================================================
    high_q = triggers[(triggers["peak_score"] >= 80) & (triggers["trigger_days"] >= 3)]
    print("\n" + "=" * 90)
    print(f"  Section 2: 过滤后高质量事件 ({len(high_q)} 个)")
    print("=" * 90)
    print(f"  事件: {high_q['start'].tolist()}")

    df_hq = df[df["event"].isin(high_q["start"])]

    print("\n  各标的 × 持有期 平均回报 (%)：")
    print(df_hq.pivot_table(values="ret_pct", index="symbol", columns="hold_days").round(1).to_string())

    print("\n  各标的 × 持有期 期间最大回撤 (%, 最差)：")
    print(df_hq.pivot_table(values="max_dd_pct", index="symbol", columns="hold_days", aggfunc="min").round(1).to_string())

    # =========================================================
    # Section 3: 各事件 × SOXL/TQQQ 1y 详细
    # =========================================================
    print("\n" + "=" * 90)
    print("  Section 3: 各事件 SOXL / TQQQ 1 年持有详情")
    print("=" * 90)
    detail = df[(df["hold_days"] == 365) & (df["symbol"].isin(["TQQQ", "SOXL", "QQQ", "SPY"]))]
    summary = detail.pivot_table(values="ret_pct", index=["event", "peak"], columns="symbol")
    summary["TQQQ vs QQQ"] = summary.get("TQQQ", 0) - summary.get("QQQ", 0)
    summary["SOXL vs QQQ"] = summary.get("SOXL", 0) - summary.get("QQQ", 0)
    print(summary.round(1).to_string())

    print("\n  期间最大回撤（同样事件，越小越糟）：")
    detail_dd = df[(df["hold_days"] == 365) & (df["symbol"].isin(["TQQQ", "SOXL", "QQQ", "SPY"]))]
    summary_dd = detail_dd.pivot_table(values="max_dd_pct", index=["event", "peak"], columns="symbol")
    print(summary_dd.round(1).to_string())

    # =========================================================
    # Section 4: 分批入场 vs 单点入场
    # =========================================================
    print("\n" + "=" * 90)
    print("  Section 4: 分批入场（每跌 -15% 加一档，4 档平均）vs 单点入场")
    print("  仅对过滤后的高质量事件，1 年持有")
    print("=" * 90)

    layered_rows = []
    for _, ev in high_q.iterrows():
        start = pd.Timestamp(ev["start"])
        for sym in ["TQQQ", "SOXL"]:
            single = simulate_single_entry(series_dict[sym], start, 365)
            layered = simulate_layered_entry(series_dict[sym], start, 365)
            if single is None or layered is None:
                continue
            layered_rows.append({
                "event": ev["start"],
                "symbol": sym,
                "single_entry_price": single["entry"],
                "single_ret": single["ret_pct"],
                "layered_avg_cost": layered["avg_cost"],
                "layered_fills": layered["fills_filled"],
                "layered_ret": layered["ret_pct"],
                "diff_pct": round(layered["ret_pct"] - single["ret_pct"], 1),
            })

    ldf = pd.DataFrame(layered_rows)
    print(f"\n{ldf.to_string(index=False)}")

    print(f"\n  TQQQ 平均提升: {ldf[ldf['symbol']=='TQQQ']['diff_pct'].mean():.1f}%")
    print(f"  SOXL 平均提升: {ldf[ldf['symbol']=='SOXL']['diff_pct'].mean():.1f}%")

    return 0


if __name__ == "__main__":
    sys.exit(main())
