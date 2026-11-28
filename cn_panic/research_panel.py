"""已核验的 A 股信号日和正式收盘价，仅用于历史复盘。"""
from __future__ import annotations

import csv
import gzip
import logging
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from cn_panic.confirmation import finite_value, session_dates

ARCHIVE = Path(__file__).with_name("research_data")
FILES = ("verified_daily.csv.gz", "verified_events.csv", "verified_watches.csv")
ASSETS = ("hs300", "zz1000")
HORIZONS = (5, 20, 60)
CN = ZoneInfo("Asia/Shanghai")

GROUPS = {
    "stampede": ("急跌首次警戒", "每轮急跌首次达到警戒或更高等级的收盘日，同轮后续升级仅计入原轮。历史急跌使用四项可回溯因子。"),
    "despair": ("地量全确认", "以每个独立地量观察窗的开启日为起点。同一风险轮再次满足独立开窗条件时计为新样本。"),
    "repair": ("价格修复", "观察期内两项指数首次同时站上各自 20 日均线、前一交易日至少一项未站上。同日多个窗口合并一次。"),
}


def _iso(text):
    return date.fromisoformat(text).isoformat()


def _source_version(directory):
    version = []
    for name in FILES:
        stat = (directory / name).stat()
        version.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(version)


def _read_archive(directory):
    quotes = {}
    with gzip.open(directory / FILES[0], "rt", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            day = _iso(row["date"])
            if day in quotes:
                raise ValueError("正式收盘档含重复交易日")
            values = {}
            for asset in ASSETS:
                price = finite_value(row[asset])
                values[asset] = price if price is not None and price > 0 else None
            quotes[day] = values
    if not quotes:
        raise ValueError("正式收盘档为空")

    # The event ledger contains risk upgrades. The window ledger also includes
    # the independent watches that open again within an existing risk round.
    signals = {key: {} for key in GROUPS}
    repair_rounds = {}
    with (directory / FILES[1]).open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            day, start = _iso(row["date"]), _iso(row["round_start"])
            if start > day:
                raise ValueError("风险轮起点晚于提醒日期")
            if row["engine"] == "stampede" and day == start:
                stages = {row["kind"], *row["stages"].split(",")}
                if stages.intersection({"WARNING", "PANIC", "EXTREME"}):
                    signals["stampede"][day] = (start, [])
            if row["engine"] == "repair" and row["kind"] == "repaired":
                repair_rounds.setdefault(day, set()).add(start)

    triggers = defaultdict(set)
    with (directory / FILES[2]).open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            day, start = _iso(row["trigger_date"]), _iso(row["round_start"])
            if start > day:
                raise ValueError("风险轮起点晚于观察窗的开启日")
            signals["despair"][day] = (start, [day])
            if row["repair_date"]:
                repair = _iso(row["repair_date"])
                if repair <= day:
                    raise ValueError("修复日期必须晚于观察窗的开启日")
                triggers[repair].add(day)
    if triggers.keys() != repair_rounds.keys():
        raise ValueError("修复提醒与已核验观察窗的日期不一致")
    for day, starts in repair_rounds.items():
        signals["repair"][day] = (next(iter(starts)) if len(starts) == 1 else None, sorted(triggers[day]))
    return quotes, signals


def _blank_samples():
    return {asset: {str(n): [] for n in HORIZONS} for asset in ASSETS}


def _summaries(samples):
    result = {}
    for asset, horizons in samples.items():
        result[asset] = {}
        for horizon, rows in horizons.items():
            returns = [r for r, _ in rows]
            result[asset][horizon] = {
                "n": len(rows),
                "win_rate_pct": round(100 * sum(r > 0 for r in returns) / len(rows), 3) if rows else None,
                "median_return_pct": round(median(returns), 3) if rows else None,
                "median_adverse_pct": round(median(a for _, a in rows), 3) if rows else None,
            }
    return result


def _path(prices, start):
    base = prices[start]
    if base is None:
        return [None] * min(len(prices) - start, HORIZONS[-1] + 1)
    return [100 * (p / base - 1) if p is not None else None for p in prices[start:start + HORIZONS[-1] + 1]]


def _periods(path):
    """A complete period requires the full path of official closes, including t=0."""
    result = {}
    for n in HORIZONS:
        if len(path) <= n:
            result[str(n)] = ("immature", None)
        elif any(p is None for p in path[:n + 1]):
            result[str(n)] = ("missing", None)
        else:
            result[str(n)] = ("complete", (path[n], min(path[:n + 1])))
    return result


@lru_cache(maxsize=8)
def _panel(directory, version, cutoff):
    # The archive fingerprint invalidates closed-day results when a new audited
    # bundle replaces files. Price refreshes elsewhere have no effect here.
    quotes, signals = _read_archive(directory)
    dates = sorted(quotes)
    stop = bisect_right(dates, cutoff)
    start = dates[0] if stop else None
    through = dates[stop - 1] if stop else None
    days = []
    if through:
        calendar = session_dates(date.fromisoformat(start), date.fromisoformat(through))
        if calendar is None:
            raise ValueError("交易日历未覆盖正式收盘档")
        days = [d.isoformat() for d in calendar]
        if set(dates[:stop]).difference(days):
            raise ValueError("正式收盘档含非交易日")
    values = {asset: [quotes.get(day, {}).get(asset) for day in days] for asset in ASSETS}
    all_samples = _blank_samples()
    group_samples = {key: _blank_samples() for key in GROUPS}
    cases = {key: [] for key in GROUPS}
    for i, day in enumerate(days):
        matched = [key for key, items in signals.items() if day in items]
        paths = {}
        outcomes = {}
        coverage = {}
        for asset in ASSETS:
            path = _path(values[asset], i)
            periods = _periods(path)
            for horizon, (_, pair) in periods.items():
                if pair is not None:
                    all_samples[asset][horizon].append(pair)
                    for key in matched:
                        group_samples[key][asset][horizon].append(pair)
            if matched:
                paths[asset] = [round(p, 3) if p is not None else None for p in path]
                coverage[asset] = {h: flag for h, (flag, _) in periods.items()}
                outcomes[asset] = {
                    h: {"return_pct": round(pair[0], 3), "adverse_pct": round(pair[1], 3),
                        "up": pair[0] > 0, "end_date": days[i + int(h)]} if pair is not None else None
                    for h, (_, pair) in periods.items()
                }
        for key in matched:
            risk_start, anchors = signals[key][day]
            cases[key].append({"date": day, "round_start": risk_start, "trigger_dates": anchors,
                               "paths": paths, "outcomes": outcomes, "coverage": coverage})
    groups = {
        key: {"label": label, "definition": definition, "events": cases[key][::-1],
              "stats": _summaries(group_samples[key])}
        for key, (label, definition) in GROUPS.items()
    }
    return {"start_date": start, "through_date": through, "as_of": cutoff,
            "horizons": list(HORIZONS), "groups": groups, "baseline": _summaries(all_samples)}


def read_research_panel(as_of=None, *, directory=None):
    """Historical view as of a Shanghai calendar date, using only audited files."""
    if as_of is None:
        as_of = datetime.now(CN).date()
    elif isinstance(as_of, datetime):
        as_of = as_of.astimezone(CN).date() if as_of.tzinfo else as_of.date()
    if isinstance(as_of, date):
        as_of = as_of.isoformat()
    source = Path(directory) if directory is not None else ARCHIVE
    try:
        return _panel(source, _source_version(source), _iso(as_of))
    except (OSError, EOFError, KeyError, ValueError, TypeError, csv.Error) as exc:
        logging.getLogger(__name__).warning("A 股历史复盘档待核验：%s", exc)
        return {"unavailable": True}
