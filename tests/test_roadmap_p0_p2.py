"""Unit tests for P0-P2 roadmap: Sina ATM IV backup, CN pulse/overheat alerts,
US/CN overheat monitors, silent-outage health checks, and signal outcome ledger."""
from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime

import pytest

from cn_panic import data as cn_data
from cn_panic import deep_sentiment as cn_ds
from cn_panic import notify_rounds as cn_notify
from cn_panic.delivery_store import connect
from scripts import notify_us
from src import euphoria as us_euph
from src import health_ledger as hl


def test_bs_iv_roundtrip_and_qvix_sina_fallback(monkeypatch, tmp_path):
    # Pure Black-Scholes roundtrip accuracy for both call and put
    spot, strike, t_yr, true_sigma = 3.00, 3.00, 30 / 365.0, 0.24
    c_px = cn_data._bs_option_price(spot, strike, t_yr, true_sigma, is_call=True)
    p_px = cn_data._bs_option_price(spot, strike, t_yr, true_sigma, is_call=False)
    assert abs(cn_data._solve_bs_iv(c_px, spot, strike, t_yr, True) - 24.0) < 0.05
    assert abs(cn_data._solve_bs_iv(p_px, spot, strike, t_yr, False) - 24.0) < 0.05

    # When optbbs & akshare both fail, fetch_intraday_qvix seamlessly falls back to Sina ATM IV
    now = datetime(2026, 11, 27, 14, 30, tzinfo=cn_data.CN_TZ)
    monkeypatch.setattr(cn_data, "_fetch_optbbs_min_vix", lambda fn: None)
    monkeypatch.setattr(cn_data, "_try_import_akshare", lambda: None)
    monkeypatch.setattr(cn_data, "_fetch_sina_etf_atm_iv", lambda dt: {"50": (17.2, None, now), "300": (22.4, None, now)})
    monkeypatch.setattr(cn_data, "save_daily_cache", lambda c: None)
    monkeypatch.setattr(cn_data, "datetime", type("DT", (datetime,), {"now": classmethod(lambda cls, tz=None: now)}))

    res = cn_data.fetch_intraday_qvix({})
    assert res["qvix"] == 22.4
    assert res["qvix_50"] == 17.2
    assert res["qvix_300"] == 22.4
    assert res["qvix_source"] in ("ATM_IV(50/300ETF)", "iVIX_MF(50/300ETF)")


