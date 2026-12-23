"""Check independent reconstruction using small close-to-close tapes."""

import pandas as pd
import pytest


def tape():
    dates = pd.bdate_range("2026-01-05", periods=7)
    rows = [
        # gate, NAV, anchor, scale, raw target, scaled target, actual close
        (0, 100, 100, 1, 0.10, 0.10, 0),
        (0, 99.5, 100, 0.5, 0.10, 0.05, 0.10),
        (0, 102, 100, 0.5, 0, 0, 0.04),
        (0, 99, 100, 0, 0.08, 0, 0.01),
        (0.5, 98, 0, 1, 0.2, 0.2, 0.01),
        (0, 96, 96, 1, 0.1, 0.1, 0.2),
        (0, 94, 96, 0, 0.1, 0, 0.1),
    ]
    return pd.DataFrame(
        rows, index=dates, columns="gate equity anchor scale before after held".split()
    )


def audit(data):
    from scripts.tech_budget_audit import audit_daily

    return audit_daily(
        data.gate, data.equity, data.drop(columns="held"), data.after, data.held
    )


def test_budget_checks_recovery_lock_and_gate_identity():
    data = tape()
    audit(data)
    for i, key, bad in [
        (2, "scale", 1),
        (4, "anchor", 100),
        (6, "scale", 0.5),
        (1, "before", 0.11),
    ]:
        wrong = data.copy()
        wrong.loc[data.index[i], key] = bad
        with pytest.raises(ValueError):
            audit(wrong)


def test_budget_uses_actual_next_close_and_keeps_truncated_spells():
    from scripts.tech_budget_audit import spells

    data = tape()
    first, last = spells(audit(data))
    assert first["left_truncated"] and not first["right_truncated"]
    assert first["half_lower"] == first["stop_residual"] == 1
    assert first["affected_days"] == 2
    assert first["net_pct"] == pytest.approx(-2)
    assert last["right_truncated"] and not last["left_truncated"]
    assert last["stopped"] and last["affected_days"] == 0
    assert last["executable_days"] == 1
    assert last["net_pct"] == pytest.approx(100 * (94 / 96 - 1))


def test_budget_rejects_calendar_and_target_drift():
    from scripts.tech_budget_audit import audit_daily

    frame = tape()
    log = frame.drop(columns="held")
    for col in ("gate", "equity", "after"):
        invalid = log.copy()
        invalid.loc[log.index[-1], col] = 1
        with pytest.raises(ValueError):
            audit_daily(frame.gate, frame.equity, invalid, frame.after, frame.held)
    with pytest.raises(ValueError):
        audit_daily(frame.gate, frame.equity, log.iloc[::-1], frame.after, frame.held)


def test_budget_lock_cannot_skip_the_pre_budget_filter():
    from scripts.tech_budget_audit import validate_before

    index = pd.bdate_range("2026-01-05", periods=5)
    day = pd.DataFrame(
        dict(gate=0, scale=[1, 0, 0, 0, 0], before=[0.1, 0.1, 0, 0, 0]), index=index
    )
    market = pd.DataFrame(
        dict(
            mode=["up", "range", "down", "range", "range"],
            above=[True] * 4 + [False],
            breakout=[False] * 4 + [True],
            size=1.0,
            vol=0.1,
        ),
        index=index,
    )
    breadth = pd.Series([0.6, 0.41, 0.6, 0.7, 0.9], index=index)
    validate_before(day, market, breadth, filtered=True)
    for i in [2, 3, 4]:
        wrong = day.copy()
        wrong.loc[index[i], "before"] = 0.2
        validate_before(wrong, market, breadth, filtered=False)
        with pytest.raises(ValueError):
            validate_before(wrong, market, breadth, filtered=True)
