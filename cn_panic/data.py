"""A 股恐慌与磨底数据源模块：
  - 主源：Gangtise 官方免费 MCP（quote 实时快照 + 分段日K防 100 行截断 + 全 A 60日新低选股 + 宽基 ETF 份额归因）
  - 权威直连源（零第三方爬虫包依赖）：
      * 1.optbbs.com 分时/日线 50ETF & 300ETF 期权隐波 QVIX（5 分钟本地缓存）
      * 新浪期权实时总成交量计算上交所 50ETF+300ETF 认沽/认购比 SSE_PCR（5 分钟缓存）
      * 新浪中金所实时行情计算中证 1000 股指期货（IM）与中证 500（IC）主力活跃合约年化基差贴水率（5 分钟缓存，自动规避交割周换月失真）
      * 中证指数官网（csindex.com.cn）沪深 300 官方滚动 PE + 中债登 10 年期国债收益率计算权威 ERP
  - 本地缓存：.tmp 原子替换写入，缺失核心量波指标按 10 分钟冷却自动重试。
"""
from __future__ import annotations

import calendar
import json
import logging
import os
import re
import math
from email.utils import parsedate_to_datetime
from functools import lru_cache
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from cn_panic.confirmation import is_session, previous_session, session_dates
from cn_panic.gangtise_hook import get_client as get_gangtise_client

log = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
CACHE_FILE = ROOT / "data" / ".cn_daily_cache.json"
DAILY_RETRY_COOLDOWN_SEC = 600
CORE_DAILY_FIELDS = ("high_52w.sh000300", "high_52w.sh000852", "rv20", "vol_drought_pctile", "erp")
EOD_FIELDS = (*CORE_DAILY_FIELDS, "hs300_pe", "cn10y_yield", "new_low_pct", "etf_share_note",
              "sse_pcr", "qvix_cached_val", "qvix_prev_close", "im_basis_cached")


def _source_date(raw) -> date | None:
    value = str(raw).strip().replace("/", "-")
    try:
        if re.fullmatch(r"\d{8}(?:\.0)?", value):
            return datetime.strptime(value[:8], "%Y%m%d").date()
        return datetime.strptime(value.split()[0].split("T")[0], "%Y-%m-%d").date()
    except (ValueError, IndexError):
        return None


def _daily_usable(observed: date | None, day: date) -> bool:
    return observed is not None and ((observed == day and is_session(day) is True) or observed == previous_session(day))


def _observed(cache: dict, field: str) -> date | None:
    return _source_date(cache.get("field_meta", {}).get(field, {}).get("observed_date"))


_BAR_WINDOWS = {
    "high_52w.sh000300": "52_calendar_weeks",
    "high_52w.sh000852": "52_calendar_weeks",
    "vol_drought_pctile": "252_completed_sessions",
    "new_low_pct": "60_sessions_inclusive",
}


def _record(cache: dict, field: str, value, observed: date) -> bool:
    now = datetime.now(CN_TZ)
    if not _daily_usable(observed, now.date()) or (_observed(cache, field) or date.min) > observed:
        return False
    if field.startswith("high_52w."):
        cache.setdefault("high_52w", {})[field.split(".")[1]] = value
        cache.setdefault("field_meta", {}).setdefault(field, {}).pop("carry", None)
    else:
        cache[field] = value
    cache.setdefault("field_meta", {}).setdefault(field, {}).update(
        observed_date=observed.isoformat(), last_success_at=now.isoformat()
    )
    if field in _BAR_WINDOWS:
        cache["field_meta"][field]["window"] = _BAR_WINDOWS[field]
    return True


def _daily_value(cache: dict, field: str, day: date):
    if field in _BAR_WINDOWS and cache.get("field_meta", {}).get(field, {}).get("window") != _BAR_WINDOWS[field]:
        return None
    if not _daily_usable(_observed(cache, field), day):
        return None
    if field.startswith("high_52w."):
        if _observed(cache, field) != day:
            carry = cache["field_meta"][field].get("carry") or {}
            return carry.get("high") if carry.get("for_date") == day.isoformat() else None
        return cache.get("high_52w", {}).get(field.split(".")[1])
    return cache.get(field)


def _source_time(value: str) -> datetime | None:
    try:
        result = datetime.fromisoformat(value.strip())
        return result.replace(tzinfo=CN_TZ) if result.tzinfo is None else result.astimezone(CN_TZ)
    except (TypeError, ValueError):
        return None


def _spot_time(day: date, raw) -> datetime | None:
    value = str(raw).strip().removesuffix(".0")
    if re.fullmatch(r"\d{14}", value):
        return datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ)
    if re.fullmatch(r"\d{5,6}", value):
        value = value.zfill(6)
        value = f"{value[:2]}:{value[2:4]}:{value[4:]}"
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", value):
        value = f"{day} {value.zfill(8 if value.count(':') == 2 else 5)}"
    # A date by itself is not evidence of a midnight or closing quote.
    return _source_time(value) if ":" in value else None


def _recent_quote(observed: datetime | None, now: datetime) -> bool:
    # At lunch or after close compare against the most recent session endpoint.
    if observed is None or observed.date() != now.date() or observed > now + timedelta(seconds=30):
        return False
    end = now.replace(hour=15, minute=0, second=0, microsecond=0)
    lunch = now.replace(hour=11, minute=30, second=0, microsecond=0)
    if lunch < now < now.replace(hour=13, minute=0, second=0, microsecond=0):
        end = lunch
    return abs((min(now, end) - observed).total_seconds()) <= 600



def today_cn() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def load_daily_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            # Older caches advanced updated_date even when no field succeeded.
            cache["updated_date"] = cache.get("last_complete_eod")
            return cache
        except Exception:
            pass
    return {
        "updated_date": None,
        "high_52w": {},
        "qvix_prev_close": None,
        "qvix_cached_val": None,
        "qvix_50_val": None,
        "qvix_300_val": None,
        "qvix_change_pct": None,
        "qvix_cached_ts": 0.0,
        "pcr_cached_ts": 0.0,
        "im_basis_cached": None,
        "im_basis_cached_ts": 0.0,
        "daily_retry_ts": 0.0,
        "sse_pcr": None,
        "sse_iv": None,
        "hs300_pe": None,
        "hs300_pe_close": None,
        "cn10y_yield": None,
        "erp": None,
        "new_low_pct": None,
        "vol_drought_pctile": None,
        "rv20": None,
        "etf_share_note": None,
    }


def save_daily_cache(cache: dict) -> None:
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = CACHE_FILE.with_name(f"{CACHE_FILE.name}.{os.getpid()}.tmp")
    payload = json.dumps(cache, ensure_ascii=False, indent=2)
    tmp_file.write_text(payload, encoding="utf-8")
    tmp_file.replace(CACHE_FILE)


def _try_import_akshare():
    try:
        import akshare as ak  # type: ignore
        return ak
    except ImportError:
        return None


def _extract_csv_df(raw_text: str) -> pd.DataFrame | None:
    """从 Gangtise MCP 工具返回文本中提取 DataFrame（兼容 CSV、Markdown 表格与 JSON 数组，拦截截断预览）。"""
    if not raw_text:
        return None
    txt = raw_text.strip()
    if txt.startswith("{") or txt.startswith("["):
        try:
            obj = json.loads(txt)
            if isinstance(obj, list) and obj:
                return pd.DataFrame(obj)
            if isinstance(obj, dict):
                for v in obj.values():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        return pd.DataFrame(v)
        except Exception:
            pass
    m = re.search(r"```(?:csv)?\s*\n(.*?)```", txt, flags=re.S | re.I)
    body = m.group(1).strip() if m else txt
    csv_lines = [ln for ln in body.splitlines() if "," in ln and not ln.strip().startswith("|")]
    if len(csv_lines) >= 2:
        try:
            return pd.read_csv(StringIO("\n".join(csv_lines)))
        except Exception:
            pass
    if re.search(r"^\|\s*\.\.\.\s*\|", body, flags=re.M) or "展示前" in txt:
        log.debug("检测到截断的 Markdown 样例表格，跳过不完整数据解析")
        return None
    md_lines = [ln.strip() for ln in body.splitlines() if ln.strip().startswith("|") and ln.strip().endswith("|")]
    if len(md_lines) >= 3:
        try:
            headers = [h.strip() for h in md_lines[0].strip("|").split("|")]
            rows = []
            for ln in md_lines[2:]:
                if not ln.replace("|", "").replace("-", "").replace(":", "").strip():
                    continue
                vals = [v.strip() for v in ln.strip("|").split("|")]
                if len(vals) == len(headers):
                    rows.append(vals)
            if rows:
                return pd.DataFrame(rows, columns=headers)
        except Exception:
            pass
    return None


