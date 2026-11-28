import csv
from datetime import date, datetime

import pytest

from scripts import web_server as web
from scripts.run_daily import _is_us_early_close, _is_us_market_holiday


@pytest.mark.parametrize("missing,coverage", [("vix", .75), ("drawdown_pct", .80), ("both", .55)])
def test_incomplete_cached_snapshot_pauses_rating(monkeypatch, tmp_path, missing, coverage):
    monkeypatch.setattr(web, "DATA_DIR", tmp_path)
    monkeypatch.setattr(web, "_system_health_info", lambda **kw: {})
    monkeypatch.setattr(web, "get_all_modules", lambda **kw: {})
    monkeypatch.setattr(web, "get_deep_sentiment", lambda **kw: {})
    row = dict(date="2026-11-25", vix=28.29, drawdown_pct=-.083, vix_term_ratio=1.076,
               vvix=115.38, tech_drawdown_pct=-.4148, hy_spread=3.63, fear_greed=15.2)
    for key in ("vix", "drawdown_pct"):
        if missing in (key, "both"):
            row[key] = ""
    with (tmp_path / "scores.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=row)
        writer.writeheader()
        writer.writerow(row)
    snap = web.get_fast_snapshot()
    assert snap["score"]["total"] is None and snap["score"]["valid"] is False
    assert snap["score"]["display_level"] == "UNKNOWN" and snap["score"]["weight_coverage"] == coverage
    assert snap["confirmation"]["confidence"] is None and not snap["confirmation"]["all_pass"]
    assert snap["regime"] == {}
    for raw, factor, column in (("vix", "vix", "vix"), ("spy_dd_pct", "drawdown", "drawdown_pct")):
        if missing in (column, "both"):
            assert snap["raw_metrics"][raw] is None and factor in snap["score"]["missing"]
            assert snap["sources"][factor] == "missing"


def test_historical_nyse_sessions_and_early_close():
    dates = ("2015-06-19", "2016-06-20", "2017-06-19", "2018-06-19", "2019-06-19",
             "2020-06-19", "2021-06-18", "2021-12-31")
    assert all(not _is_us_market_holiday(date.fromisoformat(d)) for d in dates)
    assert _is_us_market_holiday(date(2022, 6, 20))
    assert _is_us_early_close(date(2026, 11, 27))


def test_intraday_gap_excludes_holiday_and_respects_early_close():
    def sample(day, hour):
        return {"market_date": day, "ts_et": day + " " + hour}
    rows = [sample("2026-11-25", "09:31:00"), sample("2026-11-25", "10:27:33"),
            sample("2026-11-27", "09:30:00"), sample("2026-11-27", "12:30:00")]
    now = datetime(2026, 11, 27, 18, tzinfo=web.ET_TZ)
    gaps = web._intraday_gaps(rows, now)
    assert {"day":"2026-11-25", "from_et":"10:27", "to_et":"16:00"} in gaps
    assert gaps[-1] == {"day":"2026-11-27", "from_et":"12:30", "to_et":"13:00"}
    assert all(g["day"] != "2026-11-26" for g in gaps)


def test_gap_starts_after_first_retained_sample():
    rows = [{"market_date": "2026-11-23", "ts_et": "2026-11-23 21:46:00"}]
    now = datetime(2026, 11, 24, 10, 15, tzinfo=web.ET_TZ)
    assert web._intraday_gaps(rows, now) == [{"day":"2026-11-24", "from_et":"09:30", "to_et":"10:15"}]
