"""A 股盘中风险轮次、盘后价格修复与去重发件箱。"""
from __future__ import annotations

import fcntl
import json
import os
from math import fsum
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from cn_panic.confirmation import finite_value, is_session, previous_session, session_dates

LEVELS = ("CALM", "WARNING", "PANIC", "EXTREME")
ENGINES = ("stampede", "despair")
ASSETS = ("hs300", "zz1000")
RESET_SESSIONS = 10
WATCH_SESSIONS = 40
FILE = "cn_rounds.json"


def _risk():
    return dict(active=False, start_date=None, highest_level="CALM", confirmed_date=None,
                quiet_days=0, last_date=None, final_date=None, had_risk=False, seen=[])


def _repair(day=None):
    return dict(status="watching" if day else "idle", trigger_date=day, repair_date=None,
                checked_through=None, elapsed_sessions=0, data_pending=False, indices={})


def _new():
    return dict(version=2, gate_history={"first":None, "days":{}, "risk_starts":{}},
                window_closes={}, announced_repairs=[], engines={k: _risk() for k in ENGINES}, watches=[], pending=[],
                watch_gate=dict(active=False, last_valid=None, quiet_days=0))


def _legacy_repair_dates(folder, state):
    dates = {e["date"] for e in state["pending"] if e.get("engine") == "repair" and e.get("kind") == "repaired"}
    try:
        with (folder / "cn_round_notifications.jsonl").open(encoding="utf-8") as fp:
            for line in fp:
                try:
                    receipt = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A crash may leave a partial final line.
                if isinstance(receipt, dict) and receipt.get("engine") == "repair" and receipt.get("kind") == "repaired":
                    dates.add(receipt.get("date"))
    except FileNotFoundError:
        pass
    try:
        inflight = json.loads((folder / ".cn_notification_inflight.json").read_text(encoding="utf-8"))
        dates.update(i.removeprefix("repair/") for i in inflight if isinstance(i, str) and i.startswith("repair/"))
    except FileNotFoundError:
        pass
    # Only consider dates represented by an actual v1 window. A seeded window
    # alone was never evidence of a notification.
    return sorted(d for d in {w["repair_date"] for w in state["watches"]} if d and d in dates)


def _load(path):
    try:
        with path.open(encoding="utf-8") as fp:
            state = json.load(fp)
    except FileNotFoundError:
        return _new(), False
    migrated = state.get("version") == 1
    if migrated:
        defaults = _new()
        published = _legacy_repair_dates(path.parent, state)
        state.update(version=2, gate_history=defaults["gate_history"], window_closes={},
                     announced_repairs=published, published_repair_dates=published)
    if state.get("version") != 2:
        raise ValueError("未知的 A 股轮次文件版本")
    return state, migrated


def _view(state):
    public_fields = ("active", "start_date", "highest_level", "confirmed_date", "quiet_days")
    return dict(engines={k: {f: risk[f] for f in public_fields} for k, risk in state["engines"].items()},
                repair=(state["watches"][-1] if state["watches"] else _repair()),
                watches=state["watches"], pending=state["pending"])


def read_rounds(data_dir):
    state, _ = _load(Path(data_dir) / FILE)
    return _view(state)


def _change(data_dir, edit):
    folder = Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / FILE
    with (folder / ".cn_rounds.lock").open("a") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        state, migrated = _load(path)
        before = json.dumps(state, ensure_ascii=False)
        edit(state)
        after = json.dumps(state, ensure_ascii=False)
        if migrated or after != before or not path.exists():
            with NamedTemporaryFile("w", dir=folder, encoding="utf-8", delete=False) as fp:
                temp = Path(fp.name)
                try:
                    fp.write(after)
                    fp.flush()
                    os.fsync(fp.fileno())
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
        return _view(state)


def acknowledge(data_dir, event_ids):
    ids = set(event_ids)
    def remove(state):
        state["pending"] = [event for event in state["pending"] if event["id"] not in ids]
    return _change(data_dir, remove)


