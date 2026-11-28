"""历史回测 - 跑过去 N 年的恐慌打分，标出触发窗口 + 后续回报。"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yaml
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.score import (  # noqa: E402
    score_vix, score_drawdown, score_vvix, score_hy_spread, score_fear_greed,
    trigger_level,
)


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text())


def fetch_yahoo_close(symbol: str, start: str) -> pd.Series:
    df = yf.download(symbol, start=start, progress=False, auto_adjust=False)
    if df.empty:
        return pd.Series(dtype=float)
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s.name = symbol
    return s.dropna()


def fetch_hy_spread_series() -> pd.Series:
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    df = pd.read_csv(StringIO(r.text))
    df.columns = ["date", "value"]
    df["date"] = pd.to_datetime(df["date"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.set_index("date")["value"].dropna()


def fetch_fear_greed_history(start: str) -> pd.Series:
    """CNN F&G 历史。dataviz 接口对老日期返 500，多档 fallback。
    返回带 DatetimeIndex 的 Series（空也是 datetime dtype）。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    empty = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    # 试不同起点：实测只有 2024-01-01 之后才行
    candidates = [start, "2024-01-01", "2025-01-01", ""]
    for c in candidates:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        if c:
            url = f"{url}/{c}"
        try:
            r = requests.get(url, headers=headers, timeout=15)
            r.raise_for_status()
            data = r.json()
            hist = data.get("fear_and_greed_historical", {}).get("data", [])
            if not hist:
                continue
            rows = []
            for d in hist:
                ts = datetime.fromtimestamp(d["x"] / 1000, tz=timezone.utc).date()
                rows.append((pd.Timestamp(ts), float(d["y"])))
            df = pd.DataFrame(rows, columns=["date", "score"])
            df = df.groupby("date", as_index=True)["score"].last()
            df.index = pd.DatetimeIndex(df.index)
            return df.sort_index()
        except Exception as e:
            logging.warning("F&G fallback=%r 失败: %s", c or "(default)", e)
            continue
    return empty


def panic_score_row(row: pd.Series, weights: dict) -> float | None:
    parts = {
        "vix": (score_vix(row["vix"]) if pd.notna(row["vix"]) else None, float(weights.get("vix", 0))),
        "drawdown": (score_drawdown(row["drawdown_pct"]) if pd.notna(row["drawdown_pct"]) else None, float(weights.get("drawdown", 0))),
        "vvix": (score_vvix(row["vvix"]) if pd.notna(row["vvix"]) else None, float(weights.get("vvix", 0))),
        "hy_spread": (score_hy_spread(row["hy_spread"]) if pd.notna(row["hy_spread"]) else None, float(weights.get("hy_spread", 0))),
        "fear_greed": (score_fear_greed({"score": row["fear_greed"]}) if pd.notna(row["fear_greed"]) else None, float(weights.get("fear_greed", 0))),
    }
    avail = {k: v for k, v in parts.items() if v[0] is not None}
    if not avail:
        return None
    tw = sum(w for _, w in avail.values()) or 1.0
    return sum(s * w for s, w in avail.values()) / tw


