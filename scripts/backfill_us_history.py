"""Idempotent backfill for US historical archive (data/backtest_history.csv).

1) Fills missing historical HY OAS (hy_spread) from official FRED BAMLH0A0HYM2 (2015-present)
   without overwriting any existing non-null observation.
2) Inserts any missing NYSE trading sessions (e.g. 10 missing 2026 days) using official
   Yahoo closes (SPY, ^VIX, ^VVIX) + FRED BAMLH0A0HYM2, preserving all existing rows.
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

import pandas as pd
import requests
import yaml
import yfinance as yf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import web_server as us_web  # noqa: E402

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2&cosd=2015-01-01"
FRED_API_OBS = "https://api.stlouisfed.org/fred/series/observations"


def load_fred_api_key() -> str | None:
    env_k = (os.environ.get("FRED_API_KEY") or "").strip()
    if env_k:
        return env_k
    cfg_p = ROOT / "fred.local.yaml"
    if cfg_p.is_file():
        try:
            data = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
            key = str(data.get("api_key") or "").strip()
            if key:
                return key
        except (OSError, yaml.YAMLError):
            return None
    return None


def fetch_fred_hy_series() -> dict[str, float]:
    api_key = load_fred_api_key()
    if api_key:
        resp = requests.get(
            FRED_API_OBS,
            params={
                "series_id": "BAMLH0A0HYM2",
                "api_key": api_key,
                "file_type": "json",
                "observation_start": "2015-01-01",
            },
            timeout=20,
        )
        resp.raise_for_status()
        out: dict[str, float] = {}
        for obs in resp.json().get("observations") or []:
            val = obs.get("value")
            if val in (None, "", "."):
                continue
            try:
                out[str(obs["date"])] = round(float(val), 4)
            except ValueError:
                continue
        if out:
            return out

    resp = requests.get(FRED_URL, timeout=15)
    resp.raise_for_status()
    df = pd.read_csv(io.StringIO(resp.text))
    df.columns = ["date", "hy"]
    df["hy"] = pd.to_numeric(df["hy"], errors="coerce")
    df = df.dropna(subset=["hy"])
    return {str(r["date"]): round(float(r["hy"]), 4) for _, r in df.iterrows()}


def fetch_yf_closes(tickers: list[str], start: str, end: str) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {t: {} for t in tickers}
    for t in tickers:
        df = yf.download(t, start=start, end=end, interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            continue
        col = df["Close"]
        if isinstance(col, pd.DataFrame):
            col = col.iloc[:, 0]
        col = pd.to_numeric(col, errors="coerce").dropna()
        out[t] = {idx.strftime("%Y-%m-%d"): round(float(v), 4) for idx, v in col.items()}
    return out


def backfill_us_history(data_dir: Path | None = None, *, hy_csv: Path | None = None) -> dict:
    directory = data_dir or (ROOT / "data")
    bt_path = directory / "backtest_history.csv"
    ref_path = directory / "analog_extra_history.csv"
    bdf = pd.read_csv(bt_path)
    bdf["Date"] = bdf["Date"].astype(str)
    bdf = bdf.sort_values("Date").drop_duplicates(subset=["Date"], keep="last").reset_index(drop=True)

    # 1) Official FRED HY OAS backfill (or local exported FRED CSV via --hy-csv)
    if hy_csv is not None and hy_csv.is_file():
        hdf = pd.read_csv(hy_csv)
        hdf.columns = ["date", "hy"]
        hdf["hy"] = pd.to_numeric(hdf["hy"], errors="coerce")
        hy_raw = {str(r["date"]): round(float(r["hy"]), 4) for _, r in hdf.dropna(subset=["hy"]).iterrows()}
    else:
        hy_raw = fetch_fred_hy_series()
    hy_s = pd.Series(hy_raw, dtype=float)
    hy_s.index = pd.to_datetime(hy_s.index)
    full_cal = pd.date_range("2015-01-01", max(hy_s.index.max(), pd.Timestamp("2026-12-01")), freq="D")
    hy_ffill = hy_s.reindex(full_cal).ffill(limit=4)
    hy_map = {idx.strftime("%Y-%m-%d"): round(float(v), 2) for idx, v in hy_ffill.dropna().items()}

    filled_hy = 0
    for idx, row in bdf.iterrows():
        if pd.isna(row["hy_spread"]):
            val = hy_map.get(row["Date"])
            if val is not None:
                bdf.at[idx, "hy_spread"] = val
                filled_hy += 1

    # 2) Fill missing NYSE sessions between start and latest daily date
    h_before = us_web.get_history_payload()
    full_series = h_before["full_history"]
    ordinals = us_web._session_ordinals(full_series)
    present_dates = {r["date"] for r in full_series}
    missing_sessions = sorted(set(ordinals.keys()) - present_dates)

    added_rows = 0
    if missing_sessions:
        ref_map = {}
        if ref_path.exists():
            rdf = pd.read_csv(ref_path)
            ref_map = {str(r["date"]): r for r in rdf.to_dict(orient="records")}
        yf_start = (pd.Timestamp(missing_sessions[0]) - pd.Timedelta(days=5)).strftime("%Y-%m-%d")
        yf_end = (pd.Timestamp(missing_sessions[-1]) + pd.Timedelta(days=5)).strftime("%Y-%m-%d")
        yf_map = fetch_yf_closes(["SPY", "^VIX", "^VVIX"], yf_start, yf_end)

        new_records = []
        for dt in missing_sessions:
            ref_r = ref_map.get(dt, {})
            spy = ref_r.get("spy") if pd.notna(ref_r.get("spy")) else yf_map["SPY"].get(dt)
            vix = yf_map["^VIX"].get(dt)
            vvix = yf_map["^VVIX"].get(dt)
            dd = ref_r.get("spy_dd") if pd.notna(ref_r.get("spy_dd")) else None
            hy = hy_map.get(dt)
            if spy is None or vix is None:
                continue
            new_records.append({
                "Date": dt,
                "spy": round(float(spy), 4),
                "vix": round(float(vix), 4),
                "vvix": round(float(vvix), 4) if vvix is not None else None,
                "drawdown_pct": round(float(dd), 6) if dd is not None else None,
                "hy_spread": hy,
                "fear_greed": None,
                "total": None,
                "level": "",
            })
        if new_records:
            bdf = pd.concat([bdf, pd.DataFrame(new_records)], ignore_index=True)
            bdf = bdf.sort_values("Date").drop_duplicates(subset=["Date"], keep="last").reset_index(drop=True)
            added_rows = len(new_records)

    # Atomic replace
    with tempfile.NamedTemporaryFile(dir=bt_path.parent, prefix=".backtest_history.", delete=False) as tf:
        tmp = Path(tf.name)
    try:
        bdf.to_csv(tmp, index=False)
        os.replace(tmp, bt_path)
    finally:
        tmp.unlink(missing_ok=True)

    return {
        "filled_hy_rows": filled_hy,
        "missing_sessions_found": len(missing_sessions),
        "added_session_rows": added_rows,
        "total_rows": len(bdf),
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--hy-csv", type=Path, default=None, help="可选：本地导出的完整 FRED BAMLH0A0HYM2 CSV 路径")
    args = ap.parse_args()
    res = backfill_us_history(hy_csv=args.hy_csv)
    print("BACKFILL_RESULT:", res)
