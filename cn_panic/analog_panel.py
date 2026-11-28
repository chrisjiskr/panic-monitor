"""A-share historical analogs. Rank on observable factors; join subsequent outcomes afterwards."""
from __future__ import annotations

import csv
import gzip
import logging
from bisect import bisect_left, bisect_right
from datetime import date, datetime, time
from functools import lru_cache
from math import sqrt
from statistics import pstdev
from pathlib import Path

from cn_panic.confirmation import finite_value, is_session, previous_session, session_dates
from cn_panic.market_panel import _journal, _signature
from cn_panic.research_panel import ARCHIVE, ASSETS, CN, FILES, _source_version
from cn_panic.rounds import WATCH_SESSIONS
from cn_panic.web_dashboard import _recent_session_rows, _session_info

FEATURES = ("hs300_dd", "zz1000_dd", "rv20", "vol_drought_pctile", "erp")
WEIGHTS = (0.125, 0.125, 0.25, 0.25, 0.25)
HORIZON = WATCH_SESSIONS
LIMIT = 5


def _factors(row):
    if not isinstance(row, dict):
        return None
    values = tuple(finite_value(row.get(k)) for k in FEATURES)
    if any(v is None for v in values):
        return None
    hs, zz, rv, volume, erp = values
    if not (-1 < hs <= 0 and -1 < zz <= 0 and rv >= 0 and 0 <= volume <= 100):
        return None
    return (hs * 100, zz * 100, rv, volume, erp)


def _history_features(row, quotes):
    values = dict(row)
    for a in ASSETS:
        high = finite_value(row[a + "_peak"])
        values[a + "_dd"] = quotes[a] / high - 1 if quotes[a] and high and high > 0 else None
    pe, rate = finite_value(row["hs300_pe"]), finite_value(row["cn10y"])
    values["erp"] = round(100 / pe - rate, 2) if pe and pe > 0 and rate is not None else None
    return _factors(values)


