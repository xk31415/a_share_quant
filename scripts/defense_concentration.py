"""Absolute net P&L concentration on realized paths, without simulated re-trading."""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.core_concentration import PER_POINT, SEED, _check, _dated


def _read_positions(path, dates):
    positions = pd.read_csv(path / "positions.csv", dtype={"symbol": str}).rename(
        columns={"trade_date": "date"}
    )
    ledger = pd.read_csv(path / "source_pnl.csv", dtype={"symbol": str, "theme": str})
    for table, col in ((positions, "weight"), (ledger, "pnl")):
        table["date"] = pd.to_datetime(table.date)
        table[col] = pd.to_numeric(table[col], errors="raise")
        if (
            not table.date.isin(dates).all()
            or table.duplicated(["date", "symbol"]).any()
            or table.symbol.fillna("").str.strip().eq("").any()
            or not np.isfinite(table[col]).all()
        ):
            raise ValueError((path, "invalid positions or source ledger", col))
    if (
        positions.weight.le(0).any()
        or positions.groupby("date").weight.sum().gt(1 + 1e-8).any()
        or ledger.theme.fillna("").str.strip().eq("").any()
    ):
        raise ValueError((path, "invalid exposure or missing entry theme"))

    # A sale still earns overnight P&L. Identify one continuous holding spell
    # by following each closing position to the next observation, including exit.
    owned = set(zip(positions.date, positions.symbol))
    following = dict(zip(dates, dates[1:]))
    carried = {(following[d], s): (d, s) for d, s in owned if d in following}
    themes = ledger.set_index(["date", "symbol"]).theme.to_dict()
    if owned.union(carried) != themes.keys() or any(
        themes[key] != themes[prev] for key, prev in carried.items()
    ):
        raise ValueError((path, "source coverage or entry theme mismatch"))
    return positions, ledger


def _weights(positions, days):
    """Average invested-day concentration, normalizing by invested NAV each day."""
    weights = positions.sort_values("weight", ascending=False).set_index("date").weight
    total = weights.groupby(level=0).sum()
    share = weights / total.reindex(weights.index)
    largest = share.groupby(level=0).head(3).groupby(level=0).sum()
    return dict(
        holding_days=len(total),
        mean_exposure_pct=100 * total.sum() / days,
        mean_positions=weights.groupby(level=0).size().mean(),
        mean_hhi=share.pow(2).groupby(level=0).sum().mean(),
        mean_top3_share_pct=100 * largest.mean(),
        max_weight_pct=100 * weights.max(),
    )


def _sources(row, details, kind, amounts):
    """Rank net contributors by yuan, breaking ties by date, code or theme."""
    ranked = amounts.sort_index().sort_values(ascending=False, kind="stable")
    positive = ranked[ranked > 0]
    gain = positive.sum()
    top = positive.head(3)
    row[kind + "_gain_yuan"] = gain
    row[kind + "_loss_yuan"] = ranked[ranked < 0].sum()
    row[kind + "_top3_share_pct"] = 100 * top.sum() / gain if gain else np.nan
    row[kind + "_top3_pp"] = top.sum() / PER_POINT
    label = {"day": "top3_dates", "stock": "top3_symbols", "theme": "top3_themes"}
    row[label[kind]] = "|".join(top.index.astype(str))
    for rank, (key, pnl) in enumerate(ranked.items(), 1):
        details.append(
            dict(
                name=row["name"],
                kind=kind,
                source=key.date().isoformat() if kind == "day" else key,
                rank=rank,
                pnl_yuan=pnl,
                contribution_pp=pnl / PER_POINT,
            )
        )


def _account(path, name, dates, details):
    equity = _dated(path / "equity_curve.csv").equity
    if (
        not equity.index[-len(dates) :].equals(dates)
        or not equity.loc[: dates[0]].eq(SEED).all()
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
    ):
        raise ValueError((path, "calendar, warm-up or equity mismatch"))
    nav = equity.loc[dates]
    pnl = nav.diff().iloc[1:]
    positions, ledger = _read_positions(path, pnl.index)
    actual = ledger.groupby("date").pnl.sum().reindex(pnl.index, fill_value=0)
    _check(pnl, actual, path, atol=1e-5)
    # Stress by the best positive percentage returns. This can differ from
    # the ranking by absolute daily P&L when the capital base changes.
    ret = nav.pct_change(fill_method=None).iloc[1:]
    best = ret[ret > 0].nlargest(3).index
    row = dict(
        name=name,
        days=len(pnl),
        net_pct=(nav.iloc[-1] - SEED) / PER_POINT,
        best3_dates="|".join(best.strftime("%Y-%m-%d")),
        ex3_days_pct=100 * ((1 + ret.drop(best)).prod() - 1),
        **_weights(positions, len(pnl)),
    )
    _sources(row, details, "day", pnl)
    _sources(row, details, "stock", ledger.groupby("symbol").pnl.sum())
    _sources(row, details, "theme", ledger.groupby("theme").pnl.sum())
    row["ex3_stocks_pp"] = row["net_pct"] - row["stock_top3_pp"]
    return row


def study(base: Path, names: tuple[str, ...]) -> pd.DataFrame:
    """Summarize regular <name>_0 accounts. Validate every account before output."""
    dates = _dated(base / "state.csv").index
    if len(dates) < 2 or not names or len(set(names)) != len(names):
        raise ValueError("missing calendar, missing or duplicate account")
    details = []
    profile = pd.DataFrame(
        [_account(base / (name + "_0"), name, dates, details) for name in names]
    )
    profile.to_csv(base / "profit_profile.csv", index=False)
    pd.DataFrame(details).to_csv(base / "profit_sources.csv", index=False)
    return profile
