"""Trend extensions on the frozen ai_full control, no live configuration."""

import sys
from pathlib import Path

import numpy as np

from scripts.ai_main import Chain, run
from a_share_quant.strategies.ai_chain import allocate

CASES = ("full", "hold", "boost", "tilt", "joint", "joint2")


def concentrate(w, book, order):
    # Transfer at most 1/6 of invested weight from lower ranks to the first.
    top = [s for s in w if book[s][0] == order[0]]
    other = [s for s in w if s not in top]
    donor = sum(w[s] for s in other)
    room = sum(0.12 - w[s] for s in top)
    if not donor or room <= 0:
        return w
    move = min(sum(w.values()) / 6, room, donor)
    result = dict(w)
    for s in top:
        result[s] += move * (0.12 - w[s]) / room
    for s in other:
        result[s] *= 1 - move / donor
    return result


class Trend(Chain):
    def additional_books(self, i, groups, f):
        ranks = []
        for g, members in groups.items():
            x = f.loc[sorted(members.intersection(f.index))]
            if len(x) >= 5:
                ranks.append((-x.score.median(), g))
        self.order = [g for _, g in sorted(ranks)[:3]]
        self.eligible = f[f.trend].vol.to_dict()
        return {}

    def extend(self, ts, i, book, allowed, refresh, order, eligible):
        # Track signal closes, never interpret them as actual fills.
        if refresh:
            self.blocked = set()
        prev = getattr(self, "prior", {})
        prior_prices = getattr(self, "prices", {})
        active = self.members
        active = active[(active.start_date <= ts) & (active.end_date >= ts)]
        groups = active.groupby("chain").symbol.agg(set).to_dict()
        result = {}
        prices = {}
        for s, (g, v) in prev.items():
            if s not in allowed or s not in groups.get(g, set()) or g not in order:
                continue
            last = self.close[s].iat[i]
            if not np.isfinite(last) or last <= 0:
                raise ValueError(("missing close", ts, s))
            start, peak = prior_prices[s]
            peak = max(peak, last)
            if peak >= 1.10 * start and last <= 0.92 * peak:
                self.blocked.add(s)
                continue
            if refresh and (s not in eligible or last <= start):
                continue
            result[s] = (g, eligible[s] if refresh else v)
            prices[s] = (start, peak)
        for s, (g, v) in book.items():
            if (
                s in result
                or s in self.blocked
                or sum(t == g for t, _ in result.values()) >= 3
            ):
                continue
            last = self.close[s].iat[i]
            if not np.isfinite(last) or last <= 0:
                raise ValueError(("missing entry", ts, s))
            result[s] = (g, v)
            prices[s] = prior_prices.get(s, (last, last))
        self.prior, self.prices = result, prices
        return result

    def _build(self, ts, bars, allowed):
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        refresh = (i - self.offset) % 5 == 0
        key = ("trend", ts)
        if self.variant == "full":
            result = super()._build(ts, bars, allowed)
            self.schedule[key] = (self.order, self.eligible)
            return result
        books, gate, vol = self.schedule[ts]
        order, eligible = self.schedule[key]
        book = books["leaders"]
        joint = self.variant in ("joint", "joint2")
        if self.variant == "hold" or joint:
            if not gate or self._circuit_flat:
                self.prior, self.prices = {}, {}
            if refresh:
                self.blocked = set()
            if gate and not self._circuit_flat:
                book = self.extend(ts, i, book, allowed, refresh, order, eligible)
        if (self.variant == "boost" or joint) and gate == 1:
            vol *= 0.20 / 0.30
        w = allocate(book, gate, vol)
        if (self.variant == "tilt" or joint) and w:
            w = concentrate(w, book, order)
        return w, [
            self._blank(
                ts,
                "watch",
                "entry" if refresh else "carry",
                symbol=s,
                theme=book[s][0],
                selected=True,
                triggered=True,
                rank=j,
                weight=v,
            )
            for j, (s, v) in enumerate(w.items(), 1)
        ]


if __name__ == "__main__":
    out = Path(sys.argv[1])
    for year in sys.argv[2:]:
        run(year, out, trial=Trend, names=CASES, double="joint2")
        for file in ("equity_curve.csv", "positions.csv", "trades.csv", "signals.csv"):
            if (out / year / "full" / file).read_bytes() != (
                Path("results/ai_chain") / year / "full" / file
            ).read_bytes():
                raise ValueError((year, file))
        print("matched", year, flush=True)
