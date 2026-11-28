"""SOXL 全时段（夜盘 OVERNIGHT + 盘前 + 正盘 + 盘后）24 小时价格跟踪引擎。

数据源优先级（严格 `readonly=True`，绝不触碰下单接口）：
  1. 主源：IBKR `SMART` (useRTH=False，覆盖盘前/正盘/盘后) + `OVERNIGHT` (Blue Ocean 24h 夜盘) 5 分钟真实成交 K 线，
     叠加实时 NBBO 买一/卖一/最新价；
  2. 热备：当本地 IB Gateway 未开启时，毫秒级探测降级至 Yahoo Finance `5m prepost=True`（覆盖盘前/正盘/盘后）。

缓存策略：
  - 60 秒本地原子缓存 (`data/.soxl_live_cache.json`)，`/api/snapshot` 附带轻量实时摘要，`/api/soxl/live` 返回完整 24h 5 分钟分时序列。
"""
from __future__ import annotations

from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from src.ibkr_options import _clean_f, _run_with_ib, is_ibkr_available

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
SOXL_CACHE_FILE = ROOT / "data" / ".soxl_live_cache.json"
ANALOG_REF_FILE = ROOT / "data" / "analog_extra_history.csv"
ET_TZ = ZoneInfo("America/New_York")
CN_TZ = ZoneInfo("Asia/Shanghai")

SOXL_CLIENT_ID = 76
SOXL_STREAM_CLIENT_ID = 75
SOXL_CACHE_TTL_SEC = 180  # 历史 5m K 线每 3 分钟刷新一次，实时价由常驻推送流秒级更新

_LOCK = threading.Lock()
_IN_FLIGHT = False

_STREAM_LOCK = threading.Lock()
_STREAM_STARTED = False
_STREAM_QUOTE: dict[str, Any] = {}


def pick_live_price(last: float | None, bid: float | None, ask: float | None, close_px: float | None) -> float | None:
    """盘前/夜盘/盘后换场保护：当买一卖一点差极窄（<1%）且 last 明显偏离 NBBO（陈旧成交）时，优先用实时中间价。"""
    mid = round(0.5 * (bid + ask), 2) if (bid and ask and ask >= bid) else None
    tight_nbbo = bool(mid and mid > 0 and (ask - bid) / mid < 0.01)
    if tight_nbbo and mid is not None:
        if last is None or last < (bid - 0.05) or last > (ask + 0.05):
            return mid
    return last or mid or close_px