def test_us_and_cn_overheat_evaluators_and_us_cooldown(tmp_path):
    # US overheat: 4/4 criteria met -> active OVERHEAT
    us_hot = us_euph.evaluate_us_overheat(
        {"vix": 12.1, "vvix": 88.0, "drawdown": {"drawdown_pct": -0.01}, "fear_greed": {"score": 84.0}},
        {"human_pendulum": {"pendulum_score": 68.0, "insufficient_data": False}},
    )
    assert us_hot["active"] is True and us_hot["level"] == "OVERHEAT" and us_hot["hit_count"] == 4

    # US calm/panic -> not overheat
    us_calm = us_euph.evaluate_us_overheat({"vix": 28.0, "drawdown": {"drawdown_pct": -0.10}})
    assert us_calm["active"] is False and us_calm["level"] == "CALM"

    # CN overheat: 4/4 criteria met -> active OVERHEAT
    cn_hot = cn_ds.evaluate_cn_overheat({
        "vol_drought_pctile": 93.0, "hs300_dd": -0.02, "zz1000_dd": -0.03,
        "erp": 3.9, "im_basis_ann_pct": 1.5, "sse_pcr": 0.68,
    })
    assert cn_hot["active"] is True and cn_hot["level"] == "OVERHEAT"

    # US notify_us overheat cooldown (5 natural days)
    with closing(connect(tmp_path, notify_us.DB)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS scan_state(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            base_scan = {
                "MARKET_DATE": "2026-11-24", "LEVEL": "CALM", "SCORE": "12.0", "VALID": "true",
                "IS_EXTENDED": "false", "OVERHEAT": "true", "OVERHEAT_SUMMARY": "低波贪婪过热",
                "OBSERVED_HHMM": "1530",
            }
            notify_us.record_scan(db, tmp_path, base_scan, 1530, False, ["desktop"])
            # 2 days later -> suppressed by 5-day cooldown
            notify_us.record_scan(db, tmp_path, {**base_scan, "MARKET_DATE": "2026-11-26"}, 1530, False, ["desktop"])
            # 6 days later -> allowed
            notify_us.record_scan(db, tmp_path, {**base_scan, "MARKET_DATE": "2026-11-30"}, 1530, False, ["desktop"])
            rows = db.execute("SELECT id FROM inbox WHERE kind='overheat' ORDER BY id").fetchall()
            assert [r["id"] for r in rows] == ["overheat/2026-11-24", "overheat/2026-11-30"]


def test_cn_auxiliary_pulse_and_overheat_notifications(tmp_path, monkeypatch):
    # Write a realistic intraday squeeze file on a valid trading day (2026-11-27)
    intra = tmp_path / "cn_intraday_scores.csv"
    with intra.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[
            "ts_cn", "market_date", "im_contract", "im_basis_ann_pct",
            "hs300_dd", "zz1000_dd", "vol_drought_pctile", "erp", "sse_pcr",
        ])
        w.writeheader()
        w.writerow({
            "ts_cn": "2026-11-27 09:35:00", "market_date": "2026-11-27",
            "im_contract": "IM2612", "im_basis_ann_pct": -18.5,
            "hs300_dd": -0.23, "zz1000_dd": -0.38, "vol_drought_pctile": 30, "erp": 6.1, "sse_pcr": 0.95,
        })
        w.writerow({
            "ts_cn": "2026-11-27 14:05:00", "market_date": "2026-11-27",
            "im_contract": "IM2612", "im_basis_ann_pct": 4.2,
            "hs300_dd": -0.20, "zz1000_dd": -0.34, "vol_drought_pctile": 31, "erp": 5.9, "sse_pcr": 0.85,
        })

    sent = []
    monkeypatch.setattr(cn_notify, "configured_channels", lambda: {"desktop": True})
    now = datetime(2026, 11, 27, 14, 10, tzinfo=cn_data.CN_TZ)
    r1 = cn_notify.dispatch_auxiliary_signals(
        tmp_path, now=now, submit=lambda ch, cfg, title, body, urgent, **kw: (sent.append((ch, title)), ("submitted", "ok"))[1]
    )
    assert r1["enqueued"] == ["pulse/2026-11-27/squeeze"]
    assert len(sent) == 1

    # Second call same day must be idempotent (no duplicate push!)
    r2 = cn_notify.dispatch_auxiliary_signals(
        tmp_path, now=now, submit=lambda ch, cfg, title, body, urgent, **kw: (sent.append((ch, title)), ("submitted", "ok"))[1]
    )
    assert r2["enqueued"] == []
    assert len(sent) == 1


def test_silent_outage_health_check_and_alert_dedup(tmp_path, monkeypatch):
    us_dir = tmp_path / "us"
    cn_dir = tmp_path / "cn"
    us_dir.mkdir()
    cn_dir.mkdir()
    now = datetime(2026, 11, 27, 15, 30, tzinfo=hl.CN_TZ)

    # Healthy data -> zero issues, zero alerts
    (us_dir / "scores.csv").write_text("date,vix,drawdown_pct,vix_term_ratio,hy_spread,fear_greed\n2026-11-25,20,-0.05,0.95,3.5,45\n2026-11-26,21,-0.06,0.96,3.6,42\n")
    (cn_dir / "cn_scores.csv").write_text("date,qvix,im_basis_ann_pct,sse_pcr,erp,vol_drought_pctile\n2026-11-26,18,-10,0.9,5.8,30\n2026-11-27,19,-8,0.88,5.7,32\n")
    rep_ok = hl.check_dual_market_health(us_dir, cn_dir, now=now)
    assert rep_ok["healthy"] is True

    # Simulate 2 consecutive days of missing CN QVIX
    (cn_dir / "cn_scores.csv").write_text("date,qvix,im_basis_ann_pct,sse_pcr,erp,vol_drought_pctile\n2026-11-26,,-10,0.9,5.8,30\n2026-11-27,,-8,0.88,5.7,32\n")
    rep_bad = hl.check_dual_market_health(us_dir, cn_dir, now=now)
    assert rep_bad["healthy"] is False
    assert any(i["code"] == "cn_missing_qvix" for i in rep_bad["issues"])

    sent = []
    monkeypatch.setattr(hl, "configured_channels", lambda: {"desktop": True})
    a1 = hl.dispatch_health_alert_if_needed(
        us_dir, cn_dir, now=now, submit=lambda ch, cfg, title, body, urgent, **kw: (sent.append(title), ("submitted", "ok"))[1]
    )
    a2 = hl.dispatch_health_alert_if_needed(
        us_dir, cn_dir, now=now, submit=lambda ch, cfg, title, body, urgent, **kw: (sent.append(title), ("submitted", "ok"))[1]
    )
    assert a1["alerted"] is True and a2["alerted"] is False and len(sent) == 1


def test_signal_outcome_ledger_strict_full_windows(tmp_path):
    us_dir = tmp_path / "us"
    cn_dir = tmp_path / "cn"
    us_dir.mkdir()
    cn_dir.mkdir()

    # Build 25 trading days of US prices: day 0 = 100, day 5 = 110 (+10%), day 20 = 120 (+20%), min = 95 (-5%)
    rows = ["date,spy,soxl"]
    for i in range(25):
        px = 95.0 if i == 2 else (110.0 if i == 5 else (120.0 if i == 20 else 100.0 + i * 0.5))
        rows.append(f"2026-01-{i + 1:02d},{px},{px * 0.5}")
    (us_dir / "analog_extra_history.csv").write_text("\n".join(rows))

    with closing(connect(us_dir, notify_us.DB)) as db, db:
        db.execute(
            "INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
            ("confirmed/2026-01-01", "us", "confirmed", "2026-01-01", "2026-01-01", "100% 确认", "body", 1, "2026-01-01"),
        )

    out_file = us_dir / "signal_outcomes_ledger.json"
    ledger = hl.build_signal_outcome_ledger(us_dir, cn_dir, output_path=out_file)
    assert out_file.is_file()
    ev = ledger["us_events"][0]
    assert ev["spy"]["d5"]["ret_pct"] == 10.0
    assert ev["spy"]["d5"]["mae_pct"] == -5.0
    assert ev["spy"]["d20"]["ret_pct"] == 20.0
    assert ev["spy"]["d60"] is None  # Strictly incomplete window must remain None!


def test_fed_net_liquidity_computation():
    import pandas as pd
    from src import macro_liquidity as ml

    idx = pd.date_range("2026-01-07", periods=15, freq="W-WED")
    walcl = pd.Series([7_000_000.0] * 15, index=idx)  # $7.0T in $M
    tga = pd.Series([800_000.0 + i * 20_000.0 for i in range(15)], index=idx)  # TGA draining liquidity
    rrp = pd.Series([100.0] * 15, index=idx)  # $100B
    dgs2 = pd.Series([4.10 + i * 0.02 for i in range(25)], index=pd.date_range("2026-03-01", periods=25, freq="B"))

    out = ml.compute_fed_net_liquidity(walcl, tga, rrp, dgs2)
    assert out["insufficient_data"] is False
    assert out["chg_13w_b"] <= -150.0
    assert out["regime_tag"] == "流动性收缩压制"
    assert out["stress"] is True

