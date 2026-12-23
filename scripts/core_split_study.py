"""Post-trade validation for the factorial experiment. Never used for selection."""

import sys
from itertools import permutations
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import core_concentration, rebound_churn, rebound_events
from scripts.ai_ma60_study import (
    attribution_for,
    audit_account,
    read,
    period,
    indices,
    net,
    paired_blocks,
)
from scripts.core_split import (
    BASKETS,
    SOURCES,
    CASES,
    CONTROL,
    label,
    restarts,
    scenarios,
    verify,
)
from scripts.rebound_joint_study import compare_accounts


def contributions(values):
    """Average incremental effects over the six paths from smoothrisk to corerisk."""
    mapping = {v: k for k, v in SOURCES.items() if set(v) <= {"ai", "core"}}
    if (
        len(mapping) != 8
        or not set(mapping.values()).issubset(values)
        or not all(np.isfinite(values[n]) for n in mapping.values())
    ):
        raise ValueError("incomplete factorial")
    effect = np.zeros(3)
    for order in permutations(range(3)):
        inputs = ["ai"] * 3
        previous = values[mapping[tuple(inputs)]]
        for j in order:
            inputs[j] = "core"
            current = values[mapping[tuple(inputs)]]
            effect[j] += (current - previous) / 6
            previous = current
    if abs(effect.sum() - (values["corerisk"] - values["smoothrisk"])) > 1e-8:
        raise ValueError("unallocated effect")
    return dict(zip(("direction", "normalize", "sizing"), effect))


def fresh(eq, shift, cut):
    """One independent capital reset. End the observation at year end or data cutoff."""
    if not (
        0 <= shift < len(eq) - 1
        and eq.iloc[: shift + 1].eq(1e6).all()
        and eq.index[shift + 1].strftime("%Y-%m").startswith(cut)
        and eq.index.is_unique
        and eq.index.is_monotonic_increasing
        and np.isfinite(eq).all()
        and eq.gt(0).all()
    ):
        raise ValueError("wrong restart")
    year = int(cut[:4])
    end = eq.index.searchsorted(pd.Timestamp(year + 1, 1, 1))
    nav = eq.iloc[shift:end]
    return dict(
        cut=cut,
        first=nav.index[1],
        last=nav.index[-1],
        days=len(nav) - 1,
        net=100 * (nav.iloc[-1] / nav.iloc[0] - 1),
        dd=100 * (nav / nav.cummax() - 1).min(),
    )


def verify_members(frame, marks):
    if (
        not frame.index.equals(marks.index)
        or not marks.columns.is_unique
        or not frame.index.is_unique
        or not frame.index.is_monotonic_increasing
    ):
        raise ValueError("membership calendar")
    last = set()
    previous = None
    level = 1.0
    for row in frame.itertuples():
        names = row.members.split()
        keys = set(names)
        if not len(keys) == len(names) == row.n == min(50, row.pool) or not keys:
            raise ValueError("index name count")
        today = marks.loc[row.Index]
        if previous is not None:
            missing = today.reindex(previous.index).isna()
            # Only yesterday's names affect today's close. Missing marks contribute zero.
            r = today.reindex(previous.index) / previous - 1
            level *= 1 + r.fillna(0).sum() / len(previous)
            if (
                row.missing != missing.sum()
                or abs(
                    row.replacement - (1 - len(last & keys) / max(len(last), len(keys)))
                )
                > 1e-10
            ):
                raise ValueError("stale member or turnover mismatch")
        elif row.missing or pd.notna(row.replacement):
            raise ValueError("invalid opening basket")
        previous = today.reindex(names)
        if (
            not previous.gt(0).all()
            or not np.isfinite(previous).all()
            or not np.isclose(level, row.level, atol=1e-10, rtol=0)
        ):
            raise ValueError(("price mismatch", row.Index))
        last = keys


