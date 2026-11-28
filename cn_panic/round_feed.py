"""将实时风险记录与已完成日线分别送入 A 股轮次系统。"""
from __future__ import annotations

from datetime import datetime, time
from pathlib import Path

from cn_panic.candidate_repairs import record_closed_session
from cn_panic.confirmation import finite_value, is_session, previous_session
from cn_panic.rounds import update_rounds
from cn_panic.round_history import catch_up


def last_close(now):
    if now.time() >= time(15) and is_session(now.date()) is True:
        return now.date()
    return previous_session(now.date())


def close_matrix(series, as_of):
    closes = {}
    if as_of:
        end = as_of.isoformat()
        for name, code in (("hs300", "sh000300"), ("zz1000", "sh000852")):
            for day, raw in series.get(code, {}).items():
                value = finite_value(raw)
                if day <= end and value is not None and value > 0:
                    closes.setdefault(day, {})[name] = value
    return closes


def record_sample(directory, cfg, now, metrics, a, b):
    # A timestamp of 15:00 identifies the last real-time tick. The published
    # daily series can differ; only EOD may finalize today's price signal.
    end = previous_session(now.date())
    closes = close_matrix(metrics.get("repair_close_series", {}), end)
    final_spots = set()
    for name in ("hs300", "zz1000"):
        row = metrics.get(name) or {}
        try:
            observed = datetime.fromisoformat(row["observed_at"])
        except (KeyError, TypeError, ValueError):
            continue
        price = finite_value(row.get("last"))
        if observed.tzinfo is None:
            continue
        observed = observed.astimezone(now.tzinfo)
        if (observed.date() == now.date() and observed <= now
                and observed.time() >= time(15) and price is not None and price > 0):
            final_spots.add(name)
    # A late-session risk confirmation may be reported immediately. Only closing
    # factor data can arm the separate B price observation.
    b = {**b, "watch_confirmed": None}
    obs = {"date": now.date().isoformat(), "stampede": a, "despair": b,
           "final": len(final_spots) == 2}
    history = []
    if "round_close_cache" in metrics:
        history, recovered = catch_up(directory, cfg, metrics["round_close_cache"], now, last_session=end)
        for day, values in recovered.items():
            closes.setdefault(day, {}).update(values)
    rounds = update_rounds(directory, [*history, obs], closes, close_asof=end.isoformat() if end else None)
    record_closed_session(directory, end, now)
    return rounds


def record_eod(directory: Path, cfg: dict, cache: dict, now: datetime):
    end = last_close(now)
    if end is None:
        return
    day = end.isoformat()
    closes = close_matrix(cache.get("repair_close_series", {}), end)
    observations, recovered = catch_up(directory, cfg, cache, now)
    for d, values in recovered.items():
        closes.setdefault(d, {}).update(values)
    rounds = update_rounds(directory, observations, closes, close_asof=day)
    record_closed_session(directory, end, now)
    return rounds
