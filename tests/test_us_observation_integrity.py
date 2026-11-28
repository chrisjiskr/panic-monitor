import json
import multiprocessing
import threading
import zipfile
from datetime import datetime

import pandas as pd
import pytest

from scripts import run_daily, web_server as web
from src.excel_export import export_monitor_excel
from src.score import compute_panic_score, score_hy_spread
from src.us_observations import history_rating, persist_observation, read_recent_rows
from src.us_sessions import ET


def metrics(day, hy=6):
    return {"vix": 39, "drawdown": {"drawdown_pct": -.18, "symbol": "SPY", "market_date": day},
            "fear_greed": {"score": 12}, "hy_spread": hy, "session_mode": "open"}


def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "DATA_DIR", tmp_path)
    monkeypatch.setattr(web, "get_all_modules", lambda **kw: {})
    monkeypatch.setattr(web, "get_deep_sentiment", lambda **kw: {})
    monkeypatch.setattr(web, "_system_health_info", lambda **kw: {})
    monkeypatch.setattr(web, "_LAST_LIVE_SNAPSHOT", None)


@pytest.mark.parametrize("hy,valid,coverage", [(6, True, .75), (None, False, .65)])
def test_snapshot_uses_only_current_sample_even_with_old_complete_daily(tmp_path, monkeypatch, hy, valid, coverage):
    isolate(monkeypatch, tmp_path)
    pd.DataFrame([{"date": "2026-11-20", "vix": 21, "drawdown_pct": -.05, "vix_term_ratio": 1,
                   "tech_drawdown_pct": -.10}]).to_csv(tmp_path / "scores.csv", index=False)
    (tmp_path / ".daily_cache.json").write_text(json.dumps({"hy_spread": 6, "hy_spread_20d_change": 2}))
    pd.DataFrame([{"market_date": "2026-11-25", "ts_et": "2026-11-25 13:00", "vix": 39,
                   "drawdown_pct": -.18, "hy_spread": hy, "fear_greed": 12}]).to_csv(tmp_path / "intraday_scores.csv", index=False)
    snap = web.get_fast_snapshot()
    current = compute_panic_score(metrics("2026-11-25", hy), web._load_cfg()["weights"])
    assert snap["score"]["valid"] is valid and snap["score"]["weight_coverage"] == coverage
    assert snap["score"]["total"] == (current["total"] if valid else None)
    assert snap["raw_metrics"]["hy_spread_20d_change"] is None
    assert snap["raw_metrics"]["vix_term_ratio"] is None and snap["raw_metrics"]["soxx_dd_pct"] is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_missing_credit_change_and_invalid_factors(bad):
    assert score_hy_spread(3.5, bad) == score_hy_spread(3.5)
    assert score_hy_spread(bad, 2.2) is None
    assert history_rating({"vix": bad, "fear_greed": bad}, web._load_cfg()["weights"]) == {
        "score_valid": False, "weight_coverage": 0, "total": None, "proxy_total": None}


def test_sessions_strict_gate_and_unmatured_returns():
    def row(day, valid=True):
        return {"date": "2026-11-" + day, "total": 81 if valid else None, "score_valid": valid,
                "vix": 36, "drawdown_pct": -.14}
    rows = [row(d) for d in ("10", "11", "20", "23", "24")] + [row("25", False), row("27")]
    stats = web._compute_dynamic_strict_benchmark(rows, {})
    assert stats["strict_dates"] == ["2026-11-24"] and rows[2]["breakBefore"]
    assert stats["valid_days"] == 6 and stats["proxy_days"] == 1 and stats["missing_sessions"] == 6
    assert stats["avg_1y_pct"] is None and stats["win_rate_1y_pct"] is None
    assert web._compute_dynamic_strict_benchmark([row(d) for d in ("24","25","27")], {})["strict_dates"] == ["2026-11-27"]


def test_cold_failure_cooldown_and_recovery(tmp_path, monkeypatch):
    isolate(monkeypatch, tmp_path)
    def fail(**kw):
        raise RuntimeError("mock feed outage")
    monkeypatch.setattr(web, "fetch_all", fail)
    first = web.get_fast_snapshot()
    assert first["score"]["valid"] is False
    assert not (tmp_path / "scores.csv").exists()
    result = []
    worker = threading.Thread(target=lambda: result.append(web.trigger_live_refresh()), daemon=True)
    worker.start()
    worker.join(2)
    assert result and result[0]["source_mode"] == "cooldown_cached"
    monkeypatch.setattr(web, "fetch_all", lambda **kw: metrics("2026-11-25"))
    assert web.trigger_live_refresh(force=True)["score"]["valid"]
    assert len(pd.read_csv(tmp_path / "intraday_scores.csv")) == 2


