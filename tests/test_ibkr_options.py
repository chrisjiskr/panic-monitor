"""Unit tests for read-only IBKR OPRA options engine and Yahoo fallback (zero live socket required)."""
from __future__ import annotations

from datetime import date
import math
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from src import deep_sentiment, ibkr_options


def test_is_ibkr_available_disabled_or_closed_port(monkeypatch):
    monkeypatch.setenv("IBKR_OPTIONS_DISABLE", "1")
    assert ibkr_options.is_ibkr_available("127.0.0.1", 4001) is False

    monkeypatch.delenv("IBKR_OPTIONS_DISABLE", raising=False)
    # Use an unlikely high closed port; localhost immediately refuses.
    assert ibkr_options.is_ibkr_available("127.0.0.1", 65431, timeout=0.2) is False


def test_bs_gamma_and_solve_bs_iv_roundtrip():
    spot = 716.70
    strike = 717.0
    t_yr = 7.0 / 365.0
    true_iv = 0.26
    r = 0.04
    st = math.sqrt(t_yr)
    d1 = (math.log(spot / strike) + (r + 0.5 * true_iv * true_iv) * t_yr) / (true_iv * st)
    d2 = d1 - true_iv * st
    call_px = spot * ibkr_options._norm_cdf(d1) - strike * math.exp(-r * t_yr) * ibkr_options._norm_cdf(d2)

    solved = ibkr_options.solve_bs_iv(call_px, spot, strike, t_yr, is_call=True, r=r)
    assert solved is not None
    assert abs(solved - true_iv) < 0.002

    g = ibkr_options.bs_gamma(spot, strike, t_yr, true_iv)
    assert g is not None
    assert 0.01 < g < 0.02


def test_compute_spy_gex_prefers_ibkr_greeks_and_anchors_tail_iv():
    spot = 716.7
    exps = ["2026-12-04"]
    records = [
        # Dominant call and put covered directly by IBKR OPRA modelGreeks
        {"exp": "2026-12-04", "side": "call", "strike": 725.0, "oi": 20000.0, "yf_iv": 0.00001},
        {"exp": "2026-12-04", "side": "put", "strike": 700.0, "oi": 35000.0, "yf_iv": 0.00001},
        # Tail strike not queried on IBKR, with broken overnight Yahoo IV (0.00001) -> should use IBKR anchor IV
        {"exp": "2026-12-04", "side": "put", "strike": 690.0, "oi": 15000.0, "yf_iv": 0.00001},
    ]
    ibkr_map = {
        ("2026-12-04", "call", 725.0): {"iv": 0.22, "gamma": 0.012, "oi": None, "und_px": 716.8},
        ("2026-12-04", "put", 700.0): {"iv": 0.25, "gamma": 0.011, "oi": None, "und_px": 716.8},
    }

    res = ibkr_options.compute_spy_gex_from_records(
        spot_px=spot,
        exps=exps,
        records=records,
        ibkr_greeks_map=ibkr_map,
        now_d=date(2026, 11, 27),
    )
    assert res["source"] == "ibkr_opra"
    assert res["ibkr_greeks_contracts"] == 2
    assert res["gamma_contracts_used"] == 3  # tail strike also computed via IBKR anchor IV
    assert res["put_wall"] == 700.0
    assert res["call_wall"] == 725.0
    assert res["near_oi_pcr"] == 2.5
    assert res["net_gex_million"] < -50.0
    assert "负 Gamma" in res["gamma_regime"]


def test_deep_sentiment_gex_falls_back_to_yahoo_when_ibkr_offline():
    calls_df = pd.DataFrame([{"strike": 720.0, "openInterest": 12000.0, "impliedVolatility": 0.20}])
    puts_df = pd.DataFrame([{"strike": 710.0, "openInterest": 8000.0, "impliedVolatility": 0.22}])
    fake_chain = SimpleNamespace(calls=calls_df, puts=puts_df)

    class _FakeTicker:
        options = ("2026-12-04",)

        def option_chain(self, exp):
            return fake_chain

    with patch.object(deep_sentiment.yf, "Ticker", return_value=_FakeTicker()), patch(
        "src.ibkr_options.fetch_ibkr_spy_gex_and_walls", return_value=None
    ):
        res = deep_sentiment._compute_spy_gex_and_walls(716.7)

    assert res["source"] == "yahoo"
    assert res["put_wall"] == 710.0
    assert res["call_wall"] == 720.0
    assert res["gamma_contracts_used"] == 2
    assert res["net_gex_million"] is not None


