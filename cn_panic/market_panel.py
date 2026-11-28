"""Read-only daily index comparison on the same exchange calendar as the repair window."""
from __future__ import annotations

import csv
import gzip
import json
import logging
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import fsum
from pathlib import Path
from zoneinfo import ZoneInfo

from cn_panic.confirmation import finite_value, is_session, previous_session, session_dates
from cn_panic import candidate_outcomes, candidate_repairs

DAILY_ARCHIVE = Path(__file__).parent / "research_data" / "verified_daily.csv.gz"
RANGE_ARCHIVE = DAILY_ARCHIVE.with_name("verified_open_low.csv.gz")
ASSETS = ("hs300", "zz1000")
DAILY_CODES = ("sh000300", "sh000852")
CN_TZ = ZoneInfo("Asia/Shanghai")
PERIOD = 120
MA_DAYS = 20
LOG = logging.getLogger(__name__)


def _signature(path: Path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (path, None, None, None)
    return (path, stat.st_mtime_ns, stat.st_size, stat.st_ino)


@lru_cache(maxsize=8)
def _journal(signature):
    path, modified, _, _ = signature
    if modified is None:
        return {}
    try:
        with path.open(encoding="utf-8") as handle:
            result = json.load(handle)
        return result if isinstance(result, dict) else {}
    except (OSError, UnicodeError, ValueError) as error:
        LOG.warning("双指数日线来源 %s 暂时不可用 (%s)", path.name, type(error).__name__)
        return {}


def _session_stamp(stamp):
    if not isinstance(stamp, str):
        return False
    try:
        day = date.fromisoformat(stamp)
    except ValueError:
        return False
    return stamp == day.isoformat() and is_session(day) is True


def _price(raw):
    if isinstance(raw, bool):
        return None
    value = finite_value(raw)
    return value if value is not None and value > 0 else None


@lru_cache(maxsize=8)
def _source(signature, key):
    path, modified, _, _ = signature
    if modified is None:
        return {}
    try:
        if key:
            rows = _journal(signature).get(key, {})
            if not isinstance(rows, dict):
                return {}
        else:
            with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
                rows = {row["date"]: row for row in csv.DictReader(handle)}
    except (OSError, EOFError, UnicodeError, ValueError, KeyError, AttributeError) as error:
        LOG.warning("双指数日线来源 %s 暂时不可用 (%s)", path.name, type(error).__name__)
        return {}
    valid = {}
    for stamp, row in rows.items():
        if not isinstance(row, dict) or not _session_stamp(stamp):
            continue
        prices = {name: value for name in ASSETS if (value := _price(row.get(name))) is not None}
        if prices:
            valid[stamp] = prices
    return valid


@lru_cache(maxsize=8)
def _finished_daily_quotes(signature, cutoff):
    """Read the provider's completed daily bars, never the cached intraday index spots."""
    cache = _journal(signature)
    closes, ranges = cache.get("repair_close_series"), cache.get("review_ranges")
    if not isinstance(closes, dict) or not isinstance(ranges, dict):
        return ()
    valid = []
    for code in DAILY_CODES:
        series, bars = closes.get(code), ranges.get(code)
        if not isinstance(series, dict) or not isinstance(bars, dict):
            return ()
        quotes = {}
        for day in series.keys() & bars.keys():
            if not _session_stamp(day) or day > cutoff:
                continue
            bar = bars[day]
            if not isinstance(bar, dict):
                continue
            close, opening, low = _price(series[day]), _price(bar.get("open")), _price(bar.get("low"))
            if close is not None and opening is not None and low is not None and low <= min(close, opening):
                quotes[day] = close
        valid.append(quotes)
    hs300, zz1000 = valid
    # The tuple is also the panel cache key, so unrelated intraday cache writes do not rebuild the chart.
    return tuple((day, hs300[day], zz1000[day]) for day in sorted(hs300.keys() & zz1000.keys()))


@lru_cache(maxsize=8)
def _panel(archive, windows, backfill, cutoff: date, full_history=False, daily_quotes=()):
    sources = (_source(archive, None), _source(windows, "window_closes"),
               _source(backfill, "closes"))
    cutoff_str = cutoff.isoformat()
    known = {stamp for data in sources for stamp in data if stamp <= cutoff_str}
    result = {"as_of": None, "expected_close": cutoff_str, "points": []}
    # Completed provider pairs fill display gaps per instrument. Official prices win below.
    appended = {day: dict(zip(ASSETS, (hs300, zz1000)))
                for day, hs300, zz1000 in daily_quotes if day <= cutoff_str}
    known.update(appended)
    if not known:
        return result
    last = date.fromisoformat(max(known))
    # Resolve holidays using the identical SSE session list as the round engine.
    first = date.fromisoformat(min(known))
    if not full_history:
        first = max(first, last - timedelta(days=300))
    sessions = session_dates(first, last) or []
    if not full_history:
        sessions = sessions[-(PERIOD + MA_DAYS - 1):]
    values = {asset: [] for asset in ASSETS}
    points = []
    for day in sessions:
        key = day.isoformat()
        merged = dict(appended.get(key, {}))
        for source in sources:
            # A corrected local official close supersedes the frozen historical snapshot.
            merged.update(source.get(key, {}))
        point = {"date": key}
        for asset in ASSETS:
            close = merged.get(asset)
            values[asset].append(close)
            window = values[asset][-MA_DAYS:]
            ma = fsum(window) / MA_DAYS if len(window) == MA_DAYS and None not in window else None
            point[asset] = {"close": close, "ma20": ma}
        points.append(point)
    visible = points if full_history else points[-PERIOD:]
    watch_dates = {w.get("trigger_date") for w in (_journal(windows).get("watches") or [])
                   if isinstance(w, dict) and isinstance(w.get("trigger_date"), str)}
    for point in visible:
        point["watch_start"] = point["date"] in watch_dates
    result.update(as_of=last.isoformat(), points=visible)
    return result


@lru_cache(maxsize=4)
def _history(archive, windows, backfill, ledger, ranges, cutoff, daily_quotes):
    result = _panel(archive, windows, backfill, cutoff, full_history=True)
    book = candidate_repairs.read_panel(ledger[0].parent, cutoff.isoformat())
    marks = candidate_outcomes.review_marks(
        result["points"], book["marks"] if book else [],
        candidate_outcomes.load_ranges(ranges, _journal(backfill)),
        _journal(windows).get("watches") or [], cutoff.isoformat())
    display = _panel(archive, windows, backfill, cutoff, full_history=True, daily_quotes=daily_quotes)
    return {**display, "full_history": True, "candidates": marks,
            "candidate_as_of": book["as_of"] if book else None}


def get_market_panel(data_dir: Path, now: datetime, *, archive: Path | None = None,
                     full_history: bool = False, ranges_archive: Path | None = None):
    """Read completed daily index bars. The repair ledger and outcomes use verified history."""
    local = now.astimezone(CN_TZ) if now.tzinfo else now.replace(tzinfo=CN_TZ)
    session = is_session(local.date())
    cutoff = None if session is None else (local.date() if session and local.time() >= time(15)
                                           else previous_session(local.date()))
    if cutoff is None:
        extra = {"full_history": True, "candidates": [], "candidate_as_of": None} if full_history else {}
        return {"as_of": None, "expected_close": None, "points": [], **extra}
    directory = Path(data_dir)
    sources = (_signature(archive or DAILY_ARCHIVE), _signature(directory / "cn_rounds.json"),
               _signature(directory / "cn_close_backfill.json"))
    daily_quotes = _finished_daily_quotes(_signature(directory / ".cn_daily_cache.json"), cutoff.isoformat())
    if full_history:
        return _history(*sources, _signature(directory / candidate_repairs.FILE),
                        _signature(ranges_archive or RANGE_ARCHIVE), cutoff, daily_quotes)
    return _panel(*sources, cutoff, daily_quotes=daily_quotes)
