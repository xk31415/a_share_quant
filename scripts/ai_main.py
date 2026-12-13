"""Independent AI chain signal research. Run from the project root."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.ai_panel import D
from scripts.ai_replay import period
from scripts.compare_hype import Trial, run_period
from scripts.dual_risk import costs
from scripts.risk_holdout import H

GROUPS = {
    "芯片": "885675 885756 886009 886042",
    "互联": "886033 886073 886084",
    "电路板": "885959 886111",
    "算力": "885887 885957 886048 886050 886058",
    "散热电源": "886044 886093",
    "终端": "886069 886070 886071 886085",
    "模型应用": "885728 886019 886031 886040 886062 886068 886074 886090 886099 886100 886108",
}
MAP = {"THS" + code: k for k, codes in GROUPS.items() for code in codes.split()}
NAMES = ["liquid", "rotation", "leaders", "state", "full", "full2"]


def state(prices, breadth):
    if (
        prices.ndim != 2
        or prices.shape[0] < 2
        or prices.shape[1] < 60
        or not np.isfinite(prices).all()
        or not (prices > 0).all()
        or not 0 <= breadth <= 1
    ):
        raise ValueError("invalid regime data")
    fast = prices[:, -20:].mean(1)
    slow = prices[:, -60:].mean(1)
    if prices[0, -1] <= slow[0]:
        return 0.0
    return (
        1.0
        if prices[0, -1] > fast[0] > slow[0]
        and (prices[1:, -1] > slow[1:]).any()
        and breadth >= 0.5
        else 0.5
    )


def allocate(book, gate, vol):
    if gate not in (0.0, 0.5, 1.0) or any(
        not np.isfinite(v) or v < 0 for _, v in book.values()
    ):
        raise ValueError("invalid risk inputs")
    if not gate or not book:
        return {}
    if not np.isfinite(vol) or vol < 0:
        raise ValueError("volatility")
    budget = gate * min(1, 0.20 / max(vol, 0.01))
    raw = {s: 1 / max(0.01, v) for s, (_, v) in book.items()}
    return {
        s: min(0.12, budget / 3 * raw[s] / sum(raw[t] for t in book if book[t][0] == g))
        for s, (g, _) in book.items()
    }


def select(groups, features, trend):
    order = []
    for g, syms in groups.items():
        a = features.loc[sorted(syms.intersection(features.index))]
        if len(a) >= 5:
            order.append((-a.score.median(), g, a))
    out = {}
    for _, g, a in sorted(order)[:3]:
        if trend:
            a = a[a.trend]
        a = a[~a.index.isin(out)].sort_values(
            "score" if trend else "amount", ascending=False, kind="stable"
        )
        for s, v in a.vol.head(3).items():
            out[s] = (g, v)
    return out


def indices(days):
    a = pd.concat([pd.read_csv(D / f"{y}.csv") for y in sorted(set(days.year))])
    if not a.indexCode.eq(930713).all():
        raise ValueError("wrong AI series")
    x = pd.DataFrame(index=days)
    x["ai"] = a.set_index(pd.to_datetime(a.tradeDate, format="%Y%m%d")).close
    for name, code in [("growth", "SZSE.399006"), ("star", "SHSE.000688")]:
        b = pd.read_csv(H.parent.parent / (code + ".csv"))
        if not b.symbol.eq(code).all():
            raise ValueError(code)
        x[name] = b.set_index(pd.to_datetime(b.eob.str[:10])).close
    if (
        not x.star.isna().equals(
            pd.Series(days < pd.Timestamp("2020-07-23"), index=days)
        )
        or not np.isfinite(x.fillna({"star": 1})).all().all()
        or (x <= 0).any().any()
    ):
        raise ValueError("index gap")
    if days[-1].year == 2026:
        ref = pd.read_csv(H.parent.parent / "official930713.csv")
        if not np.array_equal(x.ai.values, ref.close.values):
            raise ValueError("AI benchmark mismatch")
    return x


def features(close, amount, i, syms):
    if i < 60:
        raise ValueError("warmup")
    c = close.iloc[i - 60 : i + 1].reindex(columns=sorted(syms))
    a = amount.iloc[i - 19 : i + 1].reindex(columns=c.columns)
    c = c.loc[:, (c > 0).all() & (a > 0).all()]
    r = c.iloc[-1]
    fast = c.tail(20).mean()
    score = 0.5 * (r / c.iloc[-21] + r / c.iloc[0]) - 1
    f = pd.DataFrame(
        {
            "score": score,
            "amount": a[c.columns].mean(),
            "above": r > fast,
            "trend": (r > fast) & (fast > c.tail(60).mean()) & (score > 0),
            "vol": c.tail(21).pct_change(fill_method=None).std() * np.sqrt(252),
        }
    )
    if not np.isfinite(f.to_numpy(dtype=float)).all():
        raise ValueError("features")
    return f


class Chain(Trial):
    def _build(self, ts, bars, allowed):
        if self.variant not in NAMES:
            raise ValueError(self.variant)
        i = self.x.index.get_loc(ts)
        if i < self.offset:
            return {}, []
        if ts not in self.schedule:
            m = self.members
            active = m[(m.start_date <= ts) & (m.end_date >= ts)]
            if active.empty:
                raise ValueError(("missing panel", ts))
            groups = active.groupby("chain").symbol.agg(set).to_dict()
            pool = set(active.symbol).intersection(allowed)
            f = features(self.close, self.amount, i, pool)
            q = self.x.iloc[i - 60 : i + 1].dropna(axis=1)
            vol = q.ai.tail(21).pct_change().std() * np.sqrt(252)
            breadth = f.above.mean() if len(f) else 0.0
            gate = state(q.values.T, breadth)
            if (i - self.offset) % 5 == 0:
                self.books = {
                    "liquid": {
                        s: ("全链", v)
                        for s, v in f.amount.sort_values(ascending=False, kind="stable")
                        .head(9)
                        .index.to_series()
                        .map(f.vol)
                        .items()
                    },
                    "rotation": select(groups, f, False),
                    "leaders": select(groups, f, True),
                }
                if hasattr(self, "additional_books"):
                    self.books.update(self.additional_books(i, groups, f))
            self.books = {
                k: {
                    s: (g, v)
                    for s, (g, v) in book.items()
                    if s in pool and (g == "全链" or s in groups.get(g, set()))
                }
                for k, book in self.books.items()
            }
            self.schedule[ts] = (self.books, gate, vol)
            self.diag.append([ts, len(groups), len(f), breadth, gate, vol])
        books, gate, vol = self.schedule[ts]
        book = books.get(self.variant, books["leaders"])
        if self.variant.startswith("full"):
            w = allocate(book, gate, vol)
        else:
            w = (
                dict.fromkeys(
                    book, (gate if self.variant == "state" else 1.0) / len(book)
                )
                if book and (gate or self.variant != "state")
                else {}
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


def run(y, out, *, trial=Chain, names=NAMES, double="full2", delay=0):
    if type(delay) is not int or delay not in range(5):
        raise ValueError("delay must be 0 to 4 trading sessions")
    folder, days, offset = period(y)
    x = indices(days)
    m = pd.read_csv(
        H / "themes.csv", dtype={"symbol": str}, parse_dates=["start_date", "end_date"]
    )
    m = m[m.theme.isin(MAP)].copy()
    if set(m.theme) != set(MAP) or m.end_date.isna().any():
        raise ValueError("missing chain history")
    m["chain"] = m.theme.map(MAP)
    a = pd.read_parquet(
        Path("data") / folder / "bars.parquet",
        columns=["trade_date", "symbol", "adj_close", "amount"],
    )
    a = a[a.symbol.isin(m.symbol)].copy()
    a.trade_date = pd.to_datetime(a.trade_date)
    close, amount = [
        a.pivot(index="trade_date", columns="symbol", values=k).reindex(days)
        for k in ["adj_close", "amount"]
    ]
    del a
    diag = []

    def factory(**kw):
        t = trial(**kw)
        t.x, t.offset, t.members, t.close, t.amount, t.diag = (
            x,
            offset + delay,
            m,
            close,
            amount,
            diag,
        )
        return t

    run_period(
        y,
        out,
        names,
        factory,
        lambda n, p: costs("dual2" if n == double else n, p),
        folder,
        str(days[-1].date()),
        None,
        H / "themes.csv",
        offset,
        start=str(days[0].date()),
        max_positions=9,
    )
    x.iloc[offset:].to_csv(out / y / "indices.csv")
    pd.DataFrame(
        diag, columns=["date", "groups", "n", "breadth", "gate", "vol"]
    ).to_csv(out / y / "state.csv", index=False)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        run(y, Path(sys.argv[1]))
