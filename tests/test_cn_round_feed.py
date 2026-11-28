from datetime import datetime
from zoneinfo import ZoneInfo

from cn_panic import round_feed as feed
from cn_panic.rounds import read_rounds
from cn_panic.web_dashboard import _latest_alert

TZ=ZoneInfo("Asia/Shanghai")

def test_late_quote_still_must_be_closed(monkeypatch, tmp_path):
    seen={}
    def capture(directory, obs, closes, **opts):
        seen.update(obs=obs,closes=closes,opts=opts)
    monkeypatch.setattr(feed,'update_rounds',capture)
    now=datetime(2026,11,26,15,2,tzinfo=TZ)
    metrics={'hs300':{'observed_at':'2026-11-26T14:59:59+08:00','last':100},
             'zz1000':{'observed_at':'2026-11-26T15:00:01+08:00','last':200}}
    feed.record_sample(tmp_path,{},now,metrics,{},dict(confirmed=True))
    assert seen['obs'][-1]['despair']['watch_confirmed'] is None
    assert seen['obs'][-1]['final'] is False
    assert '2026-11-26' not in seen['closes']
    assert seen['opts']['close_asof']=='2026-11-25'
    assert feed.last_close(now.replace(hour=14)).isoformat()=='2026-11-25'

def test_eod_prices_independent_from_missing_factors(monkeypatch,tmp_path):
    now=datetime(2026,11,26,17,30,tzinfo=TZ)
    monkeypatch.setattr(feed,'catch_up',lambda *args:([],{}))
    feed.record_eod(tmp_path,{}, {'repair_close_series':{}},now)
    assert read_rounds(tmp_path)['repair']['status']=='idle'

def test_notification_receipt_overrides_legacy_log(tmp_path):
    (tmp_path/'cn_round_notifications.jsonl').write_text('{"submitted_at":"2026-11-25T17:30:01+08:00","kind":"repaired","engine":"repair"}\n')
    out=_latest_alert(tmp_path,datetime(2026,11,26,15,tzinfo=TZ))
    assert out=={'time':'2026-11-25 17:30:01','label':'价格修复 · 收盘已修复'}