def _write_process(directory, day, start):
    sample = metrics(day)
    cfg = web._load_cfg()
    stamp = datetime.fromisoformat(day + " 11:00").replace(tzinfo=ET)
    score = compute_panic_score(sample, cfg["weights"])
    start.wait(timeout=15)
    persist_observation(directory, cfg["output"], sample, score, {}, "BUY", "BUY", 75,
                        at=stamp, market_date=day, formal=True, force_excel=True, exporter=export_monitor_excel)


def test_concurrent_writers_migrate_header_and_keep_both_samples(tmp_path):
    intraday = tmp_path / "intraday_scores.csv"
    pd.DataFrame([{"market_date": "2026-11-19", "ts_et": "2026-11-19 10:00", "vix": 18}]).to_csv(intraday, index=False)
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Barrier(2)
    processes = [ctx.Process(target=_write_process, args=(tmp_path, day, start)) for day in ("2026-11-23", "2026-11-24")]
    for proc in processes:
        proc.start()
    for proc in processes:
        proc.join(timeout=25)
        assert proc.exitcode == 0
    assert list(pd.read_csv(tmp_path / "scores.csv").date) == ["2026-11-23", "2026-11-24"]
    rows = read_recent_rows(intraday, 5)
    assert sorted(rows.vix) == [18, 39, 39] and sorted(rows.market_date) == ["2026-11-19", "2026-11-23", "2026-11-24"]
    assert rows.observation_json.notna().sum() == 2
    with zipfile.ZipFile(tmp_path / "panic_monitor.xlsx") as book:
        assert book.testzip() is None
        assert book.read("xl/worksheets/sheet1.xml").count(b"<row ") == 4


def test_missing_core_and_failed_excel_still_produce_machine_fields(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_daily, "ROOT", tmp_path)
    monkeypatch.setattr(run_daily, "load_config", web._load_cfg)
    def fail_export(*args, **kwargs):
        raise OSError("simulated export failure")
    monkeypatch.setattr(run_daily, "export_monitor_excel", fail_export)
    monkeypatch.setattr(run_daily, "fetch_all", lambda **kw: {"vix": None, "drawdown": None, "session_mode": "open"})
    assert run_daily.main() == 0
    output = capsys.readouterr().out
    assert "RESULT_VALID=false" in output and "RESULT_SCORE=\n" in output and "RESULT_LEVEL=UNKNOWN" in output
    rows = pd.read_csv(tmp_path / "data" / "intraday_scores.csv")
    assert rows.iloc[0].level == "UNKNOWN" and pd.isna(rows.iloc[0].total)
    assert not (tmp_path / "data" / "scores.csv").exists()


def test_canonical_timestamps_for_legacy_and_offset_history(tmp_path, monkeypatch):
    isolate(monkeypatch, tmp_path)
    day = "2026-11-25"
    pd.DataFrame([{"date": day, "ts_et": day + " 13:30", "vix": 20}]).to_csv(tmp_path / "scores.csv", index=False)
    pd.DataFrame([{"market_date": day, "ts_et": day + "T18:00:00Z", "vix": 32},
                  {"market_date": day, "ts_et": day + " 14:00:00", "vix": 48}]).to_csv(tmp_path / "intraday_scores.csv", index=False)
    assert web.get_fast_snapshot()["raw_metrics"]["vix"] == 48
    history = web.get_history_payload()
    assert [r["vix"] for r in history["intraday"]] == [32, 48]
    assert all(r["total"] is None and not r["score_valid"] for r in history["intraday"])


def test_cli_then_web_share_same_day_gate_and_completed_et_time(tmp_path, monkeypatch, capsys):
    isolate(monkeypatch, tmp_path)
    day = "2026-11-25"
    now = datetime.fromisoformat(day + " 15:31:15").replace(tzinfo=ET)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(run_daily, "datetime", Clock)
    monkeypatch.setattr(web, "datetime", Clock)
    monkeypatch.setattr(run_daily, "load_config", web._load_cfg)
    monkeypatch.setattr(run_daily, "ROOT", tmp_path)
    monkeypatch.setattr(web, "DATA_DIR", tmp_path / "data")
    sample = {**metrics(day), "asof": day + "T20:30:02Z",
              "factor_asof": {"vix": day, "hy_spread": "2026-11-24"}, "hy_spread_20d_change": 1.7}
    monkeypatch.setattr(run_daily, "fetch_all", lambda **kw: sample)
    assert run_daily.main() == 0
    out = capsys.readouterr().out
    assert "RESULT_OBSERVED_HHMM=1530" in out and "RESULT_OBSERVED_AT=2026-11-25T15:30:02-05:00" in out
    assert "RESULT_VALID=true" in out
    before = (web.DATA_DIR / "scores.csv").read_bytes()
    from_cache = web.get_fast_snapshot()
    assert from_cache["raw_metrics"]["hy_spread_20d_change"] == 1.7 and from_cache["factor_asof"] == sample["factor_asof"]
    monkeypatch.setattr(web, "fetch_all", lambda **kw: {**metrics(day, hy=None), "asof": day + "T20:31:03Z"})
    live = web.trigger_live_refresh(force=True)
    assert not live["score"]["valid"] and before == (web.DATA_DIR / "scores.csv").read_bytes()
    assert web.get_fast_snapshot()["score"] == live["score"]
    last = web.get_history_payload()["intraday"][-1]
    assert not last["score_valid"] and last["proxy_total"] == live["score"]["proxy_total"]


