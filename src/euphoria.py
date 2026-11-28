"""美股右侧「亢奋过热」客观监测与 11 年历史前瞻验证（纯客观统计，绝不给买卖建议）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from src.score import finite_number

ROOT = Path(__file__).resolve().parents[1]


def evaluate_us_overheat(metrics: dict[str, Any], deep_sentiment: dict[str, Any] | None = None) -> dict[str, Any]:
    """评估当前美股是否进入低波贪婪亢奋区（至少需要 VIX 与 SPY 回撤）。"""
    vix = finite_number(metrics.get("vix"))
    dd_obj = metrics.get("drawdown")
    spy_dd = finite_number(dd_obj.get("drawdown_pct") if isinstance(dd_obj, dict) else metrics.get("spy_dd_pct"))
    vvix = finite_number(metrics.get("vvix"))
    fg_obj = metrics.get("fear_greed")
    fg = finite_number(fg_obj.get("score") if isinstance(fg_obj, dict) else fg_obj)
    hp = (deep_sentiment or {}).get("human_pendulum") or {}
    pend = finite_number(hp.get("pendulum_score")) if not hp.get("insufficient_data") else None

    if vix is None or spy_dd is None:
        return {
            "active": False,
            "level": "UNKNOWN",
            "hit_count": 0,
            "total_checks": 4,
            "checks": [],
            "summary": "核心波动率或回撤缺失，暂不判定过热状态。",
        }

    checks = [
        {"key": "low_vix", "label": "低波自满 (VIX <= 13.5)", "ok": vix <= 13.5, "value": f"{vix:.2f}"},
        {"key": "near_high", "label": "紧贴新高 (SPY 回撤 >= -2.5%)", "ok": spy_dd >= -0.025, "value": f"{spy_dd * 100:.1f}%"},
        {"key": "greed", "label": "极端贪婪 (恐贪 >= 78)", "ok": (fg is not None and fg >= 78.0), "value": f"{fg:.0f}" if fg is not None else "缺"},
        {
            "key": "tail_or_pendulum",
            "label": "尾部自满或钟摆亢奋 (VVIX <= 95 或钟摆 >= +60)",
            "ok": (vvix is not None and vvix <= 95.0) or (pend is not None and pend >= 60.0),
            "value": f"VVIX {vvix:.0f}" if vvix is not None else (f"钟摆 {pend:+.0f}" if pend is not None else "缺"),
        },
    ]
    hits = sum(1 for c in checks if c["ok"])
    if hits >= 3:
        level, active = "OVERHEAT", True
        summary = f"触发 {hits}/4 项美股亢奋过热特征（VIX {vix:.1f} · SPY 回撤 {spy_dd * 100:.1f}%），市场处于低波自满区。"
    elif hits == 2:
        level, active = "ELEVATED", False
        summary = f"满足 {hits}/4 项偏热特征，情绪偏乐观但未达极端过热。"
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


def backtest_us_overheat_history(data_dir: Path | None = None) -> dict[str, Any]:
    """用 2015–2026 真实归档统计美股低波紧贴新高过热日（VIX<=13.5 & SPY回撤>=-2.5% & VVIX<=95）后的完整窗口表现。"""
    directory = data_dir or (ROOT / "data")
    bt_p = directory / "backtest_history.csv"
    ref_p = directory / "analog_extra_history.csv"
    if not bt_p.exists() or not ref_p.exists():
        return {"sample_days": 0}

    bdf = pd.read_csv(bt_p).rename(columns={"Date": "date"})
    rdf = pd.read_csv(ref_p)
    bdf["date"] = bdf["date"].astype(str)
    rdf["date"] = rdf["date"].astype(str)
    df = bdf.merge(rdf, on="date", how="inner", suffixes=("", "_ref")).sort_values("date")

    vix = pd.to_numeric(df["vix"], errors="coerce")
    vvix = pd.to_numeric(df["vvix"], errors="coerce")
    spy_dd = pd.to_numeric(df["spy_dd"], errors="coerce")
    mask = (vix <= 13.5) & (spy_dd >= -0.025) & (vvix <= 95.0)
    sub = df[mask]

    def _stats(col: str) -> dict[str, Any]:
        s = pd.to_numeric(sub[col], errors="coerce").dropna() * 100.0
        if s.empty:
            return {"n": 0, "median_pct": None, "win_rate_pct": None}
        return {
            "n": int(len(s)),
            "median_pct": round(float(s.median()), 1),
            "win_rate_pct": round(100.0 * float((s > 0).mean()), 1),
        }

    mae60 = pd.to_numeric(sub["soxl_dd60"], errors="coerce").dropna() * 100.0
    return {
        "rule": "VIX <= 13.5 且 SPY 回撤 >= -2.5% 且 VVIX <= 95",
        "sample_days": int(len(sub)),
        "spy_60d": _stats("spy_fwd60"),
        "spy_1y": _stats("spy_fwd252"),
        "soxl_60d": _stats("soxl_fwd60"),
        "soxl_1y": _stats("soxl_fwd252"),
        "soxl_mae60_med_pct": round(float(mae60.median()), 1) if not mae60.empty else None,
        "soxl_mae60_n": int(len(mae60)),
    }