def _start_soxl_quote_stream() -> None:
    """启动单合约常驻只读 IBKR 行情推送线程（clientId=75），支撑 /api/soxl/quote 零延迟高频读取。"""
    global _STREAM_STARTED
    if os.environ.get("IBKR_OPTIONS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return
    with _STREAM_LOCK:
        if _STREAM_STARTED:
            return
        _STREAM_STARTED = True

    def _worker() -> None:
        import asyncio
        from src.ibkr_options import load_ibkr_options_config

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        hi52_ref, close_ref = _load_soxl_52w_high_and_close()
        hi52_ts = time.time()

        while True:
            if not is_ibkr_available():
                time.sleep(10.0)
                continue
            ib = None
            try:
                from ib_insync import IB, Stock

                host, port, _ = load_ibkr_options_config()
                ib = IB()
                ib.connect(host, port, clientId=SOXL_STREAM_CLIENT_ID, readonly=True, timeout=6.0)
                ib.reqMarketDataType(2)
                soxl = Stock("SOXL", "SMART", "USD")
                ib.qualifyContracts(soxl)
                tk = ib.reqMktData(soxl, "", False, False)
                # 同时尝试订阅 OVERNIGHT 交易所实时价，确保美东夜盘 24h 持续跳动
                soxl_ov = Stock("SOXL", "OVERNIGHT", "USD")
                tk_ov = None
                try:
                    q_ov = ib.qualifyContracts(soxl_ov)
                    if q_ov and getattr(q_ov[0], "conId", 0):
                        tk_ov = ib.reqMktData(q_ov[0], "", False, False)
                except Exception:
                    tk_ov = None

                while ib.isConnected():
                    ib.sleep(1.5)
                    if time.time() - hi52_ts > 3600:
                        hi52_ref, close_ref = _load_soxl_52w_high_and_close()
                        hi52_ts = time.time()

                    now_et = datetime.now(ET_TZ)
                    now_cn = datetime.now(CN_TZ)
                    hm = now_et.hour * 100 + now_et.minute
                    in_smart_hours = (now_et.weekday() < 5) and (400 <= hm < 2000)

                    def _pick_tk(t):
                        if t is None:
                            return None, None, None, None
                        b = _clean_f(getattr(t, "bid", None))
                        a = _clean_f(getattr(t, "ask", None))
                        l = _clean_f(getattr(t, "last", None))
                        c = _clean_f(getattr(t, "close", None))
                        b = b if (b is not None and b > 0) else None
                        a = a if (a is not None and a > 0) else None
                        l = l if (l is not None and l > 0) else None
                        c = c if (c is not None and c > 0) else None
                        return b, a, l, c

                    sb, sa, sl, sc = _pick_tk(tk)
                    ob, oa, ol, oc = _pick_tk(tk_ov)

                    if in_smart_hours and (sl or (sb and sa)):
                        bid, ask, last, close_px, used_ov = sb, sa, sl, sc or oc, False
                    elif ol or (ob and oa):
                        bid, ask, last, close_px, used_ov = ob, oa, ol, sc or oc, True
                    else:
                        bid, ask, last, close_px, used_ov = sb or ob, sa or oa, sl or ol, sc or oc, not in_smart_hours

                    mid = round(0.5 * (bid + ask), 2) if (bid and ask and ask >= bid) else None
                    px = pick_live_price(last, bid, ask, close_px)
                    if not px:
                        continue

                    prev_close = close_px or close_ref
                    high_52w = max(hi52_ref, px) if hi52_ref else None
                    chg_pct = round((px / prev_close - 1.0) * 100.0, 2) if (prev_close and prev_close > 0) else None
                    chg_abs = round(px - prev_close, 2) if prev_close else None
                    dd_52w_pct = round((px / high_52w - 1.0) * 100.0, 2) if (high_52w and high_52w > 0) else None
                    spread_bps = round((ask - bid) / mid * 10000.0, 2) if (bid and ask and mid and mid > 0 and ask >= bid) else None
                    sess_code, sess_label = classify_soxl_session(now_et, is_overnight_exchange=used_ov)

                    with _STREAM_LOCK:
                        _STREAM_QUOTE.clear()
                        _STREAM_QUOTE.update({
                            "symbol": "SOXL",
                            "source": "ibkr_stream",
                            "source_label": "IBKR 24h 实时流",
                            "ts_epoch": int(now_et.timestamp()),
                            "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
                            "ts_cn": now_cn.strftime("%H:%M:%S"),
                            "ts_et": now_et.strftime("%m-%d %H:%M:%S"),
                            "last": round(float(px), 2),
                            "bid": round(bid, 2) if bid else None,
                            "ask": round(ask, 2) if ask else None,
                            "spread_bps": spread_bps,
                            "prev_close": round(prev_close, 2) if prev_close else None,
                            "chg_pct": chg_pct,
                            "chg_abs": chg_abs,
                            "high_52w": round(high_52w, 2) if high_52w else None,
                            "dd_52w_pct": dd_52w_pct,
                            "session": sess_code,
                            "session_label": sess_label,
                            "streaming": True,
                        })
            except Exception as e:
                log.debug("IBKR SOXL 实时推送线程重连中: %s", e)
            finally:
                if ib is not None:
                    try:
                        if ib.isConnected():
                            ib.disconnect()
                    except Exception:
                        pass
            time.sleep(5.0)

    threading.Thread(target=_worker, name="soxl-ibkr-stream", daemon=True).start()


def get_soxl_fast_quote() -> dict[str, Any] | None:
    """零阻塞高频读取 SOXL 最新报价（优先常驻 IBKR 实时流，毫秒返回；离线时自动回退 60s 缓存）。"""
    if os.environ.get("IBKR_OPTIONS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return None
    _start_soxl_quote_stream()
    _, cached = _read_cache()
    day_high = (cached or {}).get("day_high")
    day_low = (cached or {}).get("day_low")

    with _STREAM_LOCK:
        q = dict(_STREAM_QUOTE) if _STREAM_QUOTE else None
    if q and (time.time() - float(q.get("ts_epoch") or 0)) < 30:
        if day_high is not None:
            q["day_high"] = round(max(float(day_high), float(q["last"])), 2)
        if day_low is not None:
            q["day_low"] = round(min(float(day_low), float(q["last"])), 2)
        return q

    fallback = get_soxl_live_tracker(force_refresh=False, non_blocking=True, include_bars=False)
    if fallback:
        fallback.setdefault("ts_cn", str(fallback.get("updated_at") or "")[11:19])
        fallback["streaming"] = False
        return fallback
    return None


def classify_soxl_session(dt_et: datetime, is_overnight_exchange: bool = False) -> tuple[str, str]:
    """按美东时间（或 OVERNIGHT 交易所）判定所属交易时段，返回 (code, label)。"""
    if is_overnight_exchange:
        return "overnight", "夜盘 24h"
    hm = dt_et.hour * 100 + dt_et.minute
    if 930 <= hm < 1600:
        return "regular", "美股正盘"
    if 400 <= hm < 930:
        return "premarket", "盘前"
    if 1600 <= hm < 2000:
        return "afterhours", "盘后"
    return "overnight", "夜盘 24h"


def _load_soxl_52w_high_and_close() -> tuple[float | None, float | None]:
    """从本地日线库读取 SOXL 52 周高点与最近正式收盘价（零网络开销）。"""
    if not ANALOG_REF_FILE.is_file():
        return None, None
    try:
        df = pd.read_csv(ANALOG_REF_FILE)
        if "soxl" not in df.columns:
            return None, None
        s = pd.to_numeric(df["soxl"], errors="coerce").dropna()
        if s.empty:
            return None, None
        hi52 = float(s.tail(252).max())
        prev_close = float(s.iloc[-1])
        return (round(hi52, 2) if hi52 > 0 else None, round(prev_close, 2) if prev_close > 0 else None)
    except Exception:
        return None, None


def _bar_to_point(dt_obj: Any, close_v: float, high_v: float, low_v: float, vol_v: float, *, is_overnight: bool = False) -> dict[str, Any] | None:
    if not (close_v and math.isfinite(close_v) and close_v > 0):
        return None
    ts = pd.Timestamp(dt_obj)
    if ts.tzinfo is None:
        ts = ts.tz_localize(ET_TZ)
    dt_et = ts.tz_convert(ET_TZ).to_pydatetime()
    dt_cn = ts.tz_convert(CN_TZ).to_pydatetime()
    sess_code, sess_label = classify_soxl_session(dt_et, is_overnight_exchange=is_overnight)
    return {
        "ts_epoch": int(dt_et.timestamp()),
        "ts_et": dt_et.strftime("%m-%d %H:%M"),
        "ts_cn": dt_cn.strftime("%m-%d %H:%M"),
        "date_et": dt_et.strftime("%Y-%m-%d"),
        "price": round(float(close_v), 2),
        "high": round(float(high_v), 2) if (high_v and math.isfinite(high_v) and high_v > 0) else round(float(close_v), 2),
        "low": round(float(low_v), 2) if (low_v and math.isfinite(low_v) and low_v > 0) else round(float(close_v), 2),
        "volume": int(round(vol_v)) if (vol_v and math.isfinite(vol_v) and vol_v >= 0) else 0,
        "session": sess_code,
        "session_label": sess_label,
    }


def merge_all_session_bars(smart_pts: list[dict[str, Any]], overnight_pts: list[dict[str, Any]], max_bars: int = 320) -> list[dict[str, Any]]:
    """合并 SMART（盘前/正盘/盘后）与 OVERNIGHT（24h 夜盘）分时 K 线，按时间戳去重并排序。"""
    by_ts: dict[int, dict[str, Any]] = {}
    for p in smart_pts:
        by_ts[p["ts_epoch"]] = p
    for p in overnight_pts:
        # 仅在 SMART 没有该时间点时补入夜盘 K 线，防止重叠覆盖正盘/盘前真实成交
        if p["ts_epoch"] not in by_ts:
            by_ts[p["ts_epoch"]] = p
    ordered = [by_ts[k] for k in sorted(by_ts.keys())]
    return ordered[-max_bars:]


def _fetch_soxl_ibkr() -> dict[str, Any] | None:
    if not is_ibkr_available():
        return None

    def _query(ib: Any) -> dict[str, Any] | None:
        from ib_insync import Stock

        soxl = Stock("SOXL", "SMART", "USD")
        ib.qualifyContracts(soxl)

        # 1) 实时 24h NBBO（覆盖夜盘/盘前/正盘/盘后）
        tk = ib.reqMktData(soxl, "", False, False)
        ib.sleep(1.2)
        bid = _clean_f(getattr(tk, "bid", None))
        ask = _clean_f(getattr(tk, "ask", None))
        last = _clean_f(getattr(tk, "last", None))
        close_px = _clean_f(getattr(tk, "close", None))
        try:
            ib.cancelMktData(soxl)
        except Exception:
            pass
        if bid is not None and bid <= 0:
            bid = None
        if ask is not None and ask <= 0:
            ask = None
        if last is not None and last <= 0:
            last = None
        if close_px is not None and close_px <= 0:
            close_px = None

        # 2) SMART 盘前+正盘+盘后 5 分钟 K 线（近 2 日）
        smart_pts: list[dict[str, Any]] = []
        try:
            s_bars = ib.reqHistoricalData(soxl, "", "2 D", "5 mins", "TRADES", useRTH=False)
            for b in s_bars or []:
                pt = _bar_to_point(b.date, float(b.close), float(b.high), float(b.low), float(b.volume), is_overnight=False)
                if pt:
                    smart_pts.append(pt)
        except Exception as e:
            log.debug("IBKR SOXL SMART 分时拉取失败: %s", e)

        # 3) OVERNIGHT (Blue Ocean 24h 夜盘) 5 分钟 K 线（近 1 日）
        overnight_pts: list[dict[str, Any]] = []
        try:
            soxl_ov = Stock("SOXL", "OVERNIGHT", "USD")
            ib.qualifyContracts(soxl_ov)
            o_bars = ib.reqHistoricalData(soxl_ov, "", "1 D", "5 mins", "TRADES", useRTH=False)
            for b in o_bars or []:
                pt = _bar_to_point(b.date, float(b.close), float(b.high), float(b.low), float(b.volume), is_overnight=True)
                if pt:
                    overnight_pts.append(pt)
        except Exception as e:
            log.debug("IBKR SOXL OVERNIGHT 夜盘分时拉取失败: %s", e)

        bars = merge_all_session_bars(smart_pts, overnight_pts)
        mid = round(0.5 * (bid + ask), 2) if (bid and ask and ask >= bid) else None
        live_px = pick_live_price(last, bid, ask, bars[-1]["price"] if bars else close_px)
        if not live_px:
            return None

        now_et = datetime.now(ET_TZ)
        now_cn = datetime.now(CN_TZ)
        # 若实时价时间戳晚于最后一根 5m K 线，追加最新实时点
        is_ov_now = bool(overnight_pts and (not smart_pts or overnight_pts[-1]["ts_epoch"] >= smart_pts[-1]["ts_epoch"]))
        sess_code, sess_label = classify_soxl_session(now_et, is_overnight_exchange=(is_ov_now and not (400 <= now_et.hour * 100 + now_et.minute < 2000)))
        if bars and int(now_et.timestamp()) > bars[-1]["ts_epoch"] + 60:
            bars.append({
                "ts_epoch": int(now_et.timestamp()),
                "ts_et": now_et.strftime("%m-%d %H:%M"),
                "ts_cn": now_cn.strftime("%m-%d %H:%M"),
                "date_et": now_et.strftime("%Y-%m-%d"),
                "price": round(float(live_px), 2),
                "high": round(float(live_px), 2),
                "low": round(float(live_px), 2),
                "volume": 0,
                "session": sess_code,
                "session_label": sess_label,
            })

        hi52, ref_close = _load_soxl_52w_high_and_close()
        prev_close = close_px or ref_close
        high_52w = max(hi52, live_px) if hi52 else None
        chg_pct = round((live_px / prev_close - 1.0) * 100.0, 2) if (prev_close and prev_close > 0) else None
        dd_52w_pct = round((live_px / high_52w - 1.0) * 100.0, 2) if (high_52w and high_52w > 0) else None
        spread_bps = round((ask - bid) / mid * 10000.0, 2) if (bid and ask and mid and mid > 0 and ask >= bid) else None

        # 统计各时段高点/低点/最新价
        session_stats: dict[str, dict[str, Any]] = {}
        for p in bars:
            sc = p["session"]
            st = session_stats.get(sc)
            if st is None:
                session_stats[sc] = {"label": p["session_label"], "high": p["high"], "low": p["low"], "last": p["price"], "count": 1}
            else:
                st["high"] = max(st["high"], p["high"])
                st["low"] = min(st["low"], p["low"])
                st["last"] = p["price"]
                st["count"] += 1

        return {
            "symbol": "SOXL",
            "source": "ibkr_24h",
            "source_label": "IBKR 24h 全时段实时",
            "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
            "ts_et": now_et.strftime("%Y-%m-%d %H:%M"),
            "last": round(float(live_px), 2),
            "bid": round(bid, 2) if bid else None,
            "ask": round(ask, 2) if ask else None,
            "spread_bps": spread_bps,
            "prev_close": round(prev_close, 2) if prev_close else None,
            "chg_pct": chg_pct,
            "chg_abs": round(live_px - prev_close, 2) if prev_close else None,
            "high_52w": round(high_52w, 2) if high_52w else None,
            "dd_52w_pct": dd_52w_pct,
            "session": sess_code,
            "session_label": sess_label,
            "day_high": round(max((p["high"] for p in bars[-144:]), default=live_px), 2),
            "day_low": round(min((p["low"] for p in bars[-144:]), default=live_px), 2),
            "session_stats": session_stats,
            "bars": bars,
        }

    return _run_with_ib(_query, client_id=SOXL_CLIENT_ID)


def _fetch_soxl_yahoo() -> dict[str, Any] | None:
    """当 IB Gateway 关闭时，自动降级为 Yahoo Finance prepost=True 5 分钟盘前/正盘/盘后跟踪。"""
    try:
        import yfinance as yf

        df = yf.Ticker("SOXL").history(period="5d", interval="5m", prepost=True, auto_adjust=False)
        if df is None or df.empty:
            return None
        pts: list[dict[str, Any]] = []
        for idx, row in df.tail(300).iterrows():
            pt = _bar_to_point(
                idx,
                float(row.get("Close") or 0),
                float(row.get("High") or 0),
                float(row.get("Low") or 0),
                float(row.get("Volume") or 0),
                is_overnight=False,
            )
            if pt:
                pts.append(pt)
        if not pts:
            return None

        live_px = pts[-1]["price"]
        hi52, prev_close = _load_soxl_52w_high_and_close()
        high_52w = max(hi52, live_px) if hi52 else None
        chg_pct = round((live_px / prev_close - 1.0) * 100.0, 2) if (prev_close and prev_close > 0) else None
        dd_52w_pct = round((live_px / high_52w - 1.0) * 100.0, 2) if (high_52w and high_52w > 0) else None
        now_cn = datetime.now(CN_TZ)
        return {
            "symbol": "SOXL",
            "source": "yahoo_prepost",
            "source_label": "Yahoo 盘前/正盘/盘后",
            "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
            "ts_et": pts[-1]["ts_et"],
            "last": live_px,
            "bid": None,
            "ask": None,
            "spread_bps": None,
            "prev_close": prev_close,
            "chg_pct": chg_pct,
            "chg_abs": round(live_px - prev_close, 2) if prev_close else None,
            "high_52w": round(high_52w, 2) if high_52w else None,
            "dd_52w_pct": dd_52w_pct,
            "session": pts[-1]["session"],
            "session_label": pts[-1]["session_label"],
            "day_high": round(max((p["high"] for p in pts[-144:]), default=live_px), 2),
            "day_low": round(min((p["low"] for p in pts[-144:]), default=live_px), 2),
            "session_stats": {},
            "bars": pts,
        }
    except Exception as e:
        log.debug("Yahoo SOXL 扩展分时拉取失败: %s", e)
        return None


def _read_cache() -> tuple[float, dict[str, Any] | None]:
    if not SOXL_CACHE_FILE.is_file():
        return 0.0, None
    try:
        raw = json.loads(SOXL_CACHE_FILE.read_text(encoding="utf-8"))
        ts = float(raw.get("ts") or 0.0)
        payload = raw.get("payload")
        if isinstance(payload, dict) and payload and math.isfinite(ts):
            return ts, payload
    except Exception:
        pass
    return 0.0, None


def _write_cache(ts: float, payload: dict[str, Any]) -> None:
    try:
        SOXL_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SOXL_CACHE_FILE.with_name(f".soxl_live_cache.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"ts": ts, "payload": payload}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SOXL_CACHE_FILE)
    except Exception as e:
        log.debug("写入 SOXL 全时段缓存失败: %s", e)


def _fetch_live_once(existing_cached: dict[str, Any] | None = None, existing_age: float = math.inf) -> dict[str, Any] | None:
    ib_res = _fetch_soxl_ibkr()
    if ib_res:
        return ib_res
    # 若本地已有较新鲜（<20 分钟）的 IBKR 24h 夜盘完整 K 线，避免因单次抖动降级到缺少夜盘的 Yahoo
    if existing_cached and existing_cached.get("source") == "ibkr_24h" and existing_age < 1200:
        return None
    return _fetch_soxl_yahoo()


def get_soxl_live_tracker(
    *,
    force_refresh: bool = False,
    non_blocking: bool = False,
    include_bars: bool = True,
) -> dict[str, Any] | None:
    """获取 SOXL 全时段跟踪数据（60 秒缓存；include_bars=False 用于 /api/snapshot 轻量摘要）。"""
    global _IN_FLIGHT
    if os.environ.get("IBKR_OPTIONS_DISABLE", "").strip().lower() in ("1", "true", "yes") and not force_refresh:
        return None

    now_ts = time.time()
    ts, cached = _read_cache()
    is_fresh = cached is not None and 0 <= (now_ts - ts) < SOXL_CACHE_TTL_SEC

    def _shape(obj: dict[str, Any] | None, *, is_cached: bool, stale: bool = False) -> dict[str, Any] | None:
        if not obj:
            return None
        res = {k: v for k, v in obj.items() if include_bars or k != "bars"}
        res["bar_count"] = len(obj.get("bars") or [])
        res["cached"] = is_cached
        if stale:
            res["stale"] = True
        return res

    if not force_refresh and is_fresh and cached is not None:
        return _shape(cached, is_cached=True)

    if non_blocking:
        with _LOCK:
            if not _IN_FLIGHT:
                _IN_FLIGHT = True

                def _bg() -> None:
                    global _IN_FLIGHT
                    try:
                        fresh = _fetch_live_once(cached, now_ts - ts if cached else math.inf)
                        if fresh:
                            _write_cache(time.time(), fresh)
                    finally:
                        with _LOCK:
                            _IN_FLIGHT = False

                threading.Thread(target=_bg, name="soxl-24h-refresh", daemon=True).start()
        return _shape(cached, is_cached=True, stale=not is_fresh) if cached is not None else None

    fresh = _fetch_live_once(cached, now_ts - ts if cached else math.inf)
    if fresh:
        _write_cache(time.time(), fresh)
        return _shape(fresh, is_cached=False)
    return _shape(cached, is_cached=True, stale=True) if cached is not None else None
