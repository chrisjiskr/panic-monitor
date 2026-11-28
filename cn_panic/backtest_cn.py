"""A 股双引擎的收盘历史研究。急跌引擎仅有四个历史因子，缺 IM 基差、PCR 和新低占比。
日线回放共用盘中评分和确认规则；可观察时点、日内变化和交付告警不在回测范围内。
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yaml

CN_DIR = Path(__file__).resolve().parent
PROJ_ROOT = CN_DIR.parent
sys.path.insert(0, str(PROJ_ROOT))

from cn_panic.confirmation import check_confirmation, finite_value, session_dates  # noqa: E402
from cn_panic.score import compute_cn_despair_score, compute_cn_panic_score  # noqa: E402

log = logging.getLogger(__name__)


def fetch_cn_full_history(start: str = "2018-01-01") -> pd.DataFrame:
    """拉取收盘价、日高、成交量、QVIX 与 ERP，并为 252 个交易日量能窗口预留历史。"""
    start_yr = (pd.Timestamp(start) - pd.Timedelta(days=410)).year
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    end_yr = now.year
    series_close: dict[str, pd.Series] = {}
    series_high: dict[str, pd.Series] = {}
    hs300_vol: dict[pd.Timestamp, float] = {}

    tx_map = {"hs300": "sh000300", "zz1000": "sh000852"}
    for k, code in tx_map.items():
        chunks: dict[pd.Timestamp, float] = {}
        highs: dict[pd.Timestamp, float] = {}
        for yr in range(start_yr, end_yr + 1, 2):
            s_dt = f"{yr}-01-01"
            e_dt = f"{min(yr + 1, end_yr)}-12-31"
            try:
                url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,{s_dt},{e_dt},550,"
                r = requests.get(url, timeout=12)
                r.raise_for_status()
                node = (r.json().get("data") or {}).get(code) or {}
                bars = node.get("day") or node.get("qfqday") or []
                for b in bars:
                    if len(b) >= 3:
                        ts = pd.Timestamp(b[0])
                        chunks[ts] = float(b[2])
                        if len(b) >= 4:
                            highs[ts] = float(b[3])
                        if k == "hs300" and len(b) >= 6:
                            hs300_vol[ts] = float(b[5])
            except Exception as e:
                log.warning("腾讯日K %s (%s~%s) 失败: %s", code, s_dt, e_dt, e)
        if chunks:
            series_close[k] = pd.Series(chunks).sort_index()
            series_high[k] = pd.Series(highs, dtype=float)

    if "hs300" not in series_close:
        raise RuntimeError("无法拉取沪深 300 历史日线数据")

    index_close = series_close["hs300"]
    last_day = min(index_close.index.max(), pd.Timestamp(now.date()))
    if last_day.date() == now.date() and now.hour < 15:
        last_day -= pd.Timedelta(days=1)
    first_day = index_close.index.min()
    full = pd.DataFrame(index=_session_index(first_day, last_day))
    # (当日 - 52 周, 当日] 内，每个交易日必须有最高价。扩展日历使开头的缺失观测也能被发现。
    week_window = pd.Timedelta(weeks=52)
    extended = _session_index(first_day - week_window, last_day)
    required_highs = pd.Series(1, index=extended).rolling(week_window).sum().reindex(full.index)
    for k in tx_map:
        full[k] = series_close.get(k, pd.Series(dtype=float)).reindex(full.index)
        full[f"{k}_high"] = series_high.get(k, pd.Series(dtype=float)).reindex(full.index)
        high = full[f"{k}_high"].where(full[f"{k}_high"] >= full[k])
        window = high.rolling(week_window)
        peak = window.max().where(window.count() == required_highs)
        full[f"{k}_dd"] = (full[k] / peak - 1.0).round(4)
    full["hs300_vol"] = pd.Series(hs300_vol, dtype=float).reindex(full.index)
    full["rv20"] = (full["hs300"].pct_change(fill_method=None).rolling(20).std() * np.sqrt(252) * 100.0).round(2)
    # 252 个连续有效交易日产生 248 个完整的 5 日均量。
    roll5 = full["hs300_vol"].where(full["hs300_vol"] > 0).rolling(5).mean()
    full["vol_drought_pctile"] = roll5.rolling(248).apply(
        lambda values: (values <= values[-1]).mean() * 100.0, raw=True
    ).round(1)

    out = full[full.index >= pd.Timestamp(start)].copy()

    # 并入 1.optbbs.com 50ETF / 300ETF 历史 QVIX
    try:
        rk = requests.get("http://1.optbbs.com/d/csv/d/k.csv", timeout=10)
        rk.raise_for_status()
        rk.encoding = "gbk"
        q_rows = []
        for ln in rk.text.strip().splitlines()[1:]:
            ps = ln.split(",")
            if len(ps) >= 5 and ps[0].strip():
                try:
                    dt = pd.Timestamp(ps[0].strip())
                    q50 = float(ps[4]) if ps[4] and not ps[4].startswith("#") else np.nan
                    q300 = float(ps[12]) if len(ps) > 12 and ps[12] and not ps[12].startswith("#") else np.nan
                    q_rows.append((dt, q50, q300))
                except Exception:
                    continue
        if q_rows:
            qdf = pd.DataFrame(q_rows, columns=["date", "qvix50", "qvix300"]).drop_duplicates("date").set_index("date").sort_index()
            out["qvix"] = qdf[["qvix50", "qvix300"]].max(axis=1).reindex(out.index)
    except Exception as e:
        log.warning("optbbs QVIX 历史拉取失败: %s", e)

    # 并入中证官方 000300 PE 与中债 10Y 国债收益率计算真实 ERP
    pe_map: dict[pd.Timestamp, float] = {}
    for yr in range(int(start[:4]), end_yr + 1):
        try:
            u_pe = f"https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=000300&startDate={yr}0101&endDate={yr}1231"
            rows = requests.get(u_pe, headers={"User-Agent": "Mozilla/5.0"}, timeout=8).json().get("data") or []
            for r in rows:
                if r.get("peg") and float(r["peg"]) > 0:
                    pe_map[pd.Timestamp(str(r["tradeDate"]))] = float(r["peg"])
        except Exception as e:
            log.warning("CSIndex %s PE 拉取失败: %s", yr, e)

    y_map: dict[pd.Timestamp, float] = {}
    for pg in range(1, 7):
        try:
            u_y = (
                "https://datacenter-web.eastmoney.com/api/data/v1/get"
                f"?reportName=RPTA_WEB_TREASURYYIELD&columns=SOLAR_DATE,EMM00166466"
                f"&pageNumber={pg}&pageSize=500&sortColumns=SOLAR_DATE&sortTypes=-1"
            )
            items = ((requests.get(u_y, timeout=8).json().get("result") or {}).get("data")) or []
            for it in items:
                if it.get("EMM00166466") is not None:
                    y_map[pd.Timestamp(str(it["SOLAR_DATE"])[:10])] = float(it["EMM00166466"])
        except Exception:
            break

    if pe_map and y_map:
        out["hs300_pe"] = pd.Series(pe_map).sort_index().reindex(out.index)
        out["cn10y"] = pd.Series(y_map).sort_index().reindex(out.index)
        out["erp"] = (100.0 / out["hs300_pe"] - out["cn10y"]).round(2)
    else:
        out["erp"] = np.nan

    return out


def _session_index(first: pd.Timestamp, last: pd.Timestamp) -> pd.DatetimeIndex:
    days = session_dates(first.date(), last.date())
    if days is None:
        raise ValueError(f"交易日历未覆盖 {first.date()} 至 {last.date()}，无法计算交易日窗口")
    return pd.DatetimeIndex(days)


def build_backtest_panel(source: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """重算派生列。旧存档只保留了收盘峰值回撤，无法还原日高或上游观测日期。"""
    if source.empty or not source.index.is_unique:
        raise ValueError("历史面板须有数据，且每个交易日只有一行")
    source = source.sort_index()
    trading_days = _session_index(source.index[0], source.index[-1])
    outside = source.index.difference(trading_days)
    if not outside.empty:
        raise ValueError(f"历史含非交易日数据，例如 {outside[0].date()}，请先核对行情日期")
    df = source.reindex(trading_days).copy()
    df.index.name = "date"
    if "input_basis" not in df:
        df["input_basis"] = (
            "daily_high_same_date_sources" if {"hs300_high", "zz1000_high"} <= set(df)
            else "archived_close_peak_source_dates_unverified"
        )
    df.loc[df["hs300"].isna(), "input_basis"] = "missing_hs300_session"

    df["stampede_model"] = "four_factor_eod_proxy"
    df["despair_model"] = "four_factor_eod"
    df["vol_proxy"] = df.get("qvix", pd.Series(index=df.index, dtype=float)).fillna(df["rv20"])
    histories = {"stampede": {}, "despair": {}}
    records = []
    for row in df.itertuples():
        metrics = {
            "hs300": {"drawdown_pct": finite_value(row.hs300_dd)},
            "zz1000": {"drawdown_pct": finite_value(row.zz1000_dd)},
            "qvix": finite_value(getattr(row, "qvix", None)),
            "rv20": finite_value(row.rv20),
            "erp": finite_value(row.erp),
            "vol_drought_pctile": finite_value(row.vol_drought_pctile),
        }
        a = compute_cn_panic_score(metrics, cfg["weights"])
        b = compute_cn_despair_score(metrics, cfg["despair_weights"])
        rec = {
            "s_vol": a["breakdown"]["qvix"]["score"],
            "s_hs300": a["breakdown"]["hs300_dd"]["score"],
            "s_zz1000": a["breakdown"]["zz1000_dd"]["score"],
            "s_erp": a["breakdown"]["erp"]["score"],
            "s_vd": b["breakdown"]["vol_drought"]["score"],
            "s_low_vol": b["breakdown"]["low_vol"]["score"],
            "s_deep_dd": b["breakdown"]["deep_dd"]["score"],
        }
        day = row.Index.date().isoformat()
        for engine, score, filters in (
            ("stampede", a, cfg["confirm_filters"]), ("despair", b, cfg["despair_filters"])
        ):
            result = check_confirmation(engine, metrics, score, histories[engine], filters, day)
            valid = score["critical_ok"]
            total = score["total"] if valid else None
            rec[f"{engine}_score"] = total
            rec[f"{engine}_valid"] = valid
            rec[f"{engine}_all_pass"] = result["all_pass"]
            rec[f"{engine}_duration"] = result["duration"]["value"]
            rec[f"{engine}_single_day"] = all(
                gate["ok"] for name, gate in result.items()
                if isinstance(gate, dict) and name != "duration"
            )
            histories[engine][day] = total
        records.append(rec)

    derived = pd.DataFrame(records, index=df.index)
    df[derived.columns] = derived

    # 保留原脚本的宽松磨底门槛作为对照；它有独立的历史权重，不参与当前确认。
    old_factors = df[["s_vd", "s_deep_dd", "s_erp", "s_low_vol"]].copy()
    old_factors["s_deep_dd"] = old_factors["s_deep_dd"].fillna(0)
    old_factors["s_low_vol"] = old_factors["s_low_vol"].where(df["rv20"].notna())
    old_weights = pd.Series({"s_vd": 35, "s_deep_dd": 30, "s_erp": 20, "s_low_vol": 15})
    available = old_factors.notna().mul(old_weights).sum(axis=1)
    old_raw = old_factors.mul(old_weights).sum(axis=1).div(available.where(available > 0)).round(1)
    old_bear = (df["hs300_dd"].abs() >= .10) | (df["zz1000_dd"].abs() >= .18)
    df["despair_legacy_single_day"] = old_bear & old_raw.ge(62)

    for price, prefix, horizons in (
        ("hs300", "", (20, 60, 252)), ("zz1000", "zz_", (60, 252)),
    ):
        for n in horizons:
            df[f"{prefix}fwd_{n}d"] = df[price].shift(-n) / df[price] - 1.0
    min_next_20 = df["hs300"].rolling(20).min().shift(-20)
    df["fwd_20d_dd"] = (min_next_20 / df["hs300"] - 1.0).clip(upper=0)
    return df


def _event_dates(signal: pd.Series, cooldown_days: int = 40) -> list[pd.Timestamp]:
    events = []
    for day in signal.index[signal.fillna(False)]:
        if not events or (day - events[-1]).days > cooldown_days:
            events.append(day)
    return events


def _return_stats(values: pd.Series, win_rate: bool = False) -> str:
    available = values.dropna()
    if available.empty:
        return "— (n=0)"
    result = f"{available.mean() * 100:+.1f}% (n={len(available)}"
    if win_rate:
        wins = int((available > 0).sum())
        result += f", 上涨 {wins}/{len(available)}={wins / len(available):.1%}"
    return result + ")"


def _print_outcomes(group: pd.DataFrame) -> None:
    for column, label in (
        ("fwd_20d", "沪深300 +20交易日"),
        ("fwd_60d", "沪深300 +60交易日"),
        ("fwd_252d", "沪深300 +252交易日"),
        ("zz_fwd_252d", "中证1000 +252交易日"),
        ("fwd_20d_dd", "沪深300 20交易日内最大续跌"),
    ):
        print(f"    {label} {_return_stats(group[column], win_rate=column.endswith('252d'))}")


def print_report(df: pd.DataFrame) -> None:
    print("收盘日线回放。急跌为四因子代理，缺 IM 基差、PCR、60日新低占比；地量使用四因子。")
    print("信号按收盘日观测；未模拟日内达标、数据发布时间和交易执行。")
    print(f"研究区间 {df.index.min().date()} 至 {df.index.max().date()}，应有交易日 {len(df)}，有沪深300收盘 {df['hs300'].notna().sum()}。")
    if df["input_basis"].eq("archived_close_peak_source_dates_unverified").any():
        print("旧表回放沿用已存收盘峰值回撤、量能及估值；无法从旧表复核原始日高和上游观测日期。")
    print("\n核心因子相关系数")
    print(df[["s_zz1000", "s_hs300", "s_vol", "s_erp", "s_vd", "s_low_vol"]].corr().round(3).to_string())

    print("\n单因子子分 ≥60 的逐日结果；相邻日期可能覆盖同一轮行情。")
    for col, name in (
        ("s_zz1000", "中证1000回撤"), ("s_vol", "期权QVIX/RV20"),
        ("s_erp", "沪深300 ERP"), ("s_vd", "5日地量分位"), ("s_hs300", "沪深300回撤"),
    ):
        sub = df.loc[df[col] >= 60]
        print(f"  {name} 达标 {len(sub)} 日")
        _print_outcomes(sub)

    print("\n确认事件按首次达标日记录。其后 40 个自然日内的信号归入同一事件，远期持有窗口仍可能重叠。")
    for column, label in (
        ("stampede_single_day", "急跌四因子代理 · 当日门槛对照"),
        ("stampede_all_pass", "急跌四因子代理 · 当前确认规则"),
        ("despair_legacy_single_day", "地量旧门槛对照 · 单日总分≥62，无 ERP/地量阈值"),
        ("despair_single_day", "地量四因子 · 当日门槛对照"),
        ("despair_all_pass", "地量四因子 · 当前确认规则"),
    ):
        signal = df[column]
        events = _event_dates(signal)
        print(f"  {label} 达标 {int(signal.sum())} 日，去重事件 {len(events)} 次")
        print("    事件日期 " + (", ".join(d.date().isoformat() for d in events) or "无"))
        _print_outcomes(df.loc[events])


def run_backtest(start: str = "2018-01-01", *, replay_path: Path | None = None, output_path: Path | None = None) -> int:
    if replay_path is None:
        source = fetch_cn_full_history(start)
    else:
        source = pd.read_csv(replay_path, index_col=0, parse_dates=True, float_precision="round_trip")
    cfg = yaml.safe_load((CN_DIR / "config.yaml").read_text(encoding="utf-8"))
    df = build_backtest_panel(source, cfg)
    print_report(df)
    target = output_path or CN_DIR / "data" / "cn_backtest_history.csv"
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".csv", delete=False, mode="w", encoding="utf-8", newline="") as temp:
        temp_path = Path(temp.name)
    try:
        df.to_csv(temp_path)
        if target.exists():
            temp_path.chmod(target.stat().st_mode & 0o777)
        temp_path.replace(target)
    finally:
        temp_path.unlink(missing_ok=True)
    print(f"\n已写出日线回测明细 {target}（{len(df)} 行）")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="从已有 CSV 离线重算")
    parser.add_argument("--output", type=Path, help="输出 CSV 路径")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    sys.exit(run_backtest(replay_path=args.replay, output_path=args.output))
