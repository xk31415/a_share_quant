"""2026-only exploratory follow-up, separate from the frozen holdout."""

import argparse
import ast
import json
from pathlib import Path

import pandas as pd

from scripts.compare_hype import run_period
from scripts.dual_risk import INDEX, RiskTrial, costs, indicators
from scripts.risk_holdout import CUT, END, OLD, SRC, H

BEGIN = "2025-12-31"
PANEL = H.parent / "year"
NAMES = [
    "dual",
    "style",
    "cap",
    "vol",
    "risk",
    "all",
    "ai_regime",
    "ai_member",
    "star_regime",
]
LABELS = [
    "双滤",
    "大小盘",
    "单股上限",
    "动态仓位",
    "上限加动态",
    "三项联合",
    "AI相对强势",
    "仅AI成员",
    "科创50相对强势",
]
DIRECT = {
    "人工智能",
    "AIGC概念",
    "ChatGPT概念",
    "多模态AI",
    "AI视频",
    "AI手机",
    "AI PC",
    "AI语料",
    "AI眼镜",
    "智谱AI",
    "AI智能体",
    "DeepSeek概念",
    "中国AI 50",
    "AI应用",
}
HARD = {
    "东数西算(算力)",
    "共封装光学(CPO)",
    "液冷服务器",
    "英伟达概念",
    "算力租赁",
    "铜缆高速连接",
    "数据中心(AIDC)",
    "存储芯片",
    "芯片概念",
    "PCB概念",
}


def year_panel():
    PANEL.mkdir(exist_ok=True)
    for file in ("bars.parquet", "status.parquet"):
        a = pd.read_parquet(SRC / file)
        b = pd.read_parquet(H / file)
        a = a[a.trade_date.astype(str).between("2025-09-01", CUT)].copy()
        a.trade_date = a.trade_date.astype(str)
        pd.concat([a, b[b.trade_date.astype(str) > CUT]], ignore_index=True).to_parquet(
            PANEL / file, index=False
        )
    pd.read_parquet(H / "instruments.parquet").to_parquet(
        PANEL / "instruments.parquet", index=False
    )
    series = {}
    for sym in ("SHSE.000852", "SHSE.000300", "SHSE.000688", "SZSE.399006"):
        b = pd.read_csv(INDEX.parent / (sym + ".csv"))
        series[sym] = b.set_index(b.eob.str[:10]).close.loc["2025-09-01":END]
    x = pd.DataFrame(series)
    for code in ["930713", "000300", "000852", "000688"]:
        r = pd.read_csv(INDEX.parent / ("official" + code + ".csv"), dtype=str)
        s = r.set_index(
            pd.to_datetime(r.tradeDate, format="%Y%m%d").dt.strftime("%Y-%m-%d")
        ).close.astype(float)
        if not s.index.equals(x.index) or not r.indexCode.eq(code).all():
            raise ValueError(code)
        if code == "930713":
            x[code] = s
        elif (x["SHSE." + code] - s).abs().max() > 0.011:
            raise ValueError("official crosscheck " + code)
    if x.isna().any().any() or (x <= 0).any().any():
        raise ValueError("benchmark gap")
    x.index.name = "trade_date"
    x.index.to_frame(index=False).to_csv(PANEL / "calendar.csv", index=False)
    x.rename(columns={"SHSE.000852": "000852"})[["000852"]].reset_index().melt(
        id_vars="trade_date", var_name="symbol", value_name="close"
    ).to_csv(PANEL / "benchmark.csv", index=False)
    x.index = pd.to_datetime(x.index)
    return x


def theme_sets():
    names = {
        r["plate_name"]: "THS" + r["plate_code"]
        for r in json.loads((OLD / (CUT + ".json")).read_text(encoding="utf8"))["data"][
            "items"
        ]
    }
    return {names[k] for k in DIRECT}, {names[k] for k in HARD}


def flags(t):
    direct, hard = theme_sets()
    m = pd.read_csv(H / "themes.csv", dtype=str)
    m = m[m.theme.isin(direct | hard)]

    def classify(r):
        d = r.date.strftime("%Y-%m-%d")
        active = set(
            m.loc[
                (m.symbol == r.symbol) & (m.start_date <= d) & (m.end_date >= d),
                "theme",
            ]
        )
        return (
            r.theme in direct,
            r.theme in hard,
            bool(active & direct),
            bool(active & hard),
        )

    f = pd.DataFrame(
        [classify(r) for r in t.itertuples()],
        columns=[
            "direct_trigger",
            "hardware_trigger",
            "direct_member",
            "hardware_member",
        ],
        index=t.index,
    )
    return pd.concat([t, f], axis=1)


class Tech(RiskTrial):
    def _build(self, ts, bars, allowed):
        if self.variant in {"ai_regime", "star_regime", "ai_member"}:
            self.entries = self.entries_by_name[self.variant]
            self.variant_save = self.variant
            self.variant = "dual"
            try:
                return super()._build(ts, bars, allowed)
            finally:
                self.variant = self.variant_save
        return super()._build(ts, bars, allowed)


def run(out):
    x = year_panel()
    a = pd.read_csv("results/dual_risk/2025/style.csv", index_col=0, parse_dates=True)
    b = pd.read_csv(
        "results/dual_risk_hold/2026/style.csv", index_col=0, parse_dates=True
    )
    z = pd.concat([a.loc[BEGIN:CUT], b[b.index > pd.Timestamp(CUT)]])
    if not z.index.equals(x.loc[BEGIN:].index):
        raise ValueError("missing entry dates")
    picks = (
        z.candidates.map(ast.literal_eval)
        .explode()
        .dropna()
        .rename("symbol")
        .rename_axis("date")
        .reset_index()
    )
    ev = pd.concat(
        [
            pd.read_csv(f, dtype={"symbol": str}, parse_dates=["date"])[
                ["date", "symbol", "theme"]
            ]
            for f in (
                "results/pb_filters/2025/events.csv",
                "results/dual_risk_hold/2026/events.csv",
            )
        ]
    )
    t = flags(picks.merge(ev, on=["date", "symbol"], how="left", validate="1:1"))
    if t.isna().any().any():
        raise ValueError("missing attribution")
    out.mkdir(exist_ok=False)
    t.to_csv(out / "exposure.csv", index=False)
    x.to_csv(out / "benchmarks.csv")
    daily = indicators(x["SHSE.000852"], x["SHSE.000300"])
    ai = indicators(x["930713"], x["SHSE.000852"])
    star = indicators(x["SHSE.000688"], x["SHSE.000852"])

    def factory(**kwargs):
        obj = Tech(**kwargs)
        obj.daily = daily
        obj.entries = t.groupby("date").symbol.agg(list).to_dict()
        obj.entries_by_name = {
            "ai_regime": {
                d: v for d, v in obj.entries.items() if ai.loc[d, "spread"] > 0
            },
            "star_regime": {
                d: v for d, v in obj.entries.items() if star.loc[d, "spread"] > 0
            },
            "ai_member": t[t.direct_member].groupby("date").symbol.agg(list).to_dict(),
        }
        return obj

    run_period(
        "2025",
        out,
        NAMES,
        factory,
        costs,
        PANEL.resolve(),
        END,
        None,
        H / "themes.csv",
        x.index.get_loc(BEGIN),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args().out)
