"""Rebuild the current five-session AI book from point-in-time inputs."""

import time
from email.utils import parsedate_to_datetime

import numpy as np
import pandas as pd

from .ai_chain import MAP, allocate, features, select, state
from .hype_watch import HypeWatchStrategy


def rebalance_days(days):
    anchor = pd.Timestamp("2025-12-31")
    if anchor not in days or not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError("AI calendar anchor")
    return days[-(1 + (len(days) - 1 - days.get_loc(anchor)) % 5) :]


def intervals(rows, code, day):
    out = set()
    for r in rows:
        if r["plate_code"] != code or not r["time_in"]:
            raise ValueError(code)
        if r["time_in"] <= day and (not r["time_out"] or r["time_out"] > day):
            out.add(r["stock_code"])
    return out


def request_data(get, url, params):
    """Retry only idempotent reads, never retry an order or ignore a server delay."""
    import requests

    delays = (5, 15, 60)
    for attempt in range(len(delays) + 1):
        try:
            response = get(url, params=params, timeout=12)
            response.raise_for_status()
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            r = exc.response
            if attempt == len(delays) or (
                r is not None and r.status_code not in (429, 500, 502, 503, 504)
            ):
                raise
            wait = delays[attempt]
            header = r.headers.get("Retry-After", "").strip() if r is not None else ""
            if header:
                try:
                    seconds = (int(header) if header.isdecimal() else
                               parsedate_to_datetime(header).timestamp() - time.time())
                    wait = max(wait, seconds)
                except (ValueError, TypeError, OverflowError, OSError):
                    pass
            if wait > 120:
                raise
            reason = r.status_code if r is not None else type(exc).__name__
            print(f"[warn] AI 数据读取失败 {reason}，{wait:.1f} 秒后重试 "
                  f"{attempt + 1}/{len(delays)} {url}", flush=True)
            time.sleep(wait)
        else:
            return response.json()["data"]


def fetch(days, window):
    import requests
    from gm.api import ADJUST_NONE, history

    last = str(days[-1].date())
    x = pd.DataFrame(index=days)

    a = pd.DataFrame(
        request_data(
            requests.get,
            "https://www.csindex.com.cn/csindex-home/perf/index-perf",
            {
                "indexCode": "930713",
                "startDate": days[0].strftime("%Y%m%d"),
                "endDate": days[-1].strftime("%Y%m%d"),
            },
        )
    )
    if not a.indexCode.astype(str).eq("930713").all():
        raise ValueError("wrong index")
    x["ai"] = a.set_index(pd.to_datetime(a.tradeDate, format="%Y%m%d")).close.astype(
        float
    )
    for code in ["SZSE.399006", "SHSE.000688"]:
        a = history(
            symbol=code,
            frequency="1d",
            start_time=str(days[0].date()),
            end_time=last + " 16:00:00",
            fields="symbol,eob,close",
            adjust=ADJUST_NONE,
            df=True,
        )
        if not a.symbol.eq(code).all():
            raise ValueError(code)
        x[code] = a.set_index(pd.to_datetime(a.eob.astype(str).str[:10])).close
    if not np.isfinite(x.values).all() or (x <= 0).any().any():
        raise ValueError("AI index gap")

    def board(key, session):
        code = key[3:]
        data = request_data(
            session.get,
            f"https://api.zizizaizai.com/v3/market/ths/boards/concept/{code}/members",
            {"date": last, "history": "true"},
        )
        if data["date"] != last or not data["items"]:
            raise ValueError(code)
        return key, data["coverage"]["sha256"], data["items"]

    panels = {d: {} for d in window}
    versions = set()
    # One session, paced sequentially. A 429 pauses the entire concept feed.
    with requests.Session() as session:
        for index, key in enumerate(MAP):
            if index:
                time.sleep(0.6)
            key, version, rows = board(key, session)
            versions.add(version)
            for d in window:
                panels[d].setdefault(MAP[key], set()).update(
                    intervals(rows, key[3:], str(d.date()))
                )
    if len(versions) != 1 or not all(versions):
        raise ValueError("mixed theme versions")
    return x, panels


def decide(days, bars, builder, excluded, source=fetch):
    window = rebalance_days(days)
    x, panels = source(days[-61:], window)
    history = days[-60 - len(window) :]
    b = bars[bars.trade_date.isin(history)]
    close, amount = [
        b.pivot(index="trade_date", columns="symbol", values=k).reindex(history)
        for k in ["adj_close", "amount"]
    ]
    for d in window:
        groups = panels[d]
        allowed = set(builder.get_universe(d)) - set(excluded)
        pool = set.union(*groups.values()) & allowed
        if len(pool) < 200 or not all(groups.values()):
            raise ValueError("AI pool incomplete")
        if d in (window[0], window[-1]):
            f = features(close, amount, history.get_loc(d), pool)
            if len(f) < 200:
                raise ValueError("AI features incomplete")
        if d == window[0]:
            book = select(groups, f, True)
        book = {s: (g, v) for s, (g, v) in book.items() if s in pool and s in groups[g]}
    breadth = float(f.above.mean())
    gate = state(x.values.T, breadth)
    vol = float(x.ai.tail(21).pct_change().std() * np.sqrt(252))
    return allocate(book, gate, vol), {
        "rebalance": str(window[0].date()),
        "breadth": breadth,
        "gate": gate,
        "vol": vol,
        "chains": {s: g for s, (g, _) in book.items()},
    }


class LiveAI(HypeWatchStrategy):
    def _build(self, ts, bars, allowed):
        w = self.ai_weights
        if not set(w) <= set(allowed):
            raise ValueError("ineligible AI target")
        return w, [
            self._blank(
                ts,
                "watch",
                getattr(self, "ai_name", "ai_full"),
                symbol=s,
                theme=self.ai_info["chains"][s],
                selected=True,
                triggered=True,
                rank=i,
                weight=v,
            )
            for i, (s, v) in enumerate(w.items(), 1)
        ]
