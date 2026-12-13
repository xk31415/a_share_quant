"""实盘信号、下单与对账回归。所有文件均在临时目录，交易接口使用替身。"""

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pandas as pd
import pytest

from a_share_quant.utils.dates import TradingCalendar
from scripts import gm_bridge as gm
from scripts import live_auto as a
from scripts import live_signal, reconcile
from scripts import live_signal_hype as h


def test_dry_settle_never_pulls_fills_or_writes_reports(tmp_path):
    day = tmp_path / "2026-10-20"
    day.mkdir()
    (day / "orders.csv").write_text("symbol,side,shares,price\n600001,buy,100,10\n")
    book = tmp_path / "holdings.csv"
    book.write_text("symbol,shares\n600000,500\n")
    before = book.read_bytes()
    cfg = {
        "python_data": sys.executable,
        "out_dir": str(tmp_path),
        "fills_dir": str(tmp_path / "fills"),
        "holdings": str(book),
    }
    with patch.object(a, "run_step_retry") as pull:
        assert a.stage_settle(cfg, io.StringIO(), NS(dry_run=True)) == 0
        pull.assert_not_called()
    assert book.read_bytes() == before
    assert not (tmp_path / "fills").exists()
    assert not (day / "reconcile.json").exists()


@pytest.fixture
def signal_case(tmp_path, monkeypatch):
    """同一行业三只股票触板。基准持平，历史权益为一百万。"""
    (tmp_path / "equity_history.csv").write_text(
        "trade_date,equity\n2026-10-15,1000000\n2026-10-16,1000000\n2026-10-19,1000000\n"
    )
    cal = TradingCalendar(["2026-10-19", "2026-10-20"])
    symbols = ["600001", "600002", "600003"]
    bars = pd.DataFrame(
        [
            {
                "trade_date": date,
                "symbol": symbol,
                "close": price,
                "adj_close": price,
                "limit_up": 11.0,
                "amount": 1e7,
            }
            for date, price in zip(cal.dates, [10.0, 11.0], strict=True)
            for symbol in symbols
        ]
    )
    inst = pd.DataFrame({"symbol": symbols, "industry": "A"})
    builder = NS(get_universe=lambda t: symbols, warnings=[], finalize_warnings=list)
    benchmark = pd.Series([100.0, 100.0], index=cal.dates)
    monkeypatch.setattr(
        h, "LocalFileProvider", lambda path: NS(get_calendar=lambda: cal)
    )
    monkeypatch.setattr(h, "UniverseBuilder", lambda *args: builder)
    monkeypatch.setattr(h, "MIN_UNIVERSE", 3)
    monkeypatch.setattr(h, "_load_bars", lambda path: bars)
    monkeypatch.setattr(h, "_load_instruments", lambda path: inst)
    monkeypatch.setattr(h, "_load_benchmark", lambda *args: benchmark)
    monkeypatch.setattr(h, "assert_data_fresh", lambda t: None)

    def run(cash, day=None):
        # 每轮重新构造 argv，避免修改 pytest 的参数或沿用上一轮日期。
        argv = [
            "probe",
            "--data-dir",
            str(tmp_path),
            "--cash",
            str(cash),
            "--out-dir",
            str(tmp_path),
            "--position",
            "0.5",
        ]
        if day:
            argv.extend(["--as-of", day])
        with patch.object(sys, "argv", argv):
            h.main()

    return run, benchmark


@pytest.mark.parametrize("missing", ["2026-10-19", "2026-10-20"])
def test_missing_adjacent_benchmark_blocks_orders(signal_case, tmp_path, missing):
    run, benchmark = signal_case
    benchmark.drop(pd.Timestamp(missing), inplace=True)
    with pytest.raises(SystemExit, match="基准缺"):
        run(900000)
    assert not list(tmp_path.glob("*/orders.csv"))


