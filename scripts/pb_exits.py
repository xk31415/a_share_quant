"""Frozen entry and exit variants. All decisions use signal-day data or earlier."""

import argparse
import ast
import math
from pathlib import Path

import pandas as pd

from scripts.compare_hype import ROOT, SEGMENTS, Trial, run_family

NAMES = ["both", "dual", "fade", "break", "trail", "joint"]
LABELS = ["原组合", "双重过滤", "题材退潮", "个股破位", "移动止盈", "双滤加退出"]


def eligible(name, market, stage):
    if market not in {"up", "range", "down"} or stage not in {
        "start",
        "expand",
        "crowded",
        "fade",
    }:
        raise ValueError("unknown entry state")
    return name not in {"dual", "joint"} or (
        market != "down" and stage in {"start", "expand"}
    )


def stop_flags(entry, low, peak, close, theme, excess):
    if (
        not all(map(math.isfinite, [entry, low, peak, close, theme, excess]))
        or min(entry, low, peak, close) <= 0
    ):
        raise ValueError("invalid exit marks")
    flags = set()
    if theme < 0 and excess < 0:
        flags.add("fade")
    if close < low:
        flags.add("break")
    if peak >= entry * 1.03 and close <= peak * 0.98:
        flags.add("trail")
    return flags


def load_inputs(y):
    ev = pd.read_csv(
        ROOT / "results/pb_filters" / y / "events.csv",
        dtype={"symbol": str},
        parse_dates=["date"],
    )
    raw = pd.read_csv(
        ROOT / "results/pb_timing" / y / "raw_picks.csv", index_col=0, parse_dates=True
    )
    expected = raw[raw.gate].pullback.map(ast.literal_eval).explode().dropna()
    if (
        list(zip(ev.date, ev.symbol)) != list(expected.items())
        or ev.duplicated(["date", "symbol"]).any()
    ):
        raise ValueError("entry cache mismatch")
    log = ROOT / "results" / ("EXP-20261213-" + SEGMENTS[y][2]) / "signal_log.csv"
    returns = {}
    for chunk in pd.read_csv(
        log,
        usecols=["trade_date", "kind", "theme", "theme_return", "theme_excess"],
        parse_dates=["trade_date"],
        chunksize=50000,
    ):
        sub = chunk[(chunk.kind == "theme") & chunk.theme.isin(ev.theme)]
        for r in sub.itertuples():
            key = (r.trade_date, r.theme)
            if key in returns:
                raise ValueError("duplicate theme mark")
            returns[key] = (r.theme_return, r.theme_excess)
    return raw.index, {d: list(g.itertuples()) for d, g in ev.groupby("date")}, returns


class Exits(Trial):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.left = 0
        self.book = {}
        self.exits = 0

    def _build(self, ts, bars, allowed):
        new = self.left == 0
        notes = []
        if self._circuit_flat:
            self.left = 0
            self.book = {}
            return {}, []
        if new:
            self.book = {
                r.symbol: {"theme": r.theme}
                for r in self.events.get(ts, [])
                if eligible(self.variant, r.market, r.stage)
            }
            if not set(self.book) <= set(allowed):
                raise ValueError("entry universe mismatch")
            self.left = 2 if self.book else 0
            self.exits = 0
        else:
            self.left -= 1
        if not self.book:
            return {}, []
        current = bars[(bars.trade_date == ts) & bars.symbol.isin(self.book)].set_index(
            "symbol"
        )
        for s, b in list(self.book.items()):
            if s not in allowed:
                del self.book[s]
                continue
            r = current.loc[s]
            k = r.adj_close / r.close
            if new:
                b["low"] = r.low * k
                continue
            if self.variant in {"both", "dual"}:
                continue
            b.setdefault("entry", r.open * k)
            b["peak"] = max(b.get("peak", 0), r.high * k)
            flags = stop_flags(
                b["entry"],
                b["low"],
                b["peak"],
                r.adj_close,
                *self.marks[ts, b["theme"]],
            )
            if self.variant != "joint":
                flags.intersection_update({self.variant})
            if flags:
                notes.append(
                    self._blank(
                        ts,
                        "exit",
                        "+".join(sorted(flags)),
                        symbol=s,
                        theme=b["theme"],
                        triggered=True,
                    )
                )
                self.exits += 1
                del self.book[s]
        weight = (
            self.params.gross_exposure / (len(self.book) + self.exits)
            if self.book
            else 0.0
        )
        weights = {s: weight for s in self.book}
        for i, (s, b) in enumerate(self.book.items(), 1):
            notes.append(
                self._blank(
                    ts,
                    "watch",
                    "entry" if new else "carry",
                    symbol=s,
                    theme=b["theme"],
                    selected=True,
                    triggered=True,
                    rank=i,
                    weight=weight,
                )
            )
        return weights, notes


def run(y, out):
    dates, events, marks = load_inputs(y)

    def factory(**kw):
        t = Exits(**kw)
        if not t._benchmark.index.equals(dates) or t.params.position_mode != "equal":
            raise ValueError("calendar or weights changed")
        t.events, t.marks = events, marks
        return t

    run_family(y, out, NAMES, factory)
    for f in ["positions.csv", "trades.csv", "equity_curve.csv"]:
        if (out / y / "both" / f).read_bytes() != (
            ROOT / "results/pb_timing" / y / "both" / f
        ).read_bytes():
            raise ValueError("control mismatch " + f)
    print(y, "control matched", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=SEGMENTS)
    parser.add_argument("--out", type=Path, required=True)
    a = parser.parse_args()
    run(a.year, a.out)
