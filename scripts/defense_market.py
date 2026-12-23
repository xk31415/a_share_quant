"""Offline diagnostics for the 112 returns following the June 2026 close.

Prices and actual holdings are observed at the close. Period counts use
the 112 prior signals. Monthly counts instead describe that month's closes.
Rolling windows overlap and are descriptive, not holdouts.
Returns, exposure and drawdown are percentages, spreads are percentage points.
"""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

SPLIT = Path("results/core_split")
REGIME = Path("results/tech_regime")
LENGTH = 112


def read(path):
    return pd.read_csv(path, index_col=0, parse_dates=True)


def check_prices(p):
    dates = p.index
    if (
        not isinstance(dates, pd.DatetimeIndex)
        or not dates.is_unique
        or not dates.is_monotonic_increasing
        or not np.isfinite(p).all().all()
        or not p.gt(0).all().all()
    ):
        raise ValueError("bad calendar or price series")


def windows(p, length):
    """All fixed-length net returns. The initial close is not a return."""
    check_prices(p)
    if not 0 < length < len(p):
        raise ValueError("invalid window length")
    result = p.pct_change(length, fill_method=None).iloc[length:] * 100
    result["core_minus_rest_pp"] = result.core - result.rest
    result.insert(0, "end", p.index[length:])
    result.insert(0, "start", p.index[:-length])
    return result.reset_index(drop=True)


def summer(dates, year, length):
    start = dates.searchsorted(pd.Timestamp(year, 7, 1)) - 1
    ix = dates[start : start + length + 1]
    if (
        start < 0
        or len(ix) != length + 1
        or ix[0].month != 6
        or ix[1].month != 7
        or not (ix.year == year).all()
    ):
        raise ValueError("incomplete second-half calendar")
    return ix


def signals(p, states, ix):
    dates = ix[:-1]
    s = states.loc[dates]
    avg = p[["ai", "core", "equal"]].rolling(60).mean().loc[dates]
    if (
        avg.isna().any().any()
        or not s.index.equals(dates)
        or not s.breadth.between(0, 1).all()
        or not s[["gate", "core_gate"]].isin([0, 0.5, 1]).all().all()
    ):
        raise ValueError("incomplete market signals")
    on = p.loc[dates, avg.columns] > avg
    if not on.ai.equals(s.gate.gt(0)) or not on.core.equals(s.core_gate.gt(0)):
        raise ValueError("MA60 gate mismatch")
    broad = s.breadth.ge(0.5)
    return dict(
        ai_strong=s.gate.eq(1).sum(),
        core_strong=s.core_gate.eq(1).sum(),
        ai_on=on.ai.sum(),
        core_on=on.core.sum(),
        equal_on=on.equal.sum(),
        equal_on_core_off=(on.equal & ~on.core).sum(),
        breadth_ge_half=broad.sum(),
        breadth_ge_half_core_off=(broad & ~on.core).sum(),
        breadth_ge_half_both_off=(broad & ~on.core & ~on.ai).sum(),
    )


def account(path, ix):
    """Keep the June close in the drawdown base. Count only return-day holdings."""
    equity = read(path / "equity_curve.csv").equity
    check_prices(equity)
    nav = equity.loc[ix[0] : ix[-1]]
    pos = read(path / "positions.csv").weight
    if (
        not nav.index.equals(ix)
        or not pos.index.isin(equity.index).all()
        or not pos.between(0, 1).all()
    ):
        raise ValueError(("bad account coverage", path))
    w = pos.groupby(level=0).sum().reindex(ix[1:], fill_value=0)
    if w.gt(1 + 1e-9).any():
        raise ValueError(("excess exposure", path))
    return (
        dict(
            net=100 * (nav.iloc[-1] / nav.iloc[0] - 1),
            dd=100 * (nav / nav.cummax() - 1).min(),
            exposure=100 * w.mean(),
            held=w.gt(0).sum(),
        ),
        nav,
    )


