from datetime import datetime
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import web_server as web
from src import data
from src.us_sessions import ET, detect_us_session_mode, regular_observation


def et(value):
    return datetime.fromisoformat(value).replace(tzinfo=ET)


@pytest.mark.parametrize("value,mode", [
    ("2026-11-26 10:00", "overnight"), ("2026-11-27 12:59", "open"),
    ("2026-11-27 13:00", "afterhours"), ("2026-11-27 14:30", "afterhours"),
    ("2026-11-30 15:59", "open"), ("2026-11-30 16:00", "afterhours"),
])
def test_equity_session_boundaries(value, mode):
    now = et(value)
    assert detect_us_session_mode(now) == mode
    metrics = {"session_mode": mode, "drawdown": {"market_date": now.date().isoformat()}}
    assert regular_observation(metrics, now) == (mode == "open")
    metrics["drawdown"]["market_date"] = "2026-11-25"
    assert not regular_observation(metrics, now)


@pytest.mark.parametrize("bar,valid", [
    ("2026-11-24 15:45", False), ("2026-11-30 15:45", False),
    ("2026-11-30 16:15", False), ("2026-11-30 16:00", True),
])
def test_needs_fresh_bar_from_current_session(monkeypatch, bar, valid):
    ticker = Mock()
    ticker.history.return_value = pd.DataFrame({"Close":[110.]}, index=pd.DatetimeIndex([et(bar)]))
    monkeypatch.setattr(data.yf,"Ticker",lambda _:ticker)
    result = data.fetch_extended_price("SPY", et("2026-11-30 16:10"))
    assert bool(result) == valid
    if valid:
        quote = data._extended_drawdown({"high_52w":100, "last":99}, result)
        assert quote["drawdown_pct"] == 0 and quote["high_52w"] == 110


@pytest.mark.parametrize("daily_days, prices, expected", [
    (["2026-11-23","2026-11-24"], [100,110], .91),
    (["2026-11-24","2026-11-25"], [110,111], .91),
    (["2026-11-23"], [100], None),
])
def test_futures_use_previous_cme_session(monkeypatch, daily_days, prices, expected):
    daily = pd.DataFrame({"Close":prices},index=pd.to_datetime(daily_days))
    extended = pd.DataFrame({"Close":[111]},index=[et("2026-11-24 19:00")])
    ticker = Mock()
    ticker.history.side_effect = lambda **kwargs: daily if kwargs["interval"] == "1d" else extended
    monkeypatch.setattr(data.yf,"Ticker",lambda _:ticker)
    for item in data.fetch_overnight_futures(et("2026-11-24 19:10")).values():
        assert item["change_pct"] == expected
    assert len(data.fetch_overnight_futures(et("2026-11-24 19:10"))) == 2


@pytest.mark.parametrize("stamp", ["2026-11-27 13:10","2026-11-30 16:10"])
def test_refresh_preserves_close_and_fast_snapshot_uses_new_observation(tmp_path,monkeypatch,stamp):
    instant = et(stamp)
    day = instant.date().isoformat()
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return instant.astimezone(tz)
    monkeypatch.setattr(web,"datetime",Clock)
    monkeypatch.setattr(web,"DATA_DIR",tmp_path)
    monkeypatch.setattr(web,"_system_health_info",lambda **kw:{})
    monkeypatch.setattr(web,"get_all_modules",lambda **kw:{})
    monkeypatch.setattr(web,"get_deep_sentiment",lambda **kw:{})
    monkeypatch.setattr(web,"export_monitor_excel",lambda *a,**kw:None)
    row=dict(date=day,total=50,vix=22,vix3m=25,vix_term_ratio=.88,vvix=110,drawdown_pct=-.08,
             tech_drawdown_pct=-.3,hy_spread=3.6,fear_greed=20)
    path=tmp_path/"scores.csv"
    pd.DataFrame([row]).to_csv(path,index=False)
    original=path.read_bytes()
    metrics=dict(vix=32,vix3m=25,vix_term_ratio=1.28,vvix=110,
                 drawdown=dict(symbol="SPY",last=92,high_52w=100,drawdown_pct=-.08,market_date=day),
                 tech_drawdown=dict(symbol="SOXX",last=70,high_52w=100,drawdown_pct=-.3),
                 hy_spread=3.6,fear_greed=dict(score=20),is_extended=True,session_mode="afterhours")
    monkeypatch.setattr(web,"fetch_all",lambda **kw:metrics)
    web.trigger_live_refresh(force=True)
    assert path.read_bytes() == original
    assert web.get_fast_snapshot()["raw_metrics"]["vix"] == 32
