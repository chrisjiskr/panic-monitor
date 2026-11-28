"""Exact-instrument US daily bars from the zero-point Gangtise quote endpoint."""
from datetime import datetime, timedelta
from functools import lru_cache
import logging
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from cn_panic.data import _extract_csv_df
from cn_panic.gangtise_hook import get_client

CODES = {"^GSPC":"SPX.SPI", "^IXIC":"IXIC.O", "SPY":"SPY.P", "SOXX":"SOXX.O",
         "QQQ":"QQQ.O", "IGV":"IGV.P", "IWM":"IWM.P", "RSP":"RSP.P",
         "GLD":"GLD.P", "TLT":"TLT.O", "UUP":"UUP.P"}
INDEX = ("^GSPC","^IXIC")
ET = ZoneInfo("America/New_York")
OHLC = {"开盘价":"Open", "最高价":"High", "最低价":"Low", "收盘价":"Close"}


def _read(client, symbols, start, end, adjusted):
    raw = client.call_tool("quote", {"securities":",".join(CODES[s] for s in symbols),
        "start_date":str(start),"end_date":str(end),"data_type":"daily",
        "adjust_mode":"forward" if adjusted else "none"})
    frame = _extract_csv_df(raw)
    if frame is None or not {"security_code","date",*OHLC}.issubset(frame):
        return {}
    result = {}
    for sym in symbols:
        rows = frame.loc[frame.security_code == CODES[sym]].copy()
        if rows.empty:
            continue
        rows.index = pd.to_datetime(rows.date,errors="coerce")
        prices = rows.rename(columns=OHLC)[list(OHLC.values())].apply(pd.to_numeric,errors="coerce")
        prices = prices[prices.notna().all(axis=1) & (prices > 0).all(axis=1) & prices.index.notna()]
        result[sym] = prices[~prices.index.duplicated()].sort_index()
    return result


@lru_cache(maxsize=16)
def _recent(session, indices, adjusted, bucket):
    group = INDEX if indices else tuple(s for s in CODES if s not in INDEX)
    client = get_client(timeout=6)
    if client is None:
        return {}
    return _read(client, group, session-timedelta(days=12),session,adjusted)


@lru_cache(maxsize=32)
def _long(sym, start, end, adjusted):
    client = get_client(timeout=8)
    if client is None:
        return None
    chunks = []
    while start <= end:
        stop = min(start+timedelta(days=75),end)
        frame = _read(client,[sym],start,stop,adjusted).get(sym)
        if frame is None or frame.empty:
            return None
        chunks.append(frame)
        start = stop+timedelta(days=1)
    return pd.concat(chunks)


def latest_closed_session(now):
    calendar = xcals.get_calendar("XNYS")
    session = calendar.date_to_session(now.tz_convert(ET).date(), direction="previous")
    return calendar.previous_session(session) if calendar.session_close(session) > now else session


def preferred_daily(symbols, period, *, adjusted, live_scan=False):
    eligible = [s for s in symbols if s in CODES]
    results = {}
    if not eligible:
        return results
    try:
        now = pd.Timestamp(datetime.now(ET)).tz_convert("UTC")
        calendar = xcals.get_calendar("XNYS")
        if live_scan and calendar.is_open_on_minute(now.floor("min"), ignore_breaks=True):
            return results
        session = latest_closed_session(now)
        needed = {"5d":5, "1y":252, "2y":504}[period]
        sessions = calendar.sessions_window(session,-needed)
        end = session.date()
        for sym in eligible:
            frame = _recent(end,sym in INDEX,adjusted,int(now.timestamp()//900)).get(sym)
            if frame is None or frame.empty or frame.index[-1].date() != end:
                continue
            if needed > 5:
                frame = _long(sym,sessions[0].date(),end,adjusted)
            if frame is not None and sessions.isin(frame.index).all():
                results[sym] = frame.loc[sessions].copy()
    except Exception as error:
        logging.getLogger(__name__).info("Gangtise 日线转备用源 (%s)",type(error).__name__)
    return results
