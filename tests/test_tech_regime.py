"""Frozen regime and budget behavior at the signal close."""

import numpy as np
import pandas as pd
import pytest


def test_budget_locks_through_flat_days_and_resets_only_on_recovery():
    from scripts.tech_regime import Budget

    b = Budget()
    for v, size in [(100, 1), (99.5, 0.5), (101, 0.5), (99, 0), (100, 0)]:
        assert b.step(0, v) == size
    assert b.step(0.5, 100) == 1
    assert b.step(0, 80) == 1
    assert b.step(0, 78) == 0
    assert b.step(1, 100) == 1
    with pytest.raises(ValueError):
        b.step(0, np.nan)


def test_range_needs_breakout_but_holds_until_fast_line_fails():
    from scripts.tech_regime import Filter

    f = Filter()
    assert not f.step("range", False, True, 0.6)
    assert not f.step("range", True, True, 0.45)
    assert f.step("range", True, True, 0.5)
    assert f.step("range", False, True, 0.4)
    assert not f.step("range", False, False, 0.6)
    assert not f.step("range", False, True, 0.6)
    assert f.step("up", False, True, 0.5)
    assert not f.step("down", True, True, 0.8)
    assert not f.step("range", False, True, 0.6)


def test_directional_efficiency_and_flat_prices():
    from scripts.tech_regime import regime

    x = np.arange(1.0, 62)
    assert regime(x)[0] == "up"
    assert regime(x[::-1])[0] == "down"
    assert regime(np.ones(61))[:3] == ("range", 0.0, False)
    assert regime(np.array([101.0, 100.0] * 30 + [101.0]))[0] == "range"
    with pytest.raises(ValueError):
        regime(x[:20])
    x[-1] = np.nan
    with pytest.raises(ValueError):
        regime(x)


def test_index_eligibility_excludes_zero_amount_without_using_tomorrow():
    from scripts.tech_regime import liquidity

    amount = pd.DataFrame(
        {"a": [100] * 20 + [9999], "b": [0] + [100] * 20, "c": [50] * 21}
    )
    price = pd.DataFrame({"a": [5] * 21, "b": [3] * 21, "c": [4] * 21})
    assert liquidity(price, amount, 19, {"a", "b"}).to_dict() == {"a": 100.0}
    amount.loc[20, "a"] = 0
    assert liquidity(price, amount, 19, {"a", "b"}).to_dict() == {"a": 100.0}
    assert liquidity(price, amount, 20, {"a", "b"}).to_dict() == {"b": 100.0}
    with pytest.raises(ValueError):
        liquidity(price, amount, 18, {"a"})


def test_stop_does_not_inflate_targets_already_filtered_out():
    from scripts.tech_regime import RegimeTrial

    t = object.__new__(RegimeTrial)
    t.variant = "pairrisk_0"
    t.x = pd.DataFrame(index=pd.date_range("2026-01-05", periods=3))
    t.offset, t.cap, t._last_dd, t._circuit_flat = 0, 1, 0, False
    t.budgets = []
    book = {"000001": ("chip", 0.25)}
    for d, mode, value in zip(t.x.index, ["down", "down", "up"], [100, 98, 101]):
        t.mark = value
        t.schedule = {
            ("daily", d): ([book], {0: (book, True)}),
            ("inputs", d): (0.55, {"ai": (0.0, 0.4, 0.2, mode, 0.5, False, True)}),
        }
        assert t._build(d, None, [])[0] == {}
    assert t.budgets[1][-2:] == (0.0, 0.0)
    assert t.budgets[2][-2] > 0 and t.budgets[2][-1] == 0
