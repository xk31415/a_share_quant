"""Verify execution and compare all budget trials with both matched-cost controls."""

import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd

from scripts.ai_budget import BASE
from scripts.ai_main import period, indices
from scripts.risk_study import paired_blocks


def read(path):
    return pd.read_csv(path, index_col=0, parse_dates=True)


def net(r):
    return 100 * ((1 + r).prod() - 1)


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
    rows = []
    annual = {}
    for mult in (1, 2):
        suffix = "2" if mult == 2 else ""
        for name in BASE:
            case = name + suffix
            p = (
                Path("results/ai_chain") / year / case
                if case == "full2"
                else base / case
            )
            data = json.loads((p / "metrics.json").read_text(encoding="utf8"))
            m = data["aligned"]
            rates = data["cost_rates"]
            for key, rate in dict(
                commission_rate=0.00025,
                commission_min=5,
                stamp_duty_rate=0.0005,
                slippage_rate=0.00075,
            ).items():
                if not np.isclose(rates[key], mult * rate):
                    raise ValueError(("rates", case, key))
            eq = read(p / "equity_curve.csv").equity
            if not eq.index.equals(days) or not eq.iloc[: offset + 1].eq(1e6).all():
                raise ValueError("dates")
            eq = eq.loc[dates]
            r = eq.pct_change().iloc[1:]
            annual[case] = r.groupby(r.index.year).apply(net)
            if name == "full":
                full = r
            if name == "boost":
                boost = r
            log = read(p / "signals.csv")
            sel = log[log.selected]
            target = sel.groupby(level=0).weight.sum().reindex(dates, fill_value=0)
            if (
                target.max() > 1.000001
                or target[state.gate == 0].ne(0).any()
                or sel.weight.max() > 0.12000001
                or sel.groupby(level=0).size().max() > 9
                or sel.reset_index().duplicated(["trade_date", "symbol"]).any()
            ):
                raise ValueError("invalid weights")
            flat = log[log.kind.eq("flat")]
            trades = read(p / "trades.csv")
            fills = trades[trades.shares > 0]
            buy = fills[fills.direction.eq("buy")]
            ix = dates.get_indexer(buy.index)
            if (ix <= 0).any() or not set(zip(dates[ix - 1], buy.symbol)) <= set(
                zip(sel.index, sel.symbol)
            ):
                raise ValueError("trade without prior signal")
            cash = fills.shares * fills.price
            fees = (
                (cash * 0.00025).clip(lower=5)
                + cash * 0.0005 * fills.direction.eq("sell")
            ) * mult
            if not np.allclose(fees, fills.cost, rtol=0, atol=1e-6):
                raise ValueError("cost")
            pos = read(p / "positions.csv")
            exposure = pos.groupby(level=0).weight.sum().reindex(r.index, fill_value=0)
            comp = [np.nan] * 5
            if name != "full":
                rel = (1 + r) / (1 + boost) - 1
                lo, hi = np.percentile(paired_blocks(r, boost), [2.5, 97.5])
                comp = [
                    net(r) - net(boost),
                    net(rel.drop(rel.nlargest(3).index)),
                    lo,
                    hi,
                    net(r * boost.std() / r.std()),
                ]
            rows.append(
                [
                    case,
                    net(r),
                    100 * (eq / eq.cummax() - 1).min(),
                    m["sharpe"],
                    m["turnover"],
                    len(fills),
                    fills.cost.sum(),
                    flat.index.nunique(),
                    flat[flat.reason.eq("circuit_breaker")].index.nunique(),
                    m["held_days"],
                    100 * exposure.mean(),
                    100 * pos.weight.max(),
                    net(r) - net(full),
                    *comp,
                ]
            )
    df = pd.DataFrame(
        rows,
        columns="case net dd sharpe turnover fills fees flat breaks held exposure max_stock vs_full vs_boost ex3 lo hi matched".split(),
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