def basket_audit(base, folder, state, days):
    series = read(base / "baskets.csv")
    members = read(base / "composition.csv")
    x = indices(days).loc[series.index]
    if not series.index.equals(days[-len(state) - 60 :]) or set(members.proxy) != set(
        BASKETS
    ):
        raise ValueError("missing series")
    tickers = set(" ".join(members.members).split())
    df = pd.read_parquet(
        Path("data") / folder / "bars.parquet",
        columns=["trade_date", "symbol", "adj_close"],
        filters=[("symbol", "in", sorted(tickers))],
    )
    df["trade_date"] = pd.to_datetime(df.trade_date)
    marks = df.pivot(index="trade_date", columns="symbol", values="adj_close").reindex(
        series.index
    )
    summary = []
    core = members[members.proxy == "core"].members.str.split().apply(set)
    chain_cols = members.columns[members.columns.get_loc("members") + 1 :]
    if not len(chain_cols):
        raise ValueError("missing point in time chain weights")
    for key in BASKETS:
        b = members[members.proxy == key]
        verify_members(b, marks)
        chains = b[chain_cols].fillna(0)
        if (
            not np.allclose(chains.sum(axis=1), 1)
            or (chains < 0).any().any()
            or not np.allclose(chains.max(axis=1), b.largest)
            or not np.allclose(chains.pow(2).sum(axis=1), b.hhi)
            or not np.array_equal(
                b.common, [len(z & set(s.split())) for z, s in zip(core, b.members)]
            )
            or not np.allclose(series[key], b.level)
        ):
            raise ValueError("chain exposure, member overlap or level mismatch")
        valid = b.loc[state.index[:-1]]
        path = series[key].loc[state.index]
        summary.append(
            dict(
                proxy=key,
                net=net(path.pct_change().iloc[1:]),
                dd=100 * (path / path.cummax() - 1).min(),
                replacement=100 * valid.replacement.mean(),
                largest=100 * valid.largest.mean(),
                hhi=valid.hhi.mean(),
                overlap=100 * (valid.common / valid.n).mean(),
                missing=int(b.loc[state.index[1:]].missing.sum()),
                short=int(valid.n.lt(50).sum()),
                vol=100 * path.pct_change().std() * np.sqrt(252),
            )
        )
    pd.DataFrame(summary).to_csv(base / "basket_summary.csv", index=False)
    return x, series


def market_audit(base, x, series, s):
    a = series.assign(ai=x.ai)
    aux = x[["growth", "star"]]
    aux_on = ((aux > aux.rolling(60).mean()) & aux.rolling(61).count().eq(61)).any(
        axis=1
    )
    raw = read(base / "inputs.csv")
    if set(raw.name) != set(SOURCES) or not s.breadth.between(0, 1).all():
        raise ValueError("invalid sources")
    v = a.pct_change(fill_method=None).rolling(20).std() * np.sqrt(252)
    m20 = a.rolling(20).mean()
    m60 = a.rolling(60).mean()
    levels = (
        0.5 * (a / m60 - 1) + 0.25 * (a / m20 - 1) + 0.25 * (m20 / m20.shift(5) - 1)
    )
    caps = {"jointrisk": s.gate}
    for name, (d, n, p) in SOURCES.items():
        on = a[d] > m60[d]
        strong = (a[d] > m20[d]) & (m20[d] > m60[d]) & aux_on
        gate = 0.5 * on.loc[s.index] + 0.5 * (strong.loc[s.index] & s.breadth.ge(0.5))
        unit = (v[n] * np.sqrt(20 / 252)).clip(lower=0.01)
        size = (
            0.5 + (levels[d] / unit).loc[s.index] + 0.125 * (2 * s.breadth - 1)
        ).clip(0, 1)
        vol = v[p].loc[s.index]
        m = raw[raw.name == name]
        if not m.index.equals(s.index) or (
            d == "ai" and not np.array_equal(gate, s.gate)
        ):
            raise ValueError("calendar or original gate drift")
        for k, val in [("gate", gate), ("size", size), ("vol", vol)]:
            if not np.allclose(val, m[k], atol=1e-9, rtol=0):
                raise ValueError(("mixed signal", name, k))
        caps[name] = (0.5 * size * (0.15 / vol.clip(lower=0.01)).clip(upper=1)).where(
            gate.ne(1), (0.35 / vol.clip(lower=0.01)).clip(upper=1)
        )
    return caps


