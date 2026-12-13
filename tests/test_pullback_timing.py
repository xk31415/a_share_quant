import pandas as pd

from scripts.pullback_timing import Basket, mood


def test_basket_expiry_and_reset():
    b = Basket()
    assert b.next(["a", "b"], {"a", "b"}, True, False) == ["a", "b"]
    assert b.next(["c"], {"a", "c"}, False, False) == ["a"]
    assert b.next(["b"], {"a", "b"}, False, False) == ["a"]
    assert b.next(["c"], {"c"}, False, False) == []
    assert b.next(["c"], {"c"}, True, False) == ["c"]
    assert b.next([], {"c"}, True, True) == []
    assert b.next([], {"c"}, True, False) == []


def test_mood_denominators():
    df = pd.DataFrame(
        {
            "symbol": list("abc"),
            "close": [11, 9, 8],
            "pre_close": [10] * 3,
            "high": [11, 11, 11],
            "limit_up": [11] * 3,
            "limit_exempt": [False] * 3,
            "is_suspended": [False] * 3,
            "is_st": [False] * 3,
        }
    )
    stats, up = mood(df, set("abc"), {"a", "b", "d"})
    assert up == {"a"} and stats["promotion"] == 0.5 and not stats["gate"]
    assert stats["broken"] == 2 / 3
    df.loc[2, "is_st"] = True
    assert mood(df, set("abc"), {"a"})[0]["gate"]
    assert not mood(df, set("abc"), set())[0]["gate"]


def test_forward_does_not_include_trigger_or_bridge_gaps():
    from scripts.pb_study import forward

    day = pd.DataFrame({"a": [1.0, 0.1, -0.1, 0.0, None]})
    r = forward(day, 3)
    assert abs(r.iloc[0, 0] + 0.01) < 1e-12
    assert r.iloc[1:].isna().all().all()


def test_entry_exit_and_no_last_fill():
    from scripts.pb_study import open_returns

    prices = pd.DataFrame({"a": [10, 20, 22, 5]})
    assert abs(open_returns(prices, 1).iloc[0, 0] - 0.1) < 1e-12
    assert open_returns(prices, 1).iloc[-2:].isna().all().all()


def test_hac_gate_uses_calendar_and_complete_cases():
    import pytest

    from scripts.pb_study import gate_gap

    x = pd.Series([0.03, 0.01, float("nan"), 0.01, -0.01] + [float("nan")] * 10)
    gate = pd.Series([True, False, False, True, False] + [False] * 10)
    gap, lo, hi = gate_gap(x, gate)
    assert abs(gap - 2) < 1e-12 and lo < gap < hi
    with pytest.raises(ValueError):
        gate_gap(x, ~(gate & False))


def test_timing_today_independent_of_future_and_circuit():
    from scripts.pullback_timing import TimingTrial

    dates = pd.bdate_range("2025-01-01", periods=5)

    def simulate(later):
        trial = TimingTrial(benchmark=pd.Series(100.0, index=dates))
        trial.variant = "both"
        trial.schedule = {
            d: {"gate": i == 0 or later, "pullback": ["600001" if i == 0 else "600002"]}
            for i, d in enumerate(dates)
        }
        targets = []
        for i, d in enumerate(dates):
            if i == 2:
                trial.restore_cooldown(1)
            trial.observe_equity(d, pd.Series(dtype=float))
            targets.append(
                list(
                    trial.generate_target(
                        d, pd.DataFrame(), ["600001", "600002"]
                    ).weights
                )
            )
        return targets

    assert simulate(False) == [["600001"], ["600001"], [], [], []]
    assert simulate(True) == [["600001"], ["600001"], [], ["600002"], ["600002"]]


def test_heat_peer_gap_is_same_day_and_excludes_prior_hot():
    from scripts.pb_study import peer_gap

    hot = pd.DataFrame([[True, True, False], [True, False, False]])
    onset = pd.DataFrame([[True, False, False], [False, False, False]])
    future = pd.DataFrame([[0.01, 0.50, 0.03], [0.4, 0.8, 0.2]])
    good = pd.DataFrame(True, index=hot.index, columns=hot.columns)
    gap = peer_gap(future, onset, hot, good)
    assert abs(gap.iloc[0] + 0.02) < 1e-12 and pd.isna(gap.iloc[1])
    good.iloc[0, 2] = False
    assert peer_gap(future, onset, hot, good).isna().all()


def test_spells_do_not_bridge_cash_days_or_count_open_end_as_exit():
    from scripts.pb_study import spells

    dates = pd.Index(["a", "b", "c", "d", "e"])
    pos = pd.DataFrame({"trade_date": list("abdbce"), "symbol": list("xxxyyx")})
    durations, unfinished = spells(pos, dates)
    assert sorted(durations) == [2, 2] and unfinished == 1
