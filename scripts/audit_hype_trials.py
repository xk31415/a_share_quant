"""Reconcile daily P&L and compare matched trading days. Run from repo root."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


def rebuild(p, *, folder=None, offset=59, slippage=0.00075):
    """Mark opening and closing books separately; rebase sale slippage for corporate actions."""
    m = json.loads((p / "metrics.json").read_text(encoding="utf8"))
    ds = (
        folder
        or {
            "2015": "processed_2015_2019",
            "2020": "processed",
            "2025": "processed_2025_2026",
        }[m["start"][:4]]
    )
    eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    pos = pd.read_csv(
        p / "positions.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
    )
    t = pd.read_csv(p / "trades.csv", dtype={"symbol": str}, parse_dates=["trade_date"])
    picks = pd.read_csv(
        p / "signals.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
    )
    selected = picks[picks.selected]
    prevday = dict(zip(eq.index[1:], eq.index))
    picked = set(zip(selected.trade_date, selected.symbol))
    buys = t[t.direction == "buy"]
    if not all((prevday[d], s) in picked for d, s in zip(buys.trade_date, buys.symbol)):
        raise ValueError(f"{p}: buy without prior signal")
    t = t[t.shares > 0]
    prices = pd.read_parquet(
        "data/" + ds + "/bars.parquet",
        columns=["trade_date", "symbol", "open", "close", "adj_close"],
        filters=[("symbol", "in", pos.symbol.unique().tolist())],
    )
    prices["trade_date"] = pd.to_datetime(prices.trade_date)
    prices = prices.sort_values(["symbol", "trade_date"])
    prices["k"] = prices.adj_close / prices.close
    prices["prev"] = prices.groupby("symbol").adj_close.shift()
    prices["night"] = prices.open * prices.k / prices.prev - 1
    prices["intraday"] = 1 - prices.open / prices.close
    prev = pos.copy()
    prev.trade_date = prev.trade_date.map(dict(zip(eq.index, eq.index[1:])))
    night = prev.merge(prices, how="left", on=["symbol", "trade_date"])
    intra = pos.merge(prices, how="left", on=["symbol", "trade_date"])
    n = (
        (night.weight * night.night)
        .groupby(night.trade_date)
        .sum()
        .reindex(eq.index, fill_value=0.0)
    )
    day = (
        (intra.weight * intra.intraday)
        .groupby(intra.trade_date)
        .sum()
        .reindex(eq.index, fill_value=0.0)
        * eq
        / eq.shift()
    )
    fee = (
        t.groupby("trade_date").cost.sum().reindex(eq.index, fill_value=0.0)
        / eq.shift()
    )
    g = t.merge(prices, how="left", on=["symbol", "trade_date"])
    g = g.merge(
        prev[["trade_date", "symbol", "shares", "weight"]].rename(
            columns={"shares": "previous_shares"}
        ),
        how="left",
        on=["trade_date", "symbol"],
    )
    factor = g.weight * g.trade_date.map(eq.shift()) * g.k / g.prev / g.previous_shares
    g["factor"] = factor.where(g.direction == "sell", 1.0)
    if not g.factor.notna().all() or not g.open.notna().all():
        raise ValueError(f"{p}: invalid execution marks")
    purchases = g[g.direction == "buy"]
    if not np.allclose(
        purchases.price, purchases.open * (1 + slippage), rtol=0, atol=1e-10
    ):
        raise ValueError(f"{p}: unexpected fill price")
    slip = ((g.open - g.price).abs() * g.shares * g.factor).groupby(
        g.trade_date
    ).sum().reindex(eq.index, fill_value=0.0) / eq.shift()
    diff = eq.pct_change() - n - day + fee + slip
    if diff.iloc[1:].isna().any() or diff.abs().max() > 1e-10:
        raise ValueError(f"{p}: ledger mismatch {diff.abs().max()}")
    return pd.DataFrame(
        {
            "ret": eq.pct_change(),
            "night": n,
            "day": day,
            "fees": fee,
            "slip": slip,
            "diff": diff,
        }
    ).iloc[offset + 1 :]


def compare(root, report):
    names = ["hype_watch", "early", "pullback", "leader"]
    labels = ["原版", "提前识别", "回调介入", "龙头筛选"]
    compare_groups(root, report, names, labels)


def compare_groups(root, report, names, labels):
    details = []
    for year in ["2015", "2020", "2025"]:
        base = None
        base_ret = None
        for name, label in zip(names, labels):
            p = root / year / name
            audit = rebuild(p)
            m = json.loads((p / "metrics.json").read_text(encoding="utf8"))
            a = m["aligned"]
            eq = pd.read_csv(p / "equity_curve.csv", index_col=0).equity.iloc[59:]
            ret = eq.pct_change().dropna()
            pos = pd.read_csv(p / "positions.csv")
            weight = (
                pos.groupby("trade_date")
                .weight.sum()
                .reindex(ret.index, fill_value=0.0)
            )
            audit.index = audit.index.strftime("%Y-%m-%d")
            if (
                abs((eq.iloc[-1] / eq.iloc[0]) ** (252 / len(ret)) - 1 - a["annual"])
                > 1e-10
                or not ret.index.equals(audit.index)
                or not np.allclose(ret, audit.ret)
            ):
                raise ValueError(f"{p}: return mismatch")
            audit.to_csv(p / "return_audit.csv")
            if name == names[0]:
                base = a["annual"]
                base_ret = ret
            x = (ret - base_ret).to_numpy()
            mu = x.mean()
            x = x - mu
            # Bartlett HAC estimate for paired daily differences; not a CAGR interval.
            lrv = (
                x @ x + 2 * sum((1 - k / 31) * (x[k:] @ x[:-k]) for k in range(1, 31))
            ) / len(x)
            half = 1.96 * np.sqrt(lrv / len(x))
            gross = (1 + ret + audit.fees + audit.slip).prod() ** (252 / len(ret)) - 1
            details.append(
                {
                    "段": year,
                    "策略": label,
                    "年化": a["annual"] * 100,
                    "同期中证1000": a["benchmark"] * 100,
                    "较原版pp": (a["annual"] - base) * 100,
                    "夏普": a["sharpe"],
                    "最大回撤": a["drawdown"] * 100,
                    "持仓天数": a["held_days"],
                    "平均仓位": weight.mean() * 100,
                    "年换手": a["turnover"],
                    "买入成交": a["buy_fills"],
                    "期末元": m["final_equity"],
                    "固定成交加回成本年化": gross * 100,
                    "隔夜bp": audit.night.mean() * 1e4,
                    "盘中bp": audit.day.mean() * 1e4,
                    "摩擦bp": (audit.fees + audit.slip).mean() * 1e4,
                    "日均对原版bp": mu * 1e4,
                    "下限bp": (mu - half) * 1e4,
                    "上限bp": (mu + half) * 1e4,
                }
            )
    df = pd.DataFrame(details)
    print(df.round(2).to_string(index=False))
    df.to_csv(report, encoding="utf-8-sig", index=False, float_format="%.6f")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    compare(args.root, args.report)
