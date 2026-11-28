"""IBKR 全维度只读实时行情与微结构引擎（5 大数据源单会话并发拉取 + 自动静默降级）。

覆盖用户已开通的 5 类 IBKR 官方行情（严格 `readonly=True`，绝不触碰下单接口）：
  1. 美股核心 ETF 无延迟 24h NBBO 行情（SPY / QQQ / SOXX / SOXL / SMH / HYG / TLT）
  2. CME 股指期货 23 小时连续实时行情（ES 标普500 / NQ 纳指100 主力合约）
  3. NYSE 官方全市场广度极值（TICK-NYSE / TRIN-NYSE：盘中实时 + 最近交易日高低收盘）
  4. IBKR 原生融券可借股数（Tick 236：量化空头借券拥挤度）
  5. 做市商流动性微结构（SPY / QQQ 买卖点差 bps + SMART L2 五档挂单深度与不平衡度）

性能与容错保障：
  - 单次只读连接（clientId=77）3–4 秒一次性拉完 5 类数据，本地原子缓存 120 秒（data/.ibkr_live_pulse.json）；
  - `/api/snapshot` 使用 `non_blocking=True` 毫秒级读缓存并后台异步刷新，绝不拖慢网页首屏；
  - 当 IB Gateway 关闭时，TCP 探测 <5ms 返回 None，所有上游调用自动降级回 Yahoo。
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

from src.ibkr_options import _clean_f, _run_with_ib, is_ibkr_available

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
PULSE_CACHE_FILE = ROOT / "data" / ".ibkr_live_pulse.json"
ET_TZ = ZoneInfo("America/New_York")
CN_TZ = ZoneInfo("Asia/Shanghai")

PULSE_CLIENT_ID = 77
PULSE_TTL_SEC = 120  # 2 分钟缓存，盘中 5 分钟轮询与网页刷新均可复用
CORE_EQUITY_SYMS = ("SPY", "QQQ", "SOXX", "SOXL", "SMH", "HYG", "TLT")
L2_DEPTH_SYMS = ("SPY", "QQQ")

_PULSE_LOCK = threading.Lock()
_PULSE_REFRESHING = False


def classify_shortable_status(shares: float | None) -> str:
    """按 IBKR 实时可借股数客观标注融券充裕度（纯状态描述）。"""
    if shares is None or not math.isfinite(shares):
        return "待更新"
    if shares < 100_000:
        return "极度紧缺"
    if shares < 500_000:
        return "偏紧"
    return "充裕"


def classify_liquidity_tag(spread_bps: float | None, total_depth: float | None, is_regular: bool = True) -> str:
    """结合买卖点差（bps）与五档挂单总量给出客观流动性状态。"""
    if spread_bps is None:
        return "待盘口"
    warn_bps = 2.0 if is_regular else 8.0
    stress_bps = 5.0 if is_regular else 20.0
    if spread_bps >= stress_bps or (total_depth is not None and total_depth < 150):
        return "流动性紧张"
    if spread_bps >= warn_bps or (total_depth is not None and total_depth < 400):
        return "点差偏宽"
    return "流动性充裕"


def classify_nyse_breadth(tick_low: float | None, tick_last: float | None, trin_last: float | None, trin_high: float | None) -> tuple[str, str]:
    """根据 NYSE 官方 TICK 与 TRIN 极值输出客观广度状态标签与说明。"""
    alerts: list[str] = []
    tick_ref = tick_last if tick_last is not None else tick_low
    trin_ref = trin_last if trin_last is not None else trin_high

    if tick_low is not None and tick_low <= -1000:
        alerts.append(f"TICK 盘中触及 {tick_low:+.0f}（程序化踩踏线 -1000）")
    elif tick_ref is not None and tick_ref <= -600:
        alerts.append(f"TICK 偏空 ({tick_ref:+.0f})")

    if trin_ref is not None and trin_ref >= 2.0:
        alerts.append(f"TRIN 达 {trin_ref:.2f}（>=2.0 恐慌抛压）")
    elif trin_high is not None and trin_high >= 2.0:
        alerts.append(f"TRIN 盘中曾触及 {trin_high:.2f}")

    if len(alerts) >= 2 or (tick_low is not None and tick_low <= -1200) or (trin_ref is not None and trin_ref >= 2.2):
        return "全市场极端抛压", "；".join(alerts)
    if alerts:
        return "广度防御升温", "；".join(alerts)
    if tick_last is not None and tick_last >= 1000:
        return "买盘脉冲主导", f"TICK 达 {tick_last:+.0f}，全市场买盘强势。"
    return "NYSE 广度均衡", "全市场 TICK 极值与阿姆氏指数（TRIN）处于常态区间。"


def _read_pulse_cache() -> tuple[float, dict[str, Any] | None]:
    if not PULSE_CACHE_FILE.exists():
        return 0.0, None
    try:
        raw = json.loads(PULSE_CACHE_FILE.read_text(encoding="utf-8"))
        ts = float(raw.get("ts") or 0.0)
        payload = raw.get("payload")
        if isinstance(payload, dict) and payload and math.isfinite(ts):
            return ts, payload
    except Exception:
        pass
    return 0.0, None


def _write_pulse_cache(ts: float, payload: dict[str, Any]) -> None:
    try:
        PULSE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PULSE_CACHE_FILE.with_name(f".ibkr_live_pulse.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"ts": ts, "payload": payload}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(PULSE_CACHE_FILE)
    except Exception as e:
        log.debug("写入 IBKR 实时脉搏缓存失败: %s", e)


def _fetch_pulse_live_once() -> dict[str, Any] | None:
    """单次只读 IBKR 会话一次性拉取全部 5 类数据（约 3.5 秒）。"""
    if not is_ibkr_available():
        return None

    now_et = datetime.now(ET_TZ)
    is_regular = (now_et.weekday() < 5) and (930 <= int(now_et.strftime("%H%M")) <= 1600)

    def _query(ib: Any) -> dict[str, Any] | None:
        from ib_insync import Future, Index, Stock

        # 1 & 4) 核心 ETF 实时 NBBO + Tick 236 融券可借股数
        stks = [Stock(s, "SMART", "USD") for s in CORE_EQUITY_SYMS]
        q_stks = [c for c in ib.qualifyContracts(*stks) if getattr(c, "conId", 0)]
        t_stks = [ib.reqMktData(c, "236", False, False) for c in q_stks]

        # 2) CME 23h 主力期货（ES / NQ：严格过滤未到期且标准乘数合约）
        today_ymd = now_et.strftime("%Y%m%d")
        fut_contracts: list[tuple[str, str, Any]] = []
        for sym, y_key, name, mult in (("ES", "ES=F", "标普期货", "50"), ("NQ", "NQ=F", "纳指期货", "20")):
            try:
                cds = ib.reqContractDetails(Future(sym, exchange="CME", currency="USD"))
                valid_cds = [
                    d
                    for d in cds
                    if str(getattr(d.contract, "lastTradeDateOrContractMonth", "")) >= today_ymd
                    and str(getattr(d.contract, "multiplier", "")) == mult
                ]
                if not valid_cds:
                    valid_cds = [d for d in cds if str(getattr(d.contract, "lastTradeDateOrContractMonth", "")) >= today_ymd]
                valid_cds.sort(key=lambda d: d.contract.lastTradeDateOrContractMonth)
                if valid_cds:
                    fut_contracts.append((y_key, name, valid_cds[0].contract))
            except Exception:
                continue
        t_futs = [(y_key, name, ib.reqMktData(c, "", False, False)) for y_key, name, c in fut_contracts]

        # 3) NYSE 广度指数 + CBOE VIX（正盘可出实时 tick；非正盘用 2D 日线补最近收盘/盘中极值）
        idx_defs = [
            ("TICK-NYSE", "NYSE"),
            ("TRIN-NYSE", "NYSE"),
            ("VIX", "CBOE"),
            ("VIX9D", "CBOE"),
            ("VIX3M", "CBOE"),
        ]
        q_idxs = [c for c in ib.qualifyContracts(*(Index(s, ex, "USD") for s, ex in idx_defs)) if getattr(c, "conId", 0)]
        t_idxs = {c.symbol: ib.reqMktData(c, "", False, False) for c in q_idxs}

        # 5) L2 五档挂单深度（SPY / QQQ SMART Depth）
        l2_contracts = [c for c in q_stks if c.symbol in L2_DEPTH_SYMS]
        t_l2 = []
        for c in l2_contracts:
            try:
                t_l2.append((c, ib.reqMktDepth(c, numRows=5, isSmartDepth=True)))
            except Exception:
                pass

        try:
            # 动态等待最多 4.5s，待期货与 L2 盘口均到达后提前结束
            deadline = time.monotonic() + 4.5
            while time.monotonic() < deadline:
                ib.sleep(0.45)
                futs_ok = all(
                    (_clean_f(getattr(tk, "last", None)) or _clean_f(getattr(tk, "bid", None))) is not None
                    for _, _, tk in t_futs
                ) if t_futs else True
                l2_ok = any(bool(getattr(dtk, "domBids", None)) for _, dtk in t_l2) if t_l2 else True
                eq_ok = all(
                    (_clean_f(getattr(tk, "last", None)) or _clean_f(getattr(tk, "bid", None)) or _clean_f(getattr(tk, "close", None))) is not None
                    for tk in t_stks
                ) if t_stks else True
                if futs_ok and l2_ok and eq_ok and (deadline - time.monotonic()) <= 2.5:
                    break

            # 解析 1 & 4: 核心 ETF NBBO + 融券可借池
            equities: dict[str, dict[str, Any]] = {}
            for tk in t_stks:
                sym = tk.contract.symbol
                bid = _clean_f(getattr(tk, "bid", None))
                ask = _clean_f(getattr(tk, "ask", None))
                last = _clean_f(getattr(tk, "last", None))
                close = _clean_f(getattr(tk, "close", None))
                if bid is not None and bid <= 0:
                    bid = None
                if ask is not None and ask <= 0:
                    ask = None
                if last is not None and last <= 0:
                    last = None
                if close is not None and close <= 0:
                    close = None
                mid = round(0.5 * (bid + ask), 4) if (bid and ask and ask >= bid) else None
                px = last or mid or close
                spread_bps = round((ask - bid) / mid * 10000.0, 2) if (bid and ask and mid and mid > 0 and ask >= bid) else None
                chg_pct = round((px / close - 1.0) * 100.0, 2) if (px and close and close > 0) else None
                sh = _clean_f(getattr(tk, "shortableShares", None))
                if sh is not None and sh < 0:
                    sh = None
                equities[sym] = {
                    "symbol": sym,
                    "last": round(px, 2) if px is not None else None,
                    "bid": round(bid, 2) if bid is not None else None,
                    "ask": round(ask, 2) if ask is not None else None,
                    "close": round(close, 2) if close is not None else None,
                    "chg_pct": chg_pct,
                    "spread_bps": spread_bps,
                    "shortable_shares": int(round(sh)) if sh is not None else None,
                    "shortable_status": classify_shortable_status(sh),
                }

            # 解析 2: CME 23h 期货
            futures: dict[str, dict[str, Any]] = {}
            now_iso = now_et.isoformat()
            for y_key, name, tk in t_futs:
                bid = _clean_f(getattr(tk, "bid", None))
                ask = _clean_f(getattr(tk, "ask", None))
                last = _clean_f(getattr(tk, "last", None))
                prev = _clean_f(getattr(tk, "close", None))
                if bid is not None and bid <= 0:
                    bid = None
                if ask is not None and ask <= 0:
                    ask = None
                if last is not None and last <= 0:
                    last = None
                if prev is not None and prev <= 0:
                    prev = None
                px = last or (0.5 * (bid + ask) if (bid and ask) else None)
                if px is None:
                    continue
                futures[y_key] = {
                    "symbol": y_key,
                    "contract": getattr(tk.contract, "localSymbol", y_key),
                    "name": name,
                    "last": round(px, 2),
                    "prev": round(prev, 2) if prev else None,
                    "bid": round(bid, 2) if bid else None,
                    "ask": round(ask, 2) if ask else None,
                    "change_pct": round((px / prev - 1.0) * 100.0, 2) if prev else None,
                    "ts_et": now_iso,
                    "source": "ibkr_cme",
                }

            # 解析 5: L2 深度与流动性微结构
            liquidity: dict[str, dict[str, Any]] = {}
            for c, dtk in t_l2:
                sym = c.symbol
                bids = [(float(b.price), float(b.size)) for b in (getattr(dtk, "domBids", None) or [])[:5] if b.price and b.size]
                asks = [(float(a.price), float(a.size)) for a in (getattr(dtk, "domAsks", None) or [])[:5] if a.price and a.size]
                bid_depth = sum(sz for _, sz in bids)
                ask_depth = sum(sz for _, sz in asks)
                tot_depth = bid_depth + ask_depth
                imb = round((bid_depth - ask_depth) / tot_depth * 100.0, 1) if tot_depth > 0 else None
                sp_bps = (equities.get(sym) or {}).get("spread_bps")
                if sp_bps is None and bids and asks and asks[0][0] >= bids[0][0]:
                    mid = 0.5 * (bids[0][0] + asks[0][0])
                    if mid > 0:
                        sp_bps = round((asks[0][0] - bids[0][0]) / mid * 10000.0, 2)
                liquidity[sym] = {
                    "symbol": sym,
                    "spread_bps": sp_bps,
                    "bid_depth_shares": int(round(bid_depth)),
                    "ask_depth_shares": int(round(ask_depth)),
                    "total_depth_shares": int(round(tot_depth)),
                    "imbalance_pct": imb,
                    "levels_bid": len(bids),
                    "levels_ask": len(asks),
                    "liquidity_tag": classify_liquidity_tag(sp_bps, tot_depth if tot_depth > 0 else None, is_regular=is_regular),
                }

            # 解析 3: NYSE 官方广度极值（TICK-NYSE / TRIN-NYSE）与 CBOE VIX 实时/最新收盘
            def _idx_snapshot(sym: str, fetch_hist: bool = True) -> dict[str, Any]:
                tk = t_idxs.get(sym)
                live_last = _clean_f(getattr(tk, "last", None)) if tk is not None else None
                live_close = _clean_f(getattr(tk, "close", None)) if tk is not None else None
                if live_last is not None and (
                    (sym == "VIX" and live_last <= 0)
                    or (not is_regular and abs(live_last) < 1e-6)
                ):
                    live_last = None
                out: dict[str, Any] = {"live": round(live_last, 2) if live_last is not None else None}
                if fetch_hist and tk is not None:
                    try:
                        bars = ib.reqHistoricalData(tk.contract, "", "2 D", "1 day", "TRADES", True)
                        if bars:
                            b = bars[-1]
                            out.update({
                                "date": str(b.date),
                                "open": round(float(b.open), 2),
                                "high": round(float(b.high), 2),
                                "low": round(float(b.low), 2),
                                "close": round(float(b.close), 2),
                            })
                    except Exception:
                        pass
                if out.get("close") is None and live_close is not None:
                    out["close"] = round(live_close, 2)
                return out

            tick_info = _idx_snapshot("TICK-NYSE", fetch_hist=True)
            trin_info = _idx_snapshot("TRIN-NYSE", fetch_hist=True)
            vix_info = _idx_snapshot("VIX", fetch_hist=True)
            vix9d_info = _idx_snapshot("VIX9D", fetch_hist=False)
            vix3m_info = _idx_snapshot("VIX3M", fetch_hist=False)

            br_tag, br_note = classify_nyse_breadth(
                tick_low=tick_info.get("low"),
                tick_last=tick_info.get("live") if tick_info.get("live") is not None else tick_info.get("close"),
                trin_last=trin_info.get("live") if trin_info.get("live") is not None else trin_info.get("close"),
                trin_high=trin_info.get("high"),
            )

            return {
                "updated_at": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "ts_et": now_et.strftime("%Y-%m-%d %H:%M"),
                "is_regular": is_regular,
                "source": "ibkr_live",
                "equities": equities,
                "futures": futures,
                "nyse_breadth": {
                    "status_tag": br_tag,
                    "summary": br_note,
                    "tick": tick_info,
                    "trin": trin_info,
                },
                "vix_live": {
                    "VIX": vix_info,
                    "VIX9D": vix9d_info,
                    "VIX3M": vix3m_info,
                },
                "liquidity": liquidity,
            }
        finally:
            for c in q_stks + [c for _, _, c in fut_contracts] + q_idxs:
                try:
                    ib.cancelMktData(c)
                except Exception:
                    pass
            for c, _ in t_l2:
                try:
                    ib.cancelMktDepth(c, isSmartDepth=True)
                except Exception:
                    pass

    return _run_with_ib(_query, client_id=PULSE_CLIENT_ID)


def get_ibkr_live_pulse(force_refresh: bool = False, non_blocking: bool = False) -> dict[str, Any] | None:
    """读取 IBKR 全维度实时脉搏快照（120s 缓存；non_blocking=True 时毫秒返回并后台更新）。"""
    global _PULSE_REFRESHING
    if os.environ.get("IBKR_OPTIONS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return None
    now_ts = time.time()
    cache_ts, cached = _read_pulse_cache()
    is_fresh = cached is not None and 0 <= (now_ts - cache_ts) < PULSE_TTL_SEC

    if not force_refresh and is_fresh and cached is not None:
        return {**cached, "cached": True}

    if not is_ibkr_available():
        # Gateway 关闭时不覆盖历史，若缓存超过 30 分钟则视为离线返回 None
        if cached is not None and 0 <= (now_ts - cache_ts) < 1800:
            return {**cached, "cached": True, "stale": True}
        return None

    if non_blocking:
        with _PULSE_LOCK:
            if not _PULSE_REFRESHING:
                _PULSE_REFRESHING = True

                def _bg() -> None:
                    global _PULSE_REFRESHING
                    try:
                        res = _fetch_pulse_live_once()
                        if res:
                            _write_pulse_cache(time.time(), res)
                    finally:
                        with _PULSE_LOCK:
                            _PULSE_REFRESHING = False

                threading.Thread(target=_bg, name="ibkr-pulse-refresh", daemon=True).start()
        if cached is not None:
            return {**cached, "cached": True, "stale": not is_fresh}
        return None

    res = _fetch_pulse_live_once()
    if res:
        _write_pulse_cache(time.time(), res)
        return {**res, "cached": False}
    return {**cached, "cached": True, "stale": True} if cached is not None else None


def get_ibkr_overnight_futures() -> dict[str, dict[str, Any]] | None:
    """为 `src/data.py::fetch_overnight_futures` 提供实时 CME ES/NQ 23h 期货报价。"""
    pulse = get_ibkr_live_pulse(force_refresh=False, non_blocking=False)
    if not pulse:
        return None
    futs = pulse.get("futures") or {}
    return futs if futs else None


def get_ibkr_live_quote(symbol: str) -> dict[str, Any] | None:
    """为 `src/data.py` 提供 SPY / SOXX / ^VIX 实时或 24h NBBO 报价。"""
    pulse = get_ibkr_live_pulse(force_refresh=False, non_blocking=False)
    if not pulse:
        return None
    ts_et = pulse.get("ts_et") or datetime.now(ET_TZ).strftime("%Y-%m-%d %H:%M")
    if symbol == "^VIX":
        v = ((pulse.get("vix_live") or {}).get("VIX") or {}).get("live")
        if v is not None and v > 0:
            return {"price": float(v), "ts_et": ts_et, "source": "ibkr_cboe"}
        return None
    eq = (pulse.get("equities") or {}).get(symbol.upper())
    if eq and eq.get("last") is not None and eq["last"] > 0:
        return {"price": float(eq["last"]), "ts_et": ts_et, "source": "ibkr_nbbo"}
    return None
