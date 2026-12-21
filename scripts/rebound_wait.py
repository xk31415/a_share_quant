"""Additional anti-whipsaw diagnostic, full execution tape, no broad-panel cache."""

import sys
from pathlib import Path
from unittest.mock import patch

from scripts.ai_hybrid import ResearchEngine, ai_main, compare_hype, rates, split
from scripts.ai_ma60_joint import Trial
from scripts.ai_sleeves import Rotation
from scripts.rebound_joint import confirmed, fraction


class Persistence:
    previous = False

    def step(self, eligible):
        ready = self.previous and eligible
        self.previous = bool(eligible)
        return bool(ready)


class Wait(Trial):
    def daily(self, ts, i, allowed):
        Rotation.daily(self, ts, i, allowed)
        b = self.diag[i - self.offset][3]
        x = self.x.ai.iloc[i - 60 : i + 1].to_numpy()
        size = fraction(x, b, self.schedule[ts][2])
        self.schedule["ma60", ts] = (size, set())
        self.schedule["hit", ts] = confirmed(x[-1], x[-10:].mean(), x[-6], b)

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name == "full":
            return super()._build(ts, bars, allowed)
        if name not in ("confirmrisk", "waitrisk") or k:
            raise ValueError(name)
        if self.x.index.get_loc(ts) < self.offset:
            return {}, []
        if not hasattr(self, "persist"):
            self.persist = Persistence()
        gate = self.schedule[ts][1]
        hit = self.schedule["hit", ts]
        repeat = self.persist.step(
            not gate
            and hit
            and self.schedule["ma60", ts][0] > 0
            and not self._circuit_flat
        )
        if not gate and (not hit or (name == "waitrisk" and not repeat)):
            return {}, []
        original = self.variant
        self.variant = "smoothrisk_0"
        try:
            return super()._build(ts, bars, allowed)
        finally:
            self.variant = original


def replay(root, year):
    if (root / year).exists():
        raise FileExistsError(root / year)
    labels = ("full", "confirmrisk_0", "waitrisk_0")
    with (
        patch.object(compare_hype, "ValidatedEngine", ResearchEngine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(year, root, trial=Wait, names=labels, double=None)


def study(root, main, year):
    import pandas as pd
    from scripts.ai_ma60_study import audit_account, read
    from scripts.rebound_joint_study import limit
    from scripts.ai_ma60_events import account
    from scripts.rebound_churn import study as churn

    base = root / year
    ref = main / year
    folder, days, offset = ai_main.period(year)
    for f in ("indices.csv", "state.csv"):
        if (base / f).read_bytes() != (ref / f).read_bytes():
            raise ValueError(("market drift", year, f))
    for name in ("full", "confirmrisk_0"):
        for f in ("equity_curve.csv", "trades.csv", "signals.csv", "positions.csv"):
            if (base / name / f).read_bytes() != (ref / name / f).read_bytes():
                raise ValueError(("control drift", year, name, f))
    s, m = read(base / "state.csv"), read(ref / "market.csv")
    hit = s.gate.eq(0) & m.confirm & m.smooth.gt(0)
    cap = limit("confirmrisk", s.gate, s.breadth, m)
    records = []
    names = ("confirmrisk", "waitrisk")
    for n in names:
        p = base / (n + "_0")
        bound = (
            cap
            if n == "confirmrisk"
            else cap.mask(s.gate.eq(0) & ~hit.shift(fill_value=False), 0)
        )
        info, _, _ = audit_account(p, folder, days, offset, s.gate, bound, 0, 0.00075)
        stats, _, _ = account(p, s.gate)
        records.append(dict(name=n, **info, **stats))
    churn(base, s, m, ai_main.indices(days).ai, names)
    pd.DataFrame(records).to_csv(base / "comparison.csv", index=False)
    print(year, "full-tape checks passed", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "--study":
        for y in sys.argv[4:]:
            study(Path(sys.argv[2]), Path(sys.argv[3]), y)
    else:
        for y in sys.argv[2:]:
            replay(Path(sys.argv[1]), y)
