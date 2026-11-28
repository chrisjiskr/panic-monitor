"""美股恐慌监控系统离线回归测试套件（P0–P5 全场景覆盖，100% Mock，零网络请求，零 Gangtise 积分消耗）。"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import yaml

import src.data as us_data
import src.modules as us_mods
import src.us_fallback as us_fb
from src.score import compute_panic_score, compute_regime_distribution
from src.us_fallback import FallbackResult


def _make_ohlc(closes: list[float], highs: list[float] | None = None, start: str = "2026-01-01") -> pd.DataFrame:
    idx = pd.bdate_range(start=start, periods=len(closes))
    h = highs if highs is not None else [c * 1.005 for c in closes]
    l_arr = [c * 0.995 for c in closes]
    return pd.DataFrame({"Open": closes, "High": h, "Low": l_arr, "Close": closes}, index=idx)


def test_p0_spy_proxy_never_corrupts_cache():
    """P0 核心回归：Yahoo + 腾讯同时失败切到 SPX.SPI (~7201 点) 时，必须用 SPX 自身 252 日序列算回撤，绝不覆写 SPY 缓存 781.62！"""
    # 构造 260 个交易日的 SPX.SPI 代理序列：最高 7844.52，最新 7201.09（真实回撤约 -8.20%）
    spx_closes = np.linspace(7400.0, 7800.0, 260).tolist()
    spx_closes[180] = 7844.52
    spx_closes[-1] = 7201.09
    spx_highs = [max(c, 7844.52 if i == 180 else c) for i, c in enumerate(spx_closes)]
    fake_spx_df = _make_ohlc(spx_closes, highs=spx_highs, start="2025-11-01")

    cache = {"high_52w": {"SPY": 781.62, "SOXX": 218.65}}

    def _dead_yf(*a, **k):
        raise RuntimeError("YF_DOWN")

    class _DeadTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("YF_DOWN")

    with (
        patch("yfinance.download", side_effect=_dead_yf),
        patch("yfinance.Ticker", _DeadTicker),
        patch("src.us_fallback.fetch_tencent_us_history", return_value=None),
        patch("src.us_fallback.fetch_gangtise_us_history", return_value=fake_spx_df),
        patch("src.us_fallback.record_fallback_hit"),
    ):
        res = us_data.fetch_drawdown("SPY", cache=cache, batch={})

    # 1) 回撤必须基于 SPX 自身序列（7201.09 / 7844.52 - 1 = -8.20%），绝不是 -2.89% 或 +821%
    assert res["same_scale"] is False
    assert res["is_proxy"] is True
    assert res["source"] == "gangtise:SPX.SPI"
    assert pytest.approx(res["drawdown_pct"], abs=1e-4) == (7201.09 / 7844.52 - 1.0)
    # 2) 日缓存中 SPY 的真实 52w 高点 781.62 必须纹丝不动（修复前会被污染成 7844.52 导致恢复后报 -90% 假极端！）
    assert cache["high_52w"]["SPY"] == 781.62


def test_p0_soxx_semi_basket_proxy_never_corrupts_cache():
    """P0 核心回归：SOXX 切到半导体龙头归一化篮子（100 基准，高点 165，现值 97 -> -41.21%）时绝不与缓存 218.65 混算。"""
    basket_vals = np.linspace(100.0, 160.0, 260).tolist()
    basket_vals[200] = 165.0
    basket_vals[-1] = 97.0
    fake_basket = _make_ohlc(basket_vals, highs=basket_vals, start="2025-11-01")
    cache = {"high_52w": {"SPY": 781.62, "SOXX": 218.65}}

    class _DeadTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("YF_DOWN")

    with (
        patch("yfinance.download", side_effect=RuntimeError("YF_DOWN")),
        patch("yfinance.Ticker", _DeadTicker),
        patch("src.us_fallback.fetch_tencent_us_history", return_value=None),
        patch("src.us_fallback.fetch_gangtise_semi_proxy", return_value=fake_basket),
        patch("src.us_fallback.record_fallback_hit"),
    ):
        res = us_data.fetch_drawdown("SOXX", cache=cache, batch={})

    assert res["same_scale"] is False
    assert res["is_proxy"] is True
    assert res["source"] == "gangtise:semi_basket"
    assert pytest.approx(res["drawdown_pct"], abs=1e-4) == (97.0 / 165.0 - 1.0)
    assert cache["high_52w"]["SOXX"] == 218.65


def test_p0_qqq_index_proxy_in_sector_breadth_formats_as_index_points():
    """P0 模块展示回归：当 QQQ 由 IXIC.O（23733.5 点）代理时，板块广度不得渲染成 '$23733.54'，应显示点数与代理标签。"""
    ixic_df = _make_ohlc(np.linspace(25000.0, 23733.54, 260).tolist(), start="2025-11-01")
    spy_df = _make_ohlc(np.linspace(760.0, 718.54, 260).tolist(), start="2025-11-01")
    frames = {"SPY": spy_df, "QQQ": ixic_df}
    fb_meta = {
        "QQQ": FallbackResult(
            df=ixic_df,
            source="gangtise:IXIC.O",
            label="Gangtise 纳指综合代理",
            same_scale=False,
            is_proxy=True,
        )
    }
    sb = us_mods.compute_sector_breadth(frames=frames, raw_metrics={"spy_dd_pct": -0.0807, "spy_last": 718.54}, fb_meta=fb_meta)
    qqq_row = next(s for s in sb["sectors"] if s["symbol"] == "QQQ")
    assert qqq_row["is_proxy"] is True
    assert "$" not in qqq_row["price_display"]
    assert "点（Gangtise 纳指综合代理）" in qqq_row["price_display"]


def test_full_yfinance_outage_fetch_all_and_source_tracking():
    """P3 & P5 回归：yfinance 100% 抛错时，fetch_all() 零缺项且逐因子返回精确备用来源与 T-1 标记。"""
    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))

    def _mock_fb(symbol: str, period: str = "1y") -> FallbackResult:
        if symbol == "^VIX":
            return FallbackResult(_make_ohlc([27.5, 26.62]), "cboe_direct_t1", "CBOE 官方（前一交易日）", True, is_t_minus_1=True)
        if symbol == "^VIX3M":
            return FallbackResult(_make_ohlc([25.8, 25.47]), "cboe_direct", "CBOE 官方", True)
        if symbol == "^VVIX":
            return FallbackResult(_make_ohlc([118.0, 114.07]), "cboe_direct", "CBOE 官方", True)
        if symbol == "SPY":
            return FallbackResult(_make_ohlc([781.62] * 250 + [718.78], highs=[781.62] * 251), "tencent_us", "腾讯美股", True)
        if symbol == "SOXX":
            return FallbackResult(_make_ohlc([218.48] * 250 + [128.62], highs=[218.48] * 251), "tencent_us", "腾讯美股", True)
        raise AssertionError(f"Unexpected symbol {symbol}")

    fake_cache = {
        "date": "2026-11-25",
        "high_52w": {},
        "hy_spread": 3.76,
        "hy_spread_20d_change": 0.12,
        "fear_greed": {"score": 17.4, "rating": "extreme fear", "previous_close": 17.0},
        "fear_greed_ts": 9e12,
    }

    class _DeadTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("YF_DOWN")

    with (
        patch("yfinance.download", side_effect=RuntimeError("YF_DOWN")),
        patch("yfinance.Ticker", _DeadTicker),
        patch("src.data.fetch_us_fallback", side_effect=_mock_fb),
        patch("src.data._load_daily_cache", return_value=fake_cache),
        patch("src.data._save_daily_cache", lambda c: None),
        patch("src.data._retry", side_effect=lambda fn, **kw: fn()),
    ):
        metrics = us_data.fetch_all("SPY", "SOXX")

    sc = compute_panic_score(metrics, cfg["weights"])
    reg = compute_regime_distribution(sc["total"], cfg["thresholds"], breakdown=sc["breakdown"])
    assert sc["critical_ok"] is True
    assert sc["missing"] == []
    assert reg["calm"] + reg["warning"] + reg["panic"] + reg["extreme"] == pytest.approx(100.0, abs=0.2)

    assert metrics["sources"]["vix"] == "cboe_direct_t1"
    assert metrics["source_flags"]["vix"]["is_t_minus_1"] is True
    assert metrics["sources"]["drawdown"] == "tencent_us"
    assert metrics["source_meta"]["fallback_count"] == 5


def test_p1_move_proxy_excluded_from_stress_count():
    """P1 回归：当 ^MOVE 使用 TLT 实现波代理时（哪怕代理值 >130），也绝不计入 stress_count 且标注『代理估算』。"""
    high_move_proxy = _make_ohlc([135.0] * 30)  # 若非代理本应触发 >=120 压力警报
    calm_tnx = _make_ohlc([4.20] * 30)
    calm_jpy = _make_ohlc([155.0] * 30)
    calm_dxy = _make_ohlc([103.0] * 30)
    calm_gld = _make_ohlc([330.0] * 30)
    calm_tlt = _make_ohlc([82.0] * 30)
    calm_spy = _make_ohlc([720.0] * 30)

    frames = {
        "^MOVE": high_move_proxy,
        "^TNX": calm_tnx,
        "JPY=X": calm_jpy,
        "DX-Y.NYB": calm_dxy,
        "GLD": calm_gld,
        "TLT": calm_tlt,
        "SPY": calm_spy,
    }
    fb_meta = {
        "^MOVE": FallbackResult(
            df=high_move_proxy,
            source="tlt_rv_proxy",
            label="TLT 实现波代理估算",
            same_scale=False,
            is_proxy=True,
        )
    }
    res = us_mods.compute_cross_asset_stress(frames=frames, raw_metrics={"hy_spread": 3.5, "hy_spread_20d_change": 0.0}, fb_meta=fb_meta)
    move_item = next(x for x in res["items"] if x["key"] == "move")

    assert res["move_is_proxy"] is True
    assert move_item["tag"] == "代理估算"
    assert move_item["excluded_from_count"] is True
    assert move_item["stress"] is False
    assert res["stress_count"] == 0
    assert res["total_checks"] == 4  # 5 项中剔除 MOVE 代理后剩 4 项实质指标


def test_p2_catalyst_calendar_expiry_warning():
    """P2 回归：当宏观日历最晚日期距今不足 60 天时，必须返回 calendar_expiring_soon=True 与明确提示文案。"""
    normal = us_mods.compute_catalyst_radar({"vix_term_ratio": 1.02}, ref_today=date(2026, 11, 25))
    assert normal["calendar_expiring_soon"] is False

    near_end = us_mods.compute_catalyst_radar({"vix_term_ratio": 1.02}, ref_today=date(2027, 11, 1))
    assert near_end["calendar_expiring_soon"] is True
    assert "日历数据即将过期，需要更新" in near_end["event_vol_note"]


def test_gangtise_paid_macro_6h_cooldown_lock(tmp_path: Path):
    """P5 回归：Gangtise 收费指标（30 积分/次）6 小时内第二次调用必须直接命中本地缓存，绝不二次请求客户端！"""
    state_file = tmp_path / ".us_fallback_state.json"
    mock_client = MagicMock()
    mock_client.call_tool.return_value = "| date | M00007108 |\n| - | - |\n| 20261123 | 26.62 |\n| 20261120 | 35.89 |\n"

    with (
        patch.object(us_fb, "FALLBACK_STATE_FILE", state_file),
        patch("src.us_fallback.gangtise_configured", return_value=True),
        patch("src.us_fallback.get_gangtise_client", return_value=mock_client),
    ):
        df1 = us_fb.fetch_gangtise_macro_fallback("^VIX")
        df2 = us_fb.fetch_gangtise_macro_fallback("^VIX")

    assert df1 is not None and float(df1["Close"].iloc[-1]) == 26.62
    assert df2 is not None and float(df2["Close"].iloc[-1]) == 26.62
    assert mock_client.call_tool.call_count == 1  # 严格只调用 1 次！


def test_patch_trailing_nan_close():
    """P5 回归：Yahoo 隔夜清算窗口日线末行 Close=NaN 时，自动用当日 1h 收盘价补齐。"""
    daily_idx = pd.to_datetime(["2026-11-23", "2026-11-24"])
    daily_df = pd.DataFrame(
        {
            "Open": [724.33, 715.15],
            "High": [727.98, 720.92],
            "Low": [713.53, 712.14],
            "Close": [722.29, np.nan],
        },
        index=daily_idx,
    )
    intra_idx = pd.to_datetime(["2026-11-24 14:30:00", "2026-11-24 15:30:00"])
    intra_df = pd.DataFrame({"Close": [717.10, 718.79]}, index=intra_idx)

    mock_ticker = MagicMock()
    mock_ticker.history.return_value = intra_df

    with patch("yfinance.Ticker", return_value=mock_ticker):
        patched = us_data._patch_trailing_nan_close("SPY", daily_df)

    assert pd.notna(patched.loc[daily_idx[-1], "Close"])
    assert float(patched.loc[daily_idx[-1], "Close"]) == pytest.approx(718.79)


def test_analog_matcher_empty_or_sparse_input_never_returns_100_similarity():
    """GPT 审查回归 1：当输入为空或有效维度 <3 时，必须诚实返回 insufficient_data=True 且 matches=[]，绝不能返回 100% 相似度！"""
    empty_res = us_mods.compute_analog_matcher({}, "2026-11-25")
    assert empty_res["insufficient_data"] is True
    assert empty_res["matches"] == []
    assert empty_res["summary"] == {}

    sparse_res = us_mods.compute_analog_matcher({"vix": 28.0, "vvix": 115.0}, "2026-11-25")
    assert sparse_res["insufficient_data"] is True
    assert sparse_res["matches"] == []


def test_analog_matcher_reports_matched_dimensions_and_sample_counts():
    """GPT 审查回归 1b：部分缺失（如 5/7 维有效）时，每条匹配样本标明实际匹配维度数，summary 标明各期限有效样本数 n。"""
    partial = {
        "vix": 28.29,
        "spy_dd_pct": -0.0830,
        "soxx_dd_pct": -0.4148,
        "vix_term_ratio": 1.076,
        "hy_spread": 3.63,
        "fear_greed": None,
        "vvix": None,
    }
    res = us_mods.compute_analog_matcher(partial, "2026-11-25")
    assert res["insufficient_data"] is False
    assert res["input_dims"] == 5
    assert len(res["matches"]) == 5
    assert all(m["matched_dims"] <= 5 and "/7 维" in m["dims_label"] for m in res["matches"])
    assert res["summary"]["spy_n_1y"] >= 1


def test_check_filters_ignores_weekend_and_holiday_rows(tmp_path: Path):
    """GPT 审查回归 2：即使历史 CSV 混入周日或节假日行，check_filters 也必须只按真实美股交易日计算连续天数。"""
    from scripts.run_daily import check_filters

    csv_p = tmp_path / "scores.csv"
    pd.DataFrame(
        [
            {"date": "2026-11-19", "total": 55.0},  # 周四（未达标）
            {"date": "2026-11-20", "total": 70.0},  # 周五（第 1 交易日达标）
            {"date": "2026-11-22", "total": 70.0},  # 周日脏数据（必须被忽略！不能算第 2 天！）
        ]
    ).to_csv(csv_p, index=False)

    metrics = {"vix": 30.0, "drawdown": {"drawdown_pct": -0.12, "market_date": "2026-11-23"}}
    score = {"total": 71.0}
    filt = check_filters(metrics, score, csv_p, {"min_peak_score": 68, "min_duration_days": 3}, market_date="2026-11-23")
    # 周五 + 周一 = 仅连续 2 个真实交易日（周日被剔除），故 duration 应为 2/3 未通过！
    assert filt["duration"]["value"] == "2/3"
    assert filt["duration"]["ok"] is False


def test_heartbeat_stale_detection_during_open_session(tmp_path: Path):
    """GPT 审查回归 3：在美股盘中时段若最近一次扫描已超 12 分钟（例如 Mac 合盖休眠），必须标记 heartbeat_stale=True！"""
    import os
    import time
    import scripts.web_server as ws

    fake_log = tmp_path / "launchd.log"
    fake_log.write_text("ok\n", encoding="utf-8")
    old_ts = time.time() - 45 * 60  # 45 分钟前
    os.utime(fake_log, (old_ts, old_ts))

    with patch.object(ws, "DATA_DIR", tmp_path), patch("scripts.web_server.load_notify_config", return_value={}):
        h_open = ws._system_health_info(session={"phase": "open"})
        h_closed = ws._system_health_info(session={"phase": "holiday"})

    assert h_open["heartbeat_stale"] is True
    assert "心跳延迟" in h_open["daemon_status"]
    assert h_closed["heartbeat_stale"] is False
    assert "休市待机" in h_closed["daemon_status"]


def test_check_filters_stops_counting_on_missing_trading_day_gap(tmp_path: Path):
    """Claude 复查回归 1：若周一达标、周二缺记录（例如休眠未跑）、周三达标，中间断档必须停止回溯，绝不能算连续 2 天！"""
    from scripts.run_daily import check_filters

    csv_p = tmp_path / "scores.csv"
    pd.DataFrame(
        [
            {"date": "2026-11-23", "total": 72.0},  # 周一（达标）
            # 2026-11-24 周二缺失！
        ]
    ).to_csv(csv_p, index=False)

    metrics = {"vix": 31.0, "drawdown": {"drawdown_pct": -0.11, "market_date": "2026-11-25"}}
    score = {"total": 70.0}
    filt = check_filters(metrics, score, csv_p, {"min_peak_score": 68, "min_duration_days": 3}, market_date="2026-11-25")
    # 因 11-24 缺失断档，11-25 只能算第 1 天（1/3），绝不能把 11-23 拼进来算 2/3！
    assert filt["duration"]["value"] == "1/3"
    assert filt["duration"]["ok"] is False


def test_premarket_before_0830_et_never_triggers_false_heartbeat_stale(tmp_path: Path):
    """Claude 复查回归 2：美东 04:00-08:30 守护进程尚未启动（daemon_expected=False），绝不能误报「心跳延迟」！"""
    import os
    import time
    import scripts.web_server as ws

    fake_log = tmp_path / "launchd.log"
    fake_log.write_text("ok\n", encoding="utf-8")
    old_ts = time.time() - 8 * 3600
    os.utime(fake_log, (old_ts, old_ts))

    with patch.object(ws, "DATA_DIR", tmp_path), patch("scripts.web_server.load_notify_config", return_value={}):
        h_early_pre = ws._system_health_info(session={"phase": "premarket", "daemon_expected": False})
        h_active_pre = ws._system_health_info(session={"phase": "premarket", "daemon_expected": True})

    assert h_early_pre["heartbeat_stale"] is False
    assert "心跳延迟" not in h_early_pre["daemon_status"]
    assert h_active_pre["heartbeat_stale"] is True
    assert "心跳延迟" in h_active_pre["daemon_status"]


def test_source_signature_ignores_primary_cache_flips():
    """Claude 复查回归 3：当 VIX 处于备用源时，HY 利差在 fred 与 fred_cached 之间日常切换不得改变 signature（防每天多推一次）。"""
    s1 = us_data.summarize_sources(
        {"vix": "cboe_direct_t1", "vix_term": "cboe_direct_t1", "drawdown": "yahoo", "tech_drawdown": "yahoo", "vvix": "yahoo", "hy_spread": "fred", "fear_greed": "cnn"}
    )
    s2 = us_data.summarize_sources(
        {"vix": "cboe_direct_t1", "vix_term": "cboe_direct_t1", "drawdown": "yahoo", "tech_drawdown": "yahoo", "vvix": "yahoo", "hy_spread": "fred_cached", "fear_greed": "cnn_cached"}
    )
    assert s1["signature"] == s2["signature"] == "vix:cboe_direct_t1|vix_term:cboe_direct_t1"


def test_24x5_session_mode_detection():
    """24x5 全天候时段识别回归：覆盖周日 18:00 ET 唤醒、夜盘、盘前、正盘、盘后与周五 20:00 ET 后休市。"""
    from zoneinfo import ZoneInfo
    from datetime import datetime

    et = ZoneInfo("America/New_York")
    assert us_data.detect_us_session_mode(datetime(2026, 11, 28, 12, 0, tzinfo=et)) == "weekend"      # 周六
    assert us_data.detect_us_session_mode(datetime(2026, 11, 29, 17, 30, tzinfo=et)) == "weekend"     # 周日 17:30 休市
    assert us_data.detect_us_session_mode(datetime(2026, 11, 29, 18, 5, tzinfo=et)) == "overnight"    # 周日 18:05 夜盘开启
    assert us_data.detect_us_session_mode(datetime(2026, 11, 30, 6, 0, tzinfo=et)) == "premarket"     # 周一 06:00 盘前
    assert us_data.detect_us_session_mode(datetime(2026, 11, 30, 11, 0, tzinfo=et)) == "open"         # 周一 11:00 正盘
    assert us_data.detect_us_session_mode(datetime(2026, 11, 30, 17, 30, tzinfo=et)) == "afterhours"  # 周一 17:30 盘后
    assert us_data.detect_us_session_mode(datetime(2026, 11, 30, 22, 0, tzinfo=et)) == "overnight"    # 周一 22:00 夜盘
    assert us_data.detect_us_session_mode(datetime(2026, 12, 4, 20, 5, tzinfo=et)) == "weekend"       # 周五 20:05 周末休市
