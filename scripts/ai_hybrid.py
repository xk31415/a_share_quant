"""Compare mixed, regime-selected and regime-budgeted AI sleeves offline."""

import sys
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from scripts.ai_sleeves import (
    Rotation,
    ai_main,
    compare_hype,
    engine,
    band_orders,
    multiplier,
    combine,
    allocate,
)

CONTROL = ("full", "rollrisk", "eventrisk")
NEW = ("mixrisk", "switchrisk", "budgetrisk", "jointrisk")
CASES = CONTROL + NEW


def split(label):
    stem = label.removesuffix("_slip")
    if stem == "full":
        return stem, 0
    name, k = stem.split("_")
    return name, int(k)


def weights(name, sleeves, event, gate, vol):
    if name not in NEW or gate not in (0, 0.5, 1):
        raise ValueError("invalid case")
    if gate == 0:
        return {}
    budget = 0.30 if gate == 1 else 0.20
    if name in ("budgetrisk", "jointrisk"):
        budget = 0.35 if gate == 1 else 0.15
    adjusted = vol * (0.20 / budget)
    if name in ("switchrisk", "jointrisk") and gate == 1:
        return allocate(event, gate, adjusted)
    core = combine(sleeves, gate, adjusted)
    if name != "mixrisk":
        return core
    satellite = allocate(event, gate, adjusted)
    return {
        s: 0.7 * core.get(s, 0) + 0.3 * satellite.get(s, 0)
        for s in sorted(core.keys() | satellite.keys())
    }


class Hybrid(Rotation):
    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name in CONTROL:
            label = self.variant
            self.variant = label.removesuffix("_slip")
            try:
                return super()._build(ts, bars, allowed)
            finally:
                self.variant = label
        age = self.x.index.get_loc(ts) - self.offset - k
        if age < 0:
            return {}, []
        recent, daily = self.schedule[("daily", ts)]
        _, gate, vol = self.schedule[ts]
        sleeves = recent[: age + 1]
        event, _ = daily[k]
        book = {s: v for b in sleeves for s, v in b.items()}
        if name == "mixrisk" or (name in ("switchrisk", "jointrisk") and gate == 1):
            book.update(event)
        w = weights(name, sleeves, event, gate, vol)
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


class ResearchEngine(compare_hype.ValidatedEngine):
    def run(self):
        name, _ = split(self.strategy.variant)
        if name == "full":
            return super().run()
        limit = 54 if name == "mixrisk" else 9 if name == "eventrisk" else 45
        self.portfolio_rules = replace(self.portfolio_rules, max_positions=limit)
        with patch.object(engine, "generate_orders", band_orders):
            return super().run()


def rates(name, p):
    return (
        replace(p, slippage_rate=2 * p.slippage_rate) if name.endswith("_slip") else p
    )


def replay(root, y):
    names = ("full", "rollrisk_0", "eventrisk_0") + tuple(n + "_0" for n in NEW)
    if y in ("2026", "2023"):
        names += tuple(f"{n}_{k}" for k in range(1, 5) for n in NEW)
        names += tuple(f"{n}_0_slip" for n in ("rollrisk", "eventrisk", *NEW))
    with (
        patch.object(compare_hype, "ValidatedEngine", ResearchEngine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(y, root, trial=Hybrid, names=names, double=None)
    for label in names:
        if split(label)[0] not in CONTROL:
            continue
        old = Path("results/ai_sleeves")
        if label.endswith("_slip"):
            old = old / "slip"
        for file in ("equity_curve.csv", "positions.csv", "signals.csv", "trades.csv"):
            if (root / y / label / file).read_bytes() != (
                old / y / label.removesuffix("_slip") / file
            ).read_bytes():
                raise ValueError((y, label, file))
    print("matched", y, flush=True)


if __name__ == "__main__":
    for year in sys.argv[2:]:
        replay(Path(sys.argv[1]), year)
