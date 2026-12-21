import numpy as np
import pandas as pd
import pytest


def test_early_entry_needs_actual_fill_and_excludes_last_signal():
    from scripts.ai_ma60_events import analyze

    idx = pd.bdate_range("2026-01-01", periods=5)
    gate = pd.Series([0, 0, 0.5, 0, 0], index=idx)
    eq = pd.Series([100, 101, 103, 100, 99], index=idx)
    held = pd.Series([False, True, True, False, True], index=idx)
    bought = pd.Series([False, True, False, False, True], index=idx)
    stats, events, _ = analyze(gate, eq, held, bought)
    assert (stats["entries"], stats["recovered"], stats["pending"]) == (2, 1, 1)
    assert stats["captured"] == 1
    assert events.iloc[0].net_pct == pytest.approx(3)
    assert stats["lead_median"] == 2


def test_smooth_gate_is_continuous_at_slow_average():
    from scripts.ai_ma60_joint import smooth

    small = smooth(-1e-8, 0, 0, 0.5, 0.3)
    large = smooth(1e-8, 0, 0, 0.5, 0.3)
    assert 0 < small < large < 1 and large - small < 1e-5
    assert smooth(-0.5, -0.1, -0.1, 0, 0.2) == 0
    with pytest.raises(ValueError):
        smooth(0, 0, 0, np.nan, 0.3)


def test_chain_filter_does_not_refill_or_reassign_overlaps():
    from scripts.ai_ma60_joint import filtered
    from scripts.ai_hybrid import weights

    sleeves = [{"a": ("chip", 0.2), "b": ("model", 0.2)}, {"a": ("model", 0.2)}]
    kept = filtered(sleeves, 0.2, {"chip"})
    expected = weights("jointrisk", sleeves[:1], {}, 0.5, 0.2)
    assert kept == {"a": expected["a"]}
    assert filtered(sleeves, 0.2, set()) == {}


def test_probe_waits_for_confirmation_and_resets_after_exit():
    from scripts.ai_ma60_joint import Probe

    p = Probe()
    assert p.step(100, 97, 95, 96, 0.6) == 0.2
    assert p.step(101, 97, 95, 96, 0.6) == 0.2
    assert p.step(103, 97, 95, 96, 0.6) == 0.5
    assert p.step(99, 97, 95, 96, 0.6) == 0
    assert p.step(100, 97, 95, 96, 0.6) == 0.2
    assert p.step(101, 97, 95, 96, 0.3) == 0


def test_sparse_and_relative_chain_filter():
    from scripts.ai_ma60_joint import strong_chains

    syms = list("abcdef")
    c = pd.DataFrame({s: np.arange(100, 121) for s in syms})
    f = pd.DataFrame({"above": [True, True, True, True, False, False]}, index=syms)
    groups = {"enough": set(syms), "thin": set("abcd")}
    assert strong_chains(c, f, groups, 0.1) == {"enough"}
    assert not strong_chains(c, f, groups, 0.21)
    c.loc[20, :] = 114
    assert not strong_chains(c, f, groups, 0.1)


def test_entry_liquidity_excludes_execution_day_and_carries_until_sale():
    from scripts.ai_ma60_study import liquidity

    idx = pd.bdate_range("2025-01-01", periods=25)
    amount = pd.DataFrame({"a": [5e7] * 20 + [4e10] * 5}, index=idx)
    pnl = pd.DataFrame({"date": idx[[20, 21, 23]], "symbol": ["a"] * 3})
    assert liquidity(pnl, amount).tolist() == ["low", "low", "high"]
    with pytest.raises(ValueError):
        liquidity(pnl, amount.drop(index=idx[20]))


def test_recovery_excludes_stuck_stock_from_active_exposure(tmp_path):
    from scripts.ai_ma60_events import account

    days = pd.bdate_range("2023-01-02", periods=3, name="trade_date")
    gate = pd.Series([0.5, 0, 0.5], index=days)
    pd.DataFrame({"equity": [100, 99, 97]}, index=days).to_csv(
        tmp_path / "equity_curve.csv"
    )
    pd.DataFrame(
        {
            "symbol": ["000001", "000001", "000002"],
            "shares": [100, 100, 100],
            "weight": [0.05, 0.05, 0.03],
        },
        index=days[[1, 2, 2]],
    ).to_csv(tmp_path / "positions.csv")
    pd.DataFrame(
        {
            "symbol": ["000001", "000002"],
            "direction": ["buy", "buy"],
            "shares": [100, 100],
        },
        index=days[1:],
    ).to_csv(tmp_path / "trades.csv")
    pd.DataFrame(
        {
            "symbol": ["000001", "000002"],
            "selected": [True, True],
            "weight": [0.06, 0.04],
        },
        index=days[:2],
    ).to_csv(tmp_path / "signals.csv")
    (tmp_path / "metrics.json").write_text(
        '{"aligned":{"buy_fills":2,"held_days":2,"days":2}}'
    )
    summary, _, crossings = account(tmp_path, gate)
    assert summary["entries"] == 0 and summary["intended"] == 1
    assert crossings.iloc[0].active_weight_pct == pytest.approx(3)
    assert summary["median_weight_pct"] == pytest.approx(3)