def _pick_col(df: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    lower_map = {str(c).strip().lower(): c for c in df.columns}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for c in df.columns:
        cl = str(c).lower()
        for cand in candidates:
            if cand.lower() in cl:
                return c
    return None


def fetch_gangtise_index_spots() -> dict[str, dict]:
    """用 Gangtise 0 积分免费 quote(data_type='snap') 拉取沪深 300 / 中证 1000 实时快照。"""
    out: dict[str, dict] = {}
    try:
        client = get_gangtise_client(timeout=15)
        if client is None:
            return out
        raw = client.call_tool("quote", {"securities": "000300.SH,000852.SH", "data_type": "snap"})
        df = _extract_csv_df(raw)
        if df is None or df.empty:
            return out

        code_col = _pick_col(df, ("security_code", "code", "证券代码", "代码"))
        price_col = _pick_col(df, ("last_price", "close", "price", "最新价", "收盘价", "收盘"))
        high_col = _pick_col(df, ("high", "最高价", "最高"))
        date_col = _pick_col(df, ("trade_date", "date", "交易日期", "日期", "datetime", "更新时间"))
        time_col = _pick_col(df, ("trade_time", "quote_time", "datetime", "更新时间", "行情时间", "交易时间", "time"))
        if not (code_col and price_col):
            return out

        for _, row in df.iterrows():
            raw_code = str(row[code_col]).upper()
            key = "sh000300" if "000300" in raw_code else ("sh000852" if "000852" in raw_code else "")
            if not key:
                continue
            last = pd.to_numeric(row[price_col], errors="coerce")
            if pd.isna(last) or not math.isfinite(last) or float(last) <= 0:
                continue
            high_v = pd.to_numeric(row[high_col], errors="coerce") if high_col else None
            high_today = float(high_v) if pd.notna(high_v) and math.isfinite(high_v) and high_v >= last else None
            observed = _source_date(row[date_col]) if date_col else None
            if observed is None:
                continue
            dt_str = observed.isoformat()
            ts = _spot_time(observed, row[time_col]) if time_col else None
            if ts is None and date_col:
                ts = _spot_time(observed, row[date_col])
            out[key] = {
                "name": "沪深300" if key == "sh000300" else "中证1000",
                "last": float(last),
                "high_today": high_today,
                "market_date": dt_str,
                "observed_at": ts.isoformat() if ts else None,
                "source": "gangtise",
            }
    except Exception as e:
        log.warning("Gangtise 实时行情拉取失败，将回退腾讯源: %s", e)
    return out


@lru_cache(maxsize=8)
def _annual_sessions(end: date) -> frozenset[date]:
    first = end - timedelta(weeks=52) + timedelta(days=1)
    return frozenset(session_dates(first, end) or ())


def _take_daily_bars(fresh: dict, code: str, dates, highs, closes=None, volumes=None, *, opens=None, lows=None) -> None:
    # All providers go through the same date, coverage and numeric validity checks.
    bars = pd.DataFrame({
        "day": list(dates), "high": list(highs),
        "close": list(closes) if closes is not None else None,
        "volume": list(volumes) if volumes is not None else None,
        "open": list(opens) if opens is not None else None,
        "low": list(lows) if lows is not None else None,
    })
    now = datetime.now(CN_TZ)
    bars["day"] = bars.day.map(_source_date)
    bars = bars[bars.day.notna() & (bars.day <= now.date())].drop_duplicates("day", keep="last").sort_values("day")
    if bars.empty:
        return
    end = bars.day.iloc[-1]
    expected = _annual_sessions(end) if _daily_usable(end, now.date()) else frozenset()
    if not expected:
        return
    bars = bars.set_index("day")
    valid_sessions = session_dates(bars.index.min(), end)
    if valid_sessions is None:
        return
    bars = bars[bars.index.isin(valid_sessions)]
    for col in ("high", "close", "volume", "open", "low"):
        vals = pd.to_numeric(bars[col], errors="coerce")
        bars[col] = vals.where(vals.map(math.isfinite) & (vals > 0))
    high = bars.high.dropna()
    if expected.issubset(high.index):
        field = f"high_52w.{code}"
        accepted = _record(fresh, field, float(high.loc[sorted(expected)].max()), end)
        if accepted and (end < now.date() or now.hour >= 15):
            # For the next session only keep the part of this verified window
            # which will still be inside its 52 weeks. Today's incomplete daily
            # bar must never be carried forward as a completed session.
            for step in range(1, 16):
                following = end + timedelta(days=step)
                if is_session(following) is True:
                    first = following - timedelta(weeks=52) + timedelta(days=1)
                    retained = sorted(d for d in expected if d >= first)
                    fresh["field_meta"][field]["carry"] = {
                        "for_date": following.isoformat(), "high": float(high.loc[retained].max())
                    }
                    break
    # Both daily statistics require completed bars. Intraday volume is partial.
    if now.hour < 15 and end == now.date():
        bars = bars.iloc[:-1]
    if bars.empty:
        return
    end = bars.index[-1]
    close = bars.close.dropna()
    series = fresh.setdefault("repair_close_series", {}).setdefault(code, {})
    for day, price in close.tail(105).items():
        series.setdefault(day.isoformat(), float(price))
    # Retain completed opening and low prices from the same queries for signal outcomes.
    ranges = fresh.setdefault("review_ranges", {}).setdefault(code, {})
    for bar in bars.loc[close.tail(105).index].itertuples():
        values = {}
        if pd.notna(bar.open) and (pd.isna(bar.high) or bar.open <= bar.high):
            values["open"] = float(bar.open)
        if pd.notna(bar.low) and bar.low <= min(bar.close, values.get("open", bar.close)):
            values["low"] = float(bar.low)
        if values:
            row = ranges.setdefault(bar.Index.isoformat(), {})
            for field, value in values.items():
                row.setdefault(field, value)
    if code != "sh000300":
        return
    latest_sessions = sorted(_annual_sessions(end))[-21:]
    if len(latest_sessions) == 21 and set(latest_sessions).issubset(close.index):
        rv = float(close.pct_change().tail(20).std() * (252 ** 0.5) * 100)
        if pd.notna(rv):
            _record(fresh, "rv20", round(rv, 2), end)
    # A share markets typically have fewer than 252 sessions in 52 calendar
    # weeks. This percentile uses its own 252-completed-session window.
    volume_days = (session_dates(end - timedelta(days=410), end) or [])[-252:]
    volume = bars.volume.dropna()
    if len(volume_days) == 252 and set(volume_days).issubset(volume.index):
        roll = volume.loc[volume_days].rolling(5).mean().dropna()
        if not roll.empty:
            pct = float((roll <= roll.iloc[-1]).mean() * 100)
            _record(fresh, "vol_drought_pctile", round(pct, 1), end)


def fetch_gangtise_52w_highs(cache: dict) -> bool:
    """优先用 Gangtise 0 积分免费日K（分段防 100 行截断）刷新 52 周高点、地量分位与 RV20；
    缺失时强制触发腾讯 1 年日K → 东财日K → yfinance 多级补拉。
    """
    fresh: dict = {"high_52w": {}, "vol_drought_pctile": None, "rv20": None}
    now_dt = datetime.now(CN_TZ)
    try:
        client = get_gangtise_client(timeout=20)
        if client is not None:
            chunks: list[pd.DataFrame] = []
            win_start = now_dt - timedelta(days=410)
            cur = win_start
            while cur <= now_dt:
                nxt = min(cur + timedelta(days=55), now_dt)
                raw = client.call_tool(
                    "quote",
                    {
                        "securities": "000300.SH,000852.SH",
                        "data_type": "daily",
                        "start_date": cur.strftime("%Y-%m-%d"),
                        "end_date": nxt.strftime("%Y-%m-%d"),
                        "adjust_mode": "none",
                    },
                )
                part = _extract_csv_df(raw)
                if part is not None and not part.empty:
                    chunks.append(part)
                cur = nxt + timedelta(days=1)

            if chunks:
                df = pd.concat(chunks, ignore_index=True)
                code_col = _pick_col(df, ("security_code", "code", "证券代码", "代码"))
                date_col = _pick_col(df, ("trade_date", "date", "交易日期", "日期"))
                high_col = _pick_col(df, ("high", "最高价", "最高"))
                close_col = _pick_col(df, ("close", "收盘价", "收盘"))
                open_col = _pick_col(df, ("open", "开盘价", "开盘"))
                low_col = _pick_col(df, ("low", "最低价", "最低"))
                vol_col = _pick_col(df, ("volume", "vol", "成交量", "amount", "成交额"))
                if code_col and high_col and date_col:
                    for sym, key in (("000300", "sh000300"), ("000852", "sh000852")):
                        sub = df[df[code_col].astype(str).str.contains(sym, na=False)]
                        if not sub.empty:
                            _take_daily_bars(fresh, key, sub[date_col], sub[high_col],
                                             sub[close_col] if close_col else None,
                                             sub[vol_col] if vol_col else None,
                                             opens=sub[open_col] if open_col else None, lows=sub[low_col] if low_col else None)
    except Exception as e:
        log.warning("Gangtise 52w 高点与量波拉取失败: %s", e)

    def missing_targets():
        def missing(field):
            observed = _observed(fresh, field)
            return observed is None or (now_dt.hour >= 15 and observed != now_dt.date())
        completed = now_dt.date() if now_dt.hour >= 15 else previous_session(now_dt.date())
        recent = set((session_dates(completed - timedelta(days=110), completed) or [])[-60:]) if completed else set()
        def lacks_closes(code):
            available = fresh.get("repair_close_series", {}).get(code, {})
            return any(d.isoformat() not in available for d in recent)
        return [k for k in ("sh000300", "sh000852")
                if lacks_closes(k) or missing(f"high_52w.{k}") or
                (k == "sh000300" and (missing("vol_drought_pctile") or missing("rv20")))]

    # 兜底 1：腾讯财经过去 1 年日K JSON
    tx_targets = missing_targets()
    if tx_targets:
        start_tx = (now_dt - timedelta(days=410)).strftime("%Y-%m-%d")
        end_tx = now_dt.strftime("%Y-%m-%d")
        for k in tx_targets:
            try:
                url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={k},day,{start_tx},{end_tx},300,"
                r = requests.get(url, timeout=10)
                r.raise_for_status()
                node = (r.json().get("data") or {}).get(k) or {}
                bars = node.get("day") or node.get("qfqday") or []
                rows = [b for b in bars if len(b) >= 6]
                if rows:
                    _take_daily_bars(fresh, k, [b[0] for b in rows], [b[3] for b in rows],
                                     [b[2] for b in rows], [b[5] for b in rows], opens=[b[1] for b in rows], lows=[b[4] for b in rows])
            except Exception as e:
                log.warning("腾讯日K %s 补拉失败: %s", k, e)

    # 兜底 2：东方财富历史日K JSON
    em_targets = missing_targets()
    if em_targets:
        em_map = {"sh000300": "1.000300", "sh000852": "1.000852"}
        beg = (now_dt - timedelta(days=410)).strftime("%Y%m%d")
        end_em = now_dt.strftime("%Y%m%d")
        for k in em_targets:
            try:
                url = (
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
                    f"?secid={em_map[k]}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56"
                    f"&klt=101&fqt=0&beg={beg}&end={end_em}"
                )
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
                r.raise_for_status()
                klines = ((r.json().get("data") or {}).get("klines")) or []
                rows = [ln.split(",") for ln in klines if len(ln.split(",")) >= 6]
                if rows:
                    _take_daily_bars(fresh, k, [b[0] for b in rows], [b[3] for b in rows],
                                     [b[2] for b in rows], [b[5] for b in rows], opens=[b[1] for b in rows], lows=[b[4] for b in rows])
            except Exception as e:
                log.warning("东财日K %s 补拉失败: %s", k, e)

    # 兜底 3：yfinance 日线（覆盖 52 个自然周及独立的 252 日量能窗口）
    yf_targets = missing_targets()
    if yf_targets:
        try:
            import yfinance as yf  # type: ignore
            yf_map = {"sh000300": "000300.SS", "sh000852": "000852.SS"}
            for k in yf_targets:
                hist = yf.Ticker(yf_map[k]).history(period="2y", auto_adjust=False)
                if hist is not None and len(hist) >= 200:
                    _take_daily_bars(fresh, k, hist.index, hist["High"], hist["Close"], hist.get("Volume"),
                                     opens=hist.get("Open"), lows=hist.get("Low"))
        except Exception as e:
            log.warning("Yahoo 兜底日K失败: %s", e)

    for key, series in fresh.get("repair_close_series", {}).items():
        stored = cache.setdefault("repair_close_series", {}).get(key, {})
        merged = {**stored, **series}
        cache["repair_close_series"][key] = {day: merged[day] for day in sorted(merged)[-125:]}
    for code, updates in fresh.get("review_ranges", {}).items():
        stored = cache.setdefault("review_ranges", {}).setdefault(code, {})
        for day, values in updates.items():
            stored.setdefault(day, {}).update(values)
        cache["review_ranges"][code] = {day: stored[day] for day in sorted(stored)[-125:]}
    for field, meta in fresh.get("field_meta", {}).items():
        observed = _source_date(meta["observed_date"])
        if field.startswith("high_52w."):
            value = fresh["high_52w"][field.split(".")[1]]
        else:
            value = fresh[field]
        if _record(cache, field, value, observed) and "carry" in meta:
            cache["field_meta"][field]["carry"] = meta["carry"]
    return bool(fresh.get("field_meta"))


def fetch_tencent_index_spots(codes: list[str] | None = None) -> dict[str, dict]:
    """腾讯财经单次批量拉取 A 股主要指数实时价（轻量兜底源）。"""
    codes = codes or ["sh000300", "sh000852"]
    url = f"https://qt.gtimg.cn/q={','.join(codes)}"
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    r.encoding = "gbk"
    out: dict[str, dict] = {}
    for line in r.text.strip().splitlines():
        m = re.match(r'v_([^=]+)="([^"]*)";?', line.strip())
        if not m:
            continue
        code = m.group(1)
        parts = m.group(2).split("~")
        if len(parts) < 35:
            continue
        try:
            last = float(parts[3])
            high_today = float(parts[33]) if parts[33] else None
            if high_today is not None and (not math.isfinite(high_today) or high_today < last):
                high_today = None
            ts_raw = parts[30]
            observed = _source_date(ts_raw[:8])
            if observed is None or not math.isfinite(last) or last <= 0:
                continue
            mkt_date = observed.isoformat()
            ts = _spot_time(observed, ts_raw)
            out[code] = {
                "name": parts[1],
                "last": last,
                "high_today": high_today,
                "market_date": mkt_date,
                "observed_at": ts.isoformat() if ts else None,
                "source": "tencent",
            }
        except Exception as e:
            log.warning("解析腾讯行情 %s 失败: %s", code, e)
    return out


def _fetch_optbbs_min_vix(filename: str) -> tuple[float, float | None, datetime] | None:
    response = requests.get(f"http://1.optbbs.com/d/csv/d/{filename}", timeout=6)
    response.raise_for_status()
    now = datetime.now(CN_TZ)
    try:
        file_day = parsedate_to_datetime(response.headers.get("Last-Modified", "")).astimezone(CN_TZ).date()
    except (TypeError, ValueError, OverflowError):
        file_day = None
    # optbbs typically sends only HH:MM:SS. HTTP Date describes the download,
    # whereas Last-Modified identifies which day's file the server is serving.
    previous = {}
    latest = None
    for line in response.text.strip().splitlines()[1:]:
        cols = [v.strip() for v in line.split(",")]
        if len(cols) < 2:
            continue
        ts = cols[0]
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", ts):
            if not file_day:
                continue
            ts = f"{file_day} {ts.zfill(8 if ts.count(':') == 2 else 5)}"
        observed = _source_time(ts.replace("/", "-"))
        if observed is None or observed.date() != now.date():
            continue
        try:
            if len(cols) > 2 and cols[2]:
                previous[observed.date()] = float(cols[2])
            val = float(cols[1])
        except ValueError:
            continue
        if 5 <= val <= 120 and _recent_quote(observed, now) and (latest is None or observed >= latest[1]):
            latest = val, observed
    return (latest[0], previous.get(latest[1].date()), latest[1]) if latest else None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_option_price(spot: float, strike: float, t_years: float, sigma: float, is_call: bool, r: float = 0.018) -> float:
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return 0.0
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-r * t_years)
    if is_call:
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _solve_bs_iv(price: float, spot: float, strike: float, t_years: float, is_call: bool, r: float = 0.018) -> float | None:
    """二分法反推欧式期权平值隐含波动率（返回百分数，如 21.5 表示 21.5%）。"""
    if price <= 0 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    disc = math.exp(-r * t_years)
    intrinsic = max(0.0, spot - strike * disc) if is_call else max(0.0, strike * disc - spot)
    if price <= intrinsic + 1e-5:
        return None
    lo, hi = 0.04, 1.50
    p_lo = _bs_option_price(spot, strike, t_years, lo, is_call, r)
    p_hi = _bs_option_price(spot, strike, t_years, hi, is_call, r)
    if price < p_lo or price > p_hi:
        return None
    for _ in range(42):
        mid = 0.5 * (lo + hi)
        if _bs_option_price(spot, strike, t_years, mid, is_call, r) < price:
            lo = mid
        else:
            hi = mid
    iv_pct = round(0.5 * (lo + hi) * 100.0, 2)
    return iv_pct if 5.0 <= iv_pct <= 120.0 else None


