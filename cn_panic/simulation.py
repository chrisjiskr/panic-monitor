"""Read-only A-share scenarios using the intraday scoring configuration and engines."""
from datetime import date
from math import isfinite
from urllib.parse import parse_qsl

from cn_panic.confirmation import check_confirmation
from cn_panic.run_intraday import load_config
from cn_panic.score import (
    compute_cn_despair_score, compute_cn_panic_score, despair_effective_level,
    effective_level_with_hysteresis,
)


def simulate_query(query: str) -> dict:
    bounds = {
        "zz1000_dd": (-1, 0), "hs300_dd": (-1, 0), "new_low_pct": (0, 1),
        "vol_drought_pctile": (0, 100), "qvix": (0, 1000), "rv20": (0, 1000),
        "sse_pcr": (0, 1000), "im_basis_ann_pct": (-1000, 1000), "erp": (-1000, 1000),
    }
    metrics, previous = {}, {}
    for key, raw in parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=11):
        if key in ("prev_stampede", "prev_despair"):
            if key in previous or raw not in {"CALM", "WARNING", "PANIC", "EXTREME", "UNKNOWN"}:
                raise ValueError("无效的前序等级")
            previous[key] = raw
            continue
        if key not in bounds or key in metrics:
            raise ValueError("未知或重复的指标")
        value = float(raw)
        lower, upper = bounds[key]
        if not isfinite(value) or not lower <= value <= upper:
            raise ValueError("指标超出范围")
        metrics[key] = value

    config = load_config()
    thresholds = config["thresholds"]
    stampede = compute_cn_panic_score(metrics, config["weights"])
    despair = compute_cn_despair_score(metrics, config["despair_weights"])
    answers = {}
    for key, result in (("stampede", stampede), ("despair", despair)):
        valid = bool(result["critical_ok"])
        prior = previous.get("prev_" + key)
        if key == "despair":
            level = despair_effective_level(metrics, result, prior, thresholds)
        else:
            level = effective_level_with_hysteresis(result["total"], prior, thresholds) if valid else "UNKNOWN"
        answers[key] = {"valid": valid, "score": result["total"] if valid else None, "level": level}

    cap = None
    if despair.get("capped_not_bear"):
        cap = "回撤未到深跌门槛"
    elif despair.get("capped_mild_vol"):
        cap = "成交量分位未进入深度缩量区间"
    answers["despair"]["cap_reason"] = cap
    gates = check_confirmation("despair", metrics, despair, {}, config["despair_filters"], date.today().isoformat())
    day_gates = [gates[key] for key in ("peak_score", "vol_drought", "erp")]
    answers["single_day"] = (all(gate["ok"] for gate in day_gates)
                             if despair["critical_ok"] and all(gate["value"] is not None for gate in day_gates)
                             else None)
    return answers
