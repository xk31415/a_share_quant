"""Counterfactual account controls. Paper research only. MA60 remains enabled."""

from pathlib import Path
import sys
from dataclasses import replace
from unittest.mock import patch
import pandas as pd
from scripts.ai_budget import Trial, ai_main, compare_hype, engine, band_orders
from scripts.audit_hype_trials import rebuild


class Once(Trial):
    def observe_equity(self, as_of, equity):
        if self.variant == "once":
            if self._cooldown_left:
                self.anchor = as_of
            if hasattr(self, "anchor"):
                equity = equity.loc[self.anchor :]
        super().observe_equity(as_of, equity)


class Counterfactual(compare_hype.ValidatedEngine):
    def run(self):
        if self.strategy.variant != "full":
            with patch.object(engine, "generate_orders", band_orders):
                return super().run()
        return super().run()


def cost(name, p):
    return replace(p, circuit_enabled=False) if name == "off" else p


def replay(root, y, delay):
    mode = "shift" if delay else "normal"
    out = root / "circuit" / mode
    names = ("full", "band", "once", "off")
    with (
        patch.object(compare_hype, "ValidatedEngine", Counterfactual),
        patch.object(ai_main, "costs", cost),
    ):
        ai_main.run(y, out, trial=Once, names=names, double=None, delay=delay)
    p = out / y
    for name in names[:2]:
        for file in ("trades.csv", "positions.csv", "equity_curve.csv", "signals.csv"):
            if (p / name / file).read_bytes() != (
                root / mode / y / name / file
            ).read_bytes():
                raise ValueError((y, name, file))
    folder, days, offset = ai_main.period(y)
    rows = []
    for name in names[1:]:
        path = p / name
        audit = rebuild(path, folder=folder, offset=offset)
        audit.to_csv(path / "audit.csv")
        eq = pd.read_csv(path / "equity_curve.csv").equity
        log = pd.read_csv(path / "signals.csv")
        flat = log[log.kind.eq("flat")]
        rows.append(
            [
                name,
                100 * (eq.iloc[-1] / eq.iloc[0] - 1),
                100 * (eq / eq.cummax() - 1).min(),
                len(flat),
                flat.reason.eq("circuit_breaker").sum(),
            ]
        )
    df = pd.DataFrame(rows, columns="case net dd flat breaks".split())
    df.to_csv(p / "comparison.csv", index=False)
    print(y, mode, df.round(2), flush=True)


if __name__ == "__main__":
    for y, delay in [("2026", 0), ("2023", 0), ("2023", 2)]:
        replay(Path(sys.argv[1]), y, delay)
