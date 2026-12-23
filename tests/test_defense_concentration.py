"""Realized account concentration uses currency P&L and actual closing positions."""

import pandas as pd
import pytest


def _account(base, name, cash=False):
    path = base / (name + "_0")
    path.mkdir()
    dates = pd.bdate_range("2026-01-02", periods=7)
    pd.DataFrame({"date": dates}).to_csv(base / "state.csv", index=False)
    # The first positive day has a higher return but a smaller gain than day 5.
    values = [1000] * 7 if cash else [1000, 1100, 1050, 1350, 1470, 1580, 1580]
    pd.DataFrame(
        {"trade_date": dates, "equity": [1000 * value for value in values]}
    ).to_csv(path / "equity_curve.csv", index=False)
    rows, ledger = [], []
    if not cash:
        # All five sold on day 5. Day 6 is entirely cash and has no ledger rows.
        for i, date in enumerate(dates[1:6]):
            for j, weight in enumerate([0.4, 0.2, 0.1, 0.05, 0.05]):
                symbol = f"{j:06d}"
                if i < 4:
                    rows.append((date, symbol, weight))
                pnl = (values[i + 1] - values[i]) * 1000 if i == j else 0
                ledger.append((date, symbol, "AABCD"[j], pnl))
    pd.DataFrame(rows, columns=["trade_date", "symbol", "weight"]).to_csv(
        path / "positions.csv", index=False
    )
    pd.DataFrame(ledger, columns=["date", "symbol", "theme", "pnl"]).to_csv(
        path / "source_pnl.csv", index=False
    )
    return path


def test_net_sources_and_counterfactuals_use_distinct_rankings(tmp_path):
    from scripts.defense_concentration import study

    _account(tmp_path, "active")
    _account(tmp_path, "cash", cash=True)
    result = study(tmp_path, ("active", "cash")).set_index("name")
    assert list(result.index) == ["active", "cash"]
    row = result.loc["active"]
    assert row.net_pct == pytest.approx(58)
    assert row.day_gain_yuan == row.stock_gain_yuan == 630000
    assert row.day_loss_yuan == row.stock_loss_yuan == -50000
    assert row.day_top3_share_pct == pytest.approx(530 / 630 * 100)
    assert row.stock_top3_share_pct == pytest.approx(530 / 630 * 100)
    assert row.theme_top3_share_pct == pytest.approx(530 / 580 * 100)
    assert row.stock_top3_pp == 53
    assert row.top3_symbols == "000002|000003|000004"
    assert row.ex3_stocks_pp == pytest.approx(5)
    assert row.top3_dates == "2026-01-07|2026-01-08|2026-01-09"
    assert row.best3_dates == "2026-01-07|2026-01-05|2026-01-08"
    assert row.ex3_days_pct == pytest.approx(100 * (1050 / 1100 * 1580 / 1470 - 1))
    assert (row.days, row.holding_days, row.mean_positions) == (6, 4, 5)
    assert row.mean_top3_share_pct == pytest.approx(87.5)
    assert row.mean_hhi == pytest.approx(0.215 / 0.64)
    assert row.mean_exposure_pct == pytest.approx(80 * 4 / 6)
    cash = result.loc["cash"]
    assert cash.ex3_days_pct == cash.ex3_stocks_pp == cash.holding_days == 0
    assert pd.isna(cash.mean_hhi) and pd.isna(cash.stock_top3_share_pct)
    assert (tmp_path / "profit_profile.csv").is_file()
    sources = pd.read_csv(tmp_path / "profit_sources.csv")
    totals = sources.loc[sources.name == "active"].groupby("kind").pnl_yuan.sum()
    assert totals.to_dict() == dict(day=580000, stock=580000, theme=580000)


@pytest.mark.parametrize(
    "problem", ["amount", "missing_sale", "theme", "duplicate", "weight"]
)
def test_bad_second_account_prevents_partial_output(tmp_path, problem):
    from scripts.defense_concentration import study

    _account(tmp_path, "good")
    path = _account(tmp_path, "bad")
    file = path / ("positions.csv" if problem == "weight" else "source_pnl.csv")
    frame = pd.read_csv(file, dtype={"symbol": str})
    if problem == "amount":
        frame.loc[0, "pnl"] += 1
    elif problem == "missing_sale":
        frame = frame.drop(20)  # Even zero P&L on the sale date needs a row.
    elif problem == "theme":
        frame.loc[10, "theme"] = "D"
    elif problem == "duplicate":
        frame = pd.concat([frame, frame.iloc[[1]]])
    elif problem == "weight":
        frame.loc[0, "weight"] = 0.9
    frame.to_csv(file, index=False)
    with pytest.raises(ValueError):
        study(tmp_path, ("good", "bad"))
    assert not list(tmp_path.glob("profit_*.csv"))
