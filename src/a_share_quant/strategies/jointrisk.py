"""Simulated adaptive AI portfolio. Rebuild selection independently of account risk."""

import numpy as np
import pandas as pd
from ..universe.builder import UniverseBuilder
from .ai_chain import allocate, features, select, state, GROUPS
from .ai_live import fetch, rebalance_days


class DailyStatus:
    """Random-access as-of status. Only forward-fill row numbers, never backfill."""

    def __init__(self, provider, days):
        self.provider = provider
        self.days = days
        self.rows = provider.get_status(days[0], days[-1]).reset_index(drop=True)
        if self.rows.empty:
            raise ValueError("missing status")
        indices = (
            self.rows[["trade_date", "symbol"]]
            .assign(row=self.rows.index)
            .pivot(index="trade_date", columns="symbol", values="row")
        )
        self.known = indices.reindex(days).ffill()

    def get_calendar(self):
        return self.provider.get_calendar()

    def get_instruments(self):
        return self.provider.get_instruments()

    def get_status(self, start, end):
        if start != self.days[0] or end not in self.days:
            raise ValueError("invalid status range")
        return self.rows.iloc[self.known.loc[end].dropna().astype(int).values]


def replay_builder(provider, rules, days):
    return UniverseBuilder(DailyStatus(provider, days), rules)


def targets(sleeves, event, gate, vol):
    if gate == 1:
        return allocate(event, gate, vol * (0.20 / 0.35))
    if gate == 0:
        return {}
    if gate != 0.5:
        raise ValueError("unknown market state")
    result = {}
    for book in sleeves:
        for s, w in allocate(book, gate, vol * (0.20 / 0.15)).items():
            result[s] = result.get(s, 0.0) + w / 5
    return result


def decide_joint(days, bars, builder, excluded, source=fetch):
    rebalance_days(days)  # calendar validation shared with ai_full
    start = days.get_loc(pd.Timestamp("2025-12-31"))
    if start < 60:
        raise ValueError("insufficient AI history")
    window = days[start:]
    x, panels = source(days[-61:], window)
    if not x.index.equals(days[-61:]) or x.shape[1] != 3:
        raise ValueError("AI indices incomplete")
    history = days[start - 60 :]
    b = bars[bars.trade_date.isin(history)]
    close, amount = [
        b.pivot(index="trade_date", columns="symbol", values=k).reindex(history)
        for k in ["adj_close", "amount"]
    ]
    return decide_book(history, close, amount, panels, builder, excluded, x, False)


def decide_book(history, close, amount, panels, builder, excluded, x, rolling_below):
    # Work backwards until older selections provably cannot affect today's targets.
    # A retained event book always consists of yesterday's eligible trend stocks.
    # Three new picks outside that set force a refresh regardless of its contents.
    records = []
    for i in range(len(history) - 1, 59, -1):
        d = history[i]
        groups = panels[d]
        if set(groups) != set(GROUPS) or not all(groups.values()):
            raise ValueError(f"AI groups incomplete {d}")
        pool = set.union(*groups.values()) & (
            set(builder.get_universe(d)) - set(excluded)
        )
        f = features(close, amount, i, pool)
        if len(f) < 200:
            raise ValueError(f"AI features incomplete {d}")
        if not records:
            breadth = float(f.above.mean())
            gate = state(x.values.T, breadth)
            if rolling_below and gate == 0:
                gate = 0.5
        trending = set(f.index[f.trend])
        if gate == 1 and records and len(records[-1][1].keys() - trending) >= 3:
            break
        new = select(groups, f, True)
        records.append((d, new, pool, trending))
        if gate == 0 or (gate == 0.5 and len(records) == 5):
            break
    recent = []
    event = {}
    for d, new, pool, trending in reversed(records):
        groups = panels[d]
        recent = [new] + [
            {s: (g, v) for s, (g, v) in book.items() if s in pool and s in groups[g]}
            for book in recent[:4]
        ]
        if (
            not event
            or len(new.keys() - event.keys()) >= 3
            or any(
                s not in groups[g] or s not in trending for s, (g, _) in event.items()
            )
        ):
            event = new
            changed = d
    vol = float(x.ai.tail(21).pct_change().std() * np.sqrt(252))
    w = targets(recent, event, gate, vol)
    book = event if gate == 1 else {s: v for b in recent for s, v in b.items()}
    return w, dict(
        rebalance=str((changed if gate == 1 else history[-1]).date()),
        gate=gate,
        mode={0: "flat", 0.5: "rolling", 1: "event"}[gate],
        breadth=breadth,
        vol=vol,
        budget={0: 0, 0.5: 0.15, 1: 0.35}[gate],
        chains={s: book[s][0] for s in w},
    )


def risk_window(eq):
    """Replay completed sessions. Reset only the short peak on the final flat day."""
    if (
        eq.empty
        or not eq.index.is_monotonic_increasing
        or not eq.index.is_unique
        or not np.isfinite(eq).all()
        or (eq <= 0).any()
    ):
        raise ValueError("invalid account history")
    start = left = 0
    for i, value in enumerate(eq.iloc[:-1]):
        if left:
            left -= 1
            if left == 0:
                start = i
        elif (
            i - start >= 2
            and value / eq.iloc[max(start, i - 29) : i + 1].max() - 1 <= -0.08 + 1e-9
        ):
            left = 4
    return eq.iloc[start:], left


def scale(short_dd, long_dd):
    dd = 0 if short_dd is None else short_dd
    short = 0.5 if dd <= -0.06 + 1e-9 else 0.75 if dd <= -0.04 + 1e-9 else 1.0
    return min(short, 0.25 if long_dd <= -0.20 else 0.5 if long_dd <= -0.15 else 1.0)


def filter_orders(orders, holdings, capital):
    return [
        o
        for o in orders
        if not (
            holdings.get(o["symbol"], 0) > 0
            and 0 < o["amount"] < 0.01 * capital
            and not (o["side"] == "sell" and o["shares"] >= holdings[o["symbol"]])
        )
    ]
