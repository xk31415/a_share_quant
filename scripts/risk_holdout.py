"""Separate post-cutoff validation. Frozen October board list, time-varying members."""

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import yaml

from scripts.compare_hype import ROOT, rank_themes, ranked_picks, run_period
from scripts.dual_risk import INDEX, NAMES, RiskTrial, costs, index_series, indicators
from scripts.fetch_risk_holdout import END, OLD, START, D
from scripts.pb_filters import phase, regime
from scripts.pullback_timing import mood

CUT = "2026-10-20"
WARM = 85
SRC = ROOT / "data/processed_2025_2026"
H = D / "panel"


def active_span(start, stop):
    first = max(start, START)
    last = (
        min(END, (date.fromisoformat(stop) - timedelta(days=1)).isoformat())
        if stop
        else END
    )
    return (first, last) if first <= last else None


def themes():
    ref = json.loads((OLD / (CUT + ".json")).read_text(encoding="utf8"))["data"]
    rows = []
    for b in ref["items"]:
        if not b["membership_coverage_start"]:
            continue
        code = b["plate_code"]
        part = json.loads((D / ("m" + code + ".json")).read_text(encoding="utf8"))[
            "data"
        ]
        if (
            part["coverage"]["sha256"] != ref["coverage"]["sha256"]
            or part["date"] != END
            or not part["items"]
        ):
            raise ValueError(code)
        for m in part["items"]:
            if m["plate_code"] != code:
                raise ValueError(code)
            span = active_span(
                max(m["time_in"], b["date_in"], b["membership_coverage_start"]),
                m["time_out"],
            )
            if span:
                rows.append([m["stock_code"], "THS" + code, *span])
    old = pd.read_csv(OLD / "themes.csv", dtype=str)
    pd.concat([old, pd.DataFrame(rows, columns=old.columns)]).to_csv(
        H / "themes.csv", index=False
    )


def panel():
    H.mkdir(exist_ok=True)
    days = pd.read_csv(SRC / "calendar.csv").trade_date.tail(WARM).tolist()
    paths = sorted(D.glob("2026-*.csv"))
    extra = [p.stem for p in paths]
    if len(extra) != 38 or days[-1] != CUT or extra[0] != START or extra[-1] != END:
        raise ValueError("dates")
    st = pd.concat([pd.read_csv(p) for p in paths], ignore_index=True)
    first = st[st.trade_date.str[:10] == START]
    warm = pd.read_csv(D / "warm_status.csv")
    flags = pd.read_csv(D / "warm_flags.csv")
    warm = warm.merge(flags, on=["symbol", "trade_date"], how="left", validate="1:1")
    if warm.loc[warm.trade_date.str[:10] >= days[-26], "is_st"].isna().any():
        raise ValueError("warm status gap")
    # Earlier warmup-only IPOs are younger than 60 sessions and cannot be traded.
    warm["is_st"] = warm.is_st.where(warm.is_st.notna(), True).astype(bool)
    warm.is_suspended = warm.is_suspended.astype(bool)
    st = pd.concat([warm, st], ignore_index=True)
    st.trade_date = st.trade_date.str[:10]
    prefixes = tuple(
        yaml.safe_load((ROOT / "config/universe.yaml").read_text(encoding="utf8"))[
            "allowed_prefixes"
        ]
    )
    st = st[st.symbol.str[5:].str.startswith(prefixes)].copy()
    if st[["is_st", "is_suspended", "adj_factor"]].isna().any().any():
        raise ValueError("status")
    quotes = pd.concat(
        [pd.read_csv(p) for p in sorted(D.glob("quotes*.csv"))], ignore_index=True
    )
    quotes = pd.concat([quotes, pd.read_csv(D / "warm_bars.csv")], ignore_index=True)
    quotes["trade_date"] = quotes.eob.str[:10]
    quotes = quotes[quotes.symbol.str[5:].str.startswith(prefixes)]
    b = quotes.merge(
        st, on=["trade_date", "symbol"], how="left", validate="1:1", indicator=True
    )
    if not b._merge.eq("both").all():
        raise ValueError("no matching daily status")
    b["adj_close"] = b.close * b.adj_factor
    b["limit_up"] = b.upper_limit
    b["limit_down"] = b.lower_limit
    b["limit_exempt"] = (b.limit_up <= 0) | (b.limit_down <= 0)
    instruments = pd.read_parquet(SRC / "instruments.parquet")
    for data in [st, b]:
        data["symbol"] = data.symbol.str[5:]
    missing = st[~st.symbol.isin(instruments.symbol)]
    extra_inst = first[first.symbol.str[5:].isin(missing.symbol)].copy()
    if extra_inst.listed_date.str[:10].min() <= "2026-06-26":
        raise ValueError("unexpected instrument")
    additional = pd.DataFrame(
        {
            "symbol": extra_inst.symbol.str[5:],
            "exchange": extra_inst.symbol.str[:4],
            "name": extra_inst.symbol,
            "list_date": pd.to_datetime(extra_inst.listed_date.str[:10]),
            "delist_date": pd.NaT,
            "industry": None,
        }
    )
    instruments = pd.concat([instruments, additional], ignore_index=True)
    if (
        not missing[~missing.symbol.isin(additional.symbol)]
        .listed_date.str[:10]
        .gt(CUT)
        .all()
    ):
        raise ValueError("unexpected omission")
    for name, data in [("bars", b), ("status", st)]:
        old = pd.read_parquet(SRC / (name + ".parquet"))
        old = old[old.trade_date.astype(str).isin(days)].copy()
        old.trade_date = old.trade_date.astype(str)
        latest = data[data.symbol.isin(instruments.symbol)][old.columns].copy()
        combined = pd.concat([old, latest], ignore_index=True)
        if combined.duplicated(["trade_date", "symbol"]).any():
            raise ValueError("duplicate rows")
        print(name, len(latest), flush=True)
        combined.to_parquet(H / (name + ".parquet"), index=False)
    instruments.to_parquet(H / "instruments.parquet", index=False)
    pd.DataFrame({"trade_date": days + extra}).to_csv(H / "calendar.csv", index=False)
    idx = pd.read_csv(D / "indices.csv")
    idx["trade_date"] = idx.eob.str[:10]
    idx["symbol"] = idx.symbol.str[5:]
    old = pd.read_csv(SRC / "benchmark.csv", dtype={"symbol": str})
    large = index_series(INDEX).tail(WARM)
    prior = pd.DataFrame(
        {
            "trade_date": large.index.strftime("%Y-%m-%d"),
            "symbol": "000300",
            "close": large.values,
        }
    )
    pd.concat([old[old.trade_date.isin(days)], prior, idx[old.columns]]).to_csv(
        H / "benchmark.csv", index=False
    )
    print(
        "added",
        len(additional),
        "excluded post-cutoff IPOs",
        missing.symbol.nunique() - len(additional),
        flush=True,
    )
    themes()


