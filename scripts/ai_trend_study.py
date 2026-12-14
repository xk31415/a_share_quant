"""Audit actual exposure, turnover and paired returns of trend experiments."""

import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd

from scripts.ai_main import period, indices
from scripts.ai_trend import CASES
from scripts.risk_study import paired_blocks


def read(p):
    return pd.read_csv(p, index_col=0, parse_dates=True)


def study(root, year):
    base = root / year
    _, days, offset = period(year)
    dates = days[offset:]
    state = read(base / "state.csv")
    x = indices(days).ai
    if not dates.equals(state.index) or not x.le(x.rolling(60).mean()).loc[
        dates
    ].equals(state.gate.eq(0)):
        raise ValueError("state")
    strong = state.gate.iloc[:-1].eq(1).to_numpy()
    records = []
    annual = {}

    def returns(p):
        eq = read(p / "equity_curve.csv").equity
        if not eq.index.equals(days) or not eq.iloc[: offset + 1].eq(1e6).all():
            raise ValueError("calendar")
        return eq.iloc[offset:].pct_change().iloc[1:]

    def net(r):
        return 100 * ((1 + r).prod() - 1)

    for case in CASES:
        p = base / case
        ref = (
            Path("results/ai_chain") / year / "full2"
            if case == "joint2"
            else base / "full"
        )
        r, b = returns(p), returns(ref)
        annual[case] = ((1 + r).groupby(r.index.year).prod() - 1) * 100
        log = read(p / "signals.csv")
        sel = log[log.selected]
        target = sel.groupby(level=0).weight.sum().reindex(dates, fill_value=0)
        chain = sel.groupby([sel.index, "theme"]).weight.sum().groupby(level=0).max()
        if (
            target.max() > 1.000001
            or target[state.gate == 0].ne(0).any()
            or sel.weight.max() > 0.12000001
            or sel.groupby(level=0).size().max() > 9
            or sel.reset_index().duplicated(["trade_date", "symbol"]).any()
        ):
            raise ValueError("invalid weights")
        trades = read(p / "trades.csv")
        buy = trades[(trades.shares > 0) & trades.direction.eq("buy")]
        ix = dates.get_indexer(buy.index)
        if (ix <= 0).any() or not set(zip(dates[ix - 1], buy.symbol)) <= set(
            zip(sel.index, sel.symbol)
        ):
            raise ValueError("trade without prior signal")
        pos = read(p / "positions.csv")
        exposure = pos.groupby(level=0).weight.sum().reindex(r.index, fill_value=0)
        m = json.loads((p / "metrics.json").read_text(encoding="utf8"))["aligned"]
        gap = (1 + r) / (1 + b) - 1
        # Ex-post risk attribution only. No scaling feeds back into trades.
        if r.std() <= 0:
            raise ValueError("zero realized volatility")
        scaled = r * b.std() / r.std()
        monthly = gap.groupby(gap.index.to_period("M")).apply(net)
        monthly.to_csv(p / "relative_monthly.csv", header=["relative_pct"])
        lo, hi = np.percentile(paired_blocks(r, b), [2.5, 97.5])
        records.append(
            [
                case,
                net(r),
                100 * m["drawdown"],
                m["sharpe"],
                m["turnover"],
                m["held_days"],
                100 * exposure.mean(),
                100 * exposure[strong].mean(),
                100 * chain.max(),
                net(r) - net(b),
                net(gap[strong]),
                net(gap[~strong]),
                net(gap.drop(gap.nlargest(3).index)),
                lo,
                hi,
                100 * r.std() * np.sqrt(252),
                net(scaled),
            ]
        )
    df = pd.DataFrame(
        records,
        columns="case net dd sharpe turnover held avg strong max_chain gain strong_rel other_rel ex3 lo hi vol matched".split(),
    )
    df.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    print(
        year,
        df.round(2).to_string(index=False),
        pd.DataFrame(annual).round(2),
        sep="\n",
    )


if __name__ == "__main__":
    for year in sys.argv[2:]:
        study(Path(sys.argv[1]), year)
