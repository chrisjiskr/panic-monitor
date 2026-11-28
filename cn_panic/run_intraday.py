"""A 股盘中双引擎监控主脚本：
  - 引擎 A [急跌踩踏]：七维（中证1000回撤 + 50/300ETF QVIX + IM年化贴水率 + 上交所PCR + 沪深300回撤 + 60日新低占比 + ERP）
  - 引擎 B [地量绝望]：四维（5日均量1年分位 + 深度回撤 + ERP + 低波动压缩）+ 地量分级门禁 + 磨底确认度
  - 法定节假日自动静默跳过，CSV 列结构无损演进，Excel 自动截断最新 2,000 行。
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

CN_DIR = Path(__file__).resolve().parent
PROJ_ROOT = CN_DIR.parent
sys.path.insert(0, str(PROJ_ROOT))

from cn_panic.confirmation import check_confirmation, finite_value, is_session  # noqa: E402
from cn_panic.data import fetch_intraday_all  # noqa: E402
from cn_panic.round_feed import record_sample
from cn_panic.score import (  # noqa: E402
    compute_cn_despair_confidence,
    compute_cn_despair_score,
    compute_cn_panic_confidence,
    compute_cn_panic_score,
    compute_regime_distribution,
    despair_effective_level,
    effective_level_with_hysteresis,
    format_qvix_momentum_hint,
    score_hs300_dd,
    score_zz1000_dd,
    trigger_level,
)
from src.excel_export import export_monitor_excel  # noqa: E402

CN_TZ = ZoneInfo("Asia/Shanghai")


def load_config() -> dict:
    return yaml.safe_load((CN_DIR / "config.yaml").read_text(encoding="utf-8"))


def _history_scores(frame: pd.DataFrame, engine: str) -> dict:
    """旧表缺少有效标记时，用已落盘的核心因子验证该日总分；重复日期只取最后一行。"""
    col = "total" if engine == "stampede" else "despair_total"
    if "date" not in frame or col not in frame:
        return {}
    history = {}
    for row in frame.drop_duplicates("date", keep="last").to_dict("records"):
        flag = row.get(f"{engine}_valid")
        if pd.notna(flag):
            valid = str(flag).strip().lower() in {"true", "1", "1.0"}
        elif engine == "stampede":
            valid = (finite_value(row.get("zz1000_dd")) is not None and
                     any(finite_value(row.get(k)) is not None for k in ("qvix", "rv20")))
        else:
            valid = (finite_value(row.get("vol_drought_pctile")) is not None and
                     any(finite_value(row.get(k)) is not None for k in ("zz1000_dd", "hs300_dd")))
        history[str(row["date"])] = finite_value(row[col]) if valid else None
    return history


def _load_history(path: Path) -> pd.DataFrame:
    return pd.read_csv(path) if path.exists() else pd.DataFrame()


def check_cn_filters(metrics: dict, score: dict, history_csv: Path, filters: dict, market_date: str) -> dict:
    history = _history_scores(_load_history(history_csv), "stampede")
    return check_confirmation("stampede", metrics, score, history, filters, market_date)


def check_cn_despair_filters(metrics: dict, despair: dict, history_csv: Path, filters: dict, market_date: str) -> dict:
    history = _history_scores(_load_history(history_csv), "despair")
    return check_confirmation("despair", metrics, despair, history, filters, market_date)


def close_confirm_window(sample: datetime, market_date: str, close_hhmm: int) -> bool:
    sampled_cn = sample.astimezone(CN_TZ)
    return (market_date == sampled_cn.date().isoformat()
            and is_session(sampled_cn.date()) is True
            and close_hhmm <= sampled_cn.hour * 100 + sampled_cn.minute <= 1505)


def _source_timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.astimezone(CN_TZ) if stamp.tzinfo is not None else None


def _close_confirm_sources(metrics: dict, stampede: dict, despair: dict, sample: datetime,
                           market_date: str, close_hhmm: int) -> tuple[bool, bool]:
    if not close_confirm_window(sample, market_date, close_hhmm):
        return False, False

    hs = metrics.get("hs300") or {}
    zz = metrics.get("zz1000") or {}
    def timely(spot: dict) -> bool:
        stamp = _source_timestamp(spot.get("observed_at"))
        return stamp is not None and stamp <= sample and close_confirm_window(stamp, market_date, close_hhmm)

    hs_fresh, zz_fresh = timely(hs), timely(zz)
    a_hs = stampede["breakdown"]["hs300_dd"]
    a_erp = stampede["breakdown"]["erp"]
    erp_needs_spot = bool(metrics.get("erp_uses_hs300_spot"))
    needs_hs = ((a_hs["weight"] > 0 and a_hs["score"] is not None)
                or (erp_needs_spot and a_erp["weight"] > 0 and a_erp["score"] is not None))
    a_ok = stampede["critical_ok"] and zz_fresh and (not needs_hs or hs_fresh)

    # B 的回撤子分取两者较高值，且深跌硬门槛至少要有一条同期报价独立证实。
    hs_dd = finite_value(hs.get("drawdown_pct"))
    zz_dd = finite_value(zz.get("drawdown_pct"))
    legs = [(score_hs300_dd(hs_dd), hs_fresh), (score_zz1000_dd(zz_dd), zz_fresh)]
    available = [(points, fresh) for points, fresh in legs if points is not None]
    best = max((points for points, _ in available), default=None)
    max_is_fresh = any(points == best and fresh for points, fresh in available)
    bear_is_fresh = ((hs_fresh and hs_dd is not None and abs(hs_dd) >= 0.12)
                     or (zz_fresh and zz_dd is not None and abs(zz_dd) >= 0.20))
    b_ok = despair["critical_ok"] and max_is_fresh and bear_is_fresh and (not erp_needs_spot or hs_fresh)
    return a_ok, b_ok


def _display(value, suffix="") -> str:
    return f"{value:.1f}{suffix}" if value is not None else "待数据"


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    now_cn = datetime.now(CN_TZ)
    today_str = now_cn.strftime("%Y-%m-%d")

    trading = is_session(now_cn.date())
    if trading is False:
        print(f"{today_str} 交易所休市，跳过盘中记录。")
        print("RESULT_HOLIDAY_SKIP=true")
        return 0
    if trading is None:
        print(f"{today_str} 交易日历待更新，跳过盘中记录及通知。")
        print("RESULT_HOLIDAY_SKIP=false")
        print("RESULT_DATA_SKIP=true")
        return 0

    print("拉取 A 股盘中数据 ...")
    metrics = fetch_intraday_all()
    acquired_cn = datetime.now(CN_TZ)
    sample = _source_timestamp(metrics.get("asof"))
    now_cn = sample if sample is not None and sample <= acquired_cn else acquired_cn
    market_date = str(metrics["market_date"])
    if market_date != today_str or now_cn.date().isoformat() != today_str:
        reason = f"行情日期 {market_date} 与交易日不符"
        print(f"{today_str} {reason}，跳过盘中记录及通知。")
        print("RESULT_HOLIDAY_SKIP=false")
        print("RESULT_DATA_SKIP=true")
        return 0

    data_dir = PROJ_ROOT / cfg["output"]["data_dir"]
    data_dir.mkdir(parents=True, exist_ok=True)
    history_csv = data_dir / cfg["output"]["history_file"]
    daily_history = _load_history(history_csv)

    im_info = metrics.get("im_basis") if isinstance(metrics.get("im_basis"), dict) else {}
    im_basis_ann = im_info.get("basis_ann_pct") if im_info else None
    im_contract = im_info.get("contract") if im_info else None

    # ---------- 引擎 A：[急跌踩踏] ----------
    score = compute_cn_panic_score(metrics, cfg["weights"])
    stampede_valid = bool(score.get("critical_ok", True))
    raw_level = trigger_level(score["total"], cfg["thresholds"]) if stampede_valid else "UNKNOWN"
    st_total = score["total"] if stampede_valid else None
    regime = compute_regime_distribution(
        st_total,
        cfg["thresholds"],
        breakdown=None if score.get("capped_missing_core") else score["breakdown"],
    )
    qvix_hint = format_qvix_momentum_hint(
        metrics.get("qvix_change_pct"),
        rv20=metrics.get("rv20"),
        vol_source=score.get("vol_source"),
        qvix_val=metrics.get("qvix"),
        im_basis_ann_pct=im_basis_ann,
    )

    last_st_path = data_dir / ".last_level_stampede"
    prev_st = last_st_path.read_text(encoding="utf-8").strip() if last_st_path.exists() else "CALM"
    stable_level = (
        effective_level_with_hysteresis(score["total"], prev_st, cfg["thresholds"])
        if stampede_valid
        else "UNKNOWN"
    )

    cf_cfg = cfg.get("confirm_filters", {})
    filt = check_confirmation("stampede", metrics, score, _history_scores(daily_history, "stampede"), cf_cfg, market_date)
    conf = compute_cn_panic_confidence(metrics, score, filt, cf_cfg)

    # ---------- 引擎 B：[地量绝望] ----------
    despair_weights = cfg.get("despair_weights", {"vol_drought": 35, "deep_dd": 30, "erp": 20, "low_vol": 15})
    despair = compute_cn_despair_score(metrics, despair_weights)
    despair_valid = bool(despair.get("critical_ok", True))
    despair_capped = bool(
        despair.get("capped_not_bear")
        or despair.get("capped_missing_core")
        or despair.get("capped_mild_vol")
    )
    despair_raw_level = trigger_level(despair["total"], cfg["thresholds"]) if despair_valid else "UNKNOWN"
    dp_total = despair["total"] if despair_valid else None
    despair_regime = compute_regime_distribution(
        dp_total,
        cfg["thresholds"],
        breakdown=None if despair_capped else despair["breakdown"],
    )
    last_dp_path = data_dir / ".last_level_despair"
    prev_dp = last_dp_path.read_text(encoding="utf-8").strip() if last_dp_path.exists() else "CALM"
    despair_stable_level = despair_effective_level(metrics, despair, prev_dp, cfg["thresholds"])

    dp_cf_cfg = cfg.get("despair_filters", {})
    dp_filt = check_confirmation("despair", metrics, despair, _history_scores(daily_history, "despair"), dp_cf_cfg, market_date)
    dp_conf = compute_cn_despair_confidence(metrics, despair, dp_filt, dp_cf_cfg)

    vd_pct = finite_value(metrics.get("vol_drought_pctile"))
    erp_v = finite_value(metrics.get("erp"))
    erp_tag = f" | ERP {erp_v:.2f}%" if erp_v is not None else " | ERP未知"
    if vd_pct is not None:
        despair_hint = f"近5日均量处1年{vd_pct:.0f}%分位{erp_tag}"
        if despair.get("capped_missing_core"):
            despair_hint += "（核心数据不足）"
        elif despair.get("capped_not_bear"):
            despair_hint += "（非深跌区封顶40）"
        elif despair.get("capped_mild_vol"):
            cap_v = 48 if float(vd_pct) > 35.0 else 60
            despair_hint += f"（未进20%地量区封顶{cap_v}）"
    else:
        despair_hint = "量能分位待日更（核心数据不足）" if despair.get("capped_missing_core") else "量能分位待日更"

    print()
    print("=" * 78)
    print(f"  A 股双引擎底部监控  -  {now_cn.strftime('%Y-%m-%d %H:%M')} (交易日 {market_date})")
    print("=" * 78)
    print(f"  [急跌踩踏] 总分 {_display(st_total, '/100')} -> {stable_level:<7} | {regime['binary_summary']} | {regime['summary']}")
    print(f"             规则进度 {_display(conf['confidence'], '%')}（{conf['gap_summary']}）| {qvix_hint}")
    print(f"  [地量绝望] 总分 {_display(dp_total, '/100')} -> {despair_stable_level:<7} | {despair_regime['binary_summary'].replace('恐慌', '绝望')} | {despair_regime['summary']}")
    print(f"             规则进度 {_display(dp_conf['confidence'], '%')}（{dp_conf['gap_summary']}）| {despair_hint}")
    if metrics.get("sse_pcr") is not None or metrics.get("new_low_pct") is not None or metrics.get("etf_share_note"):
        extras = []
        if metrics.get("sse_pcr") is not None:
            extras.append(f"SSE期权PCR={metrics['sse_pcr']:.3f}")
        if im_contract and im_basis_ann is not None:
            extras.append(f"{im_contract}贴水={im_basis_ann:+.1f}%/年")
        if metrics.get("new_low_pct") is not None:
            extras.append(f"全A60日新低={metrics['new_low_pct']*100:.2f}%")
        if metrics.get("etf_share_note"):
            extras.append(f"宽基份额:{metrics['etf_share_note']}")
        print(f"  [辅助截面] {' | '.join(extras)}")
    print()

    contribs = regime.get("contributions", {})
    def _wp(k: str): return contribs[k]["weighted_points"] if k in contribs else None

    hs300 = metrics.get("hs300") or {}
    zz1000 = metrics.get("zz1000") or {}

    # 1) 写日线历史（带盘前及降级防覆写保护，兼容新增列）
    daily_rec = {
        "date": market_date,
        "total": st_total,
        "level": raw_level,
        "binary_prob": regime["binary_summary"],
        "regime": regime["summary"],
        "panic_confidence": conf["confidence"],
        "stampede_valid": stampede_valid,
        "stampede_asof": now_cn.isoformat(),
        "despair_valid": despair_valid,
        "despair_asof": now_cn.isoformat(),
        "factors_asof": now_cn.isoformat(),
        "despair_total": dp_total,
        "despair_level": despair_raw_level,
        "despair_regime": despair_regime["summary"],
        "despair_confidence": dp_conf["confidence"],
        "vol_drought_pctile": vd_pct,
        "qvix": metrics.get("qvix"),
        "rv20": metrics.get("rv20"),
        "im_basis_ann_pct": im_basis_ann,
        "hs300_dd": hs300.get("drawdown_pct"),
        "zz1000_dd": zz1000.get("drawdown_pct"),
        "sse_pcr": metrics.get("sse_pcr"),
        "erp": metrics.get("erp"),
        "new_low_pct": metrics.get("new_low_pct"),
    }
    if not daily_history.empty:
        today_mask = daily_history["date"].astype(str) == market_date
        same_day = daily_history[today_mask]
        if not same_day.empty:
            previous = same_day.iloc[-1]
            preserved = False
            # 每台引擎独立保留当日最后一条有效结果，故障快照仍如实写入分时记录。
            for engine, valid, keys in (
                ("stampede", stampede_valid, ("total", "level", "binary_prob", "regime", "panic_confidence")),
                ("despair", despair_valid, ("despair_total", "despair_level", "despair_regime", "despair_confidence")),
            ):
                if not valid and _history_scores(same_day, engine).get(market_date) is not None:
                    preserved = True
                    for key in keys:
                        daily_rec[key] = previous.get(key)
                    daily_rec[f"{engine}_valid"] = True
                    daily_rec[f"{engine}_asof"] = previous.get(f"{engine}_asof")
            if preserved and not (stampede_valid or despair_valid):
                for key in ("vol_drought_pctile", "qvix", "rv20", "im_basis_ann_pct", "hs300_dd",
                            "zz1000_dd", "sse_pcr", "erp", "new_low_pct", "factors_asof"):
                    daily_rec[key] = previous.get(key)
        daily_history = daily_history[~today_mask]
    merged_daily = pd.concat([daily_history, pd.DataFrame([daily_rec])], ignore_index=True).sort_values("date")
    tmp_daily = history_csv.with_suffix(".tmp.csv")
    merged_daily.to_csv(tmp_daily, index=False)
    tmp_daily.replace(history_csv)

    # 2) 追加盘中高频记录（若列结构升级则自动无损迁移表头）
    is_degraded = not (stampede_valid and despair_valid)
    intraday_csv = data_dir / cfg["output"]["intraday_file"]
    qvix_times = metrics.get("qvix_observed_at") or {}
    daily_dates = metrics.get("daily_observed_dates") or {}
    intraday_row = {
        "ts_cn": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "market_date": market_date,
        "stampede_score": st_total,
        "stampede_level": stable_level,
        "stampede_prob": regime["binary_summary"],
        "stampede_regime": regime["summary"],
        "panic_confidence": conf["confidence"],
        "despair_score": dp_total,
        "despair_level": despair_stable_level,
        "despair_prob": despair_regime["binary_summary"].replace("恐慌", "绝望"),
        "despair_confidence": dp_conf["confidence"],
        "vol_drought_pctile": vd_pct,
        "vol_source": score.get("vol_source"),
        "qvix_50": metrics.get("qvix_50"),
        "qvix_50_observed_at": qvix_times.get("50"),
        "qvix_300": metrics.get("qvix_300"),
        "qvix_300_observed_at": qvix_times.get("300"),
        "rv20_observed_date": daily_dates.get("rv20"),
        "im_contract": im_contract,
        "im_observed_at": im_info.get("observed_at"),
        "hs300_observed_at": hs300.get("observed_at"),
        "zz1000_observed_at": zz1000.get("observed_at"),
        "qvix": metrics.get("qvix"),
        "rv20": metrics.get("rv20"),
        "im_basis_ann_pct": im_basis_ann,
        "im_pts": _wp("im_basis"),
        "qvix_pts": _wp("qvix"),
        "hs300_dd": hs300.get("drawdown_pct"),
        "hs300_pts": _wp("hs300_dd"),
        "zz1000_dd": zz1000.get("drawdown_pct"),
        "zz1000_pts": _wp("zz1000_dd"),
        "sse_pcr": metrics.get("sse_pcr"),
        "erp": metrics.get("erp"),
        "new_low_pct": metrics.get("new_low_pct"),
        "new_low_sample_count": metrics.get("new_low_sample_count"),
        "new_low_window_start": metrics.get("new_low_window_start"),
        "new_low_window_end": metrics.get("new_low_window_end"),
        "degraded": is_degraded,
        "stampede_valid": stampede_valid,
        "despair_valid": despair_valid,
    }
    new_df = pd.DataFrame([intraday_row])
    if intraday_csv.exists():
        with intraday_csv.open("r", encoding="utf-8") as fh:
            existing_cols = fh.readline().strip().split(",")
        if set(intraday_row).issubset(existing_cols):
            # 旧版本仍有额外列时，按原表头补空并追加，避免每分钟重写历史。
            new_df.reindex(columns=existing_cols).to_csv(intraday_csv, mode="a", header=False, index=False)
        else:
            old_idf = pd.read_csv(intraday_csv)
            migrated = pd.concat([old_idf, new_df], ignore_index=True)
            # 按新表头顺序排列并保留兼容旧列
            ordered_cols = list(intraday_row.keys()) + [c for c in migrated.columns if c not in intraday_row]
            tmp_idf = intraday_csv.with_suffix(".tmp.csv")
            migrated[ordered_cols].to_csv(tmp_idf, index=False)
            tmp_idf.replace(intraday_csv)
    else:
        new_df.to_csv(intraday_csv, index=False)

    # 3) 同步导出 Excel（自动截断最新 2000 条盘中记录）
    excel_path = data_dir / cfg["output"]["excel_file"]
    max_rows = int(cfg["output"].get("max_intraday_excel_rows", 2000))
    export_monitor_excel(excel_path, daily_csv=history_csv, intraday_csv=intraday_csv, max_intraday_rows=max_rows)

    # 机器可读输出（双引擎独立字段与有效性门禁）
    print("RESULT_HOLIDAY_SKIP=false")
    close_hhmm = int(cfg.get("monitor", {}).get("close_confirm_hhmm", 1445))
    close_window = close_confirm_window(now_cn, market_date, close_hhmm)
    close_a, close_b = _close_confirm_sources(metrics, score, despair, now_cn, market_date, close_hhmm)
    record_sample(data_dir, cfg, now_cn, metrics,
                  {"valid": stampede_valid, "level": stable_level, "score": st_total,
                   "confirmed": bool(close_a and filt["all_pass"]),
                   "progress80": stampede_valid and not filt["all_pass"] and (conf["confidence"] or 0) >= 80,
                   "confidence": conf["confidence"], "gap": conf["gap_summary"], "hint": qvix_hint},
                  {"valid": despair_valid, "level": despair_stable_level, "score": dp_total,
                   "confirmed": bool(close_b and dp_filt["all_pass"]),
                   "confidence": dp_conf["confidence"], "gap": dp_conf["gap_summary"], "hint": despair_hint})
    print(f"RESULT_CLOSE_CONFIRM_WINDOW={str(close_window).lower()}")
    print(f"RESULT_STAMPEDE_CLOSE_CONFIRM={str(close_a).lower()}")
    print(f"RESULT_DESPAIR_CLOSE_CONFIRM={str(close_b).lower()}")
    print(f"RESULT_LEVEL={stable_level}")
    print(f"RESULT_SCORE={st_total if stampede_valid else ''}")
    print(f"RESULT_REGIME={regime['summary']}")
    print(f"RESULT_BINARY={regime['binary_summary']}")
    print(f"RESULT_ALL_PASS={'true' if filt['all_pass'] else 'false'}")
    print(f"RESULT_CONF={conf['confidence'] if stampede_valid else ''}")
    print(f"RESULT_GAP={conf['gap_summary']}")
    print(f"RESULT_QVIX_HINT={qvix_hint}")
    print(f"RESULT_DESPAIR_LEVEL={despair_stable_level}")
    print(f"RESULT_DESPAIR_SCORE={dp_total if despair_valid else ''}")
    print(f"RESULT_DESPAIR_REGIME={despair_regime['summary']}")
    print(f"RESULT_DESPAIR_CONF={dp_conf['confidence'] if despair_valid else ''}")
    print(f"RESULT_DESPAIR_ALL_PASS={'true' if dp_filt['all_pass'] else 'false'}")
    print(f"RESULT_DESPAIR_GAP={dp_conf['gap_summary']}")
    print(f"RESULT_DESPAIR_HINT={despair_hint}")
    print(f"RESULT_STAMPEDE_VALID={'true' if stampede_valid else 'false'}")
    print(f"RESULT_DESPAIR_VALID={'true' if despair_valid else 'false'}")
    print(f"RESULT_DEGRADED={'true' if is_degraded else 'false'}")
    print(f"RESULT_MARKET_DATE={market_date}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
