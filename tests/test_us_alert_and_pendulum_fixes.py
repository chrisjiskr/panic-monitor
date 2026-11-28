from collections import Counter
import json
import sqlite3
import threading
import time

import pandas as pd
import pytest
from scripts import notify_us as alerts
from src import deep_sentiment as ds


def alert_scan(**changes):
    return dict(dict(MARKET_DATE="2026-11-25", LEVEL="BUY", REGIME="恐慌", VALID="true", SCORE="83.2",
                     BUY_CONF="100.0", ALL_PASS="true", IS_EXTENDED="false"), **changes)


@pytest.mark.parametrize("confirmed", [True, False])
def test_us_confirmation_retries_only_failed_channel_after_signal_fades(tmp_path, monkeypatch, confirmed):
    channels = {"desktop": None, "bark": "stub", "telegram": "stub"}
    calls = Counter()

    def submit(channel, *args, market, event_id):
        assert market == "us"
        calls[channel] += 1
        if channel == "bark" and calls[channel] == 1:
            return "retry", "rejected"
        if channel == "telegram":
            return "unknown", "no receipt"
        return "submitted", "accepted"

    monkeypatch.setattr(alerts, "configured_channels", lambda: channels)
    monkeypatch.setattr(alerts, "submit_channel", submit)
    signal = alert_scan() if confirmed else alert_scan(ALL_PASS="false", BUY_CONF="83.1")
    alerts.dispatch(tmp_path, signal, 1550)
    assert sum(calls.values()) == 3
    alerts.dispatch(tmp_path, alert_scan(LEVEL="UNKNOWN", VALID="false", MARKET_DATE=""), 1551)
    alerts.dispatch(tmp_path, signal, 1552)
    assert calls == {"desktop": 1, "bark": 2, "telegram": 1}
    assert (tmp_path / ".last_level").read_text().strip() == "BUY"
    with sqlite3.connect(tmp_path / alerts.DB) as db:
        assert db.execute("select kind from inbox").fetchall() == [("confirmed" if confirmed else "progress80",)]


def test_us_confirm_legacy_and_extended_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "configured_channels", lambda: {"desktop": None})
    sent = []
    monkeypatch.setattr(alerts, "submit_channel", lambda *a, **kw: (sent.append(kw["event_id"]) or ("submitted", "ok")))
    (tmp_path / ".last_level").write_text("BUY")
    (tmp_path / ".last_all_pass_date").write_text("2026-11-24")
    for day, hhmm, extended in [("2026-11-24", 1540, False), ("2026-11-25", 1529, False), ("2026-11-25", 1610, True)]:
        alerts.dispatch(tmp_path, alert_scan(MARKET_DATE=day, IS_EXTENDED=str(extended).lower()), hhmm)
    with sqlite3.connect(tmp_path / alerts.DB) as db:
        assert db.execute("SELECT status FROM channels").fetchall() == [("unknown",)]
        assert not sent
    alerts.dispatch(tmp_path, alert_scan(), 1530)
    alerts.dispatch(tmp_path, alert_scan(), 1540)
    with sqlite3.connect(tmp_path / alerts.DB) as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone()[0] == 2
    assert sent == ["confirmed/2026-11-25"]


def test_all_channels_fail_then_retry_once_without_a_new_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "configured_channels", lambda: {"desktop": None, "bark": "stub"})
    calls = Counter()

    def submit(channel, *args, **kwargs):
        calls[channel] += 1
        return ("retry", "rejected") if calls[channel] == 1 else ("submitted", "accepted")

    monkeypatch.setattr(alerts, "submit_channel", submit)
    assert alerts.dispatch(tmp_path, alert_scan(), 1550) == {"retry": 2}
    assert alerts.dispatch(tmp_path, {}, 0) == {"submitted": 2}
    assert alerts.dispatch(tmp_path, alert_scan(), 1552) == {"submitted": 2}
    assert calls == {"desktop": 2, "bark": 2}


@pytest.mark.parametrize("cutoff", [1230, 1530])
def test_close_lock_uses_sample_time_when_fetch_crosses_boundary(tmp_path, monkeypatch, cutoff):
    monkeypatch.setattr(alerts, "configured_channels", lambda: {})
    alerts.dispatch(tmp_path, alert_scan(OBSERVED_HHMM=str(cutoff), CLOSE_LOCK_HHMM=str(cutoff)), cutoff-1)
    with sqlite3.connect(tmp_path / alerts.DB) as db:
        assert db.execute("SELECT kind FROM inbox").fetchall() == [("confirmed",)]


def test_late_scan_and_falling_confirmation_do_not_resend(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "configured_channels", lambda: {})
    alerts.dispatch(tmp_path, alert_scan(ALL_PASS="false", BUY_CONF="50"), 1300)
    alerts.dispatch(tmp_path, alert_scan(LEVEL="CALM", ALL_PASS="false", BUY_CONF="30"), 1250)
    alerts.dispatch(tmp_path, alert_scan(ALL_PASS="false", BUY_CONF="50"), 1301)
    alerts.dispatch(tmp_path, alert_scan(), 1540)
    alerts.dispatch(tmp_path, alert_scan(ALL_PASS="false", BUY_CONF="85"), 1541)
    with sqlite3.connect(tmp_path / alerts.DB) as db:
        assert db.execute("SELECT kind FROM inbox ORDER BY rowid").fetchall() == [("level",), ("confirmed",)]


