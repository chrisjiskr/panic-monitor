"""四维深层情绪引擎纯离线单元测试（100% Mock，零网络依赖）。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import src.deep_sentiment as ds


def _make_ohlcv(prices: list[float], volumes: list[float] | None = None, opens: list[float] | None = None) -> pd.DataFrame:
    n = len(prices)
    idx = pd.bdate_range(end="2026-11-25", periods=n)
    closes = np.array(prices, dtype=float)
    op = np.array(opens, dtype=float) if opens is not None else closes * 1.001
    vol = np.array(volumes, dtype=float) if volumes is not None else np.full(n, 1_000_000.0)
    return pd.DataFrame({"Open": op, "High": np.maximum(op, closes), "Low": np.minimum(op, closes), "Close": closes, "Volume": vol}, index=idx)


def test_positioning_layer_deep_flush():
    # 下跌趋势 + 高实现波（~35% 年化）触发 CTA -100% & Vol-Control 机械降杠杆
    n = 210
    rng = np.random.default_rng(42)
    base = np.linspace(600.0, 500.0, n)
    # 最后 25 天加入大幅波动（±2.5% 震荡且尾日收低）推高 RV20 并保持均线空头排列
    shocks = np.zeros(n)
    shocks[-25:] = np.array([((-1) ** (i + 1)) * 14.0 for i in range(25)])
    spy_df = _make_ohlcv((base + shocks).tolist())
    qqq_df = _make_ohlcv(np.linspace(500.0, 410.0, n).tolist())
    soxx_df = _make_ohlcv(np.linspace(260.0, 180.0, n).tolist())

    soxl_df = _make_ohlcv([20.0] * 30, volumes=[100_000_000.0] * 30)  # $2.0B
    soxs_df = _make_ohlcv([15.0] * 30, volumes=[100_000_000.0] * 30)  # $1.5B -> bear share 42.9%
    tqqq_df = _make_ohlcv([50.0] * 30, volumes=[60_000_000.0] * 30)
    sqqq_df = _make_ohlcv([25.0] * 30, volumes=[40_000_000.0] * 30)

    frames = {
        "SPY": spy_df,
        "QQQ": qqq_df,
        "SOXX": soxx_df,
        "SOXL": soxl_df,
        "SOXS": soxs_df,
        "TQQQ": tqqq_df,
        "SQQQ": sqqq_df,
    }
    cot_data = {
        "sp500": {"report_date": "2026-11-17", "open_interest": 2_000_000, "asset_mgr_net": 800_000, "lev_fund_net": -220_000, "lev_fund_net_pct_oi": -11.0},
        "nasdaq": {"report_date": "2026-11-17", "open_interest": 300_000, "asset_mgr_net": 80_000, "lev_fund_net": -15_000, "lev_fund_net_pct_oi": -5.0},
        "vix": {"report_date": "2026-11-17", "open_interest": 400_000, "asset_mgr_net": 10_000, "lev_fund_net": -70_000, "lev_fund_net_pct_oi": -17.5},
    }

    res = ds.compute_positioning_layer(frames, cot_data)
    assert res["cta_score_pct"] == -100.0
    assert res["vol_ctrl_leverage"] is not None and res["vol_ctrl_leverage"] <= 0.65
    assert res["semi_lev_etf"]["bear_share_pct"] == pytest.approx(42.9, abs=0.2)
    assert res["status_tag"] == "筹码深度出清"
    for forbidden in ("买入", "加仓", "股数", "仓位比例"):
        assert forbidden not in res["summary"]


def test_options_micro_layer_negative_gamma_and_walls(monkeypatch):
    calls_df = pd.DataFrame([
        {"strike": 720.0, "openInterest": 5_000, "impliedVolatility": 0.22},
        {"strike": 750.0, "openInterest": 18_000, "impliedVolatility": 0.21},
    ])
    puts_df = pd.DataFrame([
        {"strike": 680.0, "openInterest": 45_000, "impliedVolatility": 0.28},
        {"strike": 660.0, "openInterest": 22_000, "impliedVolatility": 0.30},
    ])

    class FakeTicker:
        options = ["2026-12-04", "2026-12-11"]

        def option_chain(self, exp):
            return SimpleNamespace(calls=calls_df, puts=puts_df)

    monkeypatch.setattr(ds.yf, "Ticker", lambda sym: FakeTicker())

    frames = {
        "^VIX9D": _make_ohlcv([28.0, 31.5]),
        "^VIX": _make_ohlcv([24.0, 27.0]),
        "^VIX3M": _make_ohlcv([25.0, 26.0]),
        "^VIX6M": _make_ohlcv([25.5, 26.5]),
        "^SKEW": _make_ohlcv([140.0, 148.2]),
        "SPY": _make_ohlcv([705.0, 700.0]),
    }
    cnn_subs = {"put_call_options": {"score": 8.0, "rating": "extreme fear", "value": 0.925}}
    res = ds.compute_options_micro_layer(frames, cnn_subs, {"vix": 27.0, "vix3m": 26.0, "spy_last": 700.0})

    assert res["curve"]["vix9d_vix_ratio"] == pytest.approx(31.5 / 27.0, abs=0.002)
    assert res["equity_pcr_5d"] == 0.925
    assert res["skew"] == 148.2
    assert res["gex"]["put_wall"] == 680.0
    assert res["gex"]["call_wall"] == 750.0
    assert res["gex"]["net_gex_million"] < -50.0
    assert "负 Gamma" in res["gex"]["gamma_regime"]
    assert res["status_tag"] == "期权对冲极度拥挤"


def test_internal_breadth_capitulation_and_thrust():
    # 构造 40 只股票：大部分在 MA50 下方；倒数第 3 日全线暴跌（90% 投降日），倒数第 1 日全线大涨（90% 反攻日）
    core_frames = {}
    for i, sym in enumerate(ds.CORE_50_UNIVERSE[:40]):
        prices = list(np.linspace(120.0, 95.0, 210))
        if i < 38:
            prices[-3] = prices[-4] * 0.96  # 95% 股票同日下跌
            prices[-2] = prices[-3] * 0.998
            prices[-1] = prices[-2] * 1.04  # 95% 股票随后反攻大涨
        else:
            prices[-3] = prices[-4] * 1.01
            prices[-1] = prices[-2] * 0.99
        core_frames[sym] = _make_ohlcv(prices, volumes=[2_000_000.0] * 210)

    cnn_subs = {
        "stock_price_strength": {"value": -6.5, "score": 10.0, "rating": "extreme fear"},
        "stock_price_breadth": {"value": 280.4, "score": 15.0, "rating": "extreme fear"},
        "safe_haven_demand": {"value": -7.2, "score": 12.0, "rating": "extreme fear"},
    }
    res = ds.compute_internal_breadth_layer(core_frames, cnn_subs)
    assert res["sample_size"] == 40
    assert res["pct_above_ma50"] <= 15.0
    assert len(res["capitulation_days_10d"]) >= 1
    assert len(res["thrust_days_10d"]) >= 1
    assert res["status_tag"] == "投降后现反攻信号"


def test_narrative_reflex_layer_bad_news_good_reaction():
    headlines = [
        {"source": "CNBC", "title": "Stocks plunge on fresh tariff fears and trade war warning"},
        {"source": "MarketWatch", "title": "Nasdaq selloff deepens as tariff shock hits chip stocks"},
        {"source": "GoogleNews", "title": "Wall Street panic grows over tariff impact and recession risk"},
        {"source": "CNBC", "title": "Treasury yields steady after Fed remarks"},
    ]
    # 构造 SPY/QQQ/SOXX/NVDA 跳空低开收阳反包（连续 2 天 × 4 标的 = 8 次）且 VIX 逆势下跌 >= 2%
    gap_prices = [100.0, 100.0, 100.0, 100.0, 99.9, 99.8, 99.7]
    gap_opens = [100.0, 100.0, 100.0, 99.0, 99.0, 98.8, 98.5]  # 相对前收低开 > 0.4%，收盘反包 >50% 缺口
    vix_prices = [30.0, 30.0, 29.0, 28.0, 27.0, 26.0, 25.0]  # 每日跌 > 3%

    frames = {
        "SPY": _make_ohlcv(gap_prices, opens=gap_opens),
        "QQQ": _make_ohlcv(gap_prices, opens=gap_opens),
        "SOXX": _make_ohlcv(gap_prices, opens=gap_opens),
        "NVDA": _make_ohlcv(gap_prices, opens=gap_opens),
        "^VIX": _make_ohlcv(vix_prices),
    }

    res = ds.compute_narrative_reflex_layer(frames, headlines=headlines)
    assert res["headlines_scanned"] == 4
    assert res["fear_density_pct"] == 75.0
    assert res["concentration_pct"] > 0
    assert res["gap_reversals_5d"] >= 4
    assert res["vol_crush_days_5d"] >= 2
    assert res["status_tag"] == "显现利空钝化特征"


def test_deep_sentiment_cache_hit_and_non_blocking(tmp_path, monkeypatch):
    cache_file = tmp_path / ".deep_sentiment_cache.json"
    monkeypatch.setattr(ds, "DEEP_CACHE_FILE", cache_file)

    called = {"net": 0}

    def fail_if_called(*args, **kwargs):
        called["net"] += 1
        raise AssertionError("缓存命中时不应发起网络请求")

    monkeypatch.setattr(ds, "_batch_download_1y", fail_if_called)

    sample_payload = {
        "pendulum_version": 2,
        "human_pendulum": {"pendulum_score": 0},
        "updated_at": "2026-11-27 10:00:00",
        "positioning": {"status_tag": "筹码深度出清"},
        "options_micro": {"status_tag": "期权对冲极度拥挤"},
        "internal_breadth": {"status_tag": "投降后现反攻信号"},
        "narrative_reflex": {"status_tag": "初现承接抗跌"},
    }
    cache_file.write_text(json.dumps({"ts": time.time(), "payload": sample_payload}), encoding="utf-8")

    # 1) 有效期内命中缓存，零网络调用
    got = ds.get_deep_sentiment({"vix": 25.0}, force_refresh=False, non_blocking=True)
    assert got["cached"] is True
    assert got["updating"] is False
    assert got["positioning"]["status_tag"] == "筹码深度出清"
    assert called["net"] == 0

    # 2) 过期缓存 + non_blocking=True 立即返回旧缓存并标记 updating=True（mock 后台线程防真实网络访问）
    bg_triggered = {"count": 0}
    monkeypatch.setattr(ds, "_start_background_refresh", lambda m: bg_triggered.__setitem__("count", bg_triggered["count"] + 1))
    cache_file.write_text(json.dumps({"ts": time.time() - 3600, "payload": sample_payload}), encoding="utf-8")
    stale = ds.get_deep_sentiment({"vix": 25.0}, force_refresh=False, non_blocking=True)
    assert stale["cached"] is True
    assert stale["updating"] is True
    assert bg_triggered["count"] == 1


def test_soxl_resonance_divergence_vs_full_resonance():
    n = 320
    # 场景 1：SOXX 深跌 -35%，但 SPY -7% 且 AAPL/MSFT/BRK-B/COST 仍在高位 -> 阶段 1 分化背离期
    frames_div = {
        "SPY": _make_ohlcv(np.linspace(550.0, 511.5, n).tolist()),
        "SOXX": _make_ohlcv(np.linspace(250.0, 162.5, n).tolist()),
        "SOXL": _make_ohlcv([80.0] * 68 + np.linspace(80.0, 20.0, 252).tolist()),
        "AAPL": _make_ohlcv(np.linspace(220.0, 250.0, n).tolist()),
        "MSFT": _make_ohlcv(np.linspace(400.0, 440.0, n).tolist()),
        "BRK-B": _make_ohlcv(np.linspace(420.0, 460.0, n).tolist()),
        "GOOGL": _make_ohlcv(np.linspace(190.0, 150.0, n).tolist()),
        "AMZN": _make_ohlcv(np.linspace(200.0, 210.0, n).tolist()),
        "COST": _make_ohlcv(np.linspace(850.0, 920.0, n).tolist()),
    }
    res_div = ds.compute_soxl_resonance_layer(
        frames_div, {"spy_dd_pct": -0.07, "soxx_dd_pct": -0.35}, fetch_options=False
    )
    assert res_div["fortress"]["stage"] == 1
    assert "分化背离" in res_div["fortress"]["stage_tag"]
    assert res_div["fortress"]["aapl_dd_pct"] == pytest.approx(0.0, abs=0.5)
    assert res_div["soxl_telemetry"]["dd_52w_pct"] == pytest.approx(-75.0, abs=0.5)
    assert res_div["soxl_telemetry"]["annual_vol_drag_pct"] > -100.0  # 几何复利损耗绝不低于 -100%
    assert len(res_div["resonance_curve_60d"]) == 60

    # 场景 2：SPY -16% 且 AAPL + 全部压舱石同步大跌破位 -> 阶段 3 全面共振出清期
    frames_full = {
        "SPY": _make_ohlcv(np.linspace(550.0, 462.0, n).tolist()),
        "SOXX": _make_ohlcv(np.linspace(250.0, 155.0, n).tolist()),
        "SOXL": _make_ohlcv(np.linspace(80.0, 14.0, n).tolist()),
    }
    for sym, _ in ds.FORTRESS_LEADERS:
        frames_full[sym] = _make_ohlcv(np.linspace(200.0, 150.0, n).tolist())
    res_full = ds.compute_soxl_resonance_layer(
        frames_full, {"spy_dd_pct": -0.16, "soxx_dd_pct": -0.38}, fetch_options=False
    )
    assert res_full["fortress"]["stage"] == 3
    assert res_full["fortress"]["stage_tag"] == "全面共振出清期"
    assert res_full["fortress"]["broken_count"] == 6
    for forbidden in ("买入", "加仓", "抄底", "股数", "仓位"):
        assert forbidden not in res_full["fortress"]["summary"]


def test_empty_frames_never_report_oversold_or_overwrite_valid_cache(tmp_path, monkeypatch):
    # P1 #1：空行情绝不可报「内部深度超卖」或「大盘与权重整体平稳」，且绝不覆写已有有效缓存
    br = ds.compute_internal_breadth_layer({}, {})
    assert br["insufficient_data"] is True
    assert br["status_tag"] == "广度数据不足"
    assert br["pct_above_ma50"] is None
    assert br["pct_above_ma200"] is None

    res = ds.compute_soxl_resonance_layer({}, {}, fetch_options=False)
    assert res["fortress"]["insufficient_data"] is True
    assert res["fortress"]["stage"] is None
    assert res["fortress"]["stage_tag"] == "共振数据不足"

    cache_file = tmp_path / ".deep_sentiment_cache.json"
    monkeypatch.setattr(ds, "DEEP_CACHE_FILE", cache_file)
    old_payload = {
        "updated_at": "2026-11-27 09:30:00",
        "positioning": {"status_tag": "筹码深度出清"},
        "internal_breadth": {"status_tag": "投降后现反攻信号", "insufficient_data": False},
        "soxl_resonance": {"fortress": {"stage": 1, "stage_tag": "分化背离期", "insufficient_data": False}},
    }
    cache_file.write_text(json.dumps({"ts": time.time() - 3600, "payload": old_payload}), encoding="utf-8")

    monkeypatch.setattr(ds, "_batch_download_1y", lambda syms: {})
    monkeypatch.setattr(ds, "_fetch_cnn_subindicators", lambda: {})
    monkeypatch.setattr(ds, "_fetch_cftc_cot", lambda: {})
    monkeypatch.setattr(ds, "_fetch_market_headlines", lambda: [])

    got = ds._compute_and_save_deep({})
    assert got["stale"] is True
    assert got["updated_at"] == "2026-11-27 09:30:00"
    assert got["internal_breadth"]["status_tag"] == "投降后现反攻信号"
    # 磁盘缓存保持原有效读数未被空数据覆盖
    persisted = json.loads(cache_file.read_text(encoding="utf-8"))
    assert persisted["payload"]["updated_at"] == "2026-11-27 09:30:00"


def test_gex_zero_valid_iv_reports_insufficient_data(monkeypatch):
    # 合约有 OI 但全部缺有效 IV 时，绝不可返回 GEX=0 / 中性 Gamma
    calls_df = pd.DataFrame([{"strike": 710.0, "openInterest": 15_000, "impliedVolatility": 0.0}])
    puts_df = pd.DataFrame([{"strike": 690.0, "openInterest": 25_000, "impliedVolatility": np.nan}])

    class FakeTickerNoIV:
        options = ["2026-12-04"]

        def option_chain(self, exp):
            return SimpleNamespace(calls=calls_df, puts=puts_df)

    monkeypatch.setattr(ds.yf, "Ticker", lambda sym: FakeTickerNoIV())
    gex = ds._compute_spy_gex_and_walls(700.0)
    assert gex["net_gex_million"] is None
    assert gex["gamma_contracts_used"] == 0
    assert "不足" in gex["gamma_regime"]


def test_breadth_count_vs_volume_conflict_marked_divergent():
    # 50 只股票：44 只小额微跌（88% 下跌家数），6 只巨额放量大涨（>99% 上涨成交额）-> 应判为量价分歧，而非同时入选投降日与反攻日
    core_frames = {}
    for i, sym in enumerate(ds.CORE_50_UNIVERSE):
        prices = [100.0] * 210
        vols = [100_000.0] * 210
        if i < 44:
            prices[-1] = 99.0
            vols[-1] = 10_000.0  # 小额下跌
        else:
            prices[-1] = 105.0
            vols[-1] = 50_000_000.0  # 巨额放量上涨
        core_frames[sym] = _make_ohlcv(prices, volumes=vols)

    res = ds.compute_internal_breadth_layer(core_frames, {})
    assert len(res["capitulation_days_10d"]) == 0
    assert len(res["thrust_days_10d"]) == 0
    assert len(res["divergent_days_10d"]) == 1
    assert res["divergent_days_10d"][0]["divergent"] is True


def test_short_series_never_judged_below_ma200_and_60d_curve_requires_252_bars():
    # 30 天短序列不可判定「跌破 200 日线」，且不足 252 日序列不得以截断窗口伪造 0% 52w 回撤曲线
    short_frames = {
        "SPY": _make_ohlcv(np.linspace(550.0, 520.0, 30).tolist()),
        "SOXX": _make_ohlcv(np.linspace(250.0, 210.0, 30).tolist()),
        "AAPL": _make_ohlcv(np.linspace(250.0, 240.0, 30).tolist()),
    }
    res = ds.compute_soxl_resonance_layer(short_frames, {}, fetch_options=False)
    aapl = next(x for x in res["fortress"]["leaders"] if x["symbol"] == "AAPL")
    assert aapl["vs_ma200_pct"] is None
    assert aapl["below_ma200"] is None
    assert res["resonance_curve_60d"] == []

    # 320 天长序列（> 252+60），早期高点 150、近 60 天维持 100 -> 早期曲线点应真实反映 -33.3%，而非 0%
    long_prices = [150.0] * 60 + [100.0] * 260
    long_frames = {
        "SPY": _make_ohlcv(long_prices),
        "SOXX": _make_ohlcv(long_prices),
        "AAPL": _make_ohlcv(long_prices),
        "SOXL": _make_ohlcv(long_prices),
    }
    res_long = ds.compute_soxl_resonance_layer(long_frames, {}, fetch_options=False)
    assert len(res_long["resonance_curve_60d"]) == 60
    assert res_long["resonance_curve_60d"][0]["spy_dd"] == pytest.approx(-33.3, abs=0.2)


def test_analog_history_alignment_and_full_60d_mae_window():
    # P1 #2 & #3 回归校验：2020-06-09 的 SPY/SOXX/SOXL 60 日截止日完全对齐同一交易日，且不存在未满 60 日却填入 soxl_dd60 的行
    import pandas as pd
    df = pd.read_csv(ds.DATA_DIR / "analog_extra_history.csv")
    row = df[df["date"] == "2020-06-09"].iloc[0]
    assert round(float(row["spy_fwd60"]) * 100.0, 2) == pytest.approx(12.0, abs=0.15)
    assert round(float(row["soxx_fwd60"]) * 100.0, 2) == pytest.approx(18.85, abs=0.25)
    assert round(float(row["soxl_fwd60"]) * 100.0, 2) == pytest.approx(59.25, abs=0.5)
    partial = df[df["soxl_fwd60"].isna() & df["soxl_dd60"].notna()]
    assert len(partial) == 0


def test_batch_download_prefers_gangtise_when_yahoo_fails(monkeypatch):
    gt_spy = _make_ohlcv(np.linspace(500.0, 520.0, 260).tolist())[["Open", "High", "Low", "Close"]]
    monkeypatch.setattr(ds, "preferred_daily", lambda syms, period, adjusted=True: {"SPY": gt_spy} if "SPY" in syms else {})

    def boom(*args, **kwargs):
        raise RuntimeError("Yahoo down")

    monkeypatch.setattr(ds.yf, "download", boom)
    got = ds._batch_download_1y(["SPY", "AAPL"])
    assert "SPY" in got
    assert len(got["SPY"]) == 260


def test_human_pendulum_bipolar_and_persona_states():
    # 1) 极端亢奋顶部场景：低 VIX、高贪婪、低 PCR、高杠杆、88% 站上均线 -> 正向高分 + 亢奋期 + FOMO 派发
    euph = ds.compute_human_pendulum_layer(
        positioning={"cta_score_pct": 100.0, "vol_ctrl_leverage": 1.4, "cot_sp500": {"lev_fund_net_pct_oi": 10.0}, "semi_lev_etf": {"bear_share_pct": 10.0}},
        options_micro={"equity_pcr_5d": 0.49, "curve": {"vix9d_vix_ratio": 0.86}, "gex": {"net_gex_million": 1200.0}},
        internal_breadth={"insufficient_data": False, "pct_above_ma50": 86.0, "capitulation_days_10d": [], "thrust_days_10d": []},
        narrative_reflex={"fear_density_pct": 5.0, "concentration_pct": 15.0, "gap_reversals_5d": 0, "vol_crush_days_5d": 0},
        soxl_resonance={"fortress": {"insufficient_data": False, "stage": 0, "broken_count": 0, "spy_dd_pct": -0.5, "soxx_dd_pct": -1.0, "aapl_dd_pct": -0.3, "aapl_vs_ma200_pct": 16.0, "divergence_gap_pct": -0.5}, "soxl_telemetry": {"dd_52w_pct": -3.0, "soxx_rv20_pct": 22.0}, "options_cross_temp": {"items": []}},
        raw_metrics={"vix": 12.2, "fear_greed": 86.0, "hy_spread": 2.75},
    )
    assert euph["pendulum_score"] >= 60.0
    assert euph["persona"]["cycle_key"] in ("euphoria", "mania")
    assert "派发" in euph["wall_street"]["mechanism_tag"]

    # 2) 结构撕裂拉锯场景：芯片暴跌高波，但标普/苹果尚稳 -> 芯片端绝望 vs 大盘苹果端偏稳 + 高内耗
    bif = ds.compute_human_pendulum_layer(
        positioning={"cta_score_pct": -100.0, "vol_ctrl_leverage": 0.35, "cot_sp500": {"lev_fund_net_pct_oi": -11.0}, "semi_lev_etf": {"bear_share_pct": 35.0}},
        options_micro={"equity_pcr_5d": 0.91, "curve": {"vix9d_vix_ratio": 1.12}, "gex": {"net_gex_million": -2500.0}},
        internal_breadth={"insufficient_data": False, "pct_above_ma50": 42.0, "capitulation_days_10d": [{"date": "2026-11-20"}], "thrust_days_10d": [{"date": "2026-11-23"}]},
        narrative_reflex={"fear_density_pct": 18.0, "concentration_pct": 28.0, "gap_reversals_5d": 5, "vol_crush_days_5d": 0},
        soxl_resonance={"fortress": {"insufficient_data": False, "stage": 1, "broken_count": 2, "spy_dd_pct": -8.0, "soxx_dd_pct": -41.0, "aapl_dd_pct": -0.2, "aapl_vs_ma200_pct": 17.0, "divergence_gap_pct": -33.0}, "soxl_telemetry": {"dd_52w_pct": -89.0, "soxx_rv20_pct": 95.0, "monthly_total_drag_pct": -22.0}, "options_cross_temp": {"items": []}},
        raw_metrics={"vix": 27.0, "fear_greed": 15.0, "hy_spread": 3.7},
    )
    assert bif["chip_pendulum"] < -60.0
    assert bif["broad_pendulum"] > bif["chip_pendulum"] + 45.0
    assert bif["persona"]["cycle_key"] == "whipsaw"
    whipsaw_p = next(x["score"] for x in bif["persona"]["pressures"] if x["key"] == "whipsaw")
    fomo_p = next(x["score"] for x in bif["persona"]["pressures"] if x["key"] == "fomo")
    assert whipsaw_p >= 75
    assert fomo_p >= 35  # 90% 反攻日 + 高频反包 + 苹果高位应真实反映「怕踏空底部/权重」的焦虑，不可归零
    assert "实现波动率偏高" in bif["wall_street"]["mechanism_tag"]
    assert "负 Gamma" in bif["wall_street"]["mechanism_tag"]
    assert "隐波溢价" not in bif["wall_street"]["mechanism_tag"]
    # 纯监测红线：绝不输出买卖/仓位建议
    all_text = bif["summary"] + bif["persona"]["monologue"] + "".join(bif["persona"]["traps"]) + "".join(bif["wall_street"]["observations"])
    for forbidden in ("买入", "加仓", "建仓", "股数", "仓位比例"):
        assert forbidden not in all_text

    # 3) 空数据保护
    empty_hp = ds.compute_human_pendulum_layer(
        positioning={}, options_micro={}, internal_breadth={"insufficient_data": True},
        narrative_reflex={}, soxl_resonance={"fortress": {"insufficient_data": True}}, raw_metrics={},
    )
    assert empty_hp["insufficient_data"] is True
    assert empty_hp["pendulum_score"] is None



