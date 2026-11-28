"""Unit tests for Wall Street trading desk additions: SPY Gamma Flip, Straddle Implied Move, Buyback Blackout & Pension Rebalance."""
from __future__ import annotations

from datetime import date

from src import ibkr_options
from src import modules as us_modules


def test_estimate_gamma_flip_finds_zero_crossing():
    # Put heavy below spot (700) and Call heavy above spot (730) -> GEX flips from negative below to positive above
    contracts = [
        ("put", 700.0, 50000.0, 7 / 365.0, 0.22),
        ("put", 705.0, 30000.0, 7 / 365.0, 0.21),
        ("call", 725.0, 35000.0, 7 / 365.0, 0.19),
        ("call", 730.0, 55000.0, 7 / 365.0, 0.18),
    ]
    flip = ibkr_options.estimate_gamma_flip(715.0, contracts)
    assert flip is not None
    assert 705.0 < flip < 726.0


def test_compute_spy_gex_includes_gamma_flip():
    records = [
        {"exp": "2026-12-04", "side": "put", "strike": 700.0, "oi": 45000.0, "yf_iv": 0.22},
        {"exp": "2026-12-04", "side": "put", "strike": 705.0, "oi": 25000.0, "yf_iv": 0.21},
        {"exp": "2026-12-04", "side": "call", "strike": 725.0, "oi": 30000.0, "yf_iv": 0.19},
        {"exp": "2026-12-04", "side": "call", "strike": 730.0, "oi": 50000.0, "yf_iv": 0.18},
    ]
    ib_map = {
        ("2026-12-04", "put", 700.0): {"iv": 0.22, "gamma": 0.011, "oi": None, "und_px": 715.0},
        ("2026-12-04", "call", 730.0): {"iv": 0.18, "gamma": 0.012, "oi": None, "und_px": 715.0},
    }
    res = ibkr_options.compute_spy_gex_from_records(715.0, ["2026-12-04"], records, ib_map, now_d=date(2026, 11, 27))
    assert res["gamma_flip"] is not None
    assert res["dist_to_flip_pct"] is not None


def test_buyback_window_and_catalyst_radar():
    # Open window on Nov 27 (Dec 18 is 21 days away -> included in 28d catalyst radar!)
    bb_open = us_modules.compute_buyback_window_status(date(2026, 11, 27))
    assert bb_open["in_blackout"] is False
    assert "开放" in bb_open["status"]

    # Inside blackout on Dec 22
    bb_closed = us_modules.compute_buyback_window_status(date(2026, 12, 22))
    assert bb_closed["in_blackout"] is True
    assert "静默期" in bb_closed["status"]

    cr = us_modules.compute_catalyst_radar({"vix_term_ratio": 0.94}, ref_today=date(2026, 11, 27))
    assert "buyback_window" in cr
    assert "企业回购" in cr["event_vol_note"]
    cats = [e["category"] for e in cr["events"]]
    assert "机构调仓" in cats or "企业回购" in cats
