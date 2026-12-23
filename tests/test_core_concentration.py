"""Paired path sensitivity and cross-checks for the core basket study."""

import numpy as np
import pandas as pd
import pytest

NAMES = ("jointrisk", "smoothrisk", "corerisk", "candidate")


def test_lower_losses_and_extra_gains_partition_account_differences():
    from scripts.core_concentration import _pair

    dates = pd.bdate_range("2026-01-01", periods=3)
    # A loses 2 then earns 12; B loses 10 then earns 9. A finishes 11 points ahead.
    a = pd.Series([-0.02, 12 / 98, 0.0], index=dates)
    b = pd.Series([-0.1, 0.1, 0.0], index=dates)
    stats = _pair(a, b, pd.Series({"000001": 11.0}))
    assert stats["less_loss_pp"] == pytest.approx(8.0)
    assert stats["more_gain_pp"] == pytest.approx(3.0)


@pytest.fixture
def accounts(tmp_path):
    dates = pd.bdate_range("2024-01-01", periods=122, name="date")
    pd.DataFrame({"gate": 1}, index=dates).to_csv(tmp_path / "state.csv")
    rel = np.ones(121)
    rel[:4] = [1.03, 1.02, 1.01, 0.995]
    rel[60:63] = [0.96, 0.97, 0.98]
    rel[-1] = 1.04  # tail outside two full 60-session windows
    daily, stocks = {}, {}
    for name in NAMES:
        path = tmp_path / (name + "_0")
        path.mkdir()
        factors = rel.copy() if name == "candidate" else np.ones(121)
        factors[0] *= 1.20
        equity = pd.Series(1e6 * np.r_[1, factors.cumprod()], index=dates)
        # One extra warm-up close. First state date anchors the period.
        equity.loc[pd.Timestamp("2023-12-29")] = 1e6
        equity.sort_index().rename("equity").to_csv(path / "equity_curve.csv")
        equity = equity.loc[dates]
        equity.pct_change().iloc[1:].rename("ret").to_csv(path / "return_audit.csv")
        pnl = equity.diff().iloc[1:]
        # +4pp from avoiding a loss, +3pp and +2pp from actual gains.
        legs = [0, 30000, 20000] if name == "candidate" else [-40000, 0, 0]
        rows = [(dates[1], f"{i:06d}", x) for i, x in enumerate(legs, 1) if x]
        pnl.iloc[0] -= sum(legs)
        rows.extend((d, "000004", x) for d, x in pnl.items() if x)
        ledger = pd.DataFrame(rows, columns=["date", "symbol", "pnl"])
        ledger.to_csv(path / "source_pnl.csv", index=False)
        daily[name] = ledger.groupby("date").pnl.sum()
        stocks[name] = ledger.groupby("symbol").pnl.sum()
    for key, table in [("date", daily), ("symbol", stocks)]:
        (pd.DataFrame(table).fillna(0) / 10000).to_csv(tmp_path / (key + "_pnl.csv"))
    return rel


def test_paired_compounding_and_additive_attribution(tmp_path, accounts):
    from scripts.core_concentration import study

    table = study(tmp_path, NAMES)
    assert len(pd.read_csv(tmp_path / "concentration.csv")) == len(table) == 12
    row = table.set_index(["name", "control"]).loc["candidate", "jointrisk"]
    rel = accounts
    assert row.relative_pct == pytest.approx(100 * (rel.prod() - 1))
    for key, removed in [
        ("ex1_pct", [-1]),
        ("ex3_pct", [-1, 0, 1]),
        ("ex_worst3_pct", [60, 61, 62]),
        ("ex_month_pct", [0, 1, 2, 3]),
    ]:
        assert row[key] == pytest.approx(100 * (np.delete(rel, removed).prod() - 1))
    assert row.best_month == "2024-01"
    assert (row.positive_months, row.months) == (2, 6)
    assert (row.positive_60d, row.windows_60d, row.tail_days) == (1, 2, 1)
    assert row.delta_pp == pytest.approx(120 * (rel.prod() - 1))
    assert row.top3_symbols == "000001|000002|000003"
    assert row.top3_pp == pytest.approx(9)
    assert row.ex_top3_pp == pytest.approx(row.delta_pp - 9)
    equal = table[table.name == "corerisk"]
    assert (equal.positive_months == 0).all()
    assert (equal.top3_pp == 0).all()


@pytest.mark.parametrize(
    "file,field",
    [
        ("symbol_pnl.csv", "candidate"),
        ("date_pnl.csv", "candidate"),
        ("candidate_0/return_audit.csv", "ret"),
        ("candidate_0/source_pnl.csv", "pnl"),
        ("candidate_0/equity_curve.csv", "equity"),
    ],
)
def test_offsetting_errors_cannot_hide_in_period_totals(
    tmp_path, accounts, file, field
):
    from scripts.core_concentration import study

    path = tmp_path / file
    frame = pd.read_csv(path, dtype={"symbol": str})
    frame.loc[2, field] += 1
    frame.loc[3, field] -= 1
    frame.to_csv(path, index=False)
    with pytest.raises(ValueError):
        study(tmp_path, NAMES)
    assert not (tmp_path / "concentration.csv").exists()


def test_missing_flat_state_day_rejected(tmp_path, accounts):
    from scripts.core_concentration import study

    path = tmp_path / "state.csv"
    pd.read_csv(path).drop(index=30).to_csv(path, index=False)
    with pytest.raises(ValueError):
        study(tmp_path, NAMES)
