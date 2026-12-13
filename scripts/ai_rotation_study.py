"""Audit cash flows and matched returns against the frozen AI rotation strategy."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_main import period
from scripts.ai_rotation import NAMES, risk_budget
from scripts.ai_study import stats
from scripts.audit_hype_trials import rebuild
from scripts.exit_study import ledger
from scripts.risk_study import paired_blocks


def audit(p, y, folder, days, offset, gate, risk):
    name = p.name
    eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    if not eq.index.equals(days) or not eq.iloc[: offset + 1].eq(1e6).all():
        raise ValueError("alignment")
    t = pd.read_csv(p / "trades.csv")
    t = t[t.shares > 0]
    mult = 2 if name == "mix2" else 1
    amount = t.price * t.shares
    fees = (
        (amount * 0.00025).clip(lower=5) + amount * 0.0005 * t.direction.eq("sell")
    ) * mult
    if not np.allclose(t.cost, fees, rtol=0, atol=1e-7):
        raise ValueError("fees")
    signals = pd.read_csv(p / "signals.csv", parse_dates=["trade_date"])
    u = signals[signals.selected]
    controlled = name in {"gate", "gate_risk", "mix", "mix2"}
    cap = gate if controlled else gate * 0 + 1
    if name in {"risk", "gate_risk", "mix", "mix2"}:
        cap = cap * risk
        chains = u.groupby(["trade_date", "theme"]).weight.sum()
        limits = chains.index.get_level_values(0).map(cap) / 3
        if u.weight.max() > 0.15000001 or (chains > limits + 1e-8).any():
            raise ValueError("cap")
    targets = u.groupby("trade_date").weight.sum()
    if (
        u.duplicated(["trade_date", "symbol"]).any()
        or not targets.le(cap.loc[targets.index] + 1e-8).all()
    ):
        raise ValueError("targets")
    a = rebuild(p, folder=folder, offset=offset, slippage=0.00075 * mult)
    a.to_csv(p / "return_audit.csv")
    detail, _, pnl = ledger(p, y, folder=folder, offset=offset)
    w = pnl.weight
    flat = signals[
        signals.kind.eq("flat") & signals.trade_date.isin(days[offset:-1])
    ].trade_date.nunique()
    m = json.loads((p / "metrics.json").read_text(encoding="utf8"))["aligned"]
    ret, dd = stats(eq.iloc[offset:])
    r = a.ret
    metrics = {
        "return": ret,
        "dd": dd,
        "annual": m["annual"] * 100,
        "sharpe": m["sharpe"],
        "avg": w.mean() * 100,
        "held": w.gt(0).sum(),
        "circuit": flat,
        "turn": m["turnover"],
        "top3days_zero": ((1 + r.mask(r.index.isin(r.nlargest(3).index), 0)).prod() - 1)
        * 100,
        "top3stocks": detail.groupby("symbol").pnl.sum().nlargest(3).sum() / 10000,
        "error": a["diff"].abs().max(),
    }
    return eq.iloc[offset:], metrics, detail.groupby("theme").pnl.sum() / 10000


def study(root, y, shifted=0):
    names = NAMES[:-1] if shifted else NAMES
    from scripts.ai_main import indices

    folder, days, offset = period(y)
    base = root / y
    prior = Path("results/ai_chain") / y
    x = pd.read_csv(prior / "curves.csv", index_col=0, parse_dates=True)[
        ["ai", "dual", "full", "rotation"]
    ]
    if not x.index.equals(days[offset:]):
        raise ValueError("dates")
    diag = pd.read_csv(base / "state.csv", index_col=0, parse_dates=True)
    if shifted:
        old = pd.read_csv(prior / "state.csv", index_col=0, parse_dates=True)
        pd.testing.assert_frame_equal(old.iloc[shifted:], diag, check_exact=True)
        diag = old
    if not diag.index.equals(x.index):
        raise ValueError("regime dates")
    index = indices(days).ai.to_numpy()
    diag["risk"] = [
        risk_budget(index[i - 60 : i + 1]) for i in range(offset, len(days))
    ]
    diag.to_csv(base / "budgets.csv")
    summary, chains = {}, {}
    for name in names:
        eq, summary[name], chains[name] = audit(
            base / name, y, folder, days, offset, diag.gate, diag.risk
        )
        if shifted and not eq.iloc[: shifted + 1].eq(1e6).all():
            raise ValueError("delay")
        # Compare original CSVs before the extra float serialization in curves.csv.
        if (
            not shifted
            and name == "rotation"
            and (base / name / "equity_curve.csv").read_bytes()
            != (prior / name / "equity_curve.csv").read_bytes()
        ):
            raise ValueError("baseline mismatch")
        x[name] = eq
        print(y, name, "audited")
    x.to_csv(base / "curves.csv")
    s = pd.DataFrame(summary).T
    for name in names:
        delta = paired_blocks(
            x[name].pct_change().dropna(), x.rotation.pct_change().dropna()
        )
        s.loc[name, ["low", "high"]] = np.percentile(delta, [2.5, 97.5])
    s.to_csv(base / "comparison.csv")
    print(s.round(2).to_string())
    attr = pd.DataFrame(chains).fillna(0)
    if not np.allclose(attr.sum(), s["return"]):
        raise ValueError("attribution mismatch")
    attr.to_csv(base / "attribution.csv")
    print(attr.round(2).to_string())
    periods = {"total": x.index[1:]}
    for k in sorted(set(x.index[1:].year)):
        periods[str(k)] = x.index[x.index.year == k]
    if y == "2026":
        periods.update(
            H1=x.index[1:][x.index[1:] < "2026-07-01"],
            H2=x.index[x.index >= "2026-07-01"],
        )
    rows = {}
    for key, d in periods.items():
        z = x.loc[x.index[x.index.get_loc(d[0]) - 1] : d[-1]]
        rows[key] = {n: stats(z[n])[0] for n in z}
    result = pd.DataFrame(rows).T
    result.to_csv(base / "periods.csv")
    print(result.round(2).to_string())
    split = (
        x.diff()
        .iloc[1:][list(names)]
        .div(10000)
        .groupby(diag.gate.iloc[:-1].values)
        .sum()
    )
    split.to_csv(base / "gate_contribution.csv")
    print(split.round(2).to_string())


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("years", nargs="+")
    parser.add_argument("--shifted", type=int, choices=range(1, 5), default=0)
    args = parser.parse_args()
    for y in args.years:
        study(args.root, y, args.shifted)
