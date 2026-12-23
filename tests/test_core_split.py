"""Tests for forward-only basket pricing and isolating two uses of volatility."""

import numpy as np
import pandas as pd
import pytest


def test_chained_return_prices_the_previous_list_including_exits():
    from scripts.core_split import Index

    s = Index()
    assert s.update(pd.Series({"a": 10.0, "b": 20.0}), ["a", "b"]) == (1, 0)
    # Exiting a earned 20%, b was suspended, new c has no past return.
    assert s.update(pd.Series({"a": 12.0, "c": 1.0}), ["c"]) == (1.1, 1)
    with pytest.raises(ValueError):
        s.update(pd.Series({"c": 1.5}), ["d"])
    assert s.update(pd.Series({"c": 2.0}), ["c"]) == (2.2, 0)
    with pytest.raises(ValueError):
        s.update(pd.Series({"c": 1.0}), ["c", "c"])


def test_volatility_switches_are_orthogonal():
    from scripts.core_split import inputs, SOURCES
    from scripts.rebound_joint import fraction

    prices = {"ai": np.linspace(100, 102, 61), "core": np.linspace(102, 100, 61)}
    gates = {"ai": 0.5, "core": 0}
    vol = {"ai": 0.25, "core": 0.7}
    assert len({s for s in SOURCES.values() if set(s) <= {"ai", "core"}}) == 8
    for label, expected in [
        ("directionrisk", (0, fraction(prices["core"], 0.45, 0.25), 0.25)),
        ("volrisk", (0.5, fraction(prices["ai"], 0.45, 0.7), 0.7)),
        ("sizerisk", (0.5, fraction(prices["ai"], 0.45, 0.25), 0.7)),
        ("corerisk", (0, fraction(prices["core"], 0.45, 0.7), 0.7)),
    ]:
        assert inputs(label, prices, gates, vol, 0.45) == expected


def test_restart_uses_the_last_close_before_the_test_year():
    from scripts.core_split import restarts

    dates = pd.DatetimeIndex(
        [
            "2022-12-30",
            "2023-01-03",
            "2023-12-29",
            "2024-01-02",
            "2024-12-31",
            "2025-01-02",
        ]
    )
    assert restarts("2023", dates) == {2: "2024", 4: "2025"}
    with pytest.raises(ValueError):
        restarts("2023", dates[:3])


def test_second_restart_does_not_replace_the_first_accounts_event_book(monkeypatch):
    from scripts.core_split import CoreTrial, Rotation, BASKETS

    def fake_daily(self, ts, i, allowed):
        self.schedule["daily", ts] = ([{}], {0: ({self.offset: i}, True)})

    monkeypatch.setattr(Rotation, "daily", fake_daily)
    t = object.__new__(CoreTrial)
    dates = pd.bdate_range("2024-01-01", periods=68)
    t.x = pd.DataFrame(dict(ai=1.0, growth=1.0, star=1.0), index=dates)
    t.offset, t.cuts = 60, {5: "one", 6: "two"}
    t.members = t.close = t.amount = None
    t.market, t.schedule = [], {}
    t.diag = [(d, 1, 1, 0.5) for d in dates[60:]]
    for i in (65, 66, 67):
        ts = dates[i]
        t.levels = [dict(date=d, **dict.fromkeys(BASKETS, 1.0)) for d in dates[: i + 1]]
        t.schedule[ts] = (None, 0, 0)
        t.daily(ts, i, [])
    books = t.schedule["daily", ts][1]
    assert books[5][0] == {65: 67}
    assert books[6][0] == {66: 67}
