import json
import threading
from datetime import date
from unittest.mock import Mock
import pandas as pd

from src import data, modules, us_daily, us_fallback


def test_gangtise_exact_identity():
    client=Mock()
    client.call_tool.return_value=json.dumps([dict(security_code=s,date="2026-11-25",开盘价=11,最高价=12,最低价=10,收盘价=11)
                                              for s in ["SYRE.O","SPX.SPI"]])
    values=us_daily._read(client,["SPY","^GSPC"],date(2026,11,24),date(2026,11,25),False)
    assert list(values)==["^GSPC"] and values["^GSPC"].Close.iloc[-1]==11
    assert client.call_tool.call_args.args[1]["data_type"]=="daily"


def test_daily_priority_and_fallback_metadata(monkeypatch):
    frame=pd.DataFrame({"Close":[111.],"High":[114.]},index=pd.to_datetime(["2026-11-25"]))
    monkeypatch.setattr(data,"preferred_daily",lambda syms,*a,**k:{"SPY":frame.copy()})
    monkeypatch.setattr(data.yf,"download",lambda *a,**k: (_ for _ in ()).throw(AssertionError("Yahoo requested")))
    batch=data._yahoo_batch_5d(["SPY"])
    assert data.fetch_drawdown("SPY",cache={"high_52w":{"SPY":120}},batch=batch)["source"]=="gangtise_daily"
    assert data._yahoo_history_with_meta("SPY").source=="gangtise_daily"
    monkeypatch.setattr(data,"preferred_daily",lambda *a,**k:{})
    monkeypatch.setattr(data.yf,"Ticker",lambda s:Mock(history=lambda **k:frame))
    assert data._yahoo_history_with_meta("SPY").source=="yahoo"


def test_paid_macro_not_requested(monkeypatch):
    monkeypatch.setattr(us_fallback,"fetch_cboe_history",lambda *a,**k:None)
    monkeypatch.setattr(us_fallback,"fetch_eastmoney_macro_history",lambda *a,**k:None)
    monkeypatch.setattr(us_fallback,"fetch_gangtise_macro_fallback",lambda *a:(_ for _ in ()).throw(AssertionError()))
    for sym in us_fallback.GANGTISE_MACRO_IDS:
        assert us_fallback.fetch_us_fallback(sym) is None


def test_expired_cache_does_not_block_and_concurrent_opens_share_fetch(monkeypatch,tmp_path):
    path=tmp_path/"cache"
    md={k:{} for k in ("phase_clock","sector_breadth","cross_asset_stress")}
    path.write_text(json.dumps({"ts":1,"updated_at":"旧截面","market_data":md}))
    monkeypatch.setattr(modules,"MODULES_CACHE_FILE",path)
    monkeypatch.setattr(modules,"compute_analog_matcher",lambda *a,**k:{})
    monkeypatch.setattr(modules,"compute_catalyst_radar",lambda *a:{})
    begin,release=threading.Event(),threading.Event()
    calls=[]
    def wait(*args):
        calls.append(1)
        begin.set()
        assert release.wait(2)
    monkeypatch.setattr(modules,"_update_market",wait)
    try:
        assert modules.get_all_modules({},0,"2026-11-25")["updated_at"]=="旧截面"
        assert begin.wait(1)
        assert modules.get_all_modules({},0,"2026-11-25")["updating"] and len(calls)==1
    finally:
        release.set()
        with modules._refresh_lock:
            pass
