"""Offline, point-in-time trend, technology basket and weak-market trial budgets."""

import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from a_share_quant.strategies.ai_chain import state
from a_share_quant.universe import UniverseBuilder
from scripts.ai_hybrid import ai_main, compare_hype, multiplier, rates, split, weights
from scripts.ai_ma60_joint import Trial
from scripts.ai_sleeves import Rotation
from scripts.rebound_joint import ReplayEngine, fraction
from scripts.tech_basket import Basket

CONTROL = ("jointrisk", "smoothrisk")
BASKETS = ("equal", "amount", "core")
PROXY = dict(equalrisk="equal", amountrisk="amount", corerisk="core", allrisk="equal")
FILTER = ("trendrisk", "pairrisk", "allrisk")
BUDGET = ("trialrisk", "pairrisk", "allrisk")
CASES = CONTROL + (
    "trendrisk",
    "trialrisk",
    "equalrisk",
    "amountrisk",
    "corerisk",
    "pairrisk",
    "allrisk",
)


def scenarios(y):
    yield 0, False
    if y in ("2026", "2023"):
        yield 0, True
        yield 4, False


@dataclass
class Budget:
    """One downward ratchet per weak spell, including carried holdings and costs."""

    anchor: float = 0.0
    size: float = 1.0

    def step(self, gate, equity):
        if gate not in (0, 0.5, 1) or not np.isfinite(equity) or equity <= 0:
            raise ValueError("invalid account observation")
        if gate:
            self.anchor, self.size = 0.0, 1.0
        else:
            if not self.anchor:
                self.anchor = equity
            loss = 1 - equity / self.anchor
            self.size = min(
                self.size,
                0.0 if loss >= 0.01 - 1e-9 else 0.5 if loss >= 0.005 - 1e-9 else 1.0,
            )
        return self.size


@dataclass
class Filter:
    active: bool = False

    def step(self, mode, breakout, above_fast, breadth):
        if mode not in ("up", "down", "range") or not 0 <= breadth <= 1:
            raise ValueError("invalid trend inputs")
        if mode == "range":
            self.active = bool(
                above_fast
                and ((self.active and breadth >= 0.4) or (breakout and breadth >= 0.5))
            )
        else:
            self.active = mode == "up"
        return self.active


def regime(x):
    if len(x) < 22 or not np.isfinite(x).all() or min(x) <= 0:
        raise ValueError("invalid regime price")
    delta = x[-1] - x[-21]
    distance = np.abs(np.diff(x[-21:])).sum()
    er = float(abs(delta) / distance) if distance else 0.0
    mode = "range" if er <= 0.25 else "up" if delta > 0 else "down"
    # Today's price cannot enter yesterday's high or compression window.
    returns = x[-21:-1] / x[-22:-2] - 1
    squeeze = returns[-5:].std(ddof=1) <= returns.std(ddof=1)
    return (
        mode,
        er,
        bool(squeeze and x[-1] > x[-6:-1].max()),
        bool(x[-1] > x[-10:].mean()),
    )


def liquidity(close, amount, i, syms):
    if i < 19:
        raise ValueError("volume warmup")
    a = amount.iloc[i - 19 : i + 1].reindex(columns=sorted(syms))
    quote = close.iloc[i].reindex(a.columns)
    mask = (a > 0).all() & quote.gt(0)
    val = a.loc[:, mask].mean()
    if val.empty or not np.isfinite(val).all():
        raise ValueError("empty or invalid index pool")
    return val


def calendar(y, days):
    # Only provide missing earlier trading dates for the 60-day listing-age test.
    folder = {
        "2016": "processed_2015_2019",
        "2020": "processed_2015_2019",
        "2023": "processed",
        "2026": "processed_2025_2026",
    }[y]
    d = pd.DatetimeIndex(
        pd.read_csv(
            Path("data") / folder / "calendar.csv", parse_dates=["trade_date"]
        ).trade_date
    )
    if not d.is_unique or not d.is_monotonic_increasing or days[0] not in d:
        raise ValueError("calendar extension")
    return d[d < days[0]][-60:].append(days)


class Engine(ReplayEngine):
    def _prepare_data(self, start, end):
        bars, warnings = super()._prepare_data(start, end)
        if self.strategy.variant == "full":
            self.strategy.warm = UniverseBuilder(
                self.provider, self.universe_builder.rules
            )
        return bars, warnings


