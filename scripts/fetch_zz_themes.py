"""Fetch historical SuperMind concept intervals via the public ZZShare API."""
import csv
from datetime import date, timedelta
import json
from pathlib import Path
import re
import warnings

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "zz_ths_20261020"
END = "2026-10-20"


def interval(board, row, end):
    first = max(date.fromisoformat(x) for x in (
        board["date_in"], board["membership_coverage_start"], row["time_in"]))
    last = date.fromisoformat(end)
    for stop in (board.get("date_out"), row["time_out"]):
        if stop is not None:
            last = min(last, date.fromisoformat(stop) - timedelta(days=1))
    if first <= last:
        return first.isoformat(), last.isoformat()


def main():
    import requests
    CACHE.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    versions = set()

    def fetch(key, path, day):
        file = CACHE / (key + ".json")
        if not file.exists():
            response = session.get("https://api.zizizaizai.com/v3/market/ths/boards" + path,
                                   timeout=30)
            response.raise_for_status()
            raw = response.content
        else:
            raw = file.read_bytes()
        payload = json.loads(raw)
        data = payload["data"]
        coverage = data["coverage"]
        versions.add(coverage["sha256"])
        if (payload["code"] != 20000 or data["date"] != day or not data["items"]
                or coverage["interval"] != "[time_in,time_out)" or coverage["end_date"] < END
                or len(versions) != 1):
            raise ValueError(f"来源日期、版本或数据异常 {key}")
        if not file.exists():
            file.write_bytes(raw)
        return data["items"]

    days = sorted(day for name in ("processed_2015_2019","processed","processed_2025_2026")
                  for day in (ROOT/"data"/name/"calendar.csv").read_text().splitlines()
                  if day.startswith("20") and day <= END)
    if len(days) != 2864 or len(set(days)) != len(days) or days[-1] != END:
        raise ValueError("三段交易日历不完整")
    boards = {}
    for day in sorted(set(days[::60] + [days[1219], END])):
        for b in fetch(day, "?kind=concept&date="+day, day):
            boards[b["plate_code"]] = b
    rows = []
    for code, board in sorted(boards.items()):
        if not board["membership_coverage_start"]:
            warnings.warn("无成员覆盖，排除 " + code + board["plate_name"])
            continue
        if not re.fullmatch("[0-9]{6}", code):
            raise ValueError(code)
        for r in fetch("m"+code, "/concept/"+code+"/members?history=true&date="+END, END):
            if (r["plate_code"] != code or r["plate_type"] != 25
                    or not re.fullmatch("[0-9]{6}", r["stock_code"])
                    or r["membership_coverage_start"] != board["membership_coverage_start"]):
                raise ValueError((code, r))
            span = interval(board, r, END)
            if span and span[1] >= days[0]:
                rows.append((r["stock_code"], "THS"+code, *span))
    rows.sort()
    for prev, cur in zip(rows, rows[1:]):
        if prev[:2] == cur[:2] and prev[3] >= cur[2]:
            raise ValueError((prev,cur))
    tmp = CACHE/"themes.tmp"
    with tmp.open("w", newline="", encoding="utf8") as f:
        csv.writer(f).writerows([("symbol","theme","start_date","end_date"), *rows])
    tmp.replace(CACHE/"themes.csv")
    print(versions, len(boards), len(set(r[1] for r in rows)), len(rows))


if __name__ == "__main__":
    main()
