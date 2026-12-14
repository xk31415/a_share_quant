"""Isolate doubled one-way slippage, keeping all other charges unchanged."""

import sys
from pathlib import Path
from unittest.mock import patch
from dataclasses import replace
import pandas as pd
import json
from scripts.ai_sleeves import (
    ai_main,
    compare_hype,
    RotationEngine,
    Rotation,
    CONTROL,
    NEW,
)
from scripts.ai_sleeves_study import read, net, verify, rebuild, period


def replay(root, y):
    names = CONTROL + tuple(n + "_0" for n in NEW)
    with (
        patch.object(compare_hype, "ValidatedEngine", RotationEngine),
        patch.object(
            ai_main, "costs", lambda name, p: replace(p, slippage_rate=0.0015)
        ),
    ):
        ai_main.run(y, root, trial=Rotation, names=names, double=None)
    folder, days, offset = period(y)
    rows = []
    for case in names:
        n = case.removesuffix("_0")
        p = root / y / case
        if n in CONTROL:
            for file in (
                "equity_curve.csv",
                "positions.csv",
                "trades.csv",
                "signals.csv",
            ):
                if (p / file).read_bytes() != (
                    Path("results/ai_restart/normal") / y / (n + "_slip") / file
                ).read_bytes():
                    raise ValueError((y, n, file))
        eq = read(p / "equity_curve.csv").equity
        log = read(p / "signals.csv")
        triggers, repeats, flat, longest = verify(eq, log, n.endswith("risk"))
        a = rebuild(p, folder=folder, offset=offset, slippage=0.0015)
        a.to_csv(p / "audit.csv")
        m = json.loads((p / "metrics.json").read_text(encoding="utf8"))["aligned"]
        rows.append(
            [
                n,
                net(a.ret),
                100 * m["drawdown"],
                m["sharpe"],
                m["turnover"],
                repeats,
                flat,
                longest,
            ]
        )
    df = pd.DataFrame(
        rows, columns="name net dd sharpe turn repeat flat longest".split()
    )
    df.to_csv(root / y / "comparison.csv", index=False)
    print(y, df.round(2), flush=True)


if __name__ == "__main__":
    for year in sys.argv[2:]:
        replay(Path(sys.argv[1]), year)
