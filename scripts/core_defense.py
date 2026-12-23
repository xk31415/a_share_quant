"""Research-only ablations of concentration, breadth and defensive regimes for corerisk."""

import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from a_share_quant.strategies.ai_chain import allocate, features
from scripts.ai_hybrid import ai_main, compare_hype, multiplier, rates, split, weights
from scripts.core_basket import Selection
from scripts.core_split import CoreTrial, Index, CONTROL, BASKETS, label, restarts
from scripts.tech_regime import calendar, Engine

CASES = CONTROL + (
    "caprisk",
    "cashrisk",
    "steprisk",
    "breadthrisk",
    "supportrisk",
    "shieldrisk",
    "dualguardrisk",
    "allguardrisk",
)
CAP = ("caprisk", "allguardrisk")
CONFIRM = ("breadthrisk", "dualguardrisk", "allguardrisk")
PROTECT = ("shieldrisk", "dualguardrisk", "allguardrisk")
OLD = Path("results/core_split")


def scenarios(y):
    yield 0, False
    if y in ("2026", "2023"):
        yield 0, True
        yield 4, False
    if y == "2026":
        yield 116, False


def validate_portfolio(raw):
    if (
        not all(0 < v <= 0.12 + 1e-10 for v in raw.values())
        or sum(raw.values()) > 1 + 1e-10
    ):
        raise ValueError("invalid starting portfolio")


def capped(raw):
    """Pro-rata redistribution only within the original active list, residual stays cash."""
    validate_portfolio(raw)
    if not raw or max(raw.values()) <= 0.08:
        return raw.copy()
    left = min(sum(raw.values()), len(raw) * 0.08)
    result = {}
    todo = raw.copy()
    while todo:
        scale = left / sum(todo.values())
        excess = [s for s, v in todo.items() if v * scale >= 0.08]
        if not excess:
            result.update({s: v * scale for s, v in todo.items()})
            break
        for s in excess:
            result[s] = 0.08
            del todo[s]
            left -= 0.08
    return {s: result[s] for s in raw}


def matched(raw):
    validate_portfolio(raw)
    if not raw or sum(raw.values()) <= len(raw) * 0.08:
        return raw.copy()
    scale = len(raw) * 0.08 / sum(raw.values())
    return {s: v * scale for s, v in raw.items()}


def staged(current, previous):
    if not all(0 <= v <= 1 + 1e-9 for v in (current, previous)):
        raise ValueError("invalid exposure")
    return min(current, (current + previous) / 2)


def agreement(core, all_stocks):
    if not all(0 <= v <= 1 for v in (core, all_stocks)):
        raise ValueError("invalid breadth")
    return 0.5 * (int(core >= 0.5) + int(all_stocks >= 0.5))


def protection(z, gate):
    if (
        len(z) < 25
        or gate not in (0, 0.5, 1)
        or not np.isfinite(z).all()
        or min(z) <= 0
    ):
        raise ValueError("invalid trend")
    if gate == 1:
        return True
    ma = z[-20:].mean()
    if z[-1] <= ma:
        return False
    if gate == 0.5:
        return True
    return bool(
        ma > z[-25:-5].mean() and z[-1] - z[-21] > 0.25 * np.abs(np.diff(z[-21:])).sum()
    )


def supported(sleeves, event, strong, vol, size, chains):
    """Apply the chain test after allocation, before pooling sleeves."""
    result = {}
    books = [event] if strong else sleeves
    for book in books:
        w = allocate(
            book, 1.0 if strong else 0.5, vol * (0.2 / (0.35 if strong else 0.15))
        )
        for s, v in w.items():
            chain = book[s][0]
            if chain not in chains or not 0 <= chains[chain] <= 1:
                raise ValueError("missing chain breadth")
            if chains[chain] >= 0.5:
                result[s] = result.get(s, 0.0) + v / (1 if strong else 5)
    if not strong:
        result = {s: v * size for s, v in result.items() if size > 0}
    return result


