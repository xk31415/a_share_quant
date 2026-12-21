"""Post-trade rebound event windows. Forward observations never enter selection."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_ma60_events import account


def windows(entries, equity, active):
    """Five execution closes per event, keeping the earliest overlapping start."""
    dates = equity.index
    starts = pd.DatetimeIndex(entries)
    pos = dates.get_indexer(starts)
    if (
        not dates.equals(active.index)
        or not dates.is_monotonic_increasing
        or dates.hasnans
        or not starts.is_monotonic_increasing
        or (pos <= 0).any()
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
        or not active.between(0, 1 + 1e-9).all()
    ):
        raise ValueError("invalid windows, cash anchor or exposure")
    rows = []
    after = 0
    for i in pos:
        # The denominator is the close BEFORE the first opening fill.
        if i < after:
            rows.append((dates[i], pd.NaT, "overlap", np.nan, np.nan))
            continue
        after = i + 5
        if after > len(dates):
            rows.append((dates[i], pd.NaT, "pending", np.nan, np.nan))
            continue
        net = 100 * (equity.iloc[i + 4] / equity.iloc[i - 1] - 1)
        weight = 100 * active.iloc[i:after].mean()
        rows.append((dates[i], dates[i + 4], "full", net, weight))
    return pd.DataFrame(
        rows, columns=["entry", "end", "status", "net_pct", "active_pct"]
    )


def observed(path, dates):
    def read(file):
        return pd.read_csv(
            path / file, index_col=0, parse_dates=True, dtype={"symbol": str}
        )

    # Match previous-close targets against actual stocks; retain zero days.
    log = read("signals.csv")
    picks = log[log.selected & log.weight.gt(0)]
    targets = set(zip(picks.index, picks.symbol))
    pos = read("positions.csv")
    prior = dict(zip(dates[1:], dates[:-1]))
    keep = [(prior[d], s) in targets for d, s in zip(pos.index, pos.symbol)]
    active = pos.loc[keep, "weight"].groupby(level=0).sum().reindex(dates, fill_value=0)
    return read("equity_curve.csv").equity.loc[dates], active


def compound(values):
    return 100 * ((1 + values / 100).prod() - 1) if len(values) else np.nan


def compare(name, source, entries, books, ai):
    detail = windows(entries, *books[name]).assign(name=name, source=source)
    # Even on the account's own dates, evaluate both controls on exactly those dates.
    for ref in ("jointrisk", "smoothrisk"):
        data = windows(entries, *books[ref])
        detail[ref + "_pct"] = data.net_pct
    detail["ai_pct"] = windows(entries, ai, ai * 0).net_pct
    done = detail[detail.status.eq("full")]
    net = compound(done.net_pct)
    row = dict(
        name=name,
        source=source,
        full=len(done),
        overlap=detail.status.eq("overlap").sum(),
        pending=detail.status.eq("pending").sum(),
        net_pct=net,
        mean_pct=done.net_pct.mean(),
        losses=done.net_pct.lt(0).sum(),
        active_pct=done.active_pct.mean(),
        vs_smooth_pp=net - compound(done.smoothrisk_pct),
        vs_joint_pp=net - compound(done.jointrisk_pct),
        ai_pct=compound(done.ai_pct),
    )
    return row, detail


def study(base, names):
    """Audit one independent segment. Do not concatenate accounts across segments."""
    names = tuple(names)
    if not {"smoothrisk", "jointrisk"} <= set(names) or len(names) != len(set(names)):
        raise ValueError("both controls required; duplicate account")
    gate = pd.read_csv(base / "state.csv", index_col=0, parse_dates=True).gate
    ai = pd.read_csv(base / "indices.csv", index_col=0, parse_dates=True).ai
    if not gate.index.equals(ai.index):
        raise ValueError("index and state calendars differ")

    ten, events, crosses, books = [], {}, [], {}
    for n in names:
        path = base / f"{n}_0"
        row, entries, recoveries = account(path, gate)
        ten.append(dict(name=n, **row))
        events[n] = entries.assign(name=n)
        crosses.append(recoveries.assign(name=n))
        books[n] = observed(path, gate.index)
        if not np.allclose(
            100 * books[n][1].loc[recoveries.date], recoveries.active_weight_pct
        ):
            raise ValueError(f"active exposure mismatch: {n}")

    summaries, details = [], []
    for source in ("own", "smoothrisk"):
        for n in names:
            starts = events[n if source == "own" else source].entry
            row, table = compare(n, source, starts, books, ai)
            summaries.append(row)
            details.append(table)
    ten, five = pd.DataFrame(ten), pd.DataFrame(summaries)
    ten.to_csv(base / "event_summary.csv", index=False)
    five.to_csv(base / "window_summary.csv", index=False)
    for file, frames in (
        ("early_entries", list(events.values())),
        ("recoveries", crosses),
        ("windows_5d", details),
    ):
        nonempty = [frame for frame in frames if not frame.empty]
        pd.concat(nonempty or frames[:1], ignore_index=True).to_csv(
            base / f"{file}.csv", index=False
        )
    return ten, five


if __name__ == "__main__":
    study(Path(sys.argv[1]), sys.argv[2:])
