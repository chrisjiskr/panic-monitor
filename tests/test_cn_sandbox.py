from urllib.parse import urlencode

import pytest

from cn_panic.run_intraday import load_config
from cn_panic.score import compute_cn_despair_score, compute_cn_panic_score
from cn_panic.simulation import simulate_query


@pytest.mark.parametrize(("volume", "max_score", "max_level"), [
    (20, 100, "EXTREME"), (20.1, 60, "WARNING"), (35, 60, "WARNING"), (35.1, 48, "CALM"),
])
def test_live_caps_and_source_priority(volume, max_score, max_level):
    cfg = load_config()
    metrics = {"zz1000_dd": -.45, "hs300_dd": -.35, "qvix": 45, "rv20": 10,
               "erp": 8, "sse_pcr": 1.4, "vol_drought_pctile": volume, "new_low_pct": .4}
    actual = simulate_query(urlencode({**metrics, "prev_despair": "EXTREME"}))
    assert actual["stampede"]["score"] == compute_cn_panic_score(metrics, cfg["weights"])["total"]
    assert actual["despair"]["score"] == compute_cn_despair_score(metrics, cfg["despair_weights"])["total"]
    assert actual["despair"]["score"] <= max_score
    assert actual["despair"]["level"] == max_level


def test_missing_core_and_optional_factors():
    assert simulate_query("qvix=45")["stampede"] == {"valid": False, "score": None, "level": "UNKNOWN"}
    missing = simulate_query("zz1000_dd=-0.3&rv20=15&vol_drought_pctile=10")
    assert missing["stampede"]["valid"] and missing["despair"]["valid"]
    assert missing["single_day"] is None


@pytest.mark.parametrize("query", ["qvix=nan", "zz1000_dd=-30", "rv20=10&rv20=20", "prev_despair=other"])
def test_invalid_input(query):
    with pytest.raises(ValueError):
        simulate_query(query)
