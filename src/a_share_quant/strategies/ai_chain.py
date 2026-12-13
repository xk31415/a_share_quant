"""Shared AI rotation, trend, regime and risk rules."""

import numpy as np
import pandas as pd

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
