"""Independent reconciliation of pre-risk budgets against executable signals."""

import pandas as pd
import pytest
from scripts.core_defense_study import check_targets


def test_summer_window_includes_the_anchor_and_rejects_a_truncated_history():
    from scripts.core_defense_study import summer_dates

    dates = pd.bdate_range("2026-06-29", periods=114)
    assert summer_dates(dates, 2026).equals(dates[1:])
    with pytest.raises(ValueError):
        summer_dates(dates[:-1], 2026)
    with pytest.raises(ValueError):
        summer_dates(dates[2:], 2026)


def inputs():
    days = pd.date_range("2026-07-01", periods=3)
    rules = pd.DataFrame(
        dict(protect=[True, True, False], confirm=[1.0, 0.5, 0]), index=days
    )
    log = pd.DataFrame(
        dict(raw=0.12, adjusted=[0.06, 0.12, 0.06], limit=[1.0, 0.0, 0.5]), index=days
    )
    picks = pd.DataFrame(dict(weight=[0.06, 0.03]), index=days[[0, 2]])
    return rules, log, picks


def test_step_resets_after_forced_exit():
    rules, log, picks = inputs()
    check_targets("steprisk", log, rules, picks)
    log.iloc[2, 1] = 0.12
    picks.iloc[1, 0] = 0.06
    with pytest.raises(ValueError, match="budget"):
        check_targets("steprisk", log, rules, picks)


def test_execution_on_wrong_day_and_missing_decision_rejected():
    rules, log, picks = inputs()
    picks.index = rules.index[:2]
    with pytest.raises(ValueError, match="signal"):
        check_targets("steprisk", log, rules, picks)
    with pytest.raises(ValueError, match="calendar"):
        check_targets("steprisk", log.iloc[:-1], rules, picks)


def test_composite_applies_both_rules_and_cap():
    rules, log, picks = inputs()
    log["adjusted"] = [0.1, 0.05, 0]
    trades = pd.DataFrame(dict(weight=[0.05, 0.05]), index=[rules.index[0]] * 2)
    check_targets("allguardrisk", log, rules, trades)
    trades["weight"] = [0.081, 0.019]
    with pytest.raises(ValueError, match="cap"):
        check_targets("allguardrisk", log, rules, trades)
    log["adjusted"] = [0.1, 0.1, 0]
    with pytest.raises(ValueError, match="budget"):
        check_targets("allguardrisk", log, rules, trades)


def test_blocked_protection_and_invalid_account_size():
    rules, log, picks = inputs()
    log["adjusted"] = [0.12, 0.12, 0.12]
    with pytest.raises(ValueError, match="budget"):
        check_targets("shieldrisk", log, rules, picks)
    log.loc[rules.index[-1], "limit"] = 0.99
    with pytest.raises(ValueError, match="risk"):
        check_targets("shieldrisk", log, rules, picks)
