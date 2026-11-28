"""A 股源数据回归，时间固定，缓存和所有 HTTP 响应都隔离。"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from cn_panic import data, run_eod
from cn_panic.confirmation import session_dates


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        dt = cls(2026, 11, 26, 10, 42, tzinfo=data.CN_TZ)
        return dt.astimezone(tz) if tz else dt.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(data, "datetime", Clock)
    monkeypatch.setattr(data, "get_gangtise_client", lambda **_: None)
    monkeypatch.setattr(data, "_try_import_akshare", lambda: None)

    def offline(*args, **kwargs):
        raise requests.ConnectionError("offline fixture")
    monkeypatch.setattr(data.requests, "get", offline)


def response(text="", headers=None, payload=None):
    return SimpleNamespace(text=text, headers=headers or {}, json=lambda: payload,
                           raise_for_status=lambda: None)


def spot(day="2026-11-26"):
    return {"last": 100, "high_today": 101, "market_date": day}


def test_live_spot_without_annual_peak_survives_secondary_outage(monkeypatch):
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs", lambda _: False)
    monkeypatch.setattr(data, "fetch_gangtise_index_spots", lambda: {"sh000300": spot()})
    result = data.fetch_intraday_all()
    assert result["hs300"]["last"] == 100
    assert result["hs300"]["high_52w"] is result["hs300"]["drawdown_pct"] is None
    assert result["zz1000"] is result["erp"] is None
    # An undated legacy value (including an accidentally persisted day high)
    # cannot be used as an annual peak during an outage.
    cache = data.load_daily_cache()
    cache["high_52w"] = {"sh000300": 101}
    cache["erp"] = 7.
    data.save_daily_cache(cache)
    assert data.fetch_intraday_all()["hs300"]["drawdown_pct"] is None


def test_daily_calculations_require_annual_coverage_and_completed_sessions():
    end = date(2026, 11, 26)
    days = session_dates(end - timedelta(days=410), end)
    bars = [(d, 150 if i == 100 else 101, 99 + (i % 5), 20 + (i % 5)) for i, d in enumerate(days)]
    cache = {}
    data._take_daily_bars(cache, "sh000300", *zip(*bars))
    assert cache["high_52w"]["sh000300"] == 150
    assert data._observed(cache, "high_52w.sh000300") == end
    assert data._observed(cache, "rv20") == date(2026, 11, 25)
    assert data._observed(cache, "vol_drought_pctile") == date(2026, 11, 25)
    incomplete = [b for i, b in enumerate(bars) if i != 100]
    partial = {}
    data._take_daily_bars(partial, "sh000300", *zip(*incomplete))
    assert not partial.get("high_52w")
    assert partial.get("vol_drought_pctile") is None


@pytest.mark.parametrize("modified,expected", [
    ("Thu, 19 Nov 2026 02:41:00 GMT", None), ("", None),
    ("Thu, 26 Nov 2026 02:41:00 GMT", 45),
])
def test_qvix_bar_time_uses_source_day_not_retrieval_day(monkeypatch, modified, expected):
    text = "Time,QVIX,Pre\n9:30:00,25,20\n10:41:00,45,\n15:00:00,60,"
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: response(text, {"Last-Modified": modified}))
    result = data.fetch_intraday_qvix({"sse_iv": 69})
    assert result["qvix"] == expected
    if expected:
        assert result["qvix_change_pct"] == 1.25
        assert result["qvix_observed_at"]["50"].startswith("2026-11-26T10:41")


def test_sina_futures_rejects_stale_raw_and_expired_cache(monkeypatch):
    now = Clock.now(data.CN_TZ)
    cache = {"im_basis_cached": {"contract": "IM2609", "observed_at": now.isoformat(), "dte": 12},
             "im_basis_cached_ts": now.timestamp() - 2}
    assert data.fetch_intraday_im_basis(cache, 100) is None
    def raw_quote(day):
        fields = ["0"] * 38
        fields[3], fields[6], fields[36], fields[37] = "95", "1200", day, "10:41:50"
        return f'var hq_str_nf_IM2612="{",".join(fields)}";'
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: response(raw_quote("2026-11-25")))
    assert data.fetch_intraday_im_basis(cache, 100) is None
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: response(raw_quote("2026-11-26")))
    current = data.fetch_intraday_im_basis(cache, 100)
    assert current["contract"] == "IM2612" and current["dte"] == 22
    assert current["observed_at"].startswith("2026-11-26T10:41:")
    cache["im_basis_cached_ts"] -= 600
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: response(""))
    assert data.fetch_intraday_im_basis(cache, 100) is None


def test_equity_risk_premium_keeps_older_component_date(monkeypatch):
    cache = {}
    def quote(url, **kw):
        if "csindex" in url:
            return response(payload={"data": [{"tradeDate":"20261126","peg":10,"close":100}]})
        return response(payload={"result":{"data":[{"SOLAR_DATE":"2026-11-25 00:00:00","EMM00166466":2}]}})
    monkeypatch.setattr(data.requests, "get", quote)
    assert data.fetch_erp_components(cache) == 8.
    assert data._observed(cache, "erp") == date(2026, 11, 25)


def test_eod_failure_and_partial_success_do_not_relabel_cache(monkeypatch):
    cache = {"last_complete_eod":"2026-11-19", "updated_date":"2026-11-19", "erp":7, "field_meta":{
        "erp":{"observed_date":"2026-11-19", "last_success_at":"2026-11-19T17:30:00+08:00"}}}
    data.save_daily_cache(cache)
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs", lambda _: False)
    monkeypatch.setattr(data, "fetch_erp_components", lambda _: None)
    for fn in ("fetch_intraday_sse_pcr","fetch_intraday_qvix","fetch_intraday_im_basis"):
        monkeypatch.setattr(data, fn, lambda *a, **kw: None)
    result = data.refresh_eod_cache()
    assert result["eod_result"]["status"] == "failed"
    assert result["updated_date"] == "2026-11-19"
    assert result["field_meta"]["erp"]["last_attempt_at"].startswith("2026-11-26")
    assert result["field_meta"]["erp"]["last_success_at"].startswith("2026-11-19")
    assert data._daily_value(result, "erp", date(2026,11,26)) is None
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs",
                        lambda c: data._record(c, "high_52w.sh000300", 150, date(2026,11,26)))
    result = data.refresh_eod_cache()
    assert result["eod_result"]["status"] == "partial"
    assert result["eod_result"]["current"] == ["high_52w.sh000300"]
    assert result["updated_date"] == "2026-11-19"


def test_old_pcr_unavailable_on_error():
    assert data.fetch_intraday_sse_pcr({"sse_pcr": 2.9}) is None


def test_current_timestamped_secondary_wins_and_stale_other_index_is_dropped(monkeypatch):
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs", lambda _: False)
    primary = {"sh000300": spot(), "sh000852": spot("2026-11-25")}
    monkeypatch.setattr(data, "fetch_gangtise_index_spots", lambda: primary.copy())
    secondary = {**spot(), "source": "tencent", "observed_at": "2026-11-26T10:41:30+08:00"}
    stale = {**spot(), "observed_at": "2026-11-26T09:40:00+08:00"}
    monkeypatch.setattr(data, "fetch_tencent_index_spots", lambda _: {"sh000300": secondary, "sh000852": stale})
    result = data.fetch_intraday_all()
    assert result["hs300"]["observed_at"] == secondary["observed_at"]
    assert result["zz1000"] is None
    assert result["market_date"] == "2026-11-26"
    assert not result["erp_uses_hs300_spot"]


def test_gangtise_source_dates_and_time(monkeypatch):
    class Client:
        def call_tool(self, *args):
            return ('[{"security_code":"000300.SH","last_price":100,"trade_date":20261126,"trade_time":"10:41:30"},'
                    '{"security_code":"000852.SH","last_price":101}]')
    monkeypatch.setattr(data, "get_gangtise_client", lambda **kw: Client())
    spots = data.fetch_gangtise_index_spots()
    assert spots["sh000300"]["observed_at"] == "2026-11-26T10:41:30+08:00"
    assert "sh000852" not in spots


@pytest.mark.parametrize("source_date,valid", [("2026-11-26",True),("2026-11-19",False)])
def test_breadth_uses_response_date(monkeypatch, source_date, valid):
    class Client:
        def call_tool(self, name, args):
            # Each universe contains distinct dated rows from the source.
            return "security_code,trade_date,qte_low,qte_low_intvl\n" + "\n".join(
                f"{args['universe']}{i:04},{source_date},10,10" for i in range(600))
    monkeypatch.setattr(data, "get_gangtise_client", lambda **kw: Client())
    cache = {}
    result = data.fetch_eod_new_low_pct(cache)
    assert (result == 1 if valid else result is None)


def test_calendar_year_peak_excludes_week_53_while_volume_requires_252_completed_sessions():
    end = date(2026, 11, 26)
    days = session_dates(end - timedelta(days=410), end)
    annual = data._annual_sessions(end)
    assert len(annual) < 252
    previous_week = max(day for day in days if day < min(annual))
    bars = [(d, 999 if d == previous_week else 101, 101, 17) for d in days]
    cache = {}
    data._take_daily_bars(cache, "sh000300", *zip(*bars))
    assert cache["high_52w"]["sh000300"] == 101
    assert cache["vol_drought_pctile"] == 100
    only_year = [b for b in bars if b[0] in annual]
    partial = {}
    data._take_daily_bars(partial, "sh000300", *zip(*only_year))
    assert partial["high_52w"]["sh000300"] == 101
    assert partial.get("vol_drought_pctile") is None


@pytest.mark.parametrize("trading,status,code", [
    (False,"closed",0), (None,"calendar_unavailable",1),
])
def test_eod_skips_non_sessions(monkeypatch, capsys, trading, status, code):
    monkeypatch.setattr(run_eod, "is_session", lambda _: trading)
    monkeypatch.setattr(run_eod, "refresh_eod_cache", lambda: pytest.fail("unexpected fetch"))
    assert run_eod.main() == code
    assert f"RESULT_EOD_STATUS={status}" in capsys.readouterr().out


def test_old_window_metadata_triggers_immediate_migration_once(monkeypatch):
    day = date(2026,11,26)
    cache = {"daily_retry_ts": Clock.now(data.CN_TZ).timestamp(), "high_52w": {"sh000300":999},
             "field_meta": {"high_52w.sh000300": {"observed_date": day.isoformat()}}}
    data.save_daily_cache(cache)
    calls = []
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs", lambda _: calls.append(1))
    monkeypatch.setattr(data, "fetch_gangtise_index_spots", lambda: {"sh000300":spot()})
    for _ in range(2):
        assert data.fetch_intraday_all()["hs300"]["high_52w"] is None
    assert calls == [1]


def test_prior_day_peak_rolls_out_when_incorporating_todays_intraday_high(monkeypatch):
    day = date(2026, 11, 26)
    prior = date(2026, 11, 25)
    days = session_dates(day - timedelta(days=410), prior)
    expired = min(data._annual_sessions(prior))
    assert expired not in data._annual_sessions(day)
    peak = 200
    bars = [(d, peak if d == expired else 120, 110, 17) for d in days]
    cache = {}
    data._take_daily_bars(cache, "sh000300", *zip(*bars))
    assert data._daily_value(cache, "high_52w.sh000300", prior) == peak
    assert data._daily_value(cache, "high_52w.sh000300", day) == 120
    data.save_daily_cache(cache)
    monkeypatch.setattr(data, "fetch_gangtise_52w_highs", lambda _: False)
    monkeypatch.setattr(data, "fetch_gangtise_index_spots", lambda: {"sh000300": {**spot(), "high_today":125}})
    live = data.fetch_intraday_all()["hs300"]
    assert live["high_52w"] == 125 and live["drawdown_pct"] == -0.20
    del cache["field_meta"]["high_52w.sh000300"]["carry"]
    assert data._daily_value(cache, "high_52w.sh000300", day) is None


def test_legacy_eod_completion_date_is_unverified():
    data.save_daily_cache({"updated_date":"2026-11-26"})
    assert data.load_daily_cache()["updated_date"] is None
    data.save_daily_cache({"updated_date":"2026-11-26", "last_complete_eod":"2026-11-25"})
    assert data.load_daily_cache()["updated_date"] == "2026-11-25"