def test_refused_connection_can_retry_but_lost_receipt_stays_unknown(monkeypatch):
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError
    from cn_panic import delivery_channels as channels

    for error, status in ((requests.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused"))), "retry"),
                          (requests.ReadTimeout(), "unknown")):
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(channels.notify_mobile, "post_bark", fail)
        assert channels.submit_channel("bark", "stub", "test", "test", False, event_id="e", market="us")[0] == status


def test_historical_proxy_requires_five_and_uses_per_outcome_denominator(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "DATA_DIR", tmp_path)
    days = pd.bdate_range("2023-01-03", periods=204).strftime("%Y-%m-%d")
    frame = pd.DataFrame(dict(date=days, spy=100., spy_dd=0., soxx_dd=0., spy_fwd60=.1, soxl_fwd60=.2,
                              spy_fwd252=.1, soxl_fwd252=.3, soxl_dd60=-.05))
    frame.loc[200, "soxl_fwd252"] = None
    frame.loc[201, "spy_fwd60"] = None
    frame.to_csv(tmp_path / "analog_extra_history.csv", index=False)
    pd.DataFrame(dict(Date=days[:-2], vix=11., hy_spread=3., fear_greed=90.)).to_csv(
        tmp_path / "backtest_history.csv", index=False)
    result = ds._compute_pendulum_historical_proof()
    assert result["available_factor_counts"].get("2") == 2
    assert result["sample_days"] == 3 and result["excluded_partial_days"] == 201
    euphoria = next(b for b in result["buckets"] if b["key"] == "euphoria")
    assert [euphoria[k] for k in ("days","n_spy_60d","n_soxl_60d","n_spy_1y","n_soxl_1y")] == [3,2,3,3,2]


@pytest.mark.parametrize("gex,iv,expected", [(500, 10, "正 Gamma"), (-500, 50, "负 Gamma"), (None, 30, "实现波动率")])
def test_realized_vol_does_not_infer_gamma_or_iv_premium(gex, iv, expected):
    layer = ds.compute_human_pendulum_layer({}, {"gex": {"net_gex_million": gex}}, {}, {},
        {"fortress": {"stage": 1}, "soxl_telemetry": {"soxx_rv20_pct": 50},
         "options_cross_temp": {"items": [{"symbol":"SMH","atm_iv_pct":iv},{"symbol":"SPY","atm_iv_pct":30}]}}, {})
    obs = layer["wall_street"]
    assert expected in obs["mechanism_tag"]
    assert ("高 20.0" if iv > 30 else "低 20.0" if iv < 30 else "相差 0.0") in obs["observations"][0]
    if gex is None:
        assert "Gamma" not in obs["mechanism_tag"]


def test_deep_async_failed_refresh_is_stale_and_backs_off(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(ds, "DEEP_CACHE_FILE", cache)
    cache.write_text(json.dumps({"ts": time.time()-5000, "payload":{"updated_at":"old"}}))
    calls = []
    done = threading.Event()

    def failure(metrics):
        calls.append(1)
        done.set()
        return {"stale": True}

    monkeypatch.setattr(ds, "_compute_and_save_deep", failure)
    ds.get_deep_sentiment({}, non_blocking=True)
    assert done.wait(1)
    deadline = time.monotonic() + 2
    while ds._DEEP_REFRESHING and time.monotonic() < deadline:
        time.sleep(.001)
    for _ in range(3):
        payload = ds.get_deep_sentiment({}, non_blocking=True)
        assert payload["updated_at"] == "old" and payload["stale"] and not payload["updating"]
        assert payload["retry_after_seconds"] > 0
    assert len(calls) == 1
    monkeypatch.setattr(ds, "_DEEP_LAST_FAILURE", (cache, time.time()-500, {}))
    done.clear()
    ds.get_deep_sentiment({}, non_blocking=True)
    assert done.wait(1) and len(calls) == 2


def test_old_or_malformed_pendulum_cache_is_not_fresh(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(ds, "DEEP_CACHE_FILE", cache)
    cache.write_text(json.dumps({"ts":time.time(), "payload":{"human_pendulum":{}}}))
    assert ds._read_cache_entry()[0] == 0
    cache.write_text('{"ts": 1, "payload": {"options_micro": {"gex": NaN}}}')
    assert ds._read_cache_entry() == (0., None)


def test_fresh_calculation_survives_disk_write_failure(monkeypatch):
    partial = {"updated_at":"new", "stale":False, "persistence_failed":True}
    monkeypatch.setattr(ds, "_DEEP_LAST_FAILURE", (ds.DEEP_CACHE_FILE, time.time(), partial))
    view = ds._retry_view({"updated_at":"old"})
    assert view["updated_at"] == "new" and not view["stale"] and view["cache_source"] == "memory"
    assert view["retry_after_seconds"] > 0 and not view["updating"]