def test_deep_sentiment_gex_uses_ibkr_when_available():
    expected = {
        "expirations": ["2026-12-04"],
        "spot": 716.8,
        "net_gex_million": -180.5,
        "gamma_contracts_used": 24,
        "ibkr_greeks_contracts": 20,
        "gamma_regime": "负 Gamma（放大杀跌波动）",
        "put_wall": 700.0,
        "call_wall": 730.0,
        "near_oi_pcr": 1.35,
        "source": "ibkr_opra",
    }

    class _FakeTicker:
        options = ("2026-12-04",)

        def option_chain(self, exp):
            return SimpleNamespace(
                calls=pd.DataFrame([{"strike": 730.0, "openInterest": 5000.0, "impliedVolatility": 0.0001}]),
                puts=pd.DataFrame([{"strike": 700.0, "openInterest": 6000.0, "impliedVolatility": 0.0001}]),
            )

    with patch.object(deep_sentiment.yf, "Ticker", return_value=_FakeTicker()), patch(
        "src.ibkr_options.fetch_ibkr_spy_gex_and_walls", return_value=expected
    ):
        res = deep_sentiment._compute_spy_gex_and_walls(716.7)

    assert res == expected


def test_cross_symbol_temp_uses_ibkr_and_falls_back_per_symbol():
    idx = pd.date_range("2026-01-01", periods=60, freq="B")
    base_df = pd.DataFrame({"Close": [100.0 + i * 0.1 for i in range(60)]}, index=idx)
    frames = {s: base_df for s in ("SPY", "AAPL", "MSFT", "BRK-B", "GOOGL", "AMZN", "COST", "SOXX", "SMH", "SOXL")}

    ibkr_partial = {
        "SPY": {"symbol": "SPY", "label": "标普大盘", "spot": 716.7, "atm_iv_pct": 22.3, "oi_pcr": 1.21, "exp": "2026-12-04", "dte": 7, "source": "ibkr_opra"},
        "AAPL": {"symbol": "AAPL", "label": "苹果权重", "spot": 355.6, "atm_iv_pct": 24.0, "oi_pcr": 0.88, "exp": "2026-12-04", "dte": 7, "source": "ibkr_opra"},
        "SMH": {"symbol": "SMH", "label": "半导体基准", "spot": 422.5, "atm_iv_pct": 62.9, "oi_pcr": 1.15, "exp": "2026-12-04", "dte": 7, "source": "ibkr_opra"},
        # SOXL intentionally omitted to verify per-symbol fallback to Yahoo
    }
    soxl_yf = {"symbol": "SOXL", "label": "3x 半导体", "spot": 32.02, "atm_iv_pct": 185.0, "oi_pcr": 0.65, "exp": "2026-12-04", "dte": 7, "source": "yahoo"}

    with patch("src.ibkr_options.fetch_ibkr_cross_symbol_temp", return_value=ibkr_partial), patch.object(
        deep_sentiment, "_fetch_symbol_opt_temp", return_value=soxl_yf
    ) as mock_yf:
        out = deep_sentiment.compute_soxl_resonance_layer(frames=frames, raw_metrics={"spy_last": 716.7}, fetch_options=True)

    opt_t = out["options_cross_temp"]
    assert opt_t["source"] == "ibkr_opra"
    assert len(opt_t["items"]) == 4
    by_sym = {x["symbol"]: x for x in opt_t["items"]}
    assert by_sym["SPY"]["source"] == "ibkr_opra"
    assert by_sym["SMH"]["atm_iv_pct"] == 62.9
    assert by_sym["SOXL"]["source"] == "yahoo"
    assert mock_yf.call_count == 1


def test_fetch_nasdaq_occ_records_and_pcr_parses_opra_json():
    fake_payload = {
        "data": {
            "table": {
                "rows": [
                    {"expirygroup": "November 30, 2026", "strike": None},
                    {"expirygroup": "", "strike": "710.00", "c_Openinterest": "1,200", "p_Openinterest": "3,600"},
                    {"expirygroup": "", "strike": "720.00", "c_Openinterest": "2,800", "p_Openinterest": "400"},
                    {"expirygroup": "", "strike": "500.00", "c_Openinterest": "9,999", "p_Openinterest": "9,999"},  # outside ±15%
                ]
            }
        }
    }

    class _FakeResp:
        status_code = 200

        def json(self):
            return fake_payload

    with patch.object(ibkr_options.requests, "get", return_value=_FakeResp()):
        recs = ibkr_options.fetch_nasdaq_occ_records("SPY", "2026-11-30", 716.7)
        pcr = ibkr_options.fetch_nasdaq_occ_pcr("SPY", "2026-11-30", 716.7)

    assert len(recs) == 4
    assert all(r["exp"] == "2026-11-30" for r in recs)
    assert pcr == 1.0  # (3600+400) / (1200+2800) = 1.0