def market(folder):
    base = SPLIT / folder
    s = read(base / "state.csv")
    p = read(base / "indices.csv")
    tape = read(REGIME / folder / "baskets.csv").loc[p.index]
    core = read(base / "baskets.csv").loc[p.index, "core"]
    gates = read(base / "inputs.csv").query("name == 'corerisk'").gate
    check_prices(p)
    check_prices(tape[["core", "equal", "amount", "n"]])
    if (
        not s.index.equals(p.index)
        or not gates.index.equals(p.index)
        or not core.equals(tape.core)
        or not tape.n.gt(50).all()
        or not tape.n.mod(1).eq(0).all()
    ):
        raise ValueError("inconsistent core and parent baskets")
    s["core_gate"] = gates
    # Both equal-weight baskets use the preceding close's members, including exits.
    n = tape.n.shift()
    r = tape[["equal", "core"]].pct_change(fill_method=None)
    rest = (n * r.equal - 50 * r.core) / (n - 50)
    rest.iloc[0] = 0
    p = p.join(tape[["core", "equal", "amount"]])
    p["rest"] = (1 + rest).cumprod()
    check_prices(p)
    return p, s


def study(out):
    if any(out.resolve().is_relative_to(p.resolve()) for p in (SPLIT, REGIME)):
        raise ValueError("output must be outside the source directories")
    periods, accounts, months = [], [], []
    history, old = market("2023")
    current, new = market("2026")
    prior = windows(history, LENGTH)
    if (
        len(prior) != 616
        or history.index[0] != pd.Timestamp("2022-12-30")
        or history.index[-1] != current.index[0]
        or current.index[-1] != pd.Timestamp("2026-12-11")
    ):
        raise ValueError("unexpected study period")
    cases = pd.read_csv(SPLIT / "2026/comparison.csv")
    names = cases.loc[cases.k.eq(0) & ~cases.stress, "name"].tolist()
    if len(names) != 11 or len(set(names)) != 11:
        raise ValueError("expected eleven baseline accounts")
    for year in range(2023, 2027):
        latest = year == 2026
        p, s = (current, new) if latest else (history, old)
        base = SPLIT / ("2026" if latest else "2023")
        ix = summer(p.index, year, LENGTH)
        segment = p.loc[ix].copy()
        periods.append(
            dict(
                year=year,
                **windows(segment, LENGTH).iloc[0].to_dict(),
                **signals(p, s, ix),
            )
        )
        for name in names:
            row, nav = account(base / (name + "_0"), ix)
            segment[name] = nav
            accounts.append(dict(year=year, name=name, cold=False, **row))
        if latest:
            if ix[0] != pd.Timestamp("2026-06-30") or ix[-1] != p.index[-1]:
                raise ValueError("unexpected June or December close")
            shift = p.index.get_loc(ix[0])
            for name in names:
                row, nav = account(base / f"{name}_{shift}", ix)
                if nav.iloc[0] != 1_000_000:
                    raise ValueError("bad starting capital")
                accounts.append(dict(year=year, name=name, cold=True, **row))
            # Calendar months include the prior month's final close as their base.
            for month, frame in segment.iloc[1:].groupby(ix[1:].to_period("M")):
                j = ix.get_loc(frame.index[0])
                start = segment.iloc[j - 1]
                returns = 100 * (frame.iloc[-1] / start - 1)
                state = s.loc[frame.index]
                months.append(
                    dict(
                        month=str(month),
                        start=start.name,
                        end=frame.index[-1],
                        days=len(frame),
                        closes_breadth_ge_half=state.breadth.ge(0.5).sum(),
                        closes_ai_on=state.gate.gt(0).sum(),
                        closes_core_on=state.core_gate.gt(0).sum(),
                        **returns.to_dict(),
                    )
                )
    out.mkdir(parents=True, exist_ok=True)
    for key, rows in [
        ("windows", prior),
        ("periods", periods),
        ("months", months),
        ("accounts", accounts),
    ]:
        table = pd.DataFrame(rows)
        if table.isna().any().any():
            raise ValueError(("incomplete market diagnostics", key))
        table.to_csv(out / f"market_{key}.csv", index=False)
        print(key, len(table))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    study(parser.parse_args().out)
