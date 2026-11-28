"""地量候选修复的站内记录。只读取正式日线、收盘等级和正式观察窗。"""
from __future__ import annotations

import csv
import fcntl
import gzip
import json
import logging
from collections import defaultdict
from datetime import date
from math import fsum
from pathlib import Path

from cn_panic.confirmation import finite_value, session_dates
from cn_panic.round_history import JOURNAL, _atomic
from cn_panic.rounds import ASSETS, FILE as ROUND_FILE, LEVELS, RESET_SESSIONS, WATCH_SESSIONS

ARCHIVE = Path(__file__).with_name("research_data")
FILE = "cn_candidate_repairs.json"
VERSION = 1
MA_DAYS = 20
SLOPE_DAYS = 5
LOG = logging.getLogger(__name__)


def _csv(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _inputs(archive, journal_path, round_path):
    prices = {r["date"]: {a: r[a] for a in ASSETS} for r in _csv(archive / "verified_daily.csv.gz")}
    levels = {r["date"]: r["level"] for r in _csv(archive / "verified_despair_levels.csv.gz")}
    archived_watches = _csv(archive / "verified_watches.csv")
    watches = {w["trigger_date"]: {**w, "data_pending": w["data_pending"].lower() == "true"} for w in archived_watches}

    rounds = json.loads(round_path.read_text(encoding="utf-8"))
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    # A recalculated official gate can remove a seeded watch. The live book wins.
    for day in rounds.get("gate_history", {}).get("days", {}):
        watches.pop(day, None)
    watches.update({w["trigger_date"]: w for w in rounds["watches"]})
    for day, obs in journal["rows"].items():
        b = obs.get("despair") or {}
        if obs.get("final") is True and obs.get("date") == day:
            levels[day] = b.get("level") if b.get("valid") is True else None
    for day in journal.get("missing", {}):
        if day not in journal["rows"] and day not in levels:
            levels[day] = None
    for source in (rounds.get("window_closes", {}), journal["closes"]):
        for day, quote in source.items():
            row = prices.setdefault(day, {})
            for asset in ASSETS:
                v = finite_value(quote.get(asset))
                if v is not None and v > 0 and not isinstance(quote.get(asset), bool):
                    row[asset] = v
    return levels, prices, watches.values()


def _signals(prices):
    means = []
    above = []
    for i in range(len(prices)):
        averages = None
        if i >= MA_DAYS - 1:
            period = prices[i + 1 - MA_DAYS:i + 1]
            if all(p is not None for p in period):
                averages = tuple(fsum(p[a] for p in period) / MA_DAYS for a in range(len(ASSETS)))
        means.append(averages)
        above.append(all(p > m for p, m in zip(prices[i], averages)) if averages else None)
    return means, above


def _stable_path(start, end, means, above):
    """A cross must occur inside the window. A later loss of either MA disarms it."""
    armed = False
    for i in range(start + 1, end + 1):
        if above[i] is False:
            armed = False
            continue
        if above[i] is None or above[i-1] is None:
            return None, i
        if not above[i-1]:
            armed = True
        if armed:
            older = means[i-SLOPE_DAYS] if i >= SLOPE_DAYS else None
            if older is None:
                return None, i
            if all(now >= prev for now, prev in zip(means[i], older)):
                return i, None
    return None, None


def _risk_cycles(days, levels):
    starts, owners = set(), {}
    current = None
    quiet = 0
    for day in days:
        level = levels.get(day)
        if level not in LEVELS:
            quiet = 0
        elif level == "CALM":
            quiet += 1
            if quiet >= RESET_SESSIONS:
                current = None
        else:
            quiet = 0
            if current is None:
                current = day
                starts.add(day)
        if current is not None:
            owners[day] = current
    return starts, owners, current


def evaluate(levels, quotes, watches, cutoff):
    """Replay all affected cycles from durable inputs. One row identity is the risk start."""
    first = min((*levels, *quotes), default=cutoff)
    calendar = session_dates(date.fromisoformat(first), date.fromisoformat(cutoff))
    if calendar is None:
        raise ValueError("候选修复交易日历未覆盖所需区间")
    days = [d.isoformat() for d in calendar]
    index = {day: i for i, day in enumerate(days)}
    prices = []
    for day in days:
        quote = quotes.get(day, {})
        pair = tuple(finite_value(quote.get(asset)) for asset in ASSETS)
        prices.append(pair if all(v is not None and v > 0 for v in pair) else None)
    means, above = _signals(prices)
    starts, owners, active = _risk_cycles(days, levels)
    by_round = defaultdict(list)
    for watch in watches:
        trigger = watch["trigger_date"]
        if trigger not in index:
            continue
        owner = owners.get(trigger) or watch.get("round_start")
        if owner in index and owner <= trigger:
            by_round[owner].append(watch)
    result = []
    for start in sorted(starts | by_round.keys()):
        pos = index[start]
        elapsed = min(len(days)-1-pos, WATCH_SESSIONS)
        ordinary = start in starts
        stable, gap = _stable_path(pos, pos + elapsed, means, above) if ordinary else (None, None)
        stable_day = days[stable] if stable is not None else None
        pending_since = days[gap] if gap is not None else None
        formal_days = []
        open_watches = []
        for watch in by_round[start]:
            trigger = watch["trigger_date"]
            repair = watch.get("repair_date")
            validated = (watch["status"] == "repaired" and not watch.get("data_pending")
                         and repair in index and 0 < index[repair]-index[trigger] <= WATCH_SESSIONS)
            if validated:
                formal_days.append(repair)
            elif (watch.get("data_pending") or watch["status"] == "watching"
                  or len(days)-1-index[trigger] < WATCH_SESSIONS):
                open_watches.append(trigger)
                if watch.get("data_pending"):
                    pending_since = min(pending_since or cutoff, watch.get("checked_through") or trigger)
        formal_day = min(formal_days, default=None)
        first_hit = min((d for d in (stable_day, formal_day) if d), default=None)
        via = None
        if first_hit:
            via = "both" if stable_day == formal_day else "stable" if first_hit == stable_day else "formal"
        stable_status = ("unknown" if not ordinary else "matched" if stable_day else "pending" if gap is not None
                         else "expired" if elapsed == WATCH_SESSIONS else "watching")
        result.append(dict(round_start=start, first_date=first_hit, via=via, stable_date=stable_day,
                           formal_date=formal_day, formal_dates=sorted(set(formal_days)), elapsed=elapsed, stable_status=stable_status,
                           pending_since=pending_since, first_pending=bool(first_hit and pending_since and pending_since <= first_hit),
                           active=start == active, open_formal=sorted(open_watches)))
    return dict(rounds=result,
                close_through=next((d for d, p in reversed(list(zip(days, prices))) if p), None),
                level_through=next((d for d in reversed(days) if levels.get(d) in LEVELS), None))


def _signature(paths):
    result = []
    for path in paths:
        stat = path.stat()
        result.append([stat.st_ino, stat.st_size, stat.st_mtime_ns])
    return result


def sync_records(directory, cutoff, tracking_since, *, archive=ARCHIVE):
    """Publish one complete snapshot atomically, even across retries and competing collectors."""
    directory = Path(directory)
    target = directory / FILE
    paths = [archive / name for name in ("verified_daily.csv.gz", "verified_despair_levels.csv.gz", "verified_watches.csv")]
    journal, rounds = directory / JOURNAL, directory / ROUND_FILE
    paths.extend((journal, rounds))
    if not journal.exists() or not rounds.exists():
        return
    with (directory / ".cn_candidate_repairs.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        old = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
        if old.get("as_of", "") > cutoff:
            return
        key = _signature(paths)
        if old.get("version") == VERSION and old.get("as_of") == cutoff and old.get("inputs") == key:
            return
        levels, quotes, watches = _inputs(archive, journal, rounds)
        panel = evaluate(levels, quotes, watches, cutoff)
        if _signature(paths) != key:
            # An atomic source replacement crossed this read. Next sample retries.
            return
        _atomic(target, dict(version=VERSION, inputs=key, as_of=cutoff,
                             tracking_since=old.get("tracking_since") or tracking_since, **panel))


def record_closed_session(directory, day, now):
    if day is None:
        return
    try:
        sync_records(directory, day.isoformat(), now.date().isoformat())
    except Exception:
        # This optional, isolated projection must never interrupt the existing risk or repair feed.
        LOG.exception("候选修复记录本次未更新，将随下一次正式日线核验重试")


def read_panel(directory, expected_close):
    """Dashboard reads a small immutable-at-read snapshot, without invoking a collector."""
    try:
        book = json.loads((Path(directory) / FILE).read_text(encoding="utf-8"))
        if book["version"] != VERSION or expected_close is None or book["as_of"] > expected_close:
            return None
        marks = defaultdict(list)
        watching = []
        for r in book["rounds"]:
            day = r["first_date"]
            if day:
                marks[day].append({key:r[key] for key in ("round_start", "via", "first_pending", "stable_date", "formal_dates")})
            elif r["active"] or r["open_formal"] or r["stable_status"] in ("pending", "watching"):
                watching.append(r)
        return dict(mode="record_only", as_of=book["as_of"], close_through=book["close_through"],
                    level_through=book["level_through"], expected_close=expected_close, tracking_since=book["tracking_since"],
                    round_count=len(book["rounds"]), tracking=watching,
                    marks=[dict(date=d, origin="replay" if d < book["tracking_since"] else "forward", rounds=marks[d])
                           for d in sorted(marks, reverse=True)])
    except (OSError, ValueError, KeyError, TypeError):
        return None
