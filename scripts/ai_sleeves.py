"""AI rotation phase trials. One account per variant, pooled execution for sleeves."""

import sys
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from scripts.ai_restart import (
    Recovery,
    ai_main,
    compare_hype,
    engine,
    band_orders,
    multiplier,
)
from a_share_quant.strategies.ai_chain import features, select, allocate

CONTROL = ("full", "joint", "protect")
NEW = ("roll", "event", "risk", "rollrisk", "eventrisk")
CASES = CONTROL + NEW


def previous(root, y, k):
    mode = ["normal", "phase1/shift", "shift", "phase3/shift", "phase4/shift"][k]
    return root / mode / y


def long_cap(dd):
    return 0.25 if dd <= -0.20 else 0.5 if dd <= -0.15 else 1.0


def combine(books, gate, vol):
    result = {}
    for book in books:
        for s, w in allocate(book, gate, vol).items():
            result[s] = result.get(s, 0.0) + w / 5
    return result


class Rotation(Recovery):
    def observe_equity(self, as_of, equity):
        self.cap = 1.0
        if self.variant.split("_")[0].endswith("risk"):
            history = equity.loc[:as_of]
            self.cap = long_cap(history.iloc[-1] / history.tail(120).max() - 1)
            if self._cooldown_left:
                self.anchor = as_of
            if hasattr(self, "anchor"):
                equity = history.loc[self.anchor :]
                if len(equity) < 3:
                    self._last_dd = 0.0
        super().observe_equity(as_of, equity)

    def daily(self, ts, i, allowed):
        m = self.members
        active = m[(m.start_date <= ts) & (m.end_date >= ts)]
        groups = active.groupby("chain").symbol.agg(set).to_dict()
        pool = set(active.symbol).intersection(allowed)
        f = features(self.close, self.amount, i, pool)
        if f.empty:
            raise ValueError(("missing features", ts))
        new = select(groups, f, True)

        def valid(s, g):
            return s in pool and s in groups.get(g, set())

        # A book expires on day five. An eligibility loss cannot be reversed.
        carry = [
            {s: (g, v) for s, (g, v) in b.items() if valid(s, g)}
            for b in getattr(self, "recent", [])[:4]
        ]
        self.recent = [new] + carry

        if not hasattr(self, "events"):
            self.events = {}
        daily = {}
        for k in range(min(i - self.offset + 1, 5)):
            prior = self.events.get(k, {})
            refresh = (
                not prior
                or len(set(new) - set(prior)) >= 3
                or any(
                    not valid(s, g) or s not in f.index or not f.trend.at[s]
                    for s, (g, v) in prior.items()
                )
            )
            self.events[k] = new if refresh else prior
            daily[k] = (self.events[k], refresh)
        self.schedule[("daily", ts)] = (self.recent, daily)

    def _build(self, ts, bars, allowed):
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        if self.variant in CONTROL:
            result = super()._build(ts, bars, allowed)
            if self.variant == "full":
                self.daily(ts, i, allowed)
            return result
        name, k = self.variant.split("_")
        age = i - self.offset - int(k)
        if age < 0:
            return {}, []
        recent, daily = self.schedule[("daily", ts)]
        _, gate, vol = self.schedule[ts]
        if gate == 1:
            vol *= 0.20 / 0.30
        if name.startswith("roll"):
            sleeves = recent[: age + 1]
            book = {s: v for b in sleeves for s, v in b.items()}
            w = combine(sleeves, gate, vol)
            changed = True
        else:
            if name.startswith("event"):
                book, changed = daily[int(k)]
            else:
                book = recent[age % 5]
                changed = age % 5 == 0
            w = allocate(book, gate, vol)
        if w and not self._circuit_flat:
            factor = min(self.cap, multiplier(self._last_dd))
            w = {s: v * factor for s, v in w.items()}
        return w, [
            self._blank(
                ts,
                "watch",
                "entry" if changed else "carry",
                symbol=s,
                theme=book[s][0],
                selected=True,
                triggered=True,
                rank=j,
                weight=v,
            )
            for j, (s, v) in enumerate(w.items(), 1)
        ]


class RotationEngine(compare_hype.ValidatedEngine):
    def run(self):
        if self.strategy.variant.startswith("roll"):
            self.portfolio_rules = replace(self.portfolio_rules, max_positions=45)
        if self.strategy.variant != "full":
            with patch.object(engine, "generate_orders", band_orders):
                return super().run()
        return super().run()


def replay(root, y):
    count = 5 if y in ("2026", "2023") else 1
    names = CONTROL + tuple(f"{n}_{k}" for k in range(count) for n in NEW)
    with patch.object(compare_hype, "ValidatedEngine", RotationEngine):
        ai_main.run(y, root, trial=Rotation, names=names, double=None)
    for n in CONTROL:
        for file in ("equity_curve.csv", "positions.csv", "signals.csv", "trades.csv"):
            if (root / y / n / file).read_bytes() != (
                Path("results/ai_restart/normal") / y / n / file
            ).read_bytes():
                raise ValueError((y, n, file))
    print("matched", y, flush=True)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        replay(Path(sys.argv[1]), y)
