"""Independent post-trade comparison against both frozen controls."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import rebound_churn, rebound_events
from scripts.ai_ma60_study import (
    attribution_for,
    audit_account,
    read,
    period,
    indices,
    net,
    paired_blocks,
)
from scripts.rebound_joint import CASES, CONTROL, scenarios


def limit(name, gate, breadth, m):
    """Independent upper bounds before risk reductions and volatility scaling."""
    if name not in CASES:
        raise ValueError(name)
    if name == "jointrisk":
        return gate
    if name == "breadthrisk":
        return pd.Series(
            np.select([breadth >= 0.6, breadth <= 0.3], [1.0, 0.0], default=0.5),
            index=gate.index,
        )
    if name in ("techrisk", "freerisk"):
        return m["tech_gate" if name == "techrisk" else "free_gate"].clip(lower=0.5)
    cap = gate.clip(lower=0.5)
    if name in ("confirmrisk", "bothrisk"):
        cap = cap.mask(gate.eq(0) & ~m.confirm, 0)
    if name != "openrisk":
        cap = cap.mask(gate.ne(1) & m.smooth.eq(0), 0)
    return cap


def verify_market(base, x, state, m):
    a = x.ai
    if not a.le(a.rolling(60).mean()).loc[state.index].equals(state.gate.eq(0)):
        raise ValueError("MA60 mismatch")
    if (
        not state.index.equals(m.index)
        or m.isna().any().any()
        or not m.wide_n.gt(0).all()
    ):
        raise ValueError("bad market coverage")
    confirm = (a > a.rolling(10).mean()) & (a > a.shift(5))
    if not (confirm.loc[m.index] & state.breadth.ge(0.5)).equals(m.confirm):
        raise ValueError("confirmation mismatch")
    tech = x[["growth", "star"]].pct_change(fill_method=None).mean(axis=1).fillna(0)
    level = (1 + tech).cumprod()
    if not np.allclose(m.tech, level.loc[m.index], rtol=0, atol=1e-10):
        raise ValueError("tech mismatch")
    match = state.breadth.ge(0.5)
    d = pd.DataFrame(
        dict(
            ai_off=state.gate.eq(0),
            broad=match,
            above20=a.gt(a.rolling(20).mean()),
            er=a.diff(20).abs() / a.diff().abs().rolling(20).sum(),
            tech=level.gt(level.rolling(60).mean()),
        )
    ).loc[state.index[:-1]]
    if d.isna().any().any():
        raise ValueError("missing diagnostic")
    d.to_csv(base / "divergence.csv")


def paired_effect(condition, target, actual, pnl):
    """Pair T-close targets with T+1 close holdings and account P&L, never T itself."""
    if (
        not condition.index.equals(target.index)
        or not condition.index[1:].equals(pnl.index)
        or not actual.index.equals(pnl.index)
        or not pd.api.types.is_bool_dtype(condition)
        or condition.isna().any()
        or not all(np.isfinite(x).all() for x in (target, actual, pnl))
    ):
        raise ValueError("unaligned execution diagnostic")
    keep = condition.iloc[:-1].to_numpy()
    planned = target.iloc[:-1][keep]
    return dict(
        sessions=int(keep.sum()),
        target_days=int(planned.gt(0).sum()),
        target_pct=100 * planned.mean(),
        actual_pct=100 * actual[keep].mean(),
        pnl_pp=pnl[keep].sum() / 10000,
    )


def exposure_study(base, state):
    data = {}
    for n in CASES:
        p = base / (n + "_0")
        log = read(p / "signals.csv")
        target = (
            log[log.selected]
            .groupby(level=0)
            .weight.sum()
            .reindex(state.index, fill_value=0)
        )
        actual = (
            read(p / "positions.csv")
            .groupby(level=0)
            .weight.sum()
            .reindex(state.index[1:], fill_value=0)
        )
        pnl = read(p / "equity_curve.csv").equity.loc[state.index].diff().iloc[1:]
        data[n] = target, actual, pnl
    weak = state.gate.eq(0)
    ref = data["smoothrisk"][0]
    conditions = {"weak": weak, "divergence": weak & state.breadth.ge(0.5)}
    for n in ["scalerisk", "bothrisk"]:
        conditions[n + "_above"] = weak & data[n][0].gt(ref + 1e-8)
    rows = []
    for name, cond in conditions.items():
        for n, (target, actual, pnl) in data.items():
            rows.append(
                dict(scope=name, name=n, **paired_effect(cond, target, actual, pnl))
            )
    pd.DataFrame(rows).to_csv(base / "exposure.csv", index=False)


def compare_accounts(accounts, gate):
    """Measure paired differences against both controls using the same prior-close state."""
    stats = []
    for name, (info, r, pnl) in accounts.items():
        for control in CONTROL:
            ref, c, ref_pnl = accounts[control]
            prefix = control.removesuffix("risk")
            info[prefix + "_pp"] = info["net"] - ref["net"]
            info[prefix + "_dd"] = info["dd"] - ref["dd"]
            rel = (1 + r) / (1 + c) - 1
            info[prefix + "_ex3"] = net(rel.drop(rel.nlargest(3).index))
            info[prefix + "_lo"], info[prefix + "_hi"] = np.percentile(
                paired_blocks(r, c), [2.5, 97.5]
            )
            difference = (pnl - ref_pnl) / 10000
            contributions = []
            for g, regime in [(0, "off"), (0.5, "half"), (1, "strong")]:
                v = difference[gate.iloc[:-1].eq(g).to_numpy()].sum()
                contributions.append(v)
                info[prefix + "_" + regime] = v
            if abs(sum(contributions) - info[prefix + "_pp"]) > 1e-8:
                raise ValueError("regime accounting")
        stats.append(info)
    return stats


def study(root, year):
    base = root / year
    folder, days, offset = period(year)
    s = read(base / "state.csv")
    m = read(base / "market.csv")
    x = indices(days)
    if not s.index.equals(days[offset:]):
        raise ValueError("invalid calendar")
    verify_market(base, x, s, m)
    stats, annual = [], {}
    for k, stress, names in scenarios(year):
        accounts = {}
        for name in names:
            p = base / (f"{name}_{k}" + ("_slip" if stress else ""))
            cap = limit(name, s.gate, s.breadth, m)
            info, r, pnl = audit_account(
                p, folder, days, offset, s.gate, cap, k, 0.0015 if stress else 0.00075
            )
            info.update(name=name, k=k, stress=stress)
            accounts[name] = (info, r, pnl)
            if k == 0 and not stress:
                annual[name] = r.groupby(r.index.year).apply(net)
        stats.extend(compare_accounts(accounts, s.gate))
    tab = pd.DataFrame(stats)
    tab.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    rebound_events.study(base, CASES)
    rebound_churn.study(base, s, m, x.ai, CASES)
    exposure_study(base, s)
    attribution_for(base, folder, days, offset, CASES)
    for key in ["symbol", "industry", "liquidity", "date"]:
        vals = pd.read_csv(base / (key + "_pnl.csv"))
        for name in CASES:
            row = tab[(tab.name == name) & (tab.k == 0) & ~tab.stress].iloc[0]
            if not np.isclose(vals[name].sum(), row.net, rtol=0, atol=1e-8):
                raise ValueError(("attribution", name, key))
    print(
        year,
        "verified",
        len(stats),
        "accounts. Maximum daily error",
        tab.ledger_error.max(),
        flush=True,
    )
    print(
        tab.iloc[: len(CASES)][
            ["name", "net", "dd", "smooth_pp", "joint_pp", "triggers", "turn"]
        ]
        .round(3)
        .to_string(index=False)
    )


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
