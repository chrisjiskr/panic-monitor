"""Read-only A-share dashboard, built from the monitor's recorded samples."""
from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from cn_panic.candidate_repairs import read_panel as read_candidate_repairs
from cn_panic.confirmation import check_confirmation, finite_value, is_session, previous_session
from cn_panic.deep_sentiment import get_cn_deep_sentiment
from cn_panic.round_feed import last_close
from cn_panic.delivery_store import read_delivery_status
from cn_panic.rounds import read_rounds
from cn_panic.run_intraday import _history_scores, load_config
from cn_panic.score import compute_cn_despair_score, compute_cn_panic_score

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
CN_TZ = ZoneInfo("Asia/Shanghai")
ENGINES = {"stampede": "急跌踩踏", "despair": "地量绝望"}
LEVELS = {"CALM", "WARNING", "PANIC", "EXTREME"}
FACTORS = (
    ("zz1000_dd", "中证 1000 回撤", 100, 2, "%", "距 52 周最高点"),
    ("hs300_dd", "沪深 300 回撤", 100, 2, "%", "距 52 周最高点"),
    ("qvix", "期权隐含波动率 QVIX", 1, 2, "%", "50ETF、300ETF 可用隐波中的较高值"),
    ("rv20", "20 日实现波动率 RV20", 1, 2, "%", "沪深 300 收盘收益率年化"),
    ("im_basis_ann_pct", "IM 年化基差", 1, 2, "%", "中证 1000 股指期货相对现货"),
    ("sse_pcr", "认沽 / 认购成交量比", 1, 2, "", "上交所 50ETF、300ETF 期权"),
    ("erp", "股权风险溢价 ERP", 1, 2, "%", "沪深 300 盈利收益率减 10 年期国债收益率"),
    ("vol_drought_pctile", "成交量分位", 1, 1, "%", "近 5 日均量在 252 个交易日窗口中的分位"),
    ("new_low_pct", "60 日新低占比", 100, 2, "%", "Gangtise 沪深 300、中证 500 与中证 1000 成份股；分母为当日与区间最低价均有效的样本，至少 1000 只"),
)


