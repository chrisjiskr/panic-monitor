"""Point-in-time ranking, episode separation and repair attribution on the verified CN archive."""
import csv
import gzip
import json
from datetime import datetime

import numpy as np
import pytest

from cn_panic import analog_panel as panel

NOW = datetime(2026, 11, 26, 8)
RAW = dict(hs300_dd=-.23, zz1000_dd=-.38, rv20=14.36, vol_drought_pctile=32.3, erp=6.16)


def archive():
    return panel._archive(panel.ARCHIVE, panel._source_version(panel.ARCHIVE))


def test_reproduce_both_rankings_and_every_drawdown_independently(tmp_path):
    payload = panel.get_cn_analogs(tmp_path, NOW)
    assert payload["default"] == "watch" and payload["reference"]["kind"] == "close"
    assert payload["current_rounds"] == ["2026-09-15"]
    verify_rankings(payload)


def verify_rankings(payload):
    with gzip.open(panel.ARCHIVE / panel.FILES[0], "rt", encoding="utf-8-sig") as stream:
        bars = list(csv.DictReader(stream))
    with (panel.ARCHIVE / panel.FILES[2]).open(encoding="utf-8-sig") as stream:
        watches = list(csv.DictReader(stream))
    cal = [b["date"] for b in bars]
    def factors(row):
        return [(float(row[a]) / float(row[a + "_peak"]) - 1) * 100 for a in panel.ASSETS] + [
            float(row['rv20']), float(row['vol_drought_pctile']),
            round(100 / float(row['hs300_pe']) - float(row['cn10y']), 2)]
    elig, matrix = [], []
    for i,b in enumerate(bars):
        if b["date"] >= payload["current_rounds"][0] or i + 40 >= np.searchsorted(cal, payload["reference"]["date"]):
            break
        try:
            values = factors(b)
        except (ValueError, ZeroDivisionError):
            continue
        if np.isfinite(values).all():
            elig.append(i)
            matrix.append(values)
    matrix = np.array(matrix)
    delta = (matrix - payload["reference"]["values"]) / matrix.std(axis=0)
    distances = np.sqrt((delta ** 2 * np.array([1,1,2,2,2]) / 8).sum(axis=1))
    repairs = sorted({w["repair_date"] for w in watches if w["repair_date"]})
    for mode in ("watch", "all"):
        picked, seen, eligible_rounds, n = [], set(), set(), 0
        for j in np.argsort(distances):
            i = elig[j]
            open_watches = [w for w in watches if w["trigger_date"] <= cal[i] and
                            i < cal.index(w["trigger_date"]) + 40 and
                            (not w["repair_date"] or cal[i] < w["repair_date"])]
            if mode == "watch" and not open_watches:
                continue
            n += 1
            rounds = {w["round_start"] for w in open_watches}
            eligible_rounds.update(rounds)
            if len(picked) >= 5 or seen & rounds or any(abs(i - k) <= 40 for k in picked):
                continue
            got = payload["groups"][mode]["matches"][len(picked)]
            assert got["date"] == cal[i] and got["distance"] == pytest.approx(distances[j], abs=.00005)
            relevant = sorted(w["repair_date"] for w in open_watches if w["repair_date"]) if mode == "watch" else repairs
            expected_day = next((d for d in relevant if cal[i] <= d <= cal[i + 40]), None)
            assert got["repair_date"] == expected_day
            wait = cal.index(expected_day) - i if expected_day else None
            assert got["wait"] == wait
            for asset in panel.ASSETS:
                px = np.array([float(b[asset]) for b in bars[i:i+41]])
                returns = (px / px[0] - 1) * 100
                assert got["losses"][asset]["pct"] == pytest.approx(min(returns), abs=1e-6)
                assert got["losses"][asset]["offset"] == int(np.argmin(returns))
                if wait is not None:
                    assert got["before_repair"][asset]["pct"] == pytest.approx(min(returns[:wait+1]), abs=1e-6)
            picked.append(i)
            seen.update(rounds)
        assert payload["groups"][mode]["n"] == n
        if mode == "watch":
            assert payload["groups"][mode]["round_count"] == len(eligible_rounds)
        assert len(picked) == 5


