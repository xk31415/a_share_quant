"""Causal selection and fractional technology chain attribution."""

import pandas as pd
import pytest


def test_buffer_carries_only_prior_members_still_in_top_sixty():
    from scripts.core_basket import Selection

    s = Selection()
    names = [f"{i:06d}" for i in range(62)]
    groups = {"one": set(names)}
    first = s.step(pd.Series(1.0, index=names[::-1]), groups)
    assert first["buffer"] == first["core"] == names[:50]
    first["buffer"].clear()
    # Original rank 49 falls to 60 and survives. Rank 50 falls to 61 and exits.
    now = names[:48] + names[50:61] + names[48:50] + names[61:]
    day = s.step(pd.Series(range(62, 0, -1), index=now), groups)
    assert day["core"] == now[:50]
    assert set(day["buffer"]) == set(names[:49] + [names[50]])
    assert len(day["buffer"]) == 50
    assert s.step(pd.Series({"x": 2}), {"new": {"x"}})["buffer"] == ["x"]


def test_balanced_is_round_robin_unique_and_deterministic():
    from scripts.core_basket import Selection

    names = ["a", "b", "c", "d", "e"]
    groups = {"Z": {"a", "d", "e", "outside"}, "A": {"a", "b", "c"}}
    day = Selection().step(pd.Series(range(5, 0, -1), index=names), groups)
    assert day["balanced"] == ["a", "d", "b", "e", "c"]
    assert day["core"] == day["buffer"] == names


def test_exposures_split_each_stock_across_eligible_chains():
    from scripts.core_basket import exposures

    groups = {"left": {"a"}, "right": {"a", "b"}, "other": {"out"}}
    assert exposures(["a", "b"], groups) == pytest.approx(
        {"left": 0.25, "right": 0.75, "other": 0}
    )
    for members in [[], ["a", "a"], ["missing"]]:
        with pytest.raises(ValueError):
            exposures(members, groups)


def test_bad_input_cannot_change_buffer_history():
    from scripts.core_basket import Selection

    s = Selection()
    names = [str(i) for i in range(51)]
    groups = {"chain": set(names)}
    s.step(pd.Series(range(51, 0, -1), index=names), groups)
    for values in [
        pd.Series(dtype=float),
        pd.Series([1, 2], index=["0", "0"]),
        pd.Series({"outside": 1}),
        pd.Series({"0": 0}),
        pd.Series({"0": -1}),
        pd.Series({"0": float("inf")}),
        pd.Series({"0": float("nan")}),
    ]:
        with pytest.raises(ValueError):
            s.step(values, groups)
    after = s.step(pd.Series(range(1, 52), index=names), groups)
    assert set(after["buffer"]) == set(names[:50])
