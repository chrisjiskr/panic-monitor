"""Store each US sample with its own inputs and serialize CLI/web writers."""
from __future__ import annotations

import csv
import fcntl
import io
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from src.score import compute_panic_score, finite_number
from src.us_sessions import ET, detect_us_session_mode

log = logging.getLogger(__name__)


@contextmanager
def atomic_output(path):
    """Publish a complete file under its final name and clean up after failures."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temp = Path(stream.name)
    try:
        yield temp
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def collect_sample(fetch, cfg, now):
    try:
        return fetch(drawdown_target=cfg.get("drawdown_target", "SPY"),
                     tech_drawdown_target=cfg.get("tech_drawdown_target", "SOXX"),
                     include_extended=True)
    except Exception:
        log.exception("美股采样失败")
        phase = detect_us_session_mode(now)
        return {"asof": now.isoformat(), "session_mode": phase, "is_extended": phase in ("premarket", "afterhours", "overnight"),
                "drawdown": {"symbol": cfg.get("drawdown_target", "SPY"), "market_date": now.date().isoformat()},
                "collection_failed": True}


def et_timestamp(value):
    stamp = pd.to_datetime(value, errors="coerce")
    if pd.isna(stamp):
        return pd.NaT
    if stamp.tzinfo is None:
        return stamp.tz_localize(ET, ambiguous=False, nonexistent="shift_forward")
    return stamp.tz_convert(ET)


def observation_time(metrics, fallback):
    stamp = et_timestamp(metrics.get("asof"))
    return fallback if pd.isna(stamp) else stamp.to_pydatetime()


def read_recent_rows(path, limit):
    """Rows written by this collector occupy one line (nested data is JSON-escaped)."""
    with path.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        header = stream.readline()
        start = stream.tell()
        end = stream.seek(0, os.SEEK_END)
        chunks = []
        lines = 0
        while end > start and lines <= limit:
            offset = max(start, end - 65536)
            stream.seek(offset)
            block = stream.read(end - offset)
            chunks.append(block)
            lines += block.count(b"\n")
            end = offset
    if not header:
        return pd.DataFrame()
    rows = b"".join(reversed(chunks)).splitlines(keepends=True)[-limit:]
    return pd.read_csv(io.BytesIO(header + b"".join(rows)))


def metrics_from_row(row):
    """New records contain the original inputs. Legacy rows only evidence their own columns."""
    packed = row.get("observation_json")
    if isinstance(packed, str) and packed:
        try:
            metrics = json.loads(packed)
            if isinstance(metrics, dict) and isinstance(metrics.get("drawdown"), dict):
                if not metrics["drawdown"].get("market_date"):
                    metrics["drawdown"]["market_date"] = row.get("market_date") or row.get("date")
                return metrics
        except ValueError:
            pass
    values = {k: finite_number(row.get(k)) for k in (
        "vix", "vix_prev", "vix_change_pct", "vix3m", "vix_term_ratio", "vvix", "hy_spread",
    )}
    if values["vix3m"] is None and values["vix"] is not None and (values["vix_term_ratio"] or 0) > 0:
        values["vix3m"] = round(values["vix"] / values["vix_term_ratio"], 2)
    market_date = row.get("market_date") or row.get("date") or row.get("Date")
    fg = finite_number(row.get("fear_greed"))
    tech = finite_number(row.get("tech_drawdown_pct"))
    values.update(
        asof=row.get("ts_local") if pd.notna(row.get("ts_local")) else market_date,
        drawdown={"symbol": "SPY", "drawdown_pct": finite_number(row.get("drawdown_pct")), "market_date": market_date},
        tech_drawdown={"symbol": "SOXX", "drawdown_pct": tech} if tech is not None else None,
        fear_greed={"score": fg} if fg is not None else None,
        hy_spread_20d_change=finite_number(row.get("hy_spread_20d_change", row.get("hy_chg20"))),
    )
    return values


def history_rating(row, weights, *, recorded=False):
    score = compute_panic_score(metrics_from_row(row), weights)
    valid = score["critical_ok"] and str(row.get("score_valid")).lower() not in {"false", "0", "0.0"}
    stored = finite_number(row.get("total")) if recorded else None
    return {
        "score_valid": valid,
        "total": (stored if stored is not None else score["total"]) if valid else None,
        "proxy_total": None if valid else score["proxy_total"],
        "weight_coverage": score["weight_coverage"],
    }


def _write_intraday(path, row):
    if path.exists() and path.stat().st_size:
        with path.open(newline="") as stream:
            cols = next(csv.reader(stream))
        added = [col for col in row if col not in cols]
        if not added:
            with path.open("a", newline="") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                csv.DictWriter(stream, fieldnames=cols).writerow(row)
            return
        # Migrate the header and preserve previously saved values verbatim.
        with atomic_output(path) as temp, path.open(newline="") as old, temp.open("w", newline="") as new:
            writer = csv.DictWriter(new, fieldnames=cols + added)
            writer.writeheader()
            writer.writerows(csv.DictReader(old))
            writer.writerow(row)
    else:
        with atomic_output(path) as temp, temp.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)


def _save_daily(path, record, has_missing):
    new = pd.DataFrame([record])
    if path.exists() and path.stat().st_size:
        old = pd.read_csv(path)
        same_date = old["date"].astype(str) == record["date"]
        if same_date.any():
            prev = old.loc[same_date].iloc[-1]
            if (pd.notna(prev.get("ts_et")) and et_timestamp(prev["ts_et"]) > et_timestamp(record["ts_et"])):
                return
            columns = ("vix", "vix_term_ratio", "vvix", "drawdown_pct", "tech_drawdown_pct", "hy_spread", "fear_greed")
            if has_missing and sum(pd.notna(prev.get(k)) for k in columns) > sum(pd.notna(record.get(k)) for k in columns):
                return
        new = pd.concat([old.loc[~same_date], new], ignore_index=True).sort_values("date")
    with atomic_output(path) as temp:
        new.to_csv(temp, index=False)


def persist_observation(directory, output, metrics, score, regime, raw_level, stable_level, confidence,
                        *, at, market_date, formal, force_excel, exporter):
    # Use the sample's completion time even if an earlier network request finished after a newer one.
    instant = observation_time(metrics, at)
    ts_et = instant.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")
    ts_local = instant.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    valid = bool(score["critical_ok"]) and score.get("total") is not None
    metrics = dict(metrics)
    metrics.setdefault("asof", instant.isoformat())
    # Python float NaN is a missing input; encode it as portable JSON null.
    def clean(obj):
        if isinstance(obj, dict):
            return {k: clean(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [clean(v) for v in obj]
        return finite_number(obj) if isinstance(obj, float) else obj

    td = metrics.get("tech_drawdown") or {}
    fg = metrics.get("fear_greed") or {}
    common = {
        "ts_et": ts_et, "ts_local": ts_local, "total": score["total"] if valid else None,
        "score_valid": valid, "proxy_total": None if valid else score["proxy_total"],
        "weight_coverage": score["weight_coverage"], "regime": regime.get("summary") if valid else None,
        "vix": metrics.get("vix"), "vix_change_pct": metrics.get("vix_change_pct"), "vix3m": metrics.get("vix3m"),
        "vix_term_ratio": metrics.get("vix_term_ratio"), "vvix": metrics.get("vvix"),
        "drawdown_pct": (metrics.get("drawdown") or {}).get("drawdown_pct"),
        "tech_drawdown_pct": td.get("drawdown_pct"), "hy_spread": metrics.get("hy_spread"),
        "hy_spread_20d_change": metrics.get("hy_spread_20d_change"), "fear_greed": fg.get("score"),
        "observation_json": json.dumps(clean(metrics), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
    }
    daily = {"date": market_date, **common, "level": raw_level, "buy_confidence": confidence}
    intraday = {"market_date": market_date, **common, "level": stable_level if valid else "UNKNOWN",
                "panic_confidence": confidence if valid else None,
                "degraded": bool(score["missing"]), "binary_prob": regime.get("binary_summary") if valid else None}
    for level in ("calm", "warning", "panic", "extreme"):
        intraday[level + "_pct"] = regime.get(level) if valid else None
    points = {"vix": "vix_pts", "vix_term": "vix_term_pts", "drawdown": "spy_dd_pts",
              "tech_drawdown": "soxx_dd_pts", "vvix": "vvix_pts", "hy_spread": "hy_pts", "fear_greed": "fg_pts"}
    for key, column in points.items():
        intraday[column] = (regime.get("contributions", {}).get(key) or {}).get("weighted_points") if valid else None

    directory.mkdir(parents=True, exist_ok=True)
    daily_path = directory / output["history_file"]
    intraday_path = directory / output.get("intraday_file", "intraday_scores.csv")
    excel_path = directory / output.get("excel_file", "panic_monitor.xlsx")
    with (directory / ".us_observations.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _write_intraday(intraday_path, intraday)
        if valid and formal and market_date == at.astimezone(ET).date().isoformat():
            _save_daily(daily_path, daily, has_missing=bool(score["missing"]))
        if force_excel or not excel_path.exists() or time.time() - excel_path.stat().st_mtime >= 600:
            try:
                if exporter(excel_path, daily_csv=daily_path, intraday_csv=intraday_path) is False:
                    return "Excel 导出失败"
            except Exception:
                log.exception("美股 Excel 导出失败")
                return "Excel 导出失败"
    return None
