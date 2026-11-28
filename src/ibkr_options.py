"""IBKR OPRA 只读美股期权引擎（主数据源 + 自动静默降级 Yahoo）。

设计原则：
1. 严格只读：强制 `readonly=True`，绝不导入或调用任何下单接口；独立 `client_id=78` 避免与交易客户端冲突。
2. 零阻塞降级：先用 <0.5s 本地 TCP 探测确认 IB Gateway 端口存活，未开启时毫秒级返回 None 交由 yfinance 接管。
3. 盘中/盘后全天候：统一调用 `reqMarketDataType(2)`（Frozen），美股盘中自动走 OPRA 实时流，盘后/周末自动取官方收盘 OPRA Greeks 与报价。
4. 线程安全：`ib_insync` 在后台刷新线程运行时显式绑定独立 asyncio 事件循环，并加锁避免并发抢占 clientId。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
import logging
import math
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import requests
import yaml

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
ET_TZ = ZoneInfo("America/New_York")

DEFAULT_IBKR_HOST = "127.0.0.1"
DEFAULT_IBKR_PORT = 4001
DEFAULT_CLIENT_ID = 78
MAX_BATCH_CONTRACTS = 40
_NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}
_ETF_SYMBOLS = {"SPY", "QQQ", "SMH", "SOXL", "SOXX", "TQQQ", "SQQQ", "SOXS", "IWM"}

_IB_LOCK = threading.Lock()


def _parse_int_oi(v: Any) -> float:
    if v is None:
        return 0.0
    s = str(v).strip().replace(",", "")
    if not s or s in ("--", "N/A", "nan", "None"):
        return 0.0
    try:
        f = float(s)
        return f if math.isfinite(f) and f > 0 else 0.0
    except Exception:
        return 0.0


def fetch_nasdaq_occ_records(
    symbol: str,
    exp_str: str,
    spot_px: float,
    assetclass: str | None = None,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """从 Nasdaq OPRA 公开接口拉取指定到期日的官方 OCC 持仓量（解决 Yahoo 盘后/节假日 OI 清零问题）。"""
    if not symbol or not exp_str or not spot_px or spot_px <= 0:
        return []
    sym = symbol.upper()
    ac = assetclass or ("etf" if sym in _ETF_SYMBOLS else "stocks")
    url = (
        f"https://api.nasdaq.com/api/quote/{sym}/option-chain"
        f"?assetclass={ac}&limit=400&fromdate={exp_str}&todate={exp_str}"
        f"&excode=oprac&callput=callput&money=at&type=all"
    )
    try:
        r = requests.get(url, headers=_NASDAQ_HEADERS, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = ((r.json().get("data") or {}).get("table") or {}).get("rows") or []
    except Exception as e:
        log.debug("Nasdaq OCC 期权链 %s %s 拉取失败: %s", sym, exp_str, e)
        return []

    records: list[dict[str, Any]] = []
    cur_exp = exp_str
    for row in rows:
        grp = (row.get("expirygroup") or "").strip()
        if grp:
            try:
                cur_exp = datetime.strptime(grp, "%B %d, %Y").strftime("%Y-%m-%d")
            except ValueError:
                pass
            continue
        k = _clean_f(str(row.get("strike") or "").replace(",", ""))
        if not k or not (spot_px * 0.85 <= k <= spot_px * 1.15):
            continue
        c_oi = _parse_int_oi(row.get("c_Openinterest"))
        p_oi = _parse_int_oi(row.get("p_Openinterest"))
        if c_oi > 0:
            records.append({"exp": cur_exp, "side": "call", "strike": k, "oi": c_oi, "yf_iv": None})
        if p_oi > 0:
            records.append({"exp": cur_exp, "side": "put", "strike": k, "oi": p_oi, "yf_iv": None})
    return records


def fetch_nasdaq_occ_pcr(symbol: str, exp_str: str, spot_px: float) -> float | None:
    """用 Nasdaq OPRA 官方 OCC 持仓计算指定到期日现价 ±15% 的持仓 Put/Call 比。"""
    recs = fetch_nasdaq_occ_records(symbol, exp_str, spot_px)
    if not recs:
        return None
    call_oi = sum(r["oi"] for r in recs if r["side"] == "call")
    put_oi = sum(r["oi"] for r in recs if r["side"] == "put")
    return round(put_oi / max(call_oi, 1.0), 2) if call_oi > 0 else None


def _clean_f(v: Any) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_gamma(spot: float, strike: float, t_yr: float, iv: float) -> float | None:
    """无股息简化 Black-Scholes Gamma（与 deep_sentiment.py 口径一致）。"""
    if spot <= 0 or strike <= 0 or t_yr <= 0 or iv <= 0:
        return None
    sqrt_t = math.sqrt(t_yr)
    denom = spot * iv * sqrt_t
    if denom <= 0:
        return None
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t_yr) / (iv * sqrt_t)
    g = _norm_pdf(d1) / denom
    return g if math.isfinite(g) and g >= 0 else None


def solve_bs_iv(
    price: float,
    spot: float,
    strike: float,
    t_yr: float,
    is_call: bool,
    r: float = 0.04,
) -> float | None:
    """二分法由期权中间价反推 Black-Scholes 隐含波动率（仅在 IBKR modelGreeks 暂缺时补充）。"""
    if price <= 0 or spot <= 0 or strike <= 0 or t_yr <= 0:
        return None
    disc = math.exp(-r * t_yr)
    intrinsic = max(0.0, spot - strike * disc) if is_call else max(0.0, strike * disc - spot)
    if price <= intrinsic * 1.0001:
        return None

    def _bs_px(sig: float) -> float:
        st = math.sqrt(t_yr)
        d1 = (math.log(spot / strike) + (r + 0.5 * sig * sig) * t_yr) / (sig * st)
        d2 = d1 - sig * st
        if is_call:
            return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
        return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)

    lo, hi = 0.02, 4.0
    if _bs_px(lo) > price or _bs_px(hi) < price:
        return None
    for _ in range(36):
        mid = 0.5 * (lo + hi)
        if _bs_px(mid) < price:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-4:
            break
    iv = 0.5 * (lo + hi)
    return iv if 0.03 <= iv <= 3.5 else None


def load_ibkr_options_config(cfg_path: Path | None = None) -> tuple[str, int, int]:
    """读取只读期权引擎连接参数（host, port, client_id）。"""
    host = os.environ.get("IBKR_OPTIONS_HOST", "").strip() or DEFAULT_IBKR_HOST
    port_env = os.environ.get("IBKR_OPTIONS_PORT", "").strip()
    port = int(port_env) if port_env.isdigit() else DEFAULT_IBKR_PORT
    client_id = DEFAULT_CLIENT_ID

    p = cfg_path or (ROOT / "config.yaml")
    if p.exists():
        try:
            cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            opt_cfg = cfg.get("options_ibkr") or {}
            broker_cfg = cfg.get("broker") or {}
            if not os.environ.get("IBKR_OPTIONS_HOST"):
                host = str(opt_cfg.get("host") or broker_cfg.get("host") or host)
            if not port_env and opt_cfg.get("port"):
                port = int(opt_cfg["port"])
            if opt_cfg.get("client_id"):
                client_id = int(opt_cfg["client_id"])
        except Exception:
            pass
    return host, port, client_id


def is_ibkr_available(
    host: str | None = None,
    port: int | None = None,
    timeout: float = 0.5,
) -> bool:
    """毫秒级 TCP 探测本地 IB Gateway 端口是否开放（关闭时立即返回 False）。"""
    if os.environ.get("IBKR_OPTIONS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return False
    cfg_host, cfg_port, _ = load_ibkr_options_config()
    h = host or cfg_host
    p = port if port is not None else cfg_port
    try:
        with socket.create_connection((h, p), timeout=timeout):
            return True
    except OSError:
        return False


def _run_with_ib(fn, host: str | None = None, port: int | None = None, client_id: int | None = None, timeout: float = 5.0):
    """在独立 asyncio loop 与互斥锁内建立只读 IBKR 会话，结束后确保断开连接。"""
    cfg_host, cfg_port, cfg_cid = load_ibkr_options_config()
    h = host or cfg_host
    p = port if port is not None else cfg_port
    cid = client_id if client_id is not None else cfg_cid

    if not is_ibkr_available(h, p, timeout=0.5):
        return None

    with _IB_LOCK:
        # 后台刷新线程通常没有当前事件循环，必须显式绑定新 loop 给 ib_insync/eventkit 使用
        created_loop = False
        prev_loop = None
        try:
            prev_loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            created_loop = True

        ib = None
        try:
            from ib_insync import IB  # 延迟导入，避免无 ib_insync 环境启动报错

            ib = IB()
            # 静音非致命农场状态提示（2104/2106/2158/2172 等）
            ib.connect(h, p, clientId=cid, readonly=True, timeout=timeout)
            # MarketDataType 2 = Frozen：盘中实时 OPRA，盘后/周末自动返回最新官方收盘快照
            ib.reqMarketDataType(2)
            return fn(ib)
        except Exception as e:
            log.warning("IBKR OPRA 只读查询失败（将自动降级 Yahoo）: %s", e)
            return None
        finally:
            if ib is not None:
                try:
                    if ib.isConnected():
                        ib.disconnect()
                except Exception:
                    pass
            if created_loop:
                try:
                    cur = asyncio.get_event_loop()
                    if not cur.is_closed():
                        cur.close()
                except Exception:
                    pass
                asyncio.set_event_loop(prev_loop)


def _extract_ticker_greeks(
    ticker: Any,
    spot_fallback: float,
    strike: float,
    t_yr: float,
    is_call: bool,
) -> tuple[float | None, float | None, float | None, float | None]:
    """从 IBKR Option Ticker 提取 (iv, gamma, oi, und_price)。"""
    g = getattr(ticker, "modelGreeks", None) or getattr(ticker, "lastGreeks", None) or getattr(ticker, "bidGreeks", None)
    iv = _clean_f(getattr(g, "impliedVol", None)) if g is not None else None
    gamma = _clean_f(getattr(g, "gamma", None)) if g is not None else None
    und_px = _clean_f(getattr(g, "undPrice", None)) if g is not None else None

    if iv is not None and not (0.03 <= iv <= 3.5):
        iv = None
    if gamma is not None and not (0.0 <= gamma <= 2.0):
        gamma = None
    if und_px is not None and und_px <= 0:
        und_px = None

    ref_spot = und_px or spot_fallback

    # 若 modelGreeks 暂缺，尝试由 IBKR OPRA bid/ask 中间价或收盘价反推 IV 与 BS Gamma
    if iv is None:
        bid = _clean_f(getattr(ticker, "bid", None))
        ask = _clean_f(getattr(ticker, "ask", None))
        close_px = _clean_f(getattr(ticker, "close", None))
        mid = None
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            mid = 0.5 * (bid + ask)
        elif close_px is not None and close_px > 0:
            mid = close_px
        if mid is not None and ref_spot > 0:
            iv = solve_bs_iv(mid, ref_spot, strike, t_yr, is_call=is_call)

    if gamma is None and iv is not None and ref_spot > 0:
        gamma = bs_gamma(ref_spot, strike, t_yr, iv)

    oi_raw = getattr(ticker, "callOpenInterest", None) if is_call else getattr(ticker, "putOpenInterest", None)
    oi = _clean_f(oi_raw)
    if oi is not None and oi <= 0:
        oi = None

    return iv, gamma, oi, und_px


def _request_option_tickers_batched(ib: Any, contracts: list[Any], max_wait: float = 3.2) -> list[Any]:
    """分批订阅期权快照/流式 Greeks（每批 <= 40 合约），拿到大部分 Greeks 后提前退出并取消订阅。"""
    if not contracts:
        return []
    results: list[Any] = []
    for i in range(0, len(contracts), MAX_BATCH_CONTRACTS):
        chunk = contracts[i : i + MAX_BATCH_CONTRACTS]
        try:
            qualified = ib.qualifyContracts(*chunk)
        except Exception as e:
            log.debug("IBKR qualifyContracts 批次失败: %s", e)
            continue
        qualified = [c for c in qualified if getattr(c, "conId", 0)]
        if not qualified:
            continue
        tickers = [ib.reqMktData(c, "101", False, False) for c in qualified]
        deadline = time.monotonic() + max_wait
        try:
            while time.monotonic() < deadline:
                ib.sleep(0.35)
                ready = sum(
                    1
                    for t in tickers
                    if (getattr(t, "modelGreeks", None) is not None and _clean_f(getattr(t.modelGreeks, "impliedVol", None)) is not None)
                    or (_clean_f(getattr(t, "bid", None)) is not None and _clean_f(getattr(t, "ask", None)) is not None)
                )
                # 至少等待 1.4s 给 modelGreeks 到达，90% 以上拿到 Greeks 时提前结束
                greeks_ready = sum(
                    1
                    for t in tickers
                    if getattr(t, "modelGreeks", None) is not None
                    and _clean_f(getattr(t.modelGreeks, "gamma", None)) is not None
                )
                if greeks_ready >= max(1, int(len(tickers) * 0.88)):
                    break
                if time.monotonic() >= deadline - 0.8 and ready >= max(1, int(len(tickers) * 0.9)):
                    break
            results.extend(tickers)
        finally:
            for c in qualified:
                try:
                    ib.cancelMktData(c)
                except Exception:
                    pass
    return results


def _select_standard_opt_chain(chains: list[Any], symbol: str) -> Any | None:
    """从 reqSecDefOptParams 返回列表中选出标准 100 股 SMART 期权链。"""
    if not chains:
        return None
    for ch in chains:
        if getattr(ch, "exchange", "") == "SMART" and str(getattr(ch, "multiplier", "100")) == "100" and getattr(ch, "tradingClass", symbol) == symbol:
            return ch
    for ch in chains:
        if getattr(ch, "exchange", "") == "SMART" and str(getattr(ch, "multiplier", "100")) == "100":
            return ch
    return max(chains, key=lambda c: len(getattr(c, "strikes", []) or []))


def estimate_gamma_flip(
    spot_px: float,
    contracts: list[tuple[str, float, float, float, float]],
) -> float | None:
    """在现价 ±10% 区间扫描做市商净 Gamma 零点（Gamma Flip 翻转价位）。

    contracts 每项: (side, strike, oi, t_yr, iv)
    """
    if not spot_px or spot_px <= 0 or not contracts:
        return None
    lo = max(1.0, math.floor(spot_px * 0.90))
    hi = math.ceil(spot_px * 1.10)
    step = max(1.0, round((hi - lo) / 90.0, 1))

    def _gex_at(s: float) -> float:
        tot = 0.0
        for side, k, oi, t_yr, iv in contracts:
            g = bs_gamma(s, k, t_yr, iv)
            if g is not None and g > 0:
                val = g * oi * 100.0 * (s * s) * 0.01 / 1e6
                tot += val if side == "call" else -val
        return tot

    grid: list[float] = []
    cur = float(lo)
    while cur <= hi + 1e-6:
        grid.append(cur)
        cur += step

    vals = [_gex_at(s) for s in grid]
    crossings: list[float] = []
    for i in range(len(grid) - 1):
        v0, v1 = vals[i], vals[i + 1]
        if v0 == 0.0:
            crossings.append(grid[i])
        elif (v0 < 0 < v1) or (v0 > 0 > v1):
            frac = abs(v0) / (abs(v0) + abs(v1))
            crossings.append(grid[i] + frac * (grid[i + 1] - grid[i]))

    if not crossings:
        return None
    best = min(crossings, key=lambda x: abs(x - spot_px))
    return round(best, 1)


def compute_spy_gex_from_records(
    spot_px: float,
    exps: list[str],
    records: list[dict[str, Any]],
    ibkr_greeks_map: dict[tuple[str, str, float], dict[str, float | None]],
    now_d: date | None = None,
) -> dict[str, Any]:
    """纯计算函数：将 OCC 持仓链 + IBKR OPRA 真实 Greeks/IV 融合计算 SPY 净 GEX 与 Put/Call 墙。

    records 每项字段: {"exp": "YYYY-MM-DD", "side": "call"|"put", "strike": float, "oi": float, "yf_iv": float|None}
    ibkr_greeks_map 键: (exp_str, side, round(strike, 2)) -> {"iv": float|None, "gamma": float|None, "oi": float|None, "und_px": float|None}
    """
    if not spot_px or spot_px <= 0 or not exps:
        return {}

    ref_date = now_d or datetime.now(ET_TZ).date()

    # 1) 统计每个到期日来自 IBKR OPRA 的有效隐波中位数，作为长尾小持仓行权价的干净 IV 锚（杜绝 Yahoo 盘后 0.00001 噪音）
    ibkr_iv_by_exp: dict[str, list[float]] = {}
    und_prices: list[float] = []
    for (exp_s, _side, _k), ginfo in ibkr_greeks_map.items():
        iv_v = _clean_f(ginfo.get("iv"))
        if iv_v is not None and 0.05 <= iv_v <= 2.5:
            ibkr_iv_by_exp.setdefault(exp_s, []).append(iv_v)
        up = _clean_f(ginfo.get("und_px"))
        if up is not None and up > 0:
            und_prices.append(up)

    exp_anchor_iv: dict[str, float] = {
        exp_s: float(np.median(vals)) for exp_s, vals in ibkr_iv_by_exp.items() if vals
    }
    global_anchor_iv = float(np.median([v for vals in ibkr_iv_by_exp.values() for v in vals])) if ibkr_iv_by_exp else None
    effective_spot = float(np.median(und_prices)) if und_prices else float(spot_px)

    net_gex_m = 0.0
    gamma_contracts_used = 0
    ibkr_greeks_contracts = 0
    put_oi_by_strike: dict[float, float] = {}
    call_oi_by_strike: dict[float, float] = {}
    total_put_oi = 0.0
    total_call_oi = 0.0
    flip_inputs: list[tuple[str, float, float, float, float]] = []

    # 合并 records 与 IBKR 独有键（当 Yahoo 链完全不可用时，仍可直接由 ibkr_greeks_map 计算）
    seen_keys: set[tuple[str, str, float]] = set()
    merged_rows: list[dict[str, Any]] = []
    for r in records:
        exp_s = str(r["exp"])
        side = str(r["side"])
        k = round(float(r["strike"]), 2)
        key = (exp_s, side, k)
        seen_keys.add(key)
        ginfo = ibkr_greeks_map.get(key) or {}
        oi = _clean_f(ginfo.get("oi")) or _clean_f(r.get("oi")) or 0.0
        merged_rows.append({
            "exp": exp_s,
            "side": side,
            "strike": k,
            "oi": oi,
            "ibkr_gamma": _clean_f(ginfo.get("gamma")),
            "ibkr_iv": _clean_f(ginfo.get("iv")),
            "yf_iv": _clean_f(r.get("yf_iv")),
        })

    for key, ginfo in ibkr_greeks_map.items():
        if key in seen_keys:
            continue
        exp_s, side, k = key
        oi = _clean_f(ginfo.get("oi")) or 0.0
        merged_rows.append({
            "exp": exp_s,
            "side": side,
            "strike": k,
            "oi": oi,
            "ibkr_gamma": _clean_f(ginfo.get("gamma")),
            "ibkr_iv": _clean_f(ginfo.get("iv")),
            "yf_iv": None,
        })

    for r in merged_rows:
        k = r["strike"]
        oi = r["oi"]
        if k <= 0 or oi <= 0:
            continue
        if not (effective_spot * 0.85 <= k <= effective_spot * 1.15):
            continue

        side = r["side"]
        if side == "call":
            total_call_oi += oi
            call_oi_by_strike[k] = call_oi_by_strike.get(k, 0.0) + oi
        else:
            total_put_oi += oi
            put_oi_by_strike[k] = put_oi_by_strike.get(k, 0.0) + oi

        exp_s = r["exp"]
        dte = max(1, (datetime.strptime(exp_s, "%Y-%m-%d").date() - ref_date).days)
        t_yr = dte / 365.0

        gamma = r["ibkr_gamma"]
        used_ibkr = False
        eff_iv = r["ibkr_iv"] if (r["ibkr_iv"] is not None and 0.05 <= r["ibkr_iv"] <= 2.5) else None
        if gamma is not None and gamma > 0:
            used_ibkr = True
            if eff_iv is None:
                eff_iv = exp_anchor_iv.get(exp_s) or global_anchor_iv
        else:
            if eff_iv is not None:
                gamma = bs_gamma(effective_spot, k, t_yr, eff_iv)
                used_ibkr = gamma is not None
            else:
                # 若同期限存在 IBKR 真实隐波锚，优先用 IBKR 隐波曲线估算长尾 Gamma，避免 Yahoo 盘后假 IV 污染
                anchor_iv = exp_anchor_iv.get(exp_s) or global_anchor_iv
                if anchor_iv is not None and 0.05 <= anchor_iv <= 2.5:
                    eff_iv = anchor_iv
                    gamma = bs_gamma(effective_spot, k, t_yr, anchor_iv)
                elif r["yf_iv"] is not None and 0.05 <= r["yf_iv"] <= 2.5:
                    eff_iv = r["yf_iv"]
                    gamma = bs_gamma(effective_spot, k, t_yr, r["yf_iv"])

        if gamma is not None and gamma > 0:
            dollar_gex = gamma * oi * 100.0 * (effective_spot ** 2) * 0.01 / 1e6
            net_gex_m += dollar_gex if side == "call" else -dollar_gex
            gamma_contracts_used += 1
            if used_ibkr:
                ibkr_greeks_contracts += 1
            if eff_iv is not None and 0.05 <= eff_iv <= 2.5:
                flip_inputs.append((side, k, oi, t_yr, eff_iv))

    below_puts = {k: v for k, v in put_oi_by_strike.items() if k <= effective_spot}
    above_calls = {k: v for k, v in call_oi_by_strike.items() if k >= effective_spot}
    put_wall = max(below_puts.items(), key=lambda x: x[1])[0] if below_puts else None
    call_wall = max(above_calls.items(), key=lambda x: x[1])[0] if above_calls else None
    near_pcr_oi = round(total_put_oi / max(total_call_oi, 1.0), 2) if total_call_oi > 0 else None
    gamma_flip = estimate_gamma_flip(effective_spot, flip_inputs) if gamma_contracts_used >= 4 else None
    dist_to_flip_pct = round((effective_spot / gamma_flip - 1.0) * 100.0, 2) if (gamma_flip and gamma_flip > 0) else None

    if gamma_contracts_used == 0:
        gex_val = None
        regime = "隐波缺失，Gamma 数据不足"
    else:
        gex_val = round(net_gex_m, 1)
        regime = (
            "负 Gamma（放大杀跌波动）"
            if net_gex_m < -50.0
            else ("正 Gamma（做市商压制波动）" if net_gex_m > 50.0 else "中性 Gamma 临界区")
        )

    return {
        "expirations": list(exps),
        "spot": round(effective_spot, 2),
        "net_gex_million": gex_val,
        "gamma_contracts_used": gamma_contracts_used,
        "ibkr_greeks_contracts": ibkr_greeks_contracts,
        "gamma_regime": regime,
        "gamma_flip": gamma_flip,
        "dist_to_flip_pct": dist_to_flip_pct,
        "put_wall": round(put_wall, 1) if put_wall else None,
        "call_wall": round(call_wall, 1) if call_wall else None,
        "near_oi_pcr": near_pcr_oi,
        "source": "ibkr_opra" if ibkr_greeks_contracts > 0 else "yahoo",
    }


def fetch_ibkr_spy_gex_and_walls(
    spot_px: float | None,
    occ_exps: list[str] | None = None,
    occ_records: list[dict[str, Any]] | None = None,
    max_ibkr_contracts: int = 44,
) -> dict[str, Any] | None:
    """使用 IBKR OPRA 真实 Greeks 计算 SPY 近 3 期做市商净 Gamma 与期权墙。

    若本地 IB Gateway 未开启或未能拿到有效 OPRA Greeks，返回 None 由调用方自动降级 Yahoo。
    """
    if not spot_px or spot_px <= 0 or not is_ibkr_available():
        return None

    now_d = datetime.now(ET_TZ).date()

    def _query(ib: Any) -> dict[str, Any] | None:
        from ib_insync import Option, Stock

        spy = Stock("SPY", "SMART", "USD")
        ib.qualifyContracts(spy)

        # 读取 SPY 证券基准价（非常规盘期权停留在上一收盘价，优先用外部传入的 spot_px 或 IBKR close）
        st = ib.reqMktData(spy, "", False, False)
        ib.sleep(0.8)
        ib_close = _clean_f(getattr(st, "close", None))
        ib_mp = _clean_f(st.marketPrice()) if hasattr(st, "marketPrice") else None
        ib.cancelMktData(spy)
        anchor_spot = float(spot_px) if spot_px and spot_px > 0 else (ib_close or ib_mp or 0.0)
        if anchor_spot <= 0:
            return None

        exps = list(occ_exps or [])
        records = list(occ_records or [])

        # 若未传入 OCC 到期日列表（例如 Yahoo 限流时），直接从 IBKR 拉取近 3 个到期日与平值附近行权价
        selected_targets: list[tuple[str, str, float]] = []
        if exps and records:
            # 挑出距离现价 ±10% 内持仓量最大的前 max_ibkr_contracts 个核心合约向 IBKR 拉取真实 Greeks
            candidates = [
                r
                for r in records
                if (r.get("oi") or 0) > 0 and anchor_spot * 0.90 <= float(r["strike"]) <= anchor_spot * 1.10
            ]
            # 过滤今天已过期的 0DTE 避免盘后无效合约，但保留所有 >= 今日的合法到期日
            valid_exps = [e for e in exps if (datetime.strptime(e, "%Y-%m-%d").date() - now_d).days >= 0]
            if not valid_exps:
                valid_exps = exps
            candidates = [r for r in candidates if r["exp"] in valid_exps]
            # 保证每个到期日都至少分配到若干高 OI 合约 + 平值合约
            per_exp_quota = max(8, max_ibkr_contracts // max(1, len(valid_exps)))
            picked: set[tuple[str, str, float]] = set()
            for exp_s in valid_exps:
                exp_rows = [r for r in candidates if r["exp"] == exp_s]
                exp_rows.sort(key=lambda x: float(x.get("oi") or 0), reverse=True)
                for r in exp_rows[:per_exp_quota]:
                    key = (exp_s, str(r["side"]), round(float(r["strike"]), 2))
                    if key not in picked:
                        picked.add(key)
                        selected_targets.append(key)
            # 若某到期日 OI 全 0（如休市重置），补入最贴近现价的 ATM 合约拿真实 IV
            for exp_s in valid_exps:
                if not any(t[0] == exp_s for t in selected_targets):
                    atm_k = float(round(anchor_spot))
                    for dk in (-2.0, 0.0, 2.0):
                        for side in ("call", "put"):
                            selected_targets.append((exp_s, side, atm_k + dk))
            selected_targets = selected_targets[:max_ibkr_contracts]
        else:
            chains = ib.reqSecDefOptParams(spy.symbol, "", spy.secType, spy.conId)
            ch = _select_standard_opt_chain(chains, "SPY")
            if ch is None:
                return None
            raw_exps = sorted(getattr(ch, "expirations", []) or [])
            future_exps = []
            for e in raw_exps:
                try:
                    d = datetime.strptime(e, "%Y%m%d").date()
                    if (d - now_d).days >= 1:
                        future_exps.append(d.strftime("%Y-%m-%d"))
                except ValueError:
                    continue
            exps = future_exps[:3]
            strikes = sorted(float(k) for k in (getattr(ch, "strikes", []) or []) if anchor_spot * 0.94 <= float(k) <= anchor_spot * 1.06)
            strikes.sort(key=lambda k: abs(k - anchor_spot))
            pick_strikes = strikes[:6]
            for exp_s in exps:
                for k in pick_strikes:
                    selected_targets.append((exp_s, "call", round(k, 2)))
                    selected_targets.append((exp_s, "put", round(k, 2)))
            selected_targets = selected_targets[:max_ibkr_contracts]

        if not selected_targets:
            return None

        opt_contracts = []
        target_meta: list[tuple[str, str, float, float]] = []
        for exp_s, side, k in selected_targets:
            exp_ib = exp_s.replace("-", "")
            right = "C" if side == "call" else "P"
            dte = max(1, (datetime.strptime(exp_s, "%Y-%m-%d").date() - now_d).days)
            opt_contracts.append(Option("SPY", exp_ib, float(k), right, "SMART", multiplier="100", currency="USD"))
            target_meta.append((exp_s, side, float(k), dte / 365.0))

        tickers = _request_option_tickers_batched(ib, opt_contracts, max_wait=3.5)
        if not tickers:
            return None

        ibkr_greeks_map: dict[tuple[str, str, float], dict[str, float | None]] = {}
        for t in tickers:
            c = t.contract
            raw_exp = str(getattr(c, "lastTradeDateOrContractMonth", ""))
            if len(raw_exp) == 8:
                exp_s = f"{raw_exp[:4]}-{raw_exp[4:6]}-{raw_exp[6:8]}"
            else:
                continue
            side = "call" if getattr(c, "right", "") == "C" else "put"
            k = round(float(getattr(c, "strike", 0.0)), 2)
            dte = max(1, (datetime.strptime(exp_s, "%Y-%m-%d").date() - now_d).days)
            iv, gamma, oi, und_px = _extract_ticker_greeks(t, anchor_spot, k, dte / 365.0, is_call=(side == "call"))
            if iv is not None or gamma is not None or oi is not None:
                ibkr_greeks_map[(exp_s, side, k)] = {
                    "iv": iv,
                    "gamma": gamma,
                    "oi": oi,
                    "und_px": und_px,
                }

        if not ibkr_greeks_map:
            return None

        res = compute_spy_gex_from_records(
            spot_px=anchor_spot,
            exps=exps,
            records=records,
            ibkr_greeks_map=ibkr_greeks_map,
            now_d=now_d,
        )
        if not res or res.get("ibkr_greeks_contracts", 0) <= 0:
            return None
        return res

    return _run_with_ib(_query)


def fetch_ibkr_cross_symbol_temp(
    symbols_meta: list[tuple[str, str]],
    spots: dict[str, float | None],
    occ_pcr_fetcher=None,
) -> dict[str, dict[str, Any]] | None:
    """单次 IBKR 只读会话批量拉取跨品种（SPY/AAPL/SMH/SOXL）平值隐波（ATM IV）与 PCR。

    返回 `{symbol: item_dict}`；若 IB Gateway 未开启则返回 None 由调用方走 Yahoo。
    """
    if not symbols_meta or not is_ibkr_available():
        return None

    now_d = datetime.now(ET_TZ).date()

    def _query(ib: Any) -> dict[str, dict[str, Any]] | None:
        from ib_insync import Option, Stock

        sym_list = [s for s, _ in symbols_meta]
        stock_objs = [Stock(s, "SMART", "USD") for s in sym_list]
        qualified_stocks = ib.qualifyContracts(*stock_objs)
        stock_map = {c.symbol: c for c in qualified_stocks if getattr(c, "conId", 0)}
        if not stock_map:
            return None

        # 1) 订阅正股 106 (30日隐含波动率) + 101 (总期权持仓) 作为可靠基线与锚定现价
        stk_tickers = {sym: ib.reqMktData(c, "101,106", False, False) for sym, c in stock_map.items()}
        ib.sleep(1.6)
        stk_info: dict[str, dict[str, float | None]] = {}
        for sym, tk in stk_tickers.items():
            iv30 = _clean_f(getattr(tk, "impliedVolatility", None))
            close_px = _clean_f(getattr(tk, "close", None))
            mp_px = _clean_f(tk.marketPrice()) if hasattr(tk, "marketPrice") else None
            c_oi = _clean_f(getattr(tk, "callOpenInterest", None))
            p_oi = _clean_f(getattr(tk, "putOpenInterest", None))
            stk_info[sym] = {
                "iv30": iv30 if (iv30 is not None and 0.05 <= iv30 <= 3.5) else None,
                "spot": _clean_f(spots.get(sym)) or close_px or mp_px,
                "close": close_px,
                "call_oi": c_oi if (c_oi is not None and c_oi > 0) else None,
                "put_oi": p_oi if (p_oi is not None and p_oi > 0) else None,
            }
            try:
                ib.cancelMktData(stock_map[sym])
            except Exception:
                pass

        # 2) 为每个标的选最近一个 DTE >= 4 常规到期日 + 最贴近现价的 2 个行权价（每标的仅 4 张合约）
        opt_contracts = []
        chosen_exp: dict[str, tuple[str, int]] = {}
        for sym in sym_list:
            c = stock_map.get(sym)
            ref_spot = (stk_info.get(sym) or {}).get("spot")
            if c is None or not ref_spot or ref_spot <= 0:
                continue
            try:
                chains = ib.reqSecDefOptParams(c.symbol, "", c.secType, c.conId)
            except Exception:
                continue
            ch = _select_standard_opt_chain(chains, sym)
            if ch is None:
                continue
            raw_exps = sorted(getattr(ch, "expirations", []) or [])
            clean_exps: list[tuple[str, int]] = []
            all_parsed: list[tuple[str, int]] = []
            for e in raw_exps:
                try:
                    d = datetime.strptime(e, "%Y%m%d").date()
                    dte = (d - now_d).days
                    iso = d.strftime("%Y-%m-%d")
                    if dte >= 0:
                        all_parsed.append((iso, dte))
                    if dte >= 4:
                        clean_exps.append((iso, dte))
                except ValueError:
                    continue
            pick_exp = (clean_exps or all_parsed)[0] if (clean_exps or all_parsed) else None
            if pick_exp is None:
                continue
            exp_iso, dte = pick_exp
            chosen_exp[sym] = (exp_iso, dte)

            strikes = [float(k) for k in (getattr(ch, "strikes", []) or []) if ref_spot * 0.90 <= float(k) <= ref_spot * 1.10]
            # 优先使用整数行权价（避免部分周度期权不支持 0.5 档触发 Error 200）
            int_strikes = [k for k in strikes if abs(k - round(k)) < 1e-6]
            pick_pool = int_strikes if len(int_strikes) >= 2 else strikes
            pick_pool.sort(key=lambda k: abs(k - ref_spot))
            for k in pick_pool[:2]:
                opt_contracts.append(Option(sym, exp_iso.replace("-", ""), k, "C", "SMART", multiplier="100", currency="USD"))
                opt_contracts.append(Option(sym, exp_iso.replace("-", ""), k, "P", "SMART", multiplier="100", currency="USD"))

        tickers = _request_option_tickers_batched(ib, opt_contracts, max_wait=3.5)

        ivs_by_sym: dict[str, list[float]] = {s: [] for s in sym_list}
        leg_px_by_sym: dict[str, dict[float, dict[str, float]]] = {s: {} for s in sym_list}
        for tk in tickers:
            c = tk.contract
            sym = getattr(c, "symbol", "")
            if sym not in chosen_exp:
                continue
            _, dte = chosen_exp[sym]
            ref_spot = (stk_info.get(sym) or {}).get("spot") or 0.0
            k_val = float(getattr(c, "strike", 0.0))
            right = getattr(c, "right", "")
            iv, _, _, _ = _extract_ticker_greeks(
                tk,
                ref_spot,
                k_val,
                max(1, dte) / 365.0,
                is_call=(right == "C"),
            )
            if iv is not None and 0.05 <= iv <= 3.5:
                ivs_by_sym[sym].append(iv * 100.0)
            # 提取平值合约价格用于计算华尔街跨式隐含波动幅度（0.85 × ATM Straddle / Spot）
            bid = _clean_f(getattr(tk, "bid", None))
            ask = _clean_f(getattr(tk, "ask", None))
            mg = getattr(tk, "modelGreeks", None)
            opt_px = _clean_f(getattr(mg, "optPrice", None)) if mg is not None else None
            cls_px = _clean_f(getattr(tk, "close", None))
            leg_px = (0.5 * (bid + ask)) if (bid and ask and bid > 0 and ask >= bid) else (opt_px or cls_px)
            if leg_px and leg_px > 0 and right in ("C", "P"):
                leg_px_by_sym[sym].setdefault(k_val, {})[right] = leg_px

        out: dict[str, dict[str, Any]] = {}
        for sym, lbl in symbols_meta:
            info = stk_info.get(sym) or {}
            exp_iso, dte = chosen_exp.get(sym, (None, None))
            atm_iv: float | None = None
            iv_basis = "ibkr_opra"
            if ivs_by_sym.get(sym):
                atm_iv = round(float(np.median(ivs_by_sym[sym])), 1)
            elif info.get("iv30") is not None:
                atm_iv = round(float(info["iv30"]) * 100.0, 1)
                iv_basis = "ibkr_opra_iv30"

            # 跨式隐含波动幅度（优先用同执行价双腿实盘价，缺失时由 ATM IV * sqrt(DTE/365) 补算）
            imp_move_pct: float | None = None
            imp_move_usd: float | None = None
            ref_spot = info.get("spot")
            if ref_spot and ref_spot > 0:
                both_k = [k for k, d in leg_px_by_sym.get(sym, {}).items() if "C" in d and "P" in d]
                if both_k:
                    best_k = min(both_k, key=lambda k: abs(k - ref_spot))
                    straddle = leg_px_by_sym[sym][best_k]["C"] + leg_px_by_sym[sym][best_k]["P"]
                    if straddle > 0:
                        imp_move_usd = round(0.85 * straddle, 2)
                        imp_move_pct = round((0.85 * straddle / ref_spot) * 100.0, 1)
                elif atm_iv is not None and dte and dte > 0:
                    imp_move_pct = round(atm_iv * math.sqrt(dte / 365.0), 1)
                    imp_move_usd = round(ref_spot * imp_move_pct / 100.0, 2)

            oi_pcr: float | None = None
            if info.get("call_oi") and info.get("put_oi"):
                oi_pcr = round(float(info["put_oi"]) / max(float(info["call_oi"]), 1.0), 2)
            elif occ_pcr_fetcher is not None and exp_iso and info.get("spot"):
                try:
                    oi_pcr = occ_pcr_fetcher(sym, exp_iso, float(info["spot"]))
                except Exception:
                    oi_pcr = None

            if atm_iv is not None:
                out[sym] = {
                    "symbol": sym,
                    "label": lbl,
                    "spot": round(float(info["spot"]), 2) if info.get("spot") else None,
                    "atm_iv_pct": atm_iv,
                    "implied_move_pct": imp_move_pct,
                    "implied_move_usd": imp_move_usd,
                    "oi_pcr": oi_pcr,
                    "exp": exp_iso,
                    "dte": dte,
                    "source": iv_basis,
                }
        return out or None

    return _run_with_ib(_query)
