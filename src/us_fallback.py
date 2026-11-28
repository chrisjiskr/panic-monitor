"""美股恐慌监测多源备用容灾引擎（显式携带 source / same_scale / is_t_minus_1 元信息，严防跨尺度污染缓存）。

经实测核实的数据源事实与同尺度边界：
  1. 腾讯美股直连 `usfqkline(...,qfq)`（`same_scale=True`）：
     - 实测 `bfq` 返回空数组，`hfq` 会把 SOXX 2024 拆股前价格放大 3 倍至 655.95 造成假崩盘，因此只能使用 `qfq`；
     - 注意：腾讯美股 `qfq` 包含现金分红前复权（距离当前越久远的历史日期比 Yahoo 不复权价略低 0.2%–1.3%）。
       当日已有 Yahoo `high_52w` 缓存时误差为 0；仅在「Yahoo 断连且当日尚无高点缓存」的极端情况下，高点若出现在数次除息之前，回撤最多偏小约 0.3%–1.3%。
  2. Gangtise 0 积分免费美股指数与龙头篮子（`same_scale=False`）：
     - `SPX.SPI`（标普指数 ~7201 点 vs SPY ~$718）、`IXIC.O`（纳指 ~23733 点 vs QQQ ~$638）、半导体 6 龙头等权篮子（归一化 100 vs SOXX ~$128）；
     - 均属于异尺度代理（`same_scale=False`）：计算回撤时强制使用代理自身 1 年序列（`last / max(252d High) - 1`），绝不读取或回写 `.daily_cache.json` 的 `high_52w`！
  3. CBOE 官方 CSV 与 Gangtise 宏观库（`same_scale=True`）：
     - `VIX_History.csv` 比盘中滞后 1 个交易日，标记 `is_t_minus_1=True`；`VIX3M_History.csv` 与 `VVIX_History.csv` 为当日收盘级；
     - Gangtise `industry_indicator`（30 积分/指标/次）全部标记 `is_t_minus_1=True` 并带 6 小时本地持久化冷却锁。
  4. `^MOVE` 美债隐波代理（`same_scale=False, is_proxy=True`）：
     - 当 Yahoo `^MOVE` 断连时用 TLT 20 日实现波动率估算，显式标记代理且不计入跨资产压力警报数 `stress_count`。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from cn_panic.data import _extract_csv_df, _pick_col
from cn_panic.gangtise_hook import get_client as get_gangtise_client
from cn_panic.gangtise_hook import load_gangtise_config

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
FALLBACK_STATE_FILE = ROOT / "data" / ".us_fallback_state.json"
ET_TZ = ZoneInfo("America/New_York")

# 收费宏观指标冷却锁：至少间隔 6 小时才允许调用一次（30 积分/指标），严防高频扣费
GANGTISE_PAID_COOLDOWN_SEC = 6 * 3600


@dataclass(frozen=True)
class FallbackResult:
    df: pd.DataFrame
    source: str
    label: str
    same_scale: bool
    is_t_minus_1: bool = False
    is_proxy: bool = False


TENCENT_US_MAP = {
    "SPY": "usSPY.AM",
    "SOXX": "usSOXX.OQ",
    "QQQ": "usQQQ.OQ",
    "IGV": "usIGV.AM",
    "IWM": "usIWM.AM",
    "RSP": "usRSP.AM",
    "GLD": "usGLD.AM",
    "TLT": "usTLT.OQ",
    "UUP": "usUUP.AM",
}

GANGTISE_FREE_INDEX_MAP = {
    "SPY": ("SPX.SPI", "Gangtise 标普指数代理"),
    "QQQ": ("IXIC.O", "Gangtise 纳指综合代理"),
}

EASTMONEY_MACRO_SECID = {
    "DX-Y.NYB": ("100.UDI", 100.0),
    "JPY=X": ("119.USDJPY", 10000.0),
    "^TNX": ("171.US10Y", 10000.0),
    "SPY_IDX": ("100.SPX", 100.0),
}

CBOE_CSV_URLS = {
    "^VIX": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
    "^VIX3M": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX3M_History.csv",
    "^VVIX": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VVIX_History.csv",
}

GANGTISE_MACRO_IDS = {
    "^VIX": "M00007108",
    "^TNX": "M00003647",
    "DX-Y.NYB": "M00000661",
    "JPY=X": "M00015827",
}

SOURCE_HUMAN_LABELS = {
    "ibkr_nbbo": "IBKR 实时 NBBO",
    "ibkr_cme": "IBKR CME 实时期货",
    "ibkr_cboe": "IBKR CBOE 实时",
    "gangtise_daily": "Gangtise 日线",
    "yahoo": "Yahoo 行情",
    "fred": "FRED 主源",
    "cnn": "CNN 主源",
    "cnn_cached": "CNN 同日缓存",
    "fred_cached": "FRED 日缓存",
    "tencent_us": "腾讯美股",
    "cboe_direct": "CBOE 官方",
    "cboe_direct_t1": "CBOE 官方（前一交易日）",
    "eastmoney_macro": "东财宏观",
    "gangtise:SPX.SPI": "Gangtise 标普代理",
    "gangtise:IXIC.O": "Gangtise 纳指代理",
    "gangtise:semi_basket": "Gangtise 半导体篮子代理",
    "gangtise:M00007108": "Gangtise 宏观（前一交易日）",
    "gangtise:M00003647": "Gangtise 宏观（前一交易日）",
    "gangtise:M00000661": "Gangtise 宏观（前一交易日）",
    "gangtise:M00015827": "Gangtise 宏观（前一交易日）",
    "tlt_rv_proxy": "TLT 实现波代理估算",
}

PRIMARY_SOURCES = {"ibkr_nbbo", "ibkr_cme", "ibkr_cboe", "gangtise_daily", "yahoo", "fred", "cnn", "cnn_cached", "fred_cached"}


def is_primary_source(src: str | None) -> bool:
    return (not src) or (src in PRIMARY_SOURCES)


def human_source_label(src: str | None) -> str:
    if not src:
        return "主源"
    return SOURCE_HUMAN_LABELS.get(src, src)


def _load_fb_state() -> dict:
    if FALLBACK_STATE_FILE.exists():
        try:
            return json.loads(FALLBACK_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"paid_macro_ts": {}, "paid_macro_series": {}, "last_fallback_event": None}


def _save_fb_state(st: dict) -> None:
    try:
        FALLBACK_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FALLBACK_STATE_FILE.with_name(f".us_fallback_state.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(FALLBACK_STATE_FILE)
    except Exception as e:
        log.debug("保存备用源状态失败: %s", e)


def record_fallback_hit(symbol: str, provider: str) -> None:
    st = _load_fb_state()
    st["last_fallback_event"] = {
        "symbol": symbol,
        "provider": provider,
        "ts": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_fb_state(st)


def gangtise_configured() -> bool:
    """脱敏检查本地是否已配置 Gangtise 凭证（绝不暴露密钥本身）。"""
    cfg = load_gangtise_config()
    return bool(cfg.get("access_key") and cfg.get("secret_key"))


def get_backup_health_summary() -> dict:
    st = _load_fb_state()
    return {
        "gangtise_ready": gangtise_configured(),
        "tencent_us_ready": True,
        "cboe_direct_ready": True,
        "last_fallback_event": st.get("last_fallback_event"),
    }


def fetch_gangtise_us_history(gt_code: str, days: int = 380) -> pd.DataFrame | None:
    """通过 Gangtise 0 积分免费 quote(data_type='daily') 分段拉取美股指数日线（规避 100 行截断）。"""
    if not gangtise_configured():
        return None
    try:
        client = get_gangtise_client(timeout=18)
        if client is None:
            return None
        end_dt = datetime.now(ET_TZ).date() + timedelta(days=1)
        start_dt = end_dt - timedelta(days=max(20, days))
        chunks: list[pd.DataFrame] = []
        cur = start_dt
        while cur <= end_dt:
            nxt = min(cur + timedelta(days=65), end_dt)
            raw = client.call_tool(
                "quote",
                {
                    "securities": gt_code,
                    "data_type": "daily",
                    "start_date": cur.strftime("%Y-%m-%d"),
                    "end_date": nxt.strftime("%Y-%m-%d"),
                    "adjust_mode": "forward",
                },
            )
            part = _extract_csv_df(raw)
            if part is not None and "security_code" in part:
                part = part.loc[part.security_code == gt_code]
                if not part.empty:
                    chunks.append(part)
            cur = nxt + timedelta(days=1)

        if not chunks:
            return None
        df = pd.concat(chunks, ignore_index=True)
        dt_col = _pick_col(df, ("trade_date", "date", "日期", "交易日期"))
        o_col = _pick_col(df, ("open", "开盘价", "开盘"))
        h_col = _pick_col(df, ("high", "最高价", "最高"))
        l_col = _pick_col(df, ("low", "最低价", "最低"))
        c_col = _pick_col(df, ("close", "收盘价", "收盘", "最新价"))
        if not (dt_col and c_col):
            return None

        out = pd.DataFrame({
            "date": df[dt_col].astype(str).str[:10],
            "Open": pd.to_numeric(df[o_col], errors="coerce") if o_col else pd.to_numeric(df[c_col], errors="coerce"),
            "High": pd.to_numeric(df[h_col], errors="coerce") if h_col else pd.to_numeric(df[c_col], errors="coerce"),
            "Low": pd.to_numeric(df[l_col], errors="coerce") if l_col else pd.to_numeric(df[c_col], errors="coerce"),
            "Close": pd.to_numeric(df[c_col], errors="coerce"),
        }).dropna(subset=["Close"])
        out = out.sort_values("date").drop_duplicates(subset=["date"], keep="last")
        out.index = pd.to_datetime(out["date"])
        return out[["Open", "High", "Low", "Close"]]
    except Exception as e:
        log.warning("Gangtise 美股日K (%s) 拉取失败: %s", gt_code, e)
        return None


def fetch_gangtise_semi_proxy(days: int = 380) -> pd.DataFrame | None:
    """当 Yahoo 与腾讯美股同时不可用时，用 Gangtise 0 积分免费美股龙头（NVDA.O, AVGO.O, AMD.O, TSM.N, MU.O, TXN.O）
    等权合成半导体日线回撤代理（异尺度 `same_scale=False`）。
    """
    if not gangtise_configured():
        return None
    basket = "NVDA.O,AVGO.O,AMD.O,TSM.N,MU.O,TXN.O"
    try:
        client = get_gangtise_client(timeout=20)
        if client is None:
            return None
        end_dt = datetime.now(ET_TZ).date() + timedelta(days=1)
        start_dt = end_dt - timedelta(days=max(30, days))
        chunks: list[pd.DataFrame] = []
        cur = start_dt
        while cur <= end_dt:
            nxt = min(cur + timedelta(days=18), end_dt)
            raw = client.call_tool(
                "quote",
                {
                    "securities": basket,
                    "data_type": "daily",
                    "start_date": cur.strftime("%Y-%m-%d"),
                    "end_date": nxt.strftime("%Y-%m-%d"),
                    "adjust_mode": "forward",
                },
            )
            part = _extract_csv_df(raw)
            if part is not None and not part.empty:
                chunks.append(part)
            cur = nxt + timedelta(days=1)
        if not chunks:
            return None
        df = pd.concat(chunks, ignore_index=True)
        code_col = _pick_col(df, ("security_code", "code", "证券代码", "代码"))
        dt_col = _pick_col(df, ("trade_date", "date", "日期"))
        c_col = _pick_col(df, ("close", "收盘价", "收盘"))
        if not (code_col and dt_col and c_col):
            return None
        df["_dt"] = df[dt_col].astype(str).str[:10]
        df["_c"] = pd.to_numeric(df[c_col], errors="coerce")
        piv = df.pivot_table(index="_dt", columns=code_col, values="_c", aggfunc="last").sort_index().ffill().dropna()
        if piv.empty:
            return None
        norm = (piv / piv.iloc[0]).mean(axis=1) * 100.0
        res = pd.DataFrame({"Open": norm, "High": norm, "Low": norm, "Close": norm})
        res.index = pd.to_datetime(res.index)
        return res
    except Exception as e:
        log.warning("Gangtise 半导体龙头合成代理失败: %s", e)
        return None


def fetch_tencent_us_history(symbol: str, count: int = 320) -> pd.DataFrame | None:
    """拉取腾讯美股前复权日 K（`bfq` 为空、`hfq` 放大拆股前价格，故用 `qfq`；远期历史含 ~0.3%-1.3% 分红折算差）。"""
    tx_code = TENCENT_US_MAP.get(symbol)
    if not tx_code:
        return None
    try:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={tx_code},day,,,{min(640, max(30, count))},qfq"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        node = (r.json().get("data") or {}).get(tx_code) or {}
        bars = node.get("qfqday") or node.get("day") or []
        if not bars:
            return None
        rows = []
        for b in bars:
            if len(b) < 5:
                continue
            rows.append({
                "date": str(b[0])[:10],
                "Open": float(b[1]),
                "Close": float(b[2]),
                "High": float(b[3]),
                "Low": float(b[4]),
            })
        if not rows:
            return None
        df = pd.DataFrame(rows).sort_values("date").drop_duplicates(subset=["date"], keep="last")
        df.index = pd.to_datetime(df["date"])
        return df[["Open", "High", "Low", "Close"]]
    except Exception as e:
        log.warning("腾讯美股日K (%s) 拉取失败: %s", symbol, e)
        return None


def fetch_cboe_history(symbol: str, tail_days: int = 400) -> pd.DataFrame | None:
    url = CBOE_CSV_URLS.get(symbol)
    if not url:
        return None
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/537.36"}
        r = requests.get(url, headers=headers, timeout=12)
        r.raise_for_status()
        raw_df = pd.read_csv(StringIO(r.text))
        if raw_df.empty:
            return None
        cols_upper = {str(c).strip().upper(): c for c in raw_df.columns}
        dt_col = cols_upper.get("DATE")
        if not dt_col:
            return None
        c_col = cols_upper.get("CLOSE") or cols_upper.get("VVIX") or cols_upper.get("VIX3M") or cols_upper.get("VIX")
        if not c_col:
            return None
        o_col = cols_upper.get("OPEN", c_col)
        h_col = cols_upper.get("HIGH", c_col)
        l_col = cols_upper.get("LOW", c_col)

        out = pd.DataFrame({
            "date": pd.to_datetime(raw_df[dt_col], format="mixed", errors="coerce"),
            "Open": pd.to_numeric(raw_df[o_col], errors="coerce"),
            "High": pd.to_numeric(raw_df[h_col], errors="coerce"),
            "Low": pd.to_numeric(raw_df[l_col], errors="coerce"),
            "Close": pd.to_numeric(raw_df[c_col], errors="coerce"),
        }).dropna(subset=["date", "Close"])
        out = out.sort_values("date").drop_duplicates(subset=["date"], keep="last").tail(tail_days)
        out.index = out["date"]
        return out[["Open", "High", "Low", "Close"]]
    except Exception as e:
        log.warning("CBOE 官方 CSV (%s) 拉取失败: %s", symbol, e)
        return None


def fetch_eastmoney_macro_history(symbol: str, limit: int = 320) -> pd.DataFrame | None:
    spec = EASTMONEY_MACRO_SECID.get(symbol)
    if not spec:
        return None
    secid, _ = spec
    try:
        url = (
            f"https://push2his.eastmoney.com/api/qt/stock/kline/get?"
            f"secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55&klt=101&fqt=0&end=20500101&lmt={limit}"
        )
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        klines = ((r.json() or {}).get("data") or {}).get("klines") or []
        if not klines:
            return None
        rows = []
        for ln in klines:
            parts = str(ln).split(",")
            if len(parts) < 5:
                continue
            rows.append({
                "date": parts[0][:10],
                "Open": float(parts[1]),
                "Close": float(parts[2]),
                "High": float(parts[3]),
                "Low": float(parts[4]),
            })
        df = pd.DataFrame(rows).sort_values("date").drop_duplicates(subset=["date"], keep="last")
        df.index = pd.to_datetime(df["date"])
        return df[["Open", "High", "Low", "Close"]]
    except Exception as e:
        log.warning("东财宏观日K (%s) 拉取失败: %s", symbol, e)
        return None


def fetch_gangtise_macro_fallback(symbol: str) -> pd.DataFrame | None:
    """最后防线：调用 Gangtise industry_indicator（带 6 小时本地持久化冷却锁，防止高频消耗积分）。"""
    ind_id = GANGTISE_MACRO_IDS.get(symbol)
    if not ind_id or not gangtise_configured():
        return None

    st = _load_fb_state()
    now_ts = time.time()
    last_ts = float((st.get("paid_macro_ts") or {}).get(ind_id) or 0.0)
    cached_rows = (st.get("paid_macro_series") or {}).get(ind_id)

    if cached_rows and (now_ts - last_ts) < GANGTISE_PAID_COOLDOWN_SEC:
        df = pd.DataFrame(cached_rows)
        df.index = pd.to_datetime(df["date"])
        return df[["Open", "High", "Low", "Close"]]

    try:
        client = get_gangtise_client(timeout=20)
        if client is None:
            return None
        end_dt = datetime.now(ET_TZ).date() + timedelta(days=1)
        start_dt = end_dt - timedelta(days=45)
        raw = client.call_tool(
            "industry_indicator",
            {
                "indicator_ids": ind_id,
                "start_date": start_dt.strftime("%Y-%m-%d"),
                "end_date": end_dt.strftime("%Y-%m-%d"),
            },
        )
        parsed = _extract_csv_df(raw)
        if parsed is None or parsed.empty:
            return None
        dt_col = _pick_col(parsed, ("date", "日期"))
        val_col = _pick_col(parsed, (ind_id, "value"))
        if not (dt_col and val_col):
            return None
        rows = []
        for _, r in parsed.iterrows():
            raw_d = str(r[dt_col]).strip()
            d_fmt = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}" if (len(raw_d) == 8 and raw_d.isdigit()) else raw_d[:10]
            v = pd.to_numeric(r[val_col], errors="coerce")
            if pd.notna(v):
                fv = float(v)
                rows.append({"date": d_fmt, "Open": fv, "High": fv, "Low": fv, "Close": fv})
        if not rows:
            return None
        rows.sort(key=lambda x: x["date"])
        st.setdefault("paid_macro_ts", {})[ind_id] = now_ts
        st.setdefault("paid_macro_series", {})[ind_id] = rows
        _save_fb_state(st)

        df = pd.DataFrame(rows)
        df.index = pd.to_datetime(df["date"])
        return df[["Open", "High", "Low", "Close"]]
    except Exception as e:
        log.warning("Gangtise 宏观备用指标 (%s/%s) 拉取失败: %s", symbol, ind_id, e)
        return None


def fetch_us_fallback(symbol: str, period: str = "1y") -> FallbackResult | None:
    """返回带显式元信息 `FallbackResult` 的备用序列。
    注意：当返回异尺度代理（`same_scale=False`）时，无论调用方请求 `5d` 还是 `1y`，均返回完整 1 年序列，
    以便下游直接用代理自身 252 日序列计算回撤，绝不与主源 `high_52w` 缓存混算！
    """
    days_needed = 45 if period == "5d" else (420 if period == "1y" else 560)

    # A. 美股场内 ETF
    if symbol in TENCENT_US_MAP:
        df = fetch_tencent_us_history(symbol, count=min(640, int(days_needed * 0.78) + 30))
        if df is not None and not df.empty:
            record_fallback_hit(symbol, "tencent_us")
            sliced = df.tail(5) if period == "5d" else df
            return FallbackResult(
                df=sliced,
                source="tencent_us",
                label="腾讯美股",
                same_scale=True,
                is_t_minus_1=False,
                is_proxy=False,
            )

        # 二级兜底（异尺度代理：强制拉取至少 380 自然日以确保 >=252 交易日自洽计算 52w 回撤）
        if symbol in GANGTISE_FREE_INDEX_MAP:
            gt_code, gt_label = GANGTISE_FREE_INDEX_MAP[symbol]
            gdf = fetch_gangtise_us_history(gt_code, days=max(380, days_needed))
            if gdf is not None and not gdf.empty:
                src_key = f"gangtise:{gt_code}"
                record_fallback_hit(symbol, src_key)
                return FallbackResult(
                    df=gdf,
                    source=src_key,
                    label=gt_label,
                    same_scale=False,
                    is_t_minus_1=False,
                    is_proxy=True,
                )
        elif symbol == "SOXX":
            sdf = fetch_gangtise_semi_proxy(days=max(380, days_needed))
            if sdf is not None and not sdf.empty:
                src_key = "gangtise:semi_basket"
                record_fallback_hit(symbol, src_key)
                return FallbackResult(
                    df=sdf,
                    source=src_key,
                    label="Gangtise 半导体篮子代理",
                    same_scale=False,
                    is_t_minus_1=False,
                    is_proxy=True,
                )

    # B. CBOE 波动率家族
    if symbol in CBOE_CSV_URLS:
        cdf = fetch_cboe_history(symbol, tail_days=400)
        if cdf is not None and not cdf.empty:
            # 根据 CBOE CSV 实际最新交易日动态判断是否滞后（不再把已更新到当日收盘的数据误标为前一交易日）
            now_et = datetime.now(ET_TZ)
            today_d = now_et.date()
            hhmm = int(now_et.strftime("%H%M"))
            # 计算当前「应当已有数据」的预期美股交易日：工作日 09:35 ET 开盘后预期为今日，否则预期为最近已开盘工作日
            exp_d = today_d if (today_d.weekday() < 5 and hhmm >= 935) else (today_d - timedelta(days=1))
            while exp_d.weekday() >= 5:
                exp_d = exp_d - timedelta(days=1)
            last_bar_d = pd.Timestamp(cdf.index[-1]).date()
            is_t1 = last_bar_d < exp_d
            src_key = "cboe_direct_t1" if is_t1 else "cboe_direct"
            record_fallback_hit(symbol, src_key)
            sliced = cdf.tail(5) if period == "5d" else cdf
            return FallbackResult(
                df=sliced,
                source=src_key,
                label=human_source_label(src_key),
                same_scale=True,
                is_t_minus_1=is_t1,
                is_proxy=False,
            )
    # C. 跨资产利率与外汇
    if symbol in EASTMONEY_MACRO_SECID:
        edf = fetch_eastmoney_macro_history(symbol, limit=min(500, days_needed))
        if edf is not None and not edf.empty:
            record_fallback_hit(symbol, "eastmoney_macro")
            sliced = edf.tail(5) if period == "5d" else edf
            return FallbackResult(
                df=sliced,
                source="eastmoney_macro",
                label="东财宏观",
                same_scale=True,
                is_t_minus_1=False,
                is_proxy=False,
            )
    # D. 美债隐波 ^MOVE 应急实现波估算（显式标记 is_proxy=True, same_scale=False）
    if symbol == "^MOVE":
        tlt = fetch_tencent_us_history("TLT", count=220)
        if tlt is not None and len(tlt) >= 25:
            rv20 = tlt["Close"].pct_change().rolling(20).std() * (252 ** 0.5) * 100.0 * 6.8
            rv20 = rv20.dropna()
            if not rv20.empty:
                mdf = pd.DataFrame({"Open": rv20, "High": rv20, "Low": rv20, "Close": rv20})
                record_fallback_hit(symbol, "tlt_rv_proxy")
                sliced = mdf.tail(5) if period == "5d" else mdf
                return FallbackResult(
                    df=sliced,
                    source="tlt_rv_proxy",
                    label="TLT 实现波代理估算",
                    same_scale=False,
                    is_t_minus_1=False,
                    is_proxy=True,
                )

    return None


def fetch_us_fallback_history(symbol: str, period: str = "1y") -> pd.DataFrame | None:
    """兼容旧签名的包装函数（内部委托给 `fetch_us_fallback`）。"""
    res = fetch_us_fallback(symbol, period=period)
    return res.df if res is not None else None
