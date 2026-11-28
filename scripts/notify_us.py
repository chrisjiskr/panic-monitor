"""Persist US market events and track each notification channel independently."""
from __future__ import annotations

import argparse
import fcntl
import sys
import time
from contextlib import closing
from datetime import date, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cn_panic.delivery_channels import configured_channels, submit_channel
from cn_panic.delivery_store import INTERRUPTED, connect, now_text
from cn_panic.notify_rounds import deliver_pending, resolve, resolve_mobile_config

LEVELS = ("CALM", "WARNING", "BUY", "DOUBLEDOWN")
LABEL = {"WARNING": "恐慌警戒", "BUY": "高恐慌观察", "DOUBLEDOWN": "极端恐慌"}
PREFIX = {"premarket": "[盘前扩展] ", "afterhours": "[盘后扩展] ", "overnight": "[夜盘监测] "}
DB = "us_deliveries.sqlite3"
LOCK = ".us_notification_dispatch.lock"


def legacy_value(directory, name, default=""):
    try:
        return (directory / name).read_text().strip()
    except FileNotFoundError:
        return default


def record_scan(db, directory, scan, hhmm, force, channels):
    day = date.fromisoformat(scan["MARKET_DATE"]).isoformat()
    level = scan["LEVEL"]
    if level not in LEVELS:
        raise ValueError("恐慌等级无效")
    state = dict(db.execute("SELECT name,value FROM scan_state"))
    observation_hhmm = int(scan.get("OBSERVED_HHMM") or hhmm)
    if scan.get("OBSERVED_AT"):
        observed = datetime.fromisoformat(scan["OBSERVED_AT"]).timestamp()
    else:
        clock = f"{observation_hhmm:04d}"
        observed = datetime.fromisoformat(f"{day}T{clock[:2]}:{clock[2:]}").replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    latest = observed >= float(state.get("last_observed", 0))
    last_level = state.get("level", legacy_value(directory, ".last_level", "CALM"))
    source = scan.get("SOURCE_SIG") or "ALL_PRIMARY"
    last_source = state.get("source", legacy_value(directory, ".last_source_sig", "ALL_PRIMARY"))
    seq = int(state.get("sequence", 0))
    score = scan["SCORE"]
    regime = scan.get("REGIME", "")
    hint = scan.get("VIX_HINT") or "VIX未知"
    gap = scan.get("BUY_GAP", "")
    progress = scan.get("BUY_CONF") or "0"

    def enqueue(key, kind, title, body, urgent=False, legacy=False):
        cur = db.execute("INSERT OR IGNORE INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
                         (key, "us", kind, day, day, title, f"{day} 美股交易日 · {body}", int(urgent), now_text()))
        if cur.rowcount:
            status = "unknown" if legacy else "pending"
            detail = "旧版去重标记没有逐渠道回执" if legacy else ""
            db.executemany("INSERT INTO channels(message_id,name,status,detail,updated_at) VALUES (?,?,?,?,?)",
                           [(key, name, status, detail, now_text()) for name in channels])

    event = None
    previous_rank = LEVELS.index(last_level) if last_level in LEVELS else 0
    if latest and LEVELS.index(level) > previous_rank:
        seq += 1
        title = PREFIX.get(scan.get("SESSION_MODE"), "") + LABEL[level]
        event = (f"level/{seq}", "level", f"{title} · {regime}",
                 f"恐慌分 {score}/100 | 确认度 {progress}%（{hint}，{gap}）", level == "DOUBLEDOWN")
    passed = scan.get("ALL_PASS") == "true"
    confirmed = (passed and scan.get("IS_EXTENDED") == "false"
                 and (observation_hhmm >= int(scan.get("CLOSE_LOCK_HHMM") or 1530) or force))
    already_confirmed = (legacy_value(directory, ".last_all_pass_date") == day
                         or db.execute("SELECT 1 FROM inbox WHERE id=?", (f"confirmed/{day}",)).fetchone())
    if confirmed or (not passed and not already_confirmed and float(progress) >= 80):
        kind = "confirmed" if confirmed else "progress80"
        key = f"{kind}/{day}"
        marker = ".last_all_pass_date" if confirmed else ".last_conf80_date"
        if not db.execute("SELECT 1 FROM inbox WHERE id=?", (key,)).fetchone():
            tail = "4 项过滤全部达标（尾盘锁定）" if confirmed else gap
            confirmation = (key, kind, f"{'100' if confirmed else progress}% 恐慌确认 · {regime}",
                            f"恐慌分 {score}/100（{hint}），{tail}", confirmed or level == "DOUBLEDOWN")
            if legacy_value(directory, marker) == day:
                enqueue(*confirmation, legacy=True)
            else:
                event = confirmation
            if confirmed:
                db.execute("UPDATE channels SET status='superseded',detail=?,updated_at=? "
                           "WHERE message_id=? AND status IN ('pending','retry')",
                           ("同日尾盘全确认已登记", now_text(), f"progress80/{day}"))
    if event:
        enqueue(*event)
    if scan.get("OVERHEAT") == "true" and scan.get("IS_EXTENDED") == "false":
        oh_key = f"overheat/{day}"
        prev_oh = db.execute("SELECT date FROM inbox WHERE kind='overheat' ORDER BY date DESC LIMIT 1").fetchone()
        cooled = True
        if prev_oh and prev_oh["date"]:
            try:
                if 0 <= (date.fromisoformat(day) - date.fromisoformat(prev_oh["date"])).days < 5:
                    cooled = False
            except ValueError:
                pass
        if cooled:
            oh_summary = scan.get("OVERHEAT_SUMMARY") or f"低波贪婪过热观察（{hint}）"
            enqueue(oh_key, "overheat", f"[美股过热观察] 低波贪婪共振", oh_summary, False)
    if latest and source != last_source:
        seq += 1
        count = int(scan.get("FALLBACK_COUNT") or 0)
        title = "数据源恢复主源" if source == "ALL_PRIMARY" else f"备用数据源接管（{count}项）"
        detail = scan.get("FALLBACK_SUMMARY") or "7/7 主源在线"
        enqueue(f"source/{seq}", "source", title, f"{detail}（当前总分 {score}/100）。")
    if latest:
        state.update(level=level, source=source, last_observed=str(observed))
    state["sequence"] = str(seq)
    db.executemany("INSERT OR REPLACE INTO scan_state VALUES (?,?)", state.items())
    return state.get("level")


