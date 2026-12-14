"""Independent ledger, risk and sensitivity checks of the restart trials."""

import sys, json
from pathlib import Path
import numpy as np
import pandas as pd
from scripts.ai_restart import CASES
from scripts.ai_budget_study import read, net
from scripts.ai_main import period, indices
from scripts.audit_hype_trials import rebuild
from scripts.risk_study import paired_blocks


def verify_breaks(equity, log):
    flat = log[log.kind.eq("flat")]
    reasons = flat.reason.to_dict()
    left = 0
    for d, dd in (equity / equity.rolling(30, min_periods=3).max() - 1).items():
        expected = None
        if left:
            left -= 1
            expected = "circuit_cooldown"
        elif dd <= -0.08 + 1e-9:
            expected = "circuit_breaker"
            left = 4
        if reasons.get(d) != expected:
            raise ValueError(("breaker", d, expected, reasons.get(d)))
    return len(flat), int(flat.reason.eq("circuit_breaker").sum())


def study(base, y, shift=0):
    folder, days, offset = period(y)
    x = indices(days).ai
    dates = days[offset:]
    p = base / ("shift" if shift else "normal") / y
    state = read(p / "state.csv")
    if not state.index.equals(dates[shift:]) or not x.le(x.rolling(60).mean()).loc[
        state.index
    ].equals(state.gate.eq(0)):
        raise ValueError("calendar")
    rows = []
    annual = {}
    for suffix in ([""] if shift else ["", "_slip"]):
        returns = {}
        for n in CASES:
            case = n + suffix
            path = p / case
            eq = read(path / "equity_curve.csv").equity
            if (
                not eq.index.equals(days)
                or not eq.iloc[: offset + 1 + shift].eq(1e6).all()
            ):
                raise ValueError("warmup")
            r = eq.loc[dates].pct_change().iloc[1:]
            returns[n] = r
            annual[case] = r.groupby(r.index.year).apply(net)
            data = json.loads((path / "metrics.json").read_text(encoding="utf8"))
            slip = 0.0015 if suffix else 0.00075
            if data["cost_rates"] != dict(
                slippage_rate=slip,
                commission_rate=0.00025,
                commission_min=5,
                stamp_duty_rate=0.0005,
            ):
                raise ValueError("costs")
            log = read(path / "signals.csv")
            flat, breaks = verify_breaks(eq, log)
            sel = log[log.selected]
            w = sel.groupby(level=0).weight.sum()
            if (
                sel.weight.max() > 0.12000001
                or w.max() > 1.000001
                or not w.index.isin(state.index[state.gate.gt(0)]).all()
                or sel.groupby(level=0).size().max() > 9
                or sel.reset_index().duplicated(["trade_date", "symbol"]).any()
            ):
                raise ValueError("target")
            audit = rebuild(path, folder=folder, offset=offset, slippage=slip)
            audit.to_csv(path / "audit.csv")
            m = data["aligned"]
            rows.append(
                dict(
                    case=case,
                    net=net(r),
                    dd=100 * (eq / eq.cummax() - 1).min(),
                    sharpe=m["sharpe"],
                    turn=m["turnover"],
                    held=m["held_days"],
                    flat=flat,
                    breaks=breaks,
                    error=audit["diff"].abs().max(),
                )
            )
        for row, n in zip(rows[-len(CASES) :], CASES):
            r = returns[n]
            b = returns["band"]
            gap = (1 + r) / (1 + b) - 1
            lo, hi = np.percentile(paired_blocks(r, b), [2.5, 97.5])
            row.update({f"vs_{k}": net(r) - net(returns[k]) for k in CASES[:3]})
            row.update(ex3=net(gap.drop(gap.nlargest(3).index)), lo=lo, hi=hi)
    df = pd.DataFrame(rows)
    df.to_csv(p / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(p / "annual.csv")
    print(
        y,
        shift,
        df.drop(columns=["error", "turn", "held"]).round(2).to_string(index=False),
        sep="\n",
    )


if __name__ == "__main__":
    for arg in sys.argv[2:]:
        study(Path(sys.argv[1]), arg[:4], 2 if arg.endswith("shift") else 0)
