"""把按轮次生成的 A 股事件提交到现有桌面和手机通知渠道。"""
from __future__ import annotations

import argparse
import fcntl
import json
import re
import logging
import sys
from datetime import datetime
from pathlib import Path
from contextlib import closing
from zoneinfo import ZoneInfo

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from cn_panic.gangtise_hook import fetch_panic_attribution
from cn_panic.rounds import acknowledge, read_rounds
from cn_panic.delivery_store import DB, LOCK, INTERRUPTED, connect, now_text, revision_detail
from cn_panic.delivery_channels import configured_channels, submit_channel

log = logging.getLogger(__name__)
TITLES = {
    "stampede": {"WARNING": "恐慌警戒", "PANIC": "高恐慌观察", "EXTREME": "极端恐慌",
                 "progress80": "条件进度达到 80%", "confirmed": "尾盘四项条件已满足"},
    "despair": {"WARNING": "缩量观察", "PANIC": "深度缩量", "EXTREME": "极度缩量",
                "confirmed": "地量条件已满足"},
}
NAMES = {"stampede": "急跌提醒", "despair": "地量预警"}
PRIORITY = {"progress80": 0, "WARNING": 1, "PANIC": 2, "EXTREME": 3, "confirmed": 4, "repaired": 5}


def message(event):
    day = event["date"]
    start = event["round_start"]
    if event["engine"] == "repair" and event["kind"] == "revised":
        detail = revision_detail(event.get("trigger_date", start), event["previous_repair_date"], event.get("repair_date"))
        return "[价格修复] 正式收盘订正", detail, False
    if event["engine"] == "repair":
        anchor = event.get("trigger_date") or start
        if event.get("reinstated"):
            return ("[价格修复] 价格修复重新确认",
                    f"正式收盘数据重新确认 {day} 的价格修复，此前对该日的撤销已更新。地量确认日 {anchor}。", False)
        return ("[价格修复] 双指数收复 20 日线",
                f"{day} 收盘，沪深 300、中证 1000 首次同时重新站上各自 20 日均线。地量确认日 {anchor}。", False)
    engine, kind = event["engine"], event["kind"]
    title = f"[{NAMES[engine]}] {TITLES[engine][kind]}"
    parts = [f"本轮起于 {start}，本次触发于 {day}"]
    if event.get("score") is not None:
        parts.append(f"评分 {event['score']}/100")
    if event.get("confidence") is not None:
        parts.append(f"条件进度 {event['confidence']}%")
    if engine == "despair" and kind == "confirmed":
        parts.append("收盘全确认后，自下一交易日起跟踪价格修复")
    parts.extend(str(event[key]) for key in ("hint", "gap") if event.get(key))
    urgent = kind in ("confirmed", "EXTREME") or event.get("level") == "EXTREME"
    return title, " ｜ ".join(parts), urgent


def journal_events(db, events, channels, legacy_ids):
    """Commit the inbox and every intended channel together, before invoking external I/O."""
    groups = {}
    for event in events:
        if db.execute("SELECT 1 FROM sources WHERE id=?", (event["id"],)).fetchone():
            continue
        group = event["id"] if event["engine"] == "repair" else event["round_start"]
        # An uncertain v1 operation must not suppress newly arrived signals.
        groups.setdefault((event["engine"], group, event["id"] in legacy_ids), []).append(event)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    note = None
    with db:
        for (_, _, legacy), batch in groups.items():
            event = max(batch, key=lambda e: (PRIORITY.get(e["kind"], 6), e["date"]))
            title, body, urgent = message(event)
            if event.get("legacy_missing") and not event["date"]:
                body = f"旧版记录保留了本轮起点 {event['round_start']}。具体触发日请核对接收端。"
            if event.get("legacy_missing") and event["engine"] == "repair":
                body = f"旧版记录的修复日为 {event['date']}。此前各渠道送达情况请核对接收端。"
            if event["engine"] != "repair" and any(e["date"] == today for e in batch):
                if note is None:
                    try:
                        note = fetch_panic_attribution() or ""
                    except Exception:
                        note = ""
                        log.warning("附加归因暂缺，继续投递事件")
                if note:
                    body += " ｜ " + note
            stamp = now_text()
            db.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
                       (event["id"],event["engine"],event["kind"],event["date"],event["round_start"],
                        title,body,int(urgent),stamp))
            if event["engine"] == "repair" and event["kind"] == "revised":
                db.execute("INSERT INTO revisions VALUES (?,?,?,?)",
                           (event["id"],event.get("trigger_date",event["round_start"]),
                            event["previous_repair_date"],event.get("repair_date")))
            db.executemany("INSERT INTO sources VALUES (?,?)", [(e["id"], event["id"]) for e in batch])
            for channel in channels:
                status = "unknown" if legacy else "pending"
                detail = "旧版发送中断，需人工核实" if legacy else ""
                db.execute("INSERT INTO channels(message_id,name,status,detail,updated_at) VALUES (?,?,?,?,?)",
                           (event["id"],channel,status,detail,stamp))


