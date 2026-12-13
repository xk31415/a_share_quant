"""Frozen research comparison. No account or live signal access."""

import argparse
import json
import math
import sys
from collections import deque
from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import itertools

from a_share_quant.backtest.engine import BacktestConfig, BacktestEngine
from a_share_quant.data.loader import LocalFileProvider
from a_share_quant.metrics.performance import (
    annualized_return,
    maximum_drawdown,
    sharpe_ratio,
    summarize,
)
from a_share_quant.portfolio import PortfolioRules
from a_share_quant.strategies.hype_watch import (
    HypeWatchParams,
    HypeWatchStrategy,
    load_theme_map_csv,
)
from a_share_quant.universe import UniverseBuilder, UniverseRules

SEGMENTS = {
    "2015": ("processed_2015_2019", "2019-12-31", "221049-9391"),
    "2020": ("processed", "2024-12-31", "221902-0386"),
    "2025": ("processed_2025_2026", "2026-10-20", "220114-7863"),
}
NAMES = ("hype_watch", "early", "pullback", "leader")


def choose(groups, data, benchmark, yesterday):
    ranked, hot = rank_themes(groups, data, benchmark, yesterday)
    return {k: ranked_picks(v)[0] for k, v in ranked.items()}, hot


def ranked_picks(ranked):
    picks, origin = [], {}
    queues = [(key[-1], deque(q)) for key, q in sorted(ranked)[:3]]
    while any(q for _, q in queues) and len(picks) < 3:
        for theme, q in queues:
            while q and q[0] in picks:
                q.popleft()
            if q and len(picks) < 3:
                sym = q.popleft()
                picks.append(sym)
                origin[sym] = theme
    return picks, origin


def rank_themes(groups, data, benchmark, yesterday):
    """Features: daily return, limit flag, amount, relative amount, 5d return, up days."""
    if benchmark is None or not math.isfinite(benchmark):
        raise ValueError("benchmark unavailable")
    ranked = {name: [] for name in NAMES}
    hot = set()
    for theme, members in groups.items():
        codes = sorted(members.intersection(data))
        if len(codes) < 3 or any(data[s][1] is None for s in codes):
            continue
        valid = [s for s in codes if data[s][0] is not None]
        if len(valid) < 3:
            continue
        ret = sum(data[s][0] for s in valid) / len(valid)
        excess = ret - benchmark
        up = [s for s in codes if data[s][1]]
        if len(up) >= 3 and excess >= 0.01:
            hot.add(theme)
            key = (-len(up), -excess, theme)
            ranked["hype_watch"].append(
                (key, sorted(up, key=lambda s: (-data[s][2], s)))
            )
            leaders = [s for s in up if data[s][5] >= 3 and data[s][4] > 0]
            if leaders:
                best = min(leaders, key=lambda s: (-data[s][4], -data[s][2], s))
                ranked["leader"].append((key, [best]))
        if not (
            excess >= 0.01
            and len(up) < 3
            and theme not in yesterday
            or theme in yesterday
            and -0.03 <= ret < 0
        ):
            continue
        complete = [s for s in valid if data[s][3] > 0]
        if len(complete) < max(3, 0.8 * len(valid)):
            continue
        ratio = sum(data[s][2] for s in complete) / sum(
            data[s][2] / data[s][3] for s in complete
        )
        if theme not in yesterday:
            if ratio < 1.5 or sum(data[s][0] > 0 for s in valid) < 0.6 * len(valid):
                continue
            pool = [
                s
                for s in complete
                if not data[s][1] and data[s][0] > 0 and data[s][3] >= 1.5
            ]
            if pool:
                ranked["early"].append(
                    (
                        (-excess, -ratio, theme),
                        sorted(pool, key=lambda s: (-data[s][3], -data[s][2], s)),
                    )
                )
        elif ratio < 1:
            pool = [
                s
                for s in complete
                if -0.03 <= data[s][0] < 0 and data[s][4] > 0 and data[s][3] < 1
            ]
            if pool:
                ranked["pullback"].append(
                    (
                        (-excess, ratio, theme),
                        sorted(pool, key=lambda s: (-data[s][4], -data[s][2], s)),
                    )
                )
    return ranked, hot


