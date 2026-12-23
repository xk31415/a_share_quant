"""Small deterministic panels for technology index construction."""

import numpy as np
import pandas as pd
import pytest


def test_returns_use_yesterdays_weights_even_on_exit():
    from scripts.tech_basket import Basket

    b = Basket()
    close = pd.Series({"A": 10, "B": 20, "C": 1})
    liquidity = pd.Series({"B": 1, "A": 3})
    assert b.step(close, liquidity) == dict(equal=1, amount=1, core=1, n=2, missing=0)
    # Caller mutations cannot revise the prior close or prior weights.
    close["A"] = 100
    liquidity["A"] = 1
    result = b.step(pd.Series({"C": 40, "A": 11, "B": 18}), pd.Series({"C": 2}))
    assert result == pytest.approx(dict(equal=1, amount=1.05, core=1, n=1, missing=0))
    next_day = b.step(pd.Series({"C": 44}), pd.Series({"C": 1}))
    assert next_day == pytest.approx(dict(equal=1.1, amount=1.155, core=1.1, n=1, missing=0))


def test_core_tie_break_and_reranking_are_point_in_time():
    from scripts.tech_basket import Basket

    symbols = [f"{i:06d}" for i in range(51)]
    price = pd.Series(10.0, index=symbols)
    volume = pd.Series(1.0, index=symbols[::-1])
    b = Basket()
    b.step(price, volume)
    # The last code loses yesterday's tie, even if it leads today's ranking.
    price.iloc[-1] *= 2
    volume.loc[symbols[-1]] = 100
    day = b.step(price, volume)
    assert day["core"] == 1
    assert day["equal"] == pytest.approx(1 + 1 / 51)
    price.iloc[-1] *= 2
    day = b.step(price, volume)
    assert day["core"] == pytest.approx(1.02)
    assert day["amount"] == pytest.approx((1 + 1 / 51) * (1 + 100 / 150))


def test_missing_quote_freezes_without_redistributing_weight():
    from scripts.tech_basket import Basket

    b = Basket()
    b.step(pd.Series({"a": 10, "b": 10, "c": 10}), pd.Series({"a": 1, "b": 2, "c": 1}))
    # b is temporarily unquoted; c has exited and has no row today.
    day = b.step(pd.Series({"a": 13, "b": np.nan}), pd.Series({"a": 1, "b": 1}))
    assert day == pytest.approx(dict(equal=1.1, amount=1.075, core=1.1, n=2, missing=2))
    day = b.step(pd.Series({"a": 13, "b": 8, "c": 20}), pd.Series({"a": 1}))
    assert day["missing"] == 0
    assert day["amount"] == pytest.approx(1.075 * 0.9)
    assert day["equal"] == pytest.approx(1.1 * 0.9)

    # Six 1/6 weights do not sum to exactly one in float64. A fully frozen
    # basket must nonetheless leave the prior level bit-for-bit unchanged.
    frozen = Basket()
    amounts = pd.Series(1.0, index=list("abcdef"))
    frozen.step(amounts * 10, amounts)
    assert frozen.step(amounts * np.nan, amounts) == dict(
        equal=1, amount=1, core=1, n=6, missing=6
    )


def test_invalid_liquidity_and_nonunique_inputs_do_not_advance_index():
    from scripts.tech_basket import Basket

    b = Basket()
    b.step(pd.Series({"a": 10}), pd.Series({"a": 2}))
    for liquidity in [
        pd.Series(dtype=float),
        pd.Series([1, 2], index=["a", "a"]),
        pd.Series({"a": 0}),
        pd.Series({"a": -2}),
        pd.Series({"a": np.nan}),
        pd.Series({"a": np.inf}),
    ]:
        with pytest.raises(ValueError):
            b.step(pd.Series({"a": 15}), liquidity)
    with pytest.raises(ValueError):
        b.step(pd.Series([12, 13], index=["a", "a"]), pd.Series({"a": 5}))
    assert b.levels == dict(equal=1, amount=1, core=1)
    assert b.step(pd.Series({"a": 11}), pd.Series({"a": 1}))["equal"] == pytest.approx(1.1)


def test_bad_prices_or_missing_entry_price_leave_previous_basket_intact():
    from scripts.tech_basket import Basket

    b = Basket()
    b.step(pd.Series({"a": 10}), pd.Series({"a": 1}))
    for prices in [{"a": 20}, {"a": 20, "b": np.nan}, {"a": 0, "b": 2}, {"a": np.inf, "b": 3}]:
        with pytest.raises(ValueError):
            b.step(pd.Series(prices), pd.Series({"b": 5}))
    assert b.levels == dict(equal=1, amount=1, core=1)
    assert b.step(pd.Series({"a": 9}), pd.Series({"a": 1}))["core"] == pytest.approx(0.9)
