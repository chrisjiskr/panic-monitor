"""候选修复的当日依据与次日开盘起的持有期表现，只读取已完成的本地行情。"""
from __future__ import annotations

import csv
import gzip
import logging
from datetime import date
from functools import lru_cache
from math import isclose

from cn_panic.candidate_repairs import SLOPE_DAYS
from cn_panic.confirmation import finite_value, session_dates
from cn_panic.rounds import ASSETS, WATCH_SESSIONS

LOG = logging.getLogger(__name__)
HORIZONS = (20, 60)
LOSS_THRESHOLD = -5.0


def _price(raw):
    value = finite_value(raw)
    if isinstance(raw, bool) or value is None or value <= 0:
        return None
    return value


@lru_cache(maxsize=4)
def _archived_ranges(signature):
    path, modified, *_ = signature
    if modified is None:
        return {}
    try:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as stream:
            return {
                row["date"]: {
                    asset: {k: _price(row.get(f"{asset}_{k}")) for k in ("open", "low")}
                    for asset in ASSETS
                }
                for row in csv.DictReader(stream)
            }
    except (OSError, EOFError, ValueError, KeyError, csv.Error) as error:
        LOG.warning("候选修复开盘和最低价归档暂不可用 (%s)", type(error).__name__)
        return {}


def load_ranges(signature, journal):
    # Copy changed rows so a different as-of or revision can reuse the pristine archive.
    merged = _archived_ranges(signature).copy()
    updates = journal.get("review_ranges")
    if not isinstance(updates, dict):
        return merged
    for day, update in updates.items():
        if not isinstance(update, dict):
            continue
        row = dict(merged.get(day, {}))
        for asset in ASSETS:
            raw = update.get(asset)
            if isinstance(raw, dict):
                fields = {k: value for k in ("open", "low") if (value := _price(raw.get(k))) is not None}
                row[asset] = {**row.get(asset, {}), **fields}
        merged[day] = row
    return merged


def _return(price, opening):
    return (price - opening) / opening * 100 if price is not None and opening is not None else None


def _deepest(days, path):
    if not path or None in path:
        return None
    lowest = min(path)
    return {"pct": min(0.0, lowest), "date": days[path.index(lowest)] if lowest < 0 else None}


def _hit(value):
    return value is not None and (
        value <= LOSS_THRESHOLD or isclose(value, LOSS_THRESHOLD, rel_tol=0, abs_tol=1e-11)
    )


def _outcome(days, horizon, quotes, ranges, opening):
    sessions = days[:horizon]
    result = dict(sessions=len(sessions), end_date=None, assets={}, equal_weight=None, breaches={})
    if len(sessions) < horizon:
        return result
    result["end_date"] = sessions[-1]
    paths = []
    for asset in ASSETS:
        daily, lows = [], []
        for day in sessions:
            bar = ranges.get(day, {}).get(asset, {})
            close = quotes.get(day, {}).get(asset, {}).get("close")
            low = _price(bar.get("low"))
            if low is not None and any(v is not None and low > v for v in (close, _price(bar.get("open")))):
                low = None
            daily.append(_return(close, opening[asset]))
            lows.append(_return(low, opening[asset]))
        paths.append(daily)
        result["assets"][asset] = {
            "return_pct": daily[-1],
            "close_low": _deepest(sessions, daily),
            "intraday_low": _deepest(sessions, lows),
        }
        first_breach = next((d for d, v in zip(sessions, daily) if _hit(v)), None)
        if first_breach:
            result["breaches"][asset] = first_breach
    # Fixed initial weights. A basket low requires both prices at the same instant.
    basket = [(a+b)/2 if a is not None and b is not None else None for a, b in zip(*paths)]
    result["equal_weight"] = {"return_pct": basket[-1], "close_low": _deepest(sessions, basket)}
    return result


def _classification(short):
    if short["end_date"] is None:
        return "immature"
    if short["breaches"]:
        return "false_bottom"
    if all(v["close_low"] is not None for v in short["assets"].values()):
        return "no_breach"
    return "missing"


def _joint(point):
    pairs = [point.get(asset, {}) for asset in ASSETS]
    if any(p.get("close") is None or p.get("ma20") is None for p in pairs):
        return None
    return all(p["close"] > p["ma20"] for p in pairs)


def _stable_cross(days, quotes, start, end):
    # The last uninterrupted joint crossing since this warning armed the stable path.
    for i in range(end, start, -1):
        if _joint(quotes.get(days[i], {})) is not True:
            break
        if _joint(quotes.get(days[i-1], {})) is False:
            return days[i]
    return None


def _evidence(days, i, quotes):
    current = quotes.get(days[i], {})
    previous = quotes.get(days[i-1], {}) if i else {}
    past = quotes.get(days[i-SLOPE_DAYS], {}) if i >= SLOPE_DAYS else {}
    result = {}
    for asset in ASSETS:
        pair = current.get(asset, {})
        prior = previous.get(asset, {})
        above = None
        if prior.get("close") is not None and prior.get("ma20") is not None:
            above = prior["close"] > prior["ma20"]
        result[asset] = {
            "close": pair.get("close"), "ma20": pair.get("ma20"), "previous_above": above,
            "ma_change_pct": _return(pair.get("ma20"), past.get(asset, {}).get("ma20")),
        }
    return result


def review_marks(points, marks, ranges, watches, cutoff):
    if not points or not marks:
        return []
    # Missing sessions must occupy a slot rather than lengthening a 20/60-day horizon.
    calendar = session_dates(date.fromisoformat(points[0]["date"]), date.fromisoformat(cutoff)) or []
    days = [d.isoformat() for d in calendar]
    index = {day: i for i, day in enumerate(days)}
    quotes = {p["date"]: p for p in points}
    reviews = []
    for mark in marks:
        day = mark["date"]
        if day not in index:
            continue
        i = index[day]
        following = days[i+1:i+1+max(HORIZONS)]
        entry = following[0] if following else None
        opening = {a: _price(ranges.get(entry, {}).get(a, {}).get("open")) for a in ASSETS}
        outcomes = {str(h): _outcome(following, h, quotes, ranges, opening) for h in HORIZONS}
        reasons = []
        for r in mark["rounds"]:
            start = index.get(r["round_start"])
            cross = None
            if start is not None and r["via"] in ("stable", "both"):
                cross = _stable_cross(days, quotes, start, i)
            reasons.append({**r, "wait": i-start if start is not None else None, "cross_date": cross})
        triggers = sorted({
            w["trigger_date"] for w in watches if isinstance(w, dict)
            and w.get("status") == "repaired" and not w.get("data_pending") and w.get("repair_date") == day
            and w.get("trigger_date") in index and 0 < i-index[w["trigger_date"]] <= WATCH_SESSIONS
        })
        reviews.append({
            "date": day, "origin": mark["origin"], "classification": _classification(outcomes["20"]),
            "entry_date": entry, "opening": opening, "previous_date": days[i-1] if i else None,
            "evidence": _evidence(days, i, quotes), "rounds": reasons,
            "formal_windows": [{"date": t, "elapsed": i-index[t]} for t in triggers], "outcomes": outcomes,
        })
    return reviews
