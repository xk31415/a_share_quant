import pandas as pd

from scripts.compare_hype import ranked_picks
from scripts.pb_filters import phase, quality, regime


def test_regime_asof():
    s = pd.Series(range(1, 31))
    assert regime(s, 24) == "up"
    s.iloc[25:] = 0
    assert regime(s, 24) == "up"
    assert regime(31 - s, 24) == "down"
    assert regime(pd.Series([1] * 25), 24) == "range"


def test_stage():
    assert phase([0, 0, 3]) == "start"
    assert phase([3, 0, 4]) == "expand"
    assert phase([6, 0, 3]) == "fade"
    assert phase([3, 3, 4, 5]) == "crowded"


def test_quality():
    assert quality(-0.01, -0.02, 0.8, False)
    assert not quality(-0.02, -0.01, 0.81, True)


def test_origin_when_duplicates():
    picks, origin = ranked_picks([((0, "x"), ["a", "b"]), ((1, "y"), ["a", "c"])])
    assert picks == ["a", "c", "b"] and origin == {"a": "x", "c": "y", "b": "x"}


def test_daily_weighting_and_incomplete_entry_batch():
    from scripts.pb_filter_study import grouped

    events = pd.DataFrame({"date": [1, 1, 2, 3, 3], "ret": [0.2, 0.2, -0.1, None, 0.5]})
    x = grouped(events)
    assert x["有效日"] == 2 and x["缺失日"] == 1
    assert abs(x["均值%"] - 5) < 1e-10


def test_reject_invalid_history_and_order():
    import pytest

    with pytest.raises(ValueError):
        phase([4, 0])
    with pytest.raises(ValueError):
        regime(pd.Series([100.0] * 24), 23)
    with pytest.raises(ValueError):
        regime(pd.Series([100.0] * 24 + [float("nan")]), 24)
    ranked = [((-2, 1, "x"), ["a", "c"]), ((-3, 1, "y"), ["a", "b"])]
    assert ranked_picks(ranked) == ranked_picks(ranked[::-1])


def test_paired_excludes_unmatched_dates_and_partial_groups():
    from scripts.pb_filter_study import paired

    events = pd.DataFrame(
        {"date": [1, 1, 1, 2, 3, 3], "ret": [0.02, 0.04, 0.01, 0.50, None, 0.8]}
    )
    passed = pd.Series([True, True, False, True, True, False])
    result = paired(events, passed)
    assert result["同日数量"] == 1 and abs(result["同日差pp"] - 2) < 1e-10
