"""Run from repository root with python -m scripts.pullback_timing YEAR --out PATH."""

import argparse
from pathlib import Path

from scripts.compare_hype import ROOT, SEGMENTS, Trial, run_family

VARIANTS = ("hype_watch", "pullback", "hold3", "timing", "both")


def mood(day, allowed, previous):
    x = day.loc[
        day.symbol.isin(allowed)
        & ~day.is_st
        & ~day.is_suspended
        & ~day.limit_exempt
        & (day.limit_up > 0)
        & (day.pre_close > 0)
        & (day.close > 0)
        & (day.high > 0)
    ]
    up = set(x.symbol[x.close + 0.0001 >= x.limit_up])
    touched = set(x.symbol[x.high + 0.0001 >= x.limit_up])
    if not up <= touched:
        raise ValueError("close above high")
    eligible = previous.intersection(x.symbol)
    breadth = float((x.close > x.pre_close).mean())
    broken = len(touched - up) / len(touched) if touched else float("nan")
    promotion = len(up & eligible) / len(eligible) if eligible else float("nan")
    gate = bool(
        touched
        and eligible
        and sum([breadth >= 0.5, promotion >= 0.2, broken <= 0.3]) >= 2
    )
    return {
        "breadth": breadth,
        "promotion": promotion,
        "broken": broken,
        "gate": gate,
        "stocks": len(x),
        "prior": len(eligible),
        "touch": len(touched),
        "sealed": len(up),
    }, up


class Basket:
    def __init__(self):
        self.left = 0
        self.codes = []

    def next(self, picks, allowed, gate, flat):
        if flat:
            self.left = 0
            self.codes = []
        elif self.left:
            self.codes = [s for s in self.codes if s in allowed]
            self.left -= 1
        else:
            self.codes = list(picks) if gate else []
            self.left = 2 if self.codes else 0
        return self.codes


class TimingTrial(Trial):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.previous = set()
        self.batch = Basket()

    def _build(self, ts, bars, allowed):
        if self.variant == "hype_watch":
            result = super()._build(ts, bars, allowed)
            stats, self.previous = mood(
                bars[bars.trade_date == ts], allowed, self.previous
            )
            self.schedule[ts].update(stats)
            return result
        row = self.schedule[ts]
        if self.variant != "pullback":
            gate = self.variant == "hold3" or row["gate"]
            if self.variant == "timing":
                row[self.variant] = row["pullback"] if gate else []
            else:
                row[self.variant] = self.batch.next(
                    row["pullback"], allowed, gate, self._circuit_flat
                )
        return super()._build(ts, bars, allowed)


def run(year, out):
    run_family(year, out, VARIANTS, TimingTrial)
    for name in VARIANTS[:2]:
        for f in ("trades.csv", "positions.csv", "equity_curve.csv"):
            if (out / year / name / f).read_bytes() != (
                ROOT / "results/ths_trials" / year / name / f
            ).read_bytes():
                raise ValueError(f"control mismatch {year} {name} {f}")
    print("both controls matched", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=SEGMENTS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.year, args.out)
