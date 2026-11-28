from urllib.parse import urlencode

import pytest

from src.simulation import simulate_query


def test_credit_widening_and_missing_core():
    scenario = {"vix": 28, "fear_greed": 10, "spy_dd": -12, "vix_term": 1.1,
                "soxx_dd": -22, "hy_spread": 3.2, "vvix": 120}
    quiet = simulate_query(urlencode(scenario))
    wide = simulate_query(urlencode({**scenario, "hy_change": 1.5}))
    assert quiet["regime"]["contributions"]["hy_spread"]["score"] == 10
    assert wide["regime"]["contributions"]["hy_spread"]["score"] == 100
    assert wide["score"] - quiet["score"] == pytest.approx(9)
    archived = simulate_query(urlencode({**scenario, "hy_archived_score": 60}))
    assert archived["regime"]["contributions"]["hy_spread"]["score"] == 60
    changed = simulate_query(urlencode({**scenario, "hy_archived_score": 60, "hy_change": 0}))
    assert changed["score"] == quiet["score"]
    invalid = simulate_query("vix=28&spy_dd=-12")
    assert not invalid["valid"] and invalid["score"] is None and invalid["confidence"] is None


@pytest.mark.parametrize("query", ["vix=inf", "spy_dd=-105", "vix=30&vix=40", "previous=OTHER"])
def test_invalid_input(query):
    with pytest.raises(ValueError):
        simulate_query(query)
