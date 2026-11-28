"""Regression cases for incomplete A-share market data and optional dashboard overlays."""
from datetime import date, datetime
import json

import pandas as pd
import pytest

from cn_panic import data, deep_sentiment as deep, web_dashboard as web

NOW = datetime(2026, 11, 27, 14, 30, tzinfo=deep.CN_TZ)
LIVE = {"zz1000_dd": -0.10, "hs300_dd": -0.05, "qvix": 20}


def prices(n):
    series = pd.Series([100.0] * n, index=pd.bdate_range(end=NOW.date(), periods=n).strftime("%Y-%m-%d"))
    return {code: series.copy() for code, *_ in (*deep.CN_FORTRESS_LEADERS, *deep.CN_BENCHMARKS)}


@pytest.mark.parametrize("row", [{"qvix": 45}, {"hs300_dd": 0, "qvix": 45},
                                 {"zz1000_dd": 0, "qvix": 45}, {"zz1000_dd": 0, "hs300_dd": 0}])
def test_pendulum_does_not_infer_missing_direction_or_options(row):
    cached = {"hs300_dd_pct": 0, "zz1000_dd_pct": 0}
    result = deep.compute_cn_human_pendulum(row, resonance=cached)
    assert result["insufficient_data"] and result["pendulum_score"] is None


def test_fomo_at_price_high_continuous_with_nearby_prices():
    def pressure(drawdown):
        result = deep.compute_cn_human_pendulum({**LIVE, "zz1000_dd": drawdown})
        return next(p["score"] for p in result["persona"]["pressures"] if p["key"] == "fomo")

    assert pressure(0) == pressure(-0.00001) == 18


def test_resonance_needs_two_current_benchmarks_and_annual_histories():
    sample = prices(300)
    sample["sh000852"].iloc[-1] = 75
    assert len(deep.compute_cn_resonance_layer(sample)["resonance_curve_60d"]) == 49
    for code, *_ in deep.CN_FORTRESS_LEADERS[:3]:
        sample[code] = sample[code].tail(251)
    partial = deep.compute_cn_resonance_layer(sample)
    assert partial["insufficient_data"] and partial["coverage"] == 3

    sample = prices(252)
    sample["sh000852"].iloc[-1] = 75
    for hs in (None, sample["sh000300"].tail(251), sample["sh000300"].shift(1, freq=None)):
        out = deep.compute_cn_resonance_layer({**sample, "sh000300": hs})
        assert out["insufficient_data"] and not out.get("summary")

    shifted = sample["sh000300"].copy()
    shifted.index = list(shifted.index[:-1]) + ["2099-01-01"]
    assert deep.compute_cn_resonance_layer({**sample, "sh000300": shifted})["insufficient_data"]


def test_same_contract_required_for_basis_pulse_but_not_index_rebound():
    old = {"im_contract": "IM2612", "im_basis_ann_pct": -16, "hs300_dd": -0.15}
    new = {"im_contract": "IM2703", "im_basis_ann_pct": 2, "hs300_dd": -0.15}
    rolled = deep.compute_cn_intraday_pulse([old, new])
    assert not rolled["active"] and rolled["basis_swing"] == 0
    resumed = deep.compute_cn_intraday_pulse([old, new, {**new, "im_contract": "IM2612"}])
    assert not resumed["active"]
    missing = deep.compute_cn_intraday_pulse([old, {**new, "im_contract": None}])
    assert not missing["active"] and missing["basis_swing"] is None
    moved = deep.compute_cn_intraday_pulse([old, {**new, "hs300_dd": -0.138}])
    assert moved["active"] and "基差" not in moved["tag"]
    stale = deep.compute_cn_intraday_pulse([old, {**old, "im_basis_ann_pct": 2}, {**old, "im_basis_ann_pct": None}])
    assert not stale["active"] and stale["basis_swing"] is None


@pytest.mark.parametrize("today,key,expected", [
    (date(2026, 2, 1), "股指期货", "2026-02-24"),
    (date(2026, 6, 1), "股指期货", "2026-06-22"),
    (date(2023, 1, 4), "50/300ETF", "2023-01-30"),
])
def test_delivery_calendar_rolls_closed_exchange_days(today, key, expected):
    event = next(e for e in deep.compute_cn_catalyst_calendar(today)["events"] if e["title"].startswith(key))
    assert event["date"] == expected


