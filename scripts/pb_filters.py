"""Frozen filters applied only to the original three-day combination entry list."""

import argparse
import ast
import math
from pathlib import Path

import pandas as pd

from scripts.compare_hype import (
    ROOT,
    SEGMENTS,
    Trial,
    rank_themes,
    ranked_picks,
    run_family,
)
from scripts.pullback_timing import Basket

NAMES = ["both", "market", "cycle", "quality", "joint"]
LABELS = ["原组合", "市场环境", "题材阶段", "个股质量", "三项叠加"]


def regime(s, ts):
    x = s.loc[:ts].tail(25)
    if len(x) != 25 or not (x > 0).all() or not x.map(math.isfinite).all():
        raise ValueError("benchmark history")
    now, prior = x.iloc[-20:].mean(), x.iloc[:20].mean()
    if x.iloc[-1] > now > prior:
        return "up"
    if x.iloc[-1] < now < prior:
        return "down"
    return "range"


def phase(history):
    hits = [v for v in history if v > 0]
    if not hits or history[-1] <= 0:
        raise ValueError("missing prior trigger")
    if len(hits) == 1:
        return "start"
    if hits[-1] < hits[-2]:
        return "fade"
    return "expand" if len(hits) <= 3 else "crowded"


def quality(daily, theme, ratio, first):
    return sum([daily >= theme, ratio <= 0.8, first]) >= 2


def read_history(year):
    raw = pd.read_csv(
        ROOT / "results/pb_timing" / year / "raw_picks.csv",
        index_col=0,
        parse_dates=True,
    )
    log = pd.read_csv(
        ROOT / "results" / ("EXP-20261213-" + SEGMENTS[year][2]) / "signal_log.csv",
        usecols=["trade_date", "kind", "theme", "triggered", "n_limitup"],
        parse_dates=["trade_date"],
    )
    if (
        not pd.DatetimeIndex(log.trade_date.unique()).equals(raw.index)
        or raw.gate.dtype != bool
    ):
        raise ValueError("invalid historical dates or gates")
    hot = log[(log.kind == "theme") & log.triggered]
    if not hot.n_limitup.ge(3).all() or hot.duplicated(["trade_date", "theme"]).any():
        raise ValueError("invalid hot theme")
    return raw, {
        d: g.set_index("theme").n_limitup.to_dict()
        for d, g in hot.groupby("trade_date")
    }


class Filters(Trial):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.batch = Basket()

    def record(self, ts, bars, allowed):
        today = self._day_rows(bars, ts)
        self.window.append(today)
        row = self.raw.loc[ts]
        picks = ast.literal_eval(row.pullback)
        record = {n: [] for n in NAMES}
        if not row.gate or not picks:
            return record
        if (
            not row.prior
            or not row.touch
            or not all(
                math.isfinite(x) for x in [row.breadth, row.promotion, row.broken]
            )
        ):
            raise ValueError("incomplete sentiment")
        market = regime(self._benchmark, ts)
        days = self.raw.index[self.raw.index < ts][-10:]
        if len(days) != 10:
            raise ValueError("insufficient history")
        prev = self.history[days[-1]]
        groups = {k: v for k, v in self._members_from_map(ts).items() if k in prev}
        data = self.stock_features(ts, today, allowed)
        bench = self._benchmark_return(ts)
        ranks, _ = rank_themes(groups, data, bench, set(prev))
        check, sources = ranked_picks(ranks["pullback"])
        if check != picks:
            raise ValueError(f"{ts} pullback mismatch {check} {picks}")
        returns = {k[-1]: bench - k[0] for k, _ in ranks["pullback"]}
        for s in picks:
            theme = sources[s]
            stage = phase([self.history.get(d, {}).get(theme, 0) for d in days])
            daily, _, _, ratio, five, _ = data[s]
            first = self.window[-2][s]["adj_close"] > self.window[-3][s]["adj_close"]
            strong = quality(daily, returns[theme], ratio, first)
            good = stage in ("start", "expand")
            ok = market != "down"
            self.events.append(
                {
                    "date": ts,
                    "symbol": s,
                    "theme": theme,
                    "market": market,
                    "stage": stage,
                    "relative": daily - returns[theme],
                    "ratio": ratio,
                    "five": five,
                    "first": first,
                    "strong": strong,
                }
            )
            for k, flag in zip(NAMES, [True, ok, good, strong, ok and good and strong]):
                if flag:
                    record[k].append(s)
        return record

    def _build(self, ts, bars, allowed):
        if self.variant == "both":
            self.schedule[ts] = {"candidates": self.record(ts, bars, allowed)}
        row = self.schedule[ts]
        row[self.variant] = self.batch.next(
            row["candidates"][self.variant], allowed, True, self._circuit_flat
        )
        return super()._build(ts, bars, allowed)


def run(year, out):
    raw, history = read_history(year)
    events = []

    def factory(**kwargs):
        t = Filters(**kwargs)
        t.raw, t.history, t.events = raw, history, events
        if not t._benchmark.index.equals(raw.index):
            raise ValueError("calendar mismatch")
        return t

    run_family(year, out, NAMES, factory)
    for f in ["positions.csv", "trades.csv", "equity_curve.csv"]:
        if (out / year / "both" / f).read_bytes() != (
            ROOT / "results/pb_timing" / year / "both" / f
        ).read_bytes():
            raise ValueError("control mismatch " + f)
    pd.DataFrame(events).to_csv(out / year / "events.csv", index=False)
    print(year, "control matched", len(events), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=SEGMENTS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.year, args.out)
