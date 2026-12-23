"""Post-trade controls and calendar tests."""

from pathlib import Path
import numpy as np
import pandas as pd
import pytest


def test_retry_groups_mark_recovery_and_terminal_positions_without_fake_exit():
    from scripts.tech_regime_study import attempts

    dates = pd.bdate_range("2026-01-05", periods=8)
    gate = pd.Series([0, 0, 0, 1, 0, 0, 0, 0], index=dates)
    equity = pd.Series([100, 97, 96, 99, 102, 98, 99, 95], index=dates)
    held = pd.Series([0, 1, 0, 1, 0, 1, 0, 1], index=dates).astype(bool)
    result = attempts(gate, equity, held)
    assert result.number.tolist() == [1, 2, 1, 2]
    assert result.pnl.tolist() == [-4, 3, -3, -4]
    assert result.reason.tolist() == ["flat", "recovery", "flat", "end"]
    assert result.signal.tolist() == list(dates[::2])
    with pytest.raises(ValueError):
        attempts(gate, equity, held.iloc[::-1])


def test_compare_preserves_previous_regime_split():
    from scripts.rebound_joint_study import compare_accounts
    from scripts.ai_ma60_study import read, net

    base = Path("results/rebound_joint/2026")
    if not (base / "comparison.csv").is_file():
        pytest.skip("previous local study needed")
    gate = read(base / "state.csv").gate
    cases = {}
    for name in ("jointrisk", "smoothrisk", "confirmrisk"):
        eq = read(base / (name + "_0") / "equity_curve.csv").equity.loc[gate.index]
        r = eq.pct_change().iloc[1:]
        cases[name] = (
            dict(name=name, net=net(r), dd=100 * (eq / eq.cummax() - 1).min()),
            r,
            eq.diff().iloc[1:],
        )
    original = (
        pd.read_csv(base / "comparison.csv")
        .query("k==0 and stress==False")
        .set_index("name")
    )
    for row in compare_accounts(cases, gate):
        for key, val in row.items():
            if key != "name":
                assert val == pytest.approx(
                    original.at[row["name"], key], abs=1e-10, rel=0
                )


def test_market_state_independent_check_fails_on_shifted_or_corrupted_input():
    from scripts.tech_regime_study import check_proxy

    idx = pd.bdate_range("2025-01-01", periods=72)
    a = pd.Series(np.arange(72) + 100.0, index=idx)
    stamps = idx[60:]
    aux = pd.DataFrame({"growth": a, "star": np.nan})
    b = pd.Series(0.6, index=stamps)
    market = pd.DataFrame(
        {
            "gate": 1.0,
            "size": 1.0,
            "vol": a.pct_change().rolling(20).std() * np.sqrt(252),
            "er": 1.0,
            "mode": "up",
            "breakout": True,
            "above": True,
        },
        index=stamps,
    )
    check_proxy(a, aux, b, market)
    with pytest.raises(ValueError):
        check_proxy(a, aux, b, market.iloc[1:])
    market.iloc[2, market.columns.get_loc("gate")] = 0
    with pytest.raises(ValueError):
        check_proxy(a, aux, b, market)
