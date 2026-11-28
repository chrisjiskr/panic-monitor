"""双市场阈值敏感性与 Walk-Forward 样本外体检脚本（纯客观统计，防过拟合检验）。

检验目标：
  1. 美股恐慌阈值（58 / 68 / 78）按 ±10% 浮动，分别评估全样本、前段样本内（2015–2020）与后段样本外（2021–2026）
     的 1 年胜率、1 年中位收益与 60 日最深续跌，验证表现是否为稳健「高原」而非过拟合「尖峰」。
  2. A 股恐慌阈值（55 / 62 / 66）、地量分位（18%）与 ERP 估值门槛（5.6%）按 ±10% 浮动，
     分别在全样本、前段（2015–2020）与后段样本外（2021–2026）跑统计，输出客观稳健性评分。
"""
from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _dedupe_episodes(dates: list[str], mask: list[bool], min_gap_days: int = 20) -> list[int]:
    """将连续/相近触发归并为独立事件首日（间隔 >= min_gap_days 个交易日），避免单次崩盘重复计数。"""
    idxs: list[int] = []
    last_i = -9999
    for i, hit in enumerate(mask):
        if hit and (i - last_i) >= min_gap_days:
            idxs.append(i)
            last_i = i
    return idxs


def _eval_price_events(prices: np.ndarray, event_idxs: list[int], horizon: int = 252, mae_win: int = 60) -> dict[str, Any]:
    rets: list[float] = []
    maes: list[float] = []
    n = len(prices)
    for i in event_idxs:
        p0 = prices[i]
        if not (p0 > 0 and math.isfinite(p0)):
            continue
        if i + horizon < n:
            p1 = prices[i + horizon]
            if p1 > 0 and math.isfinite(p1):
                rets.append((p1 / p0 - 1.0) * 100.0)
        if i + mae_win < n:
            w = prices[i + 1 : i + mae_win + 1]
            w = w[np.isfinite(w) & (w > 0)]
            if len(w):
                maes.append((float(np.min(w)) / p0 - 1.0) * 100.0)
    win_rate = round(100.0 * sum(1 for r in rets if r > 0) / len(rets), 1) if rets else None
    med_ret = round(float(np.median(rets)), 1) if rets else None
    worst_mae = round(float(np.min(maes)), 1) if maes else None
    return {
        "events": len(event_idxs),
        "valid_1y": len(rets),
        "win_rate_1y_pct": win_rate,
        "median_1y_pct": med_ret,
        "worst_60d_mae_pct": worst_mae,
    }


def _plateau_verdict(win_rates: list[float | None]) -> str:
    vals = [w for w in win_rates if w is not None]
    if len(vals) < 3:
        return "样本偏少，待更多实盘积累"
    spread = max(vals) - min(vals)
    if spread <= 12.0 and min(vals) >= 65.0:
        return f"稳健高原（胜率波动仅 {spread:.1f}pt，无过拟合尖峰）"
    if spread <= 20.0:
        return f"基本稳健（胜率波动 {spread:.1f}pt）"
    return f"敏感度偏高（胜率波动 {spread:.1f}pt，需关注边界）"


def audit_us_thresholds() -> dict[str, Any]:
    bt_p = ROOT / "data" / "backtest_history.csv"
    if not bt_p.is_file():
        return {"error": "missing US backtest files"}

    df = pd.read_csv(bt_p)
    df["date"] = df["Date"].astype(str)
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    score_col = next((c for c in ("total", "total_score", "score") if c in df.columns), None)
    if score_col is None:
        return {"error": "missing score column in US backtest"}
    df["eval_score"] = pd.to_numeric(df[score_col], errors="coerce")

    dates = df["date"].tolist()
    scores_arr = pd.to_numeric(df["eval_score"], errors="coerce").to_numpy(dtype=float)
    spy_arr = pd.to_numeric(df["spy"], errors="coerce").to_numpy(dtype=float)

    split_date = "2021-01-01"
    is_mask = np.array([d < split_date for d in dates])
    oos_mask = ~is_mask

    results: dict[str, Any] = {"sample_days": len(df), "split_date": split_date, "thresholds": {}}
    for base_th in (58.0, 68.0, 78.0):
        grid = [round(base_th * m, 1) for m in (0.90, 0.95, 1.00, 1.05, 1.10)]
        rows = []
        for th in grid:
            hits = [bool(math.isfinite(s) and s >= th) for s in scores_arr]
            ev_all = _dedupe_episodes(dates, hits, min_gap_days=20)
            ev_is = [i for i in ev_all if is_mask[i]]
            ev_oos = [i for i in ev_all if oos_mask[i]]
            rows.append({
                "threshold": th,
                "delta_pct": round((th / base_th - 1.0) * 100.0, 0),
                "all": _eval_price_events(spy_arr, ev_all),
                "in_sample": _eval_price_events(spy_arr, ev_is),
                "out_of_sample": _eval_price_events(spy_arr, ev_oos),
            })
        results["thresholds"][str(int(base_th))] = {
            "verdict": _plateau_verdict([r["all"]["win_rate_1y_pct"] for r in rows]),
            "grid": rows,
        }
    return results