def compute_model_free_variance(
    chain_by_strike: dict[float, dict[str, float]],
    t_yr: float,
    r: float = 0.02,
) -> float | None:
    """按 CBOE VIX / 上交所 iVIX 标准无模型方差公式计算单期限方差 σ²。

    chain_by_strike: {strike: {"C": call_mid, "P": put_mid}}
    """
    if t_yr <= 0 or len(chain_by_strike) < 4:
        return None
    both_strikes = [k for k, legs in chain_by_strike.items() if "C" in legs and "P" in legs]
    if not both_strikes:
        return None
    ert = math.exp(r * t_yr)
    k_star = min(both_strikes, key=lambda k: abs(chain_by_strike[k]["C"] - chain_by_strike[k]["P"]))
    forward = k_star + ert * (chain_by_strike[k_star]["C"] - chain_by_strike[k_star]["P"])
    if forward <= 0 or not math.isfinite(forward):
        return None

    sorted_k = sorted(chain_by_strike.keys())
    below_f = [k for k in sorted_k if k <= forward]
    k0 = below_f[-1] if below_f else sorted_k[0]

    # 选取虚值认沽 (K < K0)、平值均值 (K == K0) 与虚值认购 (K > K0)
    selected: list[tuple[float, float]] = []
    for k in sorted_k:
        legs = chain_by_strike[k]
        if k < k0 and "P" in legs and legs["P"] > 0:
            selected.append((k, legs["P"]))
        elif k > k0 and "C" in legs and legs["C"] > 0:
            selected.append((k, legs["C"]))
        elif abs(k - k0) < 1e-9:
            vals = [legs[s] for s in ("C", "P") if s in legs and legs[s] > 0]
            if vals:
                selected.append((k, sum(vals) / len(vals)))

    if len(selected) < 4:
        return None

    contrib = 0.0
    n = len(selected)
    for i, (k, q) in enumerate(selected):
        if i == 0:
            dk = selected[1][0] - k
        elif i == n - 1:
            dk = k - selected[n - 2][0]
        else:
            dk = 0.5 * (selected[i + 1][0] - selected[i - 1][0])
        if dk > 0 and k > 0:
            contrib += (dk / (k * k)) * ert * q

    var = (2.0 / t_yr) * contrib - (1.0 / t_yr) * ((forward / k0 - 1.0) ** 2)
    return var if (math.isfinite(var) and 0.0025 <= var <= 1.44) else None


