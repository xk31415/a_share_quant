"""Post-trade sensitivity on realized paths. No re-trading or out-of-sample claim."""

from pathlib import Path

import numpy as np
import pandas as pd

CONTROLS = ("jointrisk", "smoothrisk", "corerisk")
SEED = 1_000_000
PER_POINT = SEED / 100


def _dated(path):
    table = pd.read_csv(path, index_col=0)
    dates = pd.to_datetime(table.index, errors="raise")
    if dates.hasnans or not dates.is_unique or not dates.is_monotonic_increasing:
        raise ValueError((path, "invalid trading dates"))
    table.index = dates
    return table


def _check(left, right, source, atol=1e-8):
    if not left.index.equals(right.index) or not np.allclose(
        left, right, atol=atol, rtol=0
    ):
        raise ValueError((source, "calendar or P&L mismatch"))


def _account(path, dates, daily, stocks):
    """Reconcile the realized series, including zero P&L on days absent from ledgers."""
    equity = _dated(path / "equity_curve.csv").equity
    if (
        not equity.index[-len(dates) :].equals(dates)
        or not equity.loc[: dates[0]].eq(SEED).all()
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
    ):
        raise ValueError((path, "calendar, warm-up or equity mismatch"))
    nav = equity.loc[dates]
    ret = nav.pct_change(fill_method=None).iloc[1:]
    _check(ret, _dated(path / "return_audit.csv").ret, path, 1e-10)
    pnl = nav.diff().iloc[1:] / PER_POINT
    _check(pnl, daily.reindex(ret.index, fill_value=0), path)
    ledger = pd.read_csv(path / "source_pnl.csv", dtype={"symbol": str})
    ledger["date"] = pd.to_datetime(ledger.date)
    if (
        ledger.duplicated(["date", "symbol"]).any()
        or not ledger.date.isin(daily.index).all()
        or not ledger.symbol.isin(stocks.index).all()
        or not np.isfinite(ledger.pnl).all()
    ):
        raise ValueError((path, "invalid source attribution"))
    for key, reported in (("date", daily), ("symbol", stocks)):
        actual = ledger.groupby(key).pnl.sum() / PER_POINT
        _check(reported, actual.reindex(reported.index, fill_value=0), path)
    if not np.isclose(stocks.sum(), pnl.sum(), atol=1e-8, rtol=0):
        raise ValueError((path, "stock attribution mismatch"))
    return ret


def _pair(r, c, delta):
    """Compound paired growth ratios. Stock attribution uses initial-capital points."""
    ratio = (1 + r) / (1 + c)
    months = ratio.groupby(ratio.index.to_period("M")).prod()
    best_month = months.idxmax()
    best = ratio.nlargest(3).index
    worst = ratio.nsmallest(3).index
    # Start at first return. Keep partial calendar months, omit the final short block.
    n, tail = divmod(len(ratio), 60)
    blocks = ratio.to_numpy()[: 60 * n].reshape(n, 60).prod(axis=1)
    advantage = 100 * ((1 + r).prod() - (1 + c).prod())
    if not np.isclose(delta.sum(), advantage, atol=1e-8, rtol=0):
        raise ValueError("paired stock attribution mismatch")
    # Rebase to each account's actual daily opening wealth. Classify changes
    # independently, including dates when one account gains and the other loses.
    a, b = (100 * x * (1 + x).cumprod().shift(fill_value=1.0) for x in (r, c))
    losses = a.clip(upper=0).sum() - b.clip(upper=0).sum()
    gains = a.clip(lower=0).sum() - b.clip(lower=0).sum()
    if abs(losses + gains - advantage) > 1e-8:
        raise ValueError("unbalanced gains and losses")
    positive = delta[delta > 1e-10].sort_index()
    top = positive.nlargest(3)
    return dict(
        relative_pct=100 * (ratio.prod() - 1),
        ex1_pct=100 * (ratio.drop(best[:1]).prod() - 1),
        ex3_pct=100 * (ratio.drop(best).prod() - 1),
        ex_worst3_pct=100 * (ratio.drop(worst).prod() - 1),
        ex_month_pct=100 * (months.drop(best_month).prod() - 1),
        best3_dates="|".join(best.strftime("%Y-%m-%d")),
        worst3_dates="|".join(worst.strftime("%Y-%m-%d")),
        best_month=str(best_month),
        positive_months=int((months > 1 + 1e-12).sum()),
        months=len(months),
        positive_60d=int((blocks > 1 + 1e-12).sum()),
        windows_60d=n,
        tail_days=tail,
        delta_pp=advantage,
        less_loss_pp=losses,
        more_gain_pp=gains,
        positive_pp=positive.sum(),
        top3_symbols="|".join(top.index),
        top3_pp=top.sum(),
        ex_top3_pp=advantage - top.sum(),
    )


def study(base: Path, names: tuple[str, ...]) -> pd.DataFrame:
    """Compare regular accounts after audit_account and attribution_for have run."""
    if len(names) != len(set(names)) or not set(CONTROLS).issubset(names):
        raise ValueError("missing control or duplicate account")
    dates = _dated(base / "state.csv").index
    daily = _dated(base / "date_pnl.csv")
    stocks = pd.read_csv(base / "symbol_pnl.csv", dtype={"symbol": str}).set_index(
        "symbol"
    )
    if (
        len(dates) < 4
        or not daily.index.isin(dates[1:]).all()
        or not stocks.index.is_unique
        or stocks.index.hasnans
    ):
        raise ValueError("invalid coverage or duplicate stock")
    returns = {
        name: _account(base / (name + "_0"), dates, daily[name], stocks[name])
        for name in names
    }
    rows = []
    for name in names:
        for control in CONTROLS:
            pair = _pair(
                returns[name], returns[control], stocks[name] - stocks[control]
            )
            rows.append(dict(name=name, control=control, **pair))
    table = pd.DataFrame(rows)
    table.to_csv(base / "concentration.csv", index=False)
    return table
