"""A 股站内消息和逐渠道回执。读取看板不会创建数据库。"""
import fcntl
import sqlite3
from contextlib import closing
from datetime import datetime, date
from pathlib import Path
from zoneinfo import ZoneInfo

DB = "cn_deliveries.sqlite3"
LOCK = ".cn_notification_dispatch.lock"
INTERRUPTED = "进程在渠道提交期间中断，请核对接收端"
CN = ZoneInfo("Asia/Shanghai")


def now_text():
    return datetime.now(CN).isoformat(timespec="microseconds")


def connect(data_dir, filename=DB):
    db = sqlite3.connect(Path(data_dir) / filename, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS inbox (
            id TEXT PRIMARY KEY, engine TEXT NOT NULL, kind TEXT NOT NULL,
            date TEXT NOT NULL, round_start TEXT NOT NULL, title TEXT NOT NULL,
            body TEXT NOT NULL, urgent INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS revisions (
            message_id TEXT PRIMARY KEY REFERENCES inbox(id),
            trigger_date TEXT NOT NULL, previous_repair_date TEXT NOT NULL, repair_date TEXT
        );
        CREATE TABLE IF NOT EXISTS sources (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES inbox(id)
        );
        CREATE TABLE IF NOT EXISTS channels (
            message_id TEXT NOT NULL REFERENCES inbox(id), name TEXT NOT NULL,
            status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            PRIMARY KEY(message_id, name)
        );
        CREATE INDEX IF NOT EXISTS delivery_status_idx ON channels(status);
    """)
    return db


def revision_detail(trigger_date, previous_date, repair_date):
    anchor = date.fromisoformat(trigger_date).isoformat()
    old = date.fromisoformat(previous_date).isoformat()
    new = date.fromisoformat(repair_date).isoformat() if repair_date else None
    text = f"正式首次修复日为 {new}" if new else "原修复日已撤销，请查看观察窗的最新状态"
    return f"地量确认日 {anchor}，原修复日 {old}。{text}。"


def dispatcher_idle(data_dir):
    try:
        with (Path(data_dir) / LOCK).open("rb") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
    except FileNotFoundError:
        pass
    return True


def read_delivery_status(data_dir, limit=10):
    result = {"recent": [], "outstanding": [], "unknown_count": 0}
    path = Path(data_dir) / DB
    if not path.is_file():
        return result
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        # Schema is created by the first writer. A GET may race the file creation.
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channels'").fetchone():
            return result
        rows = db.execute("""
            SELECT i.id,i.engine,i.kind,i.date,i.round_start,i.title,i.created_at,
                   c.name,c.status,c.attempts,c.detail,c.updated_at
            FROM inbox i JOIN channels c ON c.message_id=i.id
            WHERE i.id IN (SELECT id FROM inbox ORDER BY created_at DESC,rowid DESC LIMIT ?)
               OR i.id IN (SELECT message_id FROM channels WHERE status!='submitted')
            ORDER BY i.created_at DESC,i.rowid DESC,c.rowid
        """, (max(0, int(limit)),))
        has_revisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='revisions' AND type='table'").fetchone()
        messages = {}
        idle = None
        for row in rows:
            key = row["id"]
            if key not in messages:
                messages[key] = {k: row[k] for k in ("id","engine","kind","date","round_start","title","created_at")}
                messages[key]["channels"] = []
                if has_revisions and row["engine"] == "repair" and row["kind"] == "revised":
                    dates = db.execute("SELECT trigger_date,previous_repair_date,repair_date FROM revisions WHERE message_id=?",
                                       (key,)).fetchone()
                    if dates:
                        messages[key]["repair_detail"] = revision_detail(*dates)
            channel = {k: row[k] for k in ("name","status","attempts","detail","updated_at")}
            if channel["status"] == "sending":
                # Avoid leaving a crashed process displayed as active until the next trading session.
                if idle is None:
                    idle = dispatcher_idle(data_dir)
                if idle:
                    channel.update(status="unknown", detail=INTERRUPTED)
            messages[key]["channels"].append(channel)
            result["unknown_count"] += int(channel["status"] == "unknown")
        for item in messages.values():
            if len(result["recent"]) < limit:
                result["recent"].append(item)
            if any(c["status"] != "submitted" for c in item["channels"]):
                result["outstanding"].append(item)
    return result
