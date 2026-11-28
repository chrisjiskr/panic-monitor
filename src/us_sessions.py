"""US equity monitoring windows in New York time, including NYSE early closes."""
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

ET = ZoneInfo("America/New_York")


@lru_cache(maxsize=8)
def _nyse_calendar(decade: int):
    return xcals.get_calendar("XNYS", start=f"{decade - 1}-12-01", end=f"{decade + 10}-01-31")


def _is_us_market_holiday(day: date) -> bool:
    return not _nyse_calendar(day.year // 10 * 10).is_session(day)


def _is_us_early_close(day: date) -> bool:
    return pd.Timestamp(day) in _nyse_calendar(day.year // 10 * 10).early_closes


def detect_us_session_mode(now_et=None):
    dt = now_et or datetime.now(ET)
    if dt.tzinfo:
        dt = dt.astimezone(ET)
    dow, hm = dt.weekday(), dt.hour * 100 + dt.minute
    if dow == 5 or (dow == 6 and hm < 1800) or (dow == 4 and hm >= 2000):
        return "weekend"
    if _is_us_market_holiday(dt.date()):
        return "overnight"
    close = 1300 if _is_us_early_close(dt.date()) else 1600
    if 930 <= hm < close:
        return "open"
    if 400 <= hm < 930:
        return "premarket"
    if close <= hm < 2000:
        return "afterhours"
    return "overnight"


def regular_observation(metrics, at):
    return (metrics.get("session_mode") == "open" and not metrics.get("is_extended")
            and detect_us_session_mode(at) == "open"
            and metrics["drawdown"].get("market_date") == at.astimezone(ET).date().isoformat())


if __name__ == "__main__":
    print(detect_us_session_mode())
