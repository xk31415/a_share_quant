"""Validate each ledger, reconstruct circuit triggers and measure start sensitivity."""

import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd
from scripts.ai_sleeves import CASES, CONTROL, previous
from scripts.ai_main import period, indices
from scripts.ai_budget_study import read, net
from scripts.audit_hype_trials import rebuild
from scripts.risk_study import paired_blocks


def verify(equity, log, reset):
    actual = log[log.kind.eq("flat")].reason
    start = left = 0
    values = equity.to_numpy()
    tags = []
    for i, v in enumerate(values):
        reason = ""
        if left:
            left -= 1
            reason = "circuit_cooldown"
            if not left and reset:
                start = i
        elif i - start >= 2 and v <= max(values[max(i - 29, start) : i + 1]) * (
            0.92 + 1e-9
        ):
            left = 4
            reason = "circuit_breaker"
        tags.append(reason)
    reasons = pd.Series(tags, index=equity.index)
    if reasons[reasons.ne("")].to_dict() != actual.to_dict():
        raise ValueError("circuit mismatch")
    flat = reasons.ne("")
    triggered = int(reasons.eq("circuit_breaker").sum())
    blocks = int((flat & ~flat.shift(fill_value=False)).sum())
    return (
        triggered,
        triggered - blocks,
        flat.sum(),
        int(flat.groupby((~flat).cumsum()).sum().max()),
    )


def audit(p, name, k, folder, days, offset, gate, prior):
    eq = read(p / "equity_curve.csv").equity
    log = read(p / "signals.csv")
    if not eq.index.equals(days) or not eq.iloc[: offset + k + 1].eq(1e6).all():
        raise ValueError("calendar")
    triggered, repeat, flat, longest = verify(eq, log, name.endswith("risk"))
    s = log[log.selected]
    target = s.groupby(level=0).weight.sum()
    limit = 45 if name.startswith("roll") else 9
    if (
        s.weight.max() > 0.12000001
        or target.max() > 1.000001
        or s.groupby(level=0).size().max() > limit
        or not target.index.isin(gate.index[gate > 0]).all()
        or s.reset_index().duplicated(["trade_date", "symbol"]).any()
    ):
        raise ValueError("targets")
    if prior:
        a = read(p / "audit.csv")
    else:
        a = rebuild(p, folder=folder, offset=offset)
        a.to_csv(p / "audit.csv")
    r = eq.iloc[offset:].pct_change().iloc[1:]
    if (
        not a.index.equals(r.index)
        or not np.allclose(a.ret, r, atol=1e-10, rtol=0)
        or a["diff"].abs().max() > 1e-10
    ):
        raise ValueError("ledger mismatch")
    data = json.loads((p / "metrics.json").read_text(encoding="utf8"))
    if data["cost_rates"] != dict(
        slippage_rate=0.00075,
        commission_rate=0.00025,
        commission_min=5,
        stamp_duty_rate=0.0005,
    ):
        raise ValueError("fees")
    m = data["aligned"]
    pos = read(p / "positions.csv")
    row = dict(
        name=name,
        k=k,
        net=net(r),
        dd=100 * (eq / eq.cummax() - 1).min(),
        sharpe=m["sharpe"],
        turn=m["turnover"],
        held=m["held_days"],
        peak_names=pos.groupby(level=0).size().max(),
        breaks=triggered,
        repeat=repeat,
        flat=flat,
        longest=longest,
    )
    return row, r


def study(root, y):
    folder, days, offset = period(y)
    ai = indices(days).ai
    base = root / y
    gate = read(base / "state.csv").gate
    if not gate.eq(0).equals(ai.le(ai.rolling(60).mean()).iloc[offset:]):
        raise ValueError("state")
    rows = []
    annual = {}
    for k in range(5 if y in ("2026", "2023") else 1):
        results = {}
        for n in CASES:
            prior = n in CONTROL and k != 0
            p = (previous(Path("results/ai_restart"), y, k) if prior else base) / (
                n if n in CONTROL else f"{n}_{k}"
            )
            row, r = audit(p, n, k, folder, days, offset, gate, prior)
            results[n] = r
            rows.append(row)
            if not k:
                annual[n] = r.groupby(r.index.year).apply(net)
        for row, n in zip(rows[-len(CASES) :], CASES):
            r, b = results[n], results["protect"]
            gap = (1 + r) / (1 + b) - 1
            row.update({f"vs_{c}": net(r) - net(results[c]) for c in CONTROL})
            row["ex3"] = net(gap.drop(gap.nlargest(3).index))
            row["lo"], row["hi"] = np.percentile(paired_blocks(r, b), [2.5, 97.5])
    df = pd.DataFrame(rows)
    df.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    summary = df.groupby("name", sort=False).agg(
        low=("net", "min"),
        median=("net", "median"),
        high=("net", "max"),
        worst_dd=("dd", "min"),
        mean_repeat=("repeat", "mean"),
        wins=("vs_protect", lambda s: (s > 1e-8).sum()),
    )
    summary["spread"] = summary.high - summary.low
    summary.to_csv(base / "sensitivity.csv")
    print(
        y,
        df[df.k == 0].round(2).to_string(index=False),
        summary.round(2),
        sep="\n",
        flush=True,
    )


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