def test_three_stock_signal_warns_about_concentration(signal_case):
    run, _ = signal_case
    with patch.object(h, "write_live_bundle", return_value=False) as writer:
        run(1000000)
    summary = writer.call_args.kwargs["summary"]
    assert summary["n_orders"] == 3
    assert any("集中" in w for w in summary["warnings"])


def test_cooldown_replays_same_execution_day_then_resumes(signal_case, tmp_path):
    run, _ = signal_case

    def check(cash, day, remaining, expected):
        before = set(tmp_path.glob("*/summary.json"))
        run(cash, day)
        (report,) = set(tmp_path.glob("*/summary.json")) - before
        assert json.loads(report.read_text(encoding="utf8"))["n_orders"] == expected
        assert h.load_cooldown_state(tmp_path, day or "2026-10-20") == remaining

    for _ in range(3):
        check(900000, None, 4, 0)
    # 最后一次扣到零的执行日仍须空仓，下一执行日才恢复。
    for day, remaining in zip(range(21, 26), [3, 2, 1, 0, 0], strict=True):
        for _ in range(2):
            check(1000000, f"2026-10-{day}", remaining, 3 if day == 25 else 0)


@pytest.mark.parametrize("mod", [h, live_signal, reconcile])
@pytest.mark.parametrize(
    "v", ['"1,000"', "500\n600000,200", "1.5", "-1", "abc", "100,000"]
)
def test_invalid_holdings_rejected_by_every_reader(tmp_path, mod, v):
    p = tmp_path / "book"
    p.write_text("symbol,shares\n600000," + v + "\n")
    with pytest.raises(SystemExit):
        mod._load_holdings(str(p))


def test_buy_room_uses_execution_quote_without_releasing_sales():
    assert gm.buy_room({"600001": 1000}, {"600001": {"price": 10}}, 10000, 0.5) == 0
    assert gm.buy_room({"600001": 1000}, {"600001": {"price": 8}}, 10000, 0.5) == 1000


def test_import_failure_is_not_a_duplicate_settlement():
    assert (
        a.run_step(
            "reconcile",
            [sys.executable, "-c", "raise ImportError"],
            io.StringIO(),
            allow_fail=True,
        )
        == 2
    )


@pytest.mark.parametrize("price,expected", [(10, 0), (6, 100), (None, 0)])
def test_execution_cap(tmp_path, monkeypatch, price, expected):
    orders = tmp_path / "orders.csv"
    orders.write_text(
        "symbol,side,shares,price\n600001,sell,1000,10\n600002,buy,1000,10\n"
    )
    (tmp_path / "summary.json").write_text(
        json.dumps(
            {
                "strategy": "hype_watch",
                "position": 0.5,
                "opening_holdings": {"600001": 1000},
            }
        )
    )
    quotes = {
        "600001": {"price": price, "suspended": True},
        "600002": {"price": 10, "limit_up": 11, "limit_down": 9},
    }
    monkeypatch.setattr(gm, "_fetch_execution_quotes", lambda *args: quotes)
    calls = []

    def submit(body, **kw):
        calls.append(body)
        return {"ok": True, "orders": []}

    monkeypatch.setattr(gm, "_run_in_context", submit)
    args = NS(
        orders=orders,
        order_type="limit",
        max_orders=5,
        sells_first=True,
        dry_run=False,
        cash=10000,
        placement=None,
    )
    assert gm.cmd_place_orders(args) == 0
    if expected:
        assert len(calls) == 1 and f"volume={expected}," in calls[0]
    else:
        assert not calls
    source = "placement.csv" if expected else "no_submission.csv"
    assert a.orders_for_reconcile(orders) == tmp_path / source