def test_daily_quotes_and_credit_source_asof_survive_cache(monkeypatch):
    from src import data
    from unittest.mock import Mock
    day = "2026-11-25"
    bars = pd.DataFrame({"Close": [17., 18.]}, index=pd.to_datetime(["2026-11-24", day]))
    bars.attrs["source"] = "gangtise_daily"
    for symbol, getter in (("^VIX", data.fetch_vix_info), ("^VIX3M", data.fetch_vix3m_info), ("^VVIX", data.fetch_vvix_info)):
        assert getter({symbol: bars})["quote_asof"] == day
        assert getter({symbol: bars})["source"] == "gangtise_daily"
    csv = pd.DataFrame({"date": pd.bdate_range(end=day, periods=21), "value": range(21)}).to_csv(index=False)
    response = Mock(text=csv)
    monkeypatch.setattr(data.requests, "get", lambda *a, **kw: response)
    cache = {}
    assert data.fetch_hy_spread_info(cache)["quote_asof"] == day
    assert data.fetch_hy_spread_info(cache) == {"hy_spread": 20., "hy_spread_20d_change": 20., "source": "fred_cached", "quote_asof": day}
    assert data.fetch_hy_spread_info({"hy_spread": 4, "hy_spread_20d_change": .1})["quote_asof"] is None


def test_no_total_and_storage_exception_keep_scan_machine_fields(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_daily, "ROOT", tmp_path)
    monkeypatch.setattr(run_daily, "load_config", web._load_cfg)
    sample = metrics("2026-11-25", hy=None)
    score = compute_panic_score(sample, web._load_cfg()["weights"])
    monkeypatch.setattr(run_daily, "fetch_all", lambda **kw: sample)
    monkeypatch.setattr(run_daily, "compute_panic_score", lambda *args: {**score, "total": None})
    def fail(*args, **kwargs):
        raise OSError("disk error")
    monkeypatch.setattr(run_daily, "persist_observation", fail)
    assert run_daily.main() == 0
    output = capsys.readouterr().out
    assert "RESULT_STORAGE_WARNING=采样存储失败" in output and "RESULT_VALID=false" in output and "RESULT_MARKET_DATE=2026-11-25" in output


def test_cooldown_uses_elapsed_sessions_with_missing_rows():
    days = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-02-03", "2026-02-04", "2026-02-05"]
    rows = [{"date": day, "total": 75, "score_valid": True, "vix": 35, "drawdown_pct": -.13} for day in days]
    stats = web._compute_dynamic_strict_benchmark(rows, {days[-1]: {"spy_dd20": -.11}})
    assert stats["strict_dates"] == ["2026-01-06", "2026-02-05"]
    assert stats["independent_episodes"] == 1 and stats["n_dd20"] == 0


def test_legacy_cached_sample_preserves_archived_total_and_credit_points(tmp_path, monkeypatch):
    isolate(monkeypatch, tmp_path)
    row = dict(market_date="2026-11-25", ts_et="2026-11-27 01:25:56", total=55.9, vix=26.8,
               vix_term_ratio=1.0194, drawdown_pct=-.0831, tech_drawdown_pct=-.4147, vvix=115.38,
               hy_spread=3.72, hy_pts=3.85, fear_greed=15)
    pd.DataFrame([row]).to_csv(tmp_path / "intraday_scores.csv", index=False)
    snap = web.get_fast_snapshot()
    assert snap["score"]["valid"] and snap["score"]["total"] == row["total"]
    assert snap["raw_metrics"]["hy_spread_20d_change"] is None and snap["raw_metrics"]["hy_archived_score"] == 38.5
    assert next(f for f in snap["factors"] if f["key"] == "hy_spread")["weighted_points"] == 3.85


def test_archived_credit_floor_only_when_expansion_unavailable():
    sample = {**metrics("2026-11-25", hy=3.72), "hy_archived_score": 38.5}
    weights = web._load_cfg()["weights"]
    assert compute_panic_score(sample, weights)["breakdown"]["hy_spread"]["score"] == 38.5
    sample["hy_spread_20d_change"] = .2
    assert compute_panic_score(sample, weights)["breakdown"]["hy_spread"]["score"] == 23
    sample.update(hy_spread=None, hy_spread_20d_change=None)
    assert compute_panic_score(sample, weights)["breakdown"]["hy_spread"]["score"] is None
