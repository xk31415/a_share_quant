"""Verify execution dates and measure MA60 lead times using realized holdings."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_rebound import CASES
from scripts.ai_main import indices, period
from scripts.risk_study import paired_blocks


def read(path):
    return pd.read_csv(path, index_col=0, parse_dates=True)


def study(root, year, cases=CASES):
    base = root / year
    _, days, offset = period(year)
    x = indices(days).ai
    state = read(base / "state.csv")
    dates = days[offset:]
    if not dates.equals(state.index):
        raise ValueError("calendar")
    off = x.le(x.rolling(60).mean()).loc[dates]
    if not off.equals(state.gate.eq(0)):
        raise ValueError("MA60 mismatch")
    rows, events, annual = [], [], {}
    for name in cases:
        p = base / name
        equity = read(p / "equity_curve.csv").equity.loc[dates]
        m = json.loads((p / "metrics.json").read_text(encoding="utf8"))["aligned"]
        r = equity.pct_change().iloc[1:]
        if name == "full":
            control = r
        annual[name] = (1 + r).groupby(r.index.year).prod().sub(1) * 100
        delta = paired_blocks(r, control)
        pos = read(p / "positions.csv")
        held = dates.isin(pos.index)
        log = read(p / "signals.csv")
        selected = log[log.selected]
        if selected.weight.max() > 0.12000001 or selected.index.min() < dates[0]:
            raise ValueError("invalid target")
        # Verify all new buys against the preceding signal, including rebalances.
        trades = read(p / "trades.csv")
        buy = trades[(trades.shares > 0) & trades.direction.eq("buy")]
        ix = dates.get_indexer(buy.index)
        if (ix <= 0).any() or not set(zip(dates[ix - 1], buy.symbol)) <= set(
            zip(selected.index, selected.symbol)
        ):
            raise ValueError("buy without prior signal")
        # Only count entries from cash, excluding extensions of existing holdings.
        entry = held[1:] & ~held[:-1] & off.to_numpy()[:-1]
        leads = []
        for i in np.flatnonzero(entry):
            hits = np.flatnonzero(~off.iloc[i + 1 : i + 11])
            lead = (
                int(hits[0] + 1) if len(hits) else (0 if i + 10 < len(dates) else None)
            )
            leads.append(lead)
            # Include the liquidation day. An open episode has no realized return.
            exits = np.flatnonzero(~held[i + 2 :])
            end = int(i + 2 + exits[0]) if len(exits) else None
            net = 100 * (equity.iloc[end] / equity.iloc[i] - 1) if end else None
            events.append(
                [name, dates[i], dates[i + 1], lead, dates[end] if end else None, net]
            )
        good = [v for v in leads if v]
        rows.append(
            [
                name,
                100 * (equity.iloc[-1] / equity.iloc[0] - 1),
                100 * m["drawdown"],
                m["sharpe"],
                m["held_days"],
                m["turnover"],
                len(leads),
                leads.count(0),
                leads.count(None),
                np.median(good) if good else None,
                *np.percentile(delta, [2.5, 97.5]),
            ]
        )
    summary = pd.DataFrame(
        rows,
        columns="case net dd sharpe held turnover entries miss pending lead lo hi".split(),
    )
    print(
        year,
        summary.round(2).to_string(index=False),
        pd.DataFrame(annual).round(2),
        sep="\n",
    )
    summary.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    pd.DataFrame(
        events,
        columns=[
            "case",
            "signal",
            "entry",
            "days_to_ma60_within_10",
            "flat_date",
            "net_pct",
        ],
    ).to_csv(base / "events.csv", index=False)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
