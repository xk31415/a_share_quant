"""Paired controls, concentration and MA60-off attribution for AI recovery trials."""

import sys
from pathlib import Path
import numpy as np
import pandas as pd

from scripts.ai_rebound_study import read, study
from scripts.ai_recovery import CASES
from scripts.risk_study import paired_blocks


def compare(root, year):
    base = root / year
    study(root, year, CASES)
    off = read(base / "state.csv").gate.eq(0)
    records = []
    for case in CASES[1:]:
        ref = (
            Path("results/ai_chain") / year / "full2"
            if case == "joint2"
            else base / "full"
        )

        def daily(p):
            eq = read(p / "equity_curve.csv").equity
            if not eq.loc[off.index[0] :].index.equals(off.index):
                raise ValueError("dates")
            return eq.loc[off.index].pct_change().iloc[1:]

        r, b = daily(base / case), daily(ref)
        gap = (1 + r) / (1 + b) - 1
        weak = off.shift(1).iloc[1:].astype(bool)

        def relative(s):
            return 100 * ((1 + s).prod() - 1)

        interval = np.percentile(paired_blocks(r, b), [2.5, 97.5])
        underlying = read(base / case / "signals.csv")
        selected = underlying[underlying.selected]
        weak_signals = selected[selected.index.isin(off.index[off])]
        if selected.groupby(level=0).weight.sum().max() > 1.000001:
            raise ValueError("leverage")
        records.append(
            [
                case,
                relative(b),
                relative(r) - relative(b),
                relative(gap[weak]),
                relative(gap[~weak]),
                relative(gap.drop(gap.nlargest(3).index)),
                weak_signals.index.nunique(),
                *interval,
            ]
        )
    out = pd.DataFrame(
        records,
        columns="case control gain_pp off_relative on_relative ex_top3 off_signals lo hi".split(),
    )
    out.to_csv(base / "paired.csv", index=False)
    print(out.round(2).to_string(index=False))


if __name__ == "__main__":
    for year in sys.argv[2:]:
        compare(Path(sys.argv[1]), year)
