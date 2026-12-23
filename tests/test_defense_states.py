"""Rules known at the close classify only the following daily interval."""

import pandas as pd
import pytest


def test_two_breadths_are_distinct_and_move_one_session_forward():
    from scripts.defense_states import classify

    d = pd.date_range("2025-01-02", periods=25)
    z = pd.Series(range(1, 26), index=d, dtype=float)
    f = pd.DataFrame(
        dict(
            gate=[1, 0.5, 0.5, 0, 0],
            top=[0.5, 0.5, 0.1, 0.1, 0.5],
            breadth=[0.5, 0.1, 0.5, 0.1, 0.5],
        ),
        index=d[-5:],
    )
    labels = classify(f, z)
    assert labels.index.equals(d[-4:])
    assert labels.breadth.tolist() == ["both", "core_only", "pool_only", "neither"]
    assert labels.regime.tolist() == ["up", "up", "up", "mixed"]
    z.iloc[-1] = 0.1
    pd.testing.assert_frame_equal(labels, classify(f, z))


def test_flat_prices_have_zero_efficiency_and_missing_data_fail():
    from scripts.defense_states import classify

    z = pd.Series(1.0, index=pd.date_range("2026-07-01", periods=25))
    f = pd.DataFrame(dict(gate=0, top=0.0, breadth=0.0), index=z.index[-5:])
    assert classify(f, z).regime.eq("mixed").all()
    z.iloc[1] = float("nan")
    with pytest.raises(ValueError):
        classify(f, z)


def test_contribution_uses_starting_capital_even_after_a_big_gain():
    from scripts.defense_states import decompose

    d = pd.date_range("2026-06-30", periods=4)
    labels = pd.DataFrame(
        dict(breadth=["both", "neither", "both"], regime=["up", "down", "mixed"]),
        index=d[1:],
    )
    nav = pd.Series([10.0, 15.0, 12.0, 11.0], index=d)
    w = pd.Series([0.8, 0.5, 0], index=d[1:])
    rows = decompose(labels, nav, w)
    t = rows[rows.factor == "breadth"].set_index("state")
    assert t.loc["both", "net_pp"] == pytest.approx(40.0)
    assert t.loc["neither", "net_pp"] == pytest.approx(-30.0)
    assert t.loc["both", "exposure_pct"] == pytest.approx(40.0)
    assert t.loc["both", "held"] == 1
    with pytest.raises(ValueError):
        decompose(labels, nav, w.iloc[::-1])


def test_exposure_diagnostic_rebalances_cash_daily_and_rejects_bad_matches():
    from scripts.defense_states import matched_exposure

    r = pd.Series([10.0, -10.0])
    w = pd.Series([40.0, 60.0])
    # Half the reference exposure gives +5%, then -5%. No extra trading model.
    scale, result = matched_exposure(r, w, pd.Series([50.0, 0.0]))
    assert scale == 0.5
    assert result == pytest.approx(-0.25)
    assert matched_exposure(r, w, w)[1] == pytest.approx(-1.0)
    assert matched_exposure(r, w, 0 * w)[1] == 0
    with pytest.raises(ValueError):
        matched_exposure(r, 0 * w, w)
    with pytest.raises(ValueError):
        matched_exposure(r, w, w.iloc[::-1])
