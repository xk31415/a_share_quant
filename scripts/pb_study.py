"""Ex-post event diagnostics. This module never supplies inputs to strategy code."""

import argparse
import ast
from pathlib import Path

import pandas as pd

from scripts.audit_hype_trials import compare_groups
from scripts.compare_hype import ROOT, SEGMENTS

HORIZONS = (1, 3, 5, 10)


def forward(daily, h):
    result = 1 + daily.shift(-1)
    for i in range(2, h + 1):
        result = result * (1 + daily.shift(-i))
    return result - 1


def open_returns(prices, h):
    return prices.shift(-1 - h) / prices.shift(-1) - 1


def gate_gap(values, gate):
    """Pass minus fail, in pp. Bartlett HAC on calendar-time influence scores."""
    if not values.index.equals(gate.index) or gate.isna().any():
        raise ValueError("gate dates")
    a = values.where(gate)
    b = values.where(~gate)
    if min(a.count(), b.count()) < 2:
        raise ValueError("insufficient events")
    z = (
        (a - a.mean()).fillna(0) / a.count() - (b - b.mean()).fillna(0) / b.count()
    ).to_numpy()
    variance = z @ z + 2 * sum((1 - k / 11) * (z[k:] @ z[:-k]) for k in range(1, 11))
    gap = (a.mean() - b.mean()) * 100
    half = 196 * variance**0.5
    return gap, gap - half, gap + half


def summarize(year, group, h, values, **extras):
    good = values.dropna()
    if good.empty:
        raise ValueError((year, group, h, "empty sample"))
    return {
        "段": year,
        "分组": group,
        "交易日": h,
        "有效天数": len(good),
        "未计天数": len(values) - len(good),
        "均值%": good.mean() * 100,
        "中位数%": good.median() * 100,
        "正收益占比%": (good > 0).mean() * 100,
        **extras,
    }


def peer_gap(future, onset, hot, good):
    return future.where(onset).mean(axis=1) - future.where(~hot & good).mean(axis=1)


def themes(year, dates, reference):
    f = ROOT / "results" / ("EXP-20261213-" + reference) / "signal_log.csv"
    log = pd.read_csv(
        f,
        usecols=[
            "trade_date",
            "kind",
            "theme",
            "triggered",
            "theme_return",
            "n_with_return",
            "n_limit_unknown",
            "benchmark_return",
        ],
        parse_dates=["trade_date"],
    )
    if not pd.DatetimeIndex(log.trade_date.unique()).equals(dates):
        raise ValueError("theme dates")
    log = log[log.kind == "theme"]

    def wide(key):
        return log.pivot(index="trade_date", columns="theme", values=key).reindex(dates)

    hot = wide("triggered").eq(True)
    onset = hot & ~hot.shift(1, fill_value=False)
    daily = wide("theme_return")
    good = (wide("n_with_return") >= 3) & (wide("n_limit_unknown") == 0)
    bench = log.groupby("trade_date").benchmark_return.first().reindex(dates)
    for h in HORIZONS:
        future = forward(daily, h)
        gap = peer_gap(future, onset, hot, good)
        ret = future.where(onset)
        active = onset.any(axis=1)
        values = ret.mean(axis=1)[active]
        again = hot.shift(-h).where(ret.notna()).mean(axis=1)
        excess = values - forward(bench, h).reindex(values.index)
        yield summarize(
            year,
            "热点首日",
            h,
            values,
            有效题材次数=int(ret.count().sum()),
            未计题材次数=int(onset.sum().sum() - ret.count().sum()),
            同期超额=excess.mean() * 100,
            较非热点pp=gap.mean() * 100,
            非热点对照天数=gap.count(),
            再次触发率=again.mean() * 100,
        )