def interpolate_30d_model_free_iv(
    t1_days: int,
    var1: float,
    t2_days: int | None = None,
    var2: float | None = None,
) -> float | None:
    """按 CBOE/iVIX 规则在近月 (T1) 与次月 (T2) 总方差间线性插值至 30 天恒定期限波动率（%）。"""
    if t1_days <= 0 or var1 <= 0:
        return None
    if t2_days is not None and var2 is not None and var2 > 0 and t2_days > t1_days and t1_days <= 30 <= t2_days:
        t1 = t1_days / 365.0
        t2 = t2_days / 365.0
        w1 = (t2_days - 30.0) / (t2_days - t1_days)
        w2 = (30.0 - t1_days) / (t2_days - t1_days)
        tot_var_30 = (t1 * var1 * w1 + t2 * var2 * w2) * (365.0 / 30.0)
    else:
        tot_var_30 = var1
    if tot_var_30 <= 0 or not math.isfinite(tot_var_30):
        return None
    iv_pct = round(math.sqrt(tot_var_30) * 100.0, 2)
    return iv_pct if 5.0 <= iv_pct <= 120.0 else None


def _fetch_sina_etf_atm_iv(
    now: datetime,
    skew_out: dict[str, float] | None = None,
) -> dict[str, tuple[float, float | None, datetime]]:
    """直连新浪上交所 50ETF / 300ETF 全链期权：优先算 CBOE/iVIX 30日无模型隐波 + 偏度（Skew），合约不足时平滑回退平值 BS 隐波。"""
    hdr = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}
    quotes: dict[str, tuple[float, float | None, datetime]] = {}
    try:
        m_res = requests.get(
            "https://stock.finance.sina.com.cn/futures/api/openapi.php/StockOptionService.getStockName",
            headers=hdr,
            timeout=6,
        ).json()
        months = sorted(set((m_res.get("result") or {}).get("data", {}).get("contractMonth") or []))
        if not months:
            return quotes

        # 拉取 50ETF / 300ETF 现货价
        spot_txt = requests.get("https://hq.sinajs.cn/list=sh510050,sh510300", headers=hdr, timeout=5).text
        spots: dict[str, float] = {}
        for code, etf in (("50", "sh510050"), ("300", "sh510300")):
            m = re.search(rf'hq_str_{etf}="([^"]+)"', spot_txt)
            if m:
                ps = m.group(1).split(",")
                if len(ps) > 3:
                    val = float(ps[3] or 0) or float(ps[2] or 0)
                    if val > 0:
                        spots[code] = val

        for code, etf in (("50", "510050"), ("300", "510300")):
            spot = spots.get(code)
            if not spot:
                continue
            term_chains: list[tuple[int, dict[float, dict[str, float]], dict[float, dict[str, tuple[float, datetime]]], datetime]] = []
            for ym in months[:3]:
                ym_s = ym.replace("-", "")[2:]
                list_txt = requests.get(
                    f"https://hq.sinajs.cn/list=OP_UP_{etf}{ym_s},OP_DOWN_{etf}{ym_s}",
                    headers=hdr,
                    timeout=5,
                ).text
                call_codes, put_codes = [], []
                for ln in list_txt.strip().splitlines():
                    found = re.findall(r"CON_OP_\d+", ln)
                    if "OP_UP_" in ln:
                        call_codes.extend(found)
                    elif "OP_DOWN_" in ln:
                        put_codes.extend(found)
                all_codes = call_codes + put_codes
                if not all_codes:
                    continue
                px_by_strike: dict[float, dict[str, float]] = {}
                iv_by_strike: dict[float, dict[str, tuple[float, datetime]]] = {}
                call_set = set(call_codes)
                chosen_dte = None
                ts_latest = None
                for i in range(0, len(all_codes), 80):
                    q_txt = requests.get(
                        "https://hq.sinajs.cn/list=" + ",".join(all_codes[i : i + 80]),
                        headers=hdr,
                        timeout=5,
                    ).text
                    for ln in q_txt.strip().splitlines():
                        m = re.search(r'(CON_OP_\d+)="([^"]+)"', ln)
                        if not m:
                            continue
                        cid, ps = m.group(1), m.group(2).split(",")
                        if len(ps) <= 46:
                            continue
                        obs = _source_time(ps[32])
                        if not _recent_quote(obs, now):
                            continue
                        exp_d = _source_date(ps[46])
                        if exp_d is None:
                            continue
                        dte = (exp_d - now.date()).days
                        if dte < 7:
                            continue
                        chosen_dte = dte
                        ts_latest = obs if ts_latest is None else max(ts_latest, obs)
                        try:
                            strike = float(ps[7])
                            bid, last_p, ask = float(ps[1] or 0), float(ps[2] or 0), float(ps[3] or 0)
                        except ValueError:
                            continue
                        if strike <= 0 or abs(strike - spot) / spot > 0.25:
                            continue
                        px = 0.5 * (bid + ask) if (bid > 0 and ask > 0) else last_p
                        if px <= 0:
                            continue
                        side = "C" if cid in call_set else "P"
                        px_by_strike.setdefault(strike, {})[side] = px
                        if abs(strike - spot) / spot <= 0.08:
                            iv = _solve_bs_iv(px, spot, strike, dte / 365.0, is_call=(side == "C"))
                            if iv is not None:
                                iv_by_strike.setdefault(strike, {})[side] = (iv, obs)
                if chosen_dte is not None and px_by_strike and ts_latest is not None:
                    term_chains.append((chosen_dte, px_by_strike, iv_by_strike, ts_latest))
                if len(term_chains) >= 2:
                    break

            if not term_chains:
                continue

            term_chains.sort(key=lambda x: x[0])
            # 1) 优先计算 30 日无模型隐波（Model-Free iVIX）
            mf_iv = None
            var1 = compute_model_free_variance(term_chains[0][1], term_chains[0][0] / 365.0)
            if var1 is not None:
                if len(term_chains) >= 2:
                    var2 = compute_model_free_variance(term_chains[1][1], term_chains[1][0] / 365.0)
                    mf_iv = interpolate_30d_model_free_iv(term_chains[0][0], var1, term_chains[1][0], var2)
                else:
                    mf_iv = interpolate_30d_model_free_iv(term_chains[0][0], var1)

            # 2) 计算近月期权偏度（Skew = 3%~7% 虚值 Put IV - 虚值 Call IV，正值=抢买暴跌Put，负值=抢买暴涨Call）
            if skew_out is not None:
                near_iv = term_chains[0][2]
                otm_puts = [v[0] for k, legs in near_iv.items() if 0.92 * spot <= k <= 0.975 * spot and "P" in legs for v in [legs["P"]]]
                otm_calls = [v[0] for k, legs in near_iv.items() if 1.025 * spot <= k <= 1.08 * spot and "C" in legs for v in [legs["C"]]]
                if otm_puts and otm_calls:
                    skew_out[code] = round((sum(otm_puts) / len(otm_puts)) - (sum(otm_calls) / len(otm_calls)), 2)

            if mf_iv is not None:
                quotes[code] = (mf_iv, None, max(tc[3] for tc in term_chains))
                continue

            # 3) 兜底：平滑回退近月平值 BS 隐波
            by_strike = term_chains[0][2]
            if by_strike:
                best_k = min(by_strike.keys(), key=lambda k: (len(by_strike[k]) < 2, abs(k - spot)))
                legs = by_strike[best_k]
                ivs = [v[0] for v in legs.values()]
                ts_latest = max(v[1] for v in legs.values())
                quotes[code] = (round(sum(ivs) / len(ivs), 2), None, ts_latest)
    except Exception as exc:
        log.debug("新浪全链期权无模型隐波/偏度计算失败: %s", exc)
    return quotes