class DailyStatus:
    """Advance last known status only through the requested session."""

    def __init__(self, provider, days):
        self.provider = provider
        self.days = days
        self.by_date = provider.get_status(days[0], days[-1]).groupby("trade_date")
        self.last = {}
        self.index = 0

    def get_calendar(self):
        return self.provider.get_calendar()

    def get_instruments(self):
        return self.provider.get_instruments()

    def get_status(self, start, end):
        if start != self.days[0] or self.index and end < self.days[self.index - 1]:
            raise ValueError("status must advance chronologically")
        while self.index < len(self.days) and self.days[self.index] <= end:
            day = self.days[self.index]
            if day in self.by_date.indices:
                for row in self.by_date.get_group(day).itertuples(index=False):
                    self.last[row.symbol] = (
                        row.symbol,
                        row.trade_date,
                        row.is_st,
                        row.is_suspended,
                    )
            self.index += 1
        return pd.DataFrame(
            self.last.values(),
            columns=["symbol", "trade_date", "is_st", "is_suspended"],
        )


class SharedUniverse(UniverseBuilder):
    def get_universe(self, as_of, **kwargs):
        if as_of not in self.cache:
            self.cache[as_of] = super().get_universe(as_of, **kwargs)
        return self.cache[as_of]


class Trial(HypeWatchStrategy):
    """Only raw picks are shared. Risk state and executed books are independent."""

    def stock_features(self, ts, today, allowed):
        if len(self.window) != 6:
            raise ValueError("incomplete rolling window")
        data = {}
        for s in allowed:
            if s not in today:
                continue
            row = today[s]
            if row.get("is_st") or row.get("is_suspended"):
                continue
            status = self._limit_status(row)
            flag = None if status == "unknown" else status == "up"
            amt = float(row["amount"])
            if not math.isfinite(amt) or amt < 0:
                raise ValueError((ts, s, "invalid amount"))
            daily = self._member_return(s, today, self.window[-2])
            rel, five, rising = 0.0, 0.0, 0
            hist = [x.get(s) for x in self.window]
            if all(
                x
                and x["adj_close"] > 0
                and x["amount"] > 0
                and not x.get("is_suspended")
                for x in hist
            ):
                rel = amt * 5 / sum(x["amount"] for x in hist[:-1])
                five = row["adj_close"] / hist[0]["adj_close"] - 1
                rising = sum(
                    a["adj_close"] < b["adj_close"] for a, b in itertools.pairwise(hist)
                )
            data[s] = daily, flag, amt, rel, five, rising
        return data

    def _build(self, ts, bars, allowed):
        if self.variant == "hype_watch":
            today = self._day_rows(bars, ts)
            self.window.append(today)
            if not allowed:
                picks = {name: [] for name in NAMES}
            else:
                data = self.stock_features(ts, today, allowed)
                groups = self._members_from_map(ts)
                if not groups:
                    raise ValueError(f"no themes {ts}")
                picks, self.hot = choose(
                    groups, data, self._benchmark_return(ts), self.hot
                )
            self.schedule[ts] = picks
            if len(self.schedule) % 100 == 0:
                print(ts.date(), flush=True)
        codes = self.schedule[ts][self.variant]
        weights, _ = self._assign_weights(codes)
        return weights, [
            self._blank(
                ts,
                "watch",
                self.variant,
                symbol=s,
                selected=True,
                triggered=True,
                rank=i,
                weight=weights[s],
            )
            for i, s in enumerate(codes, 1)
        ]


class ValidatedEngine(BacktestEngine):
    def _prepare_data(self, start, end):
        if not self.shared:
            self.shared.append(super()._prepare_data(start, end))
        bars, warnings = self.shared[0]
        return bars, list(warnings)


def run(year, out):
    run_family(year, out, NAMES, Trial)


def run_family(year, out, variants, trial_class, *, cost_cases=None):
    folder, end, reference = SEGMENTS[year]
    run_period(
        year,
        out,
        variants,
        trial_class,
        cost_cases,
        folder,
        end,
        reference,
        ROOT / "data/zz_ths_20261020/themes.csv",
        59,
    )


