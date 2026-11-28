import csv
from datetime import datetime
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from cn_panic import web_dashboard as web

DAY = "2026-11-26"
NOW = datetime.fromisoformat(DAY + "T10:30:30+08:00")


def write_rows(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=dict.fromkeys(key for row in rows for key in row))
        writer.writeheader()
        writer.writerows(rows)


def minute(**updates):
    return dict({
        "ts_cn": DAY + " 10:30:12", "market_date": DAY,
        "stampede_score": 72, "stampede_level": "EXTREME", "panic_confidence": 100,
        "despair_score": 90, "despair_level": "EXTREME", "despair_confidence": 85,
        "stampede_valid": True, "despair_valid": True, "rv20": 30, "qvix": "",
        "hs300_dd": -.30, "zz1000_dd": -.38, "vol_drought_pctile": 5, "erp": "",
    }, **updates)


def test_recorded_level_real_filters_and_history(tmp_path):
    records = [dict(date=d, total=96, despair_total=92, stampede_valid=True, despair_valid=True)
               for d in ("2026-11-24", "2026-11-25")]
    write_rows(tmp_path / "cn_scores.csv", records)
    write_rows(tmp_path / "cn_intraday_scores.csv", [
        minute(ts_cn="2026-11-25 14:30:00", market_date="2026-11-25"),
        minute(ts_cn=DAY + " 10:29:01", stampede_score=0, stampede_valid=False, qvix=20.7), minute(),
    ])
    payload = web.get_cn_dashboard(tmp_path, NOW)
    json.dumps(payload, allow_nan=False)
    assert payload["freshness"]["state"] == "live"
    a, b = payload["engines"]["stampede"], payload["engines"]["despair"]
    assert a["level"] == "EXTREME" and a["score"] == 72  # stored hysteresis level, not a threshold reclassification
    assert a["all_pass"] and a["progress"] == 100 and payload["vol_source"] == "RV20"
    assert not b["all_pass"] and b["progress"] == 85
    assert next(c for c in b["conditions"] if c["key"] == "erp")["status"] == "unknown"
    assert len(payload["history"]["daily"]) == 2 and len(payload["history"]["intraday"]) == 2
    assert payload["history"]["intraday"][0]["stampede"] is None
    assert [p["vol_source"] for p in payload["history"]["intraday"]] == ["QVIX", "RV20"]
    assert next(f for f in payload["factors"] if f["key"] == "zz1000_dd")["value_text"] == "-38.00%"


def test_daily_chart_breaks_only_across_missing_trading_sessions(tmp_path):
    write_rows(tmp_path / "cn_scores.csv", [dict(date=d, total=80, stampede_valid=True)
                                             for d in ("2026-09-30", "2026-10-08", "2026-10-12")])
    daily = web.get_cn_dashboard(tmp_path, NOW)["history"]["daily"]
    assert [p["break_before"] for p in daily] == [False, False, True]


def test_engine_outage_does_not_fill_from_valid_daily_or_prior_minute(tmp_path):
    write_rows(tmp_path / "cn_scores.csv", [dict(date=DAY, total=88, despair_total=92,
                                                 stampede_valid=True, despair_valid=True)])
    write_rows(tmp_path / "cn_intraday_scores.csv", [minute(ts_cn=DAY + " 10:29:01"),
                                                      minute(stampede_valid=False, stampede_score=0)])
    data = web.get_cn_dashboard(tmp_path, NOW)
    assert data["engines"]["stampede"]["level"] == "UNKNOWN"
    assert data["engines"]["stampede"]["score"] is None
    assert data["engines"]["stampede"]["progress"] is None
    assert data["engines"]["despair"]["score"] == 90
    assert all(c["status"] == "unknown" for c in data["engines"]["stampede"]["conditions"])
    assert data["freshness"]["label"] == "部分数据缺失"


def test_old_single_engine_schema_and_incomplete_line(tmp_path):
    p = tmp_path / "cn_intraday_scores.csv"
    write_rows(p, [dict(market_date=DAY, ts_cn=DAY + " 10:28:00", total=65, level="PANIC", degraded=False,
                        rv20=28, zz1000_dd=-.3, panic_confidence=80)])
    with p.open("ab") as f:
        f.write(b"2026-11-26,2026-11-26 10:30:15,99,EXTREME,False,55,-.5,100")
    d = web.get_cn_dashboard(tmp_path, NOW)
    assert d["as_of"].endswith("10:28:00")
    assert d["engines"]["stampede"]["score"] == 65 and d["engines"]["despair"]["score"] is None


