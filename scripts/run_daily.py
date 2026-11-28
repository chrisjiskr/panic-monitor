"""每日/盘中扫描 - 拉数据、七维线性打分、连续状态占比、恐慌确认过滤、记录日线与盘中序列。"""
from __future__ import annotations

import csv
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.data import fetch_all, fetch_etf_quotes  # noqa: E402
from src.excel_export import export_monitor_excel  # noqa: E402
from src.us_observations import collect_sample, history_rating, observation_time, persist_observation
from src.us_sessions import detect_us_session_mode, _is_us_early_close, _is_us_market_holiday, regular_observation
from src.score import (  # noqa: E402
    compute_buy_confidence,
    compute_panic_score,
    compute_regime_distribution,
    effective_level_with_hysteresis,
    format_vix_momentum_hint,
    trigger_level,
)


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text())


def _prev_us_trading_day(d: date) -> date:
    """严格回溯上一个真实 NYSE 交易日（跳过周末与美股法定休市日）。"""
    cur = d - timedelta(days=1)
    while _is_us_market_holiday(cur):
        cur = cur - timedelta(days=1)
    return cur


def check_filters(
    metrics: dict,
    score: dict,
    history_csv: Path,
    filters: dict,
    market_date: str | None = None,
    weights: dict | None = None,
) -> dict:
    """检查恐慌确认过滤条件，返回每条结果。"""
    min_score = filters.get("min_peak_score", 68)
    res = {
        "peak_score": {
            "value": score["total"],
            "required": min_score,
            "ok": score["total"] >= min_score,
        },
        "vix": {
            "value": metrics["vix"],
            "required": filters.get("min_vix", 25),
            "ok": metrics["vix"] >= filters.get("min_vix", 25),
        },
        "spy_drawdown": {
            "value": abs(metrics["drawdown"]["drawdown_pct"]),
            "required": filters.get("min_spy_drawdown", 0.10),
            "ok": abs(metrics["drawdown"]["drawdown_pct"]) >= filters.get("min_spy_drawdown", 0.10),
        },
    }

    # 连续 N 个交易日达标：从 today_date 严格逐个 NYSE 交易日向前回溯，中间若断档缺记录立即停止计数！
    n_required = filters.get("min_duration_days", 3)
    today_date = market_date or metrics["drawdown"].get("market_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_ok = score.get("critical_ok", True) and score["total"] >= min_score

    if not today_ok:
        total_consecutive = 0
    else:
        prior_consecutive = 0
        if history_csv.exists():
            df = pd.read_csv(history_csv)
            if not df.empty and "date" in df.columns and "total" in df.columns:
                df = df[df["date"].astype(str) < str(today_date)].copy()
                score_by_date: dict[str, float] = {}
                for _, r in df.sort_values("date").iterrows():
                    ds = str(r["date"])[:10]
                    if pd.isna(r.get("total")):
                        continue
                    if weights is not None:
                        if not history_rating(r.to_dict(), weights, recorded=True)["score_valid"]:
                            continue
                    elif str(r.get("score_valid")).lower() in {"false", "0", "0.0"}:
                        continue
                    score_by_date[ds] = float(r["total"])

                expected_d = _prev_us_trading_day(pd.Timestamp(str(today_date)[:10]).date())
                while True:
                    exp_str = expected_d.strftime("%Y-%m-%d")
                    val = score_by_date.get(exp_str)
                    if val is not None and val >= min_score:
                        prior_consecutive += 1
                        expected_d = _prev_us_trading_day(expected_d)
                    else:
                        break
        total_consecutive = prior_consecutive + 1

    res["duration"] = {
        "value": f"{total_consecutive}/{n_required}",
        "required": n_required,
        "ok": total_consecutive >= n_required,
    }

    res["all_pass"] = all(v["ok"] for k, v in res.items() if isinstance(v, dict))
    return res


def build_playbook(metrics: dict, cfg: dict, etf_quotes: dict) -> dict:
    """生成分批清单（仅在显式开启 show_playbook 或手动运行 place_orders.py 时使用）。"""
    le = cfg.get("leveraged_etf", {})
    if not le.get("enabled"):
        return {}

    account = cfg.get("account", {}).get("size_usd", 100000)
    ammo = account * le.get("ammo_pct", 0.40)

    layers = le.get("layers", [])
    allocations = le.get("allocation", {})

    plan = []
    for sym, sym_pct in allocations.items():
        sym_total = ammo * sym_pct
        q = etf_quotes.get(sym)
        if not q:
            continue
        ref_price = q["last"]
        entries = []
        for lyr in layers:
            target_price = ref_price * (1 - lyr["drawdown_from_T1"])
            dollars = sym_total * lyr["pct_of_sym"]
            qty = int(dollars / target_price) if target_price > 0 else 0
            entries.append({
                "name": lyr["name"],
                "trigger_pct_below_T1": lyr["drawdown_from_T1"],
                "target_price": round(target_price, 2),
                "dollars": round(dollars, 0),
                "qty": qty,
            })
        plan.append({
            "symbol": sym,
            "ref_price": ref_price,
            "high_52w": q["high_52w"],
            "drawdown_from_high": q["drawdown_pct"],
            "total_dollars": round(sym_total, 0),
            "entries": entries,
        })

    return {
        "account_size": account,
        "ammo_total": round(ammo, 0),
        "plan": plan,
    }


def fmt_pct(x):
    return f"{x*100:+.1f}%"


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    mon_cfg = cfg.get("monitor", {})
    show_playbook = bool(mon_cfg.get("show_playbook", False))

    now_local = datetime.now()
    now_et = datetime.now(ZoneInfo("America/New_York"))
    force_run = os.environ.get("FORCE_RUN") == "1"

    print("拉数据 ...")
    metrics = collect_sample(fetch_all, cfg, now_et)
    now_et = datetime.now(ZoneInfo("America/New_York"))
    observed_at = observation_time(metrics, now_et)
    session_mode = metrics.get("session_mode") or detect_us_session_mode(observed_at)
    dd = metrics.get("drawdown") or {}
    formal = bool(dd.get("market_date")) and observed_at.date() == now_et.date() and regular_observation(metrics, observed_at)
    is_extended_session = not formal

    le_cfg = cfg.get("leveraged_etf", {})
    etf_quotes = {}
    if show_playbook and le_cfg.get("enabled"):
        etf_symbols = list(le_cfg.get("allocation", {}).keys())
        etf_quotes = fetch_etf_quotes(etf_symbols) if etf_symbols else {}

    score = compute_panic_score(metrics, cfg["weights"])
    is_valid = bool(score.get("critical_ok")) and score.get("total") is not None
    raw_level = trigger_level(score["total"], cfg["thresholds"]) if is_valid else "UNKNOWN"
    regime = compute_regime_distribution(
        score["total"],
        cfg["thresholds"],
        breakdown=score["breakdown"],
    ) if is_valid else {}
    market_date = dd.get("market_date") or now_et.date().isoformat()

    data_dir = ROOT / cfg["output"]["data_dir"]
    data_dir.mkdir(exist_ok=True)
    last_level_path = data_dir / ".last_level"
    prev_level = last_level_path.read_text(encoding="utf-8").strip() if last_level_path.exists() else "CALM"
    stable_level = (
        effective_level_with_hysteresis(score["total"], prev_level, cfg["thresholds"])
        if is_valid
        else "UNKNOWN"
    )
    vix_hint = format_vix_momentum_hint(metrics.get("vix_change_pct"))

    # ---------- Section 1: 恐慌打分 ----------
    print()
    print("=" * 72)
    print(f"  恐慌监控  -  {now_local.strftime('%Y-%m-%d %H:%M')} | 美东 {now_et.strftime('%H:%M')} (交易日 {market_date})")
    print("=" * 72)
    print()
    lvl_note = f"{stable_level} (滞回保持，原始={raw_level})" if stable_level != raw_level else stable_level
    if is_valid:
        print(f"  总分:  {score['total']:.1f} / 100   ->   {lvl_note}")
        print(f"  概率:  {regime['binary_summary']}   |   {regime['summary']}")
    else:
        print(f"  暂停评级，有效权重覆盖 {score['weight_coverage']:.0%}")
    print(f"  节奏:  {vix_hint}")
    print()
    print(f"  {'维度':<14} {'当前值':>14} {'子分':>6} {'加权得分':>12} {'单项恐慌率':>10}")
    print("  " + "-" * 62)
    fg = metrics.get("fear_greed")
    vt = metrics.get("vix_term_ratio")
    vt_str = f"{vt:.2f} ({'倒挂' if vt >= 1.0 else '正常'})" if vt is not None else "N/A"
    td = metrics.get("tech_drawdown")
    td_sym = (td or {}).get("symbol", cfg.get("tech_drawdown_target", "SOXX"))
    td_str = f"{td['drawdown_pct']*100:.1f}%" if (td or {}).get("drawdown_pct") is not None else "N/A"
    rows = [
        ("VIX", f"{metrics['vix']:.2f}" if metrics.get("vix") is not None else "N/A", "vix"),
        ("VIX/VIX3M", vt_str, "vix_term"),
        (
            f"回撤 ({dd.get('symbol', 'SPY')})",
            f"{dd['drawdown_pct']*100:.1f}%" if dd.get("drawdown_pct") is not None else "N/A",
            "drawdown",
        ),
        (f"回撤 ({td_sym})", td_str, "tech_drawdown"),
        (
            "VVIX",
            f"{metrics['vvix']:.2f}" if metrics.get("vvix") is not None else "N/A",
            "vvix",
        ),
        (
            "HY Spread",
            (
                f"{metrics['hy_spread']:.2f}% ({metrics['hy_spread_20d_change']:+.2f})"
                if metrics.get("hy_spread") is not None and metrics.get("hy_spread_20d_change") is not None
                else (f"{metrics['hy_spread']:.2f}%" if metrics.get("hy_spread") is not None else "N/A")
            ),
            "hy_spread",
        ),
        (
            "F&G Index",
            f"{fg['score']:.0f} ({fg.get('rating', '--')})" if (fg or {}).get("score") is not None else "N/A",
            "fear_greed",
        ),
    ]
    contribs = regime.get("contributions", {})
    for name, val, key in rows:
        b = score["breakdown"][key]
        c_info = contribs.get(key)
        s_str = f"{b['score']:.1f}" if b["score"] is not None else "N/A"
        wp_str = f"{c_info['weighted_points']:.1f}/{c_info['max_points']:.0f}" if c_info else "N/A"
        pp_str = f"{c_info['panic_prob']:.0f}%" if c_info else "N/A"
        print(f"  {name:<14} {val:>14} {s_str:>6} {wp_str:>12} {pp_str:>10}")

    if score["missing"]:
        print()
        print(f"  缺失维度（已跳过）: {', '.join(score['missing'])}")

    print()
    msg = {
        "DOUBLEDOWN": "[!] EXTREME     极端恐慌区间",
        "BUY":        "[!] PANIC       高恐慌观察区（等待连续天数确认）",
        "WARNING":    "[~] WARNING     恐慌升温，进入警戒区",
        "CALM":       "[ ] CALM        市场情绪正常",
        "UNKNOWN":    "[?] 数据不足，暂停评级",
    }[stable_level]
    print("  " + msg)
    print()

    # ---------- Section 2: 恐慌确认过滤 ----------
    filt = None
    buy_conf = {"confidence": 0.0, "gap_summary": "未启用"}
    if is_valid and le_cfg.get("enabled"):
        history_csv = data_dir / cfg["output"]["history_file"]
        ef_cfg = le_cfg.get("entry_filters", {})
        filt = check_filters(
            metrics,
            score,
            history_csv,
            ef_cfg,
            market_date=market_date, weights=cfg["weights"],
        )
        buy_conf = compute_buy_confidence(metrics, score, filt, ef_cfg)

        print("=" * 64)
        print(f"  恐慌确认过滤  恐慌确定度: {buy_conf['confidence']:.1f}%（仓位由本人决定）")
        print("=" * 64)
        check = lambda b: "✓" if b else "✗"
        print(f"  {check(filt['peak_score']['ok'])} 恐慌总分     {filt['peak_score']['value']:.1f} >= {filt['peak_score']['required']}")
        print(f"  {check(filt['vix']['ok'])} VIX          {filt['vix']['value']:.2f} >= {filt['vix']['required']}")
        print(f"  {check(filt['spy_drawdown']['ok'])} SPY 回撤     {filt['spy_drawdown']['value']*100:.1f}% >= {filt['spy_drawdown']['required']*100:.0f}%")
        print(f"  {check(filt['duration']['ok'])} 连续交易日   {filt['duration']['value']} (需要 {filt['duration']['required']})")
        print(f"  确认度状态:  {buy_conf['confidence']:.1f}%（{buy_conf['gap_summary']}）")
        print()
        if filt["all_pass"]:
            print("  >>> 100% 恐慌确认 - 美东 15:30 尾盘锁定提醒 <<<")
        elif buy_conf["confidence"] >= 80.0:
            print(f"  >>> {buy_conf['confidence']:.0f}% 恐慌确认 - 已高度接近系统性恐慌 <<<")
        print()

        # ---------- Section 3: 可选 Playbook（默认关闭）----------
        if show_playbook:
            pb = build_playbook(metrics, cfg, etf_quotes)
            if pb.get("plan"):
                print("=" * 64)
                print(f"  Playbook   总账户 ${pb['account_size']:,}   弹药 ${pb['ammo_total']:,.0f}")
                print("=" * 64)
                for p in pb["plan"]:
                    print()
                    print(f"  {p['symbol']}   现价 ${p['ref_price']}   "
                          f"52w 高 ${p['high_52w']}   "
                          f"距高 {fmt_pct(p['drawdown_from_high'])}   "
                          f"总仓 ${p['total_dollars']:,.0f}")
                    print(f"  {'档':<14} {'触发条件':<20} {'目标价':>10} {'金额':>10} {'股数':>8}")
                    print("  " + "-" * 64)
                    for e in p["entries"]:
                        cond = "立即买" if e["trigger_pct_below_T1"] == 0 else f"从 T1 跌 -{int(e['trigger_pct_below_T1']*100)}%"
                        print(f"  {e['name']:<14} {cond:<20} ${e['target_price']:>8} ${e['dollars']:>8,.0f} {e['qty']:>8}")
                print()

    try:
        storage_warning = persist_observation(
            data_dir, cfg["output"], metrics, score, regime, raw_level, stable_level, buy_conf["confidence"],
            at=now_et, market_date=market_date, formal=formal, force_excel=force_run, exporter=export_monitor_excel,
        )

    except (OSError, ValueError, csv.Error) as exc:
        logging.exception("美股实盘采样落盘失败")
        storage_warning = f"采样存储失败（{type(exc).__name__}）"

    if storage_warning:
        logging.warning("%s", storage_warning)

    # ---------- 机器可读输出（wrapper 解析）----------
    all_pass = bool(filt["all_pass"]) if (filt and is_valid) else False
    duration_str = filt["duration"]["value"] if filt else "0/3"
    degraded = bool(score["missing"])
    close_lock_hhmm = 1230 if _is_us_early_close(observed_at.date()) else 1530
    src_meta = metrics.get("source_meta") or {}
    fb_count = int(src_meta.get("fallback_count") or 0)
    fb_sig = str(src_meta.get("signature", "ALL_PRIMARY"))
    fb_summary = str(src_meta.get("fallback_summary", "7/7 主源在线"))

    print()
    print("RESULT_HOLIDAY_SKIP=false")
    print(f"RESULT_STORAGE_WARNING={storage_warning or ''}")
    print(f"RESULT_LEVEL={stable_level}")
    print(f"RESULT_RAW_LEVEL={raw_level}")
    print(f"RESULT_SCORE={score['total'] if is_valid else ''}")
    print(f"RESULT_REGIME={regime.get('summary', '数据不足')}")
    print(f"RESULT_ALL_PASS={'true' if all_pass else 'false'}")
    print(f"RESULT_BUY_CONF={buy_conf['confidence']}")
    print(f"RESULT_BUY_GAP={buy_conf['gap_summary']}")
    print(f"RESULT_DURATION={duration_str}")
    print(f"RESULT_VIX_HINT={vix_hint}")
    alert_valid = is_valid and (formal or (metrics.get("is_extended") and bool(metrics.get("extended_active"))))
    print(f"RESULT_VALID={'true' if alert_valid else 'false'}")
    print(f"RESULT_DEGRADED={'true' if degraded else 'false'}")
    print(f"RESULT_CLOSE_LOCK_HHMM={close_lock_hhmm}")
    print(f"RESULT_OBSERVED_HHMM={observed_at:%H%M}")
    print(f"RESULT_OBSERVED_AT={observed_at.isoformat()}")
    print(f"RESULT_MARKET_DATE={market_date}")
    print(f"RESULT_FALLBACK_COUNT={fb_count}")
    print(f"RESULT_SOURCE_SIG={fb_sig}")
    print(f"RESULT_FALLBACK_SUMMARY={fb_summary}")
    print(f"RESULT_SESSION_MODE={session_mode}")
    print(f"RESULT_IS_EXTENDED={'true' if is_extended_session else 'false'}")
    from src.euphoria import evaluate_us_overheat
    oh = evaluate_us_overheat(metrics)
    print(f"RESULT_OVERHEAT={'true' if oh['active'] else 'false'}")
    print(f"RESULT_OVERHEAT_SUMMARY={oh['summary']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