class RegimeTrial(Trial):
    def observe_equity(self, as_of, equity):
        super().observe_equity(as_of, equity)
        self.mark = float(equity.at[as_of])

    def index_close(self, ts, i, allowed):
        if i < 59:
            prior = self.extended[self.extended <= ts]
            if len(prior) < 60 or prior[-1] != ts:
                raise ValueError("insufficient trading dates")
            allowed = self._allowed_universe(
                self.warm.get_universe(ts, prev_trading_days=prior)
            )
        m = self.members
        pool = set(m.symbol[(m.start_date <= ts) & (ts <= m.end_date)]).intersection(
            allowed
        )
        values = liquidity(self.close, self.amount, i, pool)
        levels = self.basket.step(self.close.iloc[i], values)
        self.levels.append(dict(date=ts, **levels))

    def daily(self, ts, i, allowed):
        Rotation.daily(self, ts, i, allowed)
        _, gate, vol = self.schedule[ts]
        row = self.diag[i - self.offset]
        if row[0] != ts or not row[2] or self.levels[-1]["date"] != ts:
            raise ValueError("misaligned signal date")
        b = row[3]
        x = self.x.ai.iloc[i - 60 : i + 1].to_numpy()
        size = fraction(x, b, vol)
        self.schedule["ma60", ts] = (size, set())
        inputs = {"ai": (gate, size, vol, *regime(x))}
        aux = self.x[["growth", "star"]].iloc[i - 60 : i + 1].dropna(axis=1).values.T
        for key in BASKETS:
            z = np.array([d[key] for d in self.levels[-61:]])
            if len(z) != 61:
                raise ValueError("basket warmup")
            g = state(np.vstack([z, aux]), b)
            v = (z[-20:] / z[-21:-1] - 1).std(ddof=1) * np.sqrt(252)
            inputs[key] = (g, fraction(z, b, v), v, *regime(z))
        self.schedule["inputs", ts] = (b, inputs)
        for key, values in inputs.items():
            self.market.append((ts, key, *values))

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        i = self.x.index.get_loc(ts)
        if name == "full" and i >= self.offset - 60:
            self.index_close(ts, i, allowed)
        if name in ("full", *CONTROL):
            return super()._build(ts, bars, allowed)
        if name not in CASES:
            raise ValueError(name)
        age = i - self.offset - k
        if age < 0:
            return {}, []
        if age == 0:
            self.episode = Budget()
            self.filter = Filter()
        recent, daily = self.schedule["daily", ts]
        sleeves = recent[: age + 1]
        event, _ = daily[k]
        breadth, inputs = self.schedule["inputs", ts]
        proxy = PROXY.get(name, "ai")
        gate, size, vol, mode, er, breakout, above = inputs[proxy]
        scale = self.episode.step(gate, self.mark) if name in BUDGET else 1.0
        if name in FILTER:
            # Track the pre-budget rule even while the account is locked flat.
            if gate or self._circuit_flat or not size or not any(sleeves):
                self.filter.active = False
            elif not self.filter.step(mode, breakout, above, breadth):
                size = 0.0
        strong = gate == 1
        book = event if strong else {s: v for u in sleeves for s, v in u.items()}
        w = weights("jointrisk", sleeves, event, 1.0 if strong else 0.5, vol)
        if not strong:
            w = {s: v * size for s, v in w.items() if size > 0}
        if w and not self._circuit_flat:
            factor = min(self.cap, multiplier(self._last_dd))
            w = {s: v * factor for s, v in w.items()}
        before = sum(w.values()) if not self._circuit_flat else 0.0
        if name in BUDGET:
            self.budgets.append(
                (
                    ts,
                    self.variant,
                    gate,
                    self.mark,
                    self.episode.anchor,
                    scale,
                    before,
                    before * scale,
                )
            )
            if scale != 1:
                w = {s: v * scale for s, v in w.items() if scale > 0}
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


def replay(root, y):
    out = root / y
    if out.exists():
        raise FileExistsError(out)
    _, days, offset = ai_main.period(y)
    if offset < 79:
        raise ValueError("insufficient index warmup")
    extended = calendar(y, days)
    levels, market, budgets = [], [], []

    def factory(**kw):
        t = RegimeTrial(**kw)
        t.extended, t.levels, t.basket, t.market, t.budgets = (
            extended,
            levels,
            Basket(),
            market,
            budgets,
        )
        return t

    labels = ["full"] + [
        f"{n}_{k}" + ("_slip" if stress else "")
        for k, stress in scenarios(y)
        for n in CASES
    ]
    with (
        patch.object(compare_hype, "ValidatedEngine", Engine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(y, root, trial=factory, names=labels, double=None)
    frame = pd.DataFrame(levels)
    if not pd.DatetimeIndex(frame.date).equals(days[offset - 60 :]):
        raise ValueError("index calendar")
    frame.to_csv(out / "baskets.csv", index=False)
    if frame.missing.sum():
        print("WARNING: frozen prior member marks", y, frame.missing.sum(), flush=True)
    pd.DataFrame(
        market, columns="date proxy gate size vol mode er breakout above".split()
    ).to_csv(out / "regimes.csv", index=False)
    pd.DataFrame(
        budgets, columns="date label gate equity anchor scale before after".split()
    ).to_csv(out / "budgets.csv", index=False)
    for n in labels:
        if split(n)[0] not in ("full", *CONTROL):
            continue
        for file in ("equity_curve.csv", "positions.csv", "trades.csv", "signals.csv"):
            if (out / n / file).read_bytes() != (
                Path("results/ai_ma60_joint") / y / n / file
            ).read_bytes():
                raise ValueError(("control drift", y, n, file))
    print("verified", y, flush=True)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        replay(Path(sys.argv[1]), y)
