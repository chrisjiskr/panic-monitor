"""沪市交易日和双引擎确认规则，由盘中监控与历史回放共用。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from datetime import date
from functools import cache
from math import isfinite

from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar


@cache
def _schedule() -> tuple[date, date, tuple[date, ...]]:
    # 上海交易所节假日由日历包按年度公告维护，禁止推测覆盖区间以外的工作日。
    first_year = XSHGExchangeCalendar.precomputed_holidays().min().year
    start = date(first_year, 1, 1)
    end = XSHGExchangeCalendar.bound_max().date()
    cal = XSHGExchangeCalendar(start=start, end=end)
    return start, end, tuple(cal.sessions.date)


def session_dates(start: date, end: date) -> list[date] | None:
    lower, upper, sessions = _schedule()
    if start < lower or end > upper or start > end:
        return None
    return list(sessions[bisect_left(sessions, start):bisect_right(sessions, end)])


def is_session(day: date) -> bool | None:
    sessions = session_dates(day, day)
    return None if sessions is None else bool(sessions)


def previous_session(day: date) -> date | None:
    lower, upper, sessions = _schedule()
    if not lower < day <= upper:
        return None
    index = bisect_left(sessions, day)
    return sessions[index - 1] if index else None


def finite_value(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _threshold(value, required: float, valid: bool, *, upper: bool = False) -> dict:
    value = finite_value(value)
    return {
        "value": value,
        "required": required,
        "ok": valid and value is not None and (value <= required if upper else value >= required),
    }


def _duration(day: date, peak: dict, required: int, history: Mapping) -> dict:
    count = 0
    pending = ""
    trading = is_session(day)
    if trading is not True:
        pending = "交易日历待更新" if trading is None else "当日休市"
    elif peak["ok"]:
        count = 1
        while count < required:
            day = previous_session(day)
            if day is None:
                pending = "交易日历覆盖不足"
                break
            prior_score = finite_value(history.get(day.isoformat()))
            if prior_score is None:
                pending = f"{day.isoformat()} 缺有效日分"
                break
            if prior_score < peak["required"]:
                break
            count += 1
    return {"value": f"{count}/{required}", "required": required, "ok": count >= required, "pending": pending}


def check_confirmation(engine: str, metrics: dict, score: dict, history: Mapping,
                       filters: dict, market_date: str) -> dict:
    """前序交易日仅检查有效总分；当日还需通过本引擎的全部辅助条件。"""
    if engine not in {"stampede", "despair"}:
        raise ValueError(f"未知引擎 {engine}")
    valid = bool(score.get("critical_ok", True))
    stampede = engine == "stampede"
    min_score = float(filters.get("min_peak_score", 62 if stampede else 66))
    peak = _threshold(score["total"], min_score, valid)
    result = {"peak_score": peak}
    if stampede:
        vol = finite_value(metrics.get("qvix"))
        if vol is None:
            vol = metrics.get("rv20")
        zz = metrics.get("zz1000")
        dd = finite_value(zz.get("drawdown_pct") if isinstance(zz, dict) else metrics.get("zz1000_dd"))
        min_dd = filters.get("min_zz1000_drawdown", filters.get("min_hs300_drawdown", 0.25))
        result["qvix"] = _threshold(vol, float(filters.get("min_qvix", 24.0)), valid)
        result["zz1000_drawdown"] = _threshold(abs(dd) if dd is not None else None, float(min_dd), valid)
    else:
        result["vol_drought"] = _threshold(metrics.get("vol_drought_pctile"),
                                           float(filters.get("max_vol_drought_pctile", 18.0)), valid, upper=True)
        result["erp"] = _threshold(metrics.get("erp"), float(filters.get("min_erp", 5.6)), valid)
    required = max(1, int(filters.get("min_duration_days", 3)))
    result["duration"] = _duration(date.fromisoformat(market_date), peak, required, history)
    result["all_pass"] = all(condition["ok"] for condition in result.values())
    return result
