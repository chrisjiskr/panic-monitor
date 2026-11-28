#!/bin/bash
# Panic LEAPS - launchd 包装脚本（纯恐慌监控与提醒版，绝不给出仓位建议）
# 盘中每 5 分钟扫描一次并记录到 data/intraday_scores.csv，
# 在恐慌等级升级 / 80% 恐慌确认 / 100% 尾盘恐慌确认时发送桌面 + Bark 提醒。

set -uo pipefail
export LANG="en_US.UTF-8"
export LC_ALL="en_US.UTF-8"

PROJ="$(cd "$(dirname "$0")/.." && pwd)" || exit 1
PYTHON="$PROJ/.venv/bin/python"
LOG_DIR="$PROJ/data"
LOG_FILE="$LOG_DIR/launchd.log"
ERR_FILE="$LOG_DIR/launchd.err"
MAX_LOG_BYTES=2097152  # 2 MB

mkdir -p "$LOG_DIR"

ts() { date '+%Y-%m-%d %H:%M:%S'; }

# 日志自动轮转（超过 2 MB 时保留一份 .1 备份并重置当前日志）
rotate_log() {
    local f="$1"
    if [ -f "$f" ]; then
        local sz
        sz=$(stat -f%z "$f" 2>/dev/null || echo 0)
        if [ "$sz" -ge "$MAX_LOG_BYTES" ]; then
            mv -f "$f" "${f}.1"
            echo "[$(ts)] rotated $(basename "$f") (prev=${sz}B)" > "$f"
        fi
    fi
}

rotate_log "$LOG_FILE"
rotate_log "$ERR_FILE"

ET_HHMM=$(TZ="America/New_York" date +%H%M) # 0000..2359
ET_HHMM_NUM=$((10#$ET_HHMM))
LAST_EXT_TS_FILE="$LOG_DIR/.last_ext_scan_ts"

retry_pending() {
    if [ -f "$LOG_DIR/us_deliveries.sqlite3" ]; then
        "$PYTHON" "$PROJ/scripts/notify_us.py" --retry-pending >> "$LOG_FILE" 2>> "$ERR_FILE"
    fi
}

# 24x5 全天候扩展监测：覆盖美东周日 18:00 至周五 20:00（夜盘/盘前/正盘/盘后）
# 仅在美股周末完全休市（周六全天、周日 18:00 前、周五 20:00 后）静默待机；
# 正盘（NYSE 常规交易时段）每 1 分钟高频全量记录，扩展时段（夜盘/盘前/盘后）自动节流为每 15 分钟扫描以防限流。
if [ "${FORCE_RUN:-0}" != "1" ]; then
    SESSION=$("$PYTHON" "$PROJ/src/us_sessions.py") || exit 1
    if [ "$SESSION" = "weekend" ]; then
        retry_pending
        exit 0
    fi
    if [ "$SESSION" != "open" ]; then
        NOW_EPOCH=$(date +%s)
        PREV_EXT_EPOCH=0
        [ -f "$LAST_EXT_TS_FILE" ] && PREV_EXT_EPOCH=$(cat "$LAST_EXT_TS_FILE" 2>/dev/null || echo 0)
        if [ $((NOW_EPOCH - PREV_EXT_EPOCH)) -lt 900 ]; then
            retry_pending
            exit 0
        fi
        echo "$NOW_EPOCH" > "$LAST_EXT_TS_FILE"
    fi
fi

# 跑扫描，捕获输出到临时文件（用 caffeinate -i 阻止单次拉取期间系统空闲休眠）
TMP=$(mktemp)
/usr/bin/caffeinate -i "$PYTHON" "$PROJ/scripts/run_daily.py" > "$TMP" 2>>"$ERR_FILE" || {
    echo "[$(ts)] python exited non-zero" >> "$ERR_FILE"
    rm -f "$TMP"
    retry_pending
    exit 0
}

HOLIDAY_SKIP=$(grep "^RESULT_HOLIDAY_SKIP=" "$TMP" | tail -1 | cut -d= -f2 | tr -d '[:space:]')
if [ "${HOLIDAY_SKIP}" = "true" ]; then
    rm -f "$TMP"
    retry_pending
    exit 0
fi

echo "[$(ts)] -----" >> "$LOG_FILE"
cat "$TMP" >> "$LOG_FILE"

# 在提交任何渠道前先将事件及其各渠道登记在本地账本。
trap 'rm -f "$TMP"' EXIT
if [ "${FORCE_RUN:-0}" = "1" ]; then
    "$PYTHON" "$PROJ/scripts/notify_us.py" "$TMP" "$ET_HHMM_NUM" --force >> "$LOG_FILE" 2>> "$ERR_FILE"
else
    "$PYTHON" "$PROJ/scripts/notify_us.py" "$TMP" "$ET_HHMM_NUM" >> "$LOG_FILE" 2>> "$ERR_FILE"
fi
