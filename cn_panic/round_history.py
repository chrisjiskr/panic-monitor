"""按沪市交易日核验地量收盘分，独立补录缺日并保留观察窗口需要的正式收盘。"""
from __future__ import annotations

import fcntl
import json
import logging
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from cn_panic.confirmation import check_confirmation, finite_value, is_session, previous_session, session_dates
from cn_panic.score import compute_cn_despair_score, despair_effective_level

CN = ZoneInfo("Asia/Shanghai")
ASSETS = {"hs300": "000300", "zz1000": "000852"}
JOURNAL = "cn_close_backfill.json"
COOLDOWN = 600
LOG = logging.getLogger(__name__)


def _atomic(path, obj):
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as fp:
        temp = Path(fp.name)
        try:
            json.dump(obj, fp, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            fp.flush()
            os.fsync(fp.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _read(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _last_days(mapping, size):
    return {d:mapping[d] for d in sorted(mapping)[-size:]}


def _save_range(state, day, asset, raw):
    values = {k: v for k in ("open", "low") if not isinstance(raw.get(k), bool)
              and (v := finite_value(raw.get(k))) is not None and v > 0}
    if values:
        state.setdefault("review_ranges", {}).setdefault(day, {}).setdefault(asset, {}).update(values)


def _capture(state, cache, last):
    """Preserve date-tagged completed factors even if another factor is published later."""
    for name, code in ASSETS.items():
        for day, raw in (cache.get("repair_close_series", {}).get("sh" + code) or {}).items():
            value = finite_value(raw)
            if day <= last and value is not None and value > 0:
                state["closes"].setdefault(day, {})[name] = value
        for day, raw in (cache.get("review_ranges", {}).get("sh" + code) or {}).items():
            if day <= last and isinstance(raw, dict):
                _save_range(state, day, name, raw)
    for field in ("high_52w.sh000300", "high_52w.sh000852", "rv20", "vol_drought_pctile",
                  "hs300_pe", "cn10y_yield"):
        meta = (cache.get("field_meta") or {}).get(field) or {}
        day = meta.get("observed_date")
        if not day or day > last:
            continue
        if field.startswith("high_52w."):
            # The 52-week high may already be tagged with today's date before the close.
            try:
                published = datetime.fromisoformat(meta["last_success_at"]).astimezone(CN)
            except (TypeError, KeyError, ValueError):
                continue
            if published.date().isoformat() < day or (published.date().isoformat() == day and published.time() < time(15)):
                continue
            raw = (cache.get("high_52w") or {}).get(field.split(".")[1])
        else:
            raw = cache.get(field)
        v = finite_value(raw)
        if v is not None and (field != "hs300_pe" or v > 0):
            state["factors"].setdefault(day, {})[field] = v


def _dated_erp(state, key):
    values = state["factors"].get(key, {})
    # Cache components may arrive in separate samples, each carrying its own date.
    pe = values.get("hs300_pe") or state["bars"]["hs300"].get(key, {}).get("pe")
    yld = values.get("cn10y_yield")
    if yld is None:
        yld = state["yields"].get(key)
    if pe and yld is not None:
        return round(100 / pe - yld, 2)
    # v1 saved this field only after checking both component dates.
    return values.get("erp")


def _saved_metrics(state, day):
    text = day.isoformat()
    values = state["factors"].get(text, {})
    metrics = {k:values.get(k) for k in ("vol_drought_pctile", "rv20")}
    metrics["erp"] = _dated_erp(state, text)
    for asset, code in ASSETS.items():
        close = (state["closes"].get(text) or {}).get(asset)
        high = values.get("high_52w.sh"+code)
        if not close or not high or high < close:
            return None
        metrics[asset+"_dd"] = round(close/high-1, 4)
    return metrics if all(v is not None for v in metrics.values()) else None


def _response(url, params):
    result = requests.get(url, params=params, headers={"User-Agent":"Mozilla/5.0"}, timeout=(4, 8))
    result.raise_for_status()
    return result.json()


def _request_bars(code, first, last):
    # The CSI interface reliably serves one calendar year per request.
    for year in range(first.year, last.year+1):
        left, right = max(first, date(year,1,1)), min(last, date(year,12,31))
        payload = _response("https://www.csindex.com.cn/csindex-home/perf/index-perf", {
            "indexCode":code, "startDate":left.strftime("%Y%m%d"), "endDate":right.strftime("%Y%m%d")})
        if str(payload.get("code")) != "200":
            raise ValueError("中证接口未返回成功状态")
        for row in payload.get("data") or []:
            if str(row.get("indexCode")) != code:
                continue
            day = datetime.strptime(str(row["tradeDate"]), "%Y%m%d").date()
            if not left <= day <= right:
                continue
            hi, close = finite_value(row.get("high")), finite_value(row.get("close"))
            if hi is None or close is None or hi < close or close <= 0:
                continue
            record = {"high":hi, "close":close}
            opening, low = finite_value(row.get("open")), finite_value(row.get("low"))
            if opening is not None and 0 < opening <= hi:
                record["open"] = opening
            if low is not None and 0 < low <= min(close, record.get("open", close)):
                record["low"] = low
            for new, key in (("v","tradingVol"), ("pe","peg")):
                val = finite_value(row.get(key))
                if val is not None and val > 0:
                    record[new] = val
            yield day.isoformat(), record


def _request_yields(first, last):
    payload = _response("https://datacenter-web.eastmoney.com/api/data/v1/get", {
        "reportName":"RPTA_WEB_TREASURYYIELD", "columns":"SOLAR_DATE,EMM00166466",
        "filter":f"(SOLAR_DATE>='{first.isoformat()}')(SOLAR_DATE<='{last.isoformat()}')",
        "pageSize":400, "pageNumber":1, "sortColumns":"SOLAR_DATE", "sortTypes":1})
    for row in (payload.get("result") or {}).get("data") or []:
        day = date.fromisoformat(row["SOLAR_DATE"][:10])
        value = finite_value(row.get("EMM00166466"))
        if first <= day <= last and value is not None:
            yield day.isoformat(), value


def _refresh(state, work):
    # Include a complete volume lookback and all price highs from 52 calendar weeks.
    price_work = []
    for day in work:
        key = day.isoformat()
        factors = state["factors"].get(key, {})
        prices = state["closes"].get(key, {})
        have_price_factors = (
            all(name in factors for name in ("high_52w.sh000300","high_52w.sh000852","rv20","vol_drought_pctile"))
            and all(asset in prices for asset in ASSETS)
            and (factors.get("hs300_pe") or state["bars"]["hs300"].get(key, {}).get("pe"))
        )
        if not have_price_factors:
            price_work.append(day)
    sessions = session_dates(price_work[0] - timedelta(days=410), price_work[-1]) if price_work else []
    keys = {day.isoformat() for day in price_work}
    for asset, code in ASSETS.items():
        bars = state["bars"][asset]
        missing = []
        for day in (sessions or []):
            key = day.isoformat()
            bar = bars.get(key, {})
            if not bar or (asset == "hs300" and ("v" not in bar or (key in keys and "pe" not in bar))):
                missing.append(day)
        if missing:
            try:
                for key, bar in _request_bars(code, missing[0], missing[-1]):
                    bars.setdefault(key, {}).update(bar)
                    state["closes"].setdefault(key, {})[asset] = bar["close"]
                    _save_range(state, key, asset, bar)
            except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
                LOG.warning("地量收盘补录 %s 行情待重试：%s", code, exc)
    absent = [day for day in work if _dated_erp(state, day.isoformat()) is None
              and day.isoformat() not in state["yields"]
              and "cn10y_yield" not in state["factors"].get(day.isoformat(), {})]
    if absent:
        try:
            state["yields"].update(_request_yields(absent[0], absent[-1]))
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            LOG.warning("地量收盘补录 10Y 待重试：%s", exc)


def _from_bars(state, day):
    all_days = session_dates(day-timedelta(days=410), day) or []
    if len(all_days) < 252:
        return None
    text = day.isoformat()
    days = [d.isoformat() for d in all_days[-252:]]
    highs = [d.isoformat() for d in all_days if d > day-timedelta(weeks=52)]
    metrics = {}
    factors = state["factors"].setdefault(text, {})
    for asset in ASSETS:
        bars = state["bars"][asset]
        try:
            peak = max(bars[d]["high"] for d in highs)
            close = bars[text]["close"]
        except KeyError:
            return None
        metrics[asset+"_dd"] = round(close/peak-1, 4)
        factors["high_52w.sh" + ASSETS[asset]] = peak
    bars = state["bars"]["hs300"]
    try:
        volumes = pd.Series([bars[d]["v"] for d in days])
        closes = pd.Series([bars[d]["close"] for d in days[-21:]])
        if bars[text].get("pe"):
            factors.setdefault("hs300_pe", bars[text]["pe"])
    except KeyError:
        return None
    means = volumes.rolling(5).mean().dropna()
    metrics.update(rv20=round(closes.pct_change().dropna().std() * 252**0.5 * 100, 2),
                   vol_drought_pctile=round((means<=means.iloc[-1]).mean()*100, 1),
                   erp=_dated_erp(state, text))
    factors.update(rv20=metrics["rv20"], vol_drought_pctile=metrics["vol_drought_pctile"])
    return metrics if metrics["erp"] is not None else None


def _row(day, metrics, cfg, scores, last_level):
    scored = compute_cn_despair_score(metrics, cfg["despair_weights"])
    total = scored["total"]
    gate = check_confirmation("despair",metrics,scored,scores,cfg["despair_filters"],day)
    # If any non-duration condition already fails, a missing previous day cannot turn it into a confirmation.
    aux = all(v["ok"] for k,v in gate.items() if k not in ("duration","all_pass"))
    confirmed = None if aux and gate["duration"]["pending"] else gate["all_pass"]
    level = despair_effective_level(metrics, scored, last_level, cfg["thresholds"])
    return {"date":day,"final":True,"despair":{"valid":True,"level":level,"score":total,
            "confirmed":confirmed is True,"watch_confirmed":confirmed}}


def _restore_watch_prices(directory, state, last, now, allow_network):
    """修复从旧版迁入的已截断价格。价格补录不依赖地量估值是否齐备。"""
    rounds = _read(directory / "cn_rounds.json", {})
    missing = {asset: set() for asset in ASSETS}
    for window in rounds.get("watches", []):
        if window["status"] != "watching" and not window.get("data_pending"):
            continue
        trigger = date.fromisoformat(window["trigger_date"])
        if trigger >= last:
            continue
        days = (session_dates(trigger, last) or [])[:41]
        if len(days) < 2:
            continue
        past = (session_dates(trigger - timedelta(days=60), trigger) or [])[-20:]
        for day in past + days[1:]:
            key = day.isoformat()
            price = state["closes"].setdefault(key, {})
            for asset in ASSETS:
                if asset in price:
                    continue
                bar = state["bars"][asset].get(key)
                if bar:
                    price[asset] = bar["close"]
                else:
                    missing[asset].add(day)
    if not allow_network or now.timestamp() < state.get("price_retry", 0):
        return
    for asset, days in missing.items():
        if not days:
            continue
        state["price_retry"] = now.timestamp() + COOLDOWN
        try:
            for key, bar in _request_bars(ASSETS[asset], min(days), max(days)):
                state["bars"][asset].setdefault(key, {}).update(bar)
                state["closes"].setdefault(key, {})[asset] = bar["close"]
                _save_range(state, key, asset, bar)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            LOG.warning("观察窗 %s 收盘待回补：%s", asset, exc)


def _initial_state(folder, last):
    scores = _read(folder / "cn_despair_close_scores.json", {})
    before = previous_session(last)
    warm = previous_session(before) if before else None
    return dict(cursor=max(scores, default=None), first=(warm or last).isoformat(),
                fresh_start=last.isoformat() if not scores else None,
                scores=scores, rows={}, bars={k: {} for k in ASSETS}, closes={}, factors={}, yields={}, retry=0)


def _refresh_groups(state, days):
    """分段请求，不能让一个很久以前的缺值扩成跨多年、超分页上限的利率查询。"""
    group = []
    for day in sorted(days):
        if group and day - group[-1] > timedelta(days=14):
            _refresh(state, group)
            group = []
        group.append(day)
    if group:
        _refresh(state, group)


def catch_up(directory, cfg, cache, now, *, allow_network=True, last_session=None):
    """逐日返回已核验观测；缺失的分数和日期始终单独保留，严禁以缺失日计入静默。"""
    folder = Path(directory)
    now = now.astimezone(CN)
    last = now.date() if now.time() >= time(15) and is_session(now.date()) is True else previous_session(now.date())
    if last_session is not None and last is not None:
        limit = date.fromisoformat(last_session) if isinstance(last_session, str) else last_session
        last = min(last, limit)
    if not last:
        return [], {}
    end = last.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".cn_close_backfill.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        path = folder / JOURNAL
        state = _read(path, None)
        if state is None:
            state = _initial_state(folder, last)
        before = json.dumps(state)
        # v1 retained only a short suffix of raw inputs, dates and closing prices.
        # Keep its established cursor and any gate history already consumed by rounds.
        missing = state.setdefault("missing", {})
        inputs = state.setdefault("inputs", {})
        _capture(state, cache, end)
        cursor = state["cursor"]
        start = date.fromisoformat(cursor) + timedelta(days=1) if cursor else date.fromisoformat(state["first"])
        fresh = (session_dates(start, last) or [])[:40] if start <= last else []
        fresh_keys = [d.isoformat() for d in fresh]
        # Prioritize today's usable data, then rotate through older missing observations.
        # An old hole must neither consume the whole processing batch nor borrow today's ERP.
        pending = sorted((key for key in missing if key <= end), key=lambda key: (missing[key], key))[:40]
        dated_cache = {m.get("observed_date") for m in (cache.get("field_meta") or {}).values() if isinstance(m, dict)}
        candidates = set(pending) | set(fresh_keys) | {day for day in dated_cache if day in state["rows"] and day <= end}
        todo = sorted(date.fromisoformat(key) for key in candidates)
        available = {}
        need = []
        for day in todo:
            value = _saved_metrics(state, day) or _from_bars(state, day)
            if value:
                available[day.isoformat()] = value
            else:
                need.append(day)
        if need and allow_network and now.timestamp() >= state["retry"]:
            state["retry"] = now.timestamp() + COOLDOWN
            _refresh_groups(state, need)
            for day in need:
                key = day.isoformat()
                value = _saved_metrics(state, day) or _from_bars(state, day)
                if value:
                    available[key] = value
                elif key not in state["rows"]:
                    missing[key] = now.timestamp()
        for key in fresh_keys:
            if key not in available:
                missing.setdefault(key, 0)
        if fresh:
            state["cursor"] = fresh_keys[-1]
        changed = []
        for key, metrics in available.items():
            missing.pop(key, None)
            if inputs.get(key) != metrics:
                inputs[key] = metrics
                changed.append(key)
        if changed:
            # Besides this row, a late score can change the next two gates and any
            # previously carried risk level. Re-evaluate the full affected suffix.
            first_change = min(changed)
            for key in sorted(day for day in inputs if first_change <= day <= end):
                prev = previous_session(date.fromisoformat(key))
                prior = state["rows"].get(str(prev), {}).get("despair", {}).get("level")
                row = _row(key, inputs[key], cfg, state["scores"], prior)
                if state["fresh_start"] and key < state["fresh_start"]:
                    row["silent"] = True
                state["scores"][key] = row["despair"]["score"]
                state["rows"][key] = row
        _restore_watch_prices(folder, state, last, now, allow_network)
        # Persist all completed closes, including warmup data fetched for old watches.
        # The bounded indicator history must not evict prices for a newly recovered window.
        for asset in ASSETS:
            state["bars"][asset] = _last_days(state["bars"][asset], 310)
        if json.dumps(state) != before or not path.exists():
            _atomic(path, state)
            if changed:
                _atomic(folder / "cn_despair_close_scores.json", _last_days(state["scores"], 90))
        dates = sorted(key for key in state["rows"].keys() | missing.keys() if key <= end)
        rows = [state["rows"].get(key) or {
            "date": key, "final": True, "despair": {"valid": False, "level": "UNKNOWN", "watch_confirmed": None}
        } for key in dates]
        closes = {key: price for key, price in state["closes"].items() if key <= end}
        return rows, closes
