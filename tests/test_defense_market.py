"""Calendar boundaries of the technology market and account diagnostics."""

import pandas as pd
import pytest


def test_windows_count_returns_keep_prior_close_and_use_percentage_points():
    from scripts.defense_market import windows

    dates = pd.bdate_range("2024-06-27", periods=5)
    p = pd.DataFrame(
        {"core": [100, 110, 90, 121, 99], "rest": [100, 90, 120, 81, 132]},
        index=dates,
    )
    result = windows(p, 2)
    assert list(result["start"]) == list(dates[:-2])
    assert list(result["end"]) == list(dates[2:])
    assert result.core.tolist() == pytest.approx([-10, 10, 10])
    assert result.core_minus_rest_pp.tolist() == pytest.approx([-30, 20, 0])
    with pytest.raises(ValueError):
        windows(p.iloc[[0, 0, 2]], 2)
    with pytest.raises(ValueError):
        windows(p.assign(core=[100, 110, None, 121, 99]), 2)


def test_june_weekend_uses_last_trading_close_and_excludes_last_signal():
    from scripts.defense_market import summer, signals

    dates = pd.bdate_range(end="2024-07-02", periods=65)
    ix = summer(dates, 2024, 2)
    assert list(ix.strftime("%Y-%m-%d")) == ["2024-06-28", "2024-07-01", "2024-07-02"]
    # T1 falls below both MAs. The last signal has no next return in this window.
    p = pd.DataFrame({"core": 100.0, "equal": 100.0, "ai": 100.0}, index=dates)
    p.loc[ix, ["core", "ai"]] = [[101, 101], [98, 98], [102, 102]]
    p.loc[ix, "equal"] = 102
    s = pd.DataFrame(
        {"gate": [1, 0, 1], "core_gate": [1, 0, 1], "breadth": [0.6, 0.5, 0.7]},
        index=ix,
    )
    result = signals(p, s, ix)
    assert result["core_strong"] == 1
    assert result["breadth_ge_half"] == 2
    assert result["breadth_ge_half_core_off"] == 1
    assert result["equal_on_core_off"] == 1
    with pytest.raises(ValueError):
        summer(dates, 2024, 3)
    with pytest.raises(ValueError):
        signals(p, s.assign(gate=1), ix)


def test_holdings_use_return_days_including_flat_and_final_close(tmp_path):
    from scripts.defense_market import account

    dates = pd.bdate_range("2026-06-29", periods=4)
    e = pd.DataFrame({"equity": [80, 100, 90, 108]}, index=dates)
    e.to_csv(tmp_path / "equity_curve.csv")
    w = pd.DataFrame(
        {"weight": [0.9, 0.25, 0.35]}, index=[dates[1], dates[3], dates[3]]
    )
    w.to_csv(tmp_path / "positions.csv")
    result, nav = account(tmp_path, dates[1:])
    assert result["net"] == pytest.approx(8)
    assert result["dd"] == pytest.approx(-10)
    assert result["exposure"] == pytest.approx(30)
    assert result["held"] == 1
    assert nav.index.equals(dates[1:])
    e.drop(dates[2]).to_csv(tmp_path / "equity_curve.csv")
    with pytest.raises(ValueError):
        account(tmp_path, dates[1:])
