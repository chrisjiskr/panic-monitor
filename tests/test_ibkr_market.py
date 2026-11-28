"""Unit tests for unified IBKR live market intelligence engine (all 5 feeds mocked, offline-safe)."""
from __future__ import annotations

from unittest.mock import patch

from src import data as us_data
from src import ibkr_market
from src.us_fallback import human_source_label, is_primary_source


def test_ibkr_sources_registered_as_primary():
    for src in ("ibkr_nbbo", "ibkr_cme", "ibkr_cboe"):
        assert is_primary_source(src) is True
        assert "IBKR" in human_source_label(src)


def test_shortable_and_liquidity_and_breadth_classifiers():
    assert ibkr_market.classify_shortable_status(50_000) == "极度紧缺"
    assert ibkr_market.classify_shortable_status(320_000) == "偏紧"
    assert ibkr_market.classify_shortable_status(7_100_000) == "充裕"
    assert ibkr_market.classify_shortable_status(None) == "待更新"

    assert ibkr_market.classify_liquidity_tag(0.5, 1200, is_regular=True) == "流动性充裕"
    assert ibkr_market.classify_liquidity_tag(2.5, 800, is_regular=True) == "点差偏宽"
    assert ibkr_market.classify_liquidity_tag(6.0, 100, is_regular=True) == "流动性紧张"
    assert ibkr_market.classify_liquidity_tag(1.4, 900, is_regular=False) == "流动性充裕"

    tag, note = ibkr_market.classify_nyse_breadth(tick_low=-1150, tick_last=-400, trin_last=2.15, trin_high=2.4)
    assert tag == "全市场极端抛压"
    assert "-1150" in note and "2.15" in note

    tag2, _ = ibkr_market.classify_nyse_breadth(tick_low=-450, tick_last=120, trin_last=1.05, trin_high=1.2)
    assert tag2 == "NYSE 广度均衡"


def test_pulse_cache_returns_none_when_ibkr_disabled_and_no_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ibkr_market, "PULSE_CACHE_FILE", tmp_path / ".ibkr_live_pulse.json")
    assert ibkr_market.get_ibkr_live_pulse(force_refresh=False, non_blocking=False) is None
    assert ibkr_market.get_ibkr_overnight_futures() is None
    assert ibkr_market.get_ibkr_live_quote("SPY") is None


def test_data_fetch_overnight_futures_and_extended_price_prefer_ibkr():
    fake_futs = {
        "ES=F": {"symbol": "ES=F", "contract": "ESZ6", "name": "标普期货", "last": 7321.0, "prev": 7195.75, "change_pct": 1.74, "source": "ibkr_cme"},
        "NQ=F": {"symbol": "NQ=F", "contract": "NQZ6", "name": "纳指期货", "last": 26740.25, "prev": 26100.25, "change_pct": 2.45, "source": "ibkr_cme"},
    }
    fake_quote = {"price": 729.32, "ts_et": "2026-11-27 03:08", "source": "ibkr_nbbo"}

    with patch("src.ibkr_market.get_ibkr_overnight_futures", return_value=fake_futs):
        got = us_data.fetch_overnight_futures()
    assert got["ES=F"]["source"] == "ibkr_cme"
    assert got["ES=F"]["last"] == 7321.0

    with patch("src.ibkr_market.get_ibkr_live_quote", return_value=fake_quote):
        got_q = us_data.fetch_extended_price("SPY")
    assert got_q == fake_quote