def test_missing_files_and_bounded_alert_summary(tmp_path):
    base = web.get_cn_dashboard(tmp_path, NOW)
    assert base["as_of"] is None and base["freshness"]["state"] == "empty"
    assert base["downloads"]["excel"] is None and base["last_alert"] is None
    (tmp_path / "cn_launchd.log.1").write_text(
        "[2026-11-26 09:30:56] NOTIFY: [急跌踩踏] 83.0% 恐慌确认 · note | token=private\n")
    (tmp_path / "cn_launchd.log").write_text(
        "[2026-11-26 09:32:00] heartbeat only\n"
        "[2026-11-27 09:32:01] NOTIFY: [地量绝望] 深度磨底观察 | later\n")
    summary = web.get_cn_dashboard(tmp_path, NOW)["last_alert"]
    assert summary == {"time": DAY + " 09:30:56", "label": "急跌踩踏 · 条件进度提醒"}


@pytest.mark.parametrize(("when", "sample", "session", "freshness"), [
    ("2026-11-26 10:30", "2026-11-26 10:01", "trading", "stale"),
    ("2026-11-26 12:30", "2026-11-26 11:29", "break", "recorded"),
    ("2026-11-26 15:30", "2026-11-26 10:01", "closed", "stale"),
    ("2026-11-28 12:30", "2026-11-27 15:00", "closed", "recorded"),
    ("2026-10-02 12:30", "2026-09-30 15:00", "closed", "recorded"),
    ("2099-10-02 12:30", "2026-09-30 15:00", "calendar_unknown", "calendar_unknown"),
])
def test_session_freshness(when, sample, session, freshness):
    s, f = web._session_info(datetime.fromisoformat(when).replace(tzinfo=web.CN_TZ), sample, 2, 1)
    assert (s["state"], f["state"]) == (session, freshness)


