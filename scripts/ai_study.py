"""Rebuild daily P&L, verify execution, and compare aligned subperiods."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_main import NAMES, period
from scripts.audit_hype_trials import rebuild
from scripts.exit_study import ledger
from scripts.risk_study import paired_blocks


def stats(s):
    return [(s.iloc[-1] / s.iloc[0] - 1) * 100, (s / s.cummax() - 1).min() * 100]


def study(root, y):
    folder, days, offset = period(y)
    base = root / y
    x = pd.read_csv(base / "indices.csv", index_col=0, parse_dates=True)
    if not x.index.equals(days[offset:]):
        raise ValueError("dates")
    summary = []
    held = {}
    for name in ["dual", *NAMES]:
        p = base / name
        eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
        if not eq.index.equals(days) or not eq.iloc[: offset + 1].eq(1e6).all():
            raise ValueError("alignment")
        x[name] = eq
        t = pd.read_csv(p / "trades.csv")
        t = t[t.shares > 0]
        mult = 2 if name == "full2" else 1
        fees = (
            (t.price * t.shares * 0.00025).clip(lower=5)
            + t.price * t.shares * 0.0005 * t.direction.eq("sell")
        ) * mult
        if not np.allclose(t.cost, fees, atol=1e-7, rtol=0):
            raise ValueError("fees")
        a = rebuild(p, folder=folder, offset=offset, slippage=0.00075 * mult)
        a.to_csv(p / "return_audit.csv")
        pos = pd.read_csv(p / "positions.csv", parse_dates=["trade_date"])
        w = pos.groupby("trade_date").weight.sum().reindex(a.index, fill_value=0)
        m = json.loads((p / "metrics.json").read_text(encoding="utf8"))["aligned"]
        if name.startswith("full"):
            log = pd.read_csv(p / "signals.csv")
            u = log[log.selected]
            if (
                u.weight.max() > 0.12000001
                or u.groupby(["trade_date", "theme"]).weight.sum().max() > 1 / 3 + 1e-8
                or u.duplicated(["trade_date", "symbol"]).any()
            ):
                raise ValueError("cap")
        if name in {"rotation", "leaders", "full", "state"}:
            detail, extra, _pnl = ledger(p, y, folder=folder, offset=offset)
            attr = (
                detail.groupby("theme").pnl.sum().sort_values(ascending=False) / 10000
            )
            print(
                name,
                "chain",
                attr.round(2).to_dict(),
                "top3 zero annual",
                round(extra["最高三日置零年化%"], 2),
            )
            print(
                "top",
                detail.groupby("symbol")
                .pnl.sum()
                .nlargest(3)
                .div(10000)
                .round(2)
                .to_dict(),
            )
        signals = pd.read_csv(p / "signals.csv", parse_dates=["trade_date"])
        flat = signals[
            signals.kind.eq("flat") & signals.trade_date.isin(x.index[:-1])
        ].trade_date.nunique()
        held[name] = w.gt(0)
        summary.append(
            [
                name,
                *stats(x[name]),
                100 * m["annual"],
                m["sharpe"],
                w.mean() * 100,
                w.gt(0).sum(),
                m["turnover"],
                100 * pos.weight.max(),
                a["diff"].abs().max(),
                flat,
            ]
        )
        print(y, name, "reconciled", flush=True)
    s = pd.DataFrame(
        summary,
        columns=[
            "name",
            "return",
            "drawdown",
            "annual",
            "sharpe",
            "avg",
            "held",
            "turnover",
            "max",
            "error",
            "circuit",
        ],
    ).set_index("name")
    print(s.round(2).to_string())
    s.to_csv(base / "comparison.csv")
    for control in ["dual", "ai", "liquid"]:
        print(
            control,
            "annual CI",
            np.percentile(
                paired_blocks(
                    x.full.pct_change().dropna(), x[control].pct_change().dropna()
                ),
                [2.5, 97.5],
            ).round(2),
        )
    group = held["rotation"].astype(int) * 2 + held["leaders"].astype(int)
    gains = x[["rotation", "leaders"]].diff().iloc[1:].div(10000).groupby(group).sum()
    gains["days"] = group.value_counts()
    print(gains.round(2))
    gains.to_csv(base / "exposure_split.csv")
    x.to_csv(base / "curves.csv")
    rows = {}
    periods = {"total": x.index[1:]}
    for k in sorted(set(x.index[1:].year)):
        periods[str(k)] = x.index[x.index.year == k]
    if y == "2026":
        periods["H1"] = x.index[1:][x.index[1:] < "2026-07-01"]
        periods["H2"] = x.index[x.index >= "2026-07-01"]
    for key, d in periods.items():
        z = x.loc[x.index[x.index.get_loc(d[0]) - 1] : d[-1]]
        rows[key] = {n: stats(z[n])[0] for n in z}
        rows[key].update({n + "_dd": stats(z[n])[1] for n in ["dual", "full", "ai"]})
    r = pd.DataFrame.from_dict(rows, orient="index")
    r.to_csv(base / "periods.csv")
    print(r.round(2).to_string())
    diag = pd.read_csv(base / "state.csv").iloc[:-1]
    if not pd.DatetimeIndex(pd.to_datetime(diag.date)).equals(x.index[:-1]):
        raise ValueError("state misalignment")
    regimes = (
        x[["ai", "leaders", "state", "full"]]
        .pct_change()
        .iloc[1:]
        .mul(10000)
        .groupby(diag.gate.to_numpy())
        .mean()
    )
    regimes["days"] = diag.gate.value_counts()
    regimes.to_csv(base / "conditional_bps.csv")
    print(regimes.round(2))
    print(
        "states",
        diag.gate.value_counts().to_dict(),
        "groups",
        diag.groups.min(),
        diag.groups.max(),
        "stocks",
        diag.n.min(),
        diag.n.max(),
    )


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
