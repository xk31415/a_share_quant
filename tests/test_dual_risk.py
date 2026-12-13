import pandas as pd
import pytest

from scripts.dual_risk import indicators, size, validate_index


def test_causal_style_and_volatility():
    d = pd.bdate_range("2020-01-01", periods=25)
    a = pd.Series(range(100, 125), index=d, dtype=float)
    b = pd.Series(100.0, index=d)
    x = indicators(a, b)
    assert x.loc[d[20], "spread"] > 0
    assert pd.isna(x.loc[d[19], "spread"])
    a.iloc[21:] = 1
    pd.testing.assert_frame_equal(x.iloc[:21], indicators(a, b).iloc[:21])


def test_cap_vol_and_joint_are_not_leveraged():
    assert size("dual", 1, 0.4) == 1
    assert size("cap", 2, 0.4) == 1 / 3
    assert size("vol", 2, 0.3) == 0.25
    assert size("risk", 1, 0.3) == 1 / 3
    assert size("all", 3, 0.0) == 1 / 3
    with pytest.raises(ValueError):
        size("vol", 1, float("nan"))


def test_index_validation():
    d = pd.bdate_range("2020-01-01", periods=2)
    a = pd.Series([10.0, 11.0], index=d)
    validate_index(a, d, a)
    for broken in (a.iloc[:1], a.iloc[::-1], a + 1, a * 0, pd.concat([a, a])):
        with pytest.raises(ValueError):
            validate_index(broken, d, a)


def test_holdout_interval_does_not_extend_expired_or_backfill_new():
    from scripts.risk_holdout import active_span

    assert active_span("2025-01-01", "2026-10-21") is None
    assert active_span("2026-11-10", "2026-11-12") == ("2026-11-10", "2026-11-11")
    assert active_span("2025-01-01", None) == ("2026-10-21", "2026-12-11")


def test_pair_bootstrap_identical_and_all_sessions():
    from scripts.risk_study import paired_blocks

    a = pd.Series([0.0, 0.02, -0.01, 0.0] * 30)
    r = paired_blocks(a, a)
    assert (r == 0).all()
    assert (paired_blocks(a * 0 + 0.01, a * 0) > 0).all()
