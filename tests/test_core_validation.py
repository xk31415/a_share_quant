"""Hold the observed constituent set fixed until the next close."""

import pandas as pd
import pytest


def test_complement_uses_signal_close_counts_and_excludes_all_member_dates():
    from scripts.core_validation import peers

    dates = pd.bdate_range("2026-02-02", periods=3)
    tape = pd.DataFrame(
        {"equal": [1, 1.06, 1.166], "core": [1, 1.1, 1.21], "n": [4, 2, 9]}, index=dates
    )
    count = pd.Series([2, 2, 3], index=dates)
    result = peers(tape, count)
    assert result.index.equals(dates[1:])
    assert result.iloc[0] == pytest.approx(0.02)
    assert pd.isna(result.iloc[1])
    with pytest.raises(ValueError):
        peers(tape, count.iloc[::-1])
    tape.loc[dates[2], "equal"] = 1.15
    with pytest.raises(ValueError):
        peers(tape, count)


def test_peer_forward_observation_is_paired_with_previous_signal():
    from scripts.core_validation import forecasts

    dates = pd.bdate_range("2026-02-02", periods=4)
    other = pd.Series([0.02, -0.03, 0.01], index=dates[1:])
    ai = pd.Series([0.0, 1.0, 1.0, 0.0], index=dates)
    alt = pd.Series([1.0, 0.0, 1.0, 1.0], index=dates)
    stats = forecasts(ai, alt, other)
    assert stats["higher"] == 1 and stats["lower"] == 1
    assert stats["higher_pct"] == pytest.approx(2.0)
    assert stats["lower_pct"] == pytest.approx(-3.0)
    assert stats["matched"] == 2
    with pytest.raises(ValueError):
        forecasts(ai, alt, other.iloc[1:])


def test_gate_direction_can_conflict_with_target_and_next_exposure():
    from scripts.core_validation import alignment

    days = pd.bdate_range("2026-01-05", periods=5)
    difference = pd.Series([0.5, -1, 0.5, 0, 0.5], index=days)
    target = pd.Series([0.1, 0.1, 0, 0.1, 0.1], index=days)
    exposure = pd.Series([0.0, -0.2, -0.1, 0.3, 0.1], index=days)
    stats = alignment(difference, target, exposure)
    assert stats == dict(
        disagree=3, target_opposite=1, target_equal=1, held_opposite=1, held_equal=0
    )
    with pytest.raises(ValueError):
        alignment(difference, target, exposure.iloc[::-1])