@pytest.mark.parametrize("day,expected", [
    (date(2026, 2, 24), "2025-11-21"),
    (date(2026, 7, 30), "2026-05-07"),
    (date(2026, 11, 27), "2026-08-28"),
])
def test_new_low_request_uses_exact_inclusive_exchange_window(monkeypatch, day, expected):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(day, datetime.min.time(), tzinfo=tz)

    class Client:
        def call_tool(self, name, args):
            interval = json.loads(args["params"])["qte_low_intvl"]
            assert interval["sDate"] == expected and interval["tradeDate"] == day.isoformat()
            header = "security_code,trade_date,qte_low,qte_low_intvl\n"
            return header + "\n".join(
                f"{args['universe']}{i:04},{day},{100 if i % 2 == 0 else 100.01},100"
                for i in range(600)
            )

    monkeypatch.setattr(data, "datetime", Clock)
    monkeypatch.setattr(data, "get_gangtise_client", lambda **_: Client())
    cache = {}
    assert data.fetch_eod_new_low_pct(cache) == 0.5
    metadata = cache["field_meta"]["new_low_pct"]
    assert metadata["sample_count"] == 1800
    assert (metadata["window_start"], metadata["window_end"]) == (expected, day.isoformat())
    assert metadata["window"] == "60_sessions_inclusive"
    recorded = {"new_low_pct": 0.5, "new_low_sample_count": 1800, "new_low_window_start": expected,
                "new_low_window_end": day.isoformat()}
    detail = next(f["detail"] for f in web._factors(recorded) if f["key"] == "new_low_pct")
    assert "1800" in detail and expected in detail and day.isoformat() in detail


def test_legacy_breadth_cache_and_record_do_not_claim_verified_window():
    cache = {"new_low_pct": 0.4, "field_meta": {"new_low_pct": {"observed_date": "2026-11-27"}}}
    assert data._daily_value(cache, "new_low_pct", NOW.date()) is None
    detail = next(f["detail"] for f in web._factors({"new_low_pct": "0.4"}) if f["key"] == "new_low_pct")
    assert "未核实" in detail


def test_cache_expiry_suppresses_stale_radar_in_live_pendulum(tmp_path):
    radar = deep.compute_cn_resonance_layer(prices(260))
    path = tmp_path / ".cn_deep_sentiment_cache.json"
    def read(age):
        path.write_text(json.dumps({"ts": NOW.timestamp() - age, "cn_resonance": radar}))
        return deep.get_cn_deep_sentiment(LIVE, data_dir=tmp_path, now=NOW)

    current, expired = read(deep.CACHE_TTL_SEC - 1), read(deep.CACHE_TTL_SEC)
    assert not current["stale"] and expired["stale"]
    assert expired["cn_resonance"] == current["cn_resonance"]
    assert current["human_pendulum"] != expired["human_pendulum"]
    assert expired["human_pendulum"] == deep.compute_cn_human_pendulum(LIVE)
    radar["as_of"] = "2025-11-27"
    assert read(0)["stale"]


@pytest.mark.parametrize("corruption", ["timestamp", "radar", "broken_count", "leader"])
def test_corrupt_cache_never_takes_down_main_dashboard(tmp_path, corruption):
    radar = deep.compute_cn_resonance_layer(prices(252))
    seed = {"ts": NOW.timestamp(), "cn_resonance": radar}
    if corruption == "timestamp":
        seed["ts"] = "bad"
    elif corruption == "radar":
        seed["cn_resonance"] = []
    elif corruption == "broken_count":
        radar["broken_count"] = "all"
    else:
        radar["leaders"][0]["dd_52w_pct"] = None
    (tmp_path / ".cn_deep_sentiment_cache.json").write_text(json.dumps(seed))
    out = web.get_cn_dashboard(tmp_path, NOW)
    assert set(out["engines"]) == {"stampede", "despair"}
    assert out["deep_sentiment"]["stale"] and out["deep_sentiment"]["cn_resonance"] is None


def test_optional_module_failure_isolated_from_dashboard(tmp_path, monkeypatch):
    def offline(*_, **__):
        raise ValueError("optional module failed")
    monkeypatch.setattr(web, "get_cn_deep_sentiment", offline)
    out = web.get_cn_dashboard(tmp_path, NOW)
    assert out["deep_sentiment"] is None and "stampede" in out["engines"]
    assert out["sandbox_inputs"] == {key: None for key, *_ in web.FACTORS}