@lru_cache(maxsize=4)
def _archive(directory, version):
    prices, features = {}, {}
    with gzip.open(directory / FILES[0], "rt", encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            day = row["date"]
            if day in prices or is_session(date.fromisoformat(day)) is not True:
                raise ValueError("invalid historical date")
            prices[day] = {a: p if (p := finite_value(row[a])) is not None and p > 0 else None for a in ASSETS}
            features[day] = _history_features(row, prices[day])
    with (directory / FILES[2]).open(encoding="utf-8-sig", newline="") as stream:
        watches = list(csv.DictReader(stream))
    with (directory / FILES[1]).open(encoding="utf-8-sig", newline="") as stream:
        repairs = sorted({r["date"] for r in csv.DictReader(stream) if r["engine"] == "repair" and r["kind"] == "repaired"})
    if not prices or set(repairs) != {w["repair_date"] for w in watches if w["repair_date"]}:
        raise ValueError("inconsistent verified history")
    days = [d.isoformat() for d in session_dates(date.fromisoformat(min(prices)), date.fromisoformat(max(prices)))]
    return days, prices, features, watches, _watch_index(days, watches), repairs


def _pending(watch):
    return str(watch.get("data_pending", False)).lower() == "true"


def _watch_index(days, watches):
    positions = {day: i for i, day in enumerate(days)}
    open_on = {}
    for w in watches:
        trigger = positions[w["trigger_date"]]
        # At the close the window is open from its trigger until the first cross or expiry.
        stop = min(trigger + HORIZON, len(days))
        if w["repair_date"]:
            stop = min(stop, bisect_left(days, w["repair_date"]))
        if _pending(w):
            stop = min(stop, bisect_right(days, w.get("checked_through") or w["trigger_date"]))
        for i in range(trigger, stop):
            open_on.setdefault(days[i], []).append(w)
    return open_on


def _extend_archive(archive, journal, state, cutoff):
    """Append contiguous verified EOD sessions. Minute snapshots never enter the comparison pool."""
    days, prices, features, watches, _, _ = archive
    final = (state.get("engines", {}).get("despair") or {}).get("final_date")
    records = state.get("watches")
    if not isinstance(records, list) or not final:
        return archive
    end = min(cutoff, str(final))
    if end <= days[-1]:
        return archive
    sessions = session_dates(date.fromisoformat(days[-1]), date.fromisoformat(end))
    extra_features, extra_prices = {}, {}
    for session in (sessions or [])[1:]:
        key = session.isoformat()
        row = (journal.get("rows") or {}).get(key) or {}
        fs = _factors((journal.get("inputs") or {}).get(key))
        close = (journal.get("closes") or {}).get(key) or {}
        pair = {a: finite_value(close.get(a)) for a in ASSETS}
        if (not fs or not row.get("final") or not (row.get("despair") or {}).get("valid")
                or not all(p and p > 0 for p in pair.values())):
            break
        extra_features[key], extra_prices[key] = fs, pair
    if not extra_features:
        return archive
    new_days = [*days, *extra_features]
    by_trigger = {w["trigger_date"]: w for w in watches}
    # Completed archive cases remain frozen. Carry forward open cases and newly verified windows.
    for w in records:
        trigger = w["trigger_date"]
        old = by_trigger.get(trigger)
        if trigger <= new_days[-1] and (trigger > days[-1] or (old and old["status"] == "watching")):
            by_trigger[trigger] = w
    merged = list(by_trigger.values())
    repairs = sorted({w["repair_date"] for w in merged if w.get("repair_date") and w["repair_date"] <= new_days[-1]})
    return new_days, {**prices, **extra_prices}, {**features, **extra_features}, merged, _watch_index(new_days, merged), repairs



def _reference(directory, now, days, features):
    current = now.date()
    closed = current if is_session(current) and now.time() >= time(15) else previous_session(current)
    if closed is None:
        return None
    end = closed.isoformat()
    inputs = _journal(_signature(directory / "cn_close_backfill.json")).get("inputs", {})
    if not isinstance(inputs, dict):
        inputs = {}
    saved = {day: value for day, row in inputs.items() if day <= end and (value := _factors(row)) and is_session(date.fromisoformat(day))}
    last_archived = next((d for d in reversed(days) if d <= end and features.get(d)), None)
    latest = max((*saved, last_archived or ""), default="")
    clock = now.time()
    if is_session(current) and time(9, 30) <= clock <= time(15, 5) and latest != current.isoformat():
        rows = _recent_session_rows(directory / "cn_intraday_scores.csv", now)
        if rows:
            row = rows[-1]
            health = _session_info(now, row["ts_cn"], 2, 1)[1]["state"]
            sample = _factors(row)
            if (row["market_date"] == current.isoformat() and health in ("live", "recorded")
                    and sample and all(row.get(k, "").lower() == "true" for k in ("stampede_valid", "despair_valid"))):
                return dict(date=row["market_date"], stamp=row["ts_cn"], kind="minute", values=sample)
    if latest:
        return dict(date=latest, stamp=latest, kind="close", values=saved.get(latest) or features[latest])
    return None


def _current_windows(directory, target, archived):
    state = _journal(_signature(directory / "cn_rounds.json"))
    records = state.get("watches")
    if not isinstance(records, list):
        records = archived
    starts = set()
    for w in records:
        if not isinstance(w, dict) or not w.get("trigger_date") or not w.get("round_start"):
            continue
        trigger = w["trigger_date"]
        if trigger > target or (w.get("repair_date") and w["repair_date"] <= target):
            continue
        span = session_dates(date.fromisoformat(trigger), date.fromisoformat(target))
        if span and len(span) <= HORIZON:
            starts.add(w["round_start"])
    return starts


def _rank(candidates, reference, features, scale, positions, open_on, watched_only):
    distances = []
    for day in candidates:
        if watched_only and day not in open_on:
            continue
        distance = sqrt(sum(w * ((v - q) / sd) ** 2 for v, q, sd, w in
                            zip(features[day], reference, scale, WEIGHTS)))
        distances.append((distance, day))
    picks, used_rounds = [], set()
    for distance, day in sorted(distances):
        episodes = {w["round_start"] for w in open_on.get(day, ())}
        if episodes & used_rounds or any(abs(positions[day] - positions[other]) <= HORIZON for _, other in picks):
            continue
        picks.append((distance, day))
        used_rounds.update(episodes)
        if len(picks) == LIMIT:
            break
    return picks, len(distances)


def _loss(path, n):
    sample = path[:n+1]
    if len(sample) != n+1 or any(value is None for value in sample):
        return None
    worst = min(sample)
    return {"pct": round(worst, 6), "offset": sample.index(worst)}


def _outcome(day, distance, watched_only, archive, positions, cutoff):
    days, prices, features, _, open_on, repairs = archive
    i = positions[day]
    future = days[i:min(i+HORIZON+1, bisect_right(days, cutoff))]
    windows = open_on.get(day, [])
    if watched_only:
        limit = max(positions[w["trigger_date"]] + HORIZON - i for w in windows)
        relevant = sorted({w["repair_date"] for w in windows if w["repair_date"]})
    else:
        limit = HORIZON
        relevant = repairs
    repair = next((d for d in relevant if day <= d <= future[-1] and positions[d] - i <= limit), None)
    wait = positions[repair] - i if repair else None
    status = "repaired" if repair else "no_repair"
    if not repair and not watched_only:
        # Missing checks in an overlapping watch make a negative outcome inconclusive.
        for w in archive[3]:
            if not _pending(w):
                continue
            trigger = positions[w["trigger_date"]]
            checked = positions.get(w.get("checked_through"), trigger)
            if max(i, checked + 1) <= min(i + limit, trigger + HORIZON):
                status = "incomplete"
                break
    if not repair and (len(future) <= limit or
            (watched_only and any(_pending(w) or w["status"] == "watching" for w in windows))):
        status = "incomplete"
    paths, losses, before_repair = {}, {}, {}
    for asset in ASSETS:
        base = prices.get(day, {}).get(asset)
        path = []
        for d in future:
            p = prices.get(d, {}).get(asset)
            path.append(100 * (p / base - 1) if p and base else None)
        paths[asset] = [round(v, 3) if v is not None else None for v in path]
        losses[asset] = _loss(path, HORIZON)
        before_repair[asset] = _loss(path, wait) if wait is not None else None
    return {"date": day, "distance": round(distance, 4), "factors": features[day],
            "round_starts": sorted({w["round_start"] for w in windows}),
            "triggers": [w["trigger_date"] for w in windows], "dates": future, "paths": paths,
            "losses": losses, "before_repair": before_repair, "repair_date": repair,
            "wait": wait, "limit": limit, "status": status}


def get_cn_analogs(data_dir, now=None, *, archive_dir=ARCHIVE):
    now = now or datetime.now(CN)
    now = now.astimezone(CN) if now.tzinfo else now.replace(tzinfo=CN)
    directory = Path(data_dir)
    try:
        archive = _archive(archive_dir, _source_version(archive_dir))
        days, _, features, _, _, _ = archive
        ref = _reference(directory, now, days, features)
        if not ref:
            return {"reason": "缺少可核验的完整五因子截面。"}
        target = ref["date"]
        journal = _journal(_signature(directory / "cn_close_backfill.json"))
        state = _journal(_signature(directory / "cn_rounds.json"))
        archive = _extend_archive(archive, journal, state, target)
        days, _, features, watches, open_on, _ = archive
        current = _current_windows(directory, target, watches)
        end = date.fromisoformat(target)
        for _ in range(HORIZON + 1):
            end = previous_session(end) if end else None
        candidates = [day for day in days[:-HORIZON] if end and day <= end.isoformat() and features.get(day)
                      and (not current or day < min(current))]
        metadata = dict(reference=ref, current_rounds=sorted(current), archive_start=days[0],
                        archive_end=min(days[-1], target), default="watch" if current else "all")
        if len(candidates) < 50:
            return {**metadata, "reason": "可用历史不足 50 个交易日。"}
        scale = [pstdev(features[d][j] for d in candidates) for j in range(len(FEATURES))]
        if min(scale) <= 0:
            return {**metadata, "reason": "历史因子缺少变化，无法核算距离。"}
        positions = {d: i for i, d in enumerate(days)}
        groups = {}
        for mode in ("watch", "all"):
            watched = mode == "watch"
            selection, n = _rank(candidates, ref["values"], features, scale, positions, open_on, watched)
            groups[mode] = {"n": n,
                            "matches": [_outcome(day, dist, watched, archive, positions, target)
                                        for dist, day in selection]}
        groups["watch"]["round_count"] = len({w["round_start"] for d in candidates for w in open_on.get(d, ())})
        return {**metadata, "groups": groups}
    except (OSError, KeyError, ValueError, TypeError, AttributeError, EOFError, csv.Error) as error:
        logging.getLogger(__name__).warning("A 股相似行情数据待核验：%s", error)
        return {"reason": "历史或当前数据待核验。"}
