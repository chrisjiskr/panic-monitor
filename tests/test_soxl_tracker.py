"""Unit tests for SOXL 24h all-session price tracker (offline-safe)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from src import soxl_tracker

ET = ZoneInfo("America/New_York")


def test_classify_soxl_session_all_four_windows():
    assert soxl_tracker.classify_soxl_session(datetime(2026, 11, 27, 2, 15, tzinfo=ET))[0] == "overnight"
    assert soxl_tracker.classify_soxl_session(datetime(2026, 11, 27, 6, 30, tzinfo=ET))[0] == "premarket"
    assert soxl_tracker.classify_soxl_session(datetime(2026, 11, 25, 11, 0, tzinfo=ET))[0] == "regular"
    assert soxl_tracker.classify_soxl_session(datetime(2026, 11, 25, 17, 45, tzinfo=ET))[0] == "afterhours"
    assert soxl_tracker.classify_soxl_session(datetime(2026, 11, 26, 18, 30, tzinfo=ET), is_overnight_exchange=True)[0] == "overnight"


def test_merge_all_session_bars_prefers_smart_on_overlap_and_sorts():
    p_smart = soxl_tracker._bar_to_point(datetime(2026, 11, 25, 19, 55, tzinfo=ET), 33.19, 33.25, 33.10, 12000, is_overnight=False)
    p_ov_dup = soxl_tracker._bar_to_point(datetime(2026, 11, 25, 19, 55, tzinfo=ET), 33.00, 33.00, 33.00, 100, is_overnight=True)
    p_ov_new = soxl_tracker._bar_to_point(datetime(2026, 11, 27, 3, 45, tzinfo=ET), 36.72, 36.80, 36.60, 4500, is_overnight=True)

    merged = soxl_tracker.merge_all_session_bars([p_smart], [p_ov_dup, p_ov_new])
    assert len(merged) == 2
    assert merged[0]["price"] == 33.19
    assert merged[0]["session"] == "afterhours"
    assert merged[1]["price"] == 36.72
    assert merged[1]["session"] == "overnight"


def test_soxl_tracker_disabled_returns_none_in_tests():
    assert soxl_tracker.get_soxl_live_tracker(force_refresh=False, non_blocking=False) is None


def test_pick_live_price_rejects_stale_handoff_print():
    # At 04:00 ET premarket open, last print can lag tight NBBO by $0.44 -> prefer live mid
    assert soxl_tracker.pick_live_price(last=37.64, bid=37.20, ask=37.21, close_px=32.02) == 37.20
    # When last is inside NBBO, keep exact last trade
    assert soxl_tracker.pick_live_price(last=37.14, bid=37.13, ask=37.15, close_px=32.02) == 37.14

