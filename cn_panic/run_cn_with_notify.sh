#!/bin/bash
# CN Panic Monitor - A 股双引擎每 1 分钟监控包装脚本
# 引擎 A：[急跌踩踏]（七维：中证1000急杀 + 期权隐波 + IM期指贴水 + PCR + ERP + 60日新低）
# 引擎 B：[地量绝望]（四维：缩量地量 + 深度回撤 + ERP + 低波动磨底）


set -uo pipefail
export LANG="en_US.UTF-8"
export LC_ALL="en_US.UTF-8"

PROJ="$(cd "$(dirname "$0")/.." && pwd)" || exit 1
PYTHON="$PROJ/.venv/bin/python"
CN_DIR="$PROJ/cn_panic"
LOG_DIR="$CN_DIR/data"
LOG_FILE="$LOG_DIR/cn_launchd.log"
ERR_FILE="$LOG_DIR/cn_launchd.err"
MAX_LOG_BYTES=2097152

mkdir -p "$LOG_DIR"
ts() { date '+%Y-%m-%d %H:%M:%S'; }

rotate_log() {
    local f="$1"
    if [ -f "$f" ]; then
        local sz
        sz=$(stat -f%z "$f" 2>/dev/null || echo 0)
        if [ "$sz" -ge "$MAX_LOG_BYTES" ]; then
            mv -f "$f" "${f}.1"
            echo "[$(ts)] rotated $(basename "$f")" > "$f"
        fi
    fi
}
rotate_log "$LOG_FILE"
rotate_log "$ERR_FILE"

CN_DOW=$(TZ="Asia/Shanghai" date +%u)
CN_HHMM=$(TZ="Asia/Shanghai" date +%H%M)
CN_HHMM_NUM=$((10#$CN_HHMM))

# 仅 A 股交易时段运行：工作日 09:30-11:30 或 13:00-15:05（手动强制：FORCE_RUN=1）
if [ "${FORCE_RUN:-0}" != "1" ]; then
    if [ "$CN_DOW" -ge 6 ]; then
        exit 0
    fi
    IN_AM=0; [ "$CN_HHMM_NUM" -ge 930 ] && [ "$CN_HHMM_NUM" -le 1130 ] && IN_AM=1
    IN_PM=0; [ "$CN_HHMM_NUM" -ge 1300 ] && [ "$CN_HHMM_NUM" -le 1505 ] && IN_PM=1
    if [ "$IN_AM" -eq 0 ] && [ "$IN_PM" -eq 0 ]; then
        exit 0
    fi
fi

exec 9>>"$LOG_DIR/.cn_monitor.lock" || exit 1
/usr/bin/lockf -s -t 0 9 || { status=$?; [ "$status" -eq 75 ] && exit 0; exit "$status"; }
TMP=$(mktemp) || exit 1
trap 'rm -f "$TMP"' EXIT
"$PYTHON" "$CN_DIR/run_intraday.py" > "$TMP" 2>>"$ERR_FILE"
status=$?
echo "[$(ts)] -----" >> "$LOG_FILE"
cat "$TMP" >> "$LOG_FILE"
if [ "$status" -eq 0 ]; then
    if grep -qx 'RESULT_HOLIDAY_SKIP=true' "$TMP"; then exit 0; fi
    # 这两个文件只给下一次盘中打分提供滞回，实际通知由轮次事件控制。
    TODAY=$(TZ=Asia/Shanghai date +%F)
    if grep -qx "RESULT_MARKET_DATE=$TODAY" "$TMP"; then
        save_level() {
            local valid="$1" key="$2" name="$3" level
            grep -qx "RESULT_${valid}=true" "$TMP" || return 0
            level=$(sed -n "s/^RESULT_${key}=//p" "$TMP" | tail -1)
            case "$level" in CALM|WARNING|PANIC|EXTREME)
                printf '%s\n' "$level" > "$LOG_DIR/.$name.tmp" &&
                    mv -f "$LOG_DIR/.$name.tmp" "$LOG_DIR/.$name";;
            esac
        }
        save_level STAMPEDE_VALID LEVEL last_level_stampede || exit 1
        save_level DESPAIR_VALID DESPAIR_LEVEL last_level_despair || exit 1
    fi
else
    echo "[$(ts)] cn run_intraday failed (exit $status)" >> "$ERR_FILE"
fi

# 盘中和盘后共用发件箱；行情正常时单次进程内同步检查盘中逼空脉冲（同日限 1 次）与右侧过热观察。
if [ "$status" -eq 0 ]; then
    "$PYTHON" "$CN_DIR/notify_rounds.py" --with-signals >> "$LOG_FILE" 2>>"$ERR_FILE"
else
    "$PYTHON" "$CN_DIR/notify_rounds.py" >> "$LOG_FILE" 2>>"$ERR_FILE"
fi
delivery=$?
[ "$status" -eq 0 ] || exit "$status"
exit "$delivery"
