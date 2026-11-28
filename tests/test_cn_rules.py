from datetime import date, datetime

import pandas as pd
import pytest

from cn_panic import run_intraday as monitor
from cn_panic.confirmation import check_confirmation, is_session, previous_session
from cn_panic.score import compute_cn_despair_confidence, compute_cn_despair_score, compute_cn_panic_score


DAY = "2026-11-26"
PRIOR = {"2026-11-24": 90.0, "2026-11-25": 90.0}


def market(erp=6.5):
    return {"market_date": DAY, "vol_drought_pctile": 1.0, "qvix": 45.0, "rv20": 12.0,
            "zz1000": {"drawdown_pct": -0.40}, "hs300": {"drawdown_pct": -0.30}, "erp": erp}


@pytest.mark.parametrize("erp", [None, float("nan"), float("inf")])
def test_missing_erp_is_unknown_and_never_fully_confirmed(erp):
    metrics, cfg = market(erp), monitor.load_config()
    score = compute_cn_despair_score(metrics, cfg["despair_weights"])
    result = check_confirmation("despair", metrics, score, PRIOR, cfg["despair_filters"], DAY)
    progress = compute_cn_despair_confidence(metrics, score, result, cfg["despair_filters"])
    assert result["duration"]["ok"] and score["total"] > 90
    assert result["erp"]["value"] is None and not result["erp"]["ok"] and not result["all_pass"]
    assert progress["confidence"] == 85
    assert "ERP未知" in progress["gap_summary"]


@pytest.mark.parametrize("engine", ["stampede", "despair"])
def test_trading_sessions_gaps_and_observed_thresholds(engine):
    def evaluate(history, day=DAY):
        return check_confirmation(engine, market(), {"total": 90, "critical_ok": True}, history, {}, day)

    assert evaluate(PRIOR)["all_pass"]
    gap = evaluate({"2026-11-12": 100, "2026-11-18": 100})
    assert gap["duration"]["value"] == "1/3" and "2026-11-25" in gap["duration"]["pending"]
    assert not gap["all_pass"]
    assert evaluate({"2026-11-25": 90, "2026-11-26": 90, "2026-11-27": 90})["duration"]["value"] == "2/3"
    assert not evaluate({"2026-11-24": 90, "2026-11-25": 2})["all_pass"]
    assert evaluate({"2026-09-29": 90, "2026-09-30": 90}, "2026-10-08")["all_pass"]
    assert evaluate({"2026-11-19": 90, "2026-11-20": 90}, "2026-11-23")["all_pass"]
    assert "日历" in evaluate(PRIOR, "2099-11-25")["duration"]["pending"]


def test_legacy_schema_checks_core_columns_and_latest_duplicate():
    old = pd.DataFrame([
        {"date": "2026-11-23", "total": 90, "despair_total": 90},
        {"date": "2026-11-24", "total": 90, "despair_total": 70, "zz1000_dd": -0.40, "qvix": 30, "vol_drought_pctile": 5},
        {"date": "2026-11-24", "total": 62, "despair_total": 50, "zz1000_dd": -0.40, "rv20": 25, "vol_drought_pctile": 5},
        {"date": "2026-11-25", "total": 95, "despair_total": 90, "stampede_valid": "false", "despair_valid": True},
    ])
    assert monitor._history_scores(old, "stampede") == {"2026-11-23": None, "2026-11-24": 62, "2026-11-25": None}
    assert monitor._history_scores(old, "despair") == {"2026-11-23": None, "2026-11-24": 50, "2026-11-25": 90}


def test_missing_drawdown_cannot_become_calm_or_extreme():
    cfg = monitor.load_config()
    metrics = market() | {"zz1000": {"last": 100, "drawdown_pct": None}, "hs300": {"drawdown_pct": None}}
    assert not compute_cn_panic_score(metrics, cfg["weights"])["critical_ok"]
    assert not compute_cn_despair_score(metrics, cfg["despair_weights"])["critical_ok"]
    metrics["hs300"]["drawdown_pct"] = -0.03
    assert not compute_cn_despair_score(metrics, cfg["despair_weights"])["critical_ok"]
    metrics["hs300"]["drawdown_pct"] = -0.30
    assert compute_cn_despair_score(metrics, cfg["despair_weights"])["critical_ok"]


@pytest.mark.parametrize("hour,minute,expected", [(9, 30, False), (14, 49, False), (14, 50, True),
                                                    (15, 5, True), (15, 6, False)])
def test_close_confirm_window_config_and_trading_date(hour, minute, expected):
    sample = datetime(2026, 11, 26, hour, minute, tzinfo=monitor.CN_TZ)
    assert monitor.close_confirm_window(sample, DAY, 1450) is expected
    assert not monitor.close_confirm_window(sample, "2026-11-25", 1450)
    assert not monitor.close_confirm_window(sample.replace(day=28), "2026-11-28", 1450)
    assert not is_session(date(2026, 10, 7))
    assert previous_session(date(2026, 10, 8)) == date(2026, 9, 30)


