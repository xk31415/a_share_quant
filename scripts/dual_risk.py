"""Point-in-time style and risk overlays for the frozen dual-filter basket."""

import argparse
import ast
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.compare_hype import ROOT, SEGMENTS, Trial, run_family
from scripts.pb_exits import eligible
from scripts.pullback_timing import Basket

NAMES = ["dual", "style", "cap", "vol", "risk", "all", "dual2", "all2"]
LABELS = [
    "原双滤",
    "风格",
    "单股上限",
    "动态仓位",
    "上限加动态",
    "三项联合",
    "原双滤双成本",
    "联合双成本",
]
INDEX = ROOT / "data/style_20261020/csi300.csv"


def validate_index(a, dates, ref):
    if (
        not a.index.equals(dates)
        or not a.index.is_unique
        or not a.index.is_monotonic_increasing
        or not np.isfinite(a).all()
        or not a.gt(0).all()
    ):
        raise ValueError("incomplete or invalid CSI300")
    if not np.array_equal(a.reindex(ref.index).values, ref.values):
        raise ValueError("CSI300 mismatch")


def index_series(path):
    src = pd.read_csv(path)
    if not src.symbol.eq("SHSE.000300").all():
        raise ValueError("not SHSE.000300")
    dates = pd.DatetimeIndex(
        pd.to_datetime(src.eob).dt.tz_localize(None).dt.normalize()
    )
    a = pd.Series(src.close.to_numpy(), index=dates)
    sessions = pd.DatetimeIndex(
        [
            d
            for folder, _, _ in SEGMENTS.values()
            for d in pd.read_csv(
                ROOT / "data" / folder / "calendar.csv", parse_dates=["trade_date"]
            ).trade_date
        ]
    )
    old = pd.read_csv(
        ROOT / "data/processed/benchmark.csv",
        dtype={"symbol": str},
        parse_dates=["trade_date"],
    )
    ref = old[old.symbol == "000300"].set_index("trade_date").close
    if len(ref) != 1212 or len(sessions) != 2864:
        raise ValueError("unexpected reference size")
    validate_index(a, sessions, ref)
    return a


def indicators(small, large):
    if (
        not small.index.equals(large.index)
        or not small.index.is_monotonic_increasing
        or not small.index.is_unique
    ):
        raise ValueError("dates")
    return pd.DataFrame(
        {
            "spread": small.pct_change(20, fill_method=None)
            - large.pct_change(20, fill_method=None),
            "vol": small.pct_change(fill_method=None).rolling(20).std()
            * math.sqrt(252),
        }
    )


def size(name, n, vol):
    if name not in NAMES or not n > 0 or not math.isfinite(vol) or vol < 0:
        raise ValueError("bad inputs")
    target = (
        0.15 / vol if name in {"vol", "risk", "all", "all2"} and vol > 0.15 else 1.0
    )
    return min(target / n, 1 / 3 if name in {"cap", "risk", "all", "all2"} else 1.0)


def costs(name, p):
    if name not in {"dual2", "all2"}:
        return p
    return replace(
        p,
        **{
            k: 2 * getattr(p, k)
            for k in (
                "commission_rate",
                "commission_min",
                "stamp_duty_rate",
                "slippage_rate",
            )
        },
    )


class RiskTrial(Trial):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.batch = Basket()

    def _build(self, ts, bars, allowed):
        new = self.batch.left == 0
        row = self.daily.loc[ts]
        picks = self.entries.get(ts, [])
        if picks and not math.isfinite(row.spread):
            raise ValueError("missing style history")
        gate = self.variant not in {"style", "all", "all2"} or row.spread > 0
        codes = self.batch.next(picks, allowed, gate, self._circuit_flat)
        if not codes:
            return {}, []
        w = size(self.variant, len(codes), row.vol)
        return dict.fromkeys(codes, w), [
            self._blank(
                ts,
                "watch",
                "entry" if new else "carry",
                symbol=s,
                triggered=True,
                selected=True,
                rank=i,
                weight=w,
            )
            for i, s in enumerate(codes, 1)
        ]


def run(y, out):
    a = index_series(INDEX)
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
        raise ValueError("cache mismatch")
    entries = (
        ev[[eligible("dual", r.market, r.stage) for r in ev.itertuples()]]
        .groupby("date")
        .symbol.agg(list)
        .to_dict()
    )
    daily = None

    def factory(**kw):
        nonlocal daily
        t = RiskTrial(**kw)
        if (
            not t._benchmark.index.equals(raw.index)
            or t.params.gross_exposure != 1
            or t.params.position_mode != "equal"
        ):
            raise ValueError("baseline changed")
        if daily is None:
            daily = indicators(t._benchmark, a.loc[raw.index])
            daily["candidates"] = [entries.get(d, []) for d in raw.index]
            (out / y).mkdir(parents=True, exist_ok=False)
            daily.to_csv(out / y / "style.csv")
        t.daily, t.entries = daily, entries
        return t

    run_family(y, out, NAMES, factory, cost_cases=costs)
    for f in ["positions.csv", "trades.csv", "equity_curve.csv"]:
        if (out / y / "dual" / f).read_bytes() != (
            ROOT / "results/pb_exits" / y / "dual" / f
        ).read_bytes():
            raise ValueError("control mismatch " + f)
    print(y, "control matched", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=SEGMENTS)
    parser.add_argument("--out", type=Path, required=True)
    a = parser.parse_args()
    run(a.year, a.out)
