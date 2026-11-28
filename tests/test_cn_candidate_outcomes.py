from datetime import date, datetime
from math import isclose

import pytest

from cn_panic import data
from cn_panic.candidate_outcomes import review_marks
from cn_panic.confirmation import session_dates
from cn_panic.round_history import _capture

DAYS = [d.isoformat() for d in session_dates(date(2025, 2, 5), date(2025, 8, 29))]
ASSETS = ("hs300", "zz1000")
T = 26


def example():
    # Signal is confirmed at 150/160; the next opens are both 100. The entry gap matters.
    points = [{"date": d, **{a: {"close":100, "ma20":99} for a in ASSETS}} for d in DAYS]
    points[T-2]["hs300"]["close"] = 98
    for asset, close in zip(ASSETS, (150, 160)):
        points[T][asset].update(close=close, ma20=102)
    bars = {d: {a: {"open":100, "low":95} for a in ASSETS} for d in DAYS}
    marks = [dict(date=DAYS[T], origin="replay", rounds=[dict(
        round_start=DAYS[T-8], via="both", first_pending=False,
        stable_date=DAYS[T], formal_dates=[DAYS[T]])])]
    watches = [dict(trigger_date=DAYS[T-3], repair_date=DAYS[T], status="repaired", data_pending=False)]
    return points, bars, marks, watches


def review(example, cutoff=None):
    points, bars, marks, watches = example
    return review_marks(points, marks, bars, watches, cutoff or DAYS[-1])[0]


def test_entry_close_intraday_and_same_day_basket_paths():
    sample = example()
    points, bars, _, watches = sample
    points[T+1]["hs300"]["close"] = 95
    bars[DAYS[T+1]]["hs300"]["low"] = 93
    points[T+2]["zz1000"]["close"] = 92
    bars[DAYS[T+2]]["zz1000"]["low"] = 89
    points[T+20]["hs300"]["close"] = 120
    points[T+60]["zz1000"]["close"] = 136
    watches.extend([watches[0], {**watches[0], "data_pending": True}])
    mark = review(sample)
    assert mark["entry_date"] == DAYS[T+1]
    short, long = mark["outcomes"]["20"], mark["outcomes"]["60"]
    assert (short["end_date"], long["end_date"]) == (DAYS[T+20], DAYS[T+60])
    assert short["equal_weight"] == {"return_pct":10, "close_low":{"pct":-4, "date":DAYS[T+2]}}
    assert long["equal_weight"]["return_pct"] == 18
    assert mark["classification"] == "false_bottom"
    assert short["breaches"] == {"hs300":DAYS[T+1], "zz1000":DAYS[T+2]}
    assert short["assets"]["hs300"]["close_low"] == {"pct":-5, "date":DAYS[T+1]}
    assert short["assets"]["zz1000"]["intraday_low"] == {"pct":-11, "date":DAYS[T+2]}
    assert mark["rounds"][0]["cross_date"] == DAYS[T-1] and mark["rounds"][0]["wait"] == 8
    assert mark["formal_windows"] == [{"date":DAYS[T-3], "elapsed":3}]
    assert isclose(mark["evidence"]["zz1000"]["ma_change_pct"], 100*(102/99-1))


def test_only_twenty_day_closing_threshold_defines_false_bottom():
    sample = example()
    points, bars, *_ = sample
    bars[DAYS[T+5]]["hs300"]["low"] = 85
    points[T+21]["zz1000"]["close"] = 80
    bars[DAYS[T+21]]["zz1000"]["low"] = 70
    mark = review(sample)
    short = mark["outcomes"]["20"]
    assert mark["classification"] == "no_breach" and short["breaches"] == {}
    assert short["assets"]["hs300"]["intraday_low"]["pct"] == -15
    assert short["equal_weight"]["close_low"] == {"pct":0, "date":None}
    assert mark["outcomes"]["60"]["breaches"] == {"zz1000":DAYS[T+21]}


def test_today_and_immature_windows_do_not_reveal_future_dates_or_returns():
    sample = example()
    today = review(sample, DAYS[T])
    assert today["entry_date"] is None and all(v is None for v in today["opening"].values())
    pending = review(sample, DAYS[T+19])
    assert pending["classification"] == "immature"
    assert pending["outcomes"]["20"]["sessions"] == 19
    assert pending["outcomes"]["20"]["assets"] == {} and pending["outcomes"]["60"]["equal_weight"] is None
    mature = review(sample, DAYS[T+20])
    assert mature["outcomes"]["20"]["equal_weight"]["return_pct"] == 0
    assert mature["outcomes"]["60"]["end_date"] is None


def test_missing_open_missing_low_missing_trading_session_and_known_breach():
    sample = example()
    points, bars, *_ = sample
    del bars[DAYS[T+1]]["hs300"]["open"]
    bars[DAYS[T+5]]["zz1000"]["low"] = 101  # above close/open, invalid
    del points[T+4]
    mark = review(sample)
    short = mark["outcomes"]["20"]
    assert short["assets"]["hs300"]["return_pct"] is None and short["equal_weight"]["return_pct"] is None
    assert short["assets"]["zz1000"] == {"return_pct":0, "close_low":None, "intraday_low":None}
    assert mark["classification"] == "missing"
    points[T+1]["zz1000"]["close"] = 95
    assert review(sample)["classification"] == "false_bottom"


def test_only_completed_bars_are_persisted_and_old_cache_can_be_extended(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 26, 10, 45, tzinfo=data.CN_TZ)
    monkeypatch.setattr(data, "datetime", Clock)
    fresh = {}
    data._take_daily_bars(fresh, "sh000300", ["2026-11-24","2026-11-25","2026-11-26"],
                          [100]*3, [98]*3, opens=[99,500,99], lows=[90,99,90])
    assert fresh["review_ranges"]["sh000300"] == {"2026-11-24":{"open":99, "low":90}}
    state = {"closes":{}, "factors":{}}
    _capture(state, fresh, "2026-11-23")
    assert "review_ranges" not in state
    _capture(state, fresh, "2026-11-25")
    _capture(state, {"review_ranges":{"sh000300":{"2026-11-24":{"low":89}}}}, "2026-11-25")
    assert state["review_ranges"] == {"2026-11-24":{"hs300":{"open":99, "low":89}}}
