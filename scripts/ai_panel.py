from pathlib import Path

import pandas as pd
import requests

D = Path("data/ai_chain")


def index():
    for y in range(2015, 2027):
        p = D / f"{y}.csv"
        if p.exists():
            continue
        r = requests.get(
            "https://www.csindex.com.cn/csindex-home/perf/index-perf",
            params={
                "indexCode": "930713",
                "startDate": f"{y}0101",
                "endDate": min(f"{y}1231", "20261211"),
            },
            timeout=20,
        )
        a = pd.DataFrame(r.json()["data"])
        print(y, len(a))
        if len(a) < 100 or not a.indexCode.astype(str).eq("930713").all():
            raise ValueError(y)
        a[["tradeDate", "indexCode", "close"]].to_csv(p, index=False)


def stitch(y):
    end = {"2016": "2019", "2020": "2022", "2023": "2025"}[y]
    path = D / y
    path.mkdir(exist_ok=False)
    parts = []
    for name in ["processed_2015_2019", "processed", "processed_2025_2026"]:
        src = Path("data") / name
        days = pd.read_csv(src / "calendar.csv").trade_date
        if days.max() < str(int(y) - 1) or days.min()[:4] > end:
            continue
        dates = pd.concat(
            [days[days < y].tail(110), days[(days >= y) & (days.str[:4] <= end)]]
        )
        parts.append((src, dates))
    days = pd.concat([d for _, d in parts])
    if not days.is_monotonic_increasing or not days.is_unique:
        raise ValueError(y)
    days.to_csv(path / "calendar.csv", index=False)
    print(y, days.iloc[[0, 109, -1]])
    bench = pd.concat(
        [pd.read_csv(s / "benchmark.csv", dtype={"symbol": str}) for s, d in parts]
    )
    bench[bench.trade_date.isin(days) & bench.symbol.eq("000852")].to_csv(
        path / "benchmark.csv", index=False
    )
    ins = pd.concat([pd.read_parquet(s / "instruments.parquet") for s, d in parts])
    for k in ["list_date", "delist_date"]:
        ins[k] = pd.to_datetime(ins[k]).dt.strftime("%Y-%m-%d")
    if ins.groupby("symbol").list_date.nunique().gt(1).any():
        raise ValueError("listing differences")
    ins.drop_duplicates("symbol", keep="last").to_parquet(
        path / "instruments.parquet", index=False
    )
    for f in ["bars.parquet", "status.parquet"]:

        def subset(s, d, f=f):
            a = pd.read_parquet(s / f)
            a["trade_date"] = a.trade_date.astype(str).str[:10]
            print(f, a.columns.tolist())
            return a[a.trade_date.isin(d)]

        pd.concat([subset(s, d) for s, d in parts], ignore_index=True).to_parquet(
            path / f, index=False
        )


if __name__ == "__main__":
    import sys

    D.mkdir(exist_ok=True)
    if sys.argv[1] == "index":
        index()
    elif sys.argv[1] == "panel":
        for y in ["2023", "2020", "2016"]:
            stitch(y)
    else:
        raise ValueError("choose index or panel")
