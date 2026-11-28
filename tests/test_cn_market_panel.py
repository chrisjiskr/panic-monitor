import csv
import gzip
import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from cn_panic.confirmation import session_dates
from cn_panic.market_panel import get_market_panel


CN = ZoneInfo("Asia/Shanghai")
DAYS = [d.isoformat() for d in session_dates(date(2025, 1, 2), date(2025, 10, 31))]
EMPTY = "no-file.csv.gz"


def write_book(directory, rows, watches=()):
    (directory / "cn_rounds.json").write_text(json.dumps({
        "window_closes": rows, "watches": [{"trigger_date":x} for x in watches]}))


def fake_archive(path, dates):
    with gzip.open(path, "wt", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["date","hs300","zz1000"])
        writer.writeheader()
        writer.writerows({"date":d,"hs300":100+i,"zz1000":300+i} for i,d in enumerate(dates))


def at(day, hour):
    return datetime.fromisoformat(f"{day}T{hour}:00:00").replace(tzinfo=CN)


def test_finalized_source_precedence_warm_up_and_future_filter(tmp_path):
    archive = tmp_path / "frozen.csv.gz"
    fake_archive(archive, DAYS)
    window_rows = {DAYS[144]:{"hs300":500, "zz1000":400}, DAYS[145]:{"hs300":999, "zz1000":999}}
    write_book(tmp_path, window_rows, [DAYS[125], DAYS[145]])
    journal = tmp_path / "cn_close_backfill.json"
    journal.write_text(json.dumps({"closes":{DAYS[144]: {"hs300":550.1}}}))
    snapshot = get_market_panel(tmp_path, at(DAYS[145],"14"), archive=archive)
    assert snapshot["as_of"] == snapshot["expected_close"] == DAYS[144]
    assert len(snapshot["points"]) == 120
    latest = snapshot["points"][-1]
    assert latest["hs300"]["close"] == 550.1 and latest["zz1000"]["close"] == 400
    assert latest["hs300"]["ma20"] == pytest.approx((sum(range(225,244))+550.1)/20)
    assert snapshot["points"][0]["hs300"]["ma20"] == pytest.approx(sum(range(106,126))/20)
    assert [r["date"] for r in snapshot["points"] if r["watch_start"]] == [DAYS[125]]
    # A corrected journal invalidates cached points even if the signal horizon is unchanged.
    journal.write_text(json.dumps({"closes":{DAYS[144]: {"hs300":560.01}}}))
    assert get_market_panel(tmp_path, at(DAYS[145],"14"), archive=archive)["points"][-1]["hs300"]["close"] == 560.01


def test_gaps_are_retained_ma_needs_twenty_actual_sessions_and_includes_current(tmp_path):
    book = {d:{"hs300":100+i,"zz1000":200+i} for i,d in enumerate(DAYS[:45])}
    del book[DAYS[10]]["hs300"]
    del book[DAYS[20]]
    book["2025-01-05"] = {"hs300":1,"zz1000":1}
    write_book(tmp_path, book)
    result = get_market_panel(tmp_path, at(DAYS[44],"17"), archive=tmp_path / EMPTY)
    points = result["points"]
    assert len(points) == 45
    assert points[10]["hs300"] == {"close":None,"ma20":None}
    assert points[19]["zz1000"]["ma20"] == 209.5
    assert points[20]["hs300"] == points[20]["zz1000"] == {"close":None,"ma20":None}
    assert points[39]["hs300"]["ma20"] is None and points[39]["zz1000"]["ma20"] is None
    assert points[40]["hs300"]["ma20"] == 130.5 and points[40]["zz1000"]["ma20"] == 230.5
    assert "2025-01-05" not in [r["date"] for r in points]


