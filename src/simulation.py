"""Read-only, single-session US scenarios scored by the monitor's production functions."""
from math import isfinite
from pathlib import Path
from urllib.parse import parse_qsl

import yaml

from src.score import (
    compute_buy_confidence, compute_panic_score, compute_regime_distribution,
    effective_level_with_hysteresis,
)


def simulate_query(query: str) -> dict:
    bounds = {"vix": (0, 1000), "fear_greed": (0, 100), "spy_dd": (-100, 0),
              "vix_term": (0, 100), "soxx_dd": (-100, 0), "hy_spread": (0, 100),
              "hy_change": (-100, 100), "hy_archived_score": (0, 100), "vvix": (0, 1000)}
    inputs = {}
    for key, raw in parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=10):
        if key in inputs:
            raise ValueError("重复的情景输入")
        if key == "previous":
            if raw not in {"CALM", "WARNING", "BUY", "DOUBLEDOWN", "UNKNOWN"}:
                raise ValueError("无效的前序等级")
            inputs[key] = raw
            continue
        if key not in bounds:
            raise ValueError("未知情景指标")
        value = float(raw)
        if not isfinite(value) or not bounds[key][0] <= value <= bounds[key][1]:
            raise ValueError("指标超出范围")
        inputs[key] = value

    metrics = {"vix": inputs.get("vix"), "vix_term_ratio": inputs.get("vix_term"),
               "vvix": inputs.get("vvix"), "fear_greed": {"score": inputs.get("fear_greed")},
               "drawdown": {"drawdown_pct": inputs["spy_dd"] / 100 if "spy_dd" in inputs else None},
               "tech_drawdown": {"drawdown_pct": inputs["soxx_dd"] / 100 if "soxx_dd" in inputs else None},
               "hy_spread": inputs.get("hy_spread"), "hy_spread_20d_change": inputs.get("hy_change"),
               "hy_archived_score": inputs.get("hy_archived_score")}
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text(encoding="utf-8"))
    score = compute_panic_score(metrics, config["weights"])
    out = {"valid": score["critical_ok"], "score": None, "level": "UNKNOWN", "regime": {},
           "coverage": score["weight_coverage"], "confidence": None}
    if not score["critical_ok"]:
        return out
    total, thresholds = score["total"], config["thresholds"]
    level = effective_level_with_hysteresis(total, inputs.get("previous"), thresholds)
    filters = config.get("leveraged_etf", {}).get("entry_filters", {})
    days = max(1, int(filters.get("min_duration_days", 3)))
    peak_ok = total >= filters.get("min_peak_score", 68)
    gates = {"duration": {"value": f"{int(peak_ok)}/{days}"}}
    out.update(score=total, level={"BUY": "PANIC", "DOUBLEDOWN": "EXTREME"}.get(level, level),
               regime=compute_regime_distribution(total, thresholds, score["breakdown"]),
               confidence=compute_buy_confidence(metrics, score, gates, filters)["confidence"])
    return out
