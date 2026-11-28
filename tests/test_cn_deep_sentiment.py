"""Unit tests for A-share deep sentiment, resonance radar, human pendulum, and catalyst calendar."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from cn_panic import deep_sentiment as cds
from cn_panic import web_dashboard as cn_web


def _make_series(values: list[float], start: str = "2025-01-02") -> pd.Series:
    d0 = date.fromisoformat(start)
    idx = [(d0 + timedelta(days=i)).isoformat() for i in range(len(values))]
    return pd.Series(values, index=idx, dtype=float)


def test_cn_resonance_outage_and_short_series_guards():
    # Empty / partial outage (< 4/6 leaders) must report insufficient_data
    res_empty = cds.compute_cn_resonance_layer({})
    assert res_empty["insufficient_data"] is True
    assert res_empty["stage"] == 0

    # Short series (40 days < 200) must NOT falsely classify below_ma200
    short_map = {code: _make_series(list(np.linspace(100, 95, 40))) for code, *_ in cds.CN_FORTRESS_LEADERS}
    res_short = cds.compute_cn_resonance_layer(short_map)
    assert res_short["insufficient_data"] is True
    assert all(item["below_ma200"] is None for item in res_short["leaders"])


def test_cn_resonance_divergence_vs_full_resonance():
    n = 311
    # Divergence: ZZ1000 crashes -25%, HS300 & all 6 fortress leaders stay flat/up
    div_map = {code: _make_series(list(np.linspace(100, 108, n))) for code, *_ in cds.CN_FORTRESS_LEADERS}
    div_map["sh000300"] = _make_series(list(np.linspace(4000, 3920, n)))
    div_map["sh000852"] = _make_series([8000.0] * 48 + list(np.linspace(8000, 6000, n - 48)))
    res_div = cds.compute_cn_resonance_layer(div_map)
    assert res_div["stage"] == 1
    assert res_div["broken_count"] == 0
    assert len(res_div["resonance_curve_60d"]) == 60

    # Full resonance: HS300 -18%, ZZ1000 -32%, and all 6 fortress leaders drop -20% below MA200
    full_map = {
        code: _make_series([100.0] * 48 + list(np.linspace(100, 78, n - 48)))
        for code, *_ in cds.CN_FORTRESS_LEADERS
    }
    full_map["sh000300"] = _make_series([4000.0] * 48 + list(np.linspace(4000, 3250, n - 48)))
    full_map["sh000852"] = _make_series([8000.0] * 48 + list(np.linspace(8000, 5400, n - 48)))
    res_full = cds.compute_cn_resonance_layer(full_map)
    assert res_full["stage"] == 3
    assert res_full["broken_count"] == 6


def test_cn_human_pendulum_despair_euphoria_and_fomo():
    # Extreme despair: deep drawdown, severe IM discount, ground volume, high ERP
    despair_row = {
        "zz1000_dd": -0.35, "hs300_dd": -0.26, "qvix": 34.0, "im_basis_ann_pct": -24.0,
        "sse_pcr": 1.25, "vol_drought_pctile": 8.0, "new_low_pct": 0.30, "erp": 6.8,
    }
    hp_desp = cds.compute_cn_human_pendulum(despair_row, None, {"broken_count": 5, "total_leaders": 6, "div_dd_pct": -14.0})
    assert hp_desp["insufficient_data"] is False
    assert hp_desp["pendulum_score"] <= -55
    assert hp_desp["zone_tag"] == "极致绝望区"

    # Bullish euphoria + strong FOMO
    bull_row = {
        "zz1000_dd": -0.02, "hs300_dd": -0.01, "qvix": 22.0, "im_basis_ann_pct": 1.0,
        "sse_pcr": 0.65, "vol_drought_pctile": 90.0, "new_low_pct": 0.005, "erp": 3.6,
    }
    hp_bull = cds.compute_cn_human_pendulum(bull_row, None, {"broken_count": 0, "total_leaders": 6, "div_dd_pct": -1.2})
    assert hp_bull["pendulum_score"] >= 50
    fomo_p = next(p["score"] for p in hp_bull["persona"]["pressures"] if p["key"] == "fomo")
    assert fomo_p >= 65

    # Structural split: small-cap down, dividend/weight intact -> defensive FOMO >= 35
    split_row = {
        "zz1000_dd": -0.22, "hs300_dd": -0.05, "qvix": 21.0, "im_basis_ann_pct": -18.0,
        "sse_pcr": 0.95, "vol_drought_pctile": 42.0, "new_low_pct": 0.14, "erp": 4.9,
    }
    hp_split = cds.compute_cn_human_pendulum(split_row, None, {"broken_count": 1, "total_leaders": 6, "div_dd_pct": -1.5})
    assert "结构撕裂" in hp_split["inflection_tag"]
    fomo_split = next(p["score"] for p in hp_split["persona"]["pressures"] if p["key"] == "fomo")
    assert fomo_split >= 35


def test_cn_cache_outage_does_not_overwrite_valid_disk_cache(tmp_path, monkeypatch):
    cache_file = tmp_path / ".cn_deep_sentiment_cache.json"
    valid_seed = {
        "updated_at": "2026-11-27 10:00:00",
        "ts": 1000.0,
        "cn_resonance": cds.compute_cn_resonance_layer({
            code: _make_series([100.0] * 251 + ([80.0] if code == "sh000852" else [100.0]))
            for code, *_ in (*cds.CN_FORTRESS_LEADERS, *cds.CN_BENCHMARKS)
        }),
        "stale": False,
    }
    cache_file.write_text(json.dumps(valid_seed), encoding="utf-8")
    monkeypatch.setattr(cds, "fetch_cn_daily_map", lambda: {})
    out = cds.refresh_cn_resonance_cache(cache_file)
    assert out["stale"] is True
    assert out["cn_resonance"]["stage"] == 1
    assert json.loads(cache_file.read_text(encoding="utf-8"))["cn_resonance"]["stage"] == 1


def test_cn_catalyst_calendar_and_readonly_dashboard(tmp_path):
    cal = cds.compute_cn_catalyst_calendar(date(2026, 11, 27))
    assert len(cal["events"]) >= 2
    assert all(0 <= e["days_left"] <= 28 for e in cal["events"])

    # Ensure get_cn_dashboard(tmp_path) stays strictly read-only and exposes deep_sentiment
    before = set(tmp_path.iterdir())
    payload = cn_web.get_cn_dashboard(tmp_path, datetime(2026, 11, 27, 13, 30, tzinfo=cds.CN_TZ))
    assert "deep_sentiment" in payload
    assert set(tmp_path.iterdir()) == before


def test_cn_intraday_pulse_detects_basis_reversal_and_calm_day():
    # Calm day: no pulse
    calm = cds.compute_cn_intraday_pulse([
        {"im_basis_ann_pct": -10.0, "hs300_dd": -0.15, "zz1000_dd": -0.25},
        {"im_basis_ann_pct": -9.5, "hs300_dd": -0.148, "zz1000_dd": -0.247},
    ])
    assert calm["active"] is False

    # Squeeze day (2026-11-27 pattern): IM basis flips from -16.7% to +7.9% & indices surge
    squeeze = cds.compute_cn_intraday_pulse([
        {"im_contract": "IM2612", "im_basis_ann_pct": -16.73, "hs300_dd": -0.2315, "zz1000_dd": -0.3828},
        {"im_contract": "IM2612", "im_basis_ann_pct": 7.88, "hs300_dd": -0.2034, "zz1000_dd": -0.3397},
    ])
    assert squeeze["active"] is True
    assert squeeze["level"] == "squeeze"
    assert squeeze["flipped_premium"] is True
    assert squeeze["basis_swing"] >= 24.0
    assert squeeze["zz1000_rebound_pct"] >= 6.0

