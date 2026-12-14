"""Frozen band controls, proactive reduction and post-breaker ramp."""

import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.ai_budget import (
    Trial,
    ai_main,
    band_orders,
    compare_hype,
    engine,
    multiplier,
)

CASES = ("full", "band", "joint", "protect", "restart", "both")
BANDS = set(CASES) - {"full"}


def ramp(n):
    return (0.5, 0.5, 0.75, 0.75, 1.0)[min(n, 4)]


class Recovery(Trial):
    def _build(self, ts, bars, allowed):
        label = self.variant
        name = label.removesuffix("_slip")
        self.variant = name if name in ("joint", "full") else "band"
        try:
            weights, rows = super()._build(ts, bars, allowed)
        finally:
            self.variant = label
        if name not in ("protect", "restart", "both"):
            return weights, rows
        if self._circuit_flat:
            self.step = 0
            return weights, rows
        if not weights:
            return weights, rows
        scale = multiplier(self._last_dd) if name in ("protect", "both") else 1.0
        if name in ("restart", "both"):
            step = getattr(self, "step", 4)
            scale = min(scale, ramp(step))
            self.step = min(step + 1, 4)
        for row in rows:
            row["weight"] *= scale
        return {s: w * scale for s, w in weights.items()}, rows


class FilterEngine(compare_hype.ValidatedEngine):
    def run(self):
        if self.strategy.variant.removesuffix("_slip") in BANDS:
            with patch.object(engine, "generate_orders", band_orders):
                return super().run()
        return super().run()


def rates(name, p):
    return (
        replace(p, slippage_rate=2 * p.slippage_rate) if name.endswith("_slip") else p
    )


def replay(root, year, delay=0):
    out = root / ("shift" if delay else "normal")
    names = CASES if delay else CASES + tuple(n + "_slip" for n in CASES)
    with (
        patch.object(compare_hype, "ValidatedEngine", FilterEngine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(year, out, trial=Recovery, names=names, double=None, delay=delay)
    if not delay:
        for name in CASES[:3]:
            for file in (
                "equity_curve.csv",
                "positions.csv",
                "trades.csv",
                "signals.csv",
            ):
                if (out / year / name / file).read_bytes() != (
                    Path("results/ai_budget") / year / name / file
                ).read_bytes():
                    raise ValueError((year, name, file))
    print("verified", year, delay, flush=True)


if __name__ == "__main__":
    for year in sys.argv[2:]:
        replay(Path(sys.argv[1]), year)
        if year in ("2026", "2023"):
            replay(Path(sys.argv[1]), year, 2)
