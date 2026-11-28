"""在临时目录模拟发件箱、调度脚本和投递结果，不触发真实通知。"""
import fcntl
import json
import os
from datetime import date, datetime
from pathlib import Path
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from cn_panic import notify_rounds as sender
from cn_panic.delivery_store import read_delivery_status
from cn_panic.confirmation import session_dates
from cn_panic.rounds import read_rounds, update_rounds

CN_DIR = Path(__file__).resolve().parents[1] / "cn_panic"


def engine(level, **fields):
    return {"valid": True, "level": level, **fields}


def observe(data, day, **fields):
    update_rounds(data, [{"date": day, **fields}])


@pytest.fixture
def messages(monkeypatch):
    sent = []
    monkeypatch.setattr(sender, "fetch_panic_attribution", lambda: "")
    monkeypatch.setattr(sender, "configured_channels", lambda: {"desktop": None})
    def submit(channel, target, title, body, urgent, *, event_id):
        sent.append((title, body, urgent))
        return "submitted", "模拟提交"
    monkeypatch.setattr(sender, "submit_channel", submit)
    return sent


def test_escalations_progress_and_confirmations_separate_and_once(tmp_path, messages):
    observe(tmp_path, "2026-11-24", stampede=engine("WARNING", progress80=True, confidence=83.0),
            despair=engine("WARNING"))
    assert sender.dispatch(tmp_path)
    assert [msg[0] for msg in messages] == ["[急跌提醒] 恐慌警戒", "[地量预警] 缩量观察"]
    assert "83.0%" in messages[0][1]
    observe(tmp_path, "2026-11-24", stampede=engine("CALM"), despair=engine("CALM"))
    observe(tmp_path, "2026-11-25", stampede=engine("WARNING", progress80=True),
            despair=engine("WARNING"))
    assert sender.dispatch(tmp_path) and len(messages) == 2
    observe(tmp_path, "2026-11-25", stampede=engine("PANIC"), despair=engine("EXTREME", confirmed=True))
    assert sender.dispatch(tmp_path)
    assert [msg[0] for msg in messages[2:]] == ["[急跌提醒] 高恐慌观察", "[地量预警] 地量条件已满足"]
    assert messages[3][2]
    observe(tmp_path, "2026-11-26", stampede=engine("PANIC", progress80=True),
            despair=engine("EXTREME", confirmed=True))
    assert sender.dispatch(tmp_path) and len(messages) == 4


def test_first_progress_after_warning_can_notify_once(tmp_path, messages):
    observe(tmp_path, "2026-11-24", stampede=engine("WARNING"))
    assert sender.dispatch(tmp_path)
    for day in ("2026-11-24", "2026-11-25"):
        observe(tmp_path, day, stampede=engine("WARNING", progress80=True, confidence=84))
        assert sender.dispatch(tmp_path)
    assert len(messages) == 2 and "80%" in messages[-1][0]


def test_repair_from_completed_close_uses_independent_message(tmp_path, messages):
    start = "2026-11-24"
    observe(tmp_path, start, final=True, despair=engine("PANIC", confirmed=True))
    dates = session_dates(date(2026, 10, 12), date(2026, 11, 25))
    closes = {d.isoformat(): dict(hs300=100.0, zz1000=100.0) for d in dates}
    closes["2026-11-25"] = dict(hs300=105.0, zz1000=102.0)
    for _ in range(2):
        update_rounds(tmp_path, closes=closes, close_asof="2026-11-25")
        assert sender.dispatch(tmp_path)
    assert len(messages) == 2
    assert messages[0][0] == "[地量预警] 地量条件已满足"
    title, body, _ = messages[1]
    assert title.startswith("[价格修复]") and start in body and "2026-11-25 收盘" in body
    receipts = list(reversed(read_delivery_status(tmp_path)["recent"]))
    assert [x["engine"] for x in receipts] == ["despair","repair"]
    assert receipts[-1]["title"] == title and receipts[-1]["created_at"].endswith("+08:00")


def test_transport_failure_kept_until_success(tmp_path, monkeypatch, messages):
    observe(tmp_path, "2026-11-24", stampede=engine("PANIC"), despair=engine("PANIC"))
    with monkeypatch.context() as patch:
        def partial(channel, target, title, body, urgent, *, event_id):
            return ("submitted" if title.startswith("[地量预警]") else "retry", "模拟")
        patch.setattr(sender, "submit_channel", partial)
        assert not sender.dispatch(tmp_path)
    assert not read_rounds(tmp_path)["pending"]
    assert [e["engine"] for e in read_delivery_status(tmp_path)["outstanding"]] == ["stampede"]
    assert sender.dispatch(tmp_path)
    assert sender.dispatch(tmp_path)
    assert len(messages) == 1 and messages[0][0].startswith("[急跌提醒]")


