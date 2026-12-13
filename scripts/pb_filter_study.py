"""Ex-post study only. The strategy never reads forward returns."""

import argparse
import ast
from pathlib import Path

import pandas as pd

from scripts.audit_hype_trials import compare_groups
from scripts.pb_filters import LABELS, NAMES, ROOT, SEGMENTS
from scripts.pb_study import open_returns, spells


def daily_means(events):
    g = events.groupby("date").ret
    r = g.mean().where(g.size() == g.count())
    return r


def paired(events, passed):
    gap = (daily_means(events[passed]) - daily_means(events[~passed])).dropna()
    return {"同日数量": len(gap), "同日差pp": gap.mean() * 100}


def grouped(events):
    r = daily_means(events)
    v = r.dropna()
    return {
        "股票次数": len(events),
        "有效日": len(v),
        "缺失日": int(r.isna().sum()),
        "均值%": v.mean() * 100,
        "中位数%": v.median() * 100,
        "正收益占比%": v.gt(0).mean() * 100,
    }


def masks(e):
    good = e.stage.isin(["start", "expand"])
    positive = e.market.ne("down")
    return [e.strong.notna(), positive, good, e.strong, good & positive & e.strong]


def examine(root, y):
    e = pd.read_csv(
        root / y / "events.csv", dtype={"symbol": str}, parse_dates=["date"]
    )
    raw = pd.read_csv(
        ROOT / "results/pb_timing" / y / "raw_picks.csv", index_col=0, parse_dates=True
    )
    expected = raw[raw.gate].pullback.map(ast.literal_eval).explode().dropna()
    if list(zip(e.date, e.symbol)) != list(expected.items()):
        raise ValueError("lost candidates")
    if e.isna().any().any() or e.duplicated(["date", "symbol"]).any():
        raise ValueError("invalid selection")
    prices = pd.read_parquet(
        ROOT / "data" / SEGMENTS[y][0] / "bars.parquet",
        columns=["trade_date", "symbol", "open", "close", "adj_close", "is_suspended"],
        filters=[("symbol", "in", e.symbol.unique().tolist())],
    )
    prices["mark"] = (prices.open * prices.adj_close / prices.close).where(
        ~prices.is_suspended
        & (prices.open > 0)
        & (prices.close > 0)
        & (prices.adj_close > 0)
    )
    prices["trade_date"] = pd.to_datetime(prices.trade_date)
    marks = prices.pivot(index="trade_date", columns="symbol", values="mark").reindex(
        raw.index
    )
    ret = open_returns(marks, 3)
    e["ret"] = [ret.loc[d, s] for d, s in zip(e.date, e.symbol)]
    groups = {"全部": e.strong.notna()}
    for val, label in zip(["up", "range", "down"], ["上涨", "震荡", "下跌"]):
        groups[label] = e.market.eq(val)
    for val, label in zip(
        ["start", "expand", "crowded", "fade"], ["启动", "扩散", "拥挤", "降温"]
    ):
        groups[label] = e.stage.eq(val)
    for label, mask in [
        ("相对强", e.relative >= 0),
        ("明显缩量", e.ratio <= 0.8),
        ("前日上涨", e["first"]),
        ("个股质量", e.strong),
        ("阶段", masks(e)[2]),
        ("叠加", masks(e)[4]),
    ]:
        groups[label + "通过"] = mask
        groups[label + "未通过"] = ~mask
    for k, mask in groups.items():
        pair = (
            paired(e, mask) if k.endswith("通过") and not k.endswith("未通过") else {}
        )
        yield {"段": y, "组": k, **grouped(e[mask]), **pair}


def audit_batches(folder, calendar, eligible):
    log = pd.read_csv(
        folder / "signals.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
    )
    flat = set(log[log.kind == "flat"].trade_date)
    targets = log[log.selected].groupby("trade_date").symbol.agg(list).to_dict()
    last = []
    until = -1
    entries = 0
    for i, d in enumerate(calendar):
        codes = targets.get(d, [])
        if d in flat:
            if codes:
                raise ValueError("circuit violation")
            until = -1
        elif i <= until:
            if not set(codes) <= set(last):
                raise ValueError("unauthorized refill")
        else:
            if codes != eligible.get(d, []):
                raise ValueError(f"{folder} {d}: wrong entry")
            if codes:
                entries += 1
                until = i + 2
        last = codes
    return entries, len(flat)


def diagnose(root, y):
    e = pd.read_csv(
        root / y / "events.csv", dtype={"symbol": str}, parse_dates=["date"]
    )
    for name, label, mask in zip(NAMES, LABELS, masks(e)):
        p = root / y / name
        eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
        candidates = e[mask].groupby("date").symbol.agg(list).to_dict()
        entries, circuit = audit_batches(p, eq.index, candidates)
        ret = eq.iloc[59:].pct_change().dropna()
        pos = pd.read_csv(
            p / "positions.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
        )
        duration, unfinished = spells(pos, eq.index[59:])
        weight = pos.weight.sum() / len(ret)
        if name == "both":
            base, reference = ret, weight
        if not ret.index.equals(base.index) or weight <= 0 or reference <= 0:
            raise ValueError("invalid comparison")
        common = min(weight, reference)

        def annual(r):
            return ((1 + r).prod() ** (252 / len(r)) - 1) * 100

        yield {
            "段": y,
            "策略": label,
            "候选日": len(candidates),
            "开批数": entries,
            "断路日": circuit,
            "完整持仓段": len(duration),
            "期末未平": unfinished,
            "平均持有日": duration.mean(),
            "共同仓位%": common * 100,
            "等仓年化差pp": annual(ret * common / weight)
            - annual(base * common / reference),
            "最佳三天置零年化%": annual(
                ret.mask(ret.index.isin(ret.nlargest(3).index), 0)
            ),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    a = parser.parse_args()
    for filename, func in [("filter_events", examine), ("filter_checks", diagnose)]:
        pd.DataFrame([v for y in SEGMENTS for v in func(a.root, y)]).to_csv(
            a.output / (filename + ".csv"),
            encoding="utf-8-sig",
            index=False,
            float_format="%.6f",
        )
    compare_groups(a.root, a.output / "filter_results.csv", NAMES, LABELS)