def test_close_fallback_and_fresh_minute_with_no_future_read(tmp_path):
    path = tmp_path / "cn_intraday_scores.csv"
    names = ["market_date","ts_cn","stampede_valid","despair_valid",*RAW]
    with path.open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=names)
        wr.writeheader()
        for minute in (30, 31):
            wr.writerow(dict(market_date="2026-11-26", ts_cn=f"2026-11-26 10:{minute}:00", stampede_valid=True, despair_valid=True, **RAW))
    before = set(tmp_path.iterdir())
    ref = panel.get_cn_analogs(tmp_path, datetime(2026,11,26,10,30))["reference"]
    assert ref["kind"] == "minute" and ref["stamp"].endswith("10:30:00")
    ref = panel.get_cn_analogs(tmp_path, datetime(2026,11,26,10,40))["reference"]
    assert ref["kind"] == "close" and ref["date"] == "2026-11-25"
    assert set(tmp_path.iterdir()) == before
    (tmp_path / "cn_close_backfill.json").write_text(json.dumps({"inputs":{"2026-11-25":None}}))
    assert panel.get_cn_analogs(tmp_path, NOW)["reference"]["kind"] == "close"


def test_repair_same_day_expired_window_and_price_gaps():
    hist = archive()
    pos = {d:i for i,d in enumerate(hist[0])}
    def case(day, mode, data=hist):
        return panel._outcome(day, .5, mode, data, pos, hist[0][-1])
    assert case("2018-12-03", False)["wait"] == 0
    expired = case("2023-11-21", True)
    assert expired["status"] == "no_repair" and expired["wait"] is None
    # Later windows in this same risk round cannot supply a repair for the expired one.
    first = case("2018-11-30", True)
    assert first["wait"] == 1 and first["before_repair"]["hs300"]["pct"] == 0
    assert first["losses"]["hs300"]["pct"] < -6
    gap = {**hist[1], "2018-12-03":{"hs300":None,"zz1000":None}}
    assert case("2018-11-30", True, (hist[0],gap,*hist[2:]))["losses"]["hs300"] is None
    assert panel._loss([0, 1], 2) is None
    assert not panel._factors({**RAW, 'rv20': None})
    assert not panel._factors({**RAW, 'vol_drought_pctile': 101})


def test_current_round_exclusion_asof_and_missing_coverage(tmp_path):
    result = panel.get_cn_analogs(tmp_path, datetime(2022,10,20,16))
    assert result["current_rounds"] == ["2022-07-19"]
    assert all(m["dates"][-1] <= "2022-10-20" and m["date"] < "2022-07-19"
               for g in result["groups"].values() for m in g["matches"])
    assert "reason" in panel.get_cn_analogs(tmp_path, NOW, archive_dir=tmp_path)
    assert "reason" in panel.get_cn_analogs(tmp_path, datetime(2018,1,5,16))


def test_extension_accepts_only_completed_verified_sessions_and_carries_repair():
    hist = archive()
    today, tomorrow = "2026-11-26", "2026-11-27"
    journal = dict(inputs={today:RAW,tomorrow:RAW}, closes={today:dict(hs300=3300,zz1000=5100)},
                   rows={today:dict(final=True,despair=dict(valid=True))})
    closed = {**hist[3][-1], "status":"repaired", "repair_date":today, "checked_through":today}
    state = {"watches":[closed], "engines":{"despair":{"final_date":tomorrow}}}
    updated = panel._extend_archive(hist, journal, state, tomorrow)
    assert updated[0][-1] == today and today in updated[-1]
    assert updated[1][today]["hs300"] == 3300
    assert closed["trigger_date"] not in {w["trigger_date"] for w in updated[4].get(today,[])}
    assert hist[0][-1] == "2026-11-25"
    assert panel._extend_archive(hist, journal, state, "2026-11-25") is hist