def test_settle_retries_and_invalid_book(tmp_path):
    day = tmp_path / "2026-10-20"
    day.mkdir()
    book = tmp_path / "book.csv"
    bad = 'symbol,shares\n600000,"1,000"\n'
    book.write_text(bad)
    order = "symbol,side,shares,price\n600001,buy,100,10\n"
    (day / "orders.csv").write_text(order)
    cfg = {
        "python_data": sys.executable,
        "out_dir": str(tmp_path),
        "fills_dir": str(tmp_path / "fills"),
        "holdings": str(book),
    }

    def pull(name, cmd, *args, **kwargs):
        Path(cmd[-1]).write_text(order)
        return 0

    def run():
        with patch.object(a, "run_step_retry", pull):
            return a.stage_settle(cfg, io.StringIO(), NS(dry_run=False))

    # 输入错误不能污染账本、报告或幂等指纹。
    assert run() == 2
    assert book.read_text() == bad
    assert not (day / "reconcile.json").exists()
    assert not book.with_suffix(".csv.digest").exists()
    # 修正输入，首次入账后再回放同一批成交。
    book.write_text("symbol,shares\n600000,1000\n")
    assert run() == 0
    assert reconcile._load_holdings(book) == {"600000": 1000, "600001": 100}
    files = [book, book.with_suffix(".csv.digest"), day / "reconcile.json"]
    before = [f.read_bytes() for f in files]
    assert run() == 0
    assert [f.read_bytes() for f in files] == before


@pytest.mark.parametrize("summary", [None, {}, {"strategy": "equal_weight"}])
def test_foreign_marker_cannot_hide_orders(tmp_path, summary):
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price\n600001,buy,100,10\n")
    if summary is not None:
        (tmp_path / "summary.json").write_text(json.dumps(summary))
    gm._write_orders_csv(tmp_path / "no_submission.csv", [])
    assert a.orders_for_reconcile(orders) == orders


def test_invalid_marker_is_not_an_order_source(tmp_path):
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price\n600001,buy,100,10\n")
    (tmp_path / "summary.json").write_text('{"strategy":"hype_watch"}')
    empty = tmp_path / "no_submission.csv"
    gm._write_orders_csv(empty, [{"symbol": "600002", "side": "buy", "shares": 100}])
    with pytest.raises(ValueError, match="no_submission"):
        a.orders_for_reconcile(orders)


def test_settlement_rejects_conflicting_strategy_before_reconcile(
    tmp_path, monkeypatch
):
    day = tmp_path / "2026-10-20"
    day.mkdir()
    (day / "orders.csv").write_text("symbol,side,shares,price\n600001,buy,100,10\n")
    (day / "summary.json").write_text('{"strategy":"hype_watch"}')
    gm._write_orders_csv(day / "no_submission.csv", [])
    monkeypatch.setattr(a, "run_step_retry", lambda *args, **kwargs: 0)
    cfg = {
        "strategy": "equal_weight",
        "python_data": sys.executable,
        "out_dir": str(tmp_path),
        "fills_dir": str(tmp_path / "fills"),
        "holdings": str(tmp_path / "book.csv"),
    }
    with patch.object(a, "run_step", return_value=0) as step:
        assert a.stage_settle(cfg, io.StringIO(), NS(dry_run=False)) == 2
        step.assert_not_called()
        cfg["strategy"] = "hype_watch"
        assert a.stage_settle(cfg, io.StringIO(), NS(dry_run=False)) == 0
        assert str(day / "no_submission.csv") in step.call_args.args[1]


def test_stale_marker_and_placement_precedence(tmp_path):
    import os

    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price\n600001,buy,100,10\n")
    (tmp_path / "summary.json").write_text('{"strategy":"hype_watch"}')
    empty = tmp_path / "no_submission.csv"
    gm._write_orders_csv(empty, [])
    ts = orders.stat().st_mtime
    os.utime(empty, (ts - 60, ts - 60))
    assert a.orders_for_reconcile(orders) == orders
    os.utime(empty, (ts + 5, ts + 5))
    assert a.orders_for_reconcile(orders) == empty
    placement = tmp_path / "placement.csv"
    placement.write_bytes(orders.read_bytes())
    os.utime(placement, (ts + 1, ts + 1))
    assert a.orders_for_reconcile(orders) == placement
