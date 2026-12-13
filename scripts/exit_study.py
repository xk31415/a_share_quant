"""Post-trade attribution, isolated from signal generation."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import pandas as pd

from scripts.audit_hype_trials import compare_groups
from scripts.pb_exits import LABELS, NAMES, ROOT, SEGMENTS
from scripts.pb_study import spells


def cash_flow(side, shares, price, k, value, held, adj):
    if side == "buy":
        return -shares * price
    if side != "sell" or not 0 < shares <= held or not adj > 0:
        raise ValueError("invalid sale")
    return value * shares / held * price * k / adj


def missed(opens, signal, exit_day):
    if exit_day - signal not in (1, 2):
        raise ValueError("not an early exit")
    if signal + 4 >= len(opens):
        return None
    a, b = opens[exit_day + 1], opens[signal + 4]
    return b / a - 1 if a > 0 and b > 0 else None


def prior_marks(bars):
    # A blocked sale may span sessions with no bar. Match the frozen valuation.
    bars = bars.sort_values(["symbol", "trade_date"]).copy()
    bars["previous"] = bars.groupby("symbol").adj_close.shift()
    return bars


def ledger(p, year, *, folder=None, offset=59):
    eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    nxt = dict(zip(eq.index, eq.index[1:]))

    def read(file):
        return pd.read_csv(p / file, dtype={"symbol": str}, parse_dates=["trade_date"])

    log = read("signals.csv")
    pos = read("positions.csv")
    trades = read("trades.csv")
    holdings = defaultdict(dict)
    targets = {
        (nxt[r.trade_date], r.symbol): r.theme
        for r in log[log.selected].itertuples()
        if r.trade_date in nxt
    }
    for r in pos.itertuples():
        holdings[r.trade_date][r.symbol] = (r.weight * eq[r.trade_date], r.shares)
    fills = defaultdict(list)
    for r in trades[trades.shares > 0].itertuples():
        fills[r.trade_date].append(r)
    bars = pd.read_parquet(
        ROOT / "data" / (folder or SEGMENTS[year][0]) / "bars.parquet",
        columns=["trade_date", "symbol", "open", "close", "adj_close", "is_suspended"],
        filters=[("symbol", "in", pos.symbol.unique().tolist())],
    )
    bars["trade_date"] = pd.to_datetime(bars.trade_date)
    bars = prior_marks(bars)
    wanted = {(d, s) for d in eq.index for s in holdings[d]} | {
        (nxt[d], s) for d in nxt for s in holdings[d]
    }
    prices = {
        (r.trade_date, r.symbol): r
        for r in bars.itertuples()
        if (r.trade_date, r.symbol) in wanted
    }
    rows = []
    source = {}
    for prev, d in list(nxt.items())[offset:]:
        prior = holdings[prev]
        current = holdings[d]
        changes = defaultdict(float)
        for f in fills[d]:
            s = f.symbol
            value, held = prior.get(s, (0.0, 0))
            r = prices[d, s]
            adj = r.previous if held else 0.0
            changes[s] += (
                cash_flow(
                    f.direction,
                    f.shares,
                    f.price,
                    r.adj_close / r.close,
                    value,
                    held,
                    adj,
                )
                - f.cost
            )
        if not changes.keys() <= prior.keys() | current.keys():
            raise ValueError("unmapped fill")
        total = 0.0
        for s in sorted(prior.keys() | current.keys()):
            if s not in prior:
                source[s] = targets[d, s]
            pnl = current.get(s, (0, 0))[0] - prior.get(s, (0, 0))[0] + changes[s]
            rows.append((d, s, source[s], pnl))
            total += pnl
        if not abs(total - (eq[d] - eq[prev])) < 1e-5:
            raise ValueError((p, d, total, eq[d] - eq[prev]))
    result = pd.DataFrame(rows, columns=["date", "symbol", "theme", "pnl"])
    result.to_csv(p / "source_pnl.csv", index=False)
    days, opened = spells(pos, eq.index[offset:])
    exits = log[log.kind == "exit"]
    owned = {(d, s) for d, v in holdings.items() for s in v}
    sold = {
        (r.trade_date, r.symbol)
        for r in trades.itertuples()
        if r.shares > 0 and r.direction == "sell"
    }
    live = [
        (r.trade_date, r.symbol)
        for r in exits.itertuples()
        if r.trade_date in nxt and (r.trade_date, r.symbol) in owned
    ]
    after = []
    if live:
        bars["mark"] = (bars.open * bars.adj_close / bars.close).where(
            ~bars.is_suspended
            & (bars.close > 0)
            & (bars.open > 0)
            & (bars.adj_close > 0)
        )
        opens = bars.pivot(index="trade_date", columns="symbol", values="mark").reindex(
            eq.index
        )
        entries = log[log.reason == "entry"]
        for d, s in live:
            if (nxt[d], s) not in sold or (nxt[d], s) in owned:
                continue
            t = entries.loc[
                (entries.symbol == s) & (entries.trade_date < d), "trade_date"
            ].max()
            v = missed(opens[s].to_numpy(), eq.index.get_loc(t), eq.index.get_loc(d))
            if v is not None:
                after.append(v)
    audit = pd.read_csv(p / "return_audit.csv", index_col=0, parse_dates=True)
    if not audit.index.equals(eq.index[offset + 1 :]):
        raise ValueError("misaligned returns")
    rt = audit.ret
    stats = {
        "开批数": log.loc[log.reason == "entry", "trade_date"].nunique(),
        "断路日": log.loc[log.kind == "flat", "trade_date"].nunique(),
        "卖后有效数": len(after),
        "卖后至原到期均值%": pd.Series(after, dtype=float).mean() * 100,
        "卖后上涨占比%": pd.Series(after, dtype=float).gt(0).mean() * 100,
        "完整持仓段": len(days),
        "期末未平": opened,
        "平均持有日": days.mean(),
        "提前退出信号": len(exits),
        "持仓且有次日": len(live),
        "次日卖出": sum((nxt[d], s) in sold for d, s in live),
        "次日清仓": sum((nxt[d], s) not in owned for d, s in live),
        "最高三日置零年化%": (
            (1 + rt.mask(rt.index.isin(rt.nlargest(3).index), 0)).prod()
            ** (252 / len(rt))
            - 1
        )
        * 100,
    }
    pnl = audit[["night", "day", "fees", "slip"]].mul(
        eq.shift().reindex(rt.index), axis=0
    )
    pnl["net"] = eq.diff().reindex(rt.index)
    pnl["start"] = eq.shift().reindex(rt.index)
    pnl["weight"] = (
        pos.groupby("trade_date").weight.sum().reindex(rt.index, fill_value=0)
    )
    if ((pnl.night + pnl.day - pnl.fees - pnl.slip - pnl.net).abs() > 1e-5).any():
        raise ValueError("intraday mismatch")
    return result, stats, pnl


def main(root, out):
    compare_groups(root, out / "exit_results.csv", NAMES, LABELS)
    themes = {}
    for f in sorted((ROOT / "data/zz_ths_20261020").glob("20??-??-??.json")):
        for r in json.loads(f.read_text(encoding="utf8"))["data"]["items"]:
            themes["THS" + r["plate_code"]] = r["plate_name"]
    years, details, checks, styles = [], [], [], []
    for y, (folder, _, _) in SEGMENTS.items():
        index = (
            pd.read_csv(
                ROOT / "data" / folder / "benchmark.csv",
                dtype={"symbol": str},
                parse_dates=["trade_date"],
            )
            .pivot(index="trade_date", columns="symbol", values="close")
            .sort_index()
            .pct_change(fill_method=None)
        )
        for name, label in zip(NAMES, LABELS):
            data, stats, pnl = ledger(root / y / name, y)
            group = {"段": y, "策略": label}
            checks.append({**group, **stats})
            for yr, x in pnl.groupby(pnl.index.year):
                start = x.start.iloc[0]
                years.append(
                    {
                        **group,
                        "年度": yr,
                        "起始": x.index[0].date(),
                        "截止": x.index[-1].date(),
                        "净收益%": x.net.sum() * 100 / start,
                        "中证1000%": ((1 + index["000852"].loc[x.index]).prod() - 1)
                        * 100,
                        "隔夜pp": x.night.sum() * 100 / start,
                        "盘中pp": x.day.sum() * 100 / start,
                        "摩擦pp": (x.fees + x.slip).sum() * 100 / start,
                        "平均仓位%": x.weight.mean() * 100,
                        "净损益元": x.net.sum(),
                    }
                )
            for field in ("theme", "symbol"):
                for code, g in data.groupby(field):
                    details.append(
                        {
                            **group,
                            "类别": field,
                            "代码": code,
                            "题材名": themes[code] if field == "theme" else "",
                            "损益元": g.pnl.sum(),
                            "贡献pp": g.pnl.sum() / 10000,
                            "涉及日期": g.date.nunique(),
                        }
                    )
            for kind, other in [("指数涨跌", None), ("大小盘", "000300")]:
                if other and other not in index:
                    continue
                diff = index["000852"].loc[pnl.index]
                if other:
                    diff = diff - index[other].loc[pnl.index]
                if diff.isna().any():
                    raise ValueError("incomplete index")
                for positive, x in pnl.groupby(diff > 0):
                    styles.append(
                        {
                            **group,
                            "维度": kind,
                            "中证1000高于对照": positive,
                            "交易日": len(x),
                            "平均仓位%": x.weight.mean() * 100,
                            "损益元": x.net.sum(),
                            "贡献pp": x.net.sum() / 10000,
                        }
                    )
    for filename, rows in [
        ("exit_years", years),
        ("exit_sources", details),
        ("exit_checks", checks),
        ("exit_styles", styles),
    ]:
        pd.DataFrame(rows).to_csv(
            out / (filename + ".csv"),
            encoding="utf-8-sig",
            float_format="%.6f",
            index=False,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.root, args.output)
