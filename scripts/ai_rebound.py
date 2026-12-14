"""MA60 rebound study. Frozen ai_full controls, daily close signals."""

import sys
from pathlib import Path

from scripts.ai_main import Chain, run

CASES = ("full", "fast", "confirm", "probe", "probe2")


def rebound_gate(name, prices, breadth):
    if prices.iloc[-1] <= prices.tail(20).mean():
        return 0
    if name == "fast":
        return 0.5
    if breadth < 0.5 or prices.iloc[-1] <= prices.iloc[-6]:
        return 0
    return 0.5 if name == "confirm" else 0.25


class Rebound(Chain):
    def _build(self, ts, bars, allowed):
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        if self.variant == "full":
            return super()._build(ts, bars, allowed)
        books, gate, vol = self.schedule[ts]
        # Replay a private view of the baseline schedule without modifying it.
        if not gate:
            row = self.diag[i - self.offset]
            if row[0] != ts or not row[2]:
                raise ValueError("missing breadth")
            gate = rebound_gate(self.variant, self.x.ai.iloc[i - 19 : i + 1], row[3])
        name, schedule = self.variant, self.schedule
        self.variant = "full"
        self.schedule = {ts: (books, 0.5 if gate == 0.25 else gate, vol)}
        try:
            weights, log = super()._build(ts, bars, allowed)
        finally:
            self.variant, self.schedule = name, schedule
        if gate == 0.25:
            weights = {s: w / 2 for s, w in weights.items()}
            for item in log:
                item["weight"] /= 2
        return weights, log


if __name__ == "__main__":
    out = Path(sys.argv[1])
    for year in sys.argv[2:]:
        run(year, out, trial=Rebound, names=CASES, double="probe2")
        for file in ("equity_curve.csv", "trades.csv", "positions.csv", "signals.csv"):
            if (out / year / "full" / file).read_bytes() != (
                Path("results/ai_chain") / year / "full" / file
            ).read_bytes():
                raise ValueError((year, file))
        print("matched", year, flush=True)
