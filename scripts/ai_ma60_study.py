"""Post-trade checks and comparisons. Nothing here is imported during selection."""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.exit_study import ledger
from scripts.ai_ma60_joint import CASES, scenarios
from scripts.ai_ma60_events import study as events
from scripts.ai_sleeves_study import (
    verify,
    read,
    net,
    period,
    indices,
    rebuild,
    paired_blocks,
)


def audit(path, folder, days, offset, gate, name, shift, slip):
    max_weak = dict(zip(CASES, [0, 0.5, 0.5, 0.25]))[name]
    limit = gate.mask(gate == 0, max_weak)
    return audit_account(path, folder, days, offset, gate, limit, shift, slip)


def audit_account(path, folder, days, offset, gate, limit, shift, slip):
    """Keep original MA60 attribution separate from the candidate's target cap."""
    if not limit.index.equals(gate.index) or not limit.between(0, 1).all():
        raise ValueError("invalid limit calendar")
    m = json.loads((path / "metrics.json").read_text(encoding="utf8"))
    if m["cost_rates"] != dict(
        commission_rate=0.00025,
        commission_min=5,
        stamp_duty_rate=0.0005,
        slippage_rate=slip,
    ):
        raise ValueError((path, "fees"))
    eq = read(path / "equity_curve.csv").equity
    if (
        not eq.index.equals(days)
        or not eq.iloc[: offset + 1 + shift].eq(1e6).all()
        or not np.isfinite(eq).all()
        or not eq.gt(0).all()
    ):
        raise ValueError((path, "calendar or cash"))
    log = read(path / "signals.csv")
    triggers, repeats, flat, longest = verify(eq, log, True)
    picks = log[log.selected]
    if (
        not picks.index.isin(days[offset + shift :]).all()
        or picks.reset_index().duplicated(["trade_date", "symbol"]).any()
        or not picks.weight.between(0, 0.120000001, inclusive="right").all()
        or picks.groupby(level=0).size().max() > 45
    ):
        raise ValueError((path, "invalid target"))
    total = picks.groupby(level=0).weight.sum().reindex(gate.index, fill_value=0)
    if (total > limit + 1e-9).any():
        raise ValueError((path, "exposure"))
    audit = rebuild(path, folder=folder, offset=offset, slippage=slip)
    audit.to_csv(path / "return_audit.csv")
    eq = eq.iloc[offset:]
    r = eq.pct_change().iloc[1:]
    aligned = m["aligned"]
    if (
        not r.index.equals(audit.index)
        or not np.allclose(audit.ret, r, atol=1e-10, rtol=0)
        or not np.isclose(net(r), m["cumulative_return"] * 100, atol=1e-8, rtol=0)
        or not np.isclose((eq / eq.cummax() - 1).min(), aligned["drawdown"])
        or aligned["days"] != len(r)
    ):
        raise ValueError((path, "ledger"))
    exposure = (
        read(path / "positions.csv")
        .groupby(level=0)
        .weight.sum()
        .reindex(r.index, fill_value=0)
    )
    weak = gate.iloc[:-1].eq(0).to_numpy()
    info = dict(
        net=net(r),
        dd=100 * aligned["drawdown"],
        sharpe=aligned["sharpe"],
        turn=aligned["turnover"],
        held=aligned["held_days"],
        triggers=triggers,
        repeats=repeats,
        flat=flat,
        longest=longest,
        exposure=100 * exposure.mean(),
        weak_target_days=int((total.iloc[:-1][weak] > 0).sum()),
        weak_exposure=100 * exposure[weak].mean(),
        fills=m["n_filled_trades"],
        blocked=m["n_blocked_trades"],
        costs_yuan=float(((audit.fees + audit.slip) * eq.shift().iloc[1:]).sum()),
        ledger_error=float(audit["diff"].abs().max()),
    )
    return info, r, eq.diff().iloc[1:]


