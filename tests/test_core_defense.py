"""Capital, breadth and defensive switches for the core strategy."""

import numpy as np
import pytest


def test_cap_never_refills_from_unselected_names_and_matches_cash_control():
    from scripts.core_defense import capped, matched

    raw = {"a": 0.12, "b": 0.06, "c": 0.01, "d": 0.02}
    out = capped(raw)
    assert out == pytest.approx({"a": 0.08, "b": 0.08, "c": 1 / 60, "d": 1 / 30})
    assert raw["a"] == 0.12
    assert matched(raw) == raw
    large = {"a": 0.12, "b": 0.09, "c": 0.05}
    assert capped(large) == pytest.approx(dict.fromkeys(large, 0.08))
    assert sum(matched(large).values()) == pytest.approx(0.24)
    assert matched(large)["a"] / matched(large)["b"] == pytest.approx(4 / 3)
    assert capped({}) == matched({}) == {}
    with pytest.raises(ValueError):
        capped({"bad": np.nan})


def test_two_step_entry_immediate_exit_reset_and_zero():
    from scripts.core_defense import staged

    assert staged(0.8, 0) == pytest.approx(0.4)
    assert staged(0.8, 0.8) == pytest.approx(0.8)
    assert staged(0.2, 0.8) == pytest.approx(0.2)
    assert staged(0, 0.2) == 0
    with pytest.raises(ValueError):
        staged(0.2, 1.1)


def test_internal_divergence_has_three_discrete_budgets():
    from scripts.core_defense import agreement

    assert agreement(0.5, 0.5) == 1
    assert agreement(0.6, 0.35) == agreement(0.3, 0.9) == 0.5
    assert agreement(0.4, 0.4) == 0
    with pytest.raises(ValueError):
        agreement(0.3, np.nan)


def test_protect_keeps_strong_requires_ma20_or_confirmed_recovery():
    from scripts.core_defense import protection

    rising = np.linspace(1.0, 2.0, 61)
    assert protection(rising, 1) and protection(rising, 0.5) and protection(rising, 0)
    assert not protection(rising[::-1], 0.5)
    assert not protection(rising[::-1], 0)
    choppy = np.array([1.0, 2.0] * 30 + [2.01])
    assert protection(choppy, 0.5) and not protection(choppy, 0)
    with pytest.raises(ValueError):
        protection(choppy[:8], 0)


def test_chain_guard_removes_only_the_weak_sleeve_without_rescaling_others():
    from scripts.core_defense import supported

    book1 = {"a": ("x", 0.2), "b": ("y", 0.2)}
    book2 = {"b": ("x", 0.2)}
    chains = {"x": 0.4, "y": 0.5}
    assert supported([book1, book2], book1, False, 0.15, 1.0, chains) == pytest.approx(
        {"b": 0.12 / 5}
    )
    assert supported([book1], book1, True, 0.35, 1.0, chains) == pytest.approx(
        {"b": 0.12}
    )
    with pytest.raises(ValueError):
        supported([book1], book1, True, 0.35, 1.0, {"x": 0.5})


def test_weak_sleeve_cannot_relabel_a_retained_stock():
    from types import SimpleNamespace
    import pandas as pd
    from scripts.core_defense import Defense

    books = [{"a": ("y", 0.2)}, {"a": ("x", 0.2)}]
    trial = SimpleNamespace(
        variant="supportrisk_0",
        x=pd.DataFrame(index=[1, 2]),
        offset=0,
        schedule={
            ("daily", 2): (books, {0: ({}, False)}),
            ("corerisk", 2): (0.5, 1, 0.15),
            ("rules", 2): (1, True, {"y": 0.5, "x": 0.4}),
        },
        _circuit_flat=False,
        _last_dd=0,
        cap=1,
        decisions=[],
        _blank=lambda *args, **kw: kw,
    )
    w, rows = Defense._build(trial, 2, None, None)
    assert w == pytest.approx({"a": 0.024})
    assert rows[0]["theme"] == "y"


def test_matched_rejects_corrupt_targets():
    from scripts.core_defense import matched

    for value in [-0.1, np.nan, 0.121]:
        with pytest.raises(ValueError):
            matched({"a": value})
