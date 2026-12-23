"""Diagnose 2026 H2 after replay. All *_pp use the account's June 30 closing NAV."""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.core_concentration import SEED, _check, _dated

ANCHOR = pd.Timestamp("2026-06-30")
RESET = 116
KEYS = ["trade_date", "symbol"]
PARTS = ["night", "day", "fees", "slip"]


def _book(path, file, dates):
    frame = pd.read_csv(path / file, dtype={"symbol": str}, parse_dates=["trade_date"])
    if (
        not frame.trade_date.isin(dates).all()
        or frame.symbol.isna().any()
        or frame.duplicated(KEYS).any()
        or not np.isfinite(frame.shares.to_numpy(float)).all()
        or not frame.shares.ge(0).all()
    ):
        raise ValueError((path, file, "invalid dates, symbols or shares"))
    return frame.sort_values(KEYS)


def _account(path, dates, k):
    eq = _dated(path / "equity_curve.csv").equity
    audit = _dated(path / "return_audit.csv")
    if (
        not eq.index[-len(dates) :].equals(dates)
        or not eq.loc[: dates[k]].eq(SEED).all()
        or not np.isfinite(eq).all()
        or not eq.gt(0).all()
        or not np.isfinite(audit[PARTS + ["ret", "diff"]]).all().all()
        or not audit[["fees", "slip"]].ge(0).all().all()
        or not audit["diff"].abs().le(1e-10).all()
    ):
        raise ValueError((path, "bad equity, reset or audit"))
    eq = eq.loc[dates]
    _check(eq.pct_change().iloc[1:], audit.ret, path, 1e-10)
    _check(audit.ret, audit.night + audit.day - audit.fees - audit.slip, path, 1e-10)

    pos = _book(path, "positions.csv", dates[k + 1 :])
    orders = _book(path, "trades.csv", dates[k + 1 :])
    fills = orders[orders.shares.gt(0)]
    exposure = pos.groupby("trade_date").weight.sum().reindex(dates, fill_value=0.0)
    if (
        not pos.shares.gt(0).all()
        or not pos.weight.between(0, 1, inclusive="right").all()
        or not exposure.le(1 + 1e-8).all()
        or not orders.direction.isin(["buy", "sell"]).all()
        or not np.isfinite(orders[["cost", "price"]].to_numpy(float)).all()
        or not orders.cost.ge(0).all()
        or not fills.price.gt(0).all()
        or not orders.loc[orders.shares.eq(0), "cost"].eq(0).all()
    ):
        raise ValueError((path, "bad positions or trades"))
    fees = fills.groupby("trade_date").cost.sum().reindex(audit.index, fill_value=0.0)
    _check(fees.astype(float), audit.fees * eq.shift().iloc[1:], path, 1e-6)
    if (
        audit.night[exposure.shift().iloc[1:].eq(0)].ne(0).any()
        or audit.day[exposure.iloc[1:].eq(0)].ne(0).any()
        or audit.slip[~audit.index.isin(fills.trade_date)].ne(0).any()
    ):
        raise ValueError((path, "returns without holdings or slippage without fills"))

    # This engine keeps share counts constant across ex-rights and adjusts marks.
    signed = fills.shares.where(fills.direction.eq("buy"), -fills.shares)
    flow = fills.assign(q=signed).pivot(
        index="trade_date", columns="symbol", values="q"
    )
    book = pos.pivot(index="trade_date", columns="symbol", values="shares")
    held = book.reindex(dates).fillna(0).astype(float)
    actual = flow.reindex(dates).fillna(0).astype(float).cumsum()
    if not held.equals(actual):
        raise ValueError((path, "fills do not match the closing book"))

    idx = dates[RESET + 1 :]
    daily = pd.DataFrame(index=idx)
    daily["equity"] = eq
    daily["prev"] = eq.shift()
    daily["ret_pct"] = 100 * audit.ret
    daily["net_pp"] = 100 * eq.diff() / eq[ANCHOR]
    for key in PARTS:
        daily[key + "_pp"] = audit[key] * daily.prev * 100 / eq[ANCHOR]
    daily["fees_yuan"] = fees
    daily["slip_yuan"] = audit.slip * daily.prev
    daily["exposure_pct"] = 100 * exposure
    daily["prev_exposure_pct"] = 100 * exposure.shift()
    daily["stocks"] = held.gt(0).sum(axis=1)
    symbols = (
        pos.groupby("trade_date").symbol.agg("|".join).reindex(dates, fill_value="")
    )
    daily["symbols"] = symbols
    daily["prev_symbols"] = symbols.shift()
    buys = fills[fills.direction.eq("buy") & fills.trade_date.isin(idx)].copy()
    prior = held.shift()
    buys["add_to_existing"] = [
        prior.at[d, s] > 0 for d, s in buys[KEYS].itertuples(index=False)
    ]
    buys["repeat_buy"] = buys.symbol.duplicated()
    return daily, buys