def test_crash_after_submission_skips_duplicate_but_keeps_new_events(tmp_path, monkeypatch, messages):
    observe(tmp_path, "2026-11-24", stampede=engine("PANIC"), despair=engine("WARNING"))
    def fail_ack(*args):
        raise OSError("simulated crash before ack")
    with monkeypatch.context() as patch:
        patch.setattr(sender, "acknowledge", fail_ack)
        with pytest.raises(OSError, match="before ack"):
            sender.dispatch(tmp_path)
    assert sender.dispatch(tmp_path)
    assert not read_rounds(tmp_path)["pending"]
    assert [msg[0] for msg in messages] == ["[急跌提醒] 高恐慌观察", "[地量预警] 缩量观察"]


def test_concurrent_dispatchers_group_unsent_escalations(tmp_path, messages):
    observe(tmp_path, "2026-11-23", stampede=engine("WARNING"))
    observe(tmp_path, "2026-11-24", stampede=engine("EXTREME"))
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(sender.dispatch, [tmp_path, tmp_path])) == [True, True]
    assert len(messages) == 1 and messages[0][0].endswith("极端恐慌") and messages[0][2]


@pytest.fixture
def wrappers(tmp_path):
    cn = tmp_path / "cn_panic"
    cn.mkdir()
    for name in ("run_cn_with_notify.sh", "run_cn_eod.sh"):
        shutil.copy2(CN_DIR / name, cn / name)
    data = cn / "data"
    data.mkdir()
    bins = tmp_path / ".venv" / "bin"
    bins.mkdir(parents=True)
    python = bins / "python"
    python.write_text("""#!/bin/bash
case "$(basename "$1")" in
  run_intraday.py) cat "$FIXTURE/result"; exit "${ACQ_STATUS:-0}";;
  run_eod.py) echo "eod-status=${ACQ_STATUS:-0}"; exit "${ACQ_STATUS:-0}";;
  notify_rounds.py) echo dispatch >> "$FIXTURE/sent"; exit "${DELIVERY_STATUS:-0}";;
  *) exit 99;;
esac
""")
    python.chmod(0o755)
    real_day = subprocess.check_output(["date", "+%F"], env={**os.environ, "TZ":"Asia/Shanghai"}, text=True).strip()
    def run(name="run_cn_with_notify.sh", day=real_day, valid="true", acq=0, delivery=0):
        (tmp_path/"result").write_text(f"RESULT_MARKET_DATE={day}\nRESULT_STAMPEDE_VALID={valid}\n"
            "RESULT_LEVEL=PANIC\nRESULT_DESPAIR_VALID=false\nRESULT_DESPAIR_LEVEL=UNKNOWN\n")
        return subprocess.run(["bash", str(cn / name)], env=dict(os.environ, FIXTURE=str(tmp_path),
            FORCE_RUN="1", ACQ_STATUS=str(acq), DELIVERY_STATUS=str(delivery)), capture_output=True).returncode
    return run, data, tmp_path / "sent"


def test_wrappers_preserve_hysteresis_only_for_valid_current_snapshot(wrappers):
    run, data, _ = wrappers
    (data/".last_level_despair").write_text("WARNING\n")
    assert run(day="2018-01-02") == 0
    assert run(valid="false") == 0
    assert not (data/".last_level_stampede").exists()
    assert run() == 0
    assert (data/".last_level_stampede").read_text().strip() == "PANIC"
    assert (data/".last_level_despair").read_text().strip() == "WARNING"