def liquidity(pnl, amount, held=None):
    """Prior 20-session turnover at entry. Retain the tag through the closing sale."""
    dates = amount.index
    averages = amount.rolling(20).mean().shift()
    if not pnl.date.isin(dates).all() or not pnl.date.is_monotonic_increasing:
        raise ValueError("missing or unsorted sessions")
    if held is None:
        held = set(zip(pnl.date, pnl.symbol))
    previous = dict(zip(dates[1:], dates))
    tags, out = {}, []
    for d, code in zip(pnl.date, pnl.symbol):
        if (previous[d], code) not in held:
            avg = averages.at[d, code]
            if not np.isfinite(avg) or avg <= 0:
                raise ValueError(("missing entry turnover", d, code))
            tags[code] = "low" if avg < 1e8 else "mid" if avg < 1e9 else "high"
        out.append(tags[code])
    return pd.Series(out, index=pnl.index)


def attribution(base, folder, days, offset):
    return attribution_for(base, folder, days, offset, CASES)


def attribution_for(base, folder, days, offset, names):
    """Use dated turnover for grouping and static industries for descriptive audit only."""
    data = Path("data") / folder
    industry = (
        pd.read_parquet(data / "instruments.parquet").set_index("symbol").industry
    )
    accounts = []
    for name in names:
        p = base / (name + "_0")
        pnl, _, _ = ledger(p, base.name, folder=folder, offset=offset)
        pos = pd.read_csv(
            p / "positions.csv", parse_dates=["trade_date"], dtype={"symbol": str}
        )
        held = set(zip(pos.trade_date, pos.symbol))
        a = pd.read_parquet(
            data / "bars.parquet",
            columns=["trade_date", "symbol", "amount"],
            filters=[("symbol", "in", list(pnl.symbol.unique()))],
        )
        a.trade_date = pd.to_datetime(a.trade_date)
        amounts = a.pivot(
            index="trade_date", columns="symbol", values="amount"
        ).reindex(days)
        pnl["liquidity"] = liquidity(pnl, amounts, held)
        pnl["industry"] = pnl.symbol.map(industry).fillna("unknown")
        accounts.append(pnl.assign(name=name))
    all_pnl = pd.concat(accounts, ignore_index=True)
    for key in ("liquidity", "industry", "symbol", "date"):
        table = all_pnl.groupby([key, "name"]).pnl.sum().unstack(fill_value=0) / 10000
        for name in names[1:]:
            table[name + "_delta"] = table[name] - table.jointrisk
        table.to_csv(base / (key + "_pnl.csv"))


def study(root, y):
    base = root / y
    folder, days, offset = period(y)
    gate = read(base / "state.csv").gate
    x = indices(days).ai
    if not x.le(x.rolling(60).mean()).iloc[offset:].equals(gate.eq(0)):
        raise ValueError("MA60 state mismatch")
    rows, annual = [], {}
    for k, stress in scenarios(y):
        for n in CASES:
            label = f"{n}_{k}" + ("_slip" if stress else "")
            row, r, pnl = audit(
                base / label,
                folder,
                days,
                offset,
                gate,
                n,
                k,
                0.0015 if stress else 0.00075,
            )
            if n == "jointrisk":
                control = r
                control_pnl = pnl
            rel = (1 + r) / (1 + control) - 1
            row.update(
                name=n,
                k=k,
                stress=stress,
                delta=net(r) - net(control),
                rel_ex3=net(rel.drop(rel.nlargest(3).index)),
            )
            row["low"], row["high"] = np.percentile(
                paired_blocks(r, control), [2.5, 97.5]
            )
            # Exact decomposition of the difference in final wealth; includes prior exposure drift.
            diff = (pnl - control_pnl) / 10000
            for g, field in [(0, "off"), (0.5, "half"), (1, "strong")]:
                row[field] = diff[gate.iloc[:-1].eq(g).to_numpy()].sum()
            if abs(row["off"] + row["half"] + row["strong"] - row["delta"]) > 1e-8:
                raise ValueError("P&L by prior regime")
            if not k and not stress:
                annual[n] = r.groupby(r.index.year).apply(net)
            rows.append(row)
    table = pd.DataFrame(rows)
    table.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    events(base)
    attribution(base, folder, days, offset)
    print(
        y,
        table[["name", "k", "stress", "net", "dd", "delta", "low", "high"]]
        .round(3)
        .to_string(index=False),
        sep="\n",
        flush=True,
    )


if __name__ == "__main__":
    for year in sys.argv[2:]:
        study(Path(sys.argv[1]), year)
