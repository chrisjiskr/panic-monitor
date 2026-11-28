"""A 股 3 大真实筹码源 + 离岸人民币宏观压舱模块（全官方免费公开源 + 非阻塞缓存）。

覆盖 4 项纯客观监测指标：
  1. 两融余额占流通市值比 & 融资净买入（东财/交易所官方汇总 RPTA_RZRQ_LSHJ）
  2. 核心宽基 ETF 每日份额净申赎（上交所官方 ETFGM：510300 / 510050 / 512100）
  3. A 股涨停 / 跌停家数与连板高度（东财官方涨跌停板池 getTopicZTPool / getTopicDTPool）
  4. 离岸人民币汇率 USD/CNH 压力（新浪外汇实时 + Yahoo 20日趋势备选）
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
CACHE_FILE = ROOT / "data" / ".cn_chips_macro_cache.json"
CACHE_TTL_SEC = 1800  # 30 分钟缓存
FETCH_TIMEOUT = 8

EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://data.eastmoney.com/",
}
SSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://www.sse.com.cn/",
}
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://finance.sina.com.cn/",
}

CORE_WIDE_ETFS = (
    ("510300", "沪深300ETF"),
    ("510050", "上证50ETF"),
    ("512100", "中证1000ETF"),
)

_LOCK = threading.Lock()
_IN_FLIGHT = False


def _f(v: Any) -> float | None:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def fetch_cn_margin_stats() -> dict[str, Any] | None:
    """拉取全市场两融余额、融资占流通市值比与单日/5日融资净买入。"""
    url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPTA_RZRQ_LSHJ&columns=ALL&pageNumber=1&pageSize=3"
        "&sortColumns=DIM_DATE&sortTypes=-1"
    )
    try:
        r = requests.get(url, headers=EM_HEADERS, timeout=FETCH_TIMEOUT)
        if r.status_code != 200:
            return None
        rows = ((r.json().get("result") or {}).get("data")) or []
        if not rows:
            return None
        row = rows[0]
        dt = str(row.get("DIM_DATE") or "")[:10]
        rzye = _f(row.get("RZYE"))
        rz_pct = _f(row.get("RZYEZB"))
        net_1d = _f(row.get("RZJME"))
        net_5d = _f(row.get("RZJME5D"))
        if rzye is None:
            return None
        bal_trillion = round(rzye / 1e12, 2)
        net_1d_yi = round(net_1d / 1e8, 1) if net_1d is not None else None
        net_5d_yi = round(net_5d / 1e8, 1) if net_5d is not None else None
        pct_val = round(rz_pct, 2) if rz_pct is not None else None

        if (net_5d_yi is not None and net_5d_yi <= -300.0) or (net_1d_yi is not None and net_1d_yi <= -120.0):
            tag = "融资盘加速去杠杆"
        elif (pct_val is not None and pct_val >= 2.7) or (net_5d_yi is not None and net_5d_yi >= 400.0):
            tag = "杠杆情绪偏热"
        else:
            tag = "两融杠杆平稳"

        return {
            "date": dt,
            "margin_balance_trillion": bal_trillion,
            "margin_pct_float": pct_val,
            "net_buy_1d_yi": net_1d_yi,
            "net_buy_5d_yi": net_5d_yi,
            "status_tag": tag,
            "source": "eastmoney_rzrq",
        }
    except Exception as e:
        log.debug("A 股两融数据拉取失败: %s", e)
        return None


def _sse_etf_shares_for_date(stat_date: str = "") -> tuple[str | None, dict[str, float]]:
    """查询上交所官方指定日期的 ETF 总份额（单位：万份）。"""
    url = (
        "https://query.sse.com.cn/commonQuery.do"
        f"?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE={stat_date}&pageHelp.pageSize=1200"
    )
    r = requests.get(url, headers=SSE_HEADERS, timeout=FETCH_TIMEOUT)
    if r.status_code != 200:
        return None, {}
    data = r.json()
    rows = data.get("result") or (data.get("pageHelp") or {}).get("data") or []
    out: dict[str, float] = {}
    actual_date = None
    target_codes = {c for c, _ in CORE_WIDE_ETFS}
    for row in rows:
        code = str(row.get("SEC_CODE") or "").strip()
        if actual_date is None and row.get("STAT_DATE"):
            actual_date = str(row["STAT_DATE"])[:10]
        if code in target_codes:
            vol = _f(row.get("TOT_VOL"))
            if vol is not None and vol > 0:
                out[code] = vol
    return actual_date, out


def _fetch_etf_spots_sina() -> dict[str, float]:
    """用新浪实时行情获取 510300 / 510050 / 512100 最新价，用于把份额变化折算为亿元。"""
    codes = ",".join(f"sh{c}" for c, _ in CORE_WIDE_ETFS)
    out: dict[str, float] = {}
    try:
        txt = requests.get(f"https://hq.sinajs.cn/list={codes}", headers=SINA_HEADERS, timeout=5).text
        for c, _ in CORE_WIDE_ETFS:
            m = re.search(rf'hq_str_sh{c}="([^"]+)"', txt)
            if m:
                ps = m.group(1).split(",")
                if len(ps) > 3:
                    px = _f(ps[3]) or _f(ps[2])
                    if px and px > 0:
                        out[c] = px
    except Exception:
        pass
    return out


def fetch_cn_etf_net_flows() -> dict[str, Any] | None:
    """拉取上交所核心宽基 ETF（510300 / 510050 / 512100）最新一日份额净申赎金额（亿元）。"""
    try:
        latest_date, cur_shares = _sse_etf_shares_for_date("")
        if not latest_date or not cur_shares:
            return None
        d0 = datetime.strptime(latest_date, "%Y-%m-%d").date()
        prev_date, prev_shares = None, {}
        for delta in range(1, 10):
            cand = (d0 - timedelta(days=delta)).isoformat()
            pd_str, ps = _sse_etf_shares_for_date(cand)
            if ps:
                prev_date, prev_shares = pd_str or cand, ps
                break
        if not prev_shares:
            return None

        spots = _fetch_etf_spots_sina()
        items = []
        total_flow_yi = 0.0
        for code, name in CORE_WIDE_ETFS:
            if code in cur_shares and code in prev_shares:
                diff_wan = cur_shares[code] - prev_shares[code]  # 万份
                px = spots.get(code)
                # 万份 * 元 = 万元 -> / 10000 = 亿元
                flow_yi = round(diff_wan * px / 10000.0, 2) if px else None
                if flow_yi is not None:
                    total_flow_yi += flow_yi
                items.append({
                    "code": code,
                    "name": name,
                    "shares_yi": round(cur_shares[code] / 10000.0, 2),
                    "diff_wan_shares": round(diff_wan, 1),
                    "net_flow_yi": flow_yi,
                })
        if not items:
            return None
        total_flow_yi = round(total_flow_yi, 2)
        if total_flow_yi >= 30.0:
            tag = "宽基显著净申购（护盘托底）"
        elif total_flow_yi <= -30.0:
            tag = "宽基显著净赎回"
        else:
            tag = "宽基申赎平稳"
        return {
            "date": latest_date,
            "prev_date": prev_date,
            "total_net_flow_yi": total_flow_yi,
            "status_tag": tag,
            "items": items,
            "source": "sse_official",
        }
    except Exception as e:
        log.debug("上交所核心宽基 ETF 净申赎拉取失败: %s", e)
        return None


def fetch_cn_limit_breadth(ref_date: date | None = None) -> dict[str, Any] | None:
    """拉取 A 股当日（或最近交易日）涨停家数、跌停家数与最高连板高度。"""
    base_d = ref_date or datetime.now(CN_TZ).date()
    for delta in range(0, 7):
        d = base_d - timedelta(days=delta)
        ymd = d.strftime("%Y%m%d")
        try:
            zt_url = (
                "https://push2ex.eastmoney.com/getTopicZTPool"
                f"?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=500&sort=lbc:desc&date={ymd}"
            )
            dt_url = (
                "https://push2ex.eastmoney.com/getTopicDTPool"
                f"?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=50&sort=fund:asc&date={ymd}"
            )
            rz = requests.get(zt_url, headers=EM_HEADERS, timeout=FETCH_TIMEOUT)
            if rz.status_code != 200:
                continue
            zdata = rz.json().get("data")
            if not isinstance(zdata, dict) or zdata.get("tc") is None:
                continue
            zt_cnt = int(zdata.get("tc") or 0)
            pool = zdata.get("pool") or []
            max_lbc = max((int(x.get("lbc") or 1) for x in pool), default=0) if pool else 0
            top_name = str(pool[0].get("n") or "") if pool else ""

            dt_cnt = 0
            rd = requests.get(dt_url, headers=EM_HEADERS, timeout=FETCH_TIMEOUT)
            if rd.status_code == 200:
                ddata = rd.json().get("data")
                if isinstance(ddata, dict) and ddata.get("tc") is not None:
                    dt_cnt = int(ddata.get("tc") or 0)

            if zt_cnt == 0 and dt_cnt == 0:
                continue

            if dt_cnt >= 60 or (zt_cnt < 25 and dt_cnt >= 20):
                tag = "跌停潮 / 情绪冰点"
            elif zt_cnt >= 140 and dt_cnt <= 10:
                tag = "普涨涨停潮（短线偏热）"
            elif max_lbc >= 7:
                tag = f"高标连板活跃（{max_lbc}板）"
            else:
                tag = "涨跌停常态轮动"

            return {
                "date": d.isoformat(),
                "limit_up_count": zt_cnt,
                "limit_down_count": dt_cnt,
                "max_consecutive_boards": max_lbc,
                "leader_name": top_name,
                "status_tag": tag,
                "source": "eastmoney_limit_pool",
            }
        except Exception as e:
            log.debug("涨跌停池 %s 拉取失败: %s", ymd, e)
            continue
    return None


def fetch_usdcnh_macro() -> dict[str, Any] | None:
    """拉取离岸人民币 USD/CNH 实时点位与日涨跌，评估外资汇率压舱压力。"""
    last_px = None
    chg_1d_pct = None
    asof = None
    source = "sina_fx"
    try:
        txt = requests.get("https://hq.sinajs.cn/list=fx_susdcnh", headers=SINA_HEADERS, timeout=5).text
        m = re.search(r'hq_str_fx_susdcnh="([^"]+)"', txt)
        if m:
            ps = m.group(1).split(",")
            if len(ps) > 10:
                last_px = _f(ps[1]) or _f(ps[8])
                prev_px = _f(ps[3])
                if last_px and prev_px and prev_px > 0:
                    chg_1d_pct = round((last_px / prev_px - 1.0) * 100.0, 2)
                asof = ps[0]
    except Exception as e:
        log.debug("新浪离岸人民币拉取失败: %s", e)

    chg_20d_pct = None
    try:
        import yfinance as yf

        df = yf.Ticker("CNY=X").history(period="2mo", auto_adjust=False)
        if df is not None and not df.empty:
            s = df["Close"].dropna()
            if not s.empty:
                if last_px is None:
                    last_px = round(float(s.iloc[-1]), 4)
                    source = "yahoo_fx"
                if len(s) >= 21 and float(s.iloc[-21]) > 0:
                    chg_20d_pct = round((last_px / float(s.iloc[-21]) - 1.0) * 100.0, 2)
    except Exception:
        pass

    if last_px is None:
        return None

    last_px = round(float(last_px), 4)
    if last_px >= 7.28 or (chg_20d_pct is not None and chg_20d_pct >= 1.5):
        tag = "汇率贬值承压"
    elif last_px <= 6.95 or (chg_20d_pct is not None and chg_20d_pct <= -1.2):
        tag = "人民币偏强（外资友好）"
    else:
        tag = "汇率区间平稳"

    return {
        "last": last_px,
        "chg_1d_pct": chg_1d_pct,
        "chg_20d_pct": chg_20d_pct,
        "asof": asof,
        "status_tag": tag,
        "source": source,
    }


def _read_cache(cache_path: Path) -> tuple[float, dict[str, Any] | None]:
    if not cache_path.is_file():
        return 0.0, None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        ts = float(raw.get("ts") or 0.0)
        payload = raw.get("payload")
        if isinstance(payload, dict) and payload and math.isfinite(ts):
            return ts, payload
    except Exception:
        pass
    return 0.0, None


def _write_cache(cache_path: Path, ts: float, payload: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"ts": ts, "payload": payload}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cache_path)
    except Exception as e:
        log.debug("写入 A 股筹码宏观缓存失败: %s", e)


def compute_cn_chips_macro() -> dict[str, Any]:
    """同步采集全部 4 项 A 股真实筹码与汇率宏观指标。"""
    margin = fetch_cn_margin_stats()
    etf_flows = fetch_cn_etf_net_flows()
    limits = fetch_cn_limit_breadth()
    usdcnh = fetch_usdcnh_macro()
    available = sum(1 for x in (margin, etf_flows, limits, usdcnh) if x is not None)
    return {
        "updated_at": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "available_count": available,
        "margin": margin,
        "etf_flows": etf_flows,
        "limits": limits,
        "usdcnh": usdcnh,
    }


def get_cn_chips_macro(
    *,
    data_dir: Path | None = None,
    force_refresh: bool = False,
    allow_bg_refresh: bool = False,
) -> dict[str, Any] | None:
    """读取 A 股筹码与汇率宏观快照（30 分钟缓存；allow_bg_refresh=True 时毫秒返回并后台更新）。"""
    global _IN_FLIGHT
    cache_path = (Path(data_dir) / ".cn_chips_macro_cache.json") if data_dir is not None else CACHE_FILE
    now_ts = time.time()
    ts, cached = _read_cache(cache_path)
    is_fresh = cached is not None and 0 <= (now_ts - ts) < CACHE_TTL_SEC

    if not force_refresh and is_fresh and cached is not None:
        return {**cached, "cached": True}

    if not force_refresh:
        if allow_bg_refresh:
            with _LOCK:
                if not _IN_FLIGHT:
                    _IN_FLIGHT = True

                    def _bg() -> None:
                        global _IN_FLIGHT
                        try:
                            res = compute_cn_chips_macro()
                            if res.get("available_count", 0) > 0:
                                _write_cache(cache_path, time.time(), res)
                        finally:
                            with _LOCK:
                                _IN_FLIGHT = False

                    threading.Thread(target=_bg, name="cn-chips-macro-refresh", daemon=True).start()
        return {**cached, "cached": True, "stale": True} if cached is not None else None

    res = compute_cn_chips_macro()
    if res.get("available_count", 0) > 0:
        _write_cache(cache_path, time.time(), res)
        return {**res, "cached": False}
    return {**cached, "cached": True, "stale": True} if cached is not None else None
