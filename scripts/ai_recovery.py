"""Frozen AI recovery experiments. Only the MA60-off branch changes."""

import sys
from pathlib import Path

import numpy as np

from scripts.ai_main import Chain, run
from a_share_quant.strategies.ai_chain import allocate

CASES = ("full", "local", "flow", "stage", "joint", "joint2")


def evidence(close, amount, groups, book, ai):
    valid = (close > 0).all() & (amount > 0).all()
    c, a = close.loc[:, valid], amount.loc[:, valid]
    if c.empty or not np.isfinite(c).all().all() or not np.isfinite(a).all().all():
        raise ValueError("incomplete recovery data")
    last = c.iloc[-1]
    above = last > c.tail(20).mean()
    momentum = last / c.iloc[0] - 1
    strong = set()
    for g, members in groups.items():
        syms = sorted(members.intersection(c.columns))
        if len(syms) >= 5 and above[syms].mean() >= 0.6 and momentum[syms].median() > 0:
            strong.add(g)
    high = last > c.iloc[:-1].max()
    leaders = {s for s, (g, _) in book.items() if g in strong and high.get(s, False)}
    # Five-day participation by value. This is not measured institutional flow.
    daily = a.tail(5)
    up = c.diff().tail(5) > 0
    share = daily.where(up, 0).to_numpy().sum() / daily.to_numpy().sum()
    expansion = daily.sum(axis=1).mean() / a.sum(axis=1).mean()
    flow = ai[-1] > ai[-6] and expansion > 1 and share >= 0.55
    stage = 0
    if ai[-1] > ai[-20:].mean():
        stage = 0.5 if ai[-1] > ai[-6] and above.mean() >= 0.5 else 0.25
    return leaders, flow, stage


def targets(name, book, vol, facts):
    leaders, flow, stage = facts
    if name == "local":
        subset, scale = leaders, 1
    elif name == "flow":
        subset, scale = book, float(flow)
    elif name == "stage":
        subset, scale = book, stage * 2
    elif name in ("joint", "joint2"):
        # Start with breakout leaders. Broaden only on turnover confirmation.
        subset = book if flow and stage else leaders
        scale = stage * 2 if flow and stage else 0.5
    else:
        raise ValueError(name)
    half = allocate(book, 0.5, vol)
    return {s: w * scale for s, w in half.items() if s in subset and scale}


class Recovery(Chain):
    def _build(self, ts, bars, allowed):
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        key = ("evidence", ts)
        if self.variant == "full":
            result = super()._build(ts, bars, allowed)
            books, gate, _ = self.schedule[ts]
            if not gate:
                m = self.members
                active = m[(m.start_date <= ts) & (m.end_date >= ts)]
                groups = active.groupby("chain").symbol.agg(set).to_dict()
                pool = sorted(set(active.symbol).intersection(allowed))
                self.schedule[key] = evidence(
                    self.close.iloc[i - 20 : i + 1].reindex(columns=pool),
                    self.amount.iloc[i - 19 : i + 1].reindex(columns=pool),
                    groups,
                    books["leaders"],
                    self.x.ai.iloc[i - 20 : i + 1].to_numpy(),
                )
            return result
        books, gate, vol = self.schedule[ts]
        book = books["leaders"]
        w = (
            allocate(book, gate, vol)
            if gate
            else targets(self.variant, book, vol, self.schedule[key])
        )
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


if __name__ == "__main__":
    out = Path(sys.argv[1])
    for year in sys.argv[2:]:
        run(year, out, trial=Recovery, names=CASES, double="joint2")
        for file in ("equity_curve.csv", "positions.csv", "trades.csv", "signals.csv"):
            if (out / year / "full" / file).read_bytes() != (
                Path("results/ai_chain") / year / "full" / file
            ).read_bytes():
                raise ValueError((year, file))
        print("matched", year, flush=True)
