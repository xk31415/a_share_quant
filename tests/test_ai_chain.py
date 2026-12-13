import numpy as np
import pandas as pd
import pytest

from scripts.ai_main import allocate, select, state


def test_state():
    a = np.arange(1.0, 62.0)
    assert state(np.array([a, a, a]), 0.7) == 1
    assert state(np.array([a, a, a]), 0.3) == 0.5
    assert state(np.array([a[::-1], a, a]), 0.8) == 0
    with pytest.raises(ValueError):
        state(np.array([a, a * np.nan]), 0.8)


def test_caps():
    targets = allocate({"x": ("a", 0.1), "y": ("a", 0.2), "z": ("b", 0.2)}, 0.5, 0.4)
    assert max(targets.values()) <= 0.12
    assert sum(targets.values()) <= 0.25
    assert targets["x"] > targets["y"]
    assert not allocate({"y": ("a", 0.2)}, 0, 0.3)


def test_selection():
    a = pd.DataFrame(
        {
            "score": range(10),
            "amount": range(10),
            "trend": [True] * 9 + [False],
            "vol": [0.2] * 10,
        },
        index=list("abcdefghij"),
    )
    groups = {"a": set("abcdefghij"), "b": set("fghij"), "c": set("ij")}
    assert len(select(groups, a, False)) == 6
    assert "j" not in select(groups, a, True)
    assert select(groups, a, True) == select(groups, a.iloc[::-1], True)


def test_features_no_future():
    from scripts.ai_main import features

    c = pd.DataFrame({"x": np.arange(1.0, 66.0), "y": np.arange(2.0, 67.0)})
    a = c * 100
    c.loc[23, "y"] = np.nan
    before = features(c, a, 60, {"x", "y"})
    assert before.index.tolist() == ["x"]
    c.loc[61:] = 1e7
    a.loc[61:] = 1e9
    pd.testing.assert_frame_equal(features(c, a, 60, {"x", "y"}), before)
    with pytest.raises(ValueError):
        features(c, a, 59, {"x"})


def test_control_start_unchanged():
    from scripts.risk_holdout import CUT, Fresh

    assert Fresh.signal_start == pd.Timestamp(CUT)


def test_chain_expiry_and_gate():
    from types import SimpleNamespace

    from scripts.ai_main import Chain

    dates = pd.bdate_range("2024-01-01", periods=63)
    syms = list("abcdef")
    c = pd.DataFrame({s: np.arange(1.0, 64.0) for s in syms}, index=dates)
    members = pd.DataFrame(
        {
            "symbol": syms,
            "chain": "chips",
            "start_date": dates[0],
            "end_date": [dates[60]] + [dates[-1]] * 5,
        }
    )
    t = SimpleNamespace(
        x=c.rename(columns={"a": "ai"}),
        offset=60,
        schedule={},
        members=members,
        amount=c,
        close=c,
        variant="full",
        diag=[],
        _blank=lambda *args, **kw: kw,
    )
    w, _ = Chain._build(t, dates[60], None, syms)
    assert set(w) == set("abc")
    w, _ = Chain._build(t, dates[61], None, list("acdef"))
    assert set(w) == {"c"}
    t.x.loc[dates[-1], "ai"] = 1
    assert not Chain._build(t, dates[-1], None, syms)[0]


def test_invalid_regime_data():
    with pytest.raises(ValueError):
        state(np.ones((2, 59)), 0.4)
    with pytest.raises(ValueError):
        allocate({"x": ("a", np.nan)}, 1, 0.3)


def test_old_control_replay():
    from scripts.compare_hype import ROOT

    old = ROOT / "results/tech_full/2025/dual"
    new = ROOT / "results/ai_chain/2026/dual"
    if not old.exists() or not new.exists():
        pytest.skip("requires both local 2026 research runs")
    for file in ["equity_curve.csv", "trades.csv", "positions.csv"]:
        assert (new / file).read_bytes() == (old / file).read_bytes()
