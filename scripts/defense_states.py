"""Prior-close market conditions versus next-session account results."""

import numpy as np
import pandas as pd

from scripts.ai_ma60_study import read


def classify(f, z):
    if (
        len(f) < 2
        or len(z) < len(f) + 20
        or not z.index[-len(f) :].equals(f.index)
        or not z.index.is_unique
        or not z.index.is_monotonic_increasing
        or not np.isfinite(z).all()
        or not z.gt(0).all()
        or not f.gate.isin([0, 0.5, 1]).all()
        or not f.breadth.between(0, 1).all()
        or not f.top.between(0, 1).all()
    ):
        raise ValueError("invalid prior-close inputs")
    a = f.top.ge(0.5)
    b = f.breadth.ge(0.5)
    movement = z.diff(20).loc[f.index]
    threshold = 0.25 * z.diff().abs().rolling(20).sum().loc[f.index]
    up = (movement > threshold) & f.gate.gt(0)
    down = (movement < -threshold) & f.gate.eq(0)
    # The last close has no executable next day.
    return pd.DataFrame(
        dict(
            breadth=np.select(
                [a & b, a, b], ["both", "core_only", "pool_only"], default="neither"
            )[:-1],
            regime=np.select([up, down], ["up", "down"], default="mixed")[:-1],
        ),
        index=f.index[1:],
    )


def decompose(labels, nav, w):
    if (
        not nav.index[1:].equals(labels.index)
        or not w.index.equals(labels.index)
        or not nav.index.is_unique
        or not nav.index.is_monotonic_increasing
        or not (np.isfinite(nav) & nav.gt(0)).all()
        or not w.between(0, 1 + 1e-8).all()
        or labels.isna().any().any()
    ):
        raise ValueError("misaligned next-day attribution")
    pnl = 100 * nav.diff().iloc[1:] / nav.iloc[0]
    result = []
    for column in labels:
        for label, group in labels.groupby(column):
            weight = w.loc[group.index]
            part = pnl.loc[group.index]
            result.append(
                dict(
                    factor=column,
                    state=label,
                    days=len(group),
                    held=weight.gt(0).sum(),
                    exposure_pct=100 * weight.mean(),
                    net_pp=part.sum(),
                    gains_pp=part.clip(lower=0).sum(),
                    losses_pp=part.clip(upper=0).sum(),
                )
            )
    out = pd.DataFrame(result)
    if not np.allclose(
        out.groupby("factor").net_pp.sum(),
        100 * (nav.iloc[-1] / nav.iloc[0] - 1),
        rtol=0,
        atol=1e-9,
    ):
        raise ValueError("unallocated profit")
    return out


def study(base, names):
    f = read(base / "filters.csv")
    labels = classify(f, read(base / "baskets.csv").core)
    result = []
    for n in names:
        path = base / (n + "_0")
        nav = read(path / "equity_curve.csv").equity.loc[f.index]
        w = (
            read(path / "positions.csv")
            .groupby(level=0)
            .weight.sum()
            .reindex(labels.index, fill_value=0.0)
        )
        periods = {"full": 0}
        if base.name == "2026":
            periods.update(first_half=0, second_half=116)
        for key, k in periods.items():
            stop = 116 if key == "first_half" else len(labels)
            part = decompose(
                labels.iloc[k:stop], nav.iloc[k : stop + 1], w.iloc[k:stop]
            )
            result.append(part.assign(name=n, period=key))
    pd.concat(result, ignore_index=True).to_csv(base / "condition_pnl.csv", index=False)


def matched_exposure(r, w, target):
    """Descriptive only. Mix the reference's daily net return with zero-return cash."""
    if (
        not r.index.equals(w.index)
        or not w.index.equals(target.index)
        or not r.index.is_unique
        or not r.index.is_monotonic_increasing
        or not np.isfinite(r).all()
        or not (r > -100).all()
        or not w.between(0, 100 + 1e-8).all()
        or not target.between(0, 100 + 1e-8).all()
        or not 0 < w.mean()
        or target.mean() > w.mean()
    ):
        raise ValueError("invalid cash match")
    scale = target.mean() / w.mean()
    return scale, 100 * ((1 + scale * r / 100).prod() - 1)


def cash_check(base):
    # The ex-post mean exposure must never enter the signal generator.
    daily = pd.read_csv(
        base / "half_days.csv", index_col="trade_date", parse_dates=True
    )
    rows = []
    for k, group in daily.groupby("k"):
        core = group[group.name == "corerisk"]
        for name, acct in group.groupby("name"):
            if acct.exposure_pct.mean() > core.exposure_pct.mean():
                continue  # No leveraged extrapolation for more exposed accounts.
            ratio, scaled = matched_exposure(
                core.ret_pct, core.exposure_pct, acct.exposure_pct
            )
            actual = acct.net_pp.sum()
            rows.append(
                dict(
                    name=name,
                    k=k,
                    scale=ratio,
                    scaled_net_pct=scaled,
                    account_net_pct=actual,
                    gap_pp=actual - scaled,
                )
            )
    out = pd.DataFrame(rows)
    if (
        len(out.loc[out.name == "corerisk"]) != 2
        or not out.loc[out.name == "corerisk", "gap_pp"].abs().lt(1e-9).all()
    ):
        raise ValueError("matched cash reference mismatch")
    out.to_csv(base / "half_cash.csv", index=False)