def audit_cn_thresholds() -> dict[str, Any]:
    p = ROOT / "cn_panic" / "data" / "cn_backtest_history.csv"
    if not p.is_file():
        return {"error": "missing CN backtest history"}
    df = pd.read_csv(p).sort_values("date").drop_duplicates("date").reset_index(drop=True)
    dates = df["date"].astype(str).tolist()
    px_col = "zz1000" if "zz1000" in df.columns else ("hs300" if "hs300" in df.columns else None)
    if px_col is None:
        return {"error": "missing price column in CN backtest"}
    px_arr = pd.to_numeric(df[px_col], errors="coerce").to_numpy(dtype=float)

    split_date = "2021-01-01"
    is_mask = np.array([d < split_date for d in dates])
    oos_mask = ~is_mask

    out: dict[str, Any] = {"sample_days": len(df), "price_col": px_col, "split_date": split_date, "checks": {}}

    # 1) 双引擎恐慌分（stampede_score / despair_score）55 / 62 / 66 敏感性
    for eng_col, eng_prefix in (("stampede_score", "stampede"), ("despair_score", "despair")):
        if eng_col not in df.columns:
            continue
        sc_arr = pd.to_numeric(df[eng_col], errors="coerce").to_numpy(dtype=float)
        for base_th in (55.0, 62.0, 66.0):
            grid = [round(base_th * m, 1) for m in (0.90, 0.95, 1.00, 1.05, 1.10)]
            rows = []
            for th in grid:
                ev_all = _dedupe_episodes(dates, [bool(math.isfinite(s) and s >= th) for s in sc_arr], min_gap_days=20)
                rows.append({
                    "threshold": th,
                    "all": _eval_price_events(px_arr, ev_all),
                    "in_sample": _eval_price_events(px_arr, [i for i in ev_all if is_mask[i]]),
                    "out_of_sample": _eval_price_events(px_arr, [i for i in ev_all if oos_mask[i]]),
                })
            out["checks"][f"{eng_prefix}_{int(base_th)}"] = {
                "verdict": _plateau_verdict([r["all"]["win_rate_1y_pct"] for r in rows]),
                "grid": rows,
            }

    # 2) 地量分位 18% (±10%)
    if "vol_drought_pctile" in df.columns:
        v_arr = pd.to_numeric(df["vol_drought_pctile"], errors="coerce").to_numpy(dtype=float)
        rows = []
        for th in (16.2, 17.1, 18.0, 18.9, 19.8):
            ev_all = _dedupe_episodes(dates, [bool(math.isfinite(v) and v <= th) for v in v_arr], min_gap_days=20)
            rows.append({
                "threshold": th,
                "all": _eval_price_events(px_arr, ev_all),
                "in_sample": _eval_price_events(px_arr, [i for i in ev_all if is_mask[i]]),
                "out_of_sample": _eval_price_events(px_arr, [i for i in ev_all if oos_mask[i]]),
            })
        out["checks"]["vol_drought_18pct"] = {
            "verdict": _plateau_verdict([r["all"]["win_rate_1y_pct"] for r in rows]),
            "grid": rows,
        }

    # 3) 沪深 300 ERP 5.6% (±10%)
    if "erp" in df.columns:
        e_arr = pd.to_numeric(df["erp"], errors="coerce").to_numpy(dtype=float)
        rows = []
        for th in (5.04, 5.32, 5.60, 5.88, 6.16):
            ev_all = _dedupe_episodes(dates, [bool(math.isfinite(v) and v >= th) for v in e_arr], min_gap_days=20)
            rows.append({
                "threshold": th,
                "all": _eval_price_events(px_arr, ev_all),
                "in_sample": _eval_price_events(px_arr, [i for i in ev_all if is_mask[i]]),
                "out_of_sample": _eval_price_events(px_arr, [i for i in ev_all if oos_mask[i]]),
            })
        out["checks"]["erp_5_6pct"] = {
            "verdict": _plateau_verdict([r["all"]["win_rate_1y_pct"] for r in rows]),
            "grid": rows,
        }

    return out


def run_walk_forward_audit(output_path: Path | None = None) -> dict[str, Any]:
    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "us": audit_us_thresholds(),
        "cn": audit_cn_thresholds(),
    }
    out_p = output_path or (ROOT / "data" / "walk_forward_audit.json")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = run_walk_forward_audit()
    print(json.dumps(rep, ensure_ascii=False, indent=2))
