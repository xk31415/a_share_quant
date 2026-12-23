"""Read-only replay of the budget ledger and T+1 exposures, without strategy imports."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROXY = {"trialrisk": "ai", "pairrisk": "ai", "allrisk": "equal"}


def validate_before(day, market, breadth, *, filtered):
    """Bound raw exposure independently, even when a zero multiplier hides it."""
    if (
        not market.index.equals(day.index)
        or not breadth.index.equals(day.index)
        or not market["size"].between(0, 1).all()
        or not np.isfinite(market.vol).all()
        or not market.vol.ge(0).all()
        or not market["mode"].isin(["up", "down", "range"]).all()
        or not market[["above", "breakout"]].isin([False, True]).all().all()
        or not breadth.between(0, 1).all()
    ):
        raise ValueError("invalid regime inputs")
    strong = day.gate.eq(1)
    vol = market.vol.clip(lower=0.01)
    limit = (0.5 * market["size"] * (0.15 / vol).clip(upper=1)).where(
        ~strong, (0.35 / vol).clip(upper=1)
    )
    if filtered:
        # An active filter with a nonempty book always has a positive raw
        # target. The previous raw target, not the locked target, proves carry.
        weak = day.gate.eq(0)
        carry = (weak & day.before.gt(0)).shift(fill_value=False)
        enter = market.breakout & breadth.ge(0.5)
        hold = carry & breadth.ge(0.4)
        allowed = market["mode"].eq("up") | (
            market["mode"].eq("range") & market.above & (enter | hold)
        )
        limit = limit.mask(weak & ~allowed, 0)
    bad = day.before.gt(limit + 1e-10)
    if bad.any():
        raise ValueError(f"unfiltered pre-budget exposure on {day.index[bad][0]}")


def audit_daily(gate, equity, budget, target, held):
    """Reconstruct ratchets by grouped running minimum, independent of Budget.step."""
    dates = gate.index
    if (
        not len(dates)
        or not dates.is_unique
        or dates.hasnans
        or not dates.is_monotonic_increasing
        or any(not dates.equals(x.index) for x in (equity, budget, target, held))
        or not gate.isin([0, 0.5, 1]).all()
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
        or not held.between(0, 1 + 1e-9).all()
        or not target.between(0, 1 + 1e-9).all()
        or not budget.before.ge(0).all()
        or not budget.before.le(gate.clip(lower=0.5) + 1e-9).all()
    ):
        raise ValueError("invalid budget calendar, gate, equity or weight")

    weak = gate.eq(0)
    group = weak.ne(weak.shift()).cumsum()
    start = equity.groupby(group).transform("first")
    trough = equity.groupby(group).cummin() / start
    size = np.select([trough <= 0.99 + 1e-9, trough <= 0.995 + 1e-9], [0.0, 0.5], 1.0)
    size = pd.Series(size, index=dates).where(weak, 1.0)
    for key, expected in (
        ("gate", gate),
        ("equity", equity),
        ("anchor", start.where(weak, 0)),
        ("scale", size),
        ("after", budget.before * size),
        ("after", target),
    ):
        ok = np.isclose(budget[key], expected, rtol=1e-13, atol=1e-11)
        if not ok.all():
            raise ValueError(f"budget mismatch {key} on {dates[~ok][0]}")
    return budget.assign(
        group=group,
        held=held,
        next_held=held.shift(-1),
        next_equity=equity.shift(-1),
        next_date=dates.to_series().shift(-1),
    )


def spells(day, previous_gate=None):
    """Weak signals S..E control returns from S close through E+1 close."""
    rows = []
    for _, g in day[day.gate.eq(0)].groupby("group"):
        # Last signal can trigger the budget but has no observed execution.
        tradable = g.next_date.notna()
        affected = g[tradable & g.before.gt(0) & g.scale.lt(1)]
        half, stop = affected[affected.scale.eq(0.5)], affected[affected.scale.eq(0)]
        first, last = g.index[0], g.index[-1]
        right = last == day.index[-1]
        nav = g.equity.iloc[0]
        finish = g.equity.iloc[-1] if right else g.next_equity.iloc[-1]
        rows.append(
            dict(
                start=first,
                last_signal=last,
                end=last if right else g.next_date.iloc[-1],
                left_truncated=first == day.index[0] and previous_gate in (None, 0),
                right_truncated=right,
                signals=len(g),
                executable_days=int(tradable.sum()),
                triggered=bool(g.scale.lt(1).any()),
                stopped=bool(g.scale.eq(0).any()),
                first_trigger=g.index[g.scale.lt(1)].min(),
                first_stop=g.index[g.scale.eq(0)].min(),
                affected_days=len(affected),
                half_days=len(half),
                stop_days=len(stop),
                half_lower=int(half.next_held.lt(half.held).sum()),
                stop_residual=int(stop.next_held.gt(0).sum()),
                before_pct=100 * affected.before.mean(),
                after_pct=100 * affected.after.mean(),
                next_pct=100 * affected.next_held.mean(),
                carry_pct=100 * g.held.iloc[0],
                anchor=nav,
                net_pct=100 * (finish / nav - 1),
                pnl=finish - nav,
            )
        )
    return rows


def account(path, gate, budget):
    def read(file):
        return pd.read_csv(path / file, index_col=0, parse_dates=True)

    eq = read("equity_curve.csv").equity.loc[gate.index[0] :]
    pos = read("positions.csv")
    log = read("signals.csv")
    picks = log[log.selected]
    m = json.loads((path / "metrics.json").read_text(encoding="utf8"))["aligned"]
    if (
        not picks.index.isin(gate.index).all()
        or not picks.weight.between(0, 0.12 + 1e-9, inclusive="right").all()
        or not pos.index.isin(gate.index[1:]).all()
        or not pos.weight.between(0, 1 + 1e-9).all()
        or not pos.shares.gt(0).all()
        or m["held_days"] != pos.index.nunique()
    ):
        raise ValueError(f"invalid signal or execution coverage: {path}")
    target = picks.groupby(level=0).weight.sum().reindex(gate.index, fill_value=0)
    held = pos.groupby(level=0).weight.sum().reindex(gate.index, fill_value=0)
    if (
        held.gt(0) & held.shift(fill_value=0).eq(0) & target.shift(fill_value=0).eq(0)
    ).any():
        raise ValueError(f"opened without previous target: {path}")
    return audit_daily(gate, eq, budget, target, held)


def study(base):
    data = pd.read_csv(base / "budgets.csv", parse_dates=["date"], index_col="date")
    regime = pd.read_csv(base / "regimes.csv", parse_dates=["date"])
    gates = regime.pivot(index="date", columns="proxy", values="gate")
    state = pd.read_csv(base / "state.csv", index_col=0, parse_dates=True)
    labels = {
        p.name for p in base.iterdir() if p.is_dir() and p.name.split("_")[0] in PROXY
    }
    if not labels or set(data.label) != labels or not gates.index.equals(state.index):
        raise ValueError("missing budget account or regime date")
    summaries, detail = [], []
    for label in sorted(labels):
        name, k = label.removesuffix("_slip").split("_")
        shift = int(k)
        proxy = PROXY[name]
        gate = gates[proxy]
        day = account(base / label, gate.iloc[shift:], data[data.label.eq(label)])
        market = regime[regime.proxy.eq(proxy)].set_index("date").iloc[shift:]
        validate_before(
            day, market, state.breadth.iloc[shift:], filtered=name != "trialrisk"
        )
        rows = spells(day, gate.iloc[shift - 1] if shift else None)
        detail.extend(dict(label=label, proxy=proxy, **r) for r in rows)
        totals = {
            key: sum(int(r[key]) for r in rows)
            for key in (
                "triggered",
                "stopped",
                "executable_days",
                "affected_days",
                "half_days",
                "stop_days",
                "half_lower",
                "stop_residual",
            )
        }
        changed = day[day.next_date.notna() & day.before.gt(0) & day.scale.lt(1)]
        summaries.append(
            dict(
                label=label,
                proxy=proxy,
                spells=len(rows),
                **totals,
                affected_spells=sum(r["affected_days"] > 0 for r in rows),
                before_pct=100 * changed.before.mean(),
                after_pct=100 * changed.after.mean(),
                next_pct=100 * changed.next_held.mean(),
                weak_net_pct=100
                * (np.prod([1 + r["net_pct"] / 100 for r in rows]) - 1),
                weak_pnl=sum(r["pnl"] for r in rows),
            )
        )
    table = pd.DataFrame(summaries)
    pd.DataFrame(detail).to_csv(base / "budget_spells.csv", index=False)
    table.to_csv(base / "budget_summary.csv", index=False)
    return table


if __name__ == "__main__":
    for directory in sys.argv[1:]:
        print(study(Path(directory)).round(4).to_string(index=False))
