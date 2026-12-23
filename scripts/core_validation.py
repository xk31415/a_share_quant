"""Cross-sectional diagnostic and combined tables for the core study."""

import sys
from pathlib import Path
import numpy as np
import pandas as pd

from scripts.ai_budget_study import read
from scripts.core_split import CASES, CONTROL, SOURCES, restarts, scenarios

NAMES = {
    "jointrisk": "原版",
    "smoothrisk": "连续化",
    "corerisk": "前50等权",
    "bufferrisk": "排名缓冲",
    "balancedrisk": "产业链轮选",
    "directionrisk": "仅换方向",
    "volrisk": "仅换两处波动率",
    "sizerisk": "仅换定仓波动率",
    "scorerisk": "换方向和归一化",
    "normrisk": "仅换归一化波动率",
    "dirsizerisk": "换方向和定仓波动率",
}
PERIODS = {
    "2026": "2026 至 12-11",
    "2023": "2023–2025",
    "2020": "2020–2022",
    "2016": "2016–2019",
}


def peers(tape, count):
    """Extract the equally weighted return outside a nested equal-weight basket."""
    prices = tape[["core", "equal"]]
    if (
        not tape.index.equals(count.index)
        or len(tape) < 2
        or not tape.index.is_monotonic_increasing
        or not tape.index.is_unique
        or not prices.gt(0).all().all()
        or not np.isfinite(prices).all().all()
        or not count.gt(0).all()
        or not tape.n.ge(count).all()
        or not np.isfinite(tape.n).all()
        or not count.mod(1).eq(0).all()
        or not tape.n.mod(1).eq(0).all()
    ):
        raise ValueError("invalid complement data")
    full = tape.n.shift()
    active = count.shift()
    r = prices.pct_change(fill_method=None)
    remainder = full * r.equal - active * r.core
    if remainder[full == active].abs().gt(1e-8).any():
        raise ValueError("nonzero return for empty complement")
    answer = (remainder / (full - active).where(full > active)).iloc[1:]
    if not np.isfinite(answer.dropna()).all() or answer.dropna().le(-1).any():
        raise ValueError("bad peer returns")
    return answer


def forecasts(ai, alt, other):
    if (
        not ai.index.equals(alt.index)
        or not ai.index[1:].equals(other.index)
        or not ai.index.is_unique
        or not ai.index.is_monotonic_increasing
        or not ai.isin([0, 0.5, 1.0]).all()
        or not alt.isin([0, 0.5, 1.0]).all()
        or not np.isfinite(other.dropna()).all()
    ):
        raise ValueError("unaligned peer diagnostic")
    signal = (alt - ai).shift().iloc[1:]
    higher = other[signal > 0].dropna()
    lower = other[signal < 0].dropna()
    return dict(
        higher=len(higher),
        lower=len(lower),
        higher_pct=higher.mean() * 100,
        lower_pct=lower.mean() * 100,
        matched=int(higher.gt(0).sum() + lower.lt(0).sum()),
        empty=int(other.isna().sum()),
        difference_pct=100 * (higher.mean() - lower.mean()),
    )


def alignment(difference, target, exposure):
    """Compare raw gate differences with T targets and T+1 portfolio differences."""
    if (
        not difference.index.equals(target.index)
        or not difference.index.equals(exposure.index)
        or not difference.index.is_unique
        or not difference.index.is_monotonic_increasing
        or not all(
            v.between(-1 - 1e-9, 1 + 1e-9).all() for v in (difference, target, exposure)
        )
    ):
        raise ValueError("unaligned gate and exposure")
    direction = np.sign(difference.iloc[:-1].to_numpy())
    keep = direction != 0
    result = dict(disagree=int(keep.sum()))
    for key, values in (("target", target.iloc[:-1]), ("held", exposure.iloc[1:])):
        signed = (direction * values.to_numpy())[keep]
        result[key + "_opposite"] = int((signed < -1e-10).sum())
        result[key + "_equal"] = int((abs(signed) <= 1e-10).sum())
    return result


