"""Offline research rules. Prices and book values are known at the signal close."""

import numpy as np
import pandas as pd
import pytest


def test_confirmation_needs_price_momentum_and_participation():
    from scripts.rebound_joint import confirmed

    assert confirmed(101, 100, 99, 0.50)
    assert not confirmed(100, 100, 99, 0.80)
    assert not confirmed(101, 100, 101, 0.80)
    assert not confirmed(102, 100, 99, 0.49)
    with pytest.raises(ValueError):
        confirmed(101, float("nan"), 99, 0.6)


def test_no_increase_on_flat_equity_or_unconfirmed_price():
    from scripts.rebound_joint import Stage

    p = Stage()
    assert p.step(0.4, 100, 1e6, 0.5) == 0.2
    assert p.step(0.5, 101, 1e6, 0.6) == 0.25
    assert p.step(0.5, 102, 1e6, 0.6) == 0.25
    assert p.step(0.5, 99, 1001000, 0.6) == 0.25
    assert p.step(0.5, 102, 1001000, 0.6) == 0.75
    assert p.step(0.8, 102, 999990, 0.6) == 0.4


def test_stage_resets_on_exit_and_respects_half_budget():
    from scripts.rebound_joint import Stage

    p = Stage()
    assert p.step(1, 100, 100, 0.6) == 0.5
    assert p.step(1, 101, 101, 0.6) == 0.5
    assert p.step(1, 102, 102, 0.6) == 1
    assert p.step(0, 103, 103, 0.6) == 0
    assert p.step(1, 104, 104, 0.6) == 0.5
    with pytest.raises(ValueError):
        p.step(1, 0, 100, 0.5)


def test_tech_index_no_backfill_and_no_ai_input():
    from scripts.rebound_joint import tech_index

    x = pd.DataFrame(
        {
            "growth": [100, 110, 110, 121],
            "star": [np.nan, np.nan, 100, 120],
            "ai": [2, 3, 4, 5],
        }
    )
    expected = [1, 1.1, 1.1, 1.265]
    assert np.allclose(tech_index(x), expected)
    x["ai"] *= 2
    assert np.allclose(tech_index(x.iloc[:3]), expected[:3])
    x.loc[3, "star"] = np.nan
    with pytest.raises(ValueError):
        tech_index(x)


def test_wide_selection_ranks_groups_before_duplicate_suppression():
    from scripts.rebound_joint import broad_select
    from a_share_quant.strategies.ai_chain import select

    g = {
        "a": set("abcde"),
        "b": set("bcdef"),
        "c": set("efghi"),
        "d": set("mnoab"),
        "thin": set("mn"),
    }
    f = pd.DataFrame(
        {"score": range(12), "trend": [True] * 12, "vol": [0.2] * 12},
        index=list("abcdefghimno"),
    )
    pairs = pd.DataFrame(
        [(s, k) for k, m in g.items() for s in m] + [("m", "d")],
        columns=["symbol", "theme"],
    )
    assert broad_select(pairs, f) == select(g, f, True)
    assert broad_select(pairs.sample(frac=1, random_state=3), f) == select(g, f, True)


def test_five_day_event_anchors_overlap_and_pending():
    from scripts.rebound_events import windows

    idx = pd.bdate_range("2026-01-01", periods=13)
    eq = pd.Series(np.arange(100, 113), index=idx)
    active = pd.Series([0, 0.1, 0.2, 0.3, 0.2, 0.1] + [0] * 7, index=idx)
    events = windows(idx[[1, 2, 6, 11]], eq, active)
    assert list(events.status) == ["full", "overlap", "full", "pending"]
    assert np.allclose(events.loc[events.status.eq("full"), "net_pct"], [5, 500 / 105])
    assert np.allclose(events.loc[events.status.eq("full"), "active_pct"], [18, 0])


def test_quick_loss_requires_actual_exit_and_counts_final_open_trade():
    from scripts.rebound_churn import spells

    idx = pd.bdate_range("2026-01-01", periods=10)
    e = pd.Series([100, 98, 99, 99, 97, 96, 96, 96, 96, 95], index=idx)
    held = pd.Series(
        [False, True, False, False, True, False, False, False, False, True], index=idx
    )
    data = spells(e, held, pd.Series(0.1, index=idx))
    assert list(data.complete) == [True, True, False]
    assert list(data.reentry) == [True, True, False]
    assert data.loc[0, "net_pct"] == pytest.approx(-1)
    assert data.loc[0, "cost"] == pytest.approx(0.2)
    assert pd.isna(data.loc[2, "net_pct"])


def test_regime_limit_overrides_only_the_corresponding_market_filter():
    from scripts.rebound_joint_study import limit

    g = pd.Series([0.0, 0.0, 0.5, 1.0])
    b = pd.Series([0.2, 0.5, 0.65, 0.45])
    m = pd.DataFrame(
        dict(
            confirm=[False, True, True, False],
            tech_gate=[0.5, 1.0, 0.0, 0.0],
            free_gate=[1.0, 0.5, 0.5, 0.0],
            smooth=[0.2, 0.3, 0.8, 1.0],
        )
    )
    assert list(limit("jointrisk", g, b, m)) == [0.0, 0.0, 0.5, 1.0]
    assert list(limit("confirmrisk", g, b, m)) == [0.0, 0.5, 0.5, 1.0]
    assert list(limit("breadthrisk", g, b, m)) == [0.0, 0.5, 1.0, 0.5]
    assert list(limit("freerisk", g, b, m)) == [1.0, 0.5, 0.5, 0.5]
    with pytest.raises(ValueError):
        limit("other", g, b, m)


def test_original_audit_unchanged(tmp_path):
    import shutil
    from pathlib import Path
    from scripts.ai_ma60_study import audit, period, read

    base = Path("results/ai_ma60_joint/2026")
    if not (base / "comparison.csv").is_file():
        pytest.skip("local MA60 study required")
    p = base / "smoothrisk_0"
    for f in (
        "equity_curve.csv",
        "positions.csv",
        "signals.csv",
        "trades.csv",
        "metrics.json",
    ):
        shutil.copyfile(p / f, tmp_path / f)
    folder, days, offset = period("2026")
    audit(
        tmp_path,
        folder,
        days,
        offset,
        read(base / "state.csv").gate,
        "smoothrisk",
        0,
        0.00075,
    )
    assert (tmp_path / "return_audit.csv").read_bytes() == (
        p / "return_audit.csv"
    ).read_bytes()


def test_two_day_wait_rejects_first_day_and_forgets_a_break():
    from scripts.rebound_wait import Persistence

    p = Persistence()
    assert [p.step(x) for x in (True, True, False, True, False, True, True)] == [
        False,
        True,
        False,
        False,
        False,
        False,
        True,
    ]


def test_exposure_diagnostics_pair_signal_with_next_close_only():
    from scripts.rebound_joint_study import paired_effect

    idx = pd.bdate_range("2026-02-01", periods=4)
    target = pd.Series([0, 0.2, 0.1, 0.9], index=idx)
    pnl = pd.Series([-10000.0, 25000.0, 1000.0], index=idx[1:])
    active = pd.Series([0.02, 0.18, 0.07], index=idx[1:])
    cond = pd.Series([False, True, False, True], index=idx)
    row = paired_effect(cond, target, active, pnl)
    assert row["sessions"] == 1
    assert row["target_pct"] == 20 and row["actual_pct"] == 18 and row["pnl_pp"] == 2.5
    with pytest.raises(ValueError):
        paired_effect(cond, target, active, pnl.iloc[:-1])
