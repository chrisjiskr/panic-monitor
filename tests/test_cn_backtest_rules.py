from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from cn_panic.backtest_cn import (
    _event_dates, _return_stats, build_backtest_panel, fetch_cn_full_history, run_backtest,
)
from cn_panic.confirmation import session_dates
from cn_panic.score import compute_cn_panic_score


def config():
    return yaml.safe_load((Path(__file__).resolve().parents[1] / "cn_panic" / "config.yaml").read_text())


def fixture(index):
    return pd.DataFrame({
        "hs300": 100., "zz1000": 90., "hs300_dd": -.30, "zz1000_dd": -.40,
        "rv20": 12., "vol_drought_pctile": 4., "qvix": 40., "erp": 7.,
    }, index=pd.to_datetime(index))


def test_eod_uses_live_scores_and_checks_auxiliary_filters_on_confirmation_day():
    # 6月10日端午休市。前两天 ERP 未过线，连续总分仍然计数。
    m = fixture(["2024-06-06", "2024-06-07", "2024-06-11"])
    m.loc[m.index[:2], "erp"] = 5.5
    cfg = config()
    result = build_backtest_panel(m, cfg)
    assert result["despair_all_pass"].tolist() == [False, False, True]
    assert result["despair_duration"].tolist() == ["1/3", "2/3", "3/3"]
    assert result["stampede_all_pass"].tolist() == [False, False, True]
    score = compute_cn_panic_score(m.iloc[-1].to_dict(), cfg["weights"])
    assert result.iloc[-1]["stampede_score"] == score["total"]
    assert result.iloc[-1]["stampede_model"] == "four_factor_eod_proxy"
    cfg["confirm_filters"]["min_peak_score"] = 99
    assert not build_backtest_panel(m, cfg)["stampede_all_pass"].any()
    m.loc[m.index[-1], "erp"] = np.nan
    assert not build_backtest_panel(m, cfg)["despair_all_pass"].any()


def test_missing_market_day_interrupts_streak_and_forward_window():
    dates = session_dates(date(2024, 3, 1), date(2024, 4, 15))
    m = fixture(dates[:25])
    m["hs300"] = range(100, 125)
    m = m.drop(pd.Timestamp(dates[2]))
    result = build_backtest_panel(m, config())
    assert result.index[2].date() == dates[2]
    assert not result["despair_all_pass"].iloc[3]
    assert result["despair_duration"].iloc[3] == "1/3"
    assert np.isclose(result["fwd_20d"].iloc[0], .20)
    assert pd.isna(result["fwd_20d_dd"].iloc[0])
    assert result["fwd_20d_dd"].iloc[3] == 0.
    assert result["fwd_20d_dd"].iloc[-20:].isna().all()


def test_stats_cooldown_and_maturities():
    signal = pd.Series(True, index=pd.to_datetime(["2024-01-02", "2024-02-11", "2024-02-12"]))
    assert _event_dates(signal) == [signal.index[0], signal.index[2]]
    assert _return_stats(pd.Series([.1, -.05, np.nan]), True) == "+2.5% (n=2, 上涨 1/2=50.0%)"
    assert _return_stats(pd.Series([np.nan])) == "— (n=0)"


def test_replay_preserves_archive_and_labels_inputs(tmp_path, monkeypatch, capsys):
    m = fixture(["2024-06-06", "2024-06-07", "2024-06-11"])
    m["external_column"] = 123
    archive = tmp_path / "archive.csv"
    target = tmp_path / "replay.csv"
    m.to_csv(archive)
    original = archive.read_bytes()
    def no_fetch(*args, **kwargs):
        raise AssertionError("offline replay should not access the network")
    monkeypatch.setattr("cn_panic.backtest_cn.requests.get", no_fetch)
    assert run_backtest(replay_path=archive, output_path=target) == 0
    assert archive.read_bytes() == original
    replay = pd.read_csv(target)
    assert (replay.external_column == 123).all()
    assert (replay.input_basis == "archived_close_peak_source_dates_unverified").all()
    assert "沪深300 +252交易日 — (n=0)" in capsys.readouterr().out


def test_new_history_uses_daily_high_and_same_day_qvix(monkeypatch):
    days = session_dates(date(2017, 1, 1), date(2018, 3, 30))
    cutoff = pd.Timestamp(days[-1]) - pd.Timedelta(weeks=52)
    assert cutoff.date() in days
    bars = [[d.isoformat(), 100, 100, 1000 if d == cutoff.date() else 125, 98, 2000] for d in days]
    bars[-252][5] = 1_000_000
    assert pd.Timestamp(bars[-252][0]) < cutoff

    class Reply:
        def __init__(self, data=None, text=""):
            self.data, self.text = data, text

        def json(self):
            return self.data

        def raise_for_status(self):
            pass

    def get(url, **kwargs):
        if "gtimg.cn" in url:
            code = url.split("param=")[1].split(",")[0]
            eligible = bars if code == "sh000300" else [b for b in bars if b[0] != "2017-05-02"]
            return Reply({"data": {code: {"day": eligible}}})
        if "k.csv" in url:
            return Reply(text="date,o,h,l,c\n2018-03-29,1,1,1,30\n")
        return Reply({})

    monkeypatch.setattr("cn_panic.backtest_cn.requests.get", get)
    out = fetch_cn_full_history()
    # 满 364 天当天移出旧高点，尚在 252 个交易日内；中证 1000 在年窗中缺一个交易日。
    assert np.isclose(out.iloc[-2].hs300_dd, -.9)
    assert np.isclose(out.iloc[-1].hs300_dd, -.2)
    assert pd.isna(out.iloc[-1].zz1000_dd)
    assert out.iloc[-1].vol_drought_pctile == round(247 / 248 * 100, 1)
    assert out.iloc[-2].qvix == 30 and pd.isna(out.iloc[-1].qvix)