def peer_study(base):
    old = read(Path("results/tech_regime") / base.name / "baskets.csv")
    state = read(base / "state.csv")
    components = read(base / "composition.csv")
    market = read(base / "inputs.csv")

    def account(n):
        p = base / (n + "_0")
        log = read(p / "signals.csv")
        return tuple(
            t.groupby(level=0).weight.sum().reindex(state.index, fill_value=0)
            for t in (log[log.selected], read(p / "positions.csv"))
        )

    base_target, base_held = account("smoothrisk")
    frames = []
    for name in ("corerisk", "bufferrisk", "balancedrisk"):
        proxy = SOURCES[name][0]
        b = components[components.proxy == proxy]
        if (
            not old.index.equals(b.index)
            or not np.array_equal(b.pool, old.n)
            or (
                name == "corerisk"
                and not np.allclose(b.level, old.core, rtol=0, atol=1e-10)
            )
        ):
            raise ValueError("different parent basket")
        outside = peers(old.assign(core=b.level), b.n).loc[state.index[1:]]
        gate = market[market.name == name].gate
        target, held = account(name)
        frames.append(
            dict(
                name=name,
                **forecasts(state.gate, gate, outside),
                **alignment(gate - state.gate, target - base_target, held - base_held),
            )
        )
    result = pd.DataFrame(frames)
    result.to_csv(base / "peers.csv", index=False)
    return result


def summarize(root):
    rows, starts = [], []
    for y, title in PERIODS.items():
        base = root / y
        d = read(base / "state.csv").index
        raw = pd.read_csv(base / "comparison.csv")
        expected = [
            (name, k, stress)
            for k, stress in scenarios(y, d)
            if k <= 4
            for name in CASES
        ]
        if list(zip(raw.name, raw.k, raw.stress)) != expected:
            raise ValueError("incomplete comparison table")
        raw["区间"] = title
        raw["情景"] = np.select(
            [raw.stress, raw.k.eq(4)], ["滑点翻倍", "延后4日"], default="常规"
        )
        raw["方案"] = raw.name.map(NAMES)
        for col in CONTROL:
            key = col.removesuffix("risk")
            for _, test in raw.groupby(["k", "stress"]):
                if not np.allclose(
                    test.net - test.loc[test.name.eq(col), "net"].item(),
                    test[key + "_pp"],
                    atol=1e-8,
                    rtol=0,
                ):
                    raise ValueError("unmatched controls")
        rows.append(raw)
        if restarts(y, d):
            fresh = pd.read_csv(base / "restart.csv", dtype={"cut": str})
            expected = [
                (name, k, cut)
                for k, cut in {0: y, **restarts(y, d)}.items()
                for name in CASES
            ]
            if list(zip(fresh.name, fresh.k, fresh.cut)) != expected:
                raise ValueError("incomplete cold starts")
            fresh["方案"] = fresh.name.map(NAMES)
            for col in CONTROL:
                fresh[col + "_pp"] = fresh.net - fresh.cut.map(
                    fresh[fresh.name == col].set_index("cut").net
                )
            starts.append(fresh)
    table = pd.concat(rows)
    detail = dict(
        name="代码",
        net="净收益(%)",
        dd="最大回撤(%)",
        core_pp="较前50等权(百分点)",
        smooth_pp="较连续化(百分点)",
        joint_pp="较原版(百分点)",
        sharpe="夏普",
        turn="年化单边换手(倍)",
        exposure="平均仓位(%)",
        held="持仓日",
        triggers="熔断次数",
        costs_yuan="费用及滑点(元)",
        core_lo="较前50年化差下界(百分点)",
        core_hi="较前50年化差上界(百分点)",
        smooth_lo="较连续化年化差下界(百分点)",
        smooth_hi="较连续化年化差上界(百分点)",
        joint_lo="较原版年化差下界(百分点)",
        joint_hi="较原版年化差上界(百分点)",
    )
    report = table[["区间", "情景", "方案", *detail]].rename(columns=detail)
    intervals = dict(
        name="代码",
        first="首个收益日",
        last="末个收益日",
        days="交易日数",
        net="净收益(%)",
        dd="最大回撤(%)",
        corerisk_pp="较前50等权(百分点)",
        smoothrisk_pp="较连续化(百分点)",
        jointrisk_pp="较原版(百分点)",
    )
    rest = pd.concat(starts)[["方案", *intervals]].rename(columns=intervals)
    for fname, data in [("summary", report), ("fresh", rest)]:
        if data.isna().any().any():
            raise ValueError("incomplete export")
        data.to_csv(
            root / (fname + ".csv"),
            index=False,
            encoding="utf-8-sig",
            float_format="%.8f",
        )
        print(fname, len(data))


if __name__ == "__main__":
    root = Path(sys.argv[1])
    for y in sys.argv[2:]:
        if y == "--summary":
            summarize(root)
        else:
            print(y, peer_study(root / y).round(4).to_string(index=False))
