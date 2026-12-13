"""Fixed single-module and joint trials on the AI industry rotation baseline."""

import sys
from pathlib import Path

import numpy as np

from scripts.ai_main import Chain, run

NAMES = ("rotation", "gate", "core", "risk", "gate_risk", "mix", "mix2")


def risk_budget(prices):
    if len(prices) != 61 or not np.isfinite(prices).all() or min(prices) <= 0:
        raise ValueError("AI history")
    r = prices[1:] / prices[:-1] - 1
    vol = (
        np.std(r, ddof=1) / max(np.std(r[-10:], ddof=1), 1e-6)
        if np.std(r, ddof=1) > 1e-6
        else 1.0
    )
    ratio = prices[-1] / max(prices[-20:])
    return min(1.0, vol, 0.5 if ratio <= 0.90 else 0.75 if ratio <= 0.95 else 1.0)


def core(groups, f, c, a):
    if len(c) != 61 or len(a) != 20:
        raise ValueError("core history")
    ranked = []
    for g, syms in groups.items():
        x = f.loc[sorted(syms.intersection(f.index))]
        if len(x) >= 5:
            ranked.append((-x.score.median(), g, x))
    out = {}
    for _, g, x in sorted(ranked)[:3]:
        # Fraction of sessions among the chain's ten largest daily turnovers.
        stable = a[x.index].rank(axis=1, ascending=False, method="min").le(10).mean()
        x = x.sort_values("amount", ascending=False, kind="stable").head(10)
        price = c[x.index]
        pull = price.iloc[-1] / price.tail(20).max() - 1
        contraction = a[x.index].tail(5).mean() / x.amount
        quality = (
            (pull >= -0.10) & (pull <= -0.02) & (contraction < 1) & x.above
        ).astype(float)
        score = (
            x.amount.rank(pct=True) + stable[x.index] + x.score.rank(pct=True) + quality
        )
        chosen = (
            score[~score.index.isin(out)]
            .sort_values(ascending=False, kind="stable")
            .head(3)
        )
        for s in chosen.index:
            out[s] = (g, x.vol[s])
    return out


def weights(name, book, gate, risk):
    if name not in NAMES or gate not in (0, 0.5, 1) or not 0 < risk <= 1:
        raise ValueError("allocation")
    if not book:
        return {}
    budget = gate if name in ("gate", "gate_risk", "mix", "mix2") else 1.0
    if not budget:
        return {}
    if name in ("risk", "gate_risk", "mix", "mix2"):
        return {
            s: min(0.15, budget * risk / 3 / sum(t == g for t, _ in book.values()))
            for s, (g, _) in book.items()
        }
    return dict.fromkeys(book, budget / len(book))


class Rotation(Chain):
    def additional_books(self, i, groups, f):
        return {
            "core": core(
                groups,
                f,
                self.close.iloc[i - 60 : i + 1],
                self.amount.iloc[i - 19 : i + 1],
            )
        }

    def _build(self, ts, bars, allowed):
        if self.variant == "rotation":
            return super()._build(ts, bars, allowed)
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        books, gate, _ = self.schedule[ts]
        book = books["core" if self.variant in ("core", "mix", "mix2") else "rotation"]
        risk = risk_budget(self.x.ai.iloc[i - 60 : i + 1].to_numpy())
        w = weights(self.variant, book, gate, risk)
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


def replay(y, out):
    run(y, out, trial=Rotation, names=NAMES, double="mix2")
    for file in [
        "rotation/equity_curve.csv",
        "rotation/positions.csv",
        "rotation/trades.csv",
        "rotation/signals.csv",
        "state.csv",
        "indices.csv",
    ]:
        if (out / y / file).read_bytes() != (
            Path("results/ai_chain") / y / file
        ).read_bytes():
            raise ValueError(file)
    print("matched", y)


if __name__ == "__main__":
    for year in sys.argv[2:]:
        replay(year, Path(sys.argv[1]))
