"""Factor, concentration and interval-boundary checks."""

import numpy as np
import pandas as pd
import pytest


def test_factor_decomposition_splits_interactions_across_all_switch_orders():
    from scripts.core_split import SOURCES
    from scripts.core_split_study import contributions

    outcomes = {}
    for name, case in SOURCES.items():
        d, n, p = [int(key == "core") for key in case]
        outcomes[name] = 2 * d + 3 * n - p + 4 * d * p + 3 * d * n * p
    result = contributions(outcomes)
    assert result == pytest.approx({"direction": 5.0, "normalize": 4.0, "sizing": 2.0})
    del outcomes["normrisk"]
    with pytest.raises(ValueError):
        contributions(outcomes)


def test_calendar_window_excludes_both_idle_days_and_the_following_year():
    from scripts.core_split_study import fresh

    dates = pd.DatetimeIndex(
        ["2022-12-30", "2023-12-29", "2024-01-02", "2024-12-31", "2025-01-02"]
    )
    eq = pd.Series([1e6, 1e6, 1.2e6, 1.08e6, 2e6], index=dates)
    row = fresh(eq, 1, "2024")
    assert row["days"] == 2
    assert row["net"] == pytest.approx(8.0)
    assert row["dd"] == pytest.approx(-10.0)
    eq.iloc[1] = 1.01e6
    with pytest.raises(ValueError):
        fresh(eq, 1, "2024")


def test_index_audit_rejects_lookahead_in_basket_marks():
    from scripts.core_split_study import verify_members

    dates = pd.bdate_range("2025-02-03", periods=3)
    marks = pd.DataFrame({"000001": [1, 1.1, 1], "000002": [2, np.nan, 2]}, index=dates)
    basket = pd.DataFrame(
        {
            "members": ["000001 000002", "000001", "000001"],
            "level": [1, 1.05, 1.05 / 1.1],
            "missing": [0, 1, 0],
            "n": [2, 1, 1],
            "pool": [2, 1, 1],
            "replacement": [np.nan, 0.5, 0.0],
        },
        index=dates,
    )
    verify_members(basket, marks)
    basket.iloc[1, 1] = 1.1
    with pytest.raises(ValueError):
        verify_members(basket, marks)