def test_partial_late_or_corrupt_sources_empty_unknown_calendar(tmp_path):
    write_book(tmp_path, {DAYS[5]:{"hs300":222,"zz1000":"NaN"}, DAYS[6]:{"hs300":333,"zz1000":444}})
    (tmp_path / "cn_close_backfill.json").write_text("{")
    now = at(DAYS[5],"17").astimezone(timezone.utc)
    result = get_market_panel(tmp_path, now, archive=tmp_path / EMPTY)
    assert result["points"][-1]["zz1000"]["close"] is None
    # A live spot is never a substitute when the official journal lags.
    write_book(tmp_path, {DAYS[4]:{"hs300":222,"zz1000":225}})
    (tmp_path / ".cn_daily_cache.json").write_text(json.dumps({"repair_close_series":{
        "sh000300":{DAYS[5]:600},"sh000852":{DAYS[5]:800}}}))
    stale = get_market_panel(tmp_path, now, archive=tmp_path / EMPTY)
    assert stale["expected_close"] == DAYS[5] and stale["as_of"] == DAYS[4]
    write_book(tmp_path,{})
    assert get_market_panel(tmp_path, now, archive=tmp_path / EMPTY)["points"] == []
    assert get_market_panel(tmp_path, at("2200-01-02","17"), archive=tmp_path / EMPTY)["expected_close"] is None


def test_full_history_reads_unique_ledger_marks_and_invalidates_revisions(tmp_path):
    frozen, ranges = tmp_path/"archive.csv.gz", tmp_path/"empty-ranges.csv.gz"
    fake_archive(frozen, DAYS)
    t = 30
    write_book(tmp_path, {})
    round_item = dict(first_date=DAYS[t], round_start=DAYS[15], via="formal",
                      first_pending=False, stable_date=None, formal_dates=[DAYS[t]])
    ledger = dict(version=1, tracking_since=DAYS[t+1], rounds=[round_item],
                  as_of=DAYS[150], close_through=DAYS[150], level_through=DAYS[150])
    book = tmp_path/"cn_candidate_repairs.json"
    journal = tmp_path/"cn_close_backfill.json"
    book.write_text(json.dumps(ledger))
    bars = {d:{a:{"open":100, "low":90} for a in ("hs300","zz1000")} for d in DAYS[t+1:t+61]}
    journal.write_text(json.dumps({"review_ranges":bars}))
    opts = dict(archive=frozen, ranges_archive=ranges, full_history=True)
    def current():
        return get_market_panel(tmp_path, at(DAYS[150],"16"), **opts)
    result = current()
    assert len(result["points"]) == 151 and result["candidate_as_of"] == DAYS[150]
    assert len(result["candidates"]) == 1 and result["candidates"][0]["origin"] == "replay"
    assert result["candidates"][0]["outcomes"]["20"]["assets"]["hs300"]["return_pct"] == 50
    bars[DAYS[t+1]]["hs300"]["open"] = 125
    journal.write_text(json.dumps({"review_ranges":bars}))
    assert current()["candidates"][0]["outcomes"]["20"]["assets"]["hs300"]["return_pct"] == 20
    assert len(get_market_panel(tmp_path, at(DAYS[150],"16"), archive=frozen)["points"]) == 120
    # A newer ledger must not leak a mark into a historical as-of.
    assert get_market_panel(tmp_path, at(DAYS[149],"16"), **opts)["candidate_as_of"] is None
    book.write_text(json.dumps({**ledger, "rounds":[]}))
    assert current()["candidates"] == []


def write_daily_cache(directory, bars):
    """Build the same date-keyed close and open/low fields as the provider cache."""
    closes = {code: {} for code in ("sh000300", "sh000852")}
    ranges = {code: {} for code in closes}
    for stamp, by_symbol in bars.items():
        for code, (close, opening, low) in by_symbol.items():
            closes[code][stamp] = close
            ranges[code][stamp] = {"open": opening, "low": low}
    (directory / ".cn_daily_cache.json").write_text(json.dumps({
        "repair_close_series": closes, "review_ranges": ranges,
    }))