def event_study(root, year):
    folder, _, reference = SEGMENTS[year]
    raw = pd.read_csv(root / year / "raw_picks.csv", index_col=0, parse_dates=True)
    dates = raw.index
    yield from themes(year, dates, reference)
    picks = (
        raw.pullback.map(ast.literal_eval)
        .explode()
        .dropna()
        .rename("symbol")
        .rename_axis("trade_date")
        .reset_index()
    )
    if picks.duplicated().any():
        raise ValueError("duplicate pick")
    prices = pd.read_parquet(
        ROOT / "data" / folder / "bars.parquet",
        columns=["trade_date", "symbol", "open", "adj_close", "close", "is_suspended"],
        filters=[("symbol", "in", picks.symbol.unique().tolist())],
    )
    prices["trade_date"] = pd.to_datetime(prices.trade_date)
    prices["mark"] = (prices.open * prices.adj_close / prices.close).where(
        ~prices.is_suspended
        & (prices.open > 0)
        & (prices.close > 0)
        & (prices.adj_close > 0)
    )
    opens = prices.pivot(index="trade_date", columns="symbol", values="mark").reindex(
        dates
    )
    mask = (
        picks.assign(chosen=True)
        .pivot(index="trade_date", columns="symbol", values="chosen")
        .reindex(dates)
        .eq(True)
    )
    if not mask.columns.isin(opens.columns).all():
        raise ValueError("missing symbols")
    active = mask.any(axis=1)
    if raw.loc[active, "gate"].dtype != bool:
        raise ValueError("bad gate")
    for h in HORIZONS:
        r = open_returns(opens[mask.columns], h).where(mask)
        # Require complete baskets, including every selection on a multi-name day.
        vals = r.mean(axis=1).where(r.count(axis=1) == mask.sum(axis=1))
        for name, subset in [
            ("回调全部", active),
            ("情绪通过", active & raw.gate),
            ("情绪未通过", active & ~raw.gate),
        ]:
            extra = {}
            if name == "情绪通过":
                gap, lo, hi = gate_gap(vals.where(active), raw.gate)
                extra = {"通过减未通过pp": gap, "下限pp": lo, "上限pp": hi}
            yield summarize(year, name, h, vals[subset], **extra)
        if h == 3:
            for label, key, cut in [
                ("上涨占比", "breadth", 0.5),
                ("晋级率", "promotion", 0.2),
                ("炸板率", "broken", 0.3),
            ]:
                passed = raw[key] <= cut if key == "broken" else raw[key] >= cut
                for tag, subset in [("达标", passed), ("未达标", ~passed)]:
                    yield summarize(
                        year, label + tag, h, vals[active & subset & raw[key].notna()]
                    )


def spells(pos, dates):
    """Contiguous end-of-day positions. Exclude right-censored runs."""
    if (
        pos.duplicated(["trade_date", "symbol"]).any()
        or not pos.trade_date.isin(dates).all()
    ):
        raise ValueError("invalid holding dates")
    byday = (
        pos.assign(held=True)
        .pivot(index="trade_date", columns="symbol", values="held")
        .reindex(dates)
        .eq(True)
    )
    lengths = []
    for column in byday.to_numpy().T:
        run = 0
        for held in column:
            if held:
                run += 1
            elif run:
                lengths.append(run)
                run = 0
    return pd.Series(lengths, dtype=int), int(byday.iloc[-1].sum())


def execution(root, year, names, labels):
    for name, label in zip(names, labels):
        folder = root / year / name
        eq = pd.read_csv(folder / "equity_curve.csv", index_col=0).equity.iloc[59:]
        pos = pd.read_csv(folder / "positions.csv", dtype={"symbol": str})
        days, open_count = spells(pos, eq.index)
        w = pos.weight.sum() / (len(eq) - 1)
        ret = eq.pct_change().dropna()
        if name == "pullback":
            base_w = w
            base_ret = ret
        if not ret.index.equals(base_ret.index) or w <= 0 or base_w <= 0:
            raise ValueError("misaligned exposures")
        common = min(w, base_w)

        def diluted(x, exposure, common=common):
            return ((1 + x * common / exposure).prod() ** (252 / len(x)) - 1) * 100

        yield {
            "段": year,
            "策略": label,
            "完整持仓段": len(days),
            "期末未平": open_count,
            "平均持有日": days.mean(),
            "中位持有日": days.median(),
            "恰好三日占比%": (days == 3).mean() * 100,
            "共同仓位%": common * 100,
            "等仓年化%": diluted(ret, w),
            "等仓原回调年化%": diluted(base_ret, base_w),
            "等仓年化差pp": diluted(ret, w) - diluted(base_ret, base_w),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--events-only", action="store_true")
    args = parser.parse_args()
    events = pd.DataFrame([v for y in SEGMENTS for v in event_study(args.root, y)])
    events.to_csv(
        args.output / "pb_events.csv",
        encoding="utf-8-sig",
        index=False,
        float_format="%.6f",
    )
    if not args.events_only:
        names = ["pullback", "hype_watch", "hold3", "timing", "both"]
        labels = ["原回调", "原观察池", "持有三日", "情绪过滤", "组合"]
        compare_groups(args.root, args.output / "pb_timing.csv", names, labels)
        pd.DataFrame(
            [v for y in SEGMENTS for v in execution(args.root, y, names, labels)]
        ).to_csv(
            args.output / "pb_execution.csv",
            encoding="utf-8-sig",
            index=False,
            float_format="%.6f",
        )
