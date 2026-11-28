"""Regression checks for the dashboard-only rule, independent of the notification dispatcher."""
import csv
import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pytest

from cn_panic import candidate_repairs as c
from cn_panic import round_feed as feed
from cn_panic.confirmation import session_dates

D = [d.isoformat() for d in session_dates(date(2025, 1, 2), date(2025, 8, 1))]


def market(risk_days, up=(), length=110):
    levels = {d: ("WARNING" if i in risk_days else "CALM") for i, d in enumerate(D[:length])}
    prices = {d: {a: (110.0 if i in up else 100.0) for a in c.ASSETS} for i, d in enumerate(D[:length])}
    return levels, prices


def watch(start, trigger, matched=None, pending=False):
    return {"round_start": D[start], "trigger_date": D[trigger], "status": "repaired" if matched is not None else "watching",
            "repair_date": D[matched] if matched is not None else "", "data_pending": pending}


def calculate(levels, prices, watches=(), stop=100):
    return c.evaluate(levels, prices, watches, D[stop])["rounds"]


def test_both_indices_must_cross_inside_window_and_individually_hold_slope():
    levels, prices = market({30}, range(30, 75))
    # The joint cross happened on the warning itself. Staying above cannot arm a new watch.
    assert calculate(levels, prices)[0]["first_date"] is None
    means = [(100,100)]*12
    means[5], means[6], means[7], means[8], means[9] = (105,99), (103,99), (106,101), (104,99), (104,101)
    above = [False]*5 + [True,True,False,True,True,True,True]
    assert c._stable_path(4,8,means,above)==(None,None)
    assert c._stable_path(4,9,means,above)==(9,None)
    # Exactly flat long moving averages qualify.
    assert c._stable_path(4,5,[(100,100)]*12,above)==(5,None)


@pytest.mark.parametrize("day,expected",[(30,None),(31,31),(70,70),(71,None)])
def test_first_40_exchange_sessions_exclude_warning_day(day,expected):
    levels, prices = market({30},{day})
    r = calculate(levels,prices)[0]
    assert r["first_date"]==(D[expected] if expected is not None else None)


def test_independent_formal_windows_before_after_tie_and_subsequent_repair():
    levels, prices = market(range(30,100),{38})
    cases=[(35,"formal",35),(38,"both",38),(69,"stable",38)]
    for when,via,first in cases:
        r=calculate(levels,prices,[watch(30,32,when),watch(30,34,when),watch(30,70,95)])[0]
        assert (r["first_date"],r["via"],r["formal_dates"])==(D[first],via,[D[when],D[95]])
    flat=market(range(30,100))[1]
    assert calculate(levels,flat,[watch(30,72,95)])[0]["first_date"]==D[95]
    assert calculate(levels,flat,[watch(30,72,95)],stop=92)[0]["first_date"] is None


def test_ordinary_waits_for_both_indices_and_rechecks_missing_close():
    levels, prices = market({30},{32,49})
    prices[D[32]]["zz1000"]=100
    assert calculate(levels,prices)[0]["first_date"]==D[49]
    prices[D[49]].pop("zz1000")
    r=calculate(levels,prices,[watch(30,42,54)])[0]
    assert r["stable_status"]=="pending" and r["first_date"]==D[54] and r["first_pending"]
    prices[D[49]]["zz1000"]=110
    corrected=calculate(levels,prices,[watch(30,42,54)])
    assert len(corrected)==1 and corrected[0]["first_date"]==D[49] and not corrected[0]["first_pending"]


def test_missing_grade_does_not_end_cycle_and_real_quiet_days_can_open_a_new_one():
    levels,prices=market([30,41],{46})
    levels[D[35]]=None
    assert len(calculate(levels,prices))==1
    levels[D[35]]="CALM"
    records=calculate(levels,prices)
    assert [(r["round_start"],r["first_date"]) for r in records]==[(D[30],D[46]),(D[41],D[46])]


def write_seed(path, name, keys, rows):
    opener=gzip.open if name.endswith(".gz") else open
    with opener(path/name,'wt',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def sources(tmp,levels,prices):
    archive=tmp/'archive'
    archive.mkdir()
    write_seed(archive,'verified_despair_levels.csv.gz',['date','level'],[{"date":d,"level":v} for d,v in levels.items()])
    write_seed(archive,'verified_daily.csv.gz',['date',*c.ASSETS],[{"date":d,**r} for d,r in prices.items()])
    write_seed(archive,'verified_watches.csv',['trigger_date','round_start','status','repair_date','data_pending'],[])
    (tmp/c.JOURNAL).write_text(json.dumps({"rows":{},"closes":{},"missing":{}}))
    raw=json.dumps({"watches":[],"gate_history":{"days":{}},"pending":[{"id":"existing-risk-event"}]})
    (tmp/c.ROUND_FILE).write_text(raw)
    return archive,raw


def test_durable_single_mark_per_date_and_per_round_even_after_racing_retries(tmp_path):
    levels,prices=market([30,41],{46})
    archive,raw=sources(tmp_path,levels,prices)
    def sync(cutoff=D[80], start=D[46]):
        c.sync_records(tmp_path,cutoff,start,archive=archive)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _:sync(),range(12)))
    stored=tmp_path/c.FILE
    panel=c.read_panel(tmp_path,D[80])
    assert panel["mode"]=="record_only" and len(panel["marks"])==1
    assert panel["marks"][0]["origin"]=="forward"
    assert [r["round_start"] for r in panel["marks"][0]["rounds"]]==[D[30],D[41]]
    original=stored.read_bytes(),stored.stat().st_mtime_ns
    sync(D[79]);sync(D[80],D[70])
    assert original==(stored.read_bytes(),stored.stat().st_mtime_ns)
    assert c.read_panel(tmp_path,D[79]) is None
    # A real, dated revision invalidates the path. Restoring it recreates exactly one marker.
    for value,expected in ((100,0),(110,1)):
        (tmp_path/c.JOURNAL).write_text(json.dumps({"rows":{},"closes":{D[46]:{"zz1000":value}}}))
        sync(D[81],D[81])
        panel=c.read_panel(tmp_path,D[81])
        assert len(panel["marks"])==expected and panel["tracking_since"]==D[46]
    assert (tmp_path/c.ROUND_FILE).read_text()==raw
    assert not (tmp_path/'cn_deliveries.sqlite3').exists()
    assert not (tmp_path/'cn_round_notifications.jsonl').exists()


