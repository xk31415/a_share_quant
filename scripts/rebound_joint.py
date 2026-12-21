"""Frozen, offline-only tests of rebound sizing, market proxies and theme scope."""

import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from a_share_quant.strategies.ai_chain import MAP, features, select, state
from scripts.ai_hybrid import (
    ResearchEngine,
    ai_main,
    compare_hype,
    multiplier,
    rates,
    split,
    weights,
)
from scripts.ai_ma60_joint import Trial, smooth
from scripts.ai_sleeves import Rotation

CONTROL = ("jointrisk", "smoothrisk")
ENTRY = ("confirmrisk", "scalerisk", "bothrisk")
CASES = (
    CONTROL + ENTRY + ("techrisk", "breadthrisk", "openrisk", "widerisk", "freerisk")
)
BROAD = ("widerisk", "freerisk")


def scenarios(y):
    yield 0, False, CASES
    if y in ("2026", "2023"):
        yield 0, True, CASES
        yield 4, False, CONTROL + ENTRY


def confirmed(price, ma10, lag5, breadth):
    if (
        not np.isfinite([price, ma10, lag5, breadth]).all()
        or min(price, ma10, lag5) <= 0
        or not 0 <= breadth <= 1
    ):
        raise ValueError("invalid rebound inputs")
    return price > max(ma10, lag5) and breadth >= 0.5


@dataclass
class Stage:
    """Signal episode. Only increase after two execution closes and an equity gain."""

    age: int = 0
    price: float = 0
    equity: float = 0

    def step(self, size, price, equity, breadth):
        if (
            not np.isfinite([size, price, equity, breadth]).all()
            or min(price, equity) <= 0
            or not 0 <= size <= 1
            or not 0 <= breadth <= 1
        ):
            raise ValueError("invalid exposure inputs")
        if not size:
            self.age = 0
            return 0.0
        if not self.age:
            self.price, self.equity = price, equity
        self.age += 1
        if (
            self.age >= 3
            and equity > self.equity
            and price > self.price
            and breadth >= 0.5
        ):
            return max(0.75, size)
        return size * 0.5


def tech_index(x):
    """Daily equal-weight returns. Use ChiNext alone until STAR has two quotes."""
    a = x[["growth", "star"]]
    s = a.star
    if (
        (s.notna().cummax() & s.isna()).any()
        or a.growth.isna().any()
        or not np.isfinite(a.fillna(1)).all().all()
        or (a <= 0).any().any()
    ):
        raise ValueError("tech index gap")
    r = a.pct_change(fill_method=None).mean(axis=1)
    r.iloc[0] = 0
    return (1 + r).cumprod()


def broad_select(pairs, f):
    """Same top-three then top-three rule as select(), across every active theme."""
    pairs = pairs.drop_duplicates(["symbol", "theme"])
    values = pairs.symbol.map(f.score)
    rank = values.groupby(pairs.theme).agg(["count", "median"])
    # groupby sorts keys first, preserving name as tie-breaker.
    leaders = (
        rank[rank["count"] >= 5]
        .sort_values("median", ascending=False, kind="stable")
        .head(3)
    )
    kept = pairs[pairs.theme.isin(leaders.index)]
    return select(kept.groupby("theme").symbol.agg(set).to_dict(), f, True)


def fraction(x, breadth, vol):
    return smooth(
        x[-1] / x[-60:].mean() - 1,
        x[-1] / x[-20:].mean() - 1,
        x[-20:].mean() / x[-25:-5].mean() - 1,
        breadth,
        vol,
    )