def _day(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _reverse_lines(stream, start: int):
    """Read complete newline-delimited records backwards in bounded blocks."""
    end = stream.seek(0, 2)
    carry = b""
    skip_last_fragment = True
    while end > start:
        offset = max(start, end - 65536)
        stream.seek(offset)
        lines = (stream.read(end - offset) + carry).split(b"\n")
        carry = lines.pop(0) if offset != start else b""
        for line in reversed(lines):
            if skip_last_fragment:
                # Empty after a trailing newline, otherwise a write still in progress.
                skip_last_fragment = False
            elif line:
                yield line
        end = offset


def _recent_session_rows(path: Path, now: datetime) -> list[dict]:
    """The minute writer appends in time order and emits one CSV record per line."""
    if not path.is_file():
        return []
    with path.open("rb") as f:
        header = f.readline().decode("utf-8-sig").strip()
        fields = next(csv.reader([header]), [])
        if "market_date" not in fields or "ts_cn" not in fields:
            return []
        result = []
        session = None
        for line in _reverse_lines(f, f.tell()):
            values = next(csv.reader([line.decode("utf-8")]))
            if len(values) != len(fields):
                continue
            row = dict(zip(fields, values))
            day = _day(row["market_date"])
            if day is None or day > now.date() or is_session(day) is not True:
                continue
            try:
                stamp = datetime.strptime(row["ts_cn"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
            except ValueError:
                continue
            if stamp.date() != day or stamp > now:
                continue
            if session is not None and day < session:
                break
            session = day
            result.append(row)
    return result[::-1]


def _latest_alert(directory: Path, now: datetime) -> dict | None:
    receipt = directory / "cn_round_notifications.jsonl"
    if receipt.is_file():
        labels = {"stampede": "急跌提醒", "despair": "地量预警", "repair": "价格修复",
                  "pulse": "盘中逼空脉冲", "overheat": "右侧过热观察"}
        kinds = {"WARNING":"警戒", "PANIC":"高度警戒", "EXTREME":"极端警戒",
                 "progress80":"条件进度达到 80%", "confirmed":"条件已满足", "repaired":"收盘已修复",
                 "squeeze": "基差逆转逼空", "overheat": "亢奋过热"}
        with receipt.open("rb") as stream:
            for raw in _reverse_lines(stream, 0):
                try:
                    item = json.loads(raw)
                    when = datetime.fromisoformat(item["submitted_at"]).astimezone(CN_TZ)
                    label = labels[item["engine"]] + " · " + kinds[item["kind"]]
                except (KeyError, ValueError, TypeError, AttributeError):
                    continue
                if when <= now:
                    return {"time": when.strftime("%Y-%m-%d %H:%M:%S"), "label": label}
    # Expose only a normalized title: the remainder may include an attribution service or mobile output.
    safe_titles = ("恐慌警戒", "高恐慌观察", "极端恐慌", "缩量磨底警戒", "深度磨底观察", "极致缩量磨底", "尾盘四项条件已满足")
    for filename in ("cn_launchd.log", "cn_launchd.log.1"):
        try:
            f = (directory / filename).open("rb")
        except OSError:
            continue
        with f:
            end = f.seek(0, 2)
            start = max(0, end - 2 * 1024 * 1024)
            if start:
                f.seek(start)
                f.readline()
                start = f.tell()
            for line in _reverse_lines(f, start):
                if b"] NOTIFY: " not in line[:64]:
                    continue
                title = line.partition(b" | ")[0].decode("utf-8", errors="replace")
                match = re.fullmatch(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] NOTIFY: (.*)", title)
                if not match:
                    continue
                when, contents = match.groups()
                try:
                    stamp = datetime.fromisoformat(when).replace(tzinfo=CN_TZ)
                except ValueError:
                    continue
                if stamp > now:
                    continue
                if contents.startswith("[急跌踩踏 + 地量绝望] 两组尾盘条件均已满足"):
                    label = "双引擎 · 尾盘条件均已满足"
                elif contents.startswith(("[A股双提醒]", "[双引擎共振")):
                    label = "双引擎 · 同时提醒"
                else:
                    engine = next((n for n in ENGINES.values() if contents.startswith(f"[{n}] ")), None)
                    if not engine:
                        continue
                    reason = contents.split("] ", 1)[1].split(" · ", 1)[0]
                    if reason in safe_titles:
                        label = f"{engine} · {reason}"
                    elif re.fullmatch(r"(条件进度 [\d.]+%|[\d.]+% 恐慌确认)", reason):
                        label = f"{engine} · 条件进度提醒"
                    else:
                        label = f"{engine} · 状态提醒"
                return {"time": when, "label": label}
    return None


def _session_info(now: datetime, as_of: str | None, valid_count: int, interval: int) -> tuple[dict, dict]:
    day = now.date()
    today_open = is_session(day)
    clock = now.time()
    if today_open is None:
        return ({"state": "calendar_unknown", "label": "交易日历待更新"},
                {"state": "calendar_unknown", "label": "交易时段待核对"})
    if not today_open:
        state, label = "closed", "A 股休市"
    elif clock < time(9, 30):
        state, label = "preopen", "开盘前"
    elif time(11, 30) <= clock < time(13):
        state, label = "break", "午间休市"
    elif clock >= time(15):
        state, label = "closed", "已收盘"
    else:
        state, label = "trading", "交易中"
    session = {"state": state, "label": label}
    if not as_of:
        return session, {"state": "empty", "label": "等待首次采样"}
    sample = datetime.fromisoformat(as_of).replace(tzinfo=CN_TZ)
    expected_day = day if today_open and state != "preopen" else previous_session(day)
    if expected_day is None:
        return session, {"state": "calendar_unknown", "label": "交易日历待核对"}
    if state == "trading":
        expected_at = now
    else:
        end = time(11, 30) if state == "break" else time(15)
        expected_at = datetime.combine(expected_day, end, tzinfo=CN_TZ)
    max_lag = max(3 * interval, 3) * 60
    if sample.date() != expected_day or (expected_at - sample).total_seconds() > max_lag:
        return session, {"state": "stale", "label": "最近采样已滞后"}
    if valid_count < 2:
        label = "部分数据缺失" if valid_count else "核心数据缺失"
    else:
        label = "采样正常" if state == "trading" else "最近交易时段记录"
    return session, {"state": "live" if state == "trading" else "recorded", "label": label}


def _minute_scores(rows: list[dict], engine: str) -> dict:
    # Reuse the producer's legacy core-data checks. Use timestamps as unique observation keys.
    records = []
    for row in rows:
        valid = row.get(f"{engine}_valid")
        if not valid and row.get("degraded", "").lower() == "true":
            valid = False
        rec = dict(row, date=row["ts_cn"])
        if valid != "" and valid is not None:
            rec[f"{engine}_valid"] = valid
        else:
            rec.pop(f"{engine}_valid", None)
        if engine == "stampede":
            rec["total"] = row.get("stampede_score") or row.get("total")
        else:
            rec["despair_total"] = row.get("despair_score")
        records.append(rec)
    return _history_scores(pd.DataFrame(records), engine)


def workbook_path() -> Path:
    output = load_config()["output"]
    return HERE.parent / output["data_dir"] / output["excel_file"]


def _factors(row: dict) -> list[dict]:
    factors = []
    for key, label, multiplier, digits, unit, description in FACTORS:
        number = finite_value(row.get(key))
        value = round(number * multiplier, digits) if number is not None else None
        details = [description]
        if key == "new_low_pct" and number is not None:
            count = finite_value(row.get("new_low_sample_count"))
            start, end = _day(row.get("new_low_window_start")), _day(row.get("new_low_window_end"))
            if count is not None and count.is_integer() and count >= 1000 and start and end and start <= end:
                details.append(f"有效 {int(count)} 只，{start.isoformat()} 至 {end.isoformat()}（60 个交易日）")
            else:
                details.append("历史记录未注明有效样本数及区间，60 交易日口径未核实")
        elif key == "new_low_pct":
            details.append("本条采样缺少有效读数，样本数及起止日未知")
        if key == "im_basis_ann_pct" and row.get("im_contract"):
            details.append(row["im_contract"])
        stamp_key = {"im_basis_ann_pct": "im_observed_at", "rv20": "rv20_observed_date",
                     "zz1000_dd": "zz1000_observed_at", "hs300_dd": "hs300_observed_at"}.get(key)
        if key == "qvix" and value is not None:
            legs = [(finite_value(row.get(f"qvix_{leg}")), leg) for leg in ("50", "300")]
            leg = next((leg for quote, leg in legs if quote is not None and round(quote, digits) == value), None)
            if leg:
                details.append(f"{leg}ETF")
                stamp_key = f"qvix_{leg}_observed_at"
        if value is not None and stamp_key and row.get(stamp_key):
            details.append(row[stamp_key].replace("T", " ").removesuffix("+08:00"))
        factors.append({"key": key, "label": label, "value": value,
                        "value_text": f"{value:.{digits}f}{unit}" if value is not None else "—",
                        "detail": " · ".join(details)})
    return factors


def _vol_source(row: dict) -> str | None:
    if finite_value(row.get("qvix")) is not None:
        return "QVIX"
    if finite_value(row.get("rv20")) is not None:
        return "RV20"
    return None


def _factor_contributions(row: dict, engines: dict, cfg: dict) -> dict:
    """Reproduce the archived minute using the live scorers before exposing a decomposition."""
    metrics = {key: finite_value(row.get(key)) for key, *_ in FACTORS}
    labels = {"zz1000_dd": "中证 1000 回撤", "hs300_dd": "沪深 300 回撤",
              "qvix": "市场波动", "im_basis": "IM 期货贴水", "sse_pcr": "认沽认购比",
              "new_low_pct": "60 日新低占比", "erp": "股权风险溢价",
              "vol_drought": "成交量收缩", "deep_dd": "指数深度回撤", "low_vol": "低波动"}
    result = {}
    for engine, weights, score in (("stampede", cfg["weights"], compute_cn_panic_score),
                                   ("despair", cfg["despair_weights"], compute_cn_despair_score)):
        if not engines[engine]["valid"]:
            result[engine] = {"unavailable": "这次采样缺少有效评分。"}
            continue
        computed = score(metrics, weights)
        if not computed["critical_ok"] or abs(computed["total"] - engines[engine]["score"]) > 0.101:
            result[engine] = {"unavailable": "已存因子未能复现本次总分。"}
            continue
        active = {k: v for k, v in computed["breakdown"].items() if v["weight"] > 0}
        weight_sum = sum(v["weight"] for v in active.values() if v["score"] is not None)
        factors = []
        for key, v in active.items():
            value = v["score"]
            name = labels[key]
            if key in ("qvix", "low_vol"):
                source = ("RV20" if metrics["rv20"] is not None else "QVIX") if key == "low_vol" else computed["vol_source"]
                if value is not None:
                    name += f"（{source}）"
            pts = value * v["weight"] / weight_sum if value is not None else None
            factors.append(dict(key=key, label=name, points=round(pts, 2) if pts is not None else None))
        factors.sort(key=lambda f: (f["points"] is None, -(f["points"] or 0)))
        cap = None
        if computed.get("capped_not_bear"):
            cap = "回撤未到深跌门槛"
        elif computed.get("capped_mild_vol"):
            cap = "成交量分位未进入深度缩量区间"
        result[engine] = {"factors": factors, "total": engines[engine]["score"], "cap_reason": cap}
    return result


def _engine_payload(engine: str, row: dict, total: float | None, history: dict,
                    config: dict, sample_day: str, vol_source: str | None) -> dict:
    valid = total is not None
    raw_level = row.get(f"{engine}_level") or (row.get("level") if engine == "stampede" else None)
    level = raw_level if valid and raw_level in LEVELS else "UNKNOWN"
    progress_key = "panic_confidence" if engine == "stampede" else "despair_confidence"
    filters = config["confirm_filters" if engine == "stampede" else "despair_filters"]
    result = check_confirmation(engine, row, {"total": total, "critical_ok": valid}, history, filters, sample_day)
    labels = {"peak_score": "引擎总分", "duration": "连续达标时间", "zz1000_drawdown": "中证 1000 回撤",
              "qvix": vol_source or "波动率", "vol_drought": "成交量分位", "erp": "股权风险溢价"}
    conditions = []
    for key, gate in result.items():
        if key == "all_pass":
            continue
        value = gate["value"]
        required = gate["required"]
        if key == "duration":
            text = value + " 个交易日" if valid else "—"
            threshold = f"连续 {required} 个交易日"
        else:
            mult = 100 if key == "zz1000_drawdown" else 1
            unit = "" if key == "peak_score" else "%"
            op = "≤" if key == "vol_drought" else "≥"
            text = f"{value * mult:.4g}{unit}" if value is not None else "—"
            threshold = f"{op} {required * mult:g}{unit}"
        uncertain = not valid or value is None or bool(gate.get("pending"))
        status = "unknown" if uncertain else "pass" if gate["ok"] else "fail"
        conditions.append({"key": key, "label": labels[key], "value_text": text,
                           "required_text": threshold, "status": status,
                           "detail": gate.get("pending", "") if valid else "缺少有效引擎数据"})
    return {"label": ENGINES[engine], "level": level, "score": total, "valid": valid,
            "progress": finite_value(row.get(progress_key)) if valid else None,
            "all_pass": bool(valid and result["all_pass"]), "conditions": conditions}


def _rounds_payload(snapshot: dict) -> dict:
    public = {key: snapshot[key] for key in ("engines", "repair")}
    watches = snapshot.get("watches")
    if watches is None:
        # A reader from an older release may only expose the latest observation.
        return public
    active = []
    completed = []
    for window in watches:
        if window.get("status") == "watching" or window.get("data_pending"):
            active.append(window)
        elif window.get("status") in ("expired", "repaired"):
            completed.append(window)
    public["watches"] = sorted(active, key=lambda window: window["trigger_date"])
    public["last_completed_watch"] = max(
        completed,
        key=lambda window: (window.get("repair_date") or window.get("checked_through") or window["trigger_date"],
                            window["trigger_date"]),
        default=None,
    )
    return public


def get_cn_dashboard(data_dir: Path | None = None, now: datetime | None = None) -> dict:
    """Read local monitor output only; an API request never runs a collector or sends an alert."""
    cfg = load_config()
    output = cfg["output"]
    directory = data_dir if data_dir is not None else HERE.parent / output["data_dir"]
    now = (now or datetime.now(CN_TZ)).astimezone(CN_TZ)
    rows = _recent_session_rows(directory / output["intraday_file"], now)
    daily_path = directory / output["history_file"]
    daily = pd.read_csv(daily_path) if daily_path.is_file() and daily_path.stat().st_size else pd.DataFrame()
    row = rows[-1] if rows else {}
    day = row.get("market_date")
    as_of = row.get("ts_cn")
    minute_scores = {key: _minute_scores(rows, key) for key in ENGINES}
    daily_scores = {key: _history_scores(daily, key) for key in ENGINES}
    vol_source = _vol_source(row)
    engines = {key: _engine_payload(key, row, minute_scores[key].get(as_of), daily_scores[key], cfg, day or now.date().isoformat(), vol_source)
               for key in ENGINES}
    def points(scores, times):
        return [{"time": t, **{key: scores[key].get(t) for key in ENGINES}} for t in times]
    daily_dates = [d for d in sorted(daily_scores["stampede"].keys() | daily_scores["despair"].keys())
                   if (parsed := _day(d)) and parsed <= now.date() and is_session(parsed) is True]
    sources = {r["ts_cn"]: _vol_source(r) for r in rows}
    intraday_points = points(minute_scores, sources)
    for point in intraday_points:
        point["vol_source"] = sources[point["time"]]
    daily_points = points(daily_scores, daily_dates)
    for index, point in enumerate(daily_points):
        day_key = date.fromisoformat(point["time"])
        point["break_before"] = bool(index and previous_session(day_key) != date.fromisoformat(daily_dates[index - 1]))
    session, freshness = _session_info(now, as_of, sum(e["valid"] for e in engines.values()),
                                       int(cfg["monitor"]["intraday_interval_min"]))
    rounds = read_rounds(directory) if (directory / "cn_rounds.json").is_file() else None
    if rounds is not None:
        rounds = _rounds_payload(rounds)
    try:
        delivery = read_delivery_status(directory)
    except (OSError, sqlite3.Error):
        # Market readings and watch windows remain accessible during a receipt-store outage.
        delivery = {"unavailable": True}
    expected = last_close(now)
    try:
        deep_sentiment = get_cn_deep_sentiment(
            row,
            engines,
            intraday_rows=rows,
            data_dir=directory if data_dir is not None else None,
            now=now,
            allow_bg_refresh=(data_dir is None),
        )
    except Exception:
        log.exception("A 股深度情绪模块暂不可用")
        deep_sentiment = None

    return {"rounds": rounds, "candidate_repairs": read_candidate_repairs(directory, expected.isoformat() if expected else None),
            "delivery": delivery, "market": "CN", "timezone": str(CN_TZ), "as_of": as_of, "market_date": day,
            "session": session, "freshness": freshness, "thresholds": cfg["thresholds"], "engines": engines,
            "vol_source": vol_source, "factors": _factors(row), "contributions": _factor_contributions(row, engines, cfg),
            "deep_sentiment": deep_sentiment,
            "sandbox_inputs": {key: finite_value(row.get(key)) for key, *_ in FACTORS},
            "last_alert": _latest_alert(directory, now),
            "history": {"intraday": intraday_points,
                        "daily": daily_points},
            "downloads": {"excel": "/api/cn/download/excel" if (directory / output["excel_file"]).is_file() else None}}
