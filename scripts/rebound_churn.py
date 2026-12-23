"""Ex-post separation of short-lived market signals and actual net round trips."""

import numpy as np
import pandas as pd

from scripts.ai_ma60_study import read


def spells(equity, held, costs):
    """Fully flat to fully flat, no invented closing fill at a sample boundary."""
    days = equity.index
    if (
        not days.equals(held.index)
        or not days.equals(costs.index)
        or not days.is_unique
        or not days.is_monotonic_increasing
        or not pd.api.types.is_bool_dtype(held)
        or held.isna().any()
        or held.iloc[0]
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
        or not np.isfinite(costs).all()
        or not costs.ge(0).all()
    ):
        raise ValueError("bad churn data")
    prev = held.shift(fill_value=False)
    starts = np.flatnonzero(held & ~prev)
    exits = np.flatnonzero(prev & ~held)
    rows = []
    for j, i in enumerate(starts):
        done = j < len(exits)
        stop = exits[j] if done else len(days) - 1
        if done and not stop > i:
            raise ValueError("wrong exit")
        next_i = starts[j + 1] if j + 1 < len(starts) else None
        pnl = equity.iloc[stop] - equity.iloc[i - 1] if done else np.nan
        rows.append(
            dict(
                signal=days[i - 1],
                entry=days[i],
                exit=days[stop] if done else pd.NaT,
                complete=done,
                held=stop - i + int(not done),
                net_pct=100 * pnl / equity.iloc[i - 1],
                pnl=pnl,
                cost=costs.iloc[i : stop + 1].sum(),
                reentry=next_i is not None and next_i - stop <= 5,
                next_entry=days[next_i] if next_i is not None else pd.NaT,
            )
        )
    return pd.DataFrame(rows)


def longest_loss(frame):
    loss = frame.net_pct.lt(0)
    return int(loss.groupby((~loss).cumsum()).sum().max()) if len(frame) else 0


def study(base, state, market, ai, names):
    # Absolute net change as a fraction of the path travelled in the prior 20 sessions.
    distance = ai.diff().abs().rolling(20).sum()
    efficiency = ai.diff(20).abs() / distance
    eff = efficiency.loc[state.index]
    if not eff.between(0, 1 + 1e-10).all():
        raise ValueError("missing efficiency ratio")
    weak = state.gate.eq(0)
    watch = (weak & market.confirm & market.smooth.gt(0)).iloc[:-1]
    blocks = []
    for _, block in watch[watch].groupby(watch.ne(watch.shift()).cumsum()):
        start = block.index[0]
        blocks.append(
            dict(
                start=start,
                last=block.index[-1],
                days=len(block),
                er=eff.at[start],
                sideways=eff.at[start] <= 0.25,
            )
        )
    pd.DataFrame(blocks).to_csv(base / "signal_spells.csv", index=False)
    account_churn(base, state, eff, names)


def account_churn(base, state, eff, names):
    """Measure actual completed round trips against the common signal calendar."""
    weak = state.gate.eq(0)
    stats, detail = [], []
    for n in names:
        p = base / (n + "_0")
        eq = read(p / "equity_curve.csv").equity.loc[state.index]
        pos = read(p / "positions.csv")
        held = pd.Series(state.index.isin(pos.index), index=state.index)
        buys = read(p / "trades.csv")
        buys = buys[buys.direction.eq("buy") & buys.shares.gt(0)]
        audit = read(p / "return_audit.csv")
        if not audit.index.equals(state.index[1:]):
            raise ValueError("missing daily costs")
        costs = ((audit.fees + audit.slip) * eq.shift().iloc[1:]).reindex(
            state.index, fill_value=0.0
        )
        episodes = spells(eq, held, costs)
        if (
            not episodes.entry.isin(buys.index).all()
            or abs(costs.sum() - episodes.cost.sum()) > 1e-5
        ):
            raise ValueError(("bad episode cost or no purchase", n))
        episodes["name"] = n
        episodes["weak"] = episodes.signal.map(weak)
        episodes["er"] = episodes.signal.map(eff)
        episodes["sideways"] = episodes.er.le(0.25)
        episodes["quick"] = episodes.complete & episodes.held.le(5)
        detail.append(episodes)
        for scope, mask in [
            ("weak", episodes.weak),
            ("weak_sideways", episodes.weak & episodes.sideways),
            ("sideways", episodes.sideways),
        ]:
            sample = episodes[mask]
            closed = sample[sample.complete]
            brief = closed[closed.quick]
            stats.append(
                dict(
                    name=n,
                    scope=scope,
                    entries=len(sample),
                    complete=len(closed),
                    quick=len(brief),
                    quick_losses=int(brief.pnl.lt(0).sum()),
                    rapid_returns=int(brief.reentry.sum()),
                    streak=longest_loss(closed),
                    losses=int(closed.pnl.lt(0).sum()),
                    closed_net_pct=(
                        100 * ((1 + closed.net_pct / 100).prod() - 1)
                        if len(closed)
                        else np.nan
                    ),
                    quick_net_pct=(
                        100 * ((1 + brief.net_pct / 100).prod() - 1)
                        if len(brief)
                        else np.nan
                    ),
                    quick_pnl=brief.pnl.sum(),
                    quick_cost=brief.cost.sum(),
                    gross_positive_net_loss=int(
                        ((brief.pnl < 0) & (brief.pnl + brief.cost > 0)).sum()
                    ),
                )
            )
    pd.concat(detail, ignore_index=True).to_csv(base / "round_trips.csv", index=False)
    pd.DataFrame(stats).to_csv(base / "churn.csv", index=False)
