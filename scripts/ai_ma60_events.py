"""Post-trade MA60 diagnostics. Forward windows never feed trading signals."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_ma60_joint import CASES


def analyze(gate, equity, held, bought):
    """Use consecutive daily closes starting with the initial cash anchor."""
    dates = gate.index
    if (
        len(dates) < 2
        or not dates.is_unique
        or not dates.is_monotonic_increasing
        or dates.hasnans
        or not gate.isin([0, 0.5, 1]).all()
        or any(not x.index.equals(dates) for x in (equity, held, bought))
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
        or any(
            not pd.api.types.is_bool_dtype(x) or x.isna().any() for x in (held, bought)
        )
    ):
        raise ValueError("invalid event calendar or observations")
    opened = held & ~held.shift(fill_value=False)
    if held.iloc[0] or bought.iloc[0] or (opened & ~bought).any():
        raise ValueError("opening without buy fill or missing cash anchor")
    weak = gate.eq(0)
    prior_weak = weak.shift(fill_value=False)
    cross = prior_weak & ~weak
    crossings = pd.DataFrame({"date": dates[cross], "held": held[cross].to_numpy()})
    rows = []
    for j in np.flatnonzero(opened & prior_weak):
        # The execution close is day one. Recovery is a market label even if
        # the account exited earlier. Stop its P&L at the first flat close.
        stop = min(j + 10, len(dates))
        hits = np.flatnonzero(~weak.iloc[j:stop])
        lead = int(hits[0]) + 1 if hits.size else None
        result = "recovered" if lead else "missed" if stop - j == 10 else "pending"
        end = j + lead - 1 if lead else stop - 1
        exits = np.flatnonzero(~held.iloc[j : end + 1])
        if exits.size:
            end = j + int(exits[0])
        net = 100 * (equity.iloc[end] / equity.iloc[j - 1] - 1)
        rows.append(
            (dates[j - 1], dates[j], result, lead, dates[end], bool(exits.size), net)
        )

    events = pd.DataFrame(
        rows, columns="signal entry result lead end exited net_pct".split()
    )
    hit = events[events.result == "recovered"]
    miss = events[events.result == "missed"]

    def compound(frame):
        return 100 * ((1 + frame.net_pct.astype(float) / 100).prod() - 1)

    summary = dict(
        entries=len(events),
        recovered=len(hit),
        missed=len(miss),
        pending=len(events) - len(hit) - len(miss),
        recovery_pct=(
            100 * len(hit) / (len(hit) + len(miss)) if len(hit) + len(miss) else None
        ),
        lead_median=hit.lead.median() if len(hit) else None,
        exited=int(events.exited.sum()),
        early_net_pct=compound(events),
        recovered_net_pct=compound(hit),
        missed_net_pct=compound(miss),
        missed_losses=int((miss.net_pct < 0).sum()),
        crosses=len(crossings),
        captured=int(crossings.held.sum()),
        capture_pct=100 * crossings.held.mean() if len(crossings) else None,
    )
    return summary, events, crossings


def account(path, gate):
    def read(file):
        return pd.read_csv(
            path / file,
            index_col="trade_date",
            parse_dates=["trade_date"],
            dtype={"symbol": str},
        )

    eq = read("equity_curve.csv").equity.loc[gate.index[0] :]
    pos = read("positions.csv")
    trades = read("trades.csv")
    fills = trades[trades.direction.eq("buy") & trades.shares.gt(0)]
    held = pd.Series(gate.index.isin(pos.index), index=gate.index)
    bought = pd.Series(gate.index.isin(fills.index), index=gate.index)
    stats = json.loads((path / "metrics.json").read_text(encoding="utf8"))["aligned"]
    if (
        not pos.shares.gt(0).all()
        or not pos.index.isin(gate.index).all()
        or not fills.index.isin(gate.index).all()
        or len(fills) != stats["buy_fills"]
        or held.sum() != stats["held_days"]
        or len(gate) - 1 != stats["days"]
    ):
        raise ValueError(f"invalid position, fill or calendar coverage: {path}")
    summary, events, crossings = analyze(gate, eq, held, bought)

    # An unsold limit-down position can be present at a cross without any
    # intended exposure. Match by stock and previous session, not just by date.
    log = read("signals.csv")
    selected = log[log.selected & log.weight.gt(0)]
    targets = set(zip(selected.index, selected.symbol))
    prior = dict(zip(gate.index[1:], gate.index[:-1]))
    if any((prior[t], s) not in targets for t, s in zip(fills.index, fills.symbol)):
        raise ValueError(f"buy without preceding signal: {path}")
    active = [(prior[t], s) in targets for t, s in zip(pos.index, pos.symbol)]
    if not np.isfinite(pos.weight).all() or (pos.weight < 0).any():
        raise ValueError("invalid holding weights")
    weights = pos.loc[active, "weight"].groupby(level=0).sum()
    crossings["active_weight_pct"] = 100 * crossings.date.map(weights).fillna(0)
    crossings["intended"] = crossings.active_weight_pct.gt(0)
    # Include missed recoveries at zero to avoid overstating effective exposure.
    summary["median_weight_pct"] = (
        crossings.active_weight_pct.median() if len(crossings) else None
    )
    summary["mean_weight_pct"] = (
        crossings.active_weight_pct.mean() if len(crossings) else None
    )
    summary["intended"] = int(crossings.intended.sum())
    summary["intended_pct"] = (
        100 * crossings.intended.mean() if len(crossings) else None
    )
    return summary, events, crossings


def study(base):
    gate = pd.read_csv(base / "state.csv", index_col=0, parse_dates=True).gate
    rows, episodes, crosses = [], [], []
    for name in CASES:
        summary, events, crossings = account(base / f"{name}_0", gate)
        rows.append(dict(name=name, **summary))
        episodes.append(events.assign(name=name))
        crosses.append(crossings.assign(name=name))
    table = pd.DataFrame(rows)
    table.to_csv(base / "event_summary.csv", index=False)
    nonempty = [frame for frame in episodes if not frame.empty]
    pd.concat(nonempty or episodes[:1], ignore_index=True).to_csv(
        base / "early_entries.csv", index=False
    )
    pd.concat(crosses, ignore_index=True).to_csv(base / "recoveries.csv", index=False)
    print(base.name, table.round(3).to_string(index=False), sep="\n")


if __name__ == "__main__":
    for year in sys.argv[2:]:
        study(Path(sys.argv[1]) / year)
