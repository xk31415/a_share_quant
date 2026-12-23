"""Audit index construction, regime calls, actual holdings, budget and account ledgers."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import rebound_churn, rebound_events, tech_budget_audit
from scripts.ai_ma60_study import (
    attribution_for,
    audit_account,
    read,
    period,
    indices,
    net,
)
from scripts.rebound_joint_study import paired_effect, compare_accounts
from scripts.tech_regime import (
    BASKETS,
    CASES,
    FILTER,
    PROXY,
    scenarios,
)


def check_proxy(a, aux, breadth, market):
    """Vectorized verification independent of the rolling trading functions."""
    idx = breadth.index
    if (
        not idx.equals(market.index)
        or not idx.equals(a.index[-len(idx) :])
        or not a.index.equals(aux.index)
        or len(a) < 60 + len(idx)
    ):
        raise ValueError("proxy calendar")
    if (
        not np.isfinite(a).all()
        or not a.gt(0).all()
        or not breadth.between(0, 1).all()
        or market.isna().any().any()
    ):
        raise ValueError("incomplete proxy")
    short = a.rolling(20).mean()
    slow = a.rolling(60).mean()
    aux_ok = ((aux > aux.rolling(60).mean()) & aux.rolling(61).count().eq(61)).any(
        axis=1
    )
    strong = ((a > short) & (short > slow) & aux_ok).loc[idx] & breadth.ge(0.5)
    gate = (a > slow).loc[idx].astype(float) * 0.5 + strong.astype(float) * 0.5
    r = a.pct_change(fill_method=None)
    v = r.rolling(20).std() * np.sqrt(252)
    u = (v * np.sqrt(20 / 252)).clip(lower=0.01)
    size = (
        0.5
        + (
            0.5 * (a / slow - 1)
            + 0.25 * (a / short - 1)
            + 0.25 * (short / short.shift(5) - 1)
        )
        / u
    ).loc[idx] + 0.125 * (2 * breadth - 1)
    distance = a.diff().abs().rolling(20).sum()
    er = (a.diff(20).abs() / distance.mask(distance.eq(0), 1)).loc[idx]
    modes = np.select(
        [er.le(0.25), a.diff(20).loc[idx].gt(0)], ["range", "up"], default="down"
    )
    fresh = (a > a.shift().rolling(5).max()) & (
        r.shift().rolling(5).std() <= r.shift().rolling(20).std()
    )
    tests = {
        "vol": v.loc[idx],
        "size": size.clip(0, 1),
        "er": er,
        "gate": gate,
        "breakout": fresh.loc[idx],
        "above": a.gt(a.rolling(10).mean()).loc[idx],
    }
    for key, values in tests.items():
        if not np.allclose(values, market[key], atol=1e-9, rtol=0):
            raise ValueError(
                (
                    "bad proxy value",
                    key,
                    market.index[~np.isclose(values, market[key], atol=1e-9, rtol=0)][
                        :3
                    ],
                )
            )
    if not np.array_equal(modes, market["mode"]):
        raise ValueError("bad regime")


def audit_indices(base, x, s):
    m = read(base / "regimes.csv")
    series = read(base / "baskets.csv")
    expected = x.index[-(len(s) + 60) :]
    if (
        not series.index.equals(expected)
        or not series.n.gt(0).all()
        or not series.missing.between(0, series.n.shift().fillna(0)).all()
    ):
        raise ValueError("invalid index coverage")
    if not series[list(BASKETS)].iloc[0].eq(1).all() or set(m.proxy) != {
        "ai",
        *BASKETS,
    }:
        raise ValueError("base level or proxy mismatch")
    x = x.loc[expected]
    frames, summary = {}, []
    for key in ("ai", *BASKETS):
        a = x.ai if key == "ai" else series[key]
        market = m[m.proxy == key]
        check_proxy(a, x[["growth", "star"]], s.breadth, market)
        frames[key] = market
        valid = s.index[:-1]
        gap = (a / a.rolling(20).mean() - 1).loc[valid]
        path = a.loc[s.index]
        summary.append(
            dict(
                proxy=key,
                net=net(path.pct_change().iloc[1:]),
                dd=100 * (path / path.cummax() - 1).min(),
                corr=gap.corr(s.breadth.loc[valid]),
                different=int(gap.gt(0).ne(s.breadth.loc[valid].ge(0.5)).sum()),
                off=int(market.gate.iloc[:-1].eq(0).sum()),
                strong=int(market.gate.iloc[:-1].eq(1).sum()),
                conflicts=int((market.gate.ne(0) & s.gate.eq(0)).iloc[:-1].sum()),
            )
        )
    if not frames["ai"].gate.equals(s.gate):
        raise ValueError("original market mismatch")
    pd.DataFrame(summary).to_csv(base / "index_summary.csv", index=False)
    return frames


def upper_bound(name, m):
    if name == "jointrisk":
        return m.gate
    cap = m.gate.clip(lower=0.5).mask(m.gate.ne(1) & m["size"].eq(0), 0.0)
    if name in FILTER:
        reject = m["mode"].eq("down") | (m["mode"].eq("range") & ~m.above)
        cap = cap.mask(m.gate.eq(0) & reject, 0.0)
    return cap


def breakdown(base, s, market):
    rows = []
    common = market["ai"]
    weak = s.gate.eq(0)
    for name in CASES:
        p = base / (name + "_0")
        log = read(p / "signals.csv")
        target = (
            log[log.selected]
            .groupby(level=0)
            .weight.sum()
            .reindex(s.index, fill_value=0)
        )
        actual = (
            read(p / "positions.csv")
            .groupby(level=0)
            .weight.sum()
            .reindex(s.index[1:], fill_value=0)
        )
        pnl = read(p / "equity_curve.csv").equity.loc[s.index].diff().iloc[1:]
        own = market[PROXY.get(name, "ai")].gate
        conditions = {
            "ai_weak": weak,
            "proxy_on_ai_off": own.gt(0) & weak,
            "proxy_off_ai_on": own.eq(0) & ~weak,
        }
        for regime in ("up", "range", "down"):
            conditions["ai_weak_" + regime] = weak & common["mode"].eq(regime)
        for scope, condition in conditions.items():
            rows.append(
                dict(
                    name=name,
                    scope=scope,
                    **paired_effect(condition, target, actual, pnl),
                )
            )
    pd.DataFrame(rows).to_csv(base / "exposure.csv", index=False)


def attempts(gate, equity, held):
    """Number fresh entries in the same 930713 weak spell, marking open risk at its boundary."""
    d = gate.index
    if (
        not len(d)
        or not d.equals(equity.index)
        or not d.equals(held.index)
        or not d.is_unique
        or not d.is_monotonic_increasing
        or d.hasnans
        or not gate.isin([0, 0.5, 1]).all()
        or not np.isfinite(equity).all()
        or not equity.gt(0).all()
        or not pd.api.types.is_bool_dtype(held)
        or held.isna().any()
        or held.iloc[0]
    ):
        raise ValueError("invalid attempt calendar or account")
    weak = gate.eq(0).to_numpy()
    active = held.to_numpy()
    rows = []
    for i in range(len(d) - 1):
        if not weak[i]:
            continue
        if i == 0 or not weak[i - 1]:
            start, count = d[i], 0
        if active[i] or not active[i + 1]:
            continue
        count += 1
        j = i + 1
        while j < len(d) - 1 and active[j] and weak[j]:
            j += 1
        reason = "flat" if not active[j] else "recovery" if not weak[j] else "end"
        rows.append(
            (
                start,
                count,
                d[i],
                d[i + 1],
                d[j],
                reason,
                equity.iloc[j] - equity.iloc[i],
            )
        )
    return pd.DataFrame(
        rows, columns="spell number signal entry last reason pnl".split()
    )


def attempt_study(base):
    gate = read(base / "state.csv").gate
    events = pd.read_csv(base / "early_entries.csv", parse_dates=["entry"])
    rows = []
    for n in CASES:
        p = base / (n + "_0")
        eq = read(p / "equity_curve.csv").equity.loc[gate.index]
        held = pd.Series(
            gate.index.isin(read(p / "positions.csv").index), index=gate.index
        )
        book = attempts(gate, eq, held)
        if list(book.entry) != list(events.loc[events.name == n, "entry"]):
            raise ValueError(("entry mismatch", n))
        if len(book):
            rows.append(book.assign(name=n))
    if not rows:
        raise ValueError("no weak-market entries")
    pd.concat(rows, ignore_index=True).to_csv(base / "attempts.csv", index=False)


def summarize(root):
    labels = [
        "原版",
        "连续化",
        "趋势过滤",
        "试错预算",
        "全池等权",
        "成交额加权",
        "成交额前50等权",
        "趋势＋预算",
        "全池等权＋趋势＋预算",
    ]
    names = dict(zip(CASES, labels, strict=True))
    periods = {
        "2026": "2026 至 12-11",
        "2023": "2023–2025",
        "2020": "2020–2022",
        "2016": "2016–2019",
    }
    rows = []
    for y, period_name in periods.items():
        frame = pd.read_csv(root / y / "comparison.csv")
        expected = [(n, k, stress) for k, stress in scenarios(y) for n in CASES]
        if list(zip(frame.name, frame.k, frame.stress)) != expected:
            raise ValueError(("incomplete scenarios", y))
        frame["区间"] = period_name
        frame["情景"] = np.select(
            [frame.stress, frame.k.eq(4)], ["双倍滑点", "延后4日"], default="常规"
        )
        frame["方案"] = frame.name.map(names)
        rows.append(frame)
    fields = dict(
        name="代码",
        net="净收益(%)",
        dd="最大回撤(%)",
        smooth_pp="相对连续化(百分点)",
        joint_pp="相对原版(百分点)",
        sharpe="夏普",
        turn="年化换手(倍)",
        exposure="平均仓位(%)",
        held="持仓日",
        triggers="熔断次数",
        costs_yuan="费用及滑点(元)",
        smooth_lo="相对连续化年化差下界(百分点)",
        smooth_hi="相对连续化年化差上界(百分点)",
        joint_lo="相对原版年化差下界(百分点)",
        joint_hi="相对原版年化差上界(百分点)",
    )
    pd.concat(rows)[["区间", "情景", "方案", *fields]].rename(columns=fields).to_csv(
        root / "summary.csv", encoding="utf-8-sig", index=False, float_format="%.6f"
    )


def study(root, y):
    base = root / y
    folder, days, offset = period(y)
    s = read(base / "state.csv")
    if not s.index.equals(days[offset:]):
        raise ValueError("calendar mismatch")
    x = indices(days)
    market = audit_indices(base, x, s)
    tech_budget_audit.study(base)
    stats, annual = [], {}
    for k, stress in scenarios(y):
        accounts = {}
        for n in CASES:
            label = f"{n}_{k}" + ("_slip" if stress else "")
            m = market[PROXY.get(n, "ai")]
            row, r, pnl = audit_account(
                base / label,
                folder,
                days,
                offset,
                s.gate,
                upper_bound(n, m),
                k,
                0.0015 if stress else 0.00075,
            )
            row.update(name=n, k=k, stress=stress)
            accounts[n] = (row, r, pnl)
            if k == 0 and not stress:
                annual[n] = r.groupby(r.index.year).apply(net)
        stats.extend(compare_accounts(accounts, s.gate))
    table = pd.DataFrame(stats)
    table.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    rebound_events.study(base, CASES)
    attempt_study(base)
    rebound_churn.account_churn(base, s, market["ai"].er, CASES)
    breakdown(base, s, market)
    attribution_for(base, folder, days, offset, CASES)
    for key in ("symbol", "industry", "liquidity", "date"):
        vals = pd.read_csv(base / (key + "_pnl.csv"))
        for n in CASES:
            net0 = table[(table.name == n) & table.k.eq(0) & ~table.stress].iloc[0].net
            if abs(vals[n].sum() - net0) > 1e-8:
                raise ValueError(("attribution", n, key))
    print(y, "audited", len(stats), "max error", table.ledger_error.max())
    print(
        table.iloc[: len(CASES)][
            ["name", "net", "dd", "turn", "triggers", "smooth_pp", "joint_pp"]
        ]
        .round(3)
        .to_string(index=False),
        flush=True,
    )


if __name__ == "__main__":
    for year in sys.argv[2:]:
        if year == "--summary":
            summarize(Path(sys.argv[1]))
        else:
            study(Path(sys.argv[1]), year)