class Rebound(Trial):
    def observe_equity(self, as_of, equity):
        super().observe_equity(as_of, equity)
        self.equity = float(equity.loc[as_of])

    def daily(self, ts, i, allowed):
        # The unchanged reference strategy populates both eligible books independently of fills.
        Rotation.daily(self, ts, i, allowed)
        _, gate, vol = self.schedule[ts]
        row = self.diag[i - self.offset]
        if row[0] != ts or not row[2]:
            raise ValueError("missing AI breadth")
        b = row[3]
        x = self.x.ai.iloc[i - 60 : i + 1].to_numpy()
        size = fraction(x, b, vol)
        self.schedule["ma60", ts] = (size, set())
        hit = confirmed(x[-1], x[-10:].mean(), x[-6], b)
        # Reconstruct broad memberships before ranking. Never use current sector tags.
        m = self.panel
        pairs = m.loc[(m.start_date <= ts) & (ts <= m.end_date), ["symbol", "theme"]]
        pool = set(pairs.symbol).intersection(allowed)
        f = features(self.close, self.amount, i, pool)
        if f.empty:
            raise ValueError(("no broad features", ts))
        wide = float(f.above.mean())
        new = broad_select(pairs, f)
        old = getattr(self, "wide_recent", [])
        event = getattr(self, "wide_event", {})
        needed = {s for book in old + [event] for s in book}
        valid_rows = pairs[pairs.symbol.isin(needed & pool)]
        valid = set(zip(valid_rows.symbol, valid_rows.theme))
        carry = [
            {s: v for s, v in book.items() if (s, v[0]) in valid} for book in old[:4]
        ]
        self.wide_recent = [new] + carry
        if (
            not event
            or len(new.keys() - event.keys()) >= 3
            or any(
                (s, g) not in valid or s not in f.index or not f.trend.at[s]
                for s, (g, _) in event.items()
            )
        ):
            event = new
        self.wide_event = event
        self.schedule["wide", ts] = (self.wide_recent, event)
        trend = self.tech.iloc[i - 60 : i + 1]
        tv = trend.tail(21).pct_change().std() * np.sqrt(252)
        aux = self.x[["growth", "star"]].iloc[i - 60 : i + 1].dropna(axis=1)
        matrix = np.vstack([trend.to_numpy(), aux.values.T])
        tech_gate = state(matrix, b)
        free_gate = state(matrix, wide)
        tech_size = fraction(matrix[0], b, tv)
        free_size = fraction(matrix[0], wide, tv)
        self.schedule["alt", ts] = (
            b,
            hit,
            tech_gate,
            tech_size,
            tv,
            free_gate,
            free_size,
        )
        self.details.append(
            (
                ts,
                size,
                hit,
                trend.iloc[-1],
                tv,
                tech_gate,
                tech_size,
                len(f),
                wide,
                pairs.theme.nunique(),
                free_gate,
                free_size,
            )
        )

    def _build(self, ts, bars, allowed):
        name, k = split(self.variant)
        if name in ("full", *CONTROL):
            return super()._build(ts, bars, allowed)
        if name not in CASES:
            raise ValueError(name)
        age = self.x.index.get_loc(ts) - self.offset - k
        if age < 0:
            return {}, []
        recent, daily = self.schedule["daily", ts]
        event, _ = daily[k]
        if name in BROAD:
            if k:
                raise ValueError("broad event only maintained from first session")
            recent, event = self.schedule["wide", ts]
        sleeves = recent[: age + 1]
        _, gate, vol = self.schedule[ts]
        size = self.schedule["ma60", ts][0]
        b, hit, tg, tf, tv, fg, ff = self.schedule["alt", ts]
        if name in ENTRY:
            if not gate and name in ("confirmrisk", "bothrisk") and not hit:
                size = 0.0
            if name in ("scalerisk", "bothrisk"):
                if (
                    not hasattr(self, "stage")
                    or gate
                    or self._circuit_flat
                    or not any(sleeves)
                ):
                    self.stage = Stage()
                if not gate and not self._circuit_flat and any(sleeves):
                    size = self.stage.step(size, self.x.ai.at[ts], self.equity, b)
        elif name == "techrisk":
            gate, size, vol = tg, tf, tv
        elif name == "freerisk":
            gate, size, vol = fg, ff, tv
        elif name == "openrisk":
            # Remove the below-MA60 constraint only. Strong mode is unchanged.
            if gate == 0:
                size = 1.0
        elif name == "breadthrisk":
            gate = 1.0 if b >= 0.6 else 0.5
            size = float(np.clip((b - 0.3) / 0.3, 0, 1))
            vol = tv
        strong = gate == 1
        book = event if strong else {s: v for u in sleeves for s, v in u.items()}
        w = weights("jointrisk", sleeves, event, 1.0 if strong else 0.5, vol)
        if not strong:
            w = {s: v * size for s, v in w.items() if size > 0}
        if w and not self._circuit_flat:
            factor = min(self.cap, multiplier(self._last_dd))
            w = {s: v * factor for s, v in w.items()}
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


