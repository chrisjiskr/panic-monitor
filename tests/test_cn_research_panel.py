"""The A-share dashboard compares verified signal dates using official session closes."""
import csv
import gzip
from datetime import date

import pytest

from cn_panic.confirmation import session_dates
from cn_panic.research_panel import ARCHIVE, FILES, read_research_panel


def save_csv(path, fields, rows):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "wt", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def kit(tmp_path):
    days = [d.isoformat() for d in session_dates(date(2024, 1, 2), date(2024, 5, 15))[:70]]
    quotes = [{"date": day, "hs300": p, "zz1000": 90} for day, p in
              zip(days, [100, 97, 88, 92, 108, 102] + [101] * (len(days) - 6))]
    prices, events, windows = (tmp_path / name for name in FILES)
    save_csv(prices, ("date", "hs300", "zz1000"), quotes)
    save_csv(events, ("engine", "date", "round_start", "kind", "stages"), [
        {"engine":"stampede", "date":days[0], "round_start":days[0], "kind":"PANIC", "stages":"PANIC,progress80"},
        {"engine":"stampede", "date":days[0], "round_start":days[0], "kind":"confirmed", "stages":"confirmed"},
        {"engine":"stampede", "date":days[3], "round_start":days[0], "kind":"EXTREME", "stages":"EXTREME"},
        {"engine":"repair", "date":days[5], "round_start":days[0], "kind":"repaired", "stages":""}])
    save_csv(windows, ("trigger_date", "round_start", "repair_date"), [
        {"trigger_date":days[0], "round_start":days[0], "repair_date":days[5]},
        {"trigger_date":days[3], "round_start":days[0], "repair_date":days[5]}])
    return tmp_path, days, quotes


def test_one_entry_per_round_and_joint_repair_date(kit):
    folder, days, _ = kit
    panel = read_research_panel(days[-1], directory=folder)
    groups = panel["groups"]
    event, = groups["stampede"]["events"]
    assert event["date"] == days[0]
    assert event["outcomes"]["hs300"]["5"] == {"return_pct": 2.0, "adverse_pct": -12.0, "up": True, "end_date": days[5]}
    assert event["coverage"]["zz1000"]["5"] == "complete"
    assert event["paths"]["hs300"][:6] == [0, -3, -12, -8, 8, 2]
    assert len(event["paths"]["hs300"]) == 61
    assert groups["stampede"]["stats"]["zz1000"]["20"] == {
        "n":1,"win_rate_pct":0.0,"median_return_pct":0.0,"median_adverse_pct":0.0}
    assert [w["date"] for w in groups["despair"]["events"]] == [days[3], days[0]]
    fixed, = groups["repair"]["events"]
    assert fixed["trigger_dates"] == [days[0], days[3]]
    assert panel["baseline"]["hs300"]["5"]["n"] == len(days) - 5
    assert panel["baseline"]["hs300"]["60"]["n"] == len(days) - 60


def test_cutoff_hides_future_events_and_short_paths(kit):
    folder, days, _ = kit
    panel = read_research_panel(days[4], directory=folder)
    assert panel["through_date"] == days[4] and panel["as_of"] == days[4]
    assert panel["groups"]["repair"]["events"] == []
    recent = panel["groups"]["despair"]["events"][0]
    assert recent["date"] == days[3] and recent["paths"]["hs300"] == [0.0, 17.391]
    assert recent["coverage"]["hs300"]["5"] == "immature"
    assert recent["outcomes"]["hs300"]["5"] is None
    assert panel["baseline"]["hs300"]["5"]["n"] == 0
    none = read_research_panel("2023-12-29", directory=folder)
    assert none["start_date"] is None and none["through_date"] is None
    assert not any(g["events"] for g in none["groups"].values())


def test_missing_sessions_do_not_slide_the_horizon_or_invent_prices(kit):
    folder, days, quotes = kit
    path = folder / FILES[0]
    save_csv(path, ("date", "hs300", "zz1000"), [r for r in quotes if r["date"] != days[2]])
    d = read_research_panel(days[-1], directory=folder)
    e = d["groups"]["stampede"]["events"][0]
    assert e["paths"]["hs300"][2] is None
    assert e["outcomes"]["hs300"]["5"] is None and e["coverage"]["hs300"]["5"] == "missing"
    assert d["baseline"]["hs300"]["5"]["n"] == len(days) - 5 - 3
    quotes[2]["hs300"] = "nan"
    save_csv(path, ("date", "hs300", "zz1000"), quotes)
    d = read_research_panel(days[-1], directory=folder)
    assert d["groups"]["stampede"]["stats"]["hs300"]["5"]["n"] == 0
    assert d["groups"]["stampede"]["stats"]["zz1000"]["5"]["n"] == 1


def test_small_gain_keeps_direction_before_rounding(kit):
    folder, days, quotes = kit
    quotes[5]["hs300"] = 100.0001
    save_csv(folder / FILES[0], ("date", "hs300", "zz1000"), quotes)
    group = read_research_panel(days[-1], directory=folder)["groups"]["stampede"]
    outcome = group["events"][0]["outcomes"]["hs300"]["5"]
    assert outcome["return_pct"] == 0.0 and outcome["up"] is True
    assert group["stats"]["hs300"]["5"]["win_rate_pct"] == 100


def test_missing_and_conflicting_archives_are_isolated(kit):
    folder, days, _ = kit
    (folder / FILES[1]).unlink()
    assert read_research_panel(days[-1], directory=folder) == {"unavailable": True}
    save_csv(folder / FILES[1], ("engine", "date", "round_start", "kind", "stages"), [])
    assert read_research_panel(days[-1], directory=folder) == {"unavailable": True}


def test_verified_snapshot_counts_frozen_observations():
    panel = read_research_panel(date(2026, 11, 25), directory=ARCHIVE)
    assert panel["start_date"] == "2018-01-02" and panel["through_date"] == "2026-11-25"
    groups = panel["groups"]
    assert {k: len(g["events"]) for k, g in groups.items()} == {"stampede":9, "despair":11, "repair":7}
    assert groups["despair"]["stats"]["hs300"]["20"]["n"] == 10
    assert groups["despair"]["stats"]["hs300"]["20"]["median_return_pct"] == -4.205
    assert groups["repair"]["stats"]["hs300"]["20"]["median_return_pct"] == 2.755
    assert groups["repair"]["stats"]["hs300"]["20"]["median_adverse_pct"] == -0.889
    assert groups["repair"]["stats"]["hs300"]["20"]["win_rate_pct"] == 71.429
    shared = next(r for r in groups["repair"]["events"] if r["date"] == "2024-09-24")
    assert shared["trigger_dates"] == ["2024-08-14", "2024-09-18"]
