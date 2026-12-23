"""Audit defense decisions, marked holdings, capital restarts and absolute/relative concentration."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import core_concentration, core_split, defense_concentration, defense_half
from scripts import defense_states
from scripts import defense_market
from scripts.ai_ma60_study import (
    attribution_for,
    audit_account,
    read,
    period,
    net,
    paired_blocks,
)
from scripts.core_split_study import basket_audit, market_audit
from scripts.core_defense import (
    CASES,
    CONTROL,
    CAP,
    CONFIRM,
    PROTECT,
    OLD,
    scenarios,
    label,
    verify,
)
from scripts.rebound_joint_study import compare_accounts

YEARS = ("2026", "2023", "2020", "2016")
NEW = CASES[len(CONTROL) :]


def same(a, b):
    return np.allclose(a, b, atol=1e-9, rtol=0)


def check_targets(name, d, f, picks):
    """Rebuild scaling from uncapped budgets and check each post-risk signal date."""
    if (
        not d.index.equals(f.index)
        or not d.index.is_unique
        or not picks.index.isin(d.index).all()
    ):
        raise ValueError("decision calendar")
    if (
        not d.limit.isin([0, 0.25, 0.50, 0.75, 1]).all()
        or not d.raw.between(0, 1 + 1e-9).all()
        or not d.adjusted.between(0, d.raw + 1e-9).all()
    ):
        raise ValueError("invalid risk or exposure")
    w = d.raw.copy()
    if name == "steprisk":
        prev = d.raw.where(d.limit.ne(0), 0).shift(fill_value=0)
        w = w - (w - prev).clip(lower=0) / 2
    if name in CONFIRM:
        w = w * f.confirm
    if name in PROTECT:
        w = w * f.protect
    if name in CAP or name in ("cashrisk", "supportrisk"):
        # The investable count limits redistribution. A qualifying subset may only shrink.
        if (d.adjusted > w + 1e-9).any():
            raise ValueError("excess budget")
    elif not same(w, d.adjusted):
        raise ValueError("wrong budget")
    if (
        name in CAP
        and (picks.weight > 0.08 * d.limit.reindex(picks.index) + 1e-9).any()
    ):
        raise ValueError("single stock cap")
    total = picks.groupby(level=0).weight.sum().reindex(f.index, fill_value=0)
    if not same(total, d.adjusted * d.limit):
        raise ValueError("target signal mismatch")


def filters(base, folder, s, series):
    f = read(base / "filters.csv")
    inputs = read(base / "inputs.csv")
    g = inputs[inputs.name == "corerisk"].gate
    if (
        not f.index.equals(s.index)
        or not f.gate.equals(g)
        or not same(f.breadth, s.breadth)
        or not f.pool.equals(s.n)
    ):
        raise ValueError("inconsistent defense inputs")
    z = series.core
    ma = z.rolling(20).mean()
    positive = (ma > ma.shift(5)) & (
        z.diff(20) > 0.25 * z.diff().abs().rolling(20).sum()
    )
    ok = (g == 1) | ((z > ma).loc[g.index] & (g.gt(0) | positive.loc[g.index]))
    if not f.protect.equals(ok):
        raise ValueError("recovery regime mismatch")
    c = read(base / "composition.csv")
    names = c[c.proxy == "core"].loc[s.index].members.str.split()
    quotes = pd.read_parquet(
        Path("data") / folder / "bars.parquet",
        columns=["trade_date", "symbol", "adj_close"],
        filters=[("symbol", "in", sorted(set(names.explode())))],
    )
    quotes.trade_date = pd.to_datetime(quotes.trade_date)
    levels = quotes.pivot(
        index="trade_date", columns="symbol", values="adj_close"
    ).reindex(series.index)
    gap = levels - levels.rolling(20).mean()
    for t, syms in names.items():
        delta = gap.loc[t, syms]
        if (
            delta.isna().any()
            or len(delta) != f.at[t, "count"]
            or not delta.gt(1e-10).sum()
            <= round(len(delta) * f.at[t, "top"])
            <= delta.ge(-1e-10).sum()
            or not np.isclose(
                f.at[t, "top"] * len(delta), round(f.at[t, "top"] * len(delta))
            )
        ):
            raise ValueError(("wrong top basket breadth", t))
    if not same(f.confirm, 0.5 * f.top.ge(0.5) + 0.5 * s.breadth.ge(0.5)):
        raise ValueError("breadth confirmation mismatch")
    chains = read(base / "chains.csv")
    if (
        not chains.index.unique().equals(f.index)
        or not same(chains.groupby(level=0).chain.nunique(), s.groups)
        or chains.reset_index().duplicated(["date", "chain"]).any()
        or not chains.above.between(0, chains.n).all()
        or not same(
            chains.eligible_breadth,
            (chains.above / chains.n.clip(lower=1)).where(chains.n.ge(5), 0),
        )
    ):
        raise ValueError("chain count mismatch")
    return f, chains.reset_index().set_index(["date", "chain"]).eligible_breadth


def decisions(base, f, eligible, y, cap):
    raw = read(base / "decisions.csv")
    if set(raw.label) != {
        label(n, k, stress) for k, stress in scenarios(y) for n in NEW
    }:
        raise ValueError("incomplete decisions")
    for k, stress in scenarios(y):
        dates = f.index[k:]
        daily = {}
        for n in NEW:
            key = label(n, k, stress)
            d = raw[raw.label == key]
            daily[n] = d
            log = read(base / key / "signals.csv")
            picks = log[log.selected]
            check_targets(n, d, f.iloc[k:], picks)
            if (
                not dates[d.limit.eq(0)].equals(log[log.kind.eq("flat")].index)
                or not same(d.raw, daily["caprisk"].raw)
                or (d.raw > cap.iloc[k:] + 1e-9).any()
            ):
                raise ValueError(("risk or raw budget mismatch", key))
            if n == "supportrisk":
                ix = pd.MultiIndex.from_arrays([picks.index, picks.theme])
                if not eligible.reindex(ix).ge(0.5).all():
                    raise ValueError(("unsupported chain label", key))
        if not same(daily["caprisk"].adjusted, daily["cashrisk"].adjusted) or not same(
            daily["caprisk"].adjusted * f.confirm.iloc[k:] * f.protect.iloc[k:],
            daily["allguardrisk"].adjusted,
        ):
            raise ValueError("unmatched cap or composite")


def accounts_study(base, y, folder, days, offset, s, caps):
    stats, annual = [], {}
    for k, stress in scenarios(y):
        accounts = {}
        for n in CASES:
            path = base / label(n, k, stress)
            info, r, pnl = audit_account(
                path,
                folder,
                days,
                offset,
                s.gate,
                caps[n if n in CONTROL else "corerisk"],
                k,
                0.0015 if stress else 0.00075,
            )
            info.update(name=n, k=k, stress=stress)
            accounts[n] = (info, r, pnl)
            if k == 0 and not stress:
                annual[n] = r.groupby(r.index.year).apply(net)
        if k == 116:
            # Exclude idle pre-July cash from all reported restart metrics.
            diagnostics = pd.DataFrame([row for row, _, _ in accounts.values()])
            diagnostics[
                ["name", "net", "dd", "ledger_error", "triggers", "repeats", "longest"]
            ].to_csv(base / "july_audit.csv", index=False)
            continue
        ref, c, _ = accounts["corerisk"]
        for row, r, _ in accounts.values():
            row["core_pp"] = row["net"] - ref["net"]
            row["core_dd"] = row["dd"] - ref["dd"]
            rel = (1 + r) / (1 + c) - 1
            row["core_ex3"] = net(rel.drop(rel.nlargest(3).index))
            row["core_lo"], row["core_hi"] = np.percentile(
                paired_blocks(r, c), [2.5, 97.5]
            )
        stats.extend(compare_accounts(accounts, s.gate))
    table = pd.DataFrame(stats)
    table.to_csv(base / "comparison.csv", index=False)
    pd.DataFrame(annual).to_csv(base / "annual.csv")
    return table[table.k.eq(0) & ~table.stress].set_index("name")


def check_half(root):
    base = root / "2026"
    old = defense_half.study(OLD / "2026", core_split.CASES, root / "previous_half")
    half = defense_half.study(base, CASES, base)
    for key in CONTROL:
        pd.testing.assert_frame_equal(
            old[old.name == key].reset_index(drop=True),
            half[half.name == key].reset_index(drop=True),
        )
    cold = half[half.k == 116].set_index("name")
    audit = pd.read_csv(base / "july_audit.csv", index_col="name")
    if (
        not cold.index.equals(audit.index)
        or not same(cold.net_pct, audit.net)
        or not same(cold.dd_pct, audit.dd)
    ):
        raise ValueError("restart mismatch")


def study(root, y):
    base = root / y
    folder, days, offset = period(y)
    s = read(base / "state.csv")
    if not s.index.equals(days[offset:]):
        raise ValueError("wrong segment dates")
    verify(base, y)
    x, series = basket_audit(base, folder, s, days)
    caps = market_audit(base, x, series, s)
    f, eligible = filters(base, folder, s, series)
    decisions(base, f, eligible, y, caps["corerisk"])
    standard = accounts_study(base, y, folder, days, offset, s, caps)
    defense_states.study(base, CASES)
    attribution_for(base, folder, days, offset, CASES)
    for key in ("symbol", "industry", "liquidity", "date"):
        grouped = pd.read_csv(base / (key + "_pnl.csv"))
        if not same(grouped[list(CASES)].sum(), standard.net):
            raise ValueError(("attribution", key))
    conc = core_concentration.study(base, CASES)
    for n in CONTROL:
        pairs = conc[conc.control == n].set_index("name")
        for field, stat in [("ex3_pct", "_ex3"), ("delta_pp", "_pp")]:
            if not same(pairs[field], standard[n.removesuffix("risk") + stat]):
                raise ValueError("relative mismatch")
    profile = defense_concentration.study(base, CASES).set_index("name")
    if not same(profile.net_pct, standard.net) or not same(
        profile.mean_exposure_pct, standard.exposure
    ):
        raise ValueError("profit or exposure mismatch")
    if y == "2026":
        check_half(root)
        defense_states.cash_check(base)
    print(y, "audited", len(CASES) * len(list(scenarios(y))), flush=True)
    print(
        standard[
            ["net", "dd", "sharpe", "exposure", "core_pp", "smooth_pp", "joint_pp"]
        ]
        .round(3)
        .to_string(),
        flush=True,
    )


def summer_dates(dates, year):
    if not dates.is_unique or not dates.is_monotonic_increasing:
        raise ValueError("invalid summer calendar")
    return defense_market.summer(dates, year, defense_market.LENGTH)


def summers(root):
    """Hold the date convention fixed, including all carry-in positions."""
    rows = []
    for year in range(2023, 2027):
        base = root / ("2026" if year == 2026 else "2023")
        ix = summer_dates(read(base / "state.csv").index, year)
        for n in CASES:
            info, _ = defense_market.account(base / (n + "_0"), ix)
            rows.append(dict(year=year, name=n, start=ix[0], end=ix[-1], **info))
    frame = pd.DataFrame(rows)
    half = pd.read_csv(root / "2026" / "half_summary.csv")
    actual = frame[frame.year == 2026].set_index("name")
    ref = half[half.k == 0].set_index("name")
    if not actual.index.equals(ref.index) or not same(
        actual[["net", "dd", "exposure", "held"]],
        ref[["net_pct", "dd_pct", "avg_exposure_pct", "held_days"]],
    ):
        raise ValueError("half-year account drift")
    frame.to_csv(root / "summer_accounts.csv", index=False)


def summarize(root):
    tables = []
    for y in YEARS:
        frame = pd.read_csv(root / y / "comparison.csv")
        keys = [(n, k, s) for k, s in scenarios(y) if k != 116 for n in CASES]
        if list(zip(frame.name, frame.k, frame.stress)) != keys:
            raise ValueError(("incomplete comparison", y))
        tables.append(frame.assign(period=y))
    summary = pd.concat(tables, ignore_index=True)
    summers(root)
    summary.to_csv(root / "summary.csv", encoding="utf-8-sig", index=False)
    print(len(summary), "comparisons")


if __name__ == "__main__":
    for key in sys.argv[2:]:
        if key == "--summary":
            summarize(Path(sys.argv[1]))
        else:
            study(Path(sys.argv[1]), key)
