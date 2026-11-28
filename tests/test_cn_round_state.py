"""风险轮次、收盘观察窗与持久通知的回归测试。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from cn_panic.confirmation import session_dates
from cn_panic.rounds import acknowledge, read_rounds, update_rounds

DAYS = [d.isoformat() for d in session_dates(date(2024, 1, 1), date(2024, 8, 30))]


def observation(n, engine="despair", level="WARNING", final=True, silent=False, **fields):
    return {"date": DAYS[n], "final": final, "silent": silent,
            engine: {"valid": True, "level": level, "confirmed": False, **fields}}


def prices(higher=(), hs_only=()):
    return {d: {"hs300": 110. if i in higher or i in hs_only else 100.,
                "zz1000": 110. if i in higher else 100.} for i, d in enumerate(DAYS)}


def test_downgrades_restarts_and_rearms_only_after_complete_quiet_sessions(tmp_path):
    initial = update_rounds(tmp_path, [observation(30, "stampede", final=False)])
    assert [v["kind"] for v in initial["pending"]] == ["WARNING"]
    acknowledge(tmp_path, [initial["pending"][0]["id"]])
    for level in ["CALM", "WARNING", "PANIC", "WARNING", "PANIC", "EXTREME", "CALM"]:
        update_rounds(tmp_path, [observation(30, "stampede", level, final=False)])
    state = update_rounds(tmp_path, [observation(30, "stampede", "CALM")])
    assert [e["kind"] for e in state["pending"]] == ["PANIC", "EXTREME"]
    assert state["engines"]["stampede"]["quiet_days"] == 0
    update_rounds(tmp_path, [observation(i, "stampede", "CALM") for i in range(31, 38)])
    update_rounds(tmp_path, [observation(38, "stampede", "UNKNOWN", valid=False)])
    state = update_rounds(tmp_path, [observation(i, "stampede", "CALM") for i in range(39, 48)])
    assert state["engines"]["stampede"]["quiet_days"] == 9
    state = update_rounds(tmp_path, [observation(48, "stampede", "CALM")])
    assert not state["engines"]["stampede"]["active"]
    state = update_rounds(tmp_path, [observation(49, "stampede")])
    assert state["pending"][-1]["kind"] == "WARNING"
    assert state["engines"]["stampede"]["start_date"] == DAYS[49]


def test_simultaneous_stages_and_progress_only_once(tmp_path):
    row = observation(30, "stampede", "EXTREME", final=False, progress80=True, confirmed=True)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: update_rounds(tmp_path, [row]), range(10)))
    events = read_rounds(tmp_path)["pending"]
    assert len(events) == 1 and events[0]["kind"] == "confirmed"
    assert set(events[0]["stages"]) == {"EXTREME", "confirmed", "progress80"}
    acknowledge(tmp_path, [e["id"] for e in events])
    assert not update_rounds(tmp_path, [row])["pending"]
    rows = [observation(31, "stampede", "WARNING", final=False, progress80=True)]
    assert not update_rounds(tmp_path, rows)["pending"]


def test_intraday_confirmation_alone_does_not_arm_or_count_quiet(tmp_path):
    rows = [observation(30, "despair", "PANIC", final=False, confirmed=True),
            observation(30, "despair", "PANIC", confirmed=True, watch_confirmed=False)]
    state = update_rounds(tmp_path, rows)
    assert state["engines"]["despair"]["confirmed_date"] == DAYS[30]
    assert state["repair"]["status"] == "idle"
    state = update_rounds(tmp_path, [observation(31, confirmed=True, watch_confirmed=None)])
    assert state["repair"]["status"] == "idle"
    state = update_rounds(tmp_path, [observation(31, confirmed=True, watch_confirmed=True)])
    assert state["repair"]["trigger_date"] == DAYS[31]


def test_shared_repair_after_two_watch_starts_within_one_risk_episode(tmp_path):
    rows = [observation(30, confirmed=True)]
    rows.extend(observation(n) for n in range(31, 41))
    rows.append(observation(41, confirmed=True))
    state = update_rounds(tmp_path, rows, prices(higher=(41, 42, 45), hs_only=(43,)),
                          close_asof=DAYS[46])
    # A crossing on the second anchor itself is ineligible for that second window.
    assert state["repair"]["trigger_date"] == DAYS[41]
    assert state["repair"]["repair_date"] == DAYS[45]
    assert [e["date"] for e in state["pending"] if e["kind"] == "repaired"] == [DAYS[41], DAYS[45]]
    second = tmp_path / "shared"
    state = update_rounds(second, rows, prices(higher=(45,)), close_asof=DAYS[46])
    repairs = [e for e in state["pending"] if e["kind"] == "repaired"]
    assert len(repairs) == 1 and repairs[0]["date"] == DAYS[45]
    acknowledge(second, [e["id"] for e in repairs])
    assert not [e for e in update_rounds(second, rows, prices(higher=(45,)), close_asof=DAYS[46])["pending"]
                if e["kind"] == "repaired"]


def test_gap_waits_for_prices_and_only_accepts_window_including_40(tmp_path):
    obs = [observation(30, confirmed=True, silent=True)]
    quote = prices(higher=(70, 72))
    bad = {k:v for k,v in quote.items() if k != DAYS[40]}
    state = update_rounds(tmp_path, obs, bad, close_asof=DAYS[45])
    assert state["repair"]["checked_through"] == DAYS[39]
    assert state["repair"]["data_pending"] and not state["pending"]
    state = update_rounds(tmp_path, [], quote, close_asof=DAYS[72])
    assert state["repair"]["repair_date"] == DAYS[70]
    assert state["repair"]["elapsed_sessions"] == 40
    other = update_rounds(tmp_path / "after", obs, prices(higher=(71,)), close_asof=DAYS[71])
    assert other["repair"]["status"] == "expired"
    assert not other["pending"]


def test_existing_above_ma_is_not_a_cross_and_backfill_is_quiet(tmp_path):
    # Both above MA20 on the anchor + next day, then a new cross at day 35.
    obs = [observation(30, confirmed=True, silent=True)]
    quote = prices(higher=(30, 31, 35))
    state = update_rounds(tmp_path, obs, quote, close_asof=DAYS[31])
    assert state["repair"]["status"] == "watching"
    state = update_rounds(tmp_path, [], quote, close_asof=DAYS[35], silent_before=DAYS[36])
    assert state["repair"]["repair_date"] == DAYS[35]
    assert not state["pending"]


def test_eod_can_confirm_after_a_valid_closing_spot_without_double_count(tmp_path):
    update_rounds(tmp_path, [observation(30, "despair", "PANIC", watch_confirmed=None)])
    state = update_rounds(tmp_path, [observation(30, "despair", "PANIC", confirmed=True)])
    assert state["engines"]["despair"]["confirmed_date"] == DAYS[30]
    assert state["repair"]["trigger_date"] == DAYS[30]
    assert [e["kind"] for e in state["pending"]] == ["PANIC", "confirmed"]
    for i in range(31,41):
        row = observation(i, "despair", "CALM")
        update_rounds(tmp_path, [row,row])
    assert not read_rounds(tmp_path)["engines"]["despair"]["active"]
    state = update_rounds(tmp_path, [observation(40,"despair","PANIC")])
    assert state["engines"]["despair"]["start_date"] == DAYS[30]
    assert [e["kind"] for e in state["pending"]] == ["PANIC", "confirmed"]


def test_both_watches_visible_and_a_delayed_anchor_joins_same_cross(tmp_path):
    # A missing anchor cannot be treated as 10 quiet days or block a later independently proven reset.
    rows = [observation(i) for i in range(20, 60)]
    rows[10]["despair"]["valid"] = False
    rows[10]["despair"]["watch_confirmed"] = None
    for i in [34, 50]:
        rows[i-20]["despair"]["confirmed"] = True
    data = prices(higher=(55,))
    state = update_rounds(tmp_path, rows, data, close_asof=DAYS[59])
    assert [w["trigger_date"] for w in state["watches"]] == [DAYS[50]]
    acknowledge(tmp_path, [e["id"] for e in state["pending"]])
    state = update_rounds(tmp_path, [observation(30,confirmed=True)], data, close_asof=DAYS[59])
    assert [(w["trigger_date"],w["repair_date"]) for w in state["watches"]] == [
        (DAYS[30], DAYS[55]), (DAYS[50], DAYS[55])]
    assert not [e for e in state["pending"] if e["engine"]=="repair"]


def test_official_revision_updates_finished_window_and_notifies_once(tmp_path):
    row = observation(30, confirmed=True)
    old = prices(higher=(34,38))
    state = update_rounds(tmp_path,[row],old,close_asof=DAYS[45])
    assert state['repair']['repair_date'] == DAYS[34]
    acknowledge(tmp_path,[e['id'] for e in state['pending']])
    delta = {DAYS[34]:{'hs300':90,'zz1000':90}}
    fixed = update_rounds(tmp_path, [], delta, close_asof=DAYS[45])
    # Day 35's normal closes now exceed the corrected (lower) MA20.
    assert fixed['repair']['repair_date']==DAYS[35]
    assert [(e['kind'], e['previous_repair_date'],e['repair_date']) for e in fixed['pending']]==[
        ('revised',DAYS[34],DAYS[35])]
    acknowledge(tmp_path,[e['id'] for e in fixed['pending']])
    assert not update_rounds(tmp_path, [], delta, close_asof=DAYS[45])['pending']


def test_final_adjustment_after_already_ended_quiet_period_starts_new_round(tmp_path):
    rows=[observation(0,'stampede','PANIC')]+[observation(i,'stampede','CALM') for i in range(1,13)]
    update_rounds(tmp_path,rows)
    state=update_rounds(tmp_path,[observation(12,'stampede','WARNING')])
    assert state['engines']['stampede']['start_date']==DAYS[12]


def test_shared_repair_cancel_and_reinstate_survives_delivery_dedup(tmp_path, monkeypatch):
    from cn_panic import notify_rounds as sender

    submitted = []
    monkeypatch.setattr(sender, "configured_channels", lambda: {"desktop": None})
    def submit(channel, target, title, body, urgent, *, event_id):
        submitted.append(event_id)
        return "submitted", "模拟送达"
    monkeypatch.setattr(sender, "submit_channel", submit)

    rows = [observation(i, silent=True, confirmed=i in (30, 41)) for i in range(30, 42)]
    state = update_rounds(tmp_path, rows, prices(higher=(45,)), close_asof=DAYS[46])
    assert [w["repair_date"] for w in state["watches"]] == [DAYS[45], DAYS[45]]
    assert sender.dispatch(tmp_path)
    assert submitted == [f"repair/{DAYS[45]}"]

    for cycle in range(2):
        for higher, kind, expected in [((), "revised", None), ((45,), "repaired", DAYS[45])]:
            close = {DAYS[45]: prices(higher=higher)[DAYS[45]]}
            state = update_rounds(tmp_path, closes=close, close_asof=DAYS[46])
            assert [w["repair_date"] for w in state["watches"]] == [expected, expected]
            assert [e["kind"] for e in state["pending"]] == [kind]
            if kind == "repaired":
                assert state["pending"][0]["reinstated"]
            assert sender.dispatch(tmp_path)
            assert not update_rounds(tmp_path, closes=close, close_asof=DAYS[46])["pending"]
            assert sender.dispatch(tmp_path)
        assert len(submitted) == 3 + 2 * cycle
    assert len(set(submitted)) == 5


def test_older_asof_corrects_already_checked_prices(tmp_path):
    row = observation(30, silent=True, confirmed=True)
    state = update_rounds(tmp_path, [row], prices(higher=(34, 38)), close_asof=DAYS[45])
    acknowledge(tmp_path, [e["id"] for e in state["pending"]])
    delta = {DAYS[34]: {"hs300": 100., "zz1000": 100.}}
    updated = update_rounds(tmp_path, closes=delta, close_asof=DAYS[34])
    assert updated["repair"]["repair_date"] == DAYS[38]
    assert updated["repair"]["last_asof"] == DAYS[45]
    assert updated["pending"][0]["date"] == DAYS[45]
    assert [(e["previous_repair_date"], e["repair_date"]) for e in updated["pending"]] == [(DAYS[34], DAYS[38])]
    acknowledge(tmp_path, [e["id"] for e in updated["pending"]])
    assert not update_rounds(tmp_path, closes=delta, close_asof=DAYS[45])["pending"]


def test_unannounced_seed_does_not_send_a_cancellation(tmp_path):
    before = DAYS[45]
    state = update_rounds(tmp_path, [observation(30, silent=True, confirmed=True)],
                          prices(higher=(34,)), close_asof=before, silent_before=before)
    assert state["repair"]["repair_date"] == DAYS[34] and not state["pending"]
    assert not update_rounds(tmp_path, closes=prices(higher=(34,)), close_asof=DAYS[46])["pending"]
    corrected = update_rounds(tmp_path, closes=prices(), close_asof=DAYS[46])
    assert corrected["repair"]["repair_date"] is None and not corrected["pending"]


def test_incomplete_legacy_repair_is_rechecked_after_close_history_arrives(tmp_path):
    import json
    row = observation(30, silent=True, confirmed=True)
    initial = update_rounds(tmp_path, [row], prices(higher=(34, 38)), close_asof=DAYS[45])
    acknowledge(tmp_path, [e["id"] for e in initial["pending"]])
    path = tmp_path / "cn_rounds.json"
    legacy = json.loads(path.read_text())
    legacy["version"] = 1
    (tmp_path / "cn_round_notifications.jsonl").write_text(json.dumps({
        "date": DAYS[34], "engine": "repair", "kind": "repaired"
    }) + "\n")
    del legacy["window_closes"]
    path.write_text(json.dumps(legacy))
    corrected = prices(higher=(38,))
    waiting = update_rounds(tmp_path, closes={DAYS[34]: corrected[DAYS[34]]}, close_asof=DAYS[45])
    assert waiting["repair"]["data_pending"]
    assert waiting["repair"]["repair_date"] == DAYS[34] and not waiting["pending"]
    fixed = update_rounds(tmp_path, closes=corrected, close_asof=DAYS[45])
    assert not fixed["repair"]["data_pending"] and fixed["repair"]["repair_date"] == DAYS[38]
    assert [e["kind"] for e in fixed["pending"]] == ["revised"]

def test_v1_mixed_silent_receipts_pending_and_inflight_migrate_once(tmp_path):
    import json
    root = read_rounds(tmp_path)
    template = root["repair"]
    days = DAYS[32:36]
    root.update(version=1, watches=[dict(template, trigger_date=DAYS[i], status="repaired", repair_date=d)
                                    for i, d in enumerate(days)])
    root["pending"] = [{"id": f"repair/{days[2]}", "engine": "repair", "kind": "repaired", "date": days[2]}]
    root["watch_gate"] = {"last_valid": days[-1], "active": True, "quiet_days": 0}
    (tmp_path / "cn_rounds.json").write_text(json.dumps(root))
    # An unrelated risk receipt for the silent historical repair is intentional.
    receipts = [{"date": days[0], "engine": "despair", "kind": "confirmed"},
                {"date": days[1], "engine": "repair", "kind": "repaired"}]
    (tmp_path / "cn_round_notifications.jsonl").write_text("\n".join(map(json.dumps, receipts)) + '\n{"')
    marker = tmp_path / ".cn_notification_inflight.json"
    marker.write_text(json.dumps([f"repair/{days[3]}", f"despair/{days[0]}/PANIC"]))
    # Even an empty ACK must commit the migration before the legacy marker can disappear.
    acknowledge(tmp_path, [])
    marker.unlink()
    state = json.loads((tmp_path / "cn_rounds.json").read_text())
    assert state["version"] == 2
    assert state["announced_repairs"] == state["published_repair_dates"] == list(days[1:])
    assert [w["repair_date"] for w in read_rounds(tmp_path)["watches"]] == list(days)