def run_period(
    year,
    out,
    variants,
    trial_class,
    cost_cases,
    folder,
    end,
    reference,
    theme_path,
    offset,
    *,
    start=None,
    max_positions=3,
):
    provider = LocalFileProvider(ROOT / "data" / folder)
    days = provider.get_calendar().slice(start or year + "-01-01", end)
    bench = provider.get_benchmark("000852").reindex(days)
    if not ((bench > 0) & (bench < math.inf)).all():
        raise ValueError("benchmark gap")
    rules = UniverseRules.from_yaml(ROOT / "config/universe.yaml")
    universe = SharedUniverse(DailyStatus(provider, days), rules)
    universe.cache = {}
    settings = yaml.safe_load(
        (ROOT / "config/settings.yaml").read_text(encoding="utf8")
    )
    params = HypeWatchParams.from_mapping(settings["hype_watch"])
    if (
        params.min_limitup_count,
        params.min_theme_members,
        params.min_theme_excess,
        params.pool_size,
        params.max_themes,
        rules.min_list_days,
    ) != (3, 3, 0.01, 3, 3, 60):
        raise ValueError("frozen rules differ from configuration")
    themes = load_theme_map_csv(theme_path)
    cfg = BacktestConfig(start or year + "-01-01", end, "D", benchmark="000852")
    shared, schedule = [], {}
    for name in variants:
        case = params if cost_cases is None else cost_cases(name, params)
        strategy = trial_class(
            params=case,
            theme_map=themes,
            benchmark=bench,
            excluded_symbols=rules.excluded_symbols,
        )
        strategy.variant, strategy.window, strategy.hot, strategy.schedule = (
            name,
            deque(maxlen=6),
            set(),
            schedule,
        )
        engine = ValidatedEngine(
            provider,
            strategy,
            universe,
            PortfolioRules(max_positions=max_positions, max_weight_per_stock=1.0),
            case.cost_model(),
            cfg,
            max_participation_rate=0.10,
        )
        engine.shared = shared
        print(year, name, flush=True)
        r = engine.run()
        if not r.universe_violations.empty:
            raise ValueError("out-of-universe trade")
        path = out / year / name
        path.mkdir(parents=True, exist_ok=False)
        r.equity_curve.to_csv(path / "equity_curve.csv")
        r.positions.to_csv(path / "positions.csv", index=False)
        r.trades.to_csv(path / "trades.csv", index=False)
        log = pd.DataFrame(strategy.signal_log)
        log.to_csv(path / "signals.csv", index=False)
        if name == "hype_watch":
            old = ROOT / "results" / ("EXP-20261213-" + reference)
            for file in ["equity_curve.csv", "trades.csv", "positions.csv"]:
                if (old / file).read_bytes() != (path / file).read_bytes():
                    raise ValueError("baseline mismatch: " + file)
            pd.DataFrame.from_dict(schedule, orient="index").to_csv(
                out / year / "raw_picks.csv"
            )
        curve = r.equity_curve.iloc[offset:]
        m = summarize(r)
        m["aligned"] = {
            "start": str(curve.index[0].date()),
            "days": len(curve) - 1,
            "annual": annualized_return(curve),
            "benchmark": annualized_return(bench.iloc[offset:]),
            "sharpe": sharpe_ratio(curve.pct_change()),
            "drawdown": maximum_drawdown(curve),
            "held_days": int(r.positions.trade_date.nunique()),
            "turnover": r.turnover.sum() * 252 / (len(curve) - 1),
            "buy_fills": int(
                ((r.trades.direction == "buy") & (r.trades.shares > 0)).sum()
            ),
        }
        if cost_cases is not None:
            m["cost_rates"] = {
                k: getattr(case, k)
                for k in (
                    "commission_rate",
                    "commission_min",
                    "slippage_rate",
                    "stamp_duty_rate",
                )
            }
        m["warnings"] = r.validation_warnings
        print(m["aligned"], flush=True)
        (path / "metrics.json").write_text(
            json.dumps(m, ensure_ascii=False, indent=2, default=str), encoding="utf8"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=SEGMENTS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.year, args.out)
