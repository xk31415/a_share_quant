"""Frozen MA60 alternatives for jointrisk, offline only. Run one period per process."""

import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from a_share_quant.strategies.ai_chain import allocate, features
from scripts.ai_hybrid import (
    Hybrid,
    ResearchEngine,
    ai_main,
    compare_hype,
    multiplier,
    rates,
    split,
    weights,
)

CASES = ("jointrisk", "smoothrisk", "chainrisk", "asymrisk")


def scenarios(year):
    return (
        [(0, False), (0, True), (2, False), (4, False)]
        if year in ("2026", "2023")
        else [(0, False)]
    )


def smooth(slow_gap, fast_gap, slope, breadth, vol):
    """Linear score inside a volatility band, relative to the rolling half-book."""
    if not np.isfinite([slow_gap, fast_gap, slope, breadth, vol]).all() or not (
        0 <= breadth <= 1 and vol >= 0
    ):
        raise ValueError("invalid state")
    unit = max(0.01, vol * np.sqrt(20 / 252))
    score = (
        0.5
        + 0.5 * slow_gap / unit
        + 0.25 * fast_gap / unit
        + 0.125 * slope / (unit / 2)
        + 0.125 * (2 * breadth - 1)
    )
    return float(np.clip(score, 0, 1))


def strong_chains(close, f, groups, index_return):
    """Only members known and eligible on the signal day enter group statistics."""
    result = set()
    for chain, members in groups.items():
        syms = sorted(members.intersection(f.index))
        if len(syms) < 5:
            continue
        c = close[syms]
        if (
            f.loc[syms, "above"].mean() >= 0.6
            and (c.iloc[-1] / c.iloc[-21] - 1).median() > max(0, index_return)
            and (c.iloc[-1] / c.iloc[-6] - 1).median() > 0
        ):
            result.add(chain)
    return result


def filtered(sleeves, vol, strong):
    # Attribute each lot to its original sleeve before merging duplicate symbols.
    w = {}
    for book in sleeves:
        for s, value in allocate(book, 0.5, vol * (0.20 / 0.15)).items():
            if book[s][0] in strong:
                w[s] = w.get(s, 0.0) + value / 5
    return w


@dataclass
class Probe:
    """State of an index signal, never an assumed broker fill."""

    start: float = 0
    peak: float = 0
    age: int = 0
    confirmed: bool = False

    def step(self, price, ma10, ma20, lag5, breadth):
        if not self.age:
            if price <= max(ma10, ma20, lag5) or breadth < 0.5:
                return 0.0
            self.start = self.peak = price
        self.peak = max(self.peak, price)
        if price <= ma10 or price <= 0.97 * self.peak or breadth < 0.4:
            self.age = 0
            self.confirmed = False
            return 0.0
        self.age += 1
        if self.age >= 3 and price > max(self.start, ma20) and breadth >= 0.5:
            self.confirmed = True
        return 0.5 if self.confirmed else 0.2


class Trial(Hybrid):
    def daily(self, ts, i, allowed):
        # Called once by full. The shared cache contains only market information.
        super().daily(ts, i, allowed)
        _, gate, vol = self.schedule[ts]
        row = self.diag[i - self.offset]
        if row[0] != ts or not row[2]:
            raise ValueError(("missing breadth", ts))
        breadth = row[3]
        x = self.x.ai.iloc[i - 60 : i + 1].to_numpy()
        price = x[-1]
        ma20 = x[-20:].mean()
        fraction = smooth(
            price / x[-60:].mean() - 1,
            price / ma20 - 1,
            ma20 / x[-25:-5].mean() - 1,
            breadth,
            vol,
        )
        strong = set()
        if not gate:
            m = self.members
            active = m[(m.start_date <= ts) & (m.end_date >= ts)]
            groups = active.groupby("chain").symbol.agg(set).to_dict()
            f = features(
                self.close, self.amount, i, set(active.symbol).intersection(allowed)
            )
            strong = strong_chains(
                self.close.iloc[i - 20 : i + 1], f, groups, price / x[-21] - 1
            )
        self.schedule["ma60", ts] = (
            fraction,
            strong,
            price,
            x[-10:].mean(),
            ma20,
            x[-6],
            breadth,
        )

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name in ("full", "jointrisk"):
            return super()._build(ts, bars, allowed)
        if name not in CASES:
            raise ValueError(name)
        age = self.x.index.get_loc(ts) - self.offset - k
        if age < 0:
            return {}, []
        recent, daily = self.schedule["daily", ts]
        sleeves = recent[: age + 1]
        event, _ = daily[k]
        _, gate, vol = self.schedule[ts]
        fraction, strong, *inputs = self.schedule["ma60", ts]
        if name == "asymrisk" and (
            not hasattr(self, "probe") or gate or self._circuit_flat
        ):
            self.probe = Probe()
        use_event = gate == 1
        book = event if use_event else {s: v for b in sleeves for s, v in b.items()}
        if use_event or (gate and name != "smoothrisk"):
            w = weights("jointrisk", sleeves, event, gate, vol)
        elif name == "chainrisk":
            w = filtered(sleeves, vol, strong)
            book = {s: v for b in sleeves for s, v in b.items() if v[0] in strong}
        else:
            size = (
                fraction
                if name == "smoothrisk"
                else (0 if self._circuit_flat else self.probe.step(*inputs))
            )
            half = weights("jointrisk", sleeves, event, 0.5, vol)
            w = {s: v * size for s, v in half.items() if size > 0}
        if w and not self._circuit_flat:
            scale = min(self.cap, multiplier(self._last_dd))
            w = {s: v * scale for s, v in w.items()}
        return w, [
            self._blank(
                ts,
                "watch",
                "entry",
                symbol=s,
                theme=book[s][0],
                selected=True,
                triggered=True,
                rank=j,
                weight=v,
            )
            for j, (s, v) in enumerate(w.items(), 1)
        ]


def replay(root, year):
    labels = ("full",) + tuple(
        f"{n}_{k}" + ("_slip" if stress else "")
        for k, stress in scenarios(year)
        for n in CASES
    )
    with (
        patch.object(compare_hype, "ValidatedEngine", ResearchEngine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(year, root, trial=Trial, names=labels, double=None)
    for label in labels:
        if split(label)[0] not in ("jointrisk", "full"):
            continue
        for file in ("equity_curve.csv", "positions.csv", "signals.csv", "trades.csv"):
            suffix = Path(year) / label / file
            if (root / suffix).read_bytes() != (
                Path("results/ai_hybrid") / suffix
            ).read_bytes():
                raise ValueError(("control drift", suffix))
    print("controls matched", year, flush=True)


if __name__ == "__main__":
    replay(Path(sys.argv[1]), sys.argv[2])