def fetch_intraday_qvix(cache: dict, ttl_seconds: int = 300) -> dict:
    now = datetime.now(CN_TZ)
    cached_ts = float(cache.get("qvix_cached_ts") or 0)
    timestamps = cache.get("qvix_observed_at") or {}
    if (0 <= now.timestamp() - cached_ts < ttl_seconds and timestamps
            and all(_recent_quote(_source_time(ts), now) for ts in timestamps.values())):
        return {"qvix": cache["qvix_cached_val"], "qvix_50": cache.get("qvix_50_val"),
                "qvix_300": cache.get("qvix_300_val"), "qvix_change_pct": cache.get("qvix_change_pct"),
                "qvix_source": cache.get("qvix_source") or "QVIX(50/300ETF)", "qvix_observed_at": timestamps,
                "qvix_skew": cache.get("qvix_skew"), "qvix_skew_tag": cache.get("qvix_skew_tag")}

    quotes = {}
    qvix_source = "QVIX(50/300ETF)"
    for code in ("50", "300"):
        try:
            quote = _fetch_optbbs_min_vix(f"vix{code}.csv")
            if quote:
                quotes[code] = quote
        except (requests.RequestException, ValueError) as exc:
            log.debug("optbbs %sETF QVIX 拉取失败: %s", code, exc)

    # The fallback can provide dated minute rows. A date-less time series or a
    # daily closing value cannot independently confirm an intraday quote.
    if not quotes and (ak := _try_import_akshare()) is not None:
        try:
            df = ak.index_option_50etf_min_qvix()
            time_col = _pick_col(df, ("datetime", "时间", "time"))
            val_col = _pick_col(df, ("qvix",))
            if time_col and val_col:
                for _, row in df.iloc[::-1].iterrows():
                    ts = _source_time(str(row[time_col]))
                    val = pd.to_numeric(row[val_col], errors="coerce")
                    if _recent_quote(ts, now) and 5 <= val <= 120:
                        quotes["50"] = float(val), None, ts
                        break
        except Exception as exc:
            log.debug("AKShare 分时 QVIX 拉取失败: %s", exc)

    # 第二热备：新浪上交所 50/300ETF 全链 30 日无模型隐波 + 偏度（Skew，独立不依赖 optbbs）
    skew_map: dict[str, float] = {}
    if not quotes:
        try:
            quotes = _fetch_sina_etf_atm_iv(now, skew_out=skew_map)
        except TypeError:
            quotes = _fetch_sina_etf_atm_iv(now)
        if quotes:
            qvix_source = "iVIX_MF(50/300ETF)"

    result = {"qvix": None, "qvix_50": None, "qvix_300": None, "qvix_change_pct": None,
              "qvix_source": None, "qvix_observed_at": {}, "qvix_skew": None, "qvix_skew_tag": None}
    if quotes:
        code = max(quotes, key=lambda name: quotes[name][0])
        value, prev, observed = quotes[code]
        if not prev and _observed(cache, "qvix_prev_close") == previous_session(now.date()):
            prev = (cache.get("qvix_close_by_etf") or {}).get(code)
        change = round(value / prev - 1, 4) if prev and prev > 0 else None
        timestamps = {name: quote[2].isoformat() for name, quote in quotes.items()}
        for name, quote in quotes.items():
            result[f"qvix_{name}"] = quote[0]
        skew_val = skew_map.get(code) if skew_map else None
        if skew_val is None and skew_map:
            skew_val = round(sum(skew_map.values()) / len(skew_map), 2)
        skew_tag = (
            "抢买暴跌 Put（尾部避险）" if (skew_val is not None and skew_val >= 3.0)
            else ("抢买暴涨 Call（追涨偏热）" if (skew_val is not None and skew_val <= -3.0)
                  else ("偏度中性" if skew_val is not None else None))
        )
        result.update(qvix=round(value, 2), qvix_change_pct=change,
                      qvix_source=qvix_source, qvix_observed_at=timestamps,
                      qvix_skew=skew_val, qvix_skew_tag=skew_tag)
        _record(cache, "qvix_cached_val", result["qvix"], observed.date())
        cache.update(qvix_50_val=result["qvix_50"], qvix_300_val=result["qvix_300"],
                     qvix_cached_ts=now.timestamp(), qvix_change_pct=change,
                     qvix_source=qvix_source, qvix_observed_at=timestamps,
                     qvix_skew=skew_val, qvix_skew_tag=skew_tag)
        save_daily_cache(cache)
    return result


def fetch_intraday_sse_pcr(cache: dict, ttl_seconds: int = 300) -> float | None:
    """直连新浪上交所期权接口汇总 50ETF + 300ETF 近两月认沽/认购成交量比 PCR（5 分钟缓存）。"""
    now_ts = datetime.now(CN_TZ).timestamp()
    cached_ts = float(cache.get("pcr_cached_ts") or 0.0)
    day = datetime.now(CN_TZ).date()
    if (_observed(cache, "sse_pcr") == day and cache.get("sse_pcr") is not None
            and 0 <= now_ts - cached_ts < ttl_seconds):
        return float(cache["sse_pcr"])

    hdr = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}
    try:
        m_res = requests.get(
            "https://stock.finance.sina.com.cn/futures/api/openapi.php/StockOptionService.getStockName",
            headers=hdr,
            timeout=6,
        ).json()
        months = sorted(set((m_res.get("result") or {}).get("data", {}).get("contractMonth") or []))
        if not months:
            return None

        call_codes: list[str] = []
        put_codes: list[str] = []
        for etf in ("510050", "510300"):
            for ym in months[:2]:
                ym_s = ym.replace("-", "")[2:]
                txt = requests.get(
                    f"https://hq.sinajs.cn/list=OP_UP_{etf}{ym_s},OP_DOWN_{etf}{ym_s}",
                    headers=hdr,
                    timeout=5,
                ).text
                for ln in txt.strip().splitlines():
                    codes = re.findall(r"CON_OP_\d+", ln)
                    if "OP_UP_" in ln:
                        call_codes.extend(codes)
                    elif "OP_DOWN_" in ln:
                        put_codes.extend(codes)

        def _sum_vol(codes: list[str]) -> float:
            tot = 0.0
            seen = set()
            for i in range(0, len(codes), 80):
                batch = ",".join(codes[i : i + 80])
                r_txt = requests.get(f"https://hq.sinajs.cn/list={batch}", headers=hdr, timeout=5).text
                for ln in r_txt.strip().splitlines():
                    m = re.search(r'(CON_OP_\d+)="([^"]+)"', ln)
                    if m:
                        ps = m.group(2).split(",")
                        if len(ps) > 41 and _source_date(ps[32]) == day and ps[41] and m[1] not in seen:
                            seen.add(m[1])
                            tot += float(ps[41])
            return tot if seen == set(codes) else 0.0

        c_vol = _sum_vol(call_codes)
        p_vol = _sum_vol(put_codes)
        if c_vol > 1000 and p_vol > 0:
            pcr = round(p_vol / c_vol, 4)
            _record(cache, "sse_pcr", pcr, day)
            cache["pcr_cached_ts"] = now_ts
            save_daily_cache(cache)
            return pcr
    except Exception as e:
        log.debug("新浪期权 PCR 拉取失败: %s", e)
    return None


