"""Simulation only. One feed for the core index, rolling book and reference signal."""

import numpy as np
import pandas as pd

from .ai_chain import GROUPS, state
from .ai_live import fetch, rebalance_days
from .jointrisk import decide_book


def core_levels(history, close, amount, panels, builder, excluded):
    last = None
    level = 1.0
    levels = []
    missing = 0
    for d in history[-61:]:
        groups = panels[d]
        if set(groups) != set(GROUPS) or not all(groups.values()):
            raise ValueError(f"incomplete core themes {d}")
        pool = set.union(*groups.values()) & (
            set(builder.get_universe(d)) - set(excluded)
        )
        i = history.get_loc(d)
        tape = amount.iloc[i - 19 : i + 1].reindex(columns=sorted(pool))
        px = close.loc[d]
        valid = tape.gt(0).all() & px.reindex(tape.columns).gt(0)
        liquidity = tape.loc[:, valid].mean()
        if len(liquidity) < 200 or not np.isfinite(liquidity).all():
            raise ValueError(f"incomplete core pool {d}")
        names = liquidity.sort_values(ascending=False, kind="stable").index[:50]
        if last is not None:
            marks = px.reindex(last.index)
            missing += int(marks.isna().sum())
            returns = marks.fillna(last) / last - 1
            if not np.isfinite(returns).all() or returns.le(-1).any():
                raise ValueError(f"bad core marks {d}")
            level *= 1 + float(returns.mean())
        levels.append(level)
        last = px.loc[names]
    c = close.loc[history[-20:], names]
    if not np.isfinite(c.values).all() or not c.gt(0).all().all():
        raise ValueError("invalid core breadth history")
    if missing:
        print(f"[warn] core index frozen member marks: {missing}", flush=True)
    return np.array(levels), float((c.iloc[-1] > c.mean()).mean()), list(names), missing


def decide_dual(days, bars, builder, excluded, source=fetch):
    rebalance_days(days)
    start = days.get_loc(pd.Timestamp("2025-12-31"))
    if start < 60 or len(days) < 80:
        raise ValueError("insufficient dualguardrisk history")
    x, panels = source(days[-61:], days[min(start, len(days) - 61) :])
    if not x.index.equals(days[-61:]) or x.shape[1] != 3 or x.columns[0] != "ai":
        raise ValueError("invalid index alignment")
    history = days[min(start - 60, len(days) - 80) :]
    b = bars[bars.trade_date.isin(history)]
    close, amount = [
        b.pivot(index="trade_date", columns="symbol", values=k).reindex(history)
        for k in ("adj_close", "amount")
    ]
    z, top, names, missing = core_levels(
        history, close, amount, panels, builder, excluded
    )
    window = days[start - 60 :]
    common = (window, close.loc[window], amount.loc[window], panels, builder, excluded)
    shadow, ref = decide_book(*common, x, False)
    core = x.assign(ai=z)
    w, info = decide_book(*common, core, True)
    breadth = info["breadth"]
    gate = state(core.values.T, breadth)
    ma = z[-20:].mean()
    slow = z[-60:].mean()
    prev = z[-25:-5].mean()
    unit = max(0.01, info["vol"] * np.sqrt(20 / 252))
    score = (
        0.5
        + 0.5 * (z[-1] / slow - 1) / unit
        + 0.25 * (z[-1] / ma - 1) / unit
        + 0.125 * (ma / prev - 1) / (unit / 2)
        + 0.125 * (2 * breadth - 1)
    )
    size = 1.0 if gate == 1 else float(np.clip(score, 0, 1))
    confirm = 0.5 * (int(top >= 0.5) + int(breadth >= 0.5))
    protect = bool(
        gate == 1
        or (
            z[-1] > ma
            and (
                gate == 0.5
                or (
                    ma > prev and z[-1] - z[-21] > 0.25 * np.abs(np.diff(z[-21:])).sum()
                )
            )
        )
    )
    weights = {
        s: v * size * confirm for s, v in w.items() if protect and size * confirm > 0
    }
    if not weights:
        info.update(mode="flat", budget=0, chains={})
    info.update(
        gate=gate,
        top=top,
        confirm=confirm,
        protect=protect,
        size=size,
        core_members=names,
        missing_marks=missing,
        core_ma60_gap=float(z[-1] / slow - 1),
        shadow=dict(
            strategy="jointrisk",
            gate=ref["gate"],
            weights=shadow,
            position=sum(shadow.values()),
            pre_account_risk=True,
        ),
    )
    return weights, info
