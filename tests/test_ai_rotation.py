import numpy as np
import pandas as pd
import pytest

from scripts.ai_rotation import core, risk_budget, weights


def test_risk():
    assert risk_budget(np.arange(100.0, 161.0)) == 1
    assert risk_budget(np.r_[np.ones(60) * 100, 85]) <= 0.5
    with pytest.raises(ValueError):
        risk_budget(np.ones(60))


def test_modules():
    b = {i: ("x", 0.2) for i in range(3)}
    assert sum(weights("gate", b, 0.5, 0.2).values()) == 0.5
    assert weights("mix", b, 0, 1) == {}
    assert sum(weights("risk", b, 0, 1).values()) <= 1 / 3
    assert weights("mix", b, 0.5, 0.7) == weights("mix2", b, 0.5, 0.7)
    with pytest.raises(ValueError):
        weights("invalid", b, 1, 1)


def test_core():
    c = pd.DataFrame({i: np.linspace(1.0, i + 2, 61) for i in range(10)})
    a = c * 100
    from scripts.ai_main import features

    f = features(c, a, 60, set(c))
    g = {"b": set(range(10)), "a": set(range(10))}
    s = core(g, f, c, a.tail(20))
    assert len(s) == 6 and 9 in s
    assert s == core(g, f.iloc[::-1], c, a.tail(20))


def test_drawdown_boundary():
    assert risk_budget(np.r_[np.ones(45) * 100, np.ones(16) * 90]) == 0.5


def test_future_data_ignored():
    from types import SimpleNamespace

    from scripts.ai_main import features
    from scripts.ai_rotation import Rotation

    c = pd.DataFrame({i: np.linspace(1.0, i + 2, 70) for i in range(12)})
    a = c * 100
    f = features(c, a, 60, set(c))
    g = {"chips": set(c)}
    t = SimpleNamespace(close=c, amount=a)
    before = Rotation.additional_books(t, 60, g, f)
    a.loc[61:, 0] = 1e8
    c.loc[61:, 0] = 1e8
    assert before == Rotation.additional_books(t, 60, g, f)


def test_rotation_reproduces_previous_files():
    from pathlib import Path

    old = Path("results/ai_chain/2026")
    new = Path("results/ai_rotation/2026")
    if not old.exists() or not new.exists():
        pytest.skip("requires local 2026 baseline files")
    for f in [
        "rotation/equity_curve.csv",
        "rotation/positions.csv",
        "rotation/trades.csv",
        "rotation/signals.csv",
        "state.csv",
        "indices.csv",
    ]:
        assert (old / f).read_bytes() == (new / f).read_bytes()


def test_invalid_delay(tmp_path):
    from scripts.ai_main import run

    for delay in [-1, 5, 1.5]:
        with pytest.raises(ValueError, match="delay"):
            run("invalid", tmp_path, delay=delay)


def test_reject_nonfinite_history():
    with pytest.raises(ValueError):
        risk_budget(np.r_[np.ones(60), np.nan])
    with pytest.raises(ValueError):
        weights("risk", {"x": ("a", 0)}, 1, np.nan)
