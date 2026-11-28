"""Unit tests for CN Model-Free 30d IV/Skew, CN chips/macro feeds, US slow-bear detector, Walk-Forward audit, and watchdog."""
from __future__ import annotations

from datetime import datetime
import math
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from cn_panic import chips_macro
from cn_panic import data as cn_data
from scripts import walk_forward_audit as wfa
from scripts import watchdog
from src import modules as us_modules


def _bs_price(s: float, k: float, t: float, r: float, sig: float, is_call: bool) -> float:
    st = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sig * sig) * t) / (sig * st)
    d2 = d1 - sig * st
    cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    if is_call:
        return s * cdf(d1) - k * math.exp(-r * t) * cdf(d2)
    return k * math.exp(-r * t) * cdf(-d2) - s * cdf(-d1)


def test_model_free_30d_iv_matches_synthetic_bs_surface():
    spot, r, true_sig = 3.00, 0.02, 0.22
    strikes = [round(2.40 + i * 0.05, 2) for i in range(25)]  # 2.40 .. 3.60

    def _chain(dte: int) -> dict[float, dict[str, float]]:
        t = dte / 365.0
        return {
            k: {
                "C": _bs_price(spot, k, t, r, true_sig, True),
                "P": _bs_price(spot, k, t, r, true_sig, False),
            }
            for k in strikes
        }

    var1 = cn_data.compute_model_free_variance(_chain(18), 18 / 365.0, r=r)
    var2 = cn_data.compute_model_free_variance(_chain(46), 46 / 365.0, r=r)
    assert var1 is not None and var2 is not None
    iv30 = cn_data.interpolate_30d_model_free_iv(18, var1, 46, var2)
    assert iv30 is not None
    assert abs(iv30 - 22.0) < 1.2


def test_cn_chips_macro_parsers_mocked():
    class _Resp:
        def __init__(self, payload, text=""):
            self.status_code = 200
            self._p = payload
            self.text = text

        def json(self):
            return self._p

    margin_json = {
        "result": {
            "data": [
                {"DIM_DATE": "2026-11-26 00:00:00", "RZYE": 2.1e12, "RZYEZB": 2.50, "RZJME": -150e8, "RZJME5D": -350e8}
            ]
        }
    }
    with patch.object(chips_macro.requests, "get", return_value=_Resp(margin_json)):
        m = chips_macro.fetch_cn_margin_stats()
    assert m is not None
    assert m["margin_balance_trillion"] == 2.1
    assert m["status_tag"] == "融资盘加速去杠杆"

    zt_json = {"data": {"tc": 180, "pool": [{"n": "龙头A", "lbc": 7}]}}
    dt_json = {"data": {"tc": 2, "pool": []}}
    with patch.object(chips_macro.requests, "get", side_effect=[_Resp(zt_json), _Resp(dt_json)]):
        lm = chips_macro.fetch_cn_limit_breadth()
    assert lm is not None
    assert lm["limit_up_count"] == 180
    assert lm["max_consecutive_boards"] == 7
    assert "普涨" in lm["status_tag"]


def test_slow_bear_grind_row_triggers_without_changing_stress_count():
    idx = pd.date_range("2025-01-01", periods=260, freq="B")
    # First 215 days flat at 100, then 45 days grinding down to 85 -> below MA200 for >30 days
    closes = [100.0] * 215 + [85.0] * 45
    spy_df = pd.DataFrame({"Close": closes}, index=idx)
    flat_df = pd.DataFrame({"Close": [100.0] * 260}, index=idx)
    frames = {
        "SPY": spy_df,
        "^MOVE": pd.DataFrame({"Close": [95.0] * 260}, index=idx),
        "^TNX": pd.DataFrame({"Close": [4.1] * 260}, index=idx),
        "JPY=X": pd.DataFrame({"Close": [150.0] * 260}, index=idx),
        "DX-Y.NYB": flat_df,
        "GLD": flat_df,
        "TLT": flat_df,
    }
    with patch("src.macro_liquidity.get_macro_liquidity", return_value=None):
        res = us_modules.compute_cross_asset_stress(
            frames=frames,
            raw_metrics={"spy_dd_pct": -0.15, "vix": 24.0, "hy_spread": 3.5},
        )
    assert res["total_checks"] == 5  # slow_bear_grind excluded from stress count
    sb = next(it for it in res["items"] if it["key"] == "slow_bear_grind")
    assert sb["stress"] is True
    assert sb["excluded_from_count"] is True
    assert "慢熊磨底预警" in sb["tag"]


def test_walk_forward_helpers_dedupe_and_plateau_verdict():
    dates = [f"2024-01-{i+1:02d}" for i in range(60)]
    mask = [i in (5, 6, 7, 30, 31) for i in range(60)]
    ev = wfa._dedupe_episodes(dates, mask, min_gap_days=20)
    assert ev == [5, 30]
    assert "稳健高原" in wfa._plateau_verdict([82.0, 85.0, 88.0, 86.0, 84.0])
    assert "敏感度偏高" in wfa._plateau_verdict([40.0, 65.0, 90.0])


def test_watchdog_detects_stalled_collector_and_respects_cooldown(tmp_path):
    # Simulate US regular session at 10:30 ET with missing intraday_scores.csv
    fake_now = datetime(2026, 11, 25, 10, 30, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(watchdog, "check_dual_market_health", return_value={"healthy": True, "issue_count": 0, "issues": []}):
        rep = watchdog.run_watchdog_checks(
            now=fake_now,
            check_services=False,
            us_data_dir=tmp_path,
            cn_data_dir=tmp_path,
        )
    assert rep["healthy"] is False
    assert any(it["code"] == "us_intraday_stalled" for it in rep["issues"])

    sent = []
    state_f = tmp_path / "wd_state.json"
    with patch.object(watchdog, "run_watchdog_checks", return_value=rep), patch.object(
        watchdog, "configured_channels", return_value=["desktop"]
    ):
        r1 = watchdog.dispatch_watchdog(notify=True, update_ledger=False, state_file=state_f, submit=lambda ch, t, b: sent.append((ch, t)))
        r2 = watchdog.dispatch_watchdog(notify=True, update_ledger=False, state_file=state_f, submit=lambda ch, t, b: sent.append((ch, t)))
    assert r1["alerted"] is True
    assert r2["alerted"] is False
    assert r2.get("suppressed_by_cooldown") is True
    assert len(sent) == 1