def test_overlapping_wrapper_skips_collect_and_dispatch(wrappers):
    run, data, sent = wrappers
    with (data / ".cn_monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run() == 0 and not sent.exists()
    assert run() == 0 and sent.exists()


@pytest.mark.parametrize("status", [0, 1, 2])
def test_eod_dispatch_after_refresh_and_propagate_status(wrappers, status):
    run, data, sent = wrappers
    assert run("run_cn_eod.sh", acq=status) == status
    assert sent.read_text().strip() == "dispatch"
    log = (data/"cn_eod.log").read_text()
    assert f"eod-status={status}" in log and ("refresh incomplete" in log) == bool(status)


def test_collect_failure_and_delivery_failure_reported(wrappers):
    run, _, sent = wrappers
    assert run(acq=2, delivery=1) == 2
    assert run(delivery=1) == 1
    assert sent.read_text().count("dispatch") == 2


@pytest.mark.parametrize("desktop_ok,mobile_ok", [(True,False),(False,True),(False,False)])
def test_transport_failures_are_independent(tmp_path, monkeypatch, desktop_ok, mobile_ok):
    calls = []
    observe(tmp_path, "2026-11-24", stampede=engine("WARNING"))
    monkeypatch.setattr(sender, "configured_channels", lambda: {"desktop": None, "bark": "fixture"})
    def submit(channel, *args, **kwargs):
        calls.append(channel)
        return ("submitted" if {"desktop":desktop_ok, "bark":mobile_ok}[channel] else "retry", "模拟")
    monkeypatch.setattr(sender, "submit_channel", submit)
    assert not sender.dispatch(tmp_path)
    assert calls == ["desktop", "bark"]
    calls.clear()
    def recover(channel, *args, **kwargs):
        calls.append(channel)
        return "submitted", "模拟恢复"
    monkeypatch.setattr(sender, "submit_channel", recover)
    assert sender.dispatch(tmp_path)
    assert calls == [ch for ch, ok in (("desktop", desktop_ok), ("bark", mobile_ok)) if not ok]
    status = read_delivery_status(tmp_path)
    assert not status["outstanding"] and len(status["recent"]) == 1


def test_live_score_to_separate_notifications_with_missing_then_restored_erp(tmp_path, monkeypatch, capsys, messages):
    from cn_panic import run_intraday as live
    data = tmp_path
    cfg = live.load_config()
    cfg["output"]["data_dir"] = str(data)
    monkeypatch.setattr(live, "load_config", lambda: cfg)
    metrics = {
        "hs300": {"drawdown_pct": -0.30}, "zz1000": {"drawdown_pct": -0.40},
        "vol_drought_pctile": 1.0, "rv20": 12.0, "qvix": 45.0,
        "qvix_source": "QVIX", "erp": 7.0,
    }
    monkeypatch.setattr(live, "fetch_intraday_all", lambda: metrics.copy())
    class MarketClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(metrics["asof"]).astimezone(tz)

    monkeypatch.setattr(live, "datetime", MarketClock)

    def sample(day, erp):
        metrics.update(market_date=day, asof=f"{day}T14:50:00+08:00", erp=erp)
        for index in ("hs300", "zz1000"):
            metrics[index]["market_date"] = day
            metrics[index]["observed_at"] = metrics["asof"]
        assert live.main() == 0
        return dict(line.removeprefix("RESULT_").split("=", 1)
                    for line in capsys.readouterr().out.splitlines() if line.startswith("RESULT_"))

    sample("2026-11-24", 7.0)
    sample("2026-11-25", 7.0)
    incomplete = sample("2026-11-26", None)
    assert incomplete["DESPAIR_ALL_PASS"] == "false"
    assert "ERP" in incomplete["DESPAIR_GAP"]
    assert sender.dispatch(data)
    assert not any("地量条件已满足" in m[0] for m in messages)
    ready = sample("2026-11-26", 7.0)
    assert ready["ALL_PASS"] == ready["DESPAIR_ALL_PASS"] == "true"
    assert sender.dispatch(data)
    assert messages[-1][0] == "[地量预警] 地量条件已满足"
    assert "收盘全确认后" in messages[-1][1]
    assert (data / cfg["output"]["excel_file"]).is_file()


@pytest.mark.parametrize("channel,status,payload,wanted", [
    ("bark", 200, {"code":200}, "submitted"),
    ("bark", 200, {"code":400}, "retry"),
    ("bark", 200, {"code":500}, "unknown"),
    ("bark", 200, {"code":True}, "unknown"),
    ("bark", 502, {}, "unknown"),
    ("bark", 307, {}, "unknown"),
    ("bark", 400, {}, "retry"),
    ("telegram", 200, {"ok":True}, "submitted"),
    ("telegram", 200, {"ok":False}, "retry"),
    ("telegram", 200, {"ok":1}, "unknown"),
    ("feishu", 200, {"code":0}, "submitted"),
    ("feishu", 200, {"StatusCode":0}, "submitted"),
    ("feishu", 200, {"code":19021}, "retry"),
    ("feishu", 200, [], "unknown"),
])
def test_service_acknowledgements(monkeypatch, channel, status, payload, wanted):
    from cn_panic import delivery_channels
    import requests
    def post(url, **options):
        assert options["allow_redirects"] is False
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode()
        return response
    monkeypatch.setattr(requests, "post", post)
    target = ("fixture", "chat") if channel == "telegram" else "https://fixture.invalid/"
    result, detail = delivery_channels.submit_channel(channel, target, "title", "body", False, event_id="event")
    assert result == wanted and "fixture" not in detail


def test_old_marker_after_ack_and_undelivered_new_event(tmp_path, messages):
    # A v1 reservation can outlive its source ACK. No new source may be lost because of it.
    marker = tmp_path / ".cn_notification_inflight.json"
    marker.write_text(json.dumps(["stampede/2026-11-20/WARNING"]))
    observe(tmp_path, "2026-11-23", stampede=engine("PANIC"))
    assert sender.dispatch(tmp_path) and sender.dispatch(tmp_path) and not marker.exists()
    status = read_delivery_status(tmp_path)
    assert len(messages) == 1 and len(status["recent"]) == 2 and status["unknown_count"] == 1
    legacy = status["outstanding"][0]
    assert legacy["id"] == "stampede/2026-11-20/WARNING" and not legacy["date"]
    assert sender.resolve(tmp_path, legacy["id"], "desktop", "received")
    assert not sender.resolve(tmp_path, legacy["id"], "desktop", "missing")
    assert sender.dispatch(tmp_path) and len(messages) == 1
    assert not read_delivery_status(tmp_path)["outstanding"]


def test_preexisting_marker_with_pending_source_and_valid_receipt(tmp_path, messages):
    observe(tmp_path, "2026-11-24", stampede=engine("WARNING"))
    key = read_rounds(tmp_path)["pending"][0]["id"]
    (tmp_path / ".cn_notification_inflight.json").write_text(json.dumps([key]))
    assert sender.dispatch(tmp_path) and not messages
    assert read_delivery_status(tmp_path)["unknown_count"] == 1
    assert sender.resolve(tmp_path, key, "desktop", "missing")
    assert sender.dispatch(tmp_path) and len(messages) == 1


def test_read_only_view_and_all_older_outstanding(tmp_path, messages, monkeypatch):
    missing = tmp_path / "uncreated"
    assert read_delivery_status(missing)["recent"] == [] and not missing.exists()
    observe(tmp_path, "2026-11-23", stampede=engine("WARNING"))
    with monkeypatch.context() as patch:
        patch.setattr(sender, "submit_channel", lambda *a, **kw: ("unknown", "失去回执"))
        assert sender.dispatch(tmp_path)
    observe(tmp_path, "2026-11-24", stampede=engine("PANIC"))
    assert sender.dispatch(tmp_path)
    status = read_delivery_status(tmp_path, limit=1)
    assert len(status["recent"]) == 1 and status["recent"][0]["kind"] == "PANIC"
    assert status["outstanding"][0]["kind"] == "WARNING" and status["unknown_count"] == 1


def test_repair_revision_keeps_own_id_and_safe_detail(tmp_path, messages, monkeypatch):
    base = dict(engine="repair", date="2024-09-24", round_start="2024-09-18", trigger_date="2024-09-18")
    records = [dict(base, id="repair/2024-09-24", kind="repaired"),
               dict(base, id="repair/revision/1", kind="revised",
                    previous_repair_date="2024-09-24", repair_date=None),
               dict(base, id="repair/revision/2", kind="revised",
                    previous_repair_date="2024-09-25", repair_date="2024-09-24"),
               dict(base, id="repair/reinstated/3", kind="repaired", reinstated=True)]
    monkeypatch.setattr(sender, "read_rounds", lambda data_dir: {"pending": records})
    monkeypatch.setattr(sender, "acknowledge", lambda *args: None)
    assert sender.dispatch(tmp_path) and sender.dispatch(tmp_path)
    assert len(messages) == 4 and messages[1][0] == messages[2][0] == "[价格修复] 正式收盘订正"
    assert "已撤销" in messages[1][1]
    assert messages[3][0] == "[价格修复] 价格修复重新确认" and "撤销" in messages[3][1]
    recent = read_delivery_status(tmp_path)["recent"]
    assert "repair_detail" not in recent[0] and "repair_detail" not in recent[-1]
    detail = recent[1]["repair_detail"]
    assert all(day in detail for day in ("2024-09-24", "2024-09-25", "2024-09-18"))


def test_bad_config_is_repaired_without_resending_desktop(tmp_path, messages, monkeypatch):
    from cn_panic.delivery_channels import configured_channels
    from scripts import notify_mobile
    import yaml
    monkeypatch.setattr(sender, "configured_channels", configured_channels)
    observe(tmp_path, "2026-11-24", stampede=engine("WARNING"))
    def broken():
        raise yaml.YAMLError("fixture")
    monkeypatch.setattr(notify_mobile, "load_notify_config", broken)
    assert not sender.dispatch(tmp_path) and len(messages) == 1
    first = read_delivery_status(tmp_path)["outstanding"][0]["channels"]
    assert [(c["name"],c["status"]) for c in first] == [("desktop","submitted"), ("mobile_config","retry")]
    monkeypatch.setattr(notify_mobile, "load_notify_config", lambda: {"bark_url":"fixture", "tg_token":"",
                                                                  "tg_chat_id":"", "feishu_webhook":""})
    assert sender.dispatch(tmp_path) and len(messages) == 2
    channels = read_delivery_status(tmp_path)["recent"][0]["channels"]
    assert [(c["name"],c["attempts"],c["status"]) for c in channels] == [
        ("desktop",1,"submitted"), ("bark",1,"submitted")]
