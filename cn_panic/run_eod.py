"""A 股盘后权威校准脚本（建议每个交易日 17:30 运行一次）。
刷新中证 52 周高点、上交所官方 PCR（option_daily_stats_sse）、官方 IV（option_risk_indicator_sse）
与 50ETF QVIX 昨收，写入日缓存供次日盘中 5 分钟轻量扫描复用。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

PROJ_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ_ROOT))

from datetime import datetime

from cn_panic.confirmation import is_session
from cn_panic.round_feed import record_eod
from cn_panic.run_intraday import load_config
from cn_panic.data import CN_TZ, refresh_eod_cache  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    day = datetime.now(CN_TZ).date()
    trading = is_session(day)
    if trading is False:
        print(f"{day} 沪市休市，跳过盘后刷新。")
        print("RESULT_EOD_STATUS=closed")
        return 0
    if trading is None:
        print(f"{day} 超出已验证的沪市交易日历范围，盘后刷新待核验。")
        print("RESULT_EOD_STATUS=calendar_unavailable")
        return 1
    print("刷新 A 股盘后行情与年度高点缓存 ...")
    cache = refresh_eod_cache()
    cfg = load_config()
    record_eod(PROJ_ROOT / cfg["output"]["data_dir"], cfg, cache, datetime.now(CN_TZ))
    result = cache["eod_result"]
    print(f"RESULT_EOD_STATUS={result['status']}")
    print(f"盘后刷新 {result['status']}，本交易日已核验 {len(result['current'])} 项")
    if result["missing"]:
        print("待补数据 " + "、".join(result["missing"]))
    return {"complete": 0, "partial": 2, "failed": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