def group_events(df: pd.DataFrame, gap_days: int = 30) -> list[dict]:
    """连续/相邻的 BUY+ 日子合并为一个 event（gap <= gap_days）。"""
    triggers = df.index[df["level"].isin(["BUY", "DOUBLEDOWN"])].tolist()
    if not triggers:
        return []
    events: list[list[pd.Timestamp]] = [[triggers[0]]]
    for d in triggers[1:]:
        if (d - events[-1][-1]).days <= gap_days:
            events[-1].append(d)
        else:
            events.append([d])

    spy = df["spy"]

    out = []
    for ev in events:
        start = ev[0]
        end = ev[-1]
        sub = df.loc[start:end]
        peak_score = float(sub["total"].max())
        peak_date = sub["total"].idxmax()
        spy_at = float(spy.loc[start])
        spy_min = float(sub["spy"].min())
        spy_min_date = sub["spy"].idxmin()

        # forward returns from start
        def fwd(days):
            target = start + pd.Timedelta(days=days)
            future = spy.loc[spy.index >= target]
            if future.empty:
                return None
            return float(future.iloc[0]) / spy_at - 1

        out.append({
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "trigger_days": len(ev),
            "peak_score": round(peak_score, 1),
            "peak_date": peak_date.strftime("%Y-%m-%d"),
            "spy_at_start": round(spy_at, 2),
            "spy_min": round(spy_min, 2),
            "spy_min_date": spy_min_date.strftime("%Y-%m-%d"),
            "max_dd_in_event": round(spy_min / spy_at - 1, 4),
            "ret_1y": fwd(365),
            "ret_2y": fwd(730),
        })
    return out


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    cfg = load_config()

    start = "2015-01-01"
    print(f"回测起点: {start}")
    print("拉数据 ...")

    target = cfg.get("drawdown_target", "SPY")
    spy = fetch_yahoo_close(target, start)
    vix = fetch_yahoo_close("^VIX", start)
    vvix = fetch_yahoo_close("^VVIX", start)
    hy = fetch_hy_spread_series()
    fg = fetch_fear_greed_history(start)

    print(f"  {target}:  {len(spy)} 个交易日 ({spy.index.min().date()} ~ {spy.index.max().date()})")
    print(f"  ^VIX:  {len(vix)}")
    print(f"  ^VVIX: {len(vvix)}")
    print(f"  HY Spread: {len(hy)} ({hy.index.min().date()} ~ {hy.index.max().date()})")
    if len(fg):
        print(f"  F&G:   {len(fg)} ({fg.index.min().date()} ~ {fg.index.max().date()})")
    else:
        print("  F&G:   0 (历史拉取失败，会按缺失维度归一处理)")

    # 52w drawdown
    rolling_high = spy.rolling(window=252, min_periods=20).max()
    drawdown = spy / rolling_high - 1

    df = pd.DataFrame({
        "spy": spy,
        "vix": vix.reindex(spy.index, method="ffill"),
        "vvix": vvix.reindex(spy.index, method="ffill"),
        "drawdown_pct": drawdown,
    })
    df["hy_spread"] = hy.reindex(df.index, method="ffill") if len(hy) else pd.NA
    df["fear_greed"] = fg.reindex(df.index, method="ffill") if len(fg) else pd.NA
    df = df.dropna(subset=["spy", "vix"])

    print("\n 计算每日打分 ...")
    df["total"] = df.apply(lambda r: panic_score_row(r, cfg["weights"]), axis=1)
    df["level"] = df["total"].apply(
        lambda t: trigger_level(t, cfg["thresholds"]) if pd.notna(t) else "NA"
    )

    out_dir = ROOT / "data"
    out_dir.mkdir(exist_ok=True)
    df.to_csv(out_dir / "backtest_history.csv")
    print(f"  写出: {out_dir / 'backtest_history.csv'} ({len(df)} 行)")

    events = group_events(df, gap_days=30)
    if events:
        evdf = pd.DataFrame(events)
        evdf.to_csv(out_dir / "backtest_triggers.csv", index=False)
        print(f"  写出: {out_dir / 'backtest_triggers.csv'}")

    # 报告
    counts = df["level"].value_counts()
    total = len(df)
    print("\n" + "=" * 70)
    print(f"  各 level 出现天数（共 {total} 个交易日）")
    print("=" * 70)
    for lvl in ["DOUBLEDOWN", "BUY", "WARNING", "CALM"]:
        c = int(counts.get(lvl, 0))
        pct = 100 * c / total if total else 0
        print(f"  {lvl:<11} {c:>5}d  ({pct:>5.1f}%)")

    print("\n" + "=" * 70)
    print(f"  历史触发事件: {len(events)} 次（gap >30d 视为新事件）")
    print("=" * 70)
    if not events:
        print("  无触发。检查阈值或数据覆盖。")
    else:
        for e in events:
            r1 = f"{e['ret_1y']*100:+.1f}%" if e["ret_1y"] is not None else "ongoing"
            r2 = f"{e['ret_2y']*100:+.1f}%" if e["ret_2y"] is not None else "ongoing"
            print(
                f"  {e['start']}  ~  {e['end']}  "
                f"(peak={e['peak_score']}, 持续 {e['trigger_days']}d)"
            )
            print(
                f"     {target} ${e['spy_at_start']} -> 谷底 ${e['spy_min']} "
                f"({e['max_dd_in_event']*100:+.1f}%)  "
                f"|  1y: {r1}  2y: {r2}"
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