def dispatch(directory, scan, hhmm, force=False):
    if not scan and not (directory / DB).exists():
        return {}
    targets = configured_channels()
    with (directory / LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect(directory, DB)) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS scan_state(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("UPDATE channels SET status='unknown',detail=?,updated_at=? WHERE status='sending'",
                           (INTERRUPTED, now_text()))
                if not scan:
                    pending = db.execute("SELECT 1 FROM channels WHERE status IN ('pending','retry') LIMIT 1").fetchone()
                    previous = db.execute("SELECT value FROM scan_state WHERE name='idle_retry_at'").fetchone()
                    if not pending or (previous and time.time() - float(previous[0]) < 300):
                        return {}
                    db.execute("INSERT OR REPLACE INTO scan_state VALUES ('idle_retry_at',?)", (str(time.time()),))
                level = (record_scan(db, directory, scan, hhmm, force, targets)
                         if scan and scan.get("VALID") == "true" else None)
            # run_daily and the web scorer read this hysteresis marker.
            if level:
                tmp = directory / ".last_level.notify-tmp"
                tmp.write_text(level + "\n")
                tmp.replace(directory / ".last_level")
            resolve_mobile_config(db, targets)
            deliver_pending(db, targets, submit=partial(submit_channel, market="us"))
            return dict(db.execute("SELECT status,COUNT(*) FROM channels GROUP BY status"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scan", type=Path, nargs="?")
    parser.add_argument("hhmm", type=int, nargs="?", default=0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--retry-pending", action="store_true")
    parser.add_argument("--resolve", nargs=3, metavar=("EVENT", "CHANNEL", "received|missing"))
    args = parser.parse_args()
    if args.resolve:
        if args.resolve[-1] not in ("received", "missing"):
            parser.error("核实结果应为 received 或 missing")
        sys.exit(0 if resolve(ROOT / "data", *args.resolve, database=DB, lockfile=LOCK) else 1)
    if args.scan is None and not args.retry_pending:
        parser.error("请提供行情采样或 --retry-pending")
    fields = (dict(line[7:].split("=", 1) for line in args.scan.read_text().splitlines()
                   if line.startswith("RESULT_") and "=" in line) if args.scan else {})
    outcomes = dispatch(ROOT / "data", fields, args.hhmm, args.force)
    if outcomes:
        print(f"通知渠道回执 {outcomes}")
