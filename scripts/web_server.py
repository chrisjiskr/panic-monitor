"""US Panic Monitor 本地可视化 Web 服务端（纯恐慌监测版，绝不输出任何买入仓位/金额/股数建议）。

默认监听 http://127.0.0.1:8788
提供接口：
  - GET  /api/snapshot        毫秒级读取本地最新实盘截面、7维拆解、四态概率、4项确认漏斗与系统健康度
  - POST /api/refresh         触发一次实时 Yahoo + FRED + CNN 扫描并刷新缓存、CSV 与 Excel
  - GET  /api/history         返回 2026 实盘日线、盘中 5 分钟序列、2015-2026 十一年连续回测序列及历史事件表
  - GET  /api/download/excel  下载最新 panic_monitor.xlsx
  - GET  /api/download/csv    下载最新 scores.csv
  - GET  /cn/、/api/cn/dashboard、/api/cn/download/excel  A 股独立看板、只读采样与工作簿
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import logging
import math
import mimetypes
import sys
import threading
import time
from datetime import datetime, time as clock_time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.notify_mobile import load_notify_config  # noqa: E402
from scripts.run_daily import (  # noqa: E402
    _is_us_early_close,
    _is_us_market_holiday,
    check_filters,
)
from src.us_sessions import _nyse_calendar, detect_us_session_mode, regular_observation
from src.us_observations import collect_sample, et_timestamp, history_rating, metrics_from_row, observation_time, persist_observation, read_recent_rows
from src.data import fetch_all, summarize_sources  # noqa: E402
from src.deep_sentiment import get_deep_sentiment  # noqa: E402
from src.euphoria import evaluate_us_overheat  # noqa: E402
from src.excel_export import export_monitor_excel  # noqa: E402
from src.modules import get_all_modules  # noqa: E402
from src.us_fallback import get_backup_health_summary, human_source_label, is_primary_source  # noqa: E402
from src.score import (  # noqa: E402
    compute_buy_confidence,
    compute_panic_score,
    compute_regime_distribution,
    effective_level_with_hysteresis,
    format_vix_momentum_hint,
    finite_number,
    trigger_level,
)

log = logging.getLogger("panic_web")

WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
ET_TZ = ZoneInfo("America/New_York")
CN_TZ = ZoneInfo("Asia/Shanghai")

_REFRESH_LOCK = threading.Lock()
_LAST_LIVE_REFRESH_TS = 0.0
_LAST_LIVE_SNAPSHOT: dict | None = None
_HISTORY_CACHE: dict = {"mtime": 0.0, "payload": None}

LEVEL_DISPLAY = {
    "CALM": "CALM",
    "WARNING": "WARNING",
    "BUY": "PANIC",
    "DOUBLEDOWN": "EXTREME",
}


def _clean_json_val(v):
    if v is None:
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def _sanitize_obj(obj):
    if isinstance(obj, dict):
        return {k: _sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj]
    return _clean_json_val(obj)


def _load_cfg() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def _market_session_info() -> dict:
    now_et = datetime.now(ET_TZ)
    now_cn = datetime.now(CN_TZ)
    d = now_et.date()
    phase = detect_us_session_mode(now_et)
    is_hol = _is_us_market_holiday(d)
    is_early = _is_us_early_close(d)
    labels = {
        "open": "美股盘中交易（半日市 13:00 收盘）" if is_early else "美股盘中交易（1分钟）",
        "premarket": "美股盘前扩展监测（15分钟）",
        "afterhours": "美股盘后扩展监测（15分钟）",
        "overnight": "美股休市时段扩展监测（15分钟）" if is_hol else "美股夜盘监测（15分钟）",
        "weekend": "周末休市（周日美东 18:00 恢复监测）",
    }
    status = labels[phase]
    expected_interval = None if phase == "weekend" else (1 if phase == "open" else 15)

    return {
        "now_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "now_cn": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "et_tz_abbr": now_et.tzname() or "ET",
        "status_label": status,
        "phase": phase,
        "daemon_expected": phase != "weekend",
        "expected_interval_min": expected_interval,
        "is_extended": phase in ("premarket", "afterhours", "overnight"),
        "is_holiday": is_hol,
        "is_early_close": is_early,
        "close_lock_et": "12:30" if is_early else "15:30",
    }


def _system_health_info(session: dict | None = None) -> dict:
    """返回脱敏健康度，并结合当前市场时段校验 5 分钟心跳是否真正存活（识别 Mac 休眠断更）。"""
    notify_cfg = load_notify_config()
    bark_ok = bool(notify_cfg.get("bark_url"))
    tg_ok = bool(notify_cfg.get("tg_token") and notify_cfg.get("tg_chat_id"))
    feishu_ok = bool(notify_cfg.get("feishu_webhook"))

    log_file = DATA_DIR / "launchd.log"
    err_file = DATA_DIR / "launchd.stderr"
    intra_file = DATA_DIR / "intraday_scores.csv"
    scores_file = DATA_DIR / "scores.csv"

    last_log_ts = None
    last_scan_age_min = None
    now_cn = datetime.now(CN_TZ)
    if log_file.exists():
        mtime_dt = datetime.fromtimestamp(log_file.stat().st_mtime, CN_TZ)
        last_log_ts = mtime_dt.strftime("%Y-%m-%d %H:%M:%S")
        last_scan_age_min = round((now_cn - mtime_dt).total_seconds() / 60.0, 1)

    last_intra_et = None
    if intra_file.exists():
        try:
            idf = read_recent_rows(intra_file, 1)
            if not idf.empty:
                last_intra_et = str(idf["ts_et"].iloc[0])
        except Exception:
            pass

    last_daily_date = None
    if scores_file.exists():
        try:
            sdf = pd.read_csv(scores_file).sort_values("date").tail(1)
            if not sdf.empty:
                last_daily_date = str(sdf["date"].iloc[0])
        except Exception:
            pass

    stderr_clean = (not err_file.exists()) or err_file.stat().st_size == 0
    sess = session or {}
    if "daemon_expected" in sess:
        is_active_window = bool(sess["daemon_expected"])
    else:
        is_active_window = sess.get("phase") == "open"

    # 正盘按 5 分钟判定心跳延迟（对应 1 分钟轮询），夜盘/盘前/盘后按 35 分钟（对应 15 分钟节流周期）判定延迟
    exp_min = sess.get("expected_interval_min")
    stale_limit_min = 35.0 if exp_min == 15 else 5.0
    heartbeat_stale = bool(is_active_window and (last_scan_age_min is None or last_scan_age_min > stale_limit_min))
    if not stderr_clean:
        daemon_status = "守护存在报错"
    elif heartbeat_stale:
        last_hm = last_log_ts[11:16] if last_log_ts else "无"
        daemon_status = f"心跳延迟（上次 {last_hm}）"
    elif is_active_window:
        last_hm = last_log_ts[11:16] if last_log_ts else "--:--"
        mode_tag = "24×5 扩展活跃" if sess.get("is_extended") else "盘中 1 分钟活跃"
        daemon_status = f"{mode_tag}（上次 {last_hm}）"
    else:
        daemon_status = f"休市待机（日线至 {last_daily_date or '--'}）"

    fb_health = get_backup_health_summary()
    return {
        "bark_configured": bark_ok,
        "telegram_configured": tg_ok,
        "feishu_configured": feishu_ok,
        "desktop_notify": True,
        "daemon_interval_min": 1,
        "last_scan_cn": last_log_ts,
        "last_scan_age_min": last_scan_age_min,
        "last_intraday_et": last_intra_et,
        "last_daily_date": last_daily_date,
        "heartbeat_stale": heartbeat_stale,
        "daemon_status": daemon_status,
        "stderr_clean": stderr_clean,
        "gangtise_backup_ready": fb_health["gangtise_ready"],
        "multi_source_backup": fb_health,
    }


def _factor_metadata(metrics: dict, score: dict, regime: dict, cfg: dict) -> list[dict]:
    contribs = regime.get("contributions", {})
    bd = score.get("breakdown", {})
    dd = metrics.get("drawdown") or {}
    td = metrics.get("tech_drawdown") or {}
    fg = metrics.get("fear_greed") or {}
    vt = metrics.get("vix_term_ratio")
    hy = metrics.get("hy_spread")
    hy_chg = metrics.get("hy_spread_20d_change")

    specs = [
        {
            "key": "vix",
            "name": "VIX 恐慌指数",
            "subtitle": "标普 500 期权 30 日隐含波动率",
            "raw_val": metrics.get("vix"),
            "display_val": f"{metrics['vix']:.2f}" if metrics.get("vix") is not None else "N/A",
            "detail": (
                f"前收 {metrics['vix_prev']:.2f} ({metrics['vix_change_pct']*100:+.1f}%)"
                if metrics.get("vix_prev") and metrics.get("vix_change_pct") is not None
                else "锚点: 15→0 | 25→50 | 30→75 | 50→100"
            ),
            "tag": (
                "高于25警戒门槛" if (metrics.get("vix") or 0) >= 25
                else ("温和抬升" if (metrics.get("vix") or 0) >= 20 else "低波平静")
            ),
            "knots": "15→0 · 20→25 · 25→50 · 30→75 · 50→100",
        },
        {
            "key": "fear_greed",
            "name": "CNN Fear & Greed",
            "subtitle": "综合情绪指数（反转计分：越恐惧分越高）",
            "raw_val": fg.get("score"),
            "display_val": f"{fg['score']:.1f}" if fg.get("score") is not None else "N/A",
            "detail": f"评级: {str(fg.get('rating', 'unknown')).upper()}" + (
                f" · 前值 {fg['previous_close']:.1f}" if fg.get("previous_close") is not None else ""
            ),
            "tag": (
                "极度恐惧 (Extreme Fear)" if fg.get("score") is not None and fg["score"] <= 25
                else ("恐惧区间" if fg.get("score") is not None and fg["score"] <= 45 else "中性/贪婪")
            ),
            "knots": "70→0 · 50→20 · 30→60 · 20→80 · 5→100",
        },
        {
            "key": "drawdown",
            "name": f"{dd.get('symbol', 'SPY')} 52周回撤",
            "subtitle": "美股大盘核心压舱石（回测单因子 1y 胜率 100%）",
            "raw_val": dd.get("drawdown_pct"),
            "display_val": f"{dd['drawdown_pct']*100:.2f}%" if dd.get("drawdown_pct") is not None else "N/A",
            "detail": (
                f"现价 ${dd['last']:.2f} / 52w高点 ${dd['high_52w']:.2f}"
                if dd.get("last") and dd.get("high_52w")
                else "锚点: -5%→0 | -10%→25 | -15%→50 | -20%→75"
            ),
            "tag": (
                "已达 -10% 过滤门槛" if abs(dd.get("drawdown_pct") or 0) >= 0.10
                else f"距 -10% 门槛差 {(0.10 - abs(dd.get('drawdown_pct') or 0))*100:.2f}%"
            ),
            "knots": "-5%→0 · -10%→25 · -15%→50 · -20%→75 · -45%→100",
        },
        {
            "key": "vix_term",
            "name": "VIX / VIX3M 期限结构",
            "subtitle": "近月与3个月隐波比（>1.0 倒挂代表机构紧急抛售）",
            "raw_val": vt,
            "display_val": f"{vt:.3f}x" if vt is not None else "N/A",
            "detail": (
                f"VIX {metrics['vix']:.2f} / VIX3M {metrics['vix3m']:.2f}"
                if metrics.get("vix") is not None and metrics.get("vix3m") is not None
                else "0.85正常升水 · 1.00倒挂临界 · 1.25极端倒挂"
            ),
            "tag": "期限倒挂 (>1.00)" if (vt or 0) >= 1.0 else ("趋于平坦" if (vt or 0) >= 0.95 else "正常升水 (Contango)"),
            "knots": "0.85→0 · 0.95→30 · 1.00→55 · 1.10→80 · 1.25→100",
        },
        {
            "key": "tech_drawdown",
            "name": f"{td.get('symbol', 'SOXX')} 半导体回撤",
            "subtitle": "高弹性科技/半导体景气与出清深度",
            "raw_val": td.get("drawdown_pct"),
            "display_val": f"{td['drawdown_pct']*100:.2f}%" if td.get("drawdown_pct") is not None else "N/A",
            "detail": (
                f"现价 ${td['last']:.2f} / 52w高点 ${td['high_52w']:.2f}"
                if td.get("last") and td.get("high_52w")
                else "锚点: -8%→0 | -22%→50 | -30%→75 | -55%→100"
            ),
            "tag": (
                "深度出清 (<-30%)" if (td.get("drawdown_pct") or 0) <= -0.30
                else ("中度回调" if (td.get("drawdown_pct") or 0) <= -0.15 else "常规波动")
            ),
            "knots": "-8%→0 · -15%→25 · -22%→50 · -30%→75 · -55%→100",
        },
        {
            "key": "hy_spread",
            "name": "HY 高收益债利差 (OAS)",
            "subtitle": "FRED BAMLH0A0HYM2（绝对水位 + 20日扩张双触发）",
            "raw_val": hy,
            "display_val": f"{hy:.2f}%" if hy is not None else "N/A",
            "detail": (
                f"近 20 交易日变动 {hy_chg:+.2f}%（取水位分与扩张分较高者）"
                if hy_chg is not None
                else (f"该次归档信用子分 {metrics['hy_archived_score']:.1f}，未留存 20 日变化原值"
                      if metrics.get("hy_archived_score") is not None else "绝对水位: 2.8%→0 | 4.8%→50 | 6.5%→75")
            ),
            "tag": (
                "信用压力显著" if (hy or 0) >= 4.8 or (hy_chg or 0) >= 0.70
                else ("利差温和走阔" if (hy_chg or 0) >= 0.25 else "信用市场平稳")
            ),
            "knots": "水位 2.8/4.8/9.0% 或 20d扩张 +0.2/+0.9/+1.5%",
        },
        {
            "key": "vvix",
            "name": "VVIX 波动率的波动率",
            "subtitle": "CBOE VIX 期权隐波（衡量尾部保护抢购热度）",
            "raw_val": metrics.get("vvix"),
            "display_val": f"{metrics['vvix']:.2f}" if metrics.get("vvix") is not None else "N/A",
            "detail": "锚点: 90→0 · 110→25 · 130→50 · 150→75 · 180→100",
            "tag": (
                "尾部对冲拥挤 (>=130)" if (metrics.get("vvix") or 0) >= 130
                else ("温和偏高" if (metrics.get("vvix") or 0) >= 110 else "常态区间")
            ),
            "knots": "90→0 · 110→25 · 130→50 · 150→75 · 180→100",
        },
    ]

    out = []
    sources_map = metrics.get("sources") or {}
    flags_map = metrics.get("source_flags") or {}
    for item in specs:
        k = item["key"]
        b = bd.get(k, {"score": None, "weight": 0})
        c = contribs.get(k, {})
        src_code = sources_map.get(k, "yahoo") if item["raw_val"] is not None else "missing"
        f_flags = flags_map.get(k) or {}
        is_fb = src_code not in ("missing", "历史记录") and not is_primary_source(src_code)
        out.append({
            **item,
            "tag": item["tag"] if item["raw_val"] is not None else "数据待补",
            "sub_score": b.get("score"),
            "weight": b.get("weight", 0),
            "eff_weight_pct": c.get("eff_weight_pct", b.get("weight", 0)),
            "weighted_points": c.get("weighted_points", 0.0),
            "max_points": c.get("max_points", b.get("weight", 0)),
            "panic_prob": c.get("panic_prob", 0.0),
            "source": src_code,
            "is_fallback": is_fb,
            "source_badge": f"备用：{human_source_label(src_code)}" if is_fb else None,
            "is_t_minus_1": bool(f_flags.get("is_t_minus_1")),
            "is_proxy": bool(f_flags.get("is_proxy")),
        })
    return out


def _build_snapshot_from_metrics(
    metrics: dict,
    cfg: dict,
    source_mode: str = "cached",
    force_modules: bool = False,
    archived_row: dict | None = None,
) -> dict:
    metrics = _sanitize_obj(metrics)
    score = compute_panic_score(metrics, cfg["weights"])
    is_valid = bool(score.get("critical_ok")) and score.get("total") is not None and not metrics.get("recorded_invalid")
    recorded_total = finite_number((archived_row or {}).get("total"))
    if archived_row is not None and is_valid and recorded_total is not None and 0 <= recorded_total <= 100:
        # Some legacy scans saved their credit contribution and total, but omitted the OAS change.
        score["total"] = recorded_total
        credit = score["breakdown"]["hy_spread"]
        points = finite_number(archived_row.get("hy_pts"))
        if metrics.get("hy_spread_20d_change") is None and credit["score"] is not None and credit["weight"] > 0 and points is not None:
            observed_weight = sum(f["weight"] for f in score["breakdown"].values() if f["score"] is not None)
            subscore = round(points * observed_weight / credit["weight"], 1)
            if credit["score"] + 0.15 < subscore <= 100:
                credit["score"] = subscore
                metrics["hy_archived_score"] = subscore
    raw_level = trigger_level(score["total"], cfg["thresholds"]) if is_valid else "UNKNOWN"
    regime = compute_regime_distribution(
        score["total"],
        cfg["thresholds"],
        breakdown=score["breakdown"],
    ) if is_valid else {}
    market_date = (metrics.get("drawdown") or {}).get("market_date") or datetime.now(ET_TZ).strftime("%Y-%m-%d")

    last_level_path = DATA_DIR / ".last_level"
    prev_level = last_level_path.read_text(encoding="utf-8").strip() if last_level_path.exists() else "CALM"
    stable_level = (
        effective_level_with_hysteresis(score["total"], prev_level, cfg["thresholds"])
        if is_valid
        else "UNKNOWN"
    )

    history_csv = DATA_DIR / cfg["output"]["history_file"]
    ef_cfg = cfg.get("leveraged_etf", {}).get("entry_filters", {})
    if is_valid:
        filt = check_filters(metrics, score, history_csv, ef_cfg, market_date=market_date, weights=cfg["weights"])
        buy_conf = compute_buy_confidence(metrics, score, filt, ef_cfg)
    vix_hint = format_vix_momentum_hint(metrics.get("vix_change_pct"))

    th = cfg["thresholds"]
    h = float(th.get("hysteresis", 5))

    raw_metrics_dict = {
        "vix": metrics.get("vix"),
        "vix3m": metrics.get("vix3m"),
        "vix_term_ratio": metrics.get("vix_term_ratio"),
        "vvix": metrics.get("vvix"),
        "spy_dd_pct": (metrics.get("drawdown") or {}).get("drawdown_pct"),
        "spy_last": (metrics.get("drawdown") or {}).get("last"),
        "spy_high_52w": (metrics.get("drawdown") or {}).get("high_52w"),
        "soxx_dd_pct": (metrics.get("tech_drawdown") or {}).get("drawdown_pct"),
        "soxx_last": (metrics.get("tech_drawdown") or {}).get("last"),
        "soxx_high_52w": (metrics.get("tech_drawdown") or {}).get("high_52w"),
        "hy_spread": metrics.get("hy_spread"),
        "hy_spread_20d_change": metrics.get("hy_spread_20d_change"),
        "hy_archived_score": metrics.get("hy_archived_score"),
        "fear_greed": (metrics.get("fear_greed") or {}).get("score"),
    }

    try:
        modules_payload = get_all_modules(
            raw_metrics=raw_metrics_dict,
            current_total=score["total"] if is_valid else None,
            market_date=market_date,
            force_refresh=force_modules,
        )
    except Exception as e:
        log.warning("加载扩展监测模组失败: %s", e)
        modules_payload = None

    try:
        deep_sentiment_payload = get_deep_sentiment(
            raw_metrics=raw_metrics_dict,
            force_refresh=force_modules,
            non_blocking=True,
        )
    except Exception as e:
        log.warning("加载四维深层情绪引擎失败: %s", e)
        deep_sentiment_payload = None

    try:
        from src.ibkr_market import get_ibkr_live_pulse

        ibkr_pulse = get_ibkr_live_pulse(force_refresh=force_modules, non_blocking=not force_modules)
    except Exception as e:
        log.debug("加载 IBKR 实时脉搏失败: %s", e)
        ibkr_pulse = None

    try:
        from src.soxl_tracker import get_soxl_live_tracker

        soxl_live = get_soxl_live_tracker(force_refresh=force_modules, non_blocking=not force_modules, include_bars=False)
    except Exception as e:
        log.debug("加载 SOXL 全时段实时摘要失败: %s", e)
        soxl_live = None

    effective_futures = metrics.get("futures") or {}
    if not effective_futures and isinstance(ibkr_pulse, dict) and ibkr_pulse.get("futures"):
        effective_futures = ibkr_pulse["futures"]

    session_info = _market_session_info()
    return _sanitize_obj({
        "source_mode": source_mode,
        "asof": metrics.get("asof"),
        "market_date": market_date,
        "session": session_info,
        "health": _system_health_info(session=session_info),
        "score": {
            "total": score["total"] if is_valid else None,
            "internal_level": stable_level,
            "raw_internal_level": raw_level,
            "display_level": LEVEL_DISPLAY.get(stable_level, stable_level),
            "raw_display_level": LEVEL_DISPLAY.get(raw_level, raw_level),
            "hysteresis_active": stable_level != raw_level,
            "valid": is_valid,
            "proxy_total": None if is_valid else score["proxy_total"],
            "missing": score["missing"],
            "weight_coverage": score.get("weight_coverage", 1.0),
            "vix_hint": vix_hint,
        },
        "thresholds": {
            "warning": float(th.get("warning", 58)),
            "panic": float(th.get("buy", 68)),
            "extreme": float(th.get("doubledown", 78)),
            "hysteresis": h,
            "downgrade_warning": float(th.get("warning", 58)) - h,
            "downgrade_panic": float(th.get("buy", 68)) - h,
            "downgrade_extreme": float(th.get("doubledown", 78)) - h,
        },
        "regime": regime,
        "confirmation": {
            "confidence": buy_conf["confidence"],
            "gap_summary": buy_conf["gap_summary"],
            "parts": buy_conf.get("parts", {}),
            "all_pass": bool(filt["all_pass"] and is_valid),
            "checks": [
                {
                    "key": "peak_score",
                    "label": "恐慌总分门槛",
                    "current": f"{filt['peak_score']['value']:.1f}",
                    "target": f">= {filt['peak_score']['required']}",
                    "ok": bool(filt["peak_score"]["ok"]),
                    "progress_pct": buy_conf.get("parts", {}).get("score", 0.0),
                    "weight_pct": 35,
                },
                {
                    "key": "duration",
                    "label": "连续达标交易日",
                    "current": f"{filt['duration']['value']} 天",
                    "target": f">= {filt['duration']['required']} 天 (尾盘锁定)",
                    "ok": bool(filt["duration"]["ok"]),
                    "progress_pct": buy_conf.get("parts", {}).get("duration", 0.0),
                    "weight_pct": 30,
                },
                {
                    "key": "spy_drawdown",
                    "label": "SPY 52周回撤深度",
                    "current": f"-{filt['spy_drawdown']['value']*100:.2f}%",
                    "target": f">= -{filt['spy_drawdown']['required']*100:.0f}%",
                    "ok": bool(filt["spy_drawdown"]["ok"]),
                    "progress_pct": buy_conf.get("parts", {}).get("spy_drawdown", 0.0),
                    "weight_pct": 20,
                },
                {
                    "key": "vix",
                    "label": "VIX 恐慌水位",
                    "current": f"{filt['vix']['value']:.2f}",
                    "target": f">= {filt['vix']['required']}",
                    "ok": bool(filt["vix"]["ok"]),
                    "progress_pct": buy_conf.get("parts", {}).get("vix", 0.0),
                    "weight_pct": 15,
                },
            ],
        } if is_valid else {"confidence": None, "gap_summary": "数据不足，暂停确认",
                            "parts": {}, "all_pass": False, "checks": []},
        "factors": _factor_metadata(metrics, score, regime, cfg),
        "sources": metrics.get("sources") or {},
        "factor_asof": metrics.get("factor_asof") or {},
        "source_meta": metrics.get("source_meta") or summarize_sources(metrics.get("sources") or {}, metrics.get("source_flags")),
        "futures": effective_futures,
        "ibkr_pulse": ibkr_pulse,
        "soxl_live": soxl_live,
        "extended_active": metrics.get("extended_active") or [],
        "stale_in_extended": metrics.get("stale_in_extended") or [],
        "raw_metrics": raw_metrics_dict,
        "modules": modules_payload,
        "deep_sentiment": deep_sentiment_payload,
        "overheat": evaluate_us_overheat(metrics, deep_sentiment_payload),
        "weights": cfg["weights"],
    })


def get_fast_snapshot() -> dict:
    """Rebuild a single observation, including the incomplete readings of that observation."""
    cfg = _load_cfg()
    daily_path = DATA_DIR / cfg["output"]["history_file"]
    intra_path = DATA_DIR / cfg["output"].get("intraday_file", "intraday_scores.csv")
    candidates = []
    for path, date_col in ((daily_path, "date"), (intra_path, "market_date")):
        if not path.exists() or not path.stat().st_size:
            continue
        df = pd.read_csv(path) if date_col == "date" else read_recent_rows(path, 8)
        if df.empty:
            continue
        if date_col == "date":
            latest = df.sort_values("date", kind="stable").iloc[-1]
        else:
            latest = df.sort_values("ts_et", key=lambda col: col.map(et_timestamp), kind="stable", na_position="first").iloc[-1]
        row = latest.to_dict()
        # A legacy daily row has no capture time. On its trading day prefer the timestamped scan.
        stamp = et_timestamp(row.get("ts_et"))
        if pd.isna(stamp):
            stamp = et_timestamp(row[date_col])
        candidates.append((stamp, path == intra_path, row))
    if not candidates:
        return trigger_live_refresh()

    _, is_intraday, row = max(candidates, key=lambda item: item[:2])
    metrics = metrics_from_row(row)
    metrics["recorded_invalid"] = str(row.get("score_valid")).lower() in {"false", "0", "0.0"}
    legacy = not isinstance(row.get("observation_json"), str)
    if legacy:
        # Historical closes are date-specific. An intraday bar may differ from that day's close.
        if not is_intraday:
            ref_path = DATA_DIR / "analog_extra_history.csv"
            if ref_path.exists():
                prices = pd.read_csv(ref_path, usecols=["date", "spy", "soxx"])
                same_day = prices.loc[prices["date"].astype(str) == str(row["date"])]
                if not same_day.empty:
                    for key, price_col in (("drawdown", "spy"), ("tech_drawdown", "soxx")):
                        price = same_day.iloc[-1][price_col]
                        if metrics.get(key) and pd.notna(price):
                            metrics[key]["last"] = float(price)
        fields = {"vix": metrics["vix"], "vix_term": metrics["vix_term_ratio"], "vvix": metrics["vvix"],
                  "drawdown": metrics["drawdown"]["drawdown_pct"], "tech_drawdown": metrics["tech_drawdown"],
                  "hy_spread": metrics["hy_spread"], "fear_greed": metrics["fear_greed"]}
        metrics["sources"] = {k: "历史记录" if v is not None else "missing" for k, v in fields.items()}
        metrics["source_meta"] = {"provenance_recorded": False, "total_present": sum(v is not None for v in fields.values()),
                                  "fallback_summary": "历史采样未逐项记录行情源", "primary_count": None,
                                  "fallback_count": None, "fallback_items": [], "flags": {}}
    futures = {}
    for key, item in (metrics.get("futures") or {}).items():
        stamp = et_timestamp(item.get("ts_et"))
        if pd.notna(stamp) and 0 <= datetime.now(ET_TZ).timestamp() - stamp.timestamp() <= 1800:
            futures[key] = item
    metrics["futures"] = futures
    return _build_snapshot_from_metrics(metrics, cfg, source_mode="cached", archived_row=row if legacy else None)


def trigger_live_refresh(force: bool = False) -> dict:
    """Serialize network refreshes; cooldown can also return the last incomplete sample."""
    global _LAST_LIVE_REFRESH_TS, _LAST_LIVE_SNAPSHOT
    with _REFRESH_LOCK:
        if (not force and _LAST_LIVE_SNAPSHOT is not None
                and time.monotonic() - _LAST_LIVE_REFRESH_TS < 12.0):
            return {**_LAST_LIVE_SNAPSHOT, "source_mode": "cooldown_cached"}

        cfg = _load_cfg()
        metrics = collect_sample(fetch_all, cfg, datetime.now(ET_TZ))
        now_et = datetime.now(ET_TZ)
        observed_at = observation_time(metrics, now_et)
        formal = (bool((metrics.get("drawdown") or {}).get("market_date")) and observed_at.date() == now_et.date()
                  and regular_observation(metrics, observed_at))
        snap = _build_snapshot_from_metrics(metrics, cfg, source_mode="live", force_modules=True)
        score = compute_panic_score(metrics, cfg["weights"])
        try:
            warning = persist_observation(
                DATA_DIR, cfg["output"], metrics, score, snap["regime"], snap["score"]["raw_internal_level"],
                snap["score"]["internal_level"], snap["confirmation"]["confidence"], at=now_et,
                market_date=snap["market_date"], formal=formal,
                force_excel=True, exporter=export_monitor_excel,
            )
        except (OSError, ValueError, csv.Error) as exc:
            log.exception("美股实盘采样落盘失败")
            warning = f"采样存储失败（{type(exc).__name__}）"
        if warning:
            snap["storage_warning"] = warning
        _LAST_LIVE_SNAPSHOT = snap
        _LAST_LIVE_REFRESH_TS = time.monotonic()
        _HISTORY_CACHE["mtime"] = None
        return snap


def _session_ordinals(series):
    if not series:
        return {}
    start = pd.Timestamp(series[0]["date"])
    end = pd.Timestamp(series[-1]["date"])
    dates = []
    for decade in range(start.year // 10 * 10, end.year // 10 * 10 + 1, 10):
        first = max(start, pd.Timestamp(decade, 1, 1))
        last = min(end, pd.Timestamp(decade + 9, 12, 31))
        dates.extend(_nyse_calendar(decade).sessions_in_range(first, last))
    return {stamp.date().isoformat(): i for i, stamp in enumerate(dates)}


def _compute_dynamic_strict_benchmark(full_series: list[dict], ref_map: dict[str, dict], filters: dict | None = None) -> dict:
    """基于 2015 至今真实日线动态计算严格规则触发统计（杜绝硬编码常量，并单独披露合并同轮危机后的独立轮次）。
    严格规则：总分 >= 68 连续 3 个美股交易日 + 第 3 日 VIX >= 25 + SPY 回撤 >= 10%（20 个交易日冷却防重复计次）。
    """
    consec = 0
    last_trig_idx = -999
    triggers: list[dict] = []

    ordinals = _session_ordinals(full_series)
    filters = filters or {}
    threshold = filters.get("min_peak_score", 68)
    duration = filters.get("min_duration_days", 3)
    vix_min = filters.get("min_vix", 25)
    dd_min = filters.get("min_spy_drawdown", 0.10)
    prev = None
    valid_days = 0
    recorded_days = 0
    for r in full_series:
        dt = r["date"]
        i = ordinals.get(dt)
        if i is None:
            continue
        recorded_days += 1
        r["breakBefore"] = prev is not None and i != prev + 1
        if r["breakBefore"]:
            consec = 0
        prev = i
        tot = r.get("total")
        valid = tot is not None and r.get("score_valid", True)
        valid_days += int(valid)
        if valid and tot >= threshold:
            consec += 1
        else:
            consec = 0

        vix_v = r.get("vix")
        dd_v = r.get("drawdown_pct")
        if consec >= duration and (vix_v or 0.0) >= vix_min and (dd_v or 0.0) <= -dd_min:
            if (i - last_trig_idx) >= 20:
                ref_r = ref_map.get(dt, {})
                triggers.append({
                    "date": dt,
                    "score": tot,
                    "fwd_20d": ref_r.get("spy_fwd20"),
                    "fwd_60d": ref_r.get("spy_fwd60"),
                    "fwd_1y": ref_r.get("spy_fwd252"),
                    "dd_20d": ref_r.get("spy_dd20") if pd.notna(ref_r.get("spy_fwd20")) else None,
                })
                last_trig_idx = i

    def _valid_vals(key: str) -> list[float]:
        return [float(t[key]) * 100.0 for t in triggers if t.get(key) is not None and pd.notna(t.get(key))]

    v20 = _valid_vals("fwd_20d")
    v60 = _valid_vals("fwd_60d")
    v1y = _valid_vals("fwd_1y")
    vdd20 = _valid_vals("dd_20d")

    # 合并同一轮危机（相邻触发间隔 < 90 个自然日视为同一轮熊市/危机，如 2020-03 与 2020-04，取首轮触发代表该轮危机）
    dedup_episodes: list[dict] = []
    previous_trigger_date = None
    for t in triggers:
        trigger_date = datetime.strptime(t["date"], "%Y-%m-%d").date()
        if previous_trigger_date is None or (trigger_date - previous_trigger_date).days >= 90:
            dedup_episodes.append(t)
        previous_trigger_date = trigger_date

    ep_1y = [float(t["fwd_1y"]) * 100.0 for t in dedup_episodes if t.get("fwd_1y") is not None and pd.notna(t.get("fwd_1y"))]
    ep_pos_1y = sum(1 for x in ep_1y if x > 0)

    # 统计有完整 1 年（252 交易日）远期收益的最新截止日
    valid_1y_dates = [dt for dt, rr in ref_map.items() if rr.get("spy_fwd252") is not None and pd.notna(rr.get("spy_fwd252"))]
    stat_1y_cutoff = max(valid_1y_dates) if valid_1y_dates else None

    pos_60 = sum(1 for x in v60 if x > 0)
    pos_1y = sum(1 for x in v1y if x > 0)

    return {
        "sample_range": f"{full_series[0]['date']} 至 {full_series[-1]['date']}" if full_series else "暂无样本",
        "trading_days": recorded_days,
        "valid_days": valid_days,
        "proxy_days": recorded_days - valid_days,
        "expected_sessions": len(ordinals),
        "missing_sessions": len(ordinals) - recorded_days,
        "stat_1y_cutoff": stat_1y_cutoff,
        "rule": f"有效总分 >= {threshold} 连续 {duration} 个交易日 + VIX >= {vix_min} + SPY 回撤 >= {dd_min:.0%}",
        "strict_triggers": len(triggers),
        "strict_dates": [t["date"] for t in triggers],
        "strict_events": ", ".join(t["date"] for t in triggers),
        "independent_episodes": len(dedup_episodes),
        "episode_dates": [t["date"] for t in dedup_episodes],
        "episode_avg_1y_pct": round(sum(ep_1y) / len(ep_1y), 1) if ep_1y else None,
        "episode_pos_1y_label": f"合并同轮危机后 {ep_pos_1y}/{len(ep_1y)} 轮为正（均值 {sum(ep_1y)/len(ep_1y):+.1f}%）" if ep_1y else "--",
        "n_20d": len(v20),
        "n_60d": len(v60),
        "n_1y": len(v1y),
        "n_dd20": len(vdd20),
        "avg_20d_pct": round(sum(v20) / len(v20), 1) if v20 else None,
        "avg_60d_pct": round(sum(v60) / len(v60), 1) if v60 else None,
        "pos_60d_label": f"{len(v60)} 次中 {pos_60} 次为正",
        "avg_1y_pct": round(sum(v1y) / len(v1y), 1) if v1y else None,
        "pos_1y_label": f"{len(v1y)} 次中 {pos_1y} 次为正",
        "win_rate_1y_pct": round(100.0 * pos_1y / len(v1y), 1) if v1y else None,
        "worst_20d_dd_pct": round(min(vdd20), 1) if vdd20 else None,
        "median_20d_dd_pct": round(float(pd.Series(vdd20).median()), 1) if vdd20 else None,
    }


def _intraday_gaps(rows: list[dict], now: datetime) -> list[dict]:
    """Report missing regular-session coverage after allowing for collector jitter."""
    samples = {}
    for row in rows:
        try:
            stamp = et_timestamp(row["ts_et"])
        except (KeyError, TypeError, ValueError):
            continue
        if stamp <= now and stamp.date().isoformat() == row.get("market_date"):
            samples.setdefault(stamp.date(), []).append(stamp)
    if not samples:
        return []
    first_day = min(samples)
    day = first_day
    last_day = now.date()
    gaps = []
    while day <= last_day:
        if not _is_us_market_holiday(day):
            opening = datetime.combine(day, clock_time(9, 30), ET_TZ)
            closing = datetime.combine(day, clock_time(13 if _is_us_early_close(day) else 16), ET_TZ)
            stop = min(now, closing)
            stamps = sorted({t for t in samples.get(day, []) if opening <= t <= stop})
            # The first retained sample is the earliest time for which collection is evidenced.
            start = max(opening, min(samples[day])) if day == first_day else opening
            for end in [*stamps, stop]:
                if end - start > timedelta(minutes=10):
                    gaps.append({"day": day.isoformat(), "from_et": start.strftime("%H:%M"),
                                 "to_et": end.strftime("%H:%M")})
                start = end
        day += timedelta(days=1)
    return gaps


def get_history_payload() -> dict:
    saved = _read_history_payload()
    gaps = _intraday_gaps(saved["intraday"], datetime.now(ET_TZ))
    return {**saved, "intraday_gaps": gaps}


def _read_history_payload() -> dict:
    cfg = _load_cfg()
    scores_p = DATA_DIR / cfg["output"]["history_file"]
    intra_p = DATA_DIR / cfg["output"].get("intraday_file", "intraday_scores.csv")
    bt_p = DATA_DIR / "backtest_history.csv"
    trig_p = DATA_DIR / "backtest_triggers.csv"
    ref_p = DATA_DIR / "analog_extra_history.csv"

    cur_mtime = tuple((str(p), p.stat().st_mtime_ns if p.exists() else None)
                      for p in (scores_p, intra_p, bt_p, trig_p, ref_p, ROOT / "config.yaml"))
    if _HISTORY_CACHE["payload"] is not None and _HISTORY_CACHE["mtime"] == cur_mtime:
        return _HISTORY_CACHE["payload"]

    th = cfg["thresholds"]
    weights = cfg["weights"]

    # 读取真实逐日 SPY / SOXX / VIX3M 参考表（走势图直接用真实收盘价，缺数据处留空 None，绝不用当前高点倒推！）
    ref_map: dict[str, dict] = {}
    if ref_p.exists():
        rdf = pd.read_csv(ref_p)
        for rr in rdf.to_dict(orient="records"):
            ref_map[str(rr["date"])] = rr

    # 1) 2026 实盘日线（严格过滤任何非美股交易日，防止周末脏记录污染走势与连板计数）
    daily_rows = []
    daily_map: dict[str, dict] = {}
    if scores_p.exists():
        ddf = pd.read_csv(scores_p).sort_values("date").drop_duplicates(subset=["date"], keep="last")
        for r in ddf.to_dict(orient="records"):
            dt = str(r["date"])
            try:
                if _is_us_market_holiday(pd.Timestamp(dt).date()):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            rating = history_rating(r, weights, recorded=True)
            tot = rating["total"]
            lv_raw = trigger_level(tot, th) if tot is not None else "UNKNOWN"
            reg_str = r.get("regime")
            if not isinstance(reg_str, str) or not reg_str.strip():
                reg_str = compute_regime_distribution(tot, th)["summary"] if tot is not None else None
            ref_r = ref_map.get(dt, {})
            item = {
                "date": dt,
                **rating,
                "level": LEVEL_DISPLAY.get(lv_raw, lv_raw),
                "vix": round(float(r["vix"]), 2) if pd.notna(r.get("vix")) else None,
                "vix3m": round(float(r["vix3m"]), 2) if pd.notna(r.get("vix3m")) else None,
                "vix_term_ratio": round(float(r["vix_term_ratio"]), 3) if pd.notna(r.get("vix_term_ratio")) else None,
                "vvix": round(float(r["vvix"]), 2) if pd.notna(r.get("vvix")) else None,
                "drawdown_pct": round(float(r["drawdown_pct"]), 4) if pd.notna(r.get("drawdown_pct")) else None,
                "tech_drawdown_pct": round(float(r["tech_drawdown_pct"]), 4) if pd.notna(r.get("tech_drawdown_pct")) else (round(float(ref_r["soxx_dd"]), 4) if pd.notna(ref_r.get("soxx_dd")) else None),
                "aapl_dd": round(float(ref_r["aapl_dd"]), 4) if pd.notna(ref_r.get("aapl_dd")) else None,
                "soxl": round(float(ref_r["soxl"]), 2) if pd.notna(ref_r.get("soxl")) else None,
                "soxl_dd": round(float(ref_r["soxl_dd"]), 4) if pd.notna(ref_r.get("soxl_dd")) else None,
                "hy_spread": round(float(r["hy_spread"]), 2) if pd.notna(r.get("hy_spread")) else None,
                "fear_greed": round(float(r["fear_greed"]), 1) if pd.notna(r.get("fear_greed")) else None,
                "confidence": round(float(r["buy_confidence"]), 1) if rating["score_valid"] and pd.notna(r.get("buy_confidence")) else None,
                "regime": reg_str if rating["score_valid"] else None,
            }
            daily_rows.append(item)
            daily_map[dt] = item

    # 2) 盘中高频序列（扩容至最近 800 条，完整覆盖连续 2 个美股交易日的 1 分钟级全量记录）
    intraday_rows = []
    if intra_p.exists():
        idf = read_recent_rows(intra_p, 800).sort_values("ts_et", key=lambda col: col.map(et_timestamp), kind="stable")
        for r in idf.to_dict(orient="records"):
            rating = history_rating(r, weights, recorded=True)
            lv_in = str(r.get("level", "CALM")) if rating["score_valid"] else "UNKNOWN"
            intraday_rows.append({
                "ts_et": str(r.get("ts_et", "")),
                "ts_local": str(r.get("ts_local", "")),
                "market_date": str(r.get("market_date", "")),
                **rating,
                "level": LEVEL_DISPLAY.get(lv_in, lv_in),
                "binary_prob": r.get("binary_prob") if rating["score_valid"] else None,
                "regime": r.get("regime") if rating["score_valid"] else None,
                "confidence": round(float(r["panic_confidence"]), 1) if rating["score_valid"] and pd.notna(r.get("panic_confidence")) else None,
                "vix": round(float(r["vix"]), 2) if pd.notna(r.get("vix")) else None,
                "vix_term_ratio": round(float(r["vix_term_ratio"]), 3) if pd.notna(r.get("vix_term_ratio")) else None,
                "drawdown_pct": round(float(r["drawdown_pct"]), 4) if pd.notna(r.get("drawdown_pct")) else None,
                "tech_drawdown_pct": round(float(r["tech_drawdown_pct"]), 4) if pd.notna(r.get("tech_drawdown_pct")) else None,
                "hy_spread": round(float(r["hy_spread"]), 2) if pd.notna(r.get("hy_spread")) else None,
                "fear_greed": round(float(r["fear_greed"]), 1) if pd.notna(r.get("fear_greed")) else None,
            })

    # 3) 2015-2026 完整 11 年历史回测序列（结合 ref_map 真实 SPY 收盘价与 7 维重算，绝不倒推 SPY 价格）
    full_series = []
    if bt_p.exists():
        bdf = pd.read_csv(bt_p).sort_values("Date", kind="stable").drop_duplicates("Date", keep="last")
        bdf["hy_chg20"] = pd.to_numeric(bdf["hy_spread"], errors="coerce") - pd.to_numeric(bdf["hy_spread"], errors="coerce").shift(20)
        spy_max_run = pd.to_numeric(bdf["spy"], errors="coerce").rolling(252, min_periods=1).max()
        bdf["calc_dd"] = pd.to_numeric(bdf["spy"], errors="coerce") / spy_max_run - 1.0
        for r in bdf.to_dict(orient="records"):
            dt = str(r["Date"])
            if dt in daily_map:
                continue
            try:
                if _is_us_market_holiday(pd.Timestamp(dt).date()):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            ref_r = ref_map.get(dt, {})
            dd_val = r.get("drawdown_pct") if pd.notna(r.get("drawdown_pct")) else r.get("calc_dd")
            soxx_dd_val = ref_r.get("soxx_dd") if pd.notna(ref_r.get("soxx_dd")) else None
            vix3m_val = ref_r.get("vix3m")
            term_val = (float(r["vix"]) / float(vix3m_val)) if (pd.notna(r.get("vix")) and pd.notna(vix3m_val) and float(vix3m_val) > 0) else None
            r_in = {
                **r,
                "drawdown_pct": dd_val,
                "tech_drawdown_pct": soxx_dd_val,
                "vix_term_ratio": term_val,
            }
            rating = history_rating(r_in, weights)
            v3_tot = rating["total"]
            # 优先使用真实逐日收盘价（ref_map 或 backtest_history 原始 spy 列）
            spy_true = ref_r.get("spy") if pd.notna(ref_r.get("spy")) else r.get("spy")
            spy_v = round(float(spy_true), 2) if pd.notna(spy_true) else None
            full_series.append({
                "date": dt,
                "spy": spy_v,
                "soxl": round(float(ref_r["soxl"]), 2) if pd.notna(ref_r.get("soxl")) else None,
                "aapl_dd": round(float(ref_r["aapl_dd"]), 4) if pd.notna(ref_r.get("aapl_dd")) else None,
                "soxx_dd": round(float(soxx_dd_val), 4) if pd.notna(soxx_dd_val) else None,
                "soxl_dd": round(float(ref_r["soxl_dd"]), 4) if pd.notna(ref_r.get("soxl_dd")) else None,
                "vix": round(float(r["vix"]), 2) if pd.notna(r.get("vix")) else None,
                "drawdown_pct": round(float(dd_val), 4) if pd.notna(dd_val) else None,
                **rating,
                "level": LEVEL_DISPLAY[trigger_level(v3_tot, th)] if v3_tot is not None else "UNKNOWN",
            })

    # 拼接 2026-05 至今的实盘日线：只读取 ref_map 中的真实 SPY/SOXL/AAPL 收盘价，缺数据处留空 None
    for d_item in daily_rows:
        dt = d_item["date"]
        ref_r = ref_map.get(dt, {})
        true_spy = round(float(ref_r["spy"]), 2) if pd.notna(ref_r.get("spy")) else None
        full_series.append({
            "date": dt,
            "spy": true_spy,
            "soxl": d_item.get("soxl"),
            "aapl_dd": d_item.get("aapl_dd"),
            "soxx_dd": d_item.get("tech_drawdown_pct"),
            "soxl_dd": d_item.get("soxl_dd"),
            "vix": d_item["vix"],
            "drawdown_pct": d_item.get("drawdown_pct"),
            **{k: d_item[k] for k in ("total", "score_valid", "weight_coverage", "proxy_total")},
            "level": d_item["level"],
        })
    full_series.sort(key=lambda x: x["date"])

    # 4) 历史恐慌触发事件表与动态严格回测统计
    events = []
    event_labels = {
        "2015-08": "2015-08 人民币汇改/全球闪崩",
        "2018-02": "2018-02 Volmageddon 波动率挤仓",
        "2018-12": "2018-12 美联储缩表圣诞底",
        "2020-02": "2020-03 新冠疫情流动性熔断底",
        "2020-10": "2020-10 大选前二次疫情震荡",
        "2022-02": "2022-02 俄乌冲突爆发初期",
        "2022-05": "2022-06 激进加息熊市一浪底",
        "2022-09": "2022-10 通胀见顶熊市大底",
        "2023-03": "2023-03 硅谷银行(SVB)危机",
        "2025-04": "2025-04 对等关税恐慌急跌底",
    }
    if trig_p.exists():
        tdf = pd.read_csv(trig_p)
        for r in tdf.to_dict(orient="records"):
            start_dt = str(r["start"])
            ym = start_dt[:7]
            ref_e = ref_map.get(start_dt, {})
            spy_dd_e = float(ref_e["spy_dd"]) * 100.0 if pd.notna(ref_e.get("spy_dd")) else None
            aapl_dd_e = float(ref_e["aapl_dd"]) * 100.0 if pd.notna(ref_e.get("aapl_dd")) else None
            soxx_dd_e = float(ref_e["soxx_dd"]) * 100.0 if pd.notna(ref_e.get("soxx_dd")) else None
            if (spy_dd_e is not None and spy_dd_e <= -10.0) and (aapl_dd_e is not None and aapl_dd_e <= -12.0):
                res_e = "全面共振"
            elif soxx_dd_e is not None and soxx_dd_e <= -20.0:
                res_e = "局部科技回调"
            else:
                res_e = "大盘震荡"
            events.append({
                "name": event_labels.get(ym, f"{ym} 恐慌事件"),
                "start": start_dt,
                "end": str(r["end"]),
                "peak_date": str(r["peak_date"]),
                "trigger_days": int(r["trigger_days"]),
                "legacy_peak": round(float(r["peak_score"]), 1),
                "spy_at_start": round(float(r["spy_at_start"]), 2),
                "spy_min": round(float(r["spy_min"]), 2),
                "max_dd_in_event": round(float(r["max_dd_in_event"]) * 100.0, 2),
                "ret_1y_pct": round(float(r["ret_1y"]) * 100.0, 1) if pd.notna(r.get("ret_1y")) else None,
                "ret_2y_pct": round(float(r["ret_2y"]) * 100.0, 1) if pd.notna(r.get("ret_2y")) else None,
                "resonance_tag": res_e,
                "aapl_dd_pct": round(aapl_dd_e, 1) if aapl_dd_e is not None else None,
                "soxl_dd_pct": round(float(ref_e["soxl_dd"]) * 100.0, 1) if pd.notna(ref_e.get("soxl_dd")) else None,
                "soxl_mae_60d_pct": (
                    round(min(0.0, float(ref_e["soxl_dd60"])) * 100.0, 1)
                    if (pd.notna(ref_e.get("soxl_dd60")) and pd.notna(ref_e.get("soxl_fwd60")))
                    else None
                ),
                "soxl_ret_60d_pct": round(float(ref_e["soxl_fwd60"]) * 100.0, 1) if pd.notna(ref_e.get("soxl_fwd60")) else None,
                "soxl_ret_1y_pct": round(float(ref_e["soxl_fwd252"]) * 100.0, 1) if pd.notna(ref_e.get("soxl_fwd252")) else None,
            })

    benchmark_stats = _compute_dynamic_strict_benchmark(full_series, ref_map, cfg.get("leveraged_etf", {}).get("entry_filters"))
    daily_ordinals = _session_ordinals(daily_rows)
    for previous, current in zip(daily_rows, daily_rows[1:]):
        current["breakBefore"] = daily_ordinals[current["date"]] != daily_ordinals[previous["date"]] + 1

    payload = _sanitize_obj({
        "daily_2026": daily_rows,
        "intraday": intraday_rows,
        "full_history": full_series,
        "events": events,
        "benchmark": benchmark_stats,
    })
    _HISTORY_CACHE["mtime"] = cur_mtime
    _HISTORY_CACHE["payload"] = payload
    return payload


class PanicDashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_json(self, data: dict, status: int = 200, *, cacheable: bool = False) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        etag = f'W/"{hashlib.sha256(raw).hexdigest()[:16]}"' if (cacheable and status == 200) else None
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gz = self._accepts_gzip() and len(raw) >= 1024
        body = gzip.compress(raw, compresslevel=5) if use_gz else raw
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if cacheable else "no-store")
        self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, download_name: str | None = None) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        st = path.stat()
        etag = None if download_name else f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if path.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        compressible = (not download_name) and path.suffix in (".html", ".css", ".js", ".svg")
        use_gz = compressible and self._accepts_gzip() and len(data) >= 1024
        body = gzip.compress(data, compresslevel=5) if use_gz else data
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        if etag:
            self.send_header("ETag", etag)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path

        try:
            if route in ("/cn", "/cn/"):
                self._send_file(WEB_DIR / "cn.html")
                return
            if route == "/api/cn/dashboard":
                from cn_panic.web_dashboard import get_cn_dashboard
                self._send_json(get_cn_dashboard())
                return
            if route in ("/api/cn/simulate", "/api/simulate"):
                if route == "/api/cn/simulate":
                    from cn_panic.simulation import simulate_query
                else:
                    from src.simulation import simulate_query
                try:
                    self._send_json(simulate_query(parsed.query))
                except ValueError as error:
                    self._send_json({"error": str(error)}, status=400)
                return
            if route == "/api/cn/analogs":
                from cn_panic.analog_panel import get_cn_analogs
                from cn_panic.run_intraday import load_config
                self._send_json(get_cn_analogs(ROOT / load_config()["output"]["data_dir"]), cacheable=True)
                return
            if route == "/api/cn/research":
                from cn_panic.research_panel import read_research_panel
                self._send_json(read_research_panel(), cacheable=True)
                return
            if route in ("/api/cn/market", "/api/cn/market/history"):
                from cn_panic.market_panel import get_market_panel
                from cn_panic.run_intraday import load_config
                directory = ROOT / load_config()["output"]["data_dir"]
                now = datetime.now(CN_TZ)
                panel = (get_market_panel(directory, now, full_history=True) if route.endswith("/history")
                         else get_market_panel(directory, now))
                self._send_json(panel, cacheable=True)
                return
            if route == "/api/cn/download/excel":
                from cn_panic.web_dashboard import workbook_path
                workbook = workbook_path()
                self._send_file(workbook, download_name=workbook.name)
                return
            if route == "/api/snapshot":
                self._send_json(get_fast_snapshot())
                return
            if route == "/api/deep-sentiment":
                snap = get_fast_snapshot()
                self._send_json(snap.get("deep_sentiment") or {})
                return
            if route == "/api/history":
                self._send_json(get_history_payload(), cacheable=True)
                return
            if route == "/api/ledger":
                ledger_p = DATA_DIR / "signal_outcomes_ledger.json"
                if ledger_p.is_file():
                    self._send_json(json.loads(ledger_p.read_text(encoding="utf-8")), cacheable=True)
                else:
                    from src.health_ledger import build_signal_outcome_ledger
                    self._send_json(build_signal_outcome_ledger(), cacheable=True)
                return
            if route == "/api/soxl/quote":
                from src.soxl_tracker import get_soxl_fast_quote
                q = get_soxl_fast_quote()
                self._send_json(q or {"symbol": "SOXL", "unavailable": True})
                return
            if route == "/api/soxl/live":
                from src.soxl_tracker import get_soxl_live_tracker, get_soxl_fast_quote
                force_soxl = parse_qs(parsed.query).get("force", ["0"])[0] in ("1", "true")
                data = get_soxl_live_tracker(force_refresh=force_soxl, non_blocking=not force_soxl, include_bars=True)
                q = get_soxl_fast_quote()
                if data and q and q.get("last"):
                    data = {**data, **{k: q[k] for k in ("last", "bid", "ask", "spread_bps", "chg_pct", "chg_abs", "dd_52w_pct", "session", "session_label", "updated_at", "streaming") if q.get(k) is not None}}
                self._send_json(data or {"symbol": "SOXL", "bars": [], "unavailable": True})
                return
            if route == "/api/download/excel":
                self._send_file(DATA_DIR / "panic_monitor.xlsx", download_name="panic_monitor.xlsx")
                return
            if route == "/api/download/csv":
                self._send_file(DATA_DIR / "scores.csv", download_name="us_panic_scores.csv")
                return
            if route == "/favicon.ico":
                self._send_file(WEB_DIR / "favicon.svg")
                return

            #Static files under web/ (strict Path.is_relative_to check)
            rel = "index.html" if route in ("/", "") else route.lstrip("/")
            web_root = WEB_DIR.resolve()
            target = (WEB_DIR / rel).resolve()
            if not target.is_relative_to(web_root):
                self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                return
            self._send_file(target)
        except Exception as e:
            log.exception("GET %s failed", route)
            self._send_json({"error": str(e)}, status=500)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/refresh":
            try:
                snap = trigger_live_refresh(force=False)
                self._send_json(snap)
            except Exception as e:
                log.exception("POST /api/refresh failed")
                self._send_json({"error": str(e)}, status=500)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")


def main() -> int:
    p = argparse.ArgumentParser(description="US Panic Monitor Web Dashboard Server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8788)
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer((args.host, args.port), PanicDashboardHandler)
    log.info("US Panic Monitor Web 看板已启动: http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