def test_run_missing_and_recovery_with_real_csv_and_excel(tmp_path, monkeypatch, capsys):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 26, 14, 50, tzinfo=tz)

    cfg = monitor.load_config()
    cfg["output"]["data_dir"] = str(tmp_path)
    monkeypatch.setattr(monitor, "datetime", Clock)
    monkeypatch.setattr(monitor, "load_config", lambda: cfg)
    frames = iter([{"market_date": DAY}, market(), {"market_date": DAY},
                   market() | {"qvix": None, "rv20": None, "vol_drought_pctile": 50.0},
                   market() | {"market_date": "2026-11-25"}])
    monkeypatch.setattr(monitor, "fetch_intraday_all", lambda: next(frames))
    monkeypatch.setenv("FORCE_RUN", "1")
    history = tmp_path / cfg["output"]["history_file"]
    intraday = tmp_path / cfg["output"]["intraday_file"]
    assert monitor.main() == 0
    output = capsys.readouterr().out
    assert "RESULT_LEVEL=UNKNOWN" in output and "RESULT_DESPAIR_LEVEL=UNKNOWN" in output
    assert "100% CALM" not in output and "RESULT_CONF=\n" in output
    assert pd.isna(pd.read_csv(history).iloc[-1]["total"])
    assert monitor.main() == 0
    capsys.readouterr()
    good = pd.read_csv(history)
    assert good.iloc[-1]["level"] != "UNKNOWN"
    assert monitor.main() == 0
    capsys.readouterr()
    pd.testing.assert_frame_equal(good, pd.read_csv(history))
    assert pd.read_csv(intraday).iloc[-1]["stampede_level"] == "UNKNOWN"
    assert monitor.main() == 0
    capsys.readouterr()
    partial = pd.read_csv(history).iloc[-1]
    assert partial["total"] == good.iloc[-1]["total"]
    assert partial["despair_total"] < good.iloc[-1]["despair_total"]
    before = history.read_bytes(), intraday.read_bytes()
    assert monitor.main() == 0
    assert "RESULT_DATA_SKIP=true" in capsys.readouterr().out
    assert before == (history.read_bytes(), intraday.read_bytes())
    assert (tmp_path / cfg["output"]["excel_file"]).exists()


def test_intraday_legacy_extra_columns_append_and_quote_provenance(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 26, 10, 0, tzinfo=tz)

    cfg = monitor.load_config()
    cfg["output"]["data_dir"] = str(tmp_path)
    monkeypatch.setattr(monitor, "datetime", Clock)
    monkeypatch.setattr(monitor, "load_config", lambda: cfg)
    monkeypatch.setattr(monitor, "export_monitor_excel", lambda *args, **kwargs: None)
    t = "2026-11-26T09:59:00+08:00"
    metrics = market() | {"qvix_observed_at": {"50": t}, "qvix_50": 45,
                          "daily_observed_dates": {"rv20": "2026-11-25"},
                          "im_basis": {"basis_ann_pct": -12.0, "contract": "IM2612", "observed_at": t}}
    monkeypatch.setattr(monitor, "fetch_intraday_all", lambda: metrics)
    intraday = tmp_path / cfg["output"]["intraday_file"]
    intraday.write_text("ts_cn,legacy_field\n2026-11-25 13:00:00,old\n")
    assert monitor.main() == 0
    original_storage = intraday.stat().st_ino
    existing = intraday.read_bytes()
    assert monitor.main() == 0
    assert intraday.stat().st_ino == original_storage and intraday.read_bytes().startswith(existing)
    data = pd.read_csv(intraday)
    assert data["legacy_field"].iloc[0] == "old" and pd.isna(data["legacy_field"].iloc[-1])
    last = data.iloc[-1]
    assert last["vol_source"] == "QVIX" and last["qvix_50_observed_at"] == t
    assert last["rv20_observed_date"] == "2026-11-25" and last["im_observed_at"] == t


@pytest.mark.parametrize("hs_time,zz_time,erp_uses_spot,expected", [
    ("14:46", "14:48", True, (True, True)),
    ("10:00", "14:48", True, (False, False)),
    ("10:00", "14:48", False, (False, True)),  # B 深跌由 ZZ 独立确认
    ("14:46", "10:00", False, (False, False)),
    (None, None, False, (False, False)),
    ("14:46", "14:55", False, (False, False)),  # 不能读取未来时刻
])
def test_close_uses_underlying_observation_time(hs_time, zz_time, erp_uses_spot, expected):
    data = market() | {"erp_uses_hs300_spot": erp_uses_spot}
    for name, time in (("hs300", hs_time), ("zz1000", zz_time)):
        data[name]["observed_at"] = f"{DAY}T{time}:00+08:00" if time else None
    cfg = monitor.load_config()
    stampede = compute_cn_panic_score(data, cfg["weights"])
    despair = compute_cn_despair_score(data, cfg["despair_weights"])
    sample = datetime(2026, 11, 26, 14, 50, tzinfo=monitor.CN_TZ)
    assert monitor._close_confirm_sources(data, stampede, despair, sample, DAY, 1445) == expected
