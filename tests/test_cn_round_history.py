"""盘后数据迟发、禁止跨日估值以及可重放日末观测。"""
import json
from datetime import datetime, date, timedelta

import pytest
import yaml
from pathlib import Path

from cn_panic import round_history as h
from cn_panic.confirmation import session_dates

CFG = yaml.safe_load((Path(__file__).resolve().parents[1]/"cn_panic/config.yaml").read_text())
def dt(day, hour=17, minute=30):
    return datetime.fromisoformat(f"{day}T{hour:02}:{minute:02}:00+08:00")


def cache(day, high=150):
    f = ("high_52w.sh000300","high_52w.sh000852","rv20","erp","vol_drought_pctile","hs300_pe","cn10y_yield")
    return {"high_52w":{"sh000300":high,"sh000852":high}, "rv20":10., "erp":9., "hs300_pe":10.,
            "cn10y_yield":1., "vol_drought_pctile":5.,
            "field_meta":{k:{"observed_date":day,"last_success_at":dt(day).isoformat()} for k in f},
            "repair_close_series":{"sh000300":{day:100.},"sh000852":{day:100.}}}


def seed(folder, last="2026-11-23"):
    (folder/"cn_despair_close_scores.json").write_text(json.dumps({"2026-11-20":82.,last:80.}))


def test_cached_final_only_no_future_and_repeat_after_crash(tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setattr(h, "_response", lambda *args: pytest.fail("unexpected network"))
    day = "2026-11-24"
    rows, prices = h.catch_up(tmp_path, CFG, cache(day), dt(day,11))
    assert rows == [] and day not in prices
    rows, prices = h.catch_up(tmp_path, CFG, cache(day), dt(day))
    assert rows[-1]["date"] == day and rows[-1]["despair"]["watch_confirmed"] is True
    assert day in prices
    assert rows == h.catch_up(tmp_path, CFG, {}, dt(day))[0]


def test_stale_erp_leaves_a_hole_without_blocking_following_sessions(tmp_path, monkeypatch):
    seed(tmp_path)
    d1,d2="2026-11-24","2026-11-25"
    stale=cache(d1)
    stale["field_meta"]["hs300_pe"]["observed_date"] = d2
    times=[]
    monkeypatch.setattr(h, "_refresh", lambda state, work: times.append(list(work)))
    assert h.catch_up(tmp_path, CFG, stale, dt(d1))[0][-1]["despair"]["valid"] is False
    assert h.catch_up(tmp_path, CFG, stale, dt(d1,17,35))[0][-1]["despair"]["valid"] is False
    assert len(times)==1
    rows, _ = h.catch_up(tmp_path, CFG, cache(d2), dt(d2), allow_network=False)
    assert [r["despair"]["valid"] for r in rows] == [False, True]
    assert rows[-1]["despair"]["watch_confirmed"] is None
    # First day's exact PE arrives later. The second date was frozen in the previous call.
    rows, _=h.catch_up(tmp_path, CFG, cache(d1), dt(d2), allow_network=False)
    assert [r["date"] for r in rows]==[d1,d2]
    assert all(r["despair"]["watch_confirmed"] is True for r in rows)
    assert json.loads((tmp_path/"cn_despair_close_scores.json").read_text())[d2] > 66


def test_fresh_official_history_and_late_yield(tmp_path,monkeypatch):
    seed(tmp_path)
    d1,d2="2026-11-24","2026-11-25"
    rates={d1:1.4}
    def bars(code,start,end):
        for day in session_dates(start,end):
            yield day.isoformat(),{"close":100., "high":160., "v":200. if day < date(2026,11,10) else 150., "pe":10.}
    monkeypatch.setattr(h,"_request_bars",bars)
    monkeypatch.setattr(h,"_request_yields",lambda first,last: [(key,val) for key,val in rates.items() if first.isoformat()<=key<=last.isoformat()])
    rows,closes=h.catch_up(tmp_path,CFG,{},dt(d2))
    assert [(r["date"], r["despair"]["valid"]) for r in rows] == [(d1,True),(d2,False)]
    assert closes[d2] == {"hs300":100., "zz1000":100.}
    rates[d2]=1.5
    assert h.catch_up(tmp_path,CFG,{},dt(d2,17,36))[0][-1]["despair"]["valid"] is False
    rows,_=h.catch_up(tmp_path,CFG,{},dt(d2,17,42))
    assert rows[-1]["date"]==d2 and rows[-1]["despair"]["watch_confirmed"] is True


def test_premarket_tagged_high_blocks_close_snapshot(tmp_path):
    seed(tmp_path)
    d="2026-11-24"; c=cache(d)
    c["field_meta"]["high_52w.sh000300"]["last_success_at"] = dt(d,10).isoformat()
    assert h.catch_up(tmp_path,CFG,c,dt(d),allow_network=False)[0][-1]["despair"]["valid"] is False


def test_market_close_cutoff_and_late_price_refresh(tmp_path):
    seed(tmp_path)
    day = "2026-11-24"
    row = cache(day)
    rows, prices = h.catch_up(tmp_path, CFG, row, dt(day,15,5), last_session="2026-11-23", allow_network=False)
    assert not rows and day not in prices
    _, prices = h.catch_up(tmp_path, CFG, row, dt(day), allow_network=False)
    assert prices[day]["hs300"] == 100
    row["repair_close_series"]["sh000300"][day] = 98.
    _, prices = h.catch_up(tmp_path, CFG, row, dt(day,17,50), allow_network=False)
    assert prices[day]["hs300"] == 98


def test_existing_window_recovers_missing_prewarm_after_legacy_125_day_truncation(tmp_path, monkeypatch):
    last = "2026-11-23"
    seed(tmp_path, last)
    (tmp_path/"cn_rounds.json").write_text(json.dumps({"watches":[{
        "trigger_date":"2025-09-17", "status":"expired", "data_pending": True
    }]}))
    calls = []
    def fetch(code, first, end):
        calls.append((code,first,end))
        return [(d.isoformat(), {"close":100., "high":101.}) for d in session_dates(first,end)]
    monkeypatch.setattr(h,"_request_bars",fetch)
    rows, closes = h.catch_up(tmp_path,CFG,{},dt(last))
    assert rows == [] and len(calls) == 2
    assert calls[0][1] < date(2025,9,17) and calls[0][2] < date(2026,1,1)
    assert all(set(values) == {"hs300","zz1000"} for values in closes.values())
    assert "2025-10-09" in closes
    assert closes == h.catch_up(tmp_path,CFG,{},dt(last))[1] and len(calls)==2


def test_pe_and_yield_from_separate_updates_join_only_on_market_date(tmp_path):
    seed(tmp_path)
    day = "2026-11-24"
    only_pe = cache(day)
    del only_pe["field_meta"]["cn10y_yield"]
    result = h.catch_up(tmp_path, CFG, only_pe, dt(day), allow_network=False)
    assert result[0][-1]["despair"]["valid"] is False

    stale_yield = {"cn10y_yield": 1., "field_meta": {
        "cn10y_yield": {"observed_date": "2026-11-23", "last_success_at": dt(day).isoformat()}}}
    assert not h.catch_up(tmp_path, CFG, stale_yield, dt(day), allow_network=False)[0][-1]["despair"]["valid"]
    exact_yield = {"cn10y_yield": 1., "field_meta": {
        "cn10y_yield": {"observed_date": day, "last_success_at": dt(day).isoformat()}}}
    rows, _ = h.catch_up(tmp_path, CFG, exact_yield, dt(day), allow_network=False)
    assert rows[-1]["despair"]["watch_confirmed"] is True
