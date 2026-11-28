"""数据源 - 拉所有打分需要的指标（含逐因子来源追踪与异尺度代理缓存防污染保护）。

针对每 5 分钟盘中刷新做了双重防限流优化：
  1) 5 个 Yahoo 标的（^VIX / ^VIX3M / ^VVIX / SPY / SOXX）合并为单次批量 yf.download 请求；
  2) HY Spread 与 52 周最高点按美东日期本地缓存（每天仅拉 1 次）；
  3) 当 Yahoo 失效切到备用源时，显式返回 `(df, source, same_scale, is_t_minus_1)` 元组：
     异尺度代理（如 SPX.SPI 指数点位或半导体龙头篮子）严格用自身 252 日序列算回撤，绝不读写 `high_52w` 缓存！
"""
from __future__ import annotations

import json
import logging
import os
import math
import exchange_calendars as xcals
import time
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

from src.us_sessions import ET, detect_us_session_mode
from src.us_daily import preferred_daily
from src.us_fallback import (
    FallbackResult,
    fetch_us_fallback,
    human_source_label,
    is_primary_source,
)

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CACHE_FILE = ROOT / "data" / ".daily_cache.json"
FG_CACHE_TTL_SEC = 900  # CNN 恐贪指数缓存 15 分钟，且同日超时自动回退缓存防降级


def _today_et() -> str:
    return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def _load_daily_cache() -> dict:
    today = _today_et()
    if CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if data.get("date") == today:
                return data
        except Exception:
            pass
    return {
        "date": today,
        "high_52w": {},
        "hy_spread": None,
        "hy_spread_20d_change": None,
        "fear_greed": None,
        "fear_greed_ts": 0.0,
    }


