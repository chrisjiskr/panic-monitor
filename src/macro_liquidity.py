"""美联储净流动性总闸门（FRED 官方 API：WALCL − TGA − ON RRP + 2Y 美债利率动量）。

- 绝不输出买卖/仓位建议，纯客观宏观流动性监测；
- 非阻塞 6 小时磁盘缓存（data/.macro_liquidity_cache.json），断流不覆盖上次有效缓存；
- 密钥优先读环境变量 FRED_API_KEY，其次读根目录私密文件 fred.local.yaml（chmod 600，绝不打印或外泄）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = ROOT / "data" / ".macro_liquidity_cache.json"
CACHE_TTL_SEC = 6 * 3600
FRED_OBS_URL = "https://api.stlouisfed.org/fred/series/observations"
CN_TZ = ZoneInfo("Asia/Shanghai")

_LOCK = threading.Lock()
_IN_FLIGHT = False


def load_fred_api_key() -> str | None:
    env_k = (os.environ.get("FRED_API_KEY") or "").strip()
    if env_k:
        return env_k
    cfg_p = ROOT / "fred.local.yaml"
    if cfg_p.is_file():
        try:
            data = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
            key = str(data.get("api_key") or "").strip()
            return key or None
        except (OSError, yaml.YAMLError):
            return None
    return None


def fetch_fred_series(series_id: str, api_key: str, *, start: str = "2024-01-01") -> pd.Series | None:
    try:
        resp = requests.get(
            FRED_OBS_URL,
            params={
                "series_id": series_id,
                "api_key": api_key,
                "file_type": "json",
                "observation_start": start,
            },
            timeout=12,
        )
        resp.raise_for_status()
        dates, vals = [], []
        for obs in resp.json().get("observations") or []:
            raw = obs.get("value")
            if raw in (None, "", "."):
                continue
            try:
                v = float(raw)
            except ValueError:
                continue
            if math.isfinite(v):
                dates.append(str(obs["date"]))
                vals.append(v)
        if not vals:
            return None
        s = pd.Series(vals, index=pd.to_datetime(dates), dtype=float)
        return s[~s.index.duplicated(keep="last")].sort_index()
    except Exception as exc:
        log.debug("FRED series %s fetch failed: %s", series_id, type(exc).__name__)
        return None


def compute_fed_net_liquidity(
    walcl: pd.Series | None,
    tga: pd.Series | None,
    rrp: pd.Series | None,
    dgs2: pd.Series | None = None,
) -> dict[str, Any]:
    """计算美联储净流动性：WALCL(百万美元) − WTREGEN(百万美元) − RRPONTSYD(十亿美元×1000)。"""
    if walcl is None or tga is None or rrp is None or walcl.empty or tga.empty or rrp.empty:
        return {"insufficient_data": True, "regime_tag": "流动性数据待同步"}

    # 将 RRP 按日序列前向对齐到每周 WALCL/WTREGEN 公布日（周三）
    weekly = pd.DataFrame({"walcl": walcl, "tga": tga}).dropna()
    if len(weekly) < 5:
        return {"insufficient_data": True, "regime_tag": "流动性样本不足"}

    rrp_aligned = rrp.reindex(weekly.index, method="ffill")
    weekly["rrp_m"] = rrp_aligned * 1000.0
    weekly = weekly.dropna()
    if len(weekly) < 5:
        return {"insufficient_data": True, "regime_tag": "流动性对齐不足"}

    weekly["net_liq_b"] = (weekly["walcl"] - weekly["tga"] - weekly["rrp_m"]) / 1000.0  # 十亿美元 ($B)
    cur_b = float(weekly["net_liq_b"].iloc[-1])
    as_of = weekly.index[-1].strftime("%Y-%m-%d")
    chg_4w_b = round(cur_b - float(weekly["net_liq_b"].iloc[-5]), 1)
    chg_13w_b = round(cur_b - float(weekly["net_liq_b"].iloc[-14]), 1) if len(weekly) >= 14 else None

    dgs2_val = None
    dgs2_chg20_bps = None
    if dgs2 is not None and not dgs2.empty:
        dgs2_val = round(float(dgs2.iloc[-1]), 2)
        if len(dgs2) >= 21:
            dgs2_chg20_bps = round((float(dgs2.iloc[-1]) - float(dgs2.iloc[-21])) * 100.0, 0)

    stress = False
    if (chg_13w_b is not None and chg_13w_b <= -150.0) or (chg_4w_b <= -100.0 and (dgs2_chg20_bps or 0) >= 20):
        regime_tag = "流动性收缩压制"
        stress = True
    elif (chg_13w_b is not None and chg_13w_b >= 150.0) or (chg_4w_b >= 80.0 and (dgs2_chg20_bps or 0) <= -15):
        regime_tag = "流动性扩张托底"
    else:
        regime_tag = "流动性中性平稳"

    return {
        "insufficient_data": False,
        "as_of": as_of,
        "net_liquidity_t": round(cur_b / 1000.0, 3),
        "net_liquidity_b": round(cur_b, 1),
        "chg_4w_b": chg_4w_b,
        "chg_13w_b": chg_13w_b,
        "walcl_t": round(float(weekly["walcl"].iloc[-1]) / 1e6, 3),
        "tga_b": round(float(weekly["tga"].iloc[-1]) / 1000.0, 1),
        "rrp_b": round(float(weekly["rrp_m"].iloc[-1]) / 1000.0, 1),
        "dgs2_pct": dgs2_val,
        "dgs2_chg20_bps": dgs2_chg20_bps,
        "stress": stress,
        "regime_tag": regime_tag,
    }


def refresh_macro_liquidity_cache(cache_path: Path = CACHE_FILE) -> dict[str, Any]:
    api_key = load_fred_api_key()
    if not api_key:
        return {"insufficient_data": True, "regime_tag": "未配置 FRED API Key"}
    walcl = fetch_fred_series("WALCL", api_key)
    tga = fetch_fred_series("WTREGEN", api_key)
    rrp = fetch_fred_series("RRPONTSYD", api_key)
    dgs2 = fetch_fred_series("DGS2", api_key)
    data = compute_fed_net_liquidity(walcl, tga, rrp, dgs2)
    if data.get("insufficient_data"):
        existing = _load_cache(cache_path)
        if existing and not existing.get("insufficient_data"):
            return {**existing, "stale": True}
        return data
    payload = {**data, "ts": time.time(), "updated_at": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"), "stale": False}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache_path.parent, prefix=".macro_liq.", delete=False) as tf:
            tmp = Path(tf.name)
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass
    return payload


def _load_cache(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        d = json.loads(cache_path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def get_macro_liquidity(*, cache_path: Path = CACHE_FILE, allow_bg_refresh: bool = True) -> dict[str, Any]:
    global _IN_FLIGHT
    cached = _load_cache(cache_path)
    age = (time.time() - float(cached.get("ts", 0))) if cached else math.inf
    if cached and 0 <= age < CACHE_TTL_SEC and not cached.get("insufficient_data"):
        return cached
    if allow_bg_refresh and load_fred_api_key():
        with _LOCK:
            if not _IN_FLIGHT:
                _IN_FLIGHT = True
                def _w():
                    global _IN_FLIGHT
                    try:
                        refresh_macro_liquidity_cache(cache_path)
                    finally:
                        with _LOCK:
                            _IN_FLIGHT = False
                threading.Thread(target=_w, name="fred-liquidity-refresh", daemon=True).start()
    return {**(cached or {"insufficient_data": True, "regime_tag": "流动性数据待同步"}), "stale": True}