def _summarize(d):
    """Reset drawdown and net_pct locally. Keep contributions on the H2 base."""
    start = d.prev.iloc[0]
    peak = d.equity.cummax().clip(lower=start)
    dd = 100 * (d.equity / peak - 1)
    end = dd.idxmin()
    highs = d.equity.loc[:end].eq(peak.loc[end])
    begin = highs[highs].index[-1] if highs.any() else d.prev_date.iloc[0]
    stats = dict(
        days=len(d),
        start_equity=start,
        end_equity=d.equity.iloc[-1],
        net_pct=100 * (d.equity.iloc[-1] / start - 1),
        net_pp=d.net_pp.sum(),
        dd_pct=dd.min(),
        dd_start=begin,
        dd_end=end,
        worst_day=d.ret_pct.idxmin(),
        worst_pct=d.ret_pct.min(),
        start_exposure_pct=d.prev_exposure_pct.iloc[0],
        avg_exposure_pct=d.exposure_pct.mean(),
        held_days=d.stocks.gt(0).sum(),
        buys=d.buys.sum(),
        same_buys=d.same_buys.sum(),
        fees_yuan=d.fees_yuan.sum(),
        slip_yuan=d.slip_yuan.sum(),
    )
    stats.update({s + "_pp": d[s + "_pp"].sum() for s in PARTS})
    gross = stats["night_pp"] + stats["day_pp"]
    if not np.isclose(
        gross - stats["fees_pp"] - stats["slip_pp"], stats["net_pp"], rtol=0, atol=1e-8
    ):
        raise ValueError("period return decomposition failed")
    return stats


def study(base: Path, names: tuple[str, ...], out: Path) -> pd.DataFrame:
    """Compare both paths on identical sessions. Match filled buys by date and symbol."""
    dates = _dated(base / "state.csv").index
    if (
        not names
        or len(names) != len(set(names))
        or len(dates) <= RESET + 1
        or dates[RESET] != ANCHOR
        or dates[RESET + 1] != ANCHOR + pd.Timedelta(days=1)
        or dates[-1].year != 2026
    ):
        raise ValueError("invalid case list or half-year calendar")
    rows, months, days, purchases = [], [], [], []
    for name in names:
        paths = {k: _account(base / f"{name}_{k}", dates, k) for k in (0, RESET)}
        for k, (d, b) in paths.items():
            other = paths[RESET - k][1].set_index(KEYS).shares
            b["other_shares"] = other.reindex(
                pd.MultiIndex.from_frame(b[KEYS]), fill_value=0
            ).to_numpy()
            b["same_buy"] = b.other_shares.gt(0)
            d["prev_date"] = dates[RESET:-1]
            d["buys"] = b.groupby("trade_date").size().reindex(d.index, fill_value=0)
            d["same_buys"] = (
                b.groupby("trade_date").same_buy.sum().reindex(d.index, fill_value=0)
            )
            rows.append(dict(name=name, k=k, **_summarize(d)))
            for month, part in d.groupby(d.index.to_period("M")):
                months.append(
                    dict(name=name, k=k, month=str(month), **_summarize(part))
                )
            days.append(
                d.rename_axis("trade_date").reset_index().assign(name=name, k=k)
            )
            purchases.append(b.assign(name=name, k=k))
    buys = pd.concat(purchases, ignore_index=True)
    buys["buyers"] = buys.groupby(["k", *KEYS]).name.transform("|".join)
    summary = pd.DataFrame(rows)
    out.mkdir(parents=True, exist_ok=True)
    summary.to_csv(out / "half_summary.csv", index=False)
    pd.DataFrame(months).to_csv(out / "half_months.csv", index=False)
    pd.concat(days).to_csv(out / "half_days.csv", index=False)
    buys.to_csv(out / "half_buys.csv", index=False)
    return summary