def _third_friday(year: int, month: int) -> date:
    """计算中金所股指期货交割日（合约月份第三个星期五）。"""
    cal = calendar.monthcalendar(year, month)
    fridays = [wk[calendar.FRIDAY] for wk in cal if wk[calendar.FRIDAY] != 0]
    return date(year, month, fridays[2])


def _cffex_candidate_yms(today: date) -> list[tuple[int, int]]:
    """生成当前中金所在市的当月、下月、随后的两个季月 (year, month) 列表。"""
    res: list[tuple[int, int]] = []
    y, m = today.year, today.month
    for offset in range(0, 10):
        ym_y = y + (m - 1 + offset) // 12
        ym_m = (m - 1 + offset) % 12 + 1
        if offset < 2 or ym_m in (3, 6, 9, 12):
            if (ym_y, ym_m) not in res:
                res.append((ym_y, ym_m))
        if len(res) >= 4:
            break
    return res


def session_on_or_after(day: date) -> date | None:
    for offset in range(15):
        candidate = day + timedelta(days=offset)
        if is_session(candidate) is True:
            return candidate
    return None


def _contract_expiry(year: int, month: int) -> date | None:
    return session_on_or_after(_third_friday(year, month))


def _valid_basis_cache(cached: dict | None, now: datetime) -> bool:
    if not isinstance(cached, dict) or not _recent_quote(_source_time(str(cached.get("observed_at", ""))), now):
        return False
    for prefix, field in (("IM", "contract"), ("IC", "ic_contract")):
        if prefix == "IC":
            if cached.get(field) is None:
                continue
            if not _recent_quote(_source_time(str(cached.get("ic_observed_at", ""))), now):
                return False
        match = re.fullmatch(prefix + r"(\d{2})(0[1-9]|1[0-2])", str(cached.get(field)))
        if not match:
            return False
        expiry = _contract_expiry(2000 + int(match[1]), int(match[2]))
        if not expiry or (expiry - now.date()).days < 7:
            return False
    return True


def fetch_intraday_im_basis(cache: dict, zz1000_spot: float | None = None, ttl_seconds: int = 300) -> dict | None:
    """实时计算中证 1000（IM）及中证 500（IC）股指期货主力活跃合约年化基差贴水率（5 分钟缓存）。
    仅选用距交割日 >= 7 天的持仓最大合约，规避交割周极短剩余期限导致的年化放大噪音。
    """
    now_dt = datetime.now(CN_TZ)
    now_ts = now_dt.timestamp()
    cached = cache.get("im_basis_cached")
    cached_ts = float(cache.get("im_basis_cached_ts") or 0.0)
    if 0 <= now_ts - cached_ts < ttl_seconds and _valid_basis_cache(cached, now_dt):
        return cached

    today_d = now_dt.date()
    yms = _cffex_candidate_yms(today_d)
    im_syms = [f"nf_IM{str(y)[2:]}{m:02d}" for y, m in yms]
    ic_syms = [f"nf_IC{str(y)[2:]}{m:02d}" for y, m in yms]
    all_syms = im_syms + ic_syms + ["sh000852", "sh000905"]

    hdr = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get(f"https://hq.sinajs.cn/list={','.join(all_syms)}", headers=hdr, timeout=6)
        r.encoding = "gbk"
        raw_map: dict[str, str] = {}
        for ln in r.text.strip().splitlines():
            m = re.search(r'hq_str_([^=]+)="([^"]*)"', ln)
            if m and m.group(2):
                raw_map[m.group(1)] = m.group(2)

        def _spot_px(code: str, override: float | None = None) -> float | None:
            if override and override > 0:
                return float(override)
            s = raw_map.get(code)
            if not s:
                return None
            ps = s.split(",")
            if len(ps) > 31 and _recent_quote(_source_time(f"{ps[30]} {ps[31]}"), now_dt) and float(ps[3]) > 0:
                return float(ps[3])
            return None

        spot_1000 = _spot_px("sh000852", zz1000_spot)
        spot_500 = _spot_px("sh000905")

        def _pick_active_basis(prefix: str, spot: float | None) -> dict | None:
            if not spot or spot <= 0:
                return None
            valid_contracts: list[dict] = []
            for y, m in yms:
                exp = _contract_expiry(y, m)
                if exp is None:
                    continue
                dte = (exp - today_d).days
                if dte < 7:
                    continue
                sym = f"nf_{prefix}{str(y)[2:]}{m:02d}"
                body = raw_map.get(sym)
                if not body:
                    continue
                ps = body.split(",")
                if len(ps) < 38:
                    continue
                observed = _source_time(f"{ps[36]} {ps[37]}")
                if not _recent_quote(observed, now_dt):
                    continue
                px = float(ps[3]) if ps[3] and float(ps[3]) > 0 else 0.0
                oi = float(ps[6]) if ps[6] else 0.0
                if px <= 0:
                    continue
                pts = px - spot
                ann_pct = (px / spot - 1.0) * (365.0 / dte) * 100.0
                valid_contracts.append({
                    "contract": f"{prefix}{str(y)[2:]}{m:02d}",
                    "fut_price": round(px, 2),
                    "spot_price": round(spot, 2),
                    "basis_pts": round(pts, 2),
                    "basis_ann_pct": round(ann_pct, 2),
                    "dte": dte,
                    "open_interest": int(oi),
                    "observed_at": observed.isoformat(),
                    "expiry": exp.isoformat(),
                })
            if not valid_contracts:
                return None
            valid_contracts.sort(key=lambda x: x["open_interest"], reverse=True)
            return valid_contracts[0]

        im_best = _pick_active_basis("IM", spot_1000)
        ic_best = _pick_active_basis("IC", spot_500)
        if im_best:
            res = {
                **im_best,
                "ic_contract": ic_best["contract"] if ic_best else None,
                "ic_observed_at": ic_best["observed_at"] if ic_best else None,
                "ic_basis_ann_pct": ic_best["basis_ann_pct"] if ic_best else None,
            }
            _record(cache, "im_basis_cached", res, now_dt.date())
            cache["im_basis_cached_ts"] = now_ts
            save_daily_cache(cache)
            return res
    except Exception as e:
        log.debug("IM/IC 期指基差拉取失败: %s", e)
    return None