class Defense(CoreTrial):
    def daily(self, ts, i, allowed):
        super().daily(ts, i, allowed)
        gate, _, _ = self.schedule["corerisk", ts]
        z = np.array([r["core"] for r in self.levels[-25:]])
        lead = self.baskets["core"].prior.index
        c = self.close.iloc[i - 19 : i + 1].loc[:, lead]
        if len(c) != 20 or not c.gt(0).all().all() or not np.isfinite(c.values).all():
            raise ValueError(("missing core close", ts))
        top = float((c.iloc[-1] > c.mean()).mean())
        m = self.members
        active = m[(m.start_date <= ts) & (ts <= m.end_date)]
        groups = active.groupby("chain").symbol.agg(set).to_dict()
        f = features(
            self.close, self.amount, i, set(active.symbol).intersection(allowed)
        )
        breadth = float(f.above.mean())
        if breadth != self.diag[i - self.offset][3]:
            raise ValueError("eligible pool mismatch")
        chains = {}
        for group, syms in groups.items():
            valid = f.above.loc[f.index.isin(syms)]
            n = len(valid)
            passing = int(valid.sum())
            chains[group] = passing / n if n >= 5 else 0.0
            self.chain_log.append((ts, group, n, passing, chains[group]))
        confirm = agreement(top, breadth)
        protect = protection(z, gate)
        self.schedule["rules", ts] = (confirm, protect, chains)
        self.filters.append(
            (ts, len(c.columns), top, len(f), breadth, gate, confirm, protect)
        )

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name in ("full", *CONTROL):
            return super()._build(ts, bars, allowed)
        if name not in CASES:
            raise ValueError("unknown defense experiment")
        age = self.x.index.get_loc(ts) - self.offset - k
        if age < 0:
            return {}, []
        recent, daily = self.schedule["daily", ts]
        sleeves = recent[: age + 1]
        event, _ = daily[k]
        gate, size, vol = self.schedule["corerisk", ts]
        confirm, protect, chains = self.schedule["rules", ts]
        strong = gate == 1
        book = event if strong else {s: v for u in sleeves for s, v in u.items()}
        w = weights("jointrisk", sleeves, event, 1.0 if strong else 0.5, vol)
        if not strong:
            w = {s: v * size for s, v in w.items() if size > 0}
        raw = sum(w.values())
        if name in CAP:
            w = capped(w)
        if name == "cashrisk":
            w = matched(w)
        if name == "supportrisk":
            w = supported(sleeves, event, strong, vol, size, chains)
            if not strong:
                # An older, excluded sleeve must not overwrite the entry theme.
                book = {
                    s: v for u in sleeves for s, v in u.items() if chains[v[0]] >= 0.5
                }
        if name == "steprisk":
            budget = staged(raw, getattr(self, "previous_raw", 0.0))
            self.previous_raw = 0.0 if self._circuit_flat else raw
            if raw > 0 and budget < raw:
                w = {s: v * (budget / raw) for s, v in w.items()}
        scale = (confirm if name in CONFIRM else 1.0) * (
            float(protect) if name in PROTECT else 1.0
        )
        if scale != 1:
            w = {s: v * scale for s, v in w.items() if scale > 0}
        limit = (
            min(self.cap, multiplier(self._last_dd)) if not self._circuit_flat else 0.0
        )
        self.decisions.append((ts, self.variant, raw, sum(w.values()), limit))
        if w and not self._circuit_flat:
            w = {s: v * limit for s, v in w.items()}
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


def verify(base, y):
    old = OLD / y
    for file in (
        "state.csv",
        "indices.csv",
        "inputs.csv",
        "composition.csv",
        "baskets.csv",
    ):
        if (base / file).read_bytes() != (old / file).read_bytes():
            raise ValueError(("shared input drift", y, file))
    refs = ["full"] + [
        label(n, k, stress) for k, stress in scenarios(y) for n in CONTROL
    ]
    for key in refs:
        for file in ("signals.csv", "equity_curve.csv", "positions.csv", "trades.csv"):
            if (base / key / file).read_bytes() != (old / key / file).read_bytes():
                raise ValueError(("control drift", y, key, file))


def replay(root, y):
    base = root / y
    if base.exists():
        raise FileExistsError(base)
    _, days, offset = ai_main.period(y)
    if offset < 79:
        raise ValueError("insufficient warmup")
    cuts = restarts(y, days[offset:]) if y == "2026" else {}
    if y == "2026" and cuts != {116: "2026-07"}:
        raise ValueError("wrong July start")
    extended = calendar(y, days)
    levels, market, detail, filters, chain_log, decisions = [], [], [], [], [], []

    def factory(**kw):
        t = Defense(**kw)
        t.extended, t.cuts = extended, cuts
        t.levels, t.market, t.detail = levels, market, detail
        t.filters, t.chain_log, t.decisions = filters, chain_log, decisions
        t.selection = Selection()
        t.baskets = {key: Index() for key in BASKETS}
        return t

    labels = ["full"] + [
        label(n, k, stress) for k, stress in scenarios(y) for n in CASES
    ]
    with (
        patch.object(compare_hype, "ValidatedEngine", Engine),
        patch.object(ai_main, "costs", rates),
    ):
        ai_main.run(y, root, trial=factory, names=labels, double=None)
    pd.DataFrame(levels).to_csv(base / "baskets.csv", index=False)
    diag = pd.DataFrame(detail)
    if diag.missing.sum():
        print(
            "WARNING: frozen prior member marks",
            diag.groupby("proxy").missing.sum().to_dict(),
            flush=True,
        )
    diag.to_csv(base / "composition.csv", index=False)
    for file, data, columns in (
        ("inputs", market, "date name gate size vol"),
        ("filters", filters, "date count top pool breadth gate confirm protect"),
        ("chains", chain_log, "date chain n above eligible_breadth"),
        ("decisions", decisions, "date label raw adjusted limit"),
    ):
        pd.DataFrame(data, columns=columns.split()).to_csv(
            base / (file + ".csv"), index=False
        )
    verify(base, y)
    print("verified", y, len(labels), flush=True)


if __name__ == "__main__":
    for year in sys.argv[2:]:
        replay(Path(sys.argv[1]), year)