def _observe(state, engine, item, day, final, silent):
    risk = state["engines"][engine]
    day_text = day.isoformat()
    if (risk["last_date"] or "") > day_text:
        return
    if risk["last_date"] != day_text:
        risk["last_date"] = day_text
        risk["had_risk"] = False
        prev = previous_session(day)
        if not prev or risk["final_date"] != prev.isoformat():
            risk["quiet_days"] = 0
    if item.get("valid") is not True or item.get("level") not in LEVELS:
        return
    level = item["level"]
    already_final = risk["final_date"] == day_text
    if already_final and (not final or level == "CALM"):
        return
    if already_final and not risk["active"] and risk.get("closed_on") == day_text:
        # A same-day EOD correction invalidates the quiet day that just closed a round.
        risk["active"] = True
    if level == "CALM":
        if final:
            if risk["active"] and not risk["had_risk"]:
                risk["quiet_days"] += 1
                if risk["quiet_days"] >= RESET_SESSIONS:
                    risk["active"] = False
                    risk["closed_on"] = day_text
            risk["final_date"] = day_text
        return
    risk["had_risk"] = True
    risk["quiet_days"] = 0
    if not risk["active"]:
        risk.update(active=True, start_date=day_text, highest_level="CALM", confirmed_date=None, seen=[], closed_on=None)
    stages = []
    if LEVELS.index(level) > LEVELS.index(risk["highest_level"]):
        stages.append(level)
        risk["highest_level"] = level
    if engine == "stampede" and item.get("progress80") is True and "progress80" not in risk["seen"] and not risk["confirmed_date"]:
        stages.append("progress80")
        risk["seen"].append("progress80")
    if item.get("confirmed") is True and not risk["confirmed_date"]:
        stages.append("confirmed")
        risk["confirmed_date"] = day_text
    if final:
        risk["final_date"] = day_text
    if not stages or silent:
        return
    kind = "confirmed" if "confirmed" in stages else stages[0]
    details = {k: item[k] for k in ("score", "confidence", "hint", "gap") if item.get(k) is not None}
    state["pending"].append(dict(id=f"{engine}/{risk['start_date']}/{kind}", engine=engine,
                                 kind=kind, stages=stages, level=level, date=day_text,
                                 round_start=risk["start_date"], **details))


def _note_gate(state, item, day):
    """Record final True/False evidence without letting a missing day block later dates."""
    ledger = state["gate_history"]
    text = day.isoformat()
    checkpoint = state["watch_gate"]["last_valid"]
    if checkpoint and text <= checkpoint:
        return False
    moved = not ledger["first"] or text < ledger["first"]
    if moved:
        ledger["first"] = text
    passed = item.get("watch_confirmed", item.get("confirmed"))
    if item.get("valid") is not True or not isinstance(passed, bool):
        return moved
    if ledger["days"].get(text) is passed:
        return moved
    ledger["days"][text] = passed
    if passed:
        anchor = state["engines"]["despair"]["start_date"]
        ledger["risk_starts"][text] = anchor if anchor and anchor <= text else text
    return True


def _is_new_window(state, text):
    ledger, baseline = state["gate_history"], state["watch_gate"]
    day = date.fromisoformat(text)
    for count in range(RESET_SESSIONS):
        day = previous_session(day)
        if day is None:
            return False
        key = day.isoformat()
        if baseline["last_valid"] and key <= baseline["last_valid"]:
            return not baseline["active"] or count + baseline["quiet_days"] >= RESET_SESSIONS
        if not baseline["last_valid"] and key < ledger["first"]:
            return True
        if ledger["days"].get(key) is not False:
            return False
    return True


def _reconcile_windows(state):
    ledger = state["gate_history"]
    anchors = {d for d, passed in ledger["days"].items() if passed and _is_new_window(state, d)}
    existing = {w["trigger_date"]: w for w in state["watches"]}
    # Pre-migration dates belong to the verified v1 checkpoint.
    for d in ledger["days"]:
        if d in existing and d not in anchors:
            del existing[d]
    for d in anchors - existing.keys():
        existing[d] = dict(_repair(d), round_start=ledger["risk_starts"].get(d, d))
    state["watches"] = [existing[d] for d in sorted(existing)]


@lru_cache(maxsize=4096)
def _window_dates(trigger):
    start = date.fromisoformat(trigger)
    earlier = session_dates(start - timedelta(days=75), start) or []
    # Restrict queries to the supported calendar at its upper bound.
    end = start + timedelta(days=85)
    while is_session(end) is None and end > start:
        end -= timedelta(days=1)
    future = session_dates(start, end)
    return tuple(d.isoformat() for d in earlier[-20:]), tuple(d.isoformat() for d in (future or [])[1:WATCH_SESSIONS + 1])