class Fresh(RiskTrial):
    signal_start = pd.Timestamp(CUT)

    def __init__(self, **kw):
        super().__init__(**kw)
        self.prev = set()
        self.hits = []

    def _build(self, ts, bars, allowed):
        if self.variant == "dual":
            today = self._day_rows(bars, ts)
            self.window.append(today)
            mood_today, self.prev = mood(
                bars[bars.trade_date == ts], allowed, self.prev
            )
            counts = {}
            picks = []
            if allowed:
                data = self.stock_features(ts, today, allowed)
                groups = self._members_from_map(ts)
                if not groups:
                    raise ValueError("missing themes")
                ranks, _ = rank_themes(
                    groups, data, self._benchmark_return(ts), set(self.hits[-1])
                )
                counts = {key[-1]: -key[0] for key, _ in ranks["hype_watch"]}
                if ts >= self.signal_start and mood_today["gate"]:
                    pool, origin = ranked_picks(ranks["pullback"])
                    if regime(self._benchmark, ts) != "down":
                        for s in pool:
                            theme = origin[s]
                            if phase([h.get(theme, 0) for h in self.hits[-10:]]) in {
                                "start",
                                "expand",
                            }:
                                picks.append(s)
                                self.info.append((ts, s, theme))
            self.hits.append(counts)
            self.entries[ts] = picks
        return super()._build(ts, bars, allowed)


def run(out):
    panel()
    index = (
        pd.read_csv(
            H / "benchmark.csv", dtype={"symbol": str}, parse_dates=["trade_date"]
        )
        .pivot(index="trade_date", columns="symbol", values="close")
        .sort_index()
    )
    if len(index) != WARM + 38 or index.isna().any().any():
        raise ValueError("benchmark gap")
    daily = indicators(index["000852"], index["000300"])
    entries = {}
    info = []

    def factory(**kw):
        t = Fresh(**kw)
        t.entries, t.info, t.daily = entries, info, daily
        return t

    run_period(
        "2026",
        out,
        NAMES,
        factory,
        costs,
        H.resolve(),
        END,
        None,
        H / "themes.csv",
        WARM - 1,
    )
    pd.DataFrame(info, columns=["date", "symbol", "theme"]).to_csv(
        out / "2026/events.csv", index=False
    )
    daily["candidates"] = [entries[d] for d in index.index]
    daily.to_csv(out / "2026/style.csv")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args().out)