def resolve_mobile_config(db, targets):
    if "mobile_config" in targets:
        return
    rows = db.execute("SELECT message_id FROM channels WHERE name='mobile_config' AND status!='unknown'").fetchall()
    with db:
        for row in rows:
            key = row["message_id"]
            for channel in targets:
                db.execute("INSERT OR IGNORE INTO channels(message_id,name,status,updated_at) VALUES (?,?,'pending',?)",
                           (key,channel,now_text()))
            db.execute("DELETE FROM channels WHERE message_id=? AND name='mobile_config'",(key,))


def log_result(db, message_id, channel, status, detail):
    with db:
        db.execute("UPDATE channels SET status=?,detail=?,updated_at=? WHERE message_id=? AND name=?",
                   (status,detail,now_text(),message_id,channel))


def deliver_pending(db, targets, submit=None):
    submit = submit or submit_channel
    items = db.execute("""
        SELECT i.*,c.name FROM channels c JOIN inbox i ON i.id=c.message_id
        WHERE c.status IN ('pending','retry') ORDER BY i.rowid,c.rowid
    """).fetchall()
    for item in items:
        channel = item["name"]
        if channel not in targets or channel == "mobile_config":
            log_result(db,item["id"],channel,"retry","等待有效渠道配置")
            continue
        # No receiver provides an atomic transaction with this DB. This is the only
        # uncertain interval; never clear an unconfirmed attempt merely on restart.
        with db:
            db.execute("UPDATE channels SET status='sending',attempts=attempts+1,updated_at=? WHERE message_id=? AND name=?",
                       (now_text(),item["id"],channel))
        status, detail = submit(channel, targets[channel], item["title"], item["body"], bool(item["urgent"]),
                                event_id=item["id"])
        log_result(db,item["id"],channel,status,detail)


def legacy_events(data_dir, marker_ids, pending_ids):
    """A v1 crash after its source ACK may leave only the legacy reservation."""
    missing = marker_ids - pending_ids
    if not missing:
        return []
    receipts = {}
    path = data_dir / "cn_round_notifications.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    key = ("repair/" + row["date"] if row["engine"] == "repair"
                           else "/".join((row["engine"], row["round_start"], row["kind"])))
                    if key in missing:
                        receipts[key] = row
                except (KeyError, ValueError, TypeError):
                    continue
    events = []
    for key in sorted(missing):
        parts = key.split("/")
        engine = parts[0]
        if engine == "repair" and len(parts) == 2:
            kind = "repaired"
        elif len(parts) == 3 and parts[2] in TITLES.get(engine, {}):
            kind = parts[2]
        else:
            raise ValueError("无法解析旧版 A 股投递标记，原文件已保留")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
            raise ValueError("旧版 A 股投递标记日期无效")
        row = receipts.get(key, {})
        date_text = row.get("date") or (parts[1] if engine == "repair" else "")
        events.append(dict(id=key, engine=engine, kind=kind, date=date_text,
                           round_start=row.get("round_start") or parts[1],
                           legacy_missing=True))
    return events


def dispatch(data_dir: Path) -> bool:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        events = read_rounds(data_dir)["pending"]
        marker = data_dir / ".cn_notification_inflight.json"
        if not events and not (data_dir/DB).exists() and not marker.exists():
            return True
        legacy_ids = set(json.loads(marker.read_text())) if marker.exists() else set()
        orphans = legacy_events(data_dir,legacy_ids,{e["id"] for e in events})
        targets = configured_channels()
        with closing(connect(data_dir)) as db:
            with db:
                db.execute("UPDATE channels SET status='unknown',detail=?,updated_at=? WHERE status='sending'",
                           (INTERRUPTED,now_text()))
            journal_events(db,events + orphans,targets,legacy_ids)
            # On failure between DB commit and ACK, source IDs already exist in the DB.
            if events:
                acknowledge(data_dir,[e["id"] for e in events])
            if legacy_ids:
                marker.unlink(missing_ok=True)
            resolve_mobile_config(db,targets)
            deliver_pending(db,targets)
            return not db.execute("SELECT 1 FROM channels WHERE status IN ('retry','pending') LIMIT 1").fetchone()


def resolve(data_dir, event_id, channel, outcome, *, database=DB, lockfile=LOCK):
    """Only an explicit device check can clear an ambiguous remote acknowledgement."""
    if outcome not in ("received", "missing"):
        raise ValueError("核实结果应为 received 或 missing")
    if not (data_dir / database).exists():
        return False
    with (data_dir / lockfile).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect(data_dir, database)) as db, db:
            received = outcome == "received"
            updated = db.execute("""
                UPDATE channels SET status=?,detail=?,updated_at=?
                WHERE message_id=? AND name=? AND status IN ('unknown','sending')
            """, ("submitted" if received else "retry",
                  "已人工核实收到" if received else "已人工核实未收到，等待单渠道重试",
                  now_text(),event_id,channel))
            return updated.rowcount == 1