def account_study(base, y, folder, days, offset, s, caps):
    stats, annual, reset, factors = [], {}, [], []
    cuts = restarts(y, s.index)
    for k, stress in scenarios(y, s.index):
        accounts = {}
        for n in CASES:
            path = base / label(n, k, stress)
            row, r, pnl = audit_account(
                path,
                folder,
                days,
                offset,
                s.gate,
                caps[n],
                k,
                0.0015 if stress else 0.00075,
            )
            row.update(name=n, k=k, stress=stress)
            accounts[n] = (row, r, pnl)
            if k == 0 and not stress:
                annual[n] = r.groupby(r.index.year).apply(net)
            if k in cuts or (k == 0 and not stress and y in ("2026", "2023")):
                eq = read(path / "equity_curve.csv").equity.loc[s.index]
                reset.append(
                    dict(
                        name=n,
                        k=k,
                        **fresh(eq, k, cuts.get(k, y)),
                        ledger_error=row["ledger_error"],
                        triggers=row["triggers"],
                        repeats=row["repeats"],
                        longest=row["longest"],
                    )
                )
        if k in cuts:
            continue
        reference, control, _ = accounts["corerisk"]
        for name, (row, r, _) in accounts.items():
            row["core_pp"] = row["net"] - reference["net"]
            row["core_dd"] = row["dd"] - reference["dd"]
            rel = (1 + r) / (1 + control) - 1
            row["core_ex3"] = net(rel.drop(rel.nlargest(3).index))
            row["core_lo"], row["core_hi"] = np.percentile(
                paired_blocks(r, control), [2.5, 97.5]
            )
        stats.extend(compare_accounts(accounts, s.gate))
        for field in ("net", "dd", "exposure", "turn", "costs_yuan", "triggers"):
            data = {n: row[field] for n, (row, _, _) in accounts.items()}
            factors.append(
                dict(
                    k=k,
                    stress=stress,
                    metric=field,
                    total=data["corerisk"] - data["smoothrisk"],
                    **contributions(data),
                )
            )
    table = pd.DataFrame(stats)
    table.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    pd.DataFrame(factors).to_csv(base / "effects.csv", index=False)
    if reset:
        fresh_table = pd.DataFrame(reset)
        # Ledger diagnostics for a January 2024 start also include its continuation through 2025.
        fresh_table.rename(
            columns={
                key: "account_" + key for key in ("triggers", "repeats", "longest")
            },
            inplace=True,
        )
        fresh_table.to_csv(base / "restart.csv", index=False)
    return table


def study(root, y):
    base = root / y
    folder, days, offset = period(y)
    s = read(base / "state.csv")
    if not s.index.equals(days[offset:]):
        raise ValueError("wrong segment dates")
    labels = ["full"] + [
        label(n, k, stress) for k, stress in scenarios(y, s.index) for n in CASES
    ]
    verify(base, y, labels)
    x, series = basket_audit(base, folder, s, days)
    caps = market_audit(base, x, series, s)
    table = account_study(base, y, folder, days, offset, s, caps)
    rebound_events.study(base, CASES)
    distance = x.ai.diff().abs().rolling(20).sum()
    eff = (x.ai.diff(20).abs() / distance.mask(distance.eq(0), 1)).loc[s.index]
    if not eff.between(0, 1 + 1e-10).all():
        raise ValueError("bad efficiency series")
    rebound_churn.account_churn(base, s, eff, CASES)
    attribution_for(base, folder, days, offset, CASES)
    standard = table[table.k.eq(0) & ~table.stress].set_index("name")
    for key in ("symbol", "industry", "liquidity", "date"):
        grouped = pd.read_csv(base / (key + "_pnl.csv"))
        if not np.allclose(grouped[list(CASES)].sum(), standard.net, rtol=0, atol=1e-8):
            raise ValueError(("attribution", key))
    conc = core_concentration.study(base, CASES)
    for n in CONTROL:
        pairs = conc[conc.control == n].set_index("name")
        for field, stat in [("ex3_pct", "_ex3"), ("delta_pp", "_pp")]:
            if not np.allclose(
                pairs[field], standard[n.removesuffix("risk") + stat], rtol=0, atol=1e-8
            ):
                raise ValueError("relative mismatch")
    print(y, "audited", len(labels) - 1, flush=True)
    print(
        standard[
            [
                "net",
                "dd",
                "sharpe",
                "turn",
                "triggers",
                "core_pp",
                "smooth_pp",
                "joint_pp",
            ]
        ]
        .round(3)
        .to_string(),
        flush=True,
    )


if __name__ == "__main__":
    for y in sys.argv[2:]:
        study(Path(sys.argv[1]), y)