def fetch_erp_components(cache: dict) -> float | None:
    """从中证指数官网（000300 滚动 PE）与中债登 10 年期国债收益率计算权威沪深 300 ERP（%）。"""
    now_dt = datetime.now(CN_TZ)
    received = False
    try:
        s_dt = (now_dt - timedelta(days=15)).strftime("%Y%m%d")
        e_dt = now_dt.strftime("%Y%m%d")
        u_pe = f"https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=000300&startDate={s_dt}&endDate={e_dt}"
        r_pe = requests.get(u_pe, headers={"User-Agent": "Mozilla/5.0"}, timeout=8).json()
        rows = [(_source_date(x.get("tradeDate")), x) for x in (r_pe.get("data") or [])]
        for observed, row in sorted(rows, key=lambda pair: pair[0] or date.min, reverse=True):
            pe = pd.to_numeric(row.get("peg"), errors="coerce")
            if _daily_usable(observed, now_dt.date()) and pd.notna(pe) and math.isfinite(pe) and pe > 0:
                if _record(cache, "hs300_pe", round(float(pe), 3), observed):
                    close = pd.to_numeric(row.get("close"), errors="coerce")
                    cache["hs300_pe_close"] = float(close) if pd.notna(close) and close > 0 else None
                    received = True
                break
    except Exception as e:
        log.warning("中证 000300 官方 PE 拉取失败: %s", e)

    try:
        u_10y = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?reportName=RPTA_WEB_TREASURYYIELD&columns=SOLAR_DATE,EMM00166466"
            "&pageSize=5&sortColumns=SOLAR_DATE&sortTypes=-1"
        )
        r_10y = requests.get(u_10y, headers={"User-Agent": "Mozilla/5.0"}, timeout=8).json()
        items = ((r_10y.get("result") or {}).get("data")) or []
        for it in items:
            observed = _source_date(it.get("SOLAR_DATE"))
            yld = pd.to_numeric(it.get("EMM00166466"), errors="coerce")
            if _daily_usable(observed, now_dt.date()) and pd.notna(yld) and math.isfinite(yld):
                if _record(cache, "cn10y_yield", round(float(yld), 4), observed):
                    received = True
                break
    except Exception as e:
        log.warning("中债 10Y 国债收益率拉取失败: %s", e)

    pe = _daily_value(cache, "hs300_pe", now_dt.date())
    yld = _daily_value(cache, "cn10y_yield", now_dt.date())
    if received and pe and yld is not None:
        # A new PE observation cannot extend the life of an older yield (and vice versa).
        observed = min(_observed(cache, "hs300_pe"), _observed(cache, "cn10y_yield"))
        _record(cache, "erp", round(100 / pe - yld, 2), observed)
    return _daily_value(cache, "erp", now_dt.date())