class ReplayEngine(ResearchEngine):
    def _prepare_data(self, start, end):
        bars, warnings = super()._prepare_data(start, end)
        t = self.strategy
        if t.variant == "full":
            return bars, warnings
        # All price/status validation precedes this execution-only reduction.
        # Signals use the full panel above. Retain all bars from the first
        # potential selection onward, even through suspensions or blocked exits.
        broad = split(t.variant)[0] in BROAD
        key = ("execution", broad)
        if key not in t.schedule:
            first = {}
            for ts in t.x.index[t.offset :]:
                books = t.schedule["wide" if broad else "daily", ts][0]
                for s in books[0]:
                    first.setdefault(s, ts)
            keep = bars.trade_date >= bars.symbol.map(first)
            keep |= ~bars.trade_date.duplicated()
            t.schedule[key] = bars.loc[keep].copy()
        return t.schedule[key], warnings


def replay(root, y):
    if (root / y).exists():
        raise FileExistsError(root / y)
    folder, days, offset = ai_main.period(y)
    index = ai_main.indices(days)
    tech = tech_index(index)
    source = ai_main.H / "themes.csv"
    panel = pd.read_csv(
        source, dtype={"symbol": str}, parse_dates=["start_date", "end_date"]
    )
    if (
        panel.isna().any().any()
        or panel.theme.nunique() != 455
        or (panel.start_date > panel.end_date).any()
        or panel.end_date.max() < days[-1]
    ):
        raise ValueError("incomplete theme history")
    members = panel[panel.theme.isin(MAP)].copy()
    if set(members.theme) != set(MAP):
        raise ValueError("missing AI themes")
    members["chain"] = members.theme.map(MAP)
    a = pd.read_parquet(
        Path("data") / folder / "bars.parquet",
        columns=["trade_date", "symbol", "adj_close", "amount"],
    )
    a.trade_date = pd.to_datetime(a.trade_date)
    close, amount = [
        a.pivot(index="trade_date", columns="symbol", values=c).reindex(days)
        for c in ("adj_close", "amount")
    ]
    del a
    diag, details = [], []

    def factory(**kw):
        t = Rebound(**kw)
        t.x, t.tech, t.offset, t.members, t.panel = index, tech, offset, members, panel
        t.close, t.amount, t.diag, t.details = close, amount, diag, details
        return t

    labels = ["full"] + [
        f"{n}_{k}" + ("_slip" if stress else "")
        for k, stress, names in scenarios(y)
        for n in names
    ]
    with patch.object(compare_hype, "ValidatedEngine", ReplayEngine):
        compare_hype.run_period(
            y,
            root,
            labels,
            factory,
            rates,
            folder,
            str(days[-1].date()),
            None,
            source,
            offset,
            start=str(days[0].date()),
            max_positions=9,
        )
    index.iloc[offset:].to_csv(root / y / "indices.csv")
    pd.DataFrame(
        diag, columns=["date", "groups", "n", "breadth", "gate", "vol"]
    ).to_csv(root / y / "state.csv", index=False)
    pd.DataFrame(
        details,
        columns=[
            "date",
            "smooth",
            "confirm",
            "tech",
            "tech_vol",
            "tech_gate",
            "tech_size",
            "wide_n",
            "wide_breadth",
            "wide_groups",
            "free_gate",
            "free_size",
        ],
    ).to_csv(root / y / "market.csv", index=False)
    old = Path("results/ai_ma60_joint") / y
    for label in labels:
        if split(label)[0] not in ("full", *CONTROL):
            continue
        for f in ("equity_curve.csv", "trades.csv", "positions.csv", "signals.csv"):
            if (root / y / label / f).read_bytes() != (old / label / f).read_bytes():
                raise ValueError(("control drift", y, label, f))
    for f in ("state.csv", "indices.csv"):
        if (root / y / f).read_bytes() != (old / f).read_bytes():
            raise ValueError(("market drift", y, f))
    print("matched", y, flush=True)


if __name__ == "__main__":
    for y in sys.argv[2:]:
        replay(Path(sys.argv[1]), y)