@pytest.mark.parametrize("full_history", [False, True])
def test_completed_cache_extends_chart_from_authoritative_tail(tmp_path, full_history):
    archive = tmp_path / "frozen.csv.gz"
    close_day = "2025-04-30"
    i = DAYS.index(close_day)
    previous = DAYS[i - 1]
    future = DAYS[i + 1]
    holiday = "2025-05-01"
    fake_archive(archive, DAYS[:i])
    write_book(tmp_path, {})
    pair = {"sh000300": (900, 800, 700), "sh000852": (600, 500, 400)}
    bars = {previous: pair, close_day: pair, holiday: pair, future: pair}
    def read(day, hour):
        return get_market_panel(tmp_path, at(day, hour), archive=archive, full_history=full_history)

    write_daily_cache(tmp_path, {**bars, close_day: {"sh000300": pair["sh000300"]}})
    assert read(close_day, "16")["as_of"] == previous  # both daily bars are required
    write_daily_cache(tmp_path, {**bars, close_day: {**pair, "sh000852": (600, 500, 501)}})
    assert read(close_day, "16")["as_of"] == previous  # a low above the open is malformed
    write_daily_cache(tmp_path, bars)
    assert read(close_day, "14")["as_of"] == previous  # even an extant cache must not leak past the cutoff
    now = read(close_day, "16")
    assert now["as_of"] == now["expected_close"] == close_day
    assert now["points"][-1]["hs300"]["close"] == 900
    assert now["points"][-2]["hs300"]["close"] == 100 + i - 1
    assert now["points"][-1]["hs300"]["ma20"] == pytest.approx((sum(range(100 + i - 19, 100 + i)) + 900) / 20)
    assert read(holiday, "16")["as_of"] == close_day
    assert holiday not in [p["date"] for p in read(future, "16")["points"]]

    write_daily_cache(tmp_path, {**bars, close_day: {**pair, "sh000852": (650, 500, 400)}})
    assert read(close_day, "16")["points"][-1]["zz1000"]["close"] == 650
    write_book(tmp_path, {close_day: {"hs300": 901, "zz1000": 601}})
    journal = tmp_path / "cn_close_backfill.json"
    journal.write_text(json.dumps({"closes": {close_day: {"hs300": 902}}}))
    final = read(close_day, "16")["points"][-1]
    assert final["hs300"]["close"] == 902 and final["zz1000"]["close"] == 601

    write_book(tmp_path, {})
    partial = read(close_day, "16")["points"][-1]
    assert partial["hs300"]["close"] == 902
    assert partial["zz1000"]["close"] == 650 and partial["zz1000"]["ma20"] is not None


def test_completed_cache_does_not_change_candidate_outcomes(tmp_path):
    frozen = tmp_path / "archive.csv.gz"
    trigger, cutoff = DAYS[25], DAYS[45]
    fake_archive(frozen, DAYS[:45])
    write_book(tmp_path, {})
    ledger = dict(version=1, tracking_since=DAYS[26], as_of=trigger,
                  close_through=trigger, level_through=trigger,
                  rounds=[dict(first_date=trigger, round_start=DAYS[20], via="formal",
                               first_pending=False, stable_date=None, formal_dates=[trigger])])
    (tmp_path / "cn_candidate_repairs.json").write_text(json.dumps(ledger))
    entry = {asset: {"open": 100, "low": 90} for asset in ("hs300", "zz1000")}
    (tmp_path / "cn_close_backfill.json").write_text(json.dumps({"review_ranges": {DAYS[26]: entry}}))
    opts = dict(archive=frozen, ranges_archive=tmp_path / EMPTY, full_history=True)
    official_only = get_market_panel(tmp_path, at(cutoff, "16"), **opts)
    write_daily_cache(tmp_path, {cutoff: {"sh000300": (50, 60, 49), "sh000852": (50, 60, 49)}})
    with_tail = get_market_panel(tmp_path, at(cutoff, "16"), **opts)
    assert official_only["candidates"] and with_tail["candidates"] == official_only["candidates"]
    assert with_tail["as_of"] == cutoff and with_tail["points"][-1]["hs300"]["close"] == 50
