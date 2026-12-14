"""Audit hybrid accounts and match controls by phase and transaction costs."""

import json, sys
from pathlib import Path
import pandas as pd
import numpy as np
from scripts.ai_hybrid import CASES, CONTROL
from scripts.ai_sleeves import previous
from scripts.ai_sleeves_study import (
    verify,
    period,
    indices,
    read,
    net,
    rebuild,
    paired_blocks,
)


def source(root, y, n, k, stress):
    if k and n in CONTROL:
        if n == "full":
            return previous(Path("results/ai_restart"), y, k) / "full", True
        return Path("results/ai_sleeves") / y / f"{n}_{k}", True
    if n == "full":
        if stress:
            return Path("results/ai_sleeves/slip") / y / "full", True
        return root / y / n, False
    return root / y / (f"{n}_{k}" + ("_slip" if stress else "")), False


def study(root, y):
    folder, days, offset = period(y)
    base = root / y
    gate = read(base / "state.csv").gate
    x = indices(days).ai
    if not x.le(x.rolling(60).mean()).iloc[offset:].equals(gate.eq(0)):
        raise ValueError("state")
    rows = []
    annual = {}
    phases = (
        [(k, False) for k in range(5)] + [(0, True)]
        if y in ("2026", "2023")
        else [(0, False)]
    )
    for k, stress in phases:
        returns = {}
        for n in CASES:
            p, prior = source(root, y, n, k, stress)
            slip = 0.0015 if stress else 0.00075
            m = json.loads((p / "metrics.json").read_text(encoding="utf8"))
            if m["cost_rates"] != dict(
                commission_rate=0.00025,
                commission_min=5,
                stamp_duty_rate=0.0005,
                slippage_rate=slip,
            ):
                raise ValueError("costs")
            eq = read(p / "equity_curve.csv").equity
            if not eq.index.equals(days) or not eq.iloc[: offset + 1 + k].eq(1e6).all():
                raise ValueError("calendar")
            log = read(p / "signals.csv")
            triggers, repeats, flat, longest = verify(eq, log, n != "full")
            s = log[log.selected]
            w = s.groupby(level=0).weight.sum()
            limit = 54 if n == "mixrisk" else 9 if n in ("full", "eventrisk") else 45
            if (
                w.max() > 1.0000001
                or s.weight.max() > 0.12000001
                or not w.index.isin(gate.index[gate.gt(0)]).all()
                or s.groupby(level=0).size().max() > limit
                or s.reset_index().duplicated(["trade_date", "symbol"]).any()
            ):
                raise ValueError("weights")
            if prior:
                a = read(p / "audit.csv")
            else:
                a = rebuild(p, folder=folder, offset=offset, slippage=slip)
                a.to_csv(p / "audit.csv")
            r = eq.iloc[offset:].pct_change().iloc[1:]
            if (
                not a.index.equals(r.index)
                or not np.allclose(a.ret, r, rtol=0, atol=1e-10)
                or a["diff"].abs().max() > 1e-10
            ):
                raise ValueError("ledger")
            returns[n] = r
            if not k and not stress:
                annual[n] = r.groupby(r.index.year).apply(net)
            strong = gate.iloc[:-1].eq(1).to_numpy()
            row = m["aligned"]
            held = (
                read(p / "positions.csv")
                .groupby(level=0)
                .weight.sum()
                .reindex(r.index, fill_value=0)
            )
            rows.append(
                dict(
                    name=n,
                    k=k,
                    stress=stress,
                    net=net(r),
                    dd=100 * (eq / eq.cummax() - 1).min(),
                    sharpe=row["sharpe"],
                    turn=row["turnover"],
                    flat=flat,
                    repeat=repeats,
                    longest=longest,
                    exposure=100 * held.mean(),
                    strong=100 * held[strong].mean(),
                )
            )
        for row, n in zip(rows[-len(CASES) :], CASES):
            r, b = returns[n], returns["rollrisk"]
            rel = (1 + r) / (1 + b) - 1
            row.update({f"vs_{c}": net(r) - net(returns[c]) for c in CONTROL})
            row.update(
                ex3=net(rel.drop(rel.nlargest(3).index)),
                strong_rel=net(rel[strong]),
                other_rel=net(rel[~strong]),
            )
            row["lo"], row["hi"] = np.percentile(paired_blocks(r, b), [2.5, 97.5])
    df = pd.DataFrame(rows)
    df.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    regular = df[~df.stress]
    sens = regular.groupby("name", sort=False).agg(
        low=("net", "min"),
        median=("net", "median"),
        high=("net", "max"),
        worst=("dd", "min"),
        beat_roll=("vs_rollrisk", lambda v: (v > 1e-8).sum()),
        beat_event=("vs_eventrisk", lambda v: (v > 1e-8).sum()),
    )
    sens["spread"] = sens.high - sens.low
    sens.to_csv(base / "sensitivity.csv")
    print(
        y,
        df[df.k == 0][
            [
                "name",
                "stress",
                "net",
                "dd",
                "sharpe",
                "turn",
                "flat",
                "repeat",
                "ex3",
                "lo",
                "hi",
            ]
        ]
        .round(2)
        .to_string(index=False),
        sens.round(2),
        sep="\n",
        flush=True,
    )


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