def _save_daily_cache(cache: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = CACHE_FILE.with_name(f"{CACHE_FILE.name}.{os.getpid()}.tmp")
        tmp_file.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_file.replace(CACHE_FILE)
    except Exception as e:
        log.warning("写入日缓存失败: %s", e)


def _retry(fn, attempts: int = 3, base_delay: float = 1.5, label: str = ""):
    last_err = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if i < attempts - 1:
                delay = base_delay * (i + 1)
                log.warning("%s 第 %d 次失败 (%s)，%.1fs 后重试", label or "fetch", i + 1, e, delay)
                time.sleep(delay)
    raise last_err


def _patch_trailing_nan_close(symbol: str, hist: pd.DataFrame) -> pd.DataFrame:
    """修复 Yahoo 隔夜清算窗口日线末行 Open/High/Low 已出但 Close=NaN 的偶发空值，用当日 1h 收盘补齐。"""
    if hist is None or hist.empty or "Close" not in hist.columns:
        return hist
    last_idx = hist.index[-1]
    if pd.notna(hist.loc[last_idx, "Close"]):
        return hist
    try:
        intra = yf.Ticker(symbol).history(period="5d", interval="1h", auto_adjust=False)
        if not intra.empty and "Close" in intra.columns:
            last_day = pd.Timestamp(last_idx).strftime("%Y-%m-%d")
            day_bars = intra[intra.index.strftime("%Y-%m-%d") == last_day]["Close"].dropna()
            if not day_bars.empty:
                hist = hist.copy()
                hist.loc[last_idx, "Close"] = float(day_bars.iloc[-1])
    except Exception:
        pass
    return hist


def _yahoo_history_with_meta(symbol: str, period: str = "1y") -> FallbackResult:
    """单标的拉取并返回显式 `FallbackResult(df, source, label, same_scale, is_t_minus_1)`，不依赖易丢失的 DataFrame.attrs。"""
    primary = preferred_daily([symbol], period, adjusted=False, live_scan=True).get(symbol)
    if primary is not None:
        return FallbackResult(primary, "gangtise_daily", "Gangtise 日线", True)
    periods_to_try = [period]
    if period == "5d":
        periods_to_try.append("1mo")

    def _fetch() -> pd.DataFrame:
        for p in periods_to_try:
            t = yf.Ticker(symbol)
            hist = t.history(period=p, auto_adjust=False)
            if not hist.empty:
                patched = _patch_trailing_nan_close(symbol, hist)
                if not patched["Close"].dropna().empty:
                    return patched
        dl = yf.download(symbol, period="1mo", auto_adjust=False, progress=False, threads=False)
        if dl is not None and not dl.empty:
            if isinstance(dl.columns, pd.MultiIndex):
                dl.columns = dl.columns.get_level_values(0)
            patched = _patch_trailing_nan_close(symbol, dl)
            if not patched["Close"].dropna().empty:
                return patched
        raise RuntimeError(f"yahoo: {symbol} 没数据 (tried {periods_to_try})")

    try:
        df = _retry(_fetch, attempts=2, base_delay=1.5, label=f"yahoo:{symbol}")
        return FallbackResult(df=df, source="yahoo", label="Yahoo 主源", same_scale=True, is_t_minus_1=False, is_proxy=False)
    except Exception as e:
        log.warning("Yahoo 主源 (%s, %s) 异常 (%s)，自动切换至多级备用容灾源...", symbol, period, e)
        fb = fetch_us_fallback(symbol, period=period)
        if fb is not None and not fb.df["Close"].dropna().empty:
            log.info("备用容灾源 [%s] 已成功接管 %s (%d 行, same_scale=%s)", fb.source, symbol, len(fb.df), fb.same_scale)
            return fb
        raise


def _yahoo_history(symbol: str, period: str = "1y") -> pd.DataFrame:
    return _yahoo_history_with_meta(symbol, period=period).df


def _yahoo_batch_5d(symbols: list[str]) -> dict[str, pd.DataFrame]:
    """将多个 Yahoo 标的合并为 1 次批量下载请求，大幅降低 5 分钟轮询的限流风险。"""
    out: dict[str, pd.DataFrame] = {}
    unique_syms = [s for s in dict.fromkeys(symbols) if s]
    out = preferred_daily(unique_syms, "5d", adjusted=False, live_scan=True)
    for frame in out.values():
        frame.attrs["source"] = "gangtise_daily"
    unique_syms = [s for s in unique_syms if s not in out]
    if not unique_syms:
        return out
    try:
        raw = yf.download(
            unique_syms,
            period="5d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=False,
        )
        if raw.empty:
            return out
        if isinstance(raw.columns, pd.MultiIndex):
            lvl0 = set(raw.columns.get_level_values(0))
            for sym in unique_syms:
                if sym in lvl0:
                    sub = raw[sym].dropna(how="all")
                    if not sub.empty and "Close" in sub.columns:
                        patched = _patch_trailing_nan_close(sym, sub)
                        if not patched["Close"].dropna().empty:
                            out[sym] = patched
        elif len(unique_syms) == 1:
            sub = raw.dropna(how="all")
            if not sub.empty:
                patched = _patch_trailing_nan_close(unique_syms[0], sub)
                if not patched["Close"].dropna().empty:
                    out[unique_syms[0]] = patched
    except Exception as e:
        log.warning("Yahoo 批量拉取失败，将回退单标的拉取: %s", e)
    return out


def fetch_vix_info(batch: dict[str, pd.DataFrame] | None = None) -> dict:
    """拉取 VIX 当前值、前收与数据来源元信息。"""
    hist = batch.get("^VIX") if batch else None
    if hist is not None and not hist["Close"].dropna().empty:
        src, is_t1 = hist.attrs.get("source", "yahoo"), False
    else:
        res = _yahoo_history_with_meta("^VIX", "5d")
        hist, src, is_t1 = res.df, res.source, res.is_t_minus_1
    closes = hist["Close"].dropna()
    vix = float(closes.iloc[-1])
    vix_prev = float(closes.iloc[-2]) if len(closes) >= 2 else None
    change_pct = round(vix / vix_prev - 1, 4) if (vix_prev and vix_prev > 0) else None
    return {
        "vix": vix,
        "quote_asof": pd.Timestamp(closes.index[-1]).date().isoformat(),
        "vix_prev": vix_prev,
        "vix_change_pct": change_pct,
        "source": src,
        "is_t_minus_1": is_t1,
    }


def fetch_vix() -> float:
    return fetch_vix_info()["vix"]


def fetch_vix3m_info(batch: dict[str, pd.DataFrame] | None = None) -> dict:
    try:
        hist = batch.get("^VIX3M") if batch else None
        if hist is not None and not hist["Close"].dropna().empty:
            closes = hist["Close"].dropna()
            return {"value": float(closes.iloc[-1]), "quote_asof": pd.Timestamp(closes.index[-1]).date().isoformat(),
                    "source": hist.attrs.get("source", "yahoo"), "is_t_minus_1": False}
        res = _yahoo_history_with_meta("^VIX3M", "5d")
        return {
            "value": float(res.df["Close"].dropna().iloc[-1]),
            "quote_asof": pd.Timestamp(res.df["Close"].dropna().index[-1]).date().isoformat(),
            "source": res.source,
            "is_t_minus_1": res.is_t_minus_1,
        }
    except Exception as e:
        log.warning("VIX3M 拉取失败: %s", e)
        return {"value": None, "source": "missing", "is_t_minus_1": False}


def fetch_vix3m(batch: dict[str, pd.DataFrame] | None = None) -> float | None:
    return fetch_vix3m_info(batch=batch)["value"]


def fetch_vvix_info(batch: dict[str, pd.DataFrame] | None = None) -> dict:
    try:
        hist = batch.get("^VVIX") if batch else None
        if hist is not None and not hist["Close"].dropna().empty:
            closes = hist["Close"].dropna()
            return {"value": float(closes.iloc[-1]), "quote_asof": pd.Timestamp(closes.index[-1]).date().isoformat(),
                    "source": hist.attrs.get("source", "yahoo"), "is_t_minus_1": False}
        res = _yahoo_history_with_meta("^VVIX", "5d")
        return {
            "value": float(res.df["Close"].dropna().iloc[-1]),
            "quote_asof": pd.Timestamp(res.df["Close"].dropna().index[-1]).date().isoformat(),
            "source": res.source,
            "is_t_minus_1": res.is_t_minus_1,
        }
    except Exception as e:
        log.warning("VVIX 拉取失败: %s", e)
        return {"value": None, "source": "missing", "is_t_minus_1": False}


def fetch_vvix(batch: dict[str, pd.DataFrame] | None = None) -> float | None:
    return fetch_vvix_info(batch=batch)["value"]


def fetch_drawdown(
    symbol: str = "SPY",
    cache: dict | None = None,
    batch: dict[str, pd.DataFrame] | None = None,
) -> dict:
    """52w 高点回撤。
    关键安全门禁：当触发异尺度代理（`same_scale=False`，例如 SPX.SPI ~7201 点代理 SPY ~$718，或半导体龙头篮子代理 SOXX）时，
    强制使用代理自身近 252 个交易日最高点计算回撤，严禁与 `cache['high_52w']` 混算，也严禁回写污染缓存！
    """
    high_cache = cache.get("high_52w", {}) if cache is not None else {}
    cached_high = high_cache.get(symbol)

    batch_hist = batch.get(symbol) if batch else None
    if cached_high is not None and batch_hist is not None and not batch_hist["Close"].dropna().empty:
        closes = batch_hist["Close"].dropna()
        last = float(closes.iloc[-1])
        high = max(float(cached_high), float(batch_hist["High"].dropna().max()))
        if cache is not None and high > float(cached_high):
            cache.setdefault("high_52w", {})[symbol] = high
        market_date = pd.Timestamp(closes.index[-1]).strftime("%Y-%m-%d")
        return {
            "symbol": symbol,
            "last": last,
            "high_52w": high,
            "drawdown_pct": last / high - 1.0,
            "market_date": market_date,
            "source": batch_hist.attrs.get("source", "yahoo"),
            "same_scale": True,
            "is_proxy": False,
        }

    # 无可用批量现价，或尚未建立当日 52w 缓存
    req_period = "5d" if cached_high is not None else "1y"
    res = _yahoo_history_with_meta(symbol, req_period)
    hist = res.df
    closes = hist["Close"].dropna()
    last = float(closes.iloc[-1])
    market_date = pd.Timestamp(closes.index[-1]).strftime("%Y-%m-%d")

    if not res.same_scale:
        # 异尺度代理序列：若代理序列不足 200 行，主动重拉 1y 完整代理序列；只用代理自身 252 日高点算回撤，绝不碰缓存
        if len(closes) < 200:
            res_full = _yahoo_history_with_meta(symbol, "1y")
            if not res_full.same_scale and len(res_full.df["Close"].dropna()) > len(closes):
                hist = res_full.df
                closes = hist["Close"].dropna()
                last = float(closes.iloc[-1])
                market_date = pd.Timestamp(closes.index[-1]).strftime("%Y-%m-%d")
        high_col = hist["High"].dropna().tail(252) if "High" in hist.columns else closes.tail(252)
        proxy_high = max(float(high_col.max()), last)
        return {
            "symbol": symbol,
            "last": last,
            "high_52w": proxy_high,
            "drawdown_pct": last / proxy_high - 1.0,
            "market_date": market_date,
            "source": res.source,
            "same_scale": False,
            "is_proxy": True,
        }

    # 同尺度序列（Yahoo 主源或腾讯美股同口径 ETF）
    if cached_high is not None:
        high = max(float(cached_high), float(hist["High"].dropna().max()))
        if cache is not None and high > float(cached_high):
            cache.setdefault("high_52w", {})[symbol] = high
    else:
        high = max(float(hist["High"].dropna().tail(252).max()), last)
        if cache is not None:
            cache.setdefault("high_52w", {})[symbol] = high

    return {
        "symbol": symbol,
        "last": last,
        "high_52w": high,
        "drawdown_pct": last / high - 1.0,
        "market_date": market_date,
        "source": res.source,
        "same_scale": True,
        "is_proxy": False,
    }


def fetch_tech_drawdown(
    symbol: str = "SOXX",
    cache: dict | None = None,
    batch: dict[str, pd.DataFrame] | None = None,
) -> dict | None:
    """半导体/科技板块 52w 高点回撤（辅助指标，失败时优雅降级返回 None）。"""
    try:
        return fetch_drawdown(symbol, cache=cache, batch=batch)
    except Exception as e:
        log.warning("%s 回撤拉取失败: %s", symbol, e)
        return None


def fetch_hy_spread_info(cache: dict | None = None) -> dict:
    """ICE BofA US High Yield OAS - FRED 公开 CSV（日更缓存，返回当前值 + 近 20 日扩张幅度）。"""
    if (
        cache is not None
        and cache.get("hy_spread") is not None
        and cache.get("hy_spread_20d_change") is not None
    ):
        return {
            "hy_spread": float(cache["hy_spread"]),
            "hy_spread_20d_change": float(cache["hy_spread_20d_change"]),
            "quote_asof": cache.get("hy_spread_asof"),
            "source": "fred_cached",
        }

    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2"

    def _fetch():
        # 优先使用官方 FRED JSON API（若配置了 FRED_API_KEY 或 fred.local.yaml），否则优雅回退公开 CSV
        try:
            from src.macro_liquidity import fetch_fred_series, load_fred_api_key
            api_key = load_fred_api_key()
            if api_key:
                s = fetch_fred_series("BAMLH0A0HYM2", api_key, start="2024-01-01")
                if s is not None and not s.empty:
                    cur = float(s.iloc[-1])
                    chg_20d = round(cur - float(s.iloc[-21]), 3) if len(s) >= 21 else None
                    return cur, chg_20d, s.index[-1].strftime("%Y-%m-%d")
        except Exception:
            pass
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        df = pd.read_csv(StringIO(r.text))
        df.columns = ["date", "value"]
        df["value"] = pd.to_numeric(df["value"], errors="coerce")
        df = df.dropna()
        if df.empty:
            return None, None, None
        cur = float(df["value"].iloc[-1])
        chg_20d = round(cur - float(df["value"].iloc[-21]), 3) if len(df) >= 21 else None
        return cur, chg_20d, str(df["date"].iloc[-1])

    try:
        val, chg_20d, quote_asof = _retry(_fetch, attempts=2, base_delay=2.0, label="FRED:HY")
        if cache is not None and val is not None:
            cache["hy_spread"] = val
            cache["hy_spread_20d_change"] = chg_20d
            cache["hy_spread_asof"] = quote_asof
        return {"hy_spread": val, "hy_spread_20d_change": chg_20d, "quote_asof": quote_asof, "source": "fred"}
    except Exception as e:
        log.warning("FRED HY Spread 拉取失败: %s", e)
        if cache is not None and cache.get("hy_spread") is not None:
            return {
                "hy_spread": float(cache["hy_spread"]),
                "hy_spread_20d_change": cache.get("hy_spread_20d_change"),
                "source": "fred_cached",
                "quote_asof": cache.get("hy_spread_asof"),
            }
        return {"hy_spread": None, "hy_spread_20d_change": None, "source": "missing"}


def fetch_hy_spread(cache: dict | None = None) -> float | None:
    return fetch_hy_spread_info(cache=cache)["hy_spread"]


def fetch_fear_greed(cache: dict | None = None) -> dict | None:
    """CNN Fear & Greed Index - dataviz 公开 JSON 接口（带 15 分钟缓存与同日超时回退）。"""
    now_ts = time.time()
    cached_fg = cache.get("fear_greed") if isinstance(cache, dict) else None
    cached_ts = float(cache.get("fear_greed_ts") or 0.0) if isinstance(cache, dict) else 0.0
    if isinstance(cached_fg, dict) and (now_ts - cached_ts) < FG_CACHE_TTL_SEC:
        return {**cached_fg, "source": "cnn"}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        ),
        "Accept": "application/json",
    }

    def _fetch():
        r = requests.get(
            "https://production.dataviz.cnn.io/index/fearandgreed/graphdata/",
            headers=headers,
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        cur = data["fear_and_greed"]
        return {
            "score": float(cur["score"]),
            "quote_asof": cur.get("timestamp"),
            "rating": cur["rating"],
            "previous_close": float(cur.get("previous_close", cur["score"])),
        }

    try:
        fg = _retry(_fetch, attempts=2, base_delay=2.0, label="CNN:F&G")
        if isinstance(cache, dict) and fg is not None:
            cache["fear_greed"] = fg
            cache["fear_greed_ts"] = now_ts
        return {**fg, "source": "cnn"} if fg else None
    except Exception as e:
        log.warning("CNN F&G 拉取失败: %s", e)
        if isinstance(cached_fg, dict):
            log.info("CNN F&G 超时，回退复用同日缓存值: %.1f", cached_fg.get("score", 0.0))
            return {**cached_fg, "source": "cnn_cached"}
        return None


def fetch_etf_quotes(symbols: list[str]) -> dict:
    """拉一组 ETF 的当前价 + 52w 高点 + 距高点回撤。"""
    out = {}
    for sym in symbols:
        try:
            dd = fetch_drawdown(sym, cache=None, batch=None)
            out[sym] = {
                "last": round(dd["last"], 2),
                "high_52w": round(dd["high_52w"], 2),
                "drawdown_pct": round(dd["drawdown_pct"], 4),
            }
        except Exception as e:
            log.warning("ETF %s 拉取失败: %s", sym, e)
            out[sym] = None
    return out


def summarize_sources(sources: dict[str, str], source_flags: dict[str, dict] | None = None) -> dict:
    """生成用于网页与推送的逐因子来源摘要（识别有几项由备用源接管，及是否含 T-1 / 代理）。"""
    factor_names = {
        "vix": "VIX",
        "fear_greed": "F&G",
        "drawdown": "SPY回撤",
        "vix_term": "期限结构",
        "tech_drawdown": "SOXX回撤",
        "hy_spread": "HY利差",
        "vvix": "VVIX",
    }
    fallback_items: list[str] = []
    primary_count = 0
    total_present = 0
    fallback_pairs: list[str] = []
    for k in ("vix", "fear_greed", "drawdown", "vix_term", "tech_drawdown", "hy_spread", "vvix"):
        src = sources.get(k)
        if not src or src == "missing":
            continue
        total_present += 1
        if is_primary_source(src):
            primary_count += 1
        else:
            fallback_items.append(f"{factor_names.get(k, k)}→{human_source_label(src)}")
            fallback_pairs.append(f"{k}:{src}")

    fallback_count = len(fallback_items)
    # 签名仅纳入真正由非主源接管的因子对，避免主源内部 fred / fred_cached 或 cnn / cnn_cached 日切造成多余推送！
    signature = "|".join(sorted(fallback_pairs)) if fallback_count > 0 else "ALL_PRIMARY"
    return {
        "primary_count": primary_count,
        "fallback_count": fallback_count,
        "total_present": total_present,
        "fallback_items": fallback_items,
        "fallback_summary": "；".join(fallback_items) if fallback_items else "7/7 主源在线",
        "signature": signature,
        "flags": source_flags or {},
    }


def _recent_bar(frame, now):
    if frame is None or frame.empty or "Close" not in frame:
        return None
    prices = frame["Close"].dropna().sort_index()
    if prices.empty or prices.index.tz is None:
        return None
    stamp = prices.index[-1].tz_convert(ET)
    age = pd.Timestamp(now).timestamp() - stamp.timestamp()
    price = float(prices.iloc[-1])
    if not (0 <= age <= 30 * 60 and math.isfinite(price) and price > 0):
        return None
    return price, stamp


def fetch_extended_price(symbol: str, now_et=None) -> dict | None:
    if now_et is None:
        try:
            from src.ibkr_market import get_ibkr_live_quote

            ib_q = get_ibkr_live_quote(symbol)
            if ib_q and ib_q.get("price") and ib_q["price"] > 0:
                return ib_q
        except Exception as exc:
            log.debug("IBKR 实时扩展报价 %s 回退 Yahoo: %s", symbol, exc)
    try:
        now = now_et or datetime.now(ET)
        frame = yf.Ticker(symbol).history(period="5d", interval="15m", prepost=True, auto_adjust=False)
        bar = _recent_bar(frame, now)
        mode = detect_us_session_mode(now)
        if bar and mode in ("overnight", "premarket", "afterhours") and detect_us_session_mode(bar[1]) == mode:
            return {"price": bar[0], "ts_et": bar[1].strftime("%Y-%m-%d %H:%M")}
    except Exception as exc:
        log.debug("扩展盘报价 %s 拉取失败: %s", symbol, exc)
    return None


def fetch_overnight_futures(now_et=None) -> dict:
    try:
        from src.ibkr_market import get_ibkr_overnight_futures

        ib_futs = get_ibkr_overnight_futures()
        if ib_futs:
            return ib_futs
    except Exception as exc:
        log.debug("IBKR CME 23h 期货回退 Yahoo: %s", exc)
    now = now_et or datetime.now(ET)
    calendar = xcals.get_calendar("CMES")
    out = {}
    for symbol, name in (("ES=F", "标普期货"), ("NQ=F", "纳指期货")):
        try:
            ticker = yf.Ticker(symbol)
            frame = ticker.history(period="2d", interval="15m", prepost=True, auto_adjust=False)
            bar = _recent_bar(frame, now)
            if not bar:
                continue
            price, stamp = bar
            minute = stamp.tz_convert("UTC").floor("min")
            if not calendar.is_open_on_minute(minute):
                continue
            session = calendar.minute_to_session(minute)
            prev_day = calendar.previous_session(session).date()
            daily = ticker.history(period="5d", interval="1d", auto_adjust=False)
            prior = daily.loc[daily.index.date == prev_day, "Close"].dropna() if not daily.empty else []
            prev = float(prior.iloc[-1]) if len(prior) else None
            if prev is not None and (not math.isfinite(prev) or prev <= 0):
                prev = None
            out[symbol] = dict(symbol=symbol, name=name, last=round(price, 2), prev=prev,
                               ts_et=stamp.isoformat(), reference_date=prev_day.isoformat() if prev else None,
                               change_pct=round((price / prev - 1) * 100, 2) if prev else None)
        except Exception as exc:
            log.debug("夜盘期货 %s 拉取失败: %s", symbol, exc)
    return out


def _extended_drawdown(regular, quote):
    high = max(float(regular["high_52w"]), quote["price"])
    return {**regular, "regular_last": regular["last"], "last": quote["price"],
            "high_52w": high, "drawdown_pct": quote["price"] / high - 1,
            "source": quote.get("source") or "yahoo", "extended_ts_et": quote["ts_et"]}


def fetch_all(drawdown_target: str = "SPY", tech_drawdown_target: str = "SOXX", include_extended: bool = True) -> dict:
    cache = _load_daily_cache()
    session_mode = detect_us_session_mode()
    is_extended = session_mode in ("premarket", "afterhours", "overnight")

    batch_syms = ["^VIX", "^VIX3M", "^VVIX", drawdown_target]
    if tech_drawdown_target:
        batch_syms.append(tech_drawdown_target)
    batch = _yahoo_batch_5d(batch_syms)

    try:
        vix_info = fetch_vix_info(batch=batch)
    except Exception as exc:
        log.warning("VIX 行情缺失: %s", exc)
        vix_info = {"vix": None, "vix_prev": None, "vix_change_pct": None, "source": "missing", "is_t_minus_1": False}
    vix = vix_info["vix"]
    vix3m_info = fetch_vix3m_info(batch=batch)
    vix3m = vix3m_info["value"]

    try:
        dd = fetch_drawdown(drawdown_target, cache=cache, batch=batch)
    except Exception as exc:
        log.warning("%s 回撤行情缺失: %s", drawdown_target, exc)
        dd = {"symbol": drawdown_target, "drawdown_pct": None, "market_date": None, "source": "missing"}
    tech_dd = (
        fetch_tech_drawdown(tech_drawdown_target, cache=cache, batch=batch)
        if tech_drawdown_target
        else None
    )
    vvix_info = fetch_vvix_info(batch=batch)
    hy_info = fetch_hy_spread_info(cache=cache)
    fg_info = fetch_fear_greed(cache=cache)

    # 非正盘时段（盘前 / 盘后 / 夜盘）：主动用 prepost=True 扩展报价更新 SPY、SOXX 与 ^VIX（若扩展盘更新）
    extended_active_syms: list[str] = []
    futures_info: dict = {}
    if include_extended and is_extended:
        ext_vix = fetch_extended_price("^VIX")
        if ext_vix and ext_vix["price"] > 0:
            vix_info.update(source="yahoo", is_t_minus_1=False, quote_asof=ext_vix.get("ts_et"))
            vix = ext_vix["price"]
            if vix_info.get("vix_prev") and vix_info["vix_prev"] > 0:
                vix_info["vix_change_pct"] = round(vix / vix_info["vix_prev"] - 1.0, 4)
            extended_active_syms.append("VIX")

        if dd.get("same_scale", True) and dd.get("high_52w"):
            ext_spy = fetch_extended_price(drawdown_target)
            if ext_spy and ext_spy["price"] > 0:
                dd = _extended_drawdown(dd, ext_spy)
                extended_active_syms.append(drawdown_target)

        if tech_dd and tech_dd.get("same_scale", True) and tech_dd.get("high_52w") and tech_drawdown_target:
            ext_soxx = fetch_extended_price(tech_drawdown_target)
            if ext_soxx and ext_soxx["price"] > 0:
                tech_dd = _extended_drawdown(tech_dd, ext_soxx)
                extended_active_syms.append(tech_drawdown_target)

        futures_info = fetch_overnight_futures()
    elif session_mode == "open":
        # 美股常规盘中：若本地 IB Gateway 开启，优先用无延迟交易所 NBBO 覆盖 SPY/SOXX/VIX 最新价
        try:
            from src.ibkr_market import get_ibkr_live_quote

            ib_vix = get_ibkr_live_quote("^VIX")
            if ib_vix and ib_vix["price"] > 0:
                vix = ib_vix["price"]
                vix_info.update(source=ib_vix.get("source", "ibkr_cboe"), is_t_minus_1=False, quote_asof=ib_vix.get("ts_et"))
                if vix_info.get("vix_prev") and vix_info["vix_prev"] > 0:
                    vix_info["vix_change_pct"] = round(vix / vix_info["vix_prev"] - 1.0, 4)
            if dd.get("same_scale", True) and dd.get("high_52w"):
                ib_spy = get_ibkr_live_quote(drawdown_target)
                if ib_spy and ib_spy["price"] > 0:
                    dd = _extended_drawdown(dd, ib_spy)
            if tech_dd and tech_dd.get("same_scale", True) and tech_dd.get("high_52w") and tech_drawdown_target:
                ib_soxx = get_ibkr_live_quote(tech_drawdown_target)
                if ib_soxx and ib_soxx["price"] > 0:
                    tech_dd = _extended_drawdown(tech_dd, ib_soxx)
        except Exception as exc:
            log.debug("IBKR 常规盘中实时覆盖回退 Yahoo: %s", exc)

    vix_term_ratio = round(vix / vix3m, 4) if (vix is not None and vix3m is not None and vix3m > 0) else None

    if vix_term_ratio is None:
        term_src = "missing"
        term_t1 = False
    elif not is_primary_source(vix_info["source"]):
        term_src = vix_info["source"]
        term_t1 = bool(vix_info["is_t_minus_1"])
    elif not is_primary_source(vix3m_info["source"]):
        term_src = vix3m_info["source"]
        term_t1 = bool(vix3m_info["is_t_minus_1"])
    else:
        term_src = "yahoo"
        term_t1 = False

    sources = {
        "vix": vix_info["source"],
        "vix_term": term_src,
        "drawdown": dd.get("source", "yahoo"),
        "tech_drawdown": tech_dd.get("source", "yahoo") if tech_dd else "missing",
        "vvix": vvix_info["source"],
        "hy_spread": hy_info.get("source", "missing") if hy_info.get("hy_spread") is not None else "missing",
        "fear_greed": fg_info.get("source", "cnn") if fg_info else "missing",
    }
    source_flags = {
        "vix": {"is_t_minus_1": bool(vix_info.get("is_t_minus_1")), "is_proxy": False},
        "vix_term": {"is_t_minus_1": term_t1, "is_proxy": False},
        "drawdown": {"is_t_minus_1": False, "is_proxy": bool(dd.get("is_proxy"))},
        "tech_drawdown": {"is_t_minus_1": False, "is_proxy": bool(tech_dd.get("is_proxy")) if tech_dd else False},
        "vvix": {"is_t_minus_1": bool(vvix_info.get("is_t_minus_1")), "is_proxy": False},
        "hy_spread": {"is_t_minus_1": False, "is_proxy": False},
        "fear_greed": {"is_t_minus_1": False, "is_proxy": False},
    }
    source_meta = summarize_sources(sources, source_flags)

    stale_in_extended = (
        ["VIX3M", "VVIX", "HY利差", "CNN恐贪"]
        if is_extended
        else []
    )

    cache["last_sources"] = sources
    cache["last_source_flags"] = source_flags
    cache["last_extended_active"] = extended_active_syms
    cache["last_session_mode"] = session_mode
    cache["last_futures"] = futures_info
    cache.setdefault("last_price", {})
    if dd.get("same_scale", True) and dd.get("last"):
        cache["last_price"][drawdown_target] = round(float(dd["last"]), 2)
    if tech_dd and tech_dd.get("same_scale", True) and tech_dd.get("last") and tech_drawdown_target:
        cache["last_price"][tech_drawdown_target] = round(float(tech_dd["last"]), 2)
    _save_daily_cache(cache)

    return {
        "asof": datetime.now(timezone.utc).isoformat(),
        "session_mode": session_mode,
        "is_extended": is_extended,
        "extended_active": extended_active_syms,
        "stale_in_extended": stale_in_extended,
        "futures": futures_info,
        "vix": vix,
        "vix_prev": vix_info["vix_prev"],
        "vix_change_pct": vix_info["vix_change_pct"],
        "vix3m": vix3m,
        "vix_term_ratio": vix_term_ratio,
        "vvix": vvix_info["value"],
        "drawdown": dd,
        "tech_drawdown": tech_dd,
        "hy_spread": hy_info["hy_spread"],
        "hy_spread_20d_change": hy_info["hy_spread_20d_change"],
        "fear_greed": fg_info,
        "sources": sources,
        "source_flags": source_flags,
        "factor_asof": {
            "vix": vix_info.get("quote_asof"),
            "vix_term": {"vix": vix_info.get("quote_asof"), "vix3m": vix3m_info.get("quote_asof")} if vix_term_ratio is not None else None,
            "vvix": vvix_info.get("quote_asof"),
            "drawdown": dd.get("extended_ts_et") or dd.get("market_date"),
            "tech_drawdown": (tech_dd or {}).get("extended_ts_et") or (tech_dd or {}).get("market_date"),
            "hy_spread": hy_info.get("quote_asof"), "fear_greed": (fg_info or {}).get("quote_asof"),
        },
        "source_meta": source_meta,
    }
