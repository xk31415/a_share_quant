"""Shared strict parser for broker positions."""
import csv
import re


def read_holdings(path, *, numeric=True):
    book = {}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        fields = rows.fieldnames or []
        if not {"symbol", "shares"} <= set(fields) or len(fields) != len(set(fields)):
            raise SystemExit(f"持仓文件缺列或重复列，需要 symbol,shares：{path}")
        for row in rows:
            symbol = (row.get("symbol") or "").strip()
            shares = (row.get("shares") or "").strip()
            if (None in row or not re.fullmatch(r"[0-9]{6}" if numeric else r"[A-Za-z]+|[0-9]{6}", symbol)
                    or symbol in book or not re.fullmatch(r"[0-9]+", shares)
                    or int(shares) <= 0):
                raise SystemExit(f"持仓第 {rows.line_num} 行代码重复或格式非法，请核对代码与正整数股数")
            book[symbol] = int(shares)
    return book