def _check_prices(state, closes, asof, silent_before, old_results):
    """Keep a window's warm-up closes and re-evaluate the earliest cross on corrections."""
    day_text = asof.isoformat()
    book = state["window_closes"]
    relevant = set()
    for watch in state["watches"]:
        warmup, dates = _window_dates(watch["trigger_date"])
        relevant.update(warmup)
        relevant.update(dates)
    touched = set()
    for day in relevant.intersection(closes):
        if day > day_text:
            continue
        raw = closes[day] or {}
        for asset in ASSETS:
            value = finite_value(raw.get(asset))
            if value is None or value <= 0:
                continue
            row = book.setdefault(day, {})
            if row.get(asset) != value:
                row[asset] = value
                touched.add(day)

    @lru_cache(maxsize=None)
    def prices_at(days):
        if len(days) != 20 or any(len(book.get(d, {})) < 2 for d in days):
            return None
        return {a: {"close": book[days[-1]][a], "ma20": fsum(book[d][a] for d in days) / 20} for a in ASSETS}

    for watch in state["watches"]:
        trigger = watch["trigger_date"]
        # An older as-of may supply a corrected historical close. Evaluate that
        # correction through the already observed horizon before committing the book.
        through = max(day_text, watch.get("last_asof", ""))
        if trigger > through:
            continue
        warmup, future = _window_dates(trigger)
        window = tuple(d for d in future if d <= through)
        known_through = watch.get("repair_date") or watch.get("checked_through")
        rerun = (watch["status"] == "repaired" and watch["data_pending"]) or (
            known_through and any(d <= known_through and d in touched for d in warmup + window))
        if not rerun and not watch["data_pending"] and watch["status"] in ("repaired", "expired"):
            continue
        all_days = warmup + window
        start_idx = len(warmup)
        elapsed = len(window)
        old_date = watch["repair_date"]
        if rerun and old_date:
            # Keep a previously verified result if only a fragment of the old EOD history is available.
            if not all(len(book.get(d, {})) == 2 for d in all_days if d <= old_date):
                watch["data_pending"] = True  # Ask catch_up to restore the missing EOD history.
                continue
        if rerun:
            watch.update(status="watching", checked_through=None, repair_date=None, indices={})
        watch.update(last_asof=through, elapsed_sessions=elapsed, data_pending=False)
        for n, d in enumerate(window, 1):
            if watch["checked_through"] and d <= watch["checked_through"]:
                continue
            end = start_idx + n
            prior = prices_at(all_days[end-21:end-1])
            current = prices_at(all_days[end-20:end])
            if not prior or not current:
                watch["data_pending"] = True
                break
            watch.update(checked_through=d, indices=current)
            if all(v["close"] > v["ma20"] for v in current.values()) and any(v["close"] <= v["ma20"] for v in prior.values()):
                watch.update(status="repaired", repair_date=d, elapsed_sessions=n)
                break
        if watch["status"] != "repaired":
            watch["status"] = "expired" if elapsed >= WATCH_SESSIONS else "watching"
        if old_date and old_date != watch["repair_date"]:
            watch["previous_repair_date"] = old_date

    # A delivered correction or reinstatement needs a new inbox identity even
    # when an earlier notice referred to that same repair date.
    def next_id(action):
        seq = state.get("revision_sequence", 0) + 1
        state["revision_sequence"] = seq
        return f"repair/{action}/{seq}"

    new_results = {w["trigger_date"]: w for w in state["watches"]}
    current_dates = {w["repair_date"] for w in state["watches"] if w["repair_date"]}
    prior_dates = set(old_results.values())
    announced = set(state["announced_repairs"])
    ever_published = set(state.get("published_repair_dates", announced))
    for old_day in sorted(announced - current_dates):
        # One invalidated public signal needs one correction, regardless of
        # how many watches originally shared it. Prefer a surviving replacement.
        triggers = [trigger for trigger, old in old_results.items() if old == old_day]
        if not triggers:
            continue
        trigger = next((t for t in triggers if new_results.get(t, {}).get("repair_date")), triggers[0])
        new_watch = new_results.get(trigger, {})
        new_day = new_watch.get("repair_date")
        announced.remove(old_day)
        revision_date = max(day_text, new_watch.get("last_asof", day_text))
        if not silent_before or revision_date >= silent_before:
            state["pending"].append(dict(id=next_id("revision"), engine="repair", kind="revised", date=revision_date,
                trigger_date=trigger, round_start=new_watch.get("round_start", trigger),
                previous_repair_date=old_day, repair_date=new_day))
            if new_day:
                announced.add(new_day)
                ever_published.add(new_day)
    for watch in state["watches"]:
        d = watch["repair_date"]
        if not d or d in prior_dates or d in announced or (silent_before and d < silent_before):
            continue
        reinstated = d in ever_published
        event_id = next_id("reinstated") if reinstated else f"repair/{d}"
        state["pending"].append(dict(id=event_id, engine="repair", kind="repaired", reinstated=reinstated,
                                     date=d, round_start=watch["round_start"], trigger_date=watch["trigger_date"]))
        announced.add(d)
        ever_published.add(d)
    state["announced_repairs"] = sorted(announced)
    state["published_repair_dates"] = sorted(ever_published)


def update_rounds(data_dir, observations=(), closes=None, *, close_asof=None, silent_before=None):
    """ observations 为时序风险样本，closes 仅含两只指数已收盘日线。历史事件可静默回放。"""
    def apply(state):
        last_silent = None
        changed_gate = False
        old_results = {w["trigger_date"]: w["repair_date"] for w in state["watches"]}
        for row in observations:
            day = date.fromisoformat(row["date"])
            if is_session(day) is not True:
                continue
            silent = row.get("silent") is True
            if silent:
                last_silent = max(last_silent or "", row["date"])
            for engine in ENGINES:
                item = row.get(engine)
                if item is not None:
                    final = row.get("final") is True
                    _observe(state, engine, item, day, final, silent)
                    if engine == "despair" and final:
                        changed_gate |= _note_gate(state, item, day)
        if changed_gate:
            _reconcile_windows(state)
        if close_asof:
            asof = date.fromisoformat(close_asof)
            boundary = silent_before
            if last_silent and not boundary:
                # A historical seed on its own must never fill the delivery queue.
                boundary = (date.fromisoformat(last_silent) + timedelta(days=1)).isoformat()
            _check_prices(state, closes or {}, asof, boundary, old_results)
    return _change(data_dir, apply)
