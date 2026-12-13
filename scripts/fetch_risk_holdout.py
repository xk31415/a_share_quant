"""Read public concept data and licensed index/stock quotes into a research-only cache."""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

D = Path("data/style_20261020/holdout")
END = "2026-12-11"
START = "2026-10-21"
OLD = Path("data/zz_ths_20261020")


def themes():
    import requests

    ref = json.loads((OLD / "2026-10-20.json").read_text(encoding="utf8"))["data"]

    def get(code):
        p = D / ("m" + code + ".json")
        if p.exists():
            return
        url = f"https://api.zizizaizai.com/v3/market/ths/boards/concept/{code}/members"
        for attempt in range(4):
            try:
                r = requests.get(
                    url, params={"history": "true", "date": END}, timeout=30
                )
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(3 * (attempt + 1))
        data = r.json()["data"]
        if (
            data["date"] != END
            or data["coverage"]["sha256"] != ref["coverage"]["sha256"]
            or not data["items"]
        ):
            raise ValueError(code)
        p.write_bytes(r.content)
        time.sleep(0.2)

    codes = [b["plate_code"] for b in ref["items"] if b["membership_coverage_start"]]
    with ThreadPoolExecutor(3) as pool:
        for i, _ in enumerate(pool.map(get, codes)):
            if i % 50 == 0:
                print(i, flush=True)
    print("complete", len(codes))


def gm_data():
    import pandas as pd
    from gm.api import ADJUST_NONE, get_symbols, history, set_token

    if os.getenv("GM_TOKEN"):
        set_token(os.environ["GM_TOKEN"])

    def fetch(syms):
        return history(
            symbol=syms,
            frequency="1d",
            start_time=START,
            end_time=END + " 16:00:00",
            fields="symbol,eob,open,high,low,close,volume,amount,pre_close",
            adjust=ADJUST_NONE,
            df=True,
        )

    idx = fetch(["SHSE.000300", "SHSE.000852"])
    days = sorted(set(pd.to_datetime(idx.eob).dt.strftime("%Y-%m-%d")))
    if len(days) != 38 or len(idx) != 76:
        raise ValueError("index dates")
    idx.to_csv(D / "indices.csv", index=False)
    symbols = set()
    for i, day in enumerate(days):
        p = D / (day + ".csv")
        if not p.exists():
            st = get_symbols(
                sec_type1=1010,
                sec_type2=101001,
                trade_date=day,
                skip_st=False,
                skip_suspended=False,
                df=True,
            )
            if len(st) < 4500:
                raise ValueError(day)
            st[
                [
                    "symbol",
                    "trade_date",
                    "is_st",
                    "is_suspended",
                    "adj_factor",
                    "upper_limit",
                    "lower_limit",
                    "listed_date",
                    "delisted_date",
                ]
            ].to_csv(p, index=False)
        symbols.update(pd.read_csv(p, usecols=["symbol"]).symbol)
        if i % 10 == 0:
            print(day, flush=True)
    codes = sorted(s for s in symbols if s.startswith(("SHSE.", "SZSE.")))
    for i in range(0, len(codes), 100):
        p = D / f"quotes{i}.csv"
        if not p.exists():
            bars = fetch(codes[i : i + 100])
            if bars.empty:
                raise ValueError(i)
            bars.to_csv(p, index=False)
        if i % 500 == 0:
            print(i, flush=True)
    print("complete", len(codes))


def warm():
    import pandas as pd
    from gm.api import ADJUST_NONE, get_history_instruments, history, set_token

    if os.getenv("GM_TOKEN"):
        set_token(os.environ["GM_TOKEN"])
    st = pd.read_csv(D / "2026-10-21.csv")
    syms = st.loc[
        (st.listed_date.str[:10] > "2026-06-26")
        & st.symbol.str.startswith(("SHSE.", "SZSE.")),
        "symbol",
    ].tolist()
    bars = history(
        symbol=syms,
        frequency="1d",
        start_time="2026-06-15",
        end_time="2026-10-20 16:00:00",
        fields="symbol,eob,open,high,low,close,volume,amount,pre_close",
        adjust=ADJUST_NONE,
        df=True,
    )
    stats = get_history_instruments(
        symbols=syms,
        start_date="2026-06-15",
        end_date="2026-10-20",
        fields="symbol,trade_date,upper_limit,lower_limit,adj_factor,is_suspended,is_st",
        df=True,
    )
    bars.to_csv(D / "warm_bars.csv", index=False)
    stats.to_csv(D / "warm_status.csv", index=False)
    print(len(syms), len(bars), len(stats), stats.columns.tolist())


def flags():
    import pandas as pd
    from gm.api import get_symbols, set_token

    if os.getenv("GM_TOKEN"):
        set_token(os.environ["GM_TOKEN"])
    days = pd.read_csv("data/processed_2025_2026/calendar.csv").trade_date.tail(26)
    rows = []
    for d in days:
        x = get_symbols(
            sec_type1=1010,
            sec_type2=101001,
            trade_date=d,
            skip_st=False,
            skip_suspended=False,
            df=True,
        )
        rows.append(x[["symbol", "trade_date", "is_st"]])
    pd.concat(rows).to_csv(D / "warm_flags.csv", index=False)


def indices():
    import pandas as pd
    from gm.api import ADJUST_NONE, history, set_token

    if os.getenv("GM_TOKEN"):
        set_token(os.environ["GM_TOKEN"])
    for symbol in ["SHSE.000300", "SHSE.000852", "SHSE.000688", "SZSE.399006"]:
        path = D.parent / (symbol + ".csv")
        if not path.exists():
            x = history(
                symbol=symbol,
                frequency="1d",
                start_time="2015-01-01",
                end_time=END + " 16:00:00",
                fields="symbol,eob,close",
                adjust=ADJUST_NONE,
                df=True,
            )
            if x.empty or not x.symbol.eq(symbol).all():
                raise ValueError(symbol)
            x.to_csv(path, index=False)
    output = D.parent / "csi300.csv"
    if not output.exists():
        x = pd.read_csv(D.parent / "SHSE.000300.csv")
        x[x.eob.str[:10] < START].to_csv(output, index=False)


def official():
    import pandas as pd
    import requests

    for code in ["930713", "000300", "000852", "000688"]:
        path = D.parent / ("official" + code + ".csv")
        if path.exists():
            continue
        r = requests.get(
            "https://www.csindex.com.cn/csindex-home/perf/index-perf",
            params={"indexCode": code, "startDate": "20250901", "endDate": "20261211"},
            timeout=30,
        )
        r.raise_for_status()
        x = pd.DataFrame(r.json()["data"])
        if not x.indexCode.eq(code).all() or len(x) != 310:
            raise ValueError(code)
        x[["tradeDate", "indexCode", "close"]].to_csv(path, index=False)


if __name__ == "__main__":
    D.mkdir(parents=True, exist_ok=True)
    {
        "indices": indices,
        "official": official,
        "themes": themes,
        "gm": gm_data,
        "warm": warm,
        "flags": flags,
    }[sys.argv[1]]()
