"""双市场数据源「静默失效」健康自检 + 信号事后复盘账本（P2 长期运维与复盘闭环）。

- check_dual_market_health: 只读检查美股与 A 股核心数据源是否连续 >=2 个交易日缺数或缓存长期失效；
  正常时零通知，异常时每日最多发 1 条运维告警（走既有 SQLite 渠道账本）。
- build_signal_outcome_ledger: 读取美股与 A 股已真实发出的信号记录，按正式收盘价自动回填
  +5 / +20 / +60 个交易日实际涨跌与期间最大回撤（未满期诚实留空），持久化为只读复盘账本。
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import gzip
import json
import os
import sqlite3
import sys
import tempfile
from bisect import bisect_left
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cn_panic.delivery_channels import configured_channels, submit_channel  # noqa: E402
from cn_panic.delivery_store import connect, now_text  # noqa: E402
from cn_panic.notify_rounds import deliver_pending, resolve_mobile_config  # noqa: E402
from scripts.notify_us import DB as US_DB, LOCK as US_LOCK  # noqa: E402

CN_TZ = ZoneInfo("Asia/Shanghai")


def _consecutive_missing(df: pd.DataFrame, col: str, lookback: int = 3) -> int:
    if df.empty or col not in df.columns:
        return 0
    tail = df.tail(lookback)[col]
    cnt = 0
    for val in reversed(tail.tolist()):
        if pd.isna(val) or str(val).strip() == "":
            cnt += 1
        else:
            break
    return cnt


def check_dual_market_health(
    us_data_dir: Path | None = None,
    cn_data_dir: Path | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """只读检查美股与 A 股核心指标连续缺数及缓存健康度（绝不修改任何数据目录）。"""
    us_dir = us_data_dir or (ROOT / "data")
    cn_dir = cn_data_dir or (ROOT / "cn_panic" / "data")
    current = (now or datetime.now(CN_TZ)).astimezone(CN_TZ)
    issues: list[dict[str, str]] = []

    # 1) US 日线核心因子连续缺失检查（>=2 交易日）
    us_scores = us_dir / "scores.csv"
    us_meta: dict[str, Any] = {"latest_date": None}
    if us_scores.is_file() and us_scores.stat().st_size > 0:
        udf = pd.read_csv(us_scores).sort_values("date").drop_duplicates("date", keep="last")
        if not udf.empty:
            us_meta["latest_date"] = str(udf["date"].iloc[-1])
            for col, label in (
                ("vix", "美股 VIX"),
                ("drawdown_pct", "美股 SPY 回撤"),
                ("vix_term_ratio", "美股 VIX 期限结构"),
                ("hy_spread", "美股 HY 利差"),
                ("fear_greed", "美股 CNN 恐贪"),
            ):
                miss = _consecutive_missing(udf, col)
                if miss >= 2:
                    issues.append({
                        "market": "US",
                        "code": f"us_missing_{col}",
                        "severity": "high" if col in ("vix", "drawdown_pct") else "medium",
                        "detail": f"{label} 连续 {miss} 个交易日缺失",
                    })
    us_cache = us_dir / ".deep_sentiment_cache.json"
    if us_cache.is_file():
        try:
            c = json.loads(us_cache.read_text(encoding="utf-8"))
            age_h = (current.timestamp() - float(c.get("ts") or 0)) / 3600.0
            us_meta["deep_cache_age_hours"] = round(age_h, 1)
            if (c.get("payload") or {}).get("stale") or age_h > 48:
                issues.append({
                    "market": "US",
                    "code": "us_deep_cache_stale",
                    "severity": "medium",
                    "detail": f"美股深层情绪缓存滞后（{age_h:.1f} 小时）",
                })
        except (OSError, ValueError):
            issues.append({"market": "US", "code": "us_deep_cache_corrupt", "severity": "medium", "detail": "美股深层缓存解析异常"})

    # 2) CN 日线核心因子连续缺失检查（>=2 交易日）
    cn_scores = cn_dir / "cn_scores.csv"
    cn_meta: dict[str, Any] = {"latest_date": None}
    if cn_scores.is_file() and cn_scores.stat().st_size > 0:
        cdf = pd.read_csv(cn_scores).sort_values("date").drop_duplicates("date", keep="last")
        if not cdf.empty:
            cn_meta["latest_date"] = str(cdf["date"].iloc[-1])
            for col, label in (
                ("qvix", "A 股期权隐波 QVIX"),
                ("im_basis_ann_pct", "A 股 IM 期货基差"),
                ("sse_pcr", "A 股期权 PCR"),
                ("erp", "A 股沪深300 ERP"),
                ("vol_drought_pctile", "A 股成交量分位"),
            ):
                miss = _consecutive_missing(cdf, col)
                if miss >= 2:
                    issues.append({
                        "market": "CN",
                        "code": f"cn_missing_{col}",
                        "severity": "medium",
                        "detail": f"{label} 连续 {miss} 个交易日缺失",
                    })
    cn_cache = cn_dir / ".cn_deep_sentiment_cache.json"
    if cn_cache.is_file():
        try:
            c = json.loads(cn_cache.read_text(encoding="utf-8"))
            age_h = (current.timestamp() - float(c.get("ts") or 0)) / 3600.0
            cn_meta["deep_cache_age_hours"] = round(age_h, 1)
            if c.get("stale") or (c.get("cn_resonance") or {}).get("insufficient_data") or age_h > 48:
                issues.append({
                    "market": "CN",
                    "code": "cn_resonance_stale",
                    "severity": "medium",
                    "detail": f"A 股压舱石缓存滞后或数据不足（{age_h:.1f} 小时）",
                })
        except (OSError, ValueError):
            issues.append({"market": "CN", "code": "cn_cache_corrupt", "severity": "medium", "detail": "A 股深层缓存解析异常"})

    return {
        "healthy": len(issues) == 0,
        "checked_at": current.strftime("%Y-%m-%d %H:%M:%S"),
        "issue_count": len(issues),
        "issues": issues,
        "us": us_meta,
        "cn": cn_meta,
    }


def dispatch_health_alert_if_needed(
    us_data_dir: Path | None = None,
    cn_data_dir: Path | None = None,
    *,
    now: datetime | None = None,
    submit=None,
) -> dict[str, Any]:
    """仅当发现静默数据源失效时发送每日限 1 次的运维自检提醒；健康时零通知。"""
    us_dir = us_data_dir or (ROOT / "data")
    cn_dir = cn_data_dir or (ROOT / "cn_panic" / "data")
    current = (now or datetime.now(CN_TZ)).astimezone(CN_TZ)
    report = check_dual_market_health(us_dir, cn_dir, now=current)
    if report["healthy"]:
        return {"alerted": False, "report": report}

    day = current.date().isoformat()
    key = f"health/{day}"
    summary = "；".join(i["detail"] for i in report["issues"][:4])
    targets = configured_channels()
    us_dir.mkdir(parents=True, exist_ok=True)
    alerted = False
    with (us_dir / US_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect(us_dir, US_DB)) as db:
            with db:
                cur = db.execute(
                    "INSERT OR IGNORE INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
                    (key, "health", "health", day, day,
                     f"[系统自检] 发现 {report['issue_count']} 项数据源静默异常",
                     f"{day} 盘后自检 ｜ {summary}", 0, now_text()),
                )
                if cur.rowcount:
                    stamp = now_text()
                    for ch in targets:
                        db.execute(
                            "INSERT OR IGNORE INTO channels(message_id,name,status,detail,updated_at) VALUES (?,?,?,?,?)",
                            (key, ch, "pending", "", stamp),
                        )
                    alerted = True
            if alerted:
                resolve_mobile_config(db, targets)
                deliver_pending(db, targets, submit=submit or partial(submit_channel, market="us"))
    return {"alerted": alerted, "report": report}


def _forward_window_stats(dates: list[str], prices: list[float], anchor_date: str, horizons=(5, 20, 60)) -> dict[str, Any]:
    idx = bisect_left(dates, anchor_date)
    if idx >= len(dates) or dates[idx] != anchor_date:
        return {f"d{h}": None for h in horizons}
    p0 = prices[idx]
    if not p0 or p0 <= 0:
        return {f"d{h}": None for h in horizons}
    out: dict[str, Any] = {"observed_sessions": len(dates) - 1 - idx}
    for h in horizons:
        if idx + h < len(dates):
            win = prices[idx + 1 : idx + h + 1]
            ret = round((prices[idx + h] / p0 - 1.0) * 100.0, 2)
            mae = round((min(win) / p0 - 1.0) * 100.0, 2)
            out[f"d{h}"] = {"ret_pct": ret, "mae_pct": mae, "end_date": dates[idx + h]}
        else:
            out[f"d{h}"] = None
    return out


def _read_inbox_events(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT id, engine, kind, date, title, created_at FROM inbox ORDER BY date, rowid").fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def build_signal_outcome_ledger(
    us_data_dir: Path | None = None,
    cn_data_dir: Path | None = None,
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """回填美股与 A 股所有已触发信号在 5 / 20 / 60 个交易日后的真实表现，生成事后复盘账本。"""
    us_dir = us_data_dir or (ROOT / "data")
    cn_dir = cn_data_dir or (ROOT / "cn_panic" / "data")

    # 加载美股官方日收盘（SPY / SOXL）
    us_dates, spy_px, soxl_px = [], [], []
    ref_p = us_dir / "analog_extra_history.csv"
    if ref_p.is_file():
        rdf = pd.read_csv(ref_p).sort_values("date").drop_duplicates("date", keep="last")
        for r in rdf.to_dict(orient="records"):
            if pd.notna(r.get("spy")) and float(r["spy"]) > 0:
                us_dates.append(str(r["date"]))
                spy_px.append(float(r["spy"]))
                soxl_px.append(float(r["soxl"]) if pd.notna(r.get("soxl")) and float(r["soxl"]) > 0 else 0.0)

    us_events = []
    for ev in _read_inbox_events(us_dir / US_DB):
        if ev["kind"] in ("source", "health"):
            continue
        us_events.append({
            "id": ev["id"],
            "date": ev["date"],
            "kind": ev["kind"],
            "title": ev["title"],
            "spy": _forward_window_stats(us_dates, spy_px, ev["date"]),
            "soxl": _forward_window_stats(us_dates, soxl_px, ev["date"]),
        })

    # 加载 A 股官方日收盘（沪深300 / 中证1000）
    cn_map: dict[str, tuple[float, float]] = {}
    arch_p = ROOT / "cn_panic" / "research_data" / "verified_daily.csv.gz"
    if arch_p.is_file():
        with gzip.open(arch_p, "rt", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                try:
                    h, z = float(r["hs300"]), float(r["zz1000"])
                    if h > 0 and z > 0:
                        cn_map[str(r["date"])] = (h, z)
                except (KeyError, TypeError, ValueError):
                    continue
    bf_p = cn_dir / "cn_close_backfill.json"
    if bf_p.is_file():
        try:
            closes = json.loads(bf_p.read_text(encoding="utf-8")).get("closes") or {}
            for d_str, vals in closes.items():
                if isinstance(vals, dict) and vals.get("hs300") and vals.get("zz1000"):
                    cn_map[str(d_str)] = (float(vals["hs300"]), float(vals["zz1000"]))
        except (OSError, ValueError):
            pass
    cn_dates = sorted(cn_map.keys())
    hs_px = [cn_map[d][0] for d in cn_dates]
    zz_px = [cn_map[d][1] for d in cn_dates]

    cn_events = []
    for ev in _read_inbox_events(cn_dir / "cn_deliveries.sqlite3"):
        cn_events.append({
            "id": ev["id"],
            "date": ev["date"],
            "engine": ev["engine"],
            "kind": ev["kind"],
            "title": ev["title"],
            "hs300": _forward_window_stats(cn_dates, hs_px, ev["date"]),
            "zz1000": _forward_window_stats(cn_dates, zz_px, ev["date"]),
        })

    ledger = {
        "generated_at": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "us_event_count": len(us_events),
        "cn_event_count": len(cn_events),
        "us_events": us_events,
        "cn_events": cn_events,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output_path.parent, prefix=f".{output_path.name}.", delete=False) as tf:
            tmp = Path(tf.name)
        try:
            tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, output_path)
        finally:
            tmp.unlink(missing_ok=True)
    return ledger


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health", action="store_true", help="输出双市场数据源静默失效自检 JSON")
    parser.add_argument("--notify-if-degraded", action="store_true", help="仅在存在静默异常时发送每日限 1 次运维告警")
    parser.add_argument("--update-ledger", action="store_true", help="更新双市场信号事后复盘账本 JSON")
    args = parser.parse_args()
    if args.notify_if_degraded:
        print(json.dumps(dispatch_health_alert_if_needed(), ensure_ascii=False, indent=2))
    elif args.health:
        print(json.dumps(check_dual_market_health(), ensure_ascii=False, indent=2))
    if args.update_ledger:
        out = build_signal_outcome_ledger(output_path=ROOT / "data" / "signal_outcomes_ledger.json")
        print(f"LEDGER_UPDATED us={out['us_event_count']} cn={out['cn_event_count']}")