def dispatch_auxiliary_signals(data_dir: Path, *, now: datetime | None = None, submit=None) -> dict:
    """独立检查 A 股盘中逼空脉冲（同日限 1 次）与右侧过热观察（5 日冷却），复用同一 SQLite 投递账本。"""
    from cn_panic.deep_sentiment import compute_cn_intraday_pulse, evaluate_cn_overheat
    from cn_panic.web_dashboard import _recent_session_rows

    current = (now or datetime.now(ZoneInfo("Asia/Shanghai"))).astimezone(ZoneInfo("Asia/Shanghai"))
    rows = _recent_session_rows(data_dir / "cn_intraday_scores.csv", current)
    if not rows:
        return {"enqueued": []}
    day = str(rows[-1].get("market_date") or current.date().isoformat())
    latest = rows[-1]

    candidates = []
    # 1) 盘中逼空脉冲（高门槛：同一 IM 合约基差逆转 >=15pt 且转升水/小盘+2.5%，或中证1000日内+4%/沪深300+2.5%）
    pulse = compute_cn_intraday_pulse(rows)
    if pulse.get("active") and pulse.get("level") == "squeeze":
        swing = pulse.get("basis_swing") or 0.0
        zz_reb = pulse.get("zz1000_rebound_pct") or 0.0
        hs_reb = pulse.get("hs300_rebound_pct") or 0.0
        high_conv = (
            (swing >= 15.0 and (pulse.get("flipped_premium") or zz_reb >= 2.5))
            or zz_reb >= 4.0
            or hs_reb >= 2.5
        )
        if high_conv:
            candidates.append((
                f"pulse/{day}/squeeze", "pulse", "squeeze", day,
                f"[A 股盘中脉冲] {pulse['tag']}",
                f"{day} 盘中异动 ｜ {pulse['summary']}",
                False, 1,
            ))

    # 2) 右侧亢奋过热观察（5 个自然日冷却）
    oh = evaluate_cn_overheat(latest)
    if oh.get("active"):
        candidates.append((
            f"overheat/{day}", "overheat", "overheat", day,
            "[A 股过热观察] 放量低保护垫共振",
            f"{day} 右侧监测 ｜ {oh['summary']}",
            False, 5,
        ))

    if not candidates:
        return {"enqueued": []}

    data_dir.mkdir(parents=True, exist_ok=True)
    targets = configured_channels()
    enqueued = []
    with (data_dir / LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(connect(data_dir)) as db:
            with db:
                for key, engine, kind, ev_day, title, body, urgent, cooldown_days in candidates:
                    if db.execute("SELECT 1 FROM inbox WHERE id=?", (key,)).fetchone():
                        continue
                    if cooldown_days > 1:
                        prev = db.execute(
                            "SELECT date FROM inbox WHERE engine=? ORDER BY date DESC LIMIT 1",
                            (engine,),
                        ).fetchone()
                        if prev and prev["date"]:
                            try:
                                delta = (datetime.fromisoformat(ev_day).date() - datetime.fromisoformat(prev["date"]).date()).days
                                if 0 <= delta < cooldown_days:
                                    continue
                            except ValueError:
                                pass
                    stamp = now_text()
                    db.execute(
                        "INSERT OR IGNORE INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, engine, kind, ev_day, ev_day, title, body, int(urgent), stamp),
                    )
                    for channel in targets:
                        db.execute(
                            "INSERT OR IGNORE INTO channels(message_id,name,status,detail,updated_at) VALUES (?,?,?,?,?)",
                            (key, channel, "pending", "", stamp),
                        )
                    enqueued.append(key)
            if enqueued:
                resolve_mobile_config(db, targets)
                deliver_pending(db, targets, submit=submit)
    return {"enqueued": enqueued}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resolve", nargs=3, metavar=("EVENT_ID", "CHANNEL", "received|missing"),
                        help="核实接收设备后，单独解决某渠道的送达未知状态")
    parser.add_argument("--check-signals", action="store_true",
                        help="仅检查当日 A 股盘中逼空脉冲与右侧过热观察信号并入队投递")
    parser.add_argument("--with-signals", action="store_true",
                        help="投递主轮次事件并顺带检查盘中逼空脉冲与右侧过热观察")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    directory = PROJECT / "cn_panic" / "data"
    if args.resolve:
        if args.resolve[-1] not in ("received","missing"):
            parser.error("核实结果应为 received 或 missing")
        if not resolve(directory,*args.resolve):
            parser.exit(1,"没有对应的待核实渠道记录\n")
    elif args.check_signals:
        res = dispatch_auxiliary_signals(directory)
        if res["enqueued"]:
            log.info("A 股附加异动信号入队: %s", res["enqueued"])
    else:
        ok = dispatch(directory)
        if args.with_signals:
            try:
                res = dispatch_auxiliary_signals(directory)
                if res["enqueued"]:
                    log.info("A 股附加异动信号入队: %s", res["enqueued"])
            except Exception as exc:
                log.warning("A 股附加异动检查异常（不影响主轮次）: %s", exc)
        sys.exit(0 if ok else 1)