def fetch_eod_new_low_pct(cache: dict) -> float | None:
    """盘后通过 Gangtise screener 导出沪深300+中证500+中证1000（共1800只代表性A股，避开单次百万单元格限制且剔除微盘壳股噪音）
    当日最低价与近 60 交易日（含当日）最低价，精确统计创 60 日新低股票占比（0 积分）。
    """
    try:
        client = get_gangtise_client(timeout=25)
        if client is None:
            return _daily_value(cache, "new_low_pct", datetime.now(CN_TZ).date())
        today = datetime.now(CN_TZ).date()
        for day in (today, previous_session(today)):
            if day is None or is_session(day) is not True:
                continue
            t_str = day.isoformat()
            sessions = session_dates(day - timedelta(days=120), day)
            if not sessions or len(sessions) < 60 or sessions[-1] != day:
                continue
            s_str = sessions[-60].isoformat()
            params = json.dumps({
                "qte_low": {"tradeDate": t_str, "adjustType": 2},
                "qte_low_intvl": {"sDate": s_str, "tradeDate": t_str, "changePeriod": 6, "adjustType": 2},
            })
            dfs: list[pd.DataFrame] = []
            for sec_id in ("1000001139", "1000005445", "1000005446"):
                raw = client.call_tool(
                    "screener",
                    {
                        "action": "run",
                        "universe": sec_id,
                        "expression": "qte_low > 0",
                        "indicators": "qte_low,qte_low_intvl",
                        "params": params,
                    },
                )
                m_url = re.search(r"(https://[^\s`\"')]+?\.csv)", raw or "")
                part = None
                if m_url:
                    r_csv = requests.get(m_url.group(1), timeout=12)
                    r_csv.raise_for_status()
                    part = pd.read_csv(StringIO(r_csv.content.decode("utf-8-sig", errors="replace")))
                else:
                    part = _extract_csv_df(raw)
                if part is not None and not part.empty:
                    dfs.append(part)

            if len(dfs) == 3:
                df = pd.concat(dfs, ignore_index=True)
                code_col = _pick_col(df, ("代码", "security_code", "code"))
                if not code_col:
                    continue
                low_cols = [c for c in df.columns if "最低" in str(c) or "qte_low" in str(c).lower()]
                intvl_cols = [c for c in low_cols if "区间" in str(c) or "intvl" in str(c).lower()]
                day_cols = [c for c in low_cols if c not in intvl_cols]
                if day_cols and intvl_cols and len(df) >= 1000:
                    # Require the provider to identify the observation date in
                    # either its rows or the daily indicator's column header.
                    date_col = next((c for c in df if str(c).strip().lower() in
                                     ("trade_date", "tradedate", "date", "日期", "交易日期", "交易日")), None)
                    if date_col:
                        df = df[df[date_col].map(_source_date) == day]
                    elif not any(_source_date(stamp) == day for stamp in
                                 re.findall(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{8}", str(day_cols[0]))):
                        continue
                    ids = df[code_col].astype("string").str.strip()
                    df = df[ids.notna() & ids.ne("")].drop_duplicates(subset=[code_col])
                    d_low = pd.to_numeric(df[day_cols[0]], errors="coerce")
                    i_low = pd.to_numeric(df[intvl_cols[0]], errors="coerce")
                    valid = (d_low > 0) & (d_low < math.inf) & (i_low > 0) & (i_low < math.inf)
                    if int(valid.sum()) >= 1000:
                        pct = float((d_low[valid] <= i_low[valid]).mean())
                        if _record(cache, "new_low_pct", round(pct, 4), day):
                            cache["field_meta"]["new_low_pct"].update(
                                sample_count=int(valid.sum()), window_start=s_str, window_end=t_str,
                            )
                            return cache["new_low_pct"]
    except Exception as e:
        log.warning("A 股 60 日新低占比刷新失败（将自动跳过归一）: %s", e)
    return _daily_value(cache, "new_low_pct", datetime.now(CN_TZ).date())


def fetch_eod_etf_share_note(cache: dict) -> str | None:
    """盘后每日仅调用 1 次（0.4 积分/日）跟踪沪深 300ETF(510300) 与中证 1000ETF(512100) 最新份额申赎动向。"""
    try:
        client = get_gangtise_client(timeout=20)
        if client is None:
            return _daily_value(cache, "etf_share_note", datetime.now(CN_TZ).date())
        raw = client.call_tool("fund_etf_share", {"securities": "510300.SH,512100.SH"})
        m_url = re.search(r"(https://[^\s`\"')]+?\.csv)", raw or "")
        df = None
        if m_url:
            r_csv = requests.get(m_url.group(1), timeout=10)
            r_csv.raise_for_status()
            df = pd.read_csv(StringIO(r_csv.content.decode("utf-8-sig", errors="replace")))
        else:
            df = _extract_csv_df(raw)

        if df is not None and not df.empty:
            code_col = _pick_col(df, ("基金代码", "security_code", "code", "代码"))
            date_col = _pick_col(df, ("交易日", "trade_date", "date", "日期"))
            chg_pct_col = _pick_col(df, ("份额变化率", "份额变动率", "变动比例", "change_pct"))
            chg_amt_col = _pick_col(df, ("规模变动", "份额变动", "share_change"))
            notes = []
            observations = []
            if code_col and date_col:
                for tag, sym in (("300ETF", "510300"), ("1000ETF", "512100")):
                    sub = df[df[code_col].astype(str).str.contains(sym, na=False)].copy()
                    if sub.empty:
                        continue
                    sub = sub.sort_values(date_col)
                    last_r = sub.iloc[-1]
                    observed = _source_date(last_r[date_col])
                    if not _daily_usable(observed, datetime.now(CN_TZ).date()):
                        continue
                    dt_s = observed.isoformat()
                    pct_v = pd.to_numeric(last_r[chg_pct_col], errors="coerce") if chg_pct_col else None
                    amt_v = pd.to_numeric(last_r[chg_amt_col], errors="coerce") if chg_amt_col else None
                    if pct_v is not None and pd.notna(pct_v) and amt_v is not None and pd.notna(amt_v):
                        observations.append(observed)
                        notes.append(f"{tag}{float(pct_v):+.2f}%({float(amt_v)/10000.0:+.1f}亿,{dt_s[5:]})")
                    elif pct_v is not None and pd.notna(pct_v):
                        observations.append(observed)
                        notes.append(f"{tag}{float(pct_v):+.2f}%({dt_s[5:]})")
            if notes:
                _record(cache, "etf_share_note", " / ".join(notes), min(observations))
                return cache["etf_share_note"]
    except Exception as e:
        log.debug("宽基 ETF 份额跟踪拉取失败: %s", e)
    return _daily_value(cache, "etf_share_note", datetime.now(CN_TZ).date())


def refresh_eod_cache() -> dict:
    """每日 17:30 收盘后运行：刷新 52w 高点、量波指标、权威 ERP、上交所 PCR/QVIX、全 A 60日新低与宽基 ETF 份额。"""
    cache = load_daily_cache()
    now = datetime.now(CN_TZ)
    attempt = now.isoformat()
    for field in EOD_FIELDS:
        cache.setdefault("field_meta", {}).setdefault(field, {})["last_attempt_at"] = attempt
    fetch_gangtise_52w_highs(cache)
    fetch_erp_components(cache)
    fetch_intraday_sse_pcr(cache, ttl_seconds=0)
    fetch_intraday_qvix(cache, ttl_seconds=0)
    fetch_intraday_im_basis(cache, ttl_seconds=0)

    # 从 1.optbbs.com k.csv 校准日线昨收 QVIX
    try:
        rk = requests.get("http://1.optbbs.com/d/csv/d/k.csv", timeout=8)
        rk.encoding = "gbk"
        for ln in reversed(rk.text.strip().splitlines()[1:]):
            ps = [x.strip() for x in ln.split(",")]
            observed = _source_date(ps[0])
            if not _daily_usable(observed, now.date()):
                continue
            closes = {}
            for code, idx in (("50", 4), ("300", 12)):
                if len(ps) > idx:
                    val = pd.to_numeric(ps[idx], errors="coerce")
                    if pd.notna(val) and 5 <= val <= 120:
                        closes[code] = float(val)
            if closes and _record(cache, "qvix_prev_close", round(max(closes.values()), 2), observed):
                cache["qvix_close_by_etf"] = closes
                break
    except Exception as e:
        log.debug("optbbs k.csv 日线昨收校准失败: %s", e)

    fetch_eod_new_low_pct(cache)
    fetch_eod_etf_share_note(cache)

    today = now.date()
    current = [field for field in EOD_FIELDS if _observed(cache, field) == today
               and cache["field_meta"][field].get("last_success_at", "") >= attempt]
    missing = [field for field in EOD_FIELDS if field not in current]
    cache["eod_result"] = {"attempted_at": attempt, "current": current, "missing": missing,
                           "status": "failed" if not current else "partial" if missing else "complete"}
    if not missing:
        cache["updated_date"] = today.isoformat()
        cache["last_complete_eod"] = today.isoformat()
    cache["daily_retry_ts"] = now.timestamp()
    save_daily_cache(cache)
    return cache


def fetch_intraday_all() -> dict:
    """盘中每 1 分钟调用：
    - 优先 Gangtise 0 积分实时快照，腾讯源兜底；
    - QVIX、SSE_PCR、IM 年化贴水均带 5 分钟本地缓存；
    - 根据沪深 300 实时点位对盘后官方 PE 做盘中动态微调，实时输出精确 ERP；
    - 若缺失核心量波指标或 ERP，按 10 分钟冷却自动重试补拉。
    """
    cache = load_daily_cache()
    now = datetime.now(CN_TZ)
    day = now.date()
    required = CORE_DAILY_FIELDS
    # One migration fetch for undated legacy fields; failed and partial attempts
    # retry after cooldown and never promote an old observation to today's date.
    missing = any(_daily_value(cache, field, day) is None for field in required)
    latest_close = day if now.hour >= 15 else previous_session(day)
    if latest_close:
        required_closes = (session_dates(latest_close - timedelta(days=110), latest_close) or [])[-60:]
        missing |= any(d.isoformat() not in cache.get("repair_close_series", {}).get(code, {})
                       for code in ("sh000300", "sh000852") for d in required_closes)
    if missing and (cache.get("bar_window_migration") != 1 or
                    now.timestamp() - float(cache.get("daily_retry_ts") or 0) >= DAILY_RETRY_COOLDOWN_SEC):
        for field in (*required, "hs300_pe", "cn10y_yield"):
            cache.setdefault("field_meta", {}).setdefault(field, {})["last_attempt_at"] = now.isoformat()
        fetch_gangtise_52w_highs(cache)
        fetch_erp_components(cache)
        cache["bar_window_migration"] = 1
        cache["daily_retry_ts"] = now.timestamp()
        save_daily_cache(cache)

    spots = fetch_gangtise_index_spots()

    def spot_rank(spot: dict) -> tuple:
        day_text = spot.get("market_date", "")
        if not day_text or day_text > day.isoformat():
            return (0, "")
        if day_text != day.isoformat():
            return (1, day_text)
        stamp = spot.get("observed_at")
        if not stamp:
            return (2, day_text)
        if _recent_quote(_source_time(stamp), datetime.now(CN_TZ)):
            return (3, stamp)
        return (1, day_text)

    missing_codes = [k for k in ("sh000300", "sh000852") if spot_rank(spots.get(k, {}))[0] < 3]
    if missing_codes:
        try:
            for code, spot in fetch_tencent_index_spots(missing_codes).items():
                if spot_rank(spot) > spot_rank(spots.get(code, {})):
                    spots[code] = spot
        except requests.RequestException as exc:
            log.warning("腾讯行情补拉失败，保留已取得的指数报价: %s", exc)
    latest_date = max((s["market_date"] for s in spots.values() if spot_rank(s)[0] > 0), default=None)
    spots = {k: v for k, v in spots.items() if spot_rank(v)[0] >= 2}

    qvix_info = fetch_intraday_qvix(cache, ttl_seconds=300)
    sse_pcr = fetch_intraday_sse_pcr(cache, ttl_seconds=300)

    def _build_dd(code: str, fallback_name: str) -> dict | None:
        sp = spots.get(code)
        if not sp:
            return None
        cached_high = _daily_value(cache, f"high_52w.{code}", day)
        session_high = sp.get("high_today")
        high_52w = max(float(cached_high), session_high) if cached_high and session_high else None
        dd = sp["last"] / high_52w - 1 if high_52w else None
        return {
            "symbol": code,
            "name": sp.get("name", fallback_name),
            "last": round(sp["last"], 2),
            "high_52w": round(high_52w, 2) if high_52w is not None else None,
            "drawdown_pct": round(dd, 4) if dd is not None else None,
            "market_date": sp["market_date"],
            "observed_at": sp.get("observed_at"),
            "source": sp.get("source", "unknown"),
        }

    hs300 = _build_dd("sh000300", "沪深300")
    zz1000 = _build_dd("sh000852", "中证1000")
    market_date = latest_date or day.isoformat()

    im_basis = fetch_intraday_im_basis(
        cache,
        zz1000_spot=(zz1000["last"] if zz1000 else None),
        ttl_seconds=300,
    )

    # 盘中实时微调 ERP：用当日沪深 300 实时点位对上一交易日官方 PE 做等比缩放
    erp_live = _daily_value(cache, "erp", day)
    erp_uses_hs300_spot = False
    if (
        hs300
        and _daily_value(cache, "hs300_pe", day)
        and cache.get("hs300_pe_close")
        and _daily_value(cache, "cn10y_yield", day) is not None
        and float(cache["hs300_pe_close"]) > 0
    ):
        live_pe = float(cache["hs300_pe"]) * (float(hs300["last"]) / float(cache["hs300_pe_close"]))
        if live_pe > 0:
            erp_uses_hs300_spot = True
            erp_live = round(100.0 / live_pe - float(cache["cn10y_yield"]), 2)

    new_low_pct = _daily_value(cache, "new_low_pct", day)
    new_low_meta = cache.get("field_meta", {}).get("new_low_pct", {}) if new_low_pct is not None else {}
    return {
        "asof": datetime.now(CN_TZ).isoformat(),
        "market_date": market_date,
        "repair_close_series": cache.get("repair_close_series", {}),
        "round_close_cache": cache,
        "qvix": qvix_info["qvix"],
        "qvix_50": qvix_info["qvix_50"],
        "qvix_300": qvix_info["qvix_300"],
        "qvix_change_pct": qvix_info["qvix_change_pct"],
        "qvix_source": qvix_info["qvix_source"],
        "qvix_observed_at": qvix_info.get("qvix_observed_at", {}),
        "daily_observed_dates": {k: m.get("observed_date") for k, m in cache.get("field_meta", {}).items()},
        "im_basis": im_basis,
        "hs300": hs300,
        "zz1000": zz1000,
        "sse_pcr": sse_pcr,
        "erp": erp_live,
        "erp_uses_hs300_spot": erp_uses_hs300_spot,
        "cn10y_yield": _daily_value(cache, "cn10y_yield", day),
        "new_low_pct": new_low_pct,
        "new_low_sample_count": new_low_meta.get("sample_count"),
        "new_low_window_start": new_low_meta.get("window_start"),
        "new_low_window_end": new_low_meta.get("window_end"),
        "vol_drought_pctile": _daily_value(cache, "vol_drought_pctile", day),
        "rv20": _daily_value(cache, "rv20", day),
        "etf_share_note": _daily_value(cache, "etf_share_note", day),
    }
