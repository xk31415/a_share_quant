"""Offline core index construction and a full trend / normalization / sizing experiment."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from a_share_quant.strategies.ai_chain import state
from scripts.ai_hybrid import ai_main, compare_hype, multiplier, rates, split, weights
from scripts.ai_sleeves import Rotation
from scripts.core_basket import Selection, exposures
from scripts.rebound_joint import fraction
from scripts.tech_regime import Engine, RegimeTrial, calendar, liquidity

# Ordered sources for direction (gate & price gaps), normalization and risk sizing.
SOURCES = {
    "smoothrisk": ("ai", "ai", "ai"),
    "corerisk": ("core", "core", "core"),
    "bufferrisk": ("buffer",) * 3,
    "balancedrisk": ("balanced",) * 3,
    "directionrisk": ("core", "ai", "ai"),
    "volrisk": ("ai", "core", "core"),
    "sizerisk": ("ai", "ai", "core"),
    "scorerisk": ("core", "core", "ai"),
    "normrisk": ("ai", "core", "ai"),
    "dirsizerisk": ("core", "ai", "core"),
}
CONTROL = ("jointrisk", "smoothrisk", "corerisk")
CASES = ("jointrisk", *SOURCES)
BASKETS = ("core", "buffer", "balanced")


def inputs(name, price, gates, volatility, breadth):
    direction, normalization, sizing = SOURCES[name]
    return (
        gates[direction],
        fraction(price[direction], breadth, volatility[normalization]),
        volatility[sizing],
    )


def restarts(y, dates):
    cuts = {"2023": ["2024", "2025"], "2026": ["2026-07"]}.get(y, [])
    result = {}
    for cut in cuts:
        k = (
            int(
                dates.searchsorted(
                    pd.Timestamp(cut + ("-01-01" if len(cut) == 4 else "-01"))
                )
            )
            - 1
        )
        if not 0 <= k < len(dates) - 1 or not str(dates[k + 1].date()).startswith(cut):
            raise ValueError("restart outside sample")
        result[k] = cut
    return result


def scenarios(y, days):
    yield 0, False
    if y in ("2026", "2023"):
        yield 0, True
        yield 4, False
    for shift in restarts(y, days):
        if shift <= 4:
            raise ValueError("restart too close to base date")
        yield shift, False


def label(n, k, stress):
    return f"{n}_{k}" + ("_slip" if stress else "")


class Index:
    """T-1 close component list sets weights. Missing exit prices are frozen."""

    def __init__(self):
        self.level = 1.0
        self.prior = pd.Series(dtype=float)

    def update(self, quotes, members):
        current = quotes.reindex(members)
        if (
            not members
            or not current.index.is_unique
            or not current.gt(0).all()
            or not np.isfinite(current).all()
        ):
            raise ValueError("missing/duplicate initial marks")
        missing = 0
        if len(self.prior):
            marks = quotes.reindex(self.prior.index)
            missing = int(marks.isna().sum())
            changes = marks.fillna(self.prior).to_numpy() / self.prior.to_numpy() - 1
            if not np.isfinite(changes).all() or (changes <= -1).any():
                raise ValueError("corrupt basket return")
            self.level *= 1 + float(changes.mean())
        self.prior = current
        return self.level, missing


class CoreTrial(RegimeTrial):
    def index_close(self, ts, i, allowed):
        if i < 59:
            prior = self.extended[self.extended <= ts]
            if len(prior) < 60 or prior[-1] != ts:
                raise ValueError("insufficient trading dates")
            allowed = self._allowed_universe(
                self.warm.get_universe(ts, prev_trading_days=prior)
            )
        m = self.members
        active = m[(m.start_date <= ts) & (ts <= m.end_date)]
        groups = active.groupby("chain").symbol.agg(set).to_dict()
        pool = set(active.symbol).intersection(allowed)
        values = liquidity(self.close, self.amount, i, pool)
        baskets = self.selection.step(values, groups)
        row = {"date": ts}
        for key in BASKETS:
            members = baskets[key]
            index = self.baskets[key]
            old = index.prior.index
            if len(members) != min(len(values), 50):
                raise ValueError("incomplete membership")
            exposure = exposures(members, groups)
            turnover = 1 - len(set(old).intersection(members)) / max(
                len(old), len(members)
            )
            level, missing = index.update(self.close.iloc[i], members)
            row[key] = level
            self.detail.append(
                dict(
                    date=ts,
                    proxy=key,
                    level=level,
                    missing=missing,
                    n=len(members),
                    pool=len(values),
                    replacement=turnover if len(old) else np.nan,
                    largest=max(exposure.values()),
                    hhi=sum(v * v for v in exposure.values()),
                    common=len(set(members).intersection(baskets["core"])),
                    members=" ".join(members),
                    **exposure,
                )
            )
        self.levels.append(row)

    def daily(self, ts, i, allowed):
        Rotation.daily(self, ts, i, allowed)
        # Cold starts retain price history but have no outstanding batches or event book.
        age = i - self.offset
        if not hasattr(self, "cold"):
            self.cold = {}
        if age in self.cuts:
            self.cold[age] = SimpleNamespace(
                offset=i,
                members=self.members,
                close=self.close,
                amount=self.amount,
                schedule={},
            )
        for shift, account in self.cold.items():
            Rotation.daily(account, ts, i, allowed)
            books, events = account.schedule.pop(("daily", ts))
            recent, daily = self.schedule["daily", ts]
            if books != recent[: age - shift + 1]:
                raise ValueError("stale cold-start book")
            daily[shift] = events[0]
        _, gate, vol = self.schedule[ts]
        row = self.diag[age]
        if row[0] != ts or not row[2] or self.levels[-1]["date"] != ts:
            raise ValueError("misaligned signal date")
        breadth = row[3]
        prices = {"ai": self.x.ai.iloc[i - 60 : i + 1].to_numpy()}
        gates = {"ai": gate}
        vols = {"ai": vol}
        aux = self.x[["growth", "star"]].iloc[i - 60 : i + 1].dropna(axis=1).values.T
        for key in BASKETS:
            z = np.array([d[key] for d in self.levels[-61:]])
            if len(z) != 61:
                raise ValueError("insufficient warmup")
            prices[key] = z
            gates[key] = state(np.vstack([z, aux]), breadth)
            vols[key] = (z[-20:] / z[-21:-1] - 1).std(ddof=1) * np.sqrt(252)
        for name in SOURCES:
            market = inputs(name, prices, gates, vols, breadth)
            self.schedule[name, ts] = market
            self.market.append((ts, name, *market))

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name in ("full", "jointrisk"):
            return super()._build(ts, bars, allowed)
        age = self.x.index.get_loc(ts) - self.offset - k
        if age < 0:
            return {}, []
        recent, daily = self.schedule["daily", ts]
        sleeves = recent[: age + 1]
        event, _ = daily[k]
        gate, size, vol = self.schedule[name, ts]
        strong = gate == 1
        book = event if strong else {s: v for u in sleeves for s, v in u.items()}
        w = weights("jointrisk", sleeves, event, 1.0 if strong else 0.5, vol)
        if not strong:
            w = {s: v * size for s, v in w.items() if size > 0}
        if w and not self._circuit_flat:
            factor = min(self.cap, multiplier(self._last_dd))
            w = {s: v * factor for s, v in w.items()}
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


def verify(base, y, labels):
    old = Path("results/tech_regime") / y
    for file in ("state.csv", "indices.csv"):
        if (base / file).read_bytes() != (old / file).read_bytes():
            raise ValueError(("shared inputs changed", file))

    def prices(p):
        return pd.read_csv(p / "baskets.csv", index_col="date").core

    if not prices(base).equals(prices(old)):
        raise ValueError("core reconstruction mismatch")
    for key in labels:
        name, k = split(key)
        if k > 4 or name not in ("full", *CONTROL):
            continue
        for file in ("equity_curve.csv", "positions.csv", "trades.csv", "signals.csv"):
            if (base / key / file).read_bytes() != (old / key / file).read_bytes():
                raise ValueError(("control drift", y, key, file))


def replay(root, y):
    base = root / y
    if base.exists():
        raise FileExistsError(base)
    _, days, offset = ai_main.period(y)
    if offset < 79:
        raise ValueError("insufficient index warmup")
    cut = restarts(y, days[offset:])
    extended = calendar(y, days)
    levels, market, detail = [], [], []

    def factory(**kw):
        t = CoreTrial(**kw)
        t.extended, t.cuts = extended, cut
        t.levels, t.market, t.detail = levels, market, detail
        t.selection = Selection()
        t.baskets = {k: Index() for k in BASKETS}
        return t

    labels = ["full"] + [
        label(n, k, stress) for k, stress in scenarios(y, days[offset:]) for n in CASES
    ]
    with (
        patch.object(compare_hype, "ValidatedEngine", Engine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(y, root, trial=factory, names=labels, double=None)
    frame = pd.DataFrame(levels)
    if not pd.DatetimeIndex(frame.date).equals(days[offset - 60 :]):
        raise ValueError("index calendar")
    frame.to_csv(base / "baskets.csv", index=False)
    diag = pd.DataFrame(detail)
    if diag.missing.sum():
        print(
            "WARNING: frozen prior member marks",
            diag.groupby("proxy").missing.sum().to_dict(),
            flush=True,
        )
    diag.to_csv(base / "composition.csv", index=False)
    pd.DataFrame(market, columns="date name gate size vol".split()).to_csv(
        base / "inputs.csv", index=False
    )
    verify(base, y, labels)
    print("verified", y, len(labels), flush=True)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        replay(Path(sys.argv[1]), y)