def test_verified_historical_dates_and_reasons(tmp_path):
    # All eleven archival watches are read from the production research bundle.
    (tmp_path/c.JOURNAL).write_text('{"rows":{},"closes":{}}')
    (tmp_path/c.ROUND_FILE).write_text('{"watches":[],"pending":[]}')
    cutoff="2026-11-25"
    c.sync_records(tmp_path,cutoff,"2026-11-26")
    p=c.read_panel(tmp_path,cutoff)
    expected={"2018-05-22":"stable","2018-12-03":"formal","2021-12-03":"stable","2022-05-26":"stable",
              "2022-11-04":"formal","2023-01-05":"formal","2023-07-11":"stable","2023-11-06":"formal",
              "2024-09-24":"formal","2025-06-05":"both"}
    assert p["round_count"]==14 and len(p["marks"])==10
    assert {m["date"]:m["rounds"][0]["via"] for m in p["marks"]}==expected
    assert all(m["origin"]=="replay" and len(m["rounds"])==1 for m in p["marks"])
    later=next(m for m in p["marks"] if m["date"]=="2023-11-06")
    assert later["rounds"][0]["formal_dates"]==["2023-11-06","2024-02-20"]
    assert p["tracking"][0]["open_formal"]==["2026-09-29","2026-11-16"]


def test_eod_and_intraday_hook_use_separate_closed_date_and_preserve_outbox(tmp_path,monkeypatch):
    when=datetime.fromisoformat("2026-11-26T15:03:00+08:00")
    runs=[]
    monkeypatch.setattr(feed,"catch_up",lambda *a,**kw:([],{}))
    monkeypatch.setattr(feed,"record_closed_session",lambda folder,day,now:runs.append((folder,day)))
    tick=feed.record_sample(tmp_path,{},when,{},{"valid":True,"level":"WARNING"},{"valid":True,"level":"CALM"})
    close=feed.record_eod(tmp_path,{},{},when)
    assert runs==[(tmp_path,date(2026,11,25)),(tmp_path,date(2026,11,26))]
    assert close["pending"]==tick["pending"]
    assert [(e["engine"],e["kind"]) for e in close["pending"]]==[("stampede","WARNING")]


def test_real_collectors_record_without_open_page_or_extra_outbox_item(tmp_path,monkeypatch):
    from cn_panic import round_history as history
    from cn_panic.run_intraday import load_config
    levels,prices=market({30},length=31)
    archive,_=sources(tmp_path,levels,prices)
    (tmp_path/c.ROUND_FILE).unlink()
    (tmp_path/c.JOURNAL).unlink()
    (tmp_path/'cn_despair_close_scores.json').write_text(json.dumps({D[29]:50,D[30]:55}))
    sync=c.sync_records
    monkeypatch.setattr(c,"sync_records",lambda folder,limit,now:sync(folder,limit,now,archive=archive))
    monkeypatch.setattr(feed,"catch_up",lambda *args,**kwargs:history.catch_up(*args,allow_network=False,**kwargs))
    cfg=load_config()
    day=D[31]
    close=datetime.fromisoformat(day+"T17:30:00+08:00")
    cache={"repair_close_series":{code:{day:110.} for code in ("sh000300","sh000852")},
           "high_52w":{"sh000300":115.,"sh000852":115.},"rv20":12,
           "vol_drought_pctile":85,"hs300_pe":20,"cn10y_yield":2}
    cache["field_meta"]={name:{"observed_date":day,"last_success_at":close.isoformat()} for name in
                         ["high_52w.sh000300","high_52w.sh000852","rv20","vol_drought_pctile","hs300_pe","cn10y_yield"]}
    sample=feed.record_sample(tmp_path,cfg,close.replace(hour=14),{"round_close_cache":cache},
                              {"valid":True,"level":"WARNING"},{"valid":True,"level":"CALM"})
    assert c.read_panel(tmp_path,D[30])["marks"]==[]
    completed=feed.record_eod(tmp_path,cfg,cache,close)
    repeated=feed.record_eod(tmp_path,cfg,cache,close)
    assert repeated["pending"]==completed["pending"]==sample["pending"]
    assert len(sample["pending"])==1 and sample["pending"][0]["engine"]=="stampede"
    p=c.read_panel(tmp_path,day)
    assert [(m["date"],m["rounds"][0]["via"],m["origin"]) for m in p["marks"]]==[(day,"stable","forward")]
    assert not (tmp_path/'cn_deliveries.sqlite3').exists()
