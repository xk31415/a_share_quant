"""Isolated boost trials. Run from the project root in a single research process."""

import sys
from pathlib import Path
from unittest.mock import patch
import numpy as np
from scripts import ai_main, compare_hype
from scripts.dual_risk import costs
from a_share_quant.backtest import engine
from a_share_quant.strategies.ai_chain import allocate

BASE = ("full", "boost", "grade", "brake", "band", "joint")
CASES = BASE + tuple(n + "2" for n in BASE[1:])
original_orders = engine.generate_orders


def band_orders(target, state, equity, prices, *args, **kw):
    orders = original_orders(target, state, equity, prices, *args, **kw)
    # Only omit small adjustments to continuing holdings, never block exits.
    keep = []
    for o in orders:
        s = o.symbol
        held = state.positions.get(s)
        if (
            not o.reason
            and held
            and held.shares > 0
            and target.get(s, 0) > 0
            and not (o.direction == "sell" and o.shares >= held.shares)
            and 0 < o.shares * prices[s] < 0.01 * equity
        ):
            continue
        keep.append(o)
    return keep


class ResearchEngine(compare_hype.ValidatedEngine):
    def run(self):
        if self.strategy.variant.removesuffix("2") in ("band", "joint"):
            with patch.object(engine, "generate_orders", band_orders):
                return super().run()
        return super().run()


def multiplier(drawdown):
    if drawdown is None or not np.isfinite(drawdown):
        raise ValueError("missing drawdown")
    return (
        0.5 if drawdown <= -0.06 + 1e-9 else 0.75 if drawdown <= -0.04 + 1e-9 else 1.0
    )


def budget(gate, breadth, vol10, vol20):
    if gate != 1:
        return 0.20
    return 0.20 + 0.05 * int(breadth >= 0.65) + 0.05 * int(vol10 <= vol20)


class Trial(ai_main.Chain):
    def _build(self, ts, bars, allowed):
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        if self.variant == "full":
            return super()._build(ts, bars, allowed)
        name = self.variant.removesuffix("2")
        books, gate, vol = self.schedule[ts]
        book = books["leaders"]
        risk = 0.30 if gate == 1 else 0.20
        if name in ("grade", "joint") and gate == 1:
            row = self.diag[i - self.offset]
            if row[0] != ts or not row[2]:
                raise ValueError("missing breadth")
            vol10 = self.x.ai.iloc[i - 10 : i + 1].pct_change().std() * np.sqrt(252)
            risk = budget(gate, row[3], vol10, vol)
        if risk != 0.20:
            vol *= 0.20 / risk
        w = allocate(book, gate, vol)
        if w and not self._circuit_flat and name in ("brake", "joint"):
            scale = multiplier(self._last_dd)
            w = {s: v * scale for s, v in w.items()}
        return w, [
            self._blank(
                ts,
                "watch",
                "entry" if (i - self.offset) % 5 == 0 else "carry",
                symbol=s,
                theme=book[s][0],
                selected=True,
                triggered=True,
                rank=j,
                weight=v,
            )
            for j, (s, v) in enumerate(w.items(), 1)
        ]


def rates(name, params):
    return costs("dual2" if name.endswith("2") else name, params)


def replay(out, year):
    with (
        patch.object(compare_hype, "ValidatedEngine", ResearchEngine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(year, out, trial=Trial, names=CASES, double=None)
    for name in ("full", "boost", "boost2"):
        if name == "boost2" and year not in ("2026", "2023"):
            continue
        prior = (
            Path("results")
            / ("ai_trend_cost" if name == "boost2" else "ai_trend")
            / year
            / name.removesuffix("2")
        )
        for file in ("equity_curve.csv", "positions.csv", "trades.csv", "signals.csv"):
            if (out / year / name / file).read_bytes() != (prior / file).read_bytes():
                raise ValueError((year, name, file))
    print("matched", year, flush=True)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        replay(Path(sys.argv[1]), y)
