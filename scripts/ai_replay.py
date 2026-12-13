"""Run the frozen three-day pullback control using continuous past observations."""

from pathlib import Path

import pandas as pd

from scripts.compare_hype import ROOT, run_period
from scripts.dual_risk import costs, indicators
from scripts.risk_holdout import Fresh, H


def period(y):
    folder = "style_20261020/holdout/year" if y == "2026" else "ai_chain/" + y
    dates = pd.DatetimeIndex(
        pd.read_csv(
            ROOT / "data" / folder / "calendar.csv", parse_dates=["trade_date"]
        ).trade_date
    )
    offset = dates.searchsorted(pd.Timestamp(y + "-01-01")) - 1
    if (
        offset < 60
        or dates[-1].strftime("%Y-%m-%d")
        != {
            "2016": "2019-12-31",
            "2020": "2022-12-30",
            "2023": "2025-12-31",
            "2026": "2026-12-11",
        }[y]
    ):
        raise ValueError(y)
    return folder, dates, offset


def replay(y, out):
    folder, dates, offset = period(y)

    def factory(**kw):
        t = Fresh(**kw)
        t.signal_start = dates[offset]
        t.info, t.entries = [], {}
        # Dual uses only the volatility column for validation, no style gate.
        t.daily = indicators(kw["benchmark"], kw["benchmark"])
        return t

    run_period(
        y,
        out,
        ["dual"],
        factory,
        costs,
        folder,
        str(dates[-1].date()),
        None,
        H / "themes.csv",
        offset,
        start=str(dates[0].date()),
    )
    if y == "2026":
        for f in ["equity_curve.csv", "trades.csv", "positions.csv"]:
            if (out / y / "dual" / f).read_bytes() != (
                ROOT / "results/tech_full/2025/dual" / f
            ).read_bytes():
                raise ValueError("control differs " + f)
    print("control verified", y)


if __name__ == "__main__":
    import sys

    for y in sys.argv[2:]:
        replay(y, Path(sys.argv[1]))