def test_http_routes_are_market_scoped_read_only(tmp_path, monkeypatch):
    from scripts import web_server as server
    from cn_panic import analog_panel, market_panel, research_panel
    (tmp_path / "cn.html").write_text("CN PAGE")
    (tmp_path / "index.html").write_text("US PAGE")
    cn_book = tmp_path / "cn_panic_monitor.xlsx"
    cn_book.write_bytes(b"CN WORKBOOK")
    (tmp_path / "panic_monitor.xlsx").write_bytes(b"US WORKBOOK")
    monkeypatch.setattr(server, "WEB_DIR", tmp_path)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(web, "workbook_path", lambda: cn_book)
    monkeypatch.setattr(web, "get_cn_dashboard", lambda: {"market": "CN"})
    monkeypatch.setattr(market_panel, "get_market_panel", lambda directory, now: {"points": [], "as_of": None})
    monkeypatch.setattr(analog_panel, "get_cn_analogs", lambda directory: {"matches": []})
    monkeypatch.setattr(research_panel, "read_research_panel", lambda: {"groups": {}})
    monkeypatch.setattr(server, "trigger_live_refresh", lambda *a, **k: pytest.fail("unrequested scan"))
    with ThreadingHTTPServer(("127.0.0.1", 0), server.PanicDashboardHandler) as local:
        thread = Thread(target=local.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{local.server_port}"
        try:
            for route, expected in (("/", b"US PAGE"), ("/cn/", b"CN PAGE"),
                                    ("/api/cn/download/excel", b"CN WORKBOOK"), ("/api/download/excel", b"US WORKBOOK")):
                assert urlopen(base + route).read() == expected
            assert json.load(urlopen(base + "/api/cn/dashboard")) == {"market": "CN"}
            assert json.load(urlopen(base + "/api/cn/market")) == {"points": [], "as_of": None}
            assert json.load(urlopen(base + "/api/cn/analogs")) == {"matches": []}
            assert json.load(urlopen(base + "/api/cn/research")) == {"groups": {}}
            with pytest.raises(HTTPError) as denied:
                urlopen(Request(base + "/api/cn/refresh", method="POST"))
            assert denied.value.code == 404
        finally:
            local.shutdown()
            thread.join()


def test_all_open_watches_and_latest_completed_are_exposed(tmp_path, monkeypatch):
    (tmp_path / "cn_rounds.json").write_text("{}")
    old = dict(trigger_date="2023-04-05", status="expired", checked_through="2023-06-02")
    newer = dict(trigger_date="2025-05-23", status="repaired", repair_date="2025-06-05")
    incomplete = dict(trigger_date="2025-12-01", status="expired", data_pending=True)
    first = dict(trigger_date="2026-09-29", status="watching", elapsed_sessions=36)
    last = dict(trigger_date="2026-11-16", status="watching", elapsed_sessions=7)
    state = {"engines": {}, "repair": last, "watches": [last, old, first, incomplete, newer], "pending": ["internal"]}
    monkeypatch.setattr(web, "read_rounds", lambda _: state)
    payload = web.get_cn_dashboard(tmp_path, NOW)
    assert payload["rounds"]["watches"] == [incomplete, first, last]
    assert payload["rounds"]["repair"] == last
    assert payload["rounds"]["last_completed_watch"] == newer
    assert "pending" not in payload["rounds"]


def test_legacy_rounds_without_window_list_keep_latest():
    state = {"engines": {}, "repair": {"status": "watching", "trigger_date": DAY}, "pending": []}
    assert web._rounds_payload(state) == {"engines": {}, "repair": state["repair"]}


def test_delivery_status_is_read_only_and_outage_is_isolated(tmp_path, monkeypatch):
    before = set(tmp_path.iterdir())
    payload = web.get_cn_dashboard(tmp_path, NOW)
    assert payload["delivery"]["recent"] == []
    assert payload["delivery"]["outstanding"] == []
    assert set(tmp_path.iterdir()) == before

    def unavailable(_):
        raise web.sqlite3.OperationalError("unavailable")
    monkeypatch.setattr(web, "read_delivery_status", unavailable)
    payload = web.get_cn_dashboard(tmp_path, NOW)
    assert payload["delivery"] == {"unavailable": True}
    assert payload["market"] == "CN"


def test_dashboard_exposes_unknown_channel_even_if_later_event_succeeded(tmp_path):
    from contextlib import closing
    from cn_panic.delivery_store import connect

    with closing(connect(tmp_path)) as db, db:
        for key, day in (("old", "2026-11-24"), ("new", "2026-11-25")):
            db.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?)",
                       (key, "repair", "repaired", day, day, "修复", "private payload", 0, day))
        db.executemany("INSERT INTO channels (message_id, name, status, updated_at) VALUES (?,?,?,?)",
                       [("old", "desktop", "submitted", DAY), ("old", "bark", "unknown", DAY),
                        ("new", "desktop", "submitted", DAY)])
    delivery = web.get_cn_dashboard(tmp_path, NOW)["delivery"]
    assert delivery["unknown_count"] == 1
    assert delivery["recent"][0]["id"] == "new"
    original, = delivery["outstanding"]
    assert original["id"] == "old"
    assert {c["name"]: c["status"] for c in original["channels"]} == {"desktop": "submitted", "bark": "unknown"}
    assert "private payload" not in json.dumps(delivery)


def test_live_factor_contributions_reproduce_capped_score_and_missing_input(tmp_path):
    write_rows(tmp_path / "cn_intraday_scores.csv", [
        minute(stampede_score=51.8, despair_score=60, hs300_dd=-.2287, zz1000_dd=-.3756,
               erp=6.14, rv20=14.36, sse_pcr=.8874, im_basis_ann_pct=-14.47, vol_drought_pctile=32.3)
    ])
    contributions = web.get_cn_dashboard(tmp_path, NOW)["contributions"]
    acute = {r["key"]: r["points"] for r in contributions["stampede"]["factors"]}
    assert acute["qvix"] == 0 and acute["new_low_pct"] is None
    assert max((v, k) for k, v in acute.items() if v is not None) == (24.17, "zz1000_dd")
    b = contributions["despair"]
    assert sum(r["points"] for r in b["factors"]) > b["total"] == 60 and b["cap_reason"]


def test_live_factor_breakdown_requires_reproducible_archived_score(tmp_path):
    write_rows(tmp_path / "cn_intraday_scores.csv", [minute(stampede_score=1)])
    result = web.get_cn_dashboard(tmp_path, NOW)
    assert result["engines"]["stampede"]["score"] == 1
    assert "unavailable" in result["contributions"]["stampede"]
