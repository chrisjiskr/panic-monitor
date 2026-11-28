#!/bin/bash
# CN Panic Monitor - A 股盘后 17:30 权威缓存校准脚本
# 刷新 52w 高点、量波指标、沪深 300 官方 ERP、上交所期权 PCR/QVIX、全 A 60日新低与宽基 ETF 份额

set -uo pipefail

PROJ="$(cd "$(dirname "$0")/.." && pwd)" || exit 1
PYTHON="$PROJ/.venv/bin/python"
CN_DIR="$PROJ/cn_panic"
LOG_DIR="$CN_DIR/data"
LOG_FILE="$LOG_DIR/cn_eod.log"
MAX_LOG_BYTES=2097152

mkdir -p "$LOG_DIR"
ts() { date '+%Y-%m-%d %H:%M:%S'; }

if [ -f "$LOG_FILE" ]; then
    sz=$(stat -f%z "$LOG_FILE" 2>/dev/null || echo 0)
    if [ "$sz" -ge "$MAX_LOG_BYTES" ]; then
        mv -f "$LOG_FILE" "${LOG_FILE}.1"
    fi
fi

CN_DOW=$(TZ="Asia/Shanghai" date +%u)
if [ "${FORCE_RUN:-0}" != "1" ] && [ "$CN_DOW" -ge 6 ]; then
    exit 0
fi

exec 9>>"$LOG_DIR/.cn_monitor.lock" || exit 1
/usr/bin/lockf -t 60 9 || exit $?
echo "[$(ts)] starting CN EOD cache refresh ..." >> "$LOG_FILE"
"$PYTHON" "$CN_DIR/run_eod.py" >> "$LOG_FILE" 2>&1
status=$?
if [ "$status" -ne 0 ]; then
    echo "[$(ts)] CN EOD refresh incomplete (exit $status)." >> "$LOG_FILE"
fi
"$PYTHON" "$CN_DIR/notify_rounds.py" >> "$LOG_FILE" 2>&1
delivery=$?
# 每日盘后静默数据源健康自检（正常零通知，异常每日限 1 条）与信号事后复盘账本更新
"$PYTHON" "$PROJ/src/health_ledger.py" --notify-if-degraded --update-ledger >> "$LOG_FILE" 2>&1 || true
[ "$status" -eq 0 ] || exit "$status"
exit "$delivery"
