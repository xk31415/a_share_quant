"""Calendar-time and episode resampling and independent transaction reconciliation."""

import json
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import tech_year
from scripts.audit_hype_trials import rebuild
from scripts.dual_risk import LABELS, NAMES, SEGMENTS
from scripts.exit_study import ledger
from scripts.risk_holdout import H

R = Path("reports")
COUNT = 5000


def paired_blocks(r, base):
    if not r.index.equals(base.index) or r.isna().any() or base.isna().any():
        raise ValueError("misalignment")
    n = len(r)
    k = 20
    ids = np.random.default_rng(20261213).integers(0, n, (COUNT, (n + k - 1) // k))

    def logs(x):
        z = np.log1p(x.to_numpy())
        a = np.cumsum(np.r_[0, z, z[:k]])
        lens = np.minimum(k, n - np.arange(ids.shape[1]) * k)
        return (a[ids + lens] - a[ids]).sum(axis=1)

    return (np.exp(logs(r) * 252 / n) - np.exp(logs(base) * 252 / n)) * 100


def stats(p, y, label, base, folder, cut):
    m = json.loads((p / "metrics.json").read_text(encoding="utf8"))
    curve = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    offset = curve.index.get_loc(cut) if cut else 59
    eq = curve.iloc[offset:]
    ret = eq.pct_change().dropna()
    if base is None:
        base = ret
    pos = pd.read_csv(
        p / "positions.csv", parse_dates=["trade_date"], dtype={"symbol": str}
    )
    trades = pd.read_csv(p / "trades.csv")
    factor = 2 if p.name in {"dual2", "all2"} else 1
    slip = 0.00075 * factor
    if m["cost_rates"]["slippage_rate"] != slip:
        raise ValueError("slippage")
    t = trades[trades.shares > 0]
    amounts = t.price * t.shares
    fees = (amounts * 0.00025).clip(lower=5) + amounts * 0.0005 * t.direction.eq("sell")
    if not np.allclose(
        t.cost.to_numpy(dtype=float),
        fees.to_numpy(dtype=float) * factor,
        rtol=0,
        atol=1e-7,
    ):
        raise ValueError(f"fees {p}")
    if not pos.empty:
        a = rebuild(p, folder=folder, offset=offset, slippage=slip)
        a.to_csv(p / "return_audit.csv")
        log = pd.read_csv(
            p / "signals.csv", parse_dates=["trade_date"], dtype={"symbol": str}
        )
        entries = (
            log.loc[log.reason == "entry", "trade_date"].drop_duplicates().tolist()
        )
        weights = (
            pos.groupby("trade_date").weight.sum().reindex(ret.index, fill_value=0)
        )
        peak = pos.weight.max()
        if (
            p.name in {"risk", "cap", "all", "all2"}
            and log.weight.max() > 1 / 3 + 1e-10
        ):
            raise ValueError("cap")
    else:
        if not t.empty or not ret.eq(0).all():
            raise ValueError("cash mismatch")
        entries = []
        weights = ret * 0
        peak = 0
    row = {
        "区间": y,
        "版本": label,
        "累计%": (eq.iloc[-1] / eq.iloc[0] - 1) * 100,
        "最大回撤%": (eq / eq.cummax() - 1).min() * 100,
        "平均仓位%": weights.mean() * 100,
        "最大单股收盘权重%": peak * 100,
        "批次": len(entries),
        "持仓日": int((weights > 0).sum()),
        "买入成交": m["aligned"]["buy_fills"],
    }
    if cut is None:
        annual = m["aligned"]["annual"]
        spread = paired_blocks(ret, base)
        if not np.isclose(annual, (1 + ret).prod() ** (252 / len(ret)) - 1):
            raise ValueError("CAGR mismatch")
        batches = [
            np.log1p(ret[(ret.index > d) & (ret.index <= end)]).sum()
            for d, end in pairwise(entries + [ret.index[-1]])
        ]
        if not np.isclose(sum(batches), np.log1p(ret).sum()):
            raise ValueError("batch mismatch")
        sims = (
            np.random.default_rng(20261213)
            .choice(batches, (COUNT, len(batches)))
            .sum(axis=1)
        )
        rolling = eq.pct_change(252, fill_method=None).dropna()
        row.update(
            {
                "年化%": annual * 100,
                "较双滤pp": (annual - ((1 + base).prod() ** (252 / len(base)) - 1))
                * 100,
                "夏普": m["aligned"]["sharpe"],
                "换手倍": m["aligned"]["turnover"],
                "批次重采样正收益%": (sims > 0).mean() * 100,
                "年化差下界pp": np.percentile(spread, 2.5),
                "年化差上界pp": np.percentile(spread, 97.5),
                "滚动252日盈利比例%": rolling.gt(0).mean() * 100,
                "滚动最差%": rolling.min() * 100,
                "最佳三日置零年化%": (
                    (1 + ret.mask(ret.index.isin(ret.nlargest(3).index), 0)).prod()
                    ** (252 / len(ret))
                    - 1
                )
                * 100,
            }
        )
    return row, ret


def ai_pnl(p, offset):
    data, _, _ = ledger(p, "2025", folder=tech_year.PANEL.resolve(), offset=offset)
    ev = pd.read_csv(
        p.parent.parent / "exposure.csv", dtype={"symbol": str}, parse_dates=["date"]
    )
    flags = ev.set_index(["date", "symbol"])
    log = pd.read_csv(
        p / "signals.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
    )
    days = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).index
    nxt = dict(pairwise(days))
    tags = {}
    for r in log[log.selected].itertuples():
        if r.reason == "entry":
            tags[r.symbol] = flags.loc[r.trade_date, r.symbol]
        if r.trade_date in nxt:
            sel = (data.date == nxt[r.trade_date]) & (data.symbol == r.symbol)
            data.loc[sel, "signal"] = tags[r.symbol].name[0].strftime("%Y-%m-%d")
    out = data.sort_values(["symbol", "date"])
    out.signal = out.groupby("symbol").signal.ffill()
    out.signal = pd.to_datetime(out.signal)
    out = out.merge(
        ev,
        left_on=["signal", "symbol"],
        right_on=["date", "symbol"],
        how="left",
        suffixes=("", "_entry"),
        validate="m:1",
    )
    if out.direct_member.isna().any():
        raise ValueError("unmatched entry")
    return out


def main():
    allrows = []
    years = []
    tags = []
    for y in list(SEGMENTS) + ["新增38日", "今年"]:
        names, labels = NAMES, LABELS
        cut = folder = None
        if y == "新增38日":
            root = Path("results/dual_risk_hold/2026")
            cut = "2026-10-20"
            folder = str(H.resolve().relative_to(Path("data").resolve())).replace(
                chr(92), "/"
            )
        elif y == "今年":
            root = Path("results/tech_full/2025")
            cut = tech_year.BEGIN
            names, labels = tech_year.NAMES, tech_year.LABELS
            folder = "style_20261020/holdout/year"
        else:
            root = Path("results/dual_risk") / y
        base = None
        for name, label in zip(names, labels):
            p = root / name
            row, ret = stats(p, y, label, base, folder, cut)
            if base is None:
                base = ret
            if cut is None:
                for yr, g in ret.groupby(ret.index.year):
                    years.append(
                        {
                            "段": y,
                            "年份": yr,
                            "策略": label,
                            "收益%": ((1 + g).prod() - 1) * 100,
                        }
                    )
            if y == "今年" and row["持仓日"]:
                offset = pd.read_csv(
                    p / "equity_curve.csv", index_col=0, parse_dates=True
                ).index.get_loc(cut)
                tx = ai_pnl(p, offset)
                tx.to_csv(p / "ai_pnl.csv", index=False)
                for k in [
                    "direct_trigger",
                    "hardware_trigger",
                    "direct_member",
                    "hardware_member",
                ]:
                    flag = tx[k]
                    tags.append(
                        {
                            "策略": label,
                            "标签": k,
                            "实际入选次数": len(
                                tx[flag].drop_duplicates(["signal", "symbol"])
                            ),
                            "全部次数": len(tx.drop_duplicates(["signal", "symbol"])),
                            "损益元": tx.loc[flag, "pnl"].sum(),
                            "其他损益元": tx.loc[~flag, "pnl"].sum(),
                        }
                    )
            allrows.append(row)
            print(y, label, row["累计%"], flush=True)
    for f, items in [
        ("risk_results", allrows),
        ("risk_years", years),
        ("risk_ai", tags),
    ]:
        pd.DataFrame(items).to_csv(
            R / (f + ".csv"), encoding="utf-8-sig", float_format="%.6f", index=False
        )


if __name__ == "__main__":
    main()
