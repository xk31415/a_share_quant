"""Continuation vs July reset on a shared trading calendar."""

import numpy as np
import pandas as pd
import pytest


@pytest.fixture
def sample(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    dates = pd.bdate_range(end="2026-06-30", periods=117).append(
        pd.to_datetime(["2026-07-01", "2026-07-02", "2026-07-03", "2026-08-03"])
    )
    pd.Series(1, index=dates, name="gate").to_csv(base / "state.csv")
    for k in [0, 116]:
        path = base / f"case_{k}"
        path.mkdir()
        # July 2 is the only same-day same-symbol buy. August's unfilled
        # order at the reset account must not count as a buy.
        lots = 100 if k else 200
        trades = [
            (118, "000002", lots),
            (119, "000002", -lots),
            (120, "000002", 0 if k else 100),
        ]
        pos = [(118, "000002", lots)]
        if not k:
            trades += [
                (116, "000001", 100),
                (117, "000001", 100),
                (119, "000001", -200),
            ]
            pos += [
                (116, "000001", 100),
                (117, "000001", 200),
                (118, "000001", 200),
                (120, "000002", 100),
            ]
        book = [(dates[i], s, q, 0.1) for i, s, q in sorted(pos)]
        pd.DataFrame(book, columns=["trade_date", "symbol", "shares", "weight"]).to_csv(
            path / "positions.csv", index=False
        )
        fills = [
            (
                dates[i],
                s,
                "sell" if q < 0 else "buy",
                abs(q),
                100 if q else 0,
                5 if q else 0,
            )
            for i, s, q in sorted(trades)
        ]
        orders = pd.DataFrame(
            fills,
            columns=["trade_date", "symbol", "direction", "shares", "price", "cost"],
        )
        orders.to_csv(path / "trades.csv", index=False)
        a = pd.DataFrame(
            0.0, index=dates, columns=["night", "day", "fees", "slip", "diff"]
        )
        a["fees"] = orders.groupby("trade_date").cost.sum().reindex(dates, fill_value=0)
        a["slip"] = 0.5 * a.fees
        a.loc[dates[118], "day"] = 5000
        a.loc[dates[119], "night"] = -6000
        if not k:
            a.loc[dates[116], "day"] = 100007.5
            a.loc[dates[117], "night"] = -20000
            a.loc[dates[120], "day"] = 1000
        a["ret"] = a.night + a.day - a.fees - a.slip
        equity = 1e6 + a.ret.cumsum()
        equity.rename("equity").to_csv(path / "equity_curve.csv")
        a.div(equity.shift(), axis=0).iloc[1:].to_csv(path / "return_audit.csv")
    return base


def test_half_anchors_match_trades_and_additive_months(sample, tmp_path):
    from scripts.defense_half import study

    out = tmp_path / "output"
    table = study(sample, ("case",), out).set_index("k")
    carry, reset = table.loc[0], table.loc[116]
    assert (carry.days, carry.held_days, reset.held_days) == (4, 3, 1)
    assert (carry.buys, reset.buys, carry.same_buys, reset.same_buys) == (3, 1, 1, 1)
    assert carry.avg_exposure_pct == pytest.approx(10)
    assert carry.night_pp == pytest.approx(-26000 / 11000)
    assert carry.day_pp == pytest.approx(6000 / 11000)
    assert carry.fees_pp == pytest.approx(25 / 11000)
    assert carry.slip_pp == pytest.approx(12.5 / 11000)
    assert carry.dd_pct == pytest.approx((-21030) / 11000)
    assert carry.net_pct == pytest.approx((-20037.5) / 11000)
    assert reset.net_pct == pytest.approx(-1015 / 10000)
    assert str(carry.worst_day)[:10] == "2026-07-01"
    months = pd.read_csv(out / "half_months.csv")
    assert np.allclose(months.groupby("k").net_pp.sum(), table.net_pct)
    buys = pd.read_csv(out / "half_buys.csv", dtype={"symbol": str})
    assert set(buys.loc[buys.same_buy, "symbol"]) == {"000002"}
    assert buys.add_to_existing.sum() == 1
    assert buys.repeat_buy.sum() == 1
    assert not (sample / "half_summary.csv").exists()


@pytest.mark.parametrize(
    "file,field",
    [
        ("positions", "shares"),
        ("trades", "cost"),
        ("return_audit", "night"),
        ("equity_curve", "equity"),
    ],
)
def test_reject_mismatched_accounts_before_writing(sample, tmp_path, file, field):
    from scripts.defense_half import study

    path = sample / "case_0" / (file + ".csv")
    frame = pd.read_csv(path, dtype={"symbol": str})
    frame.loc[len(frame) - 1, field] += 1
    frame.to_csv(path, index=False)
    out = tmp_path / "output"
    with pytest.raises(ValueError):
        study(sample, ("case",), out)
    assert not out.exists()


def test_zero_fill_entire_period_keeps_empty_buy_table(sample, tmp_path):
    from scripts.defense_half import study

    for k in (0, 116):
        path = sample / f"case_{k}"
        for table in ("positions.csv", "trades.csv"):
            pd.read_csv(path / table).iloc[:0].to_csv(path / table, index=False)
        for table, amount in [("equity_curve.csv", 1e6), ("return_audit.csv", 0)]:
            frame = pd.read_csv(path / table, index_col=0)
            frame.iloc[:, :] = amount
            frame.to_csv(path / table)
    out = tmp_path / "output"
    table = study(sample, ("case",), out)
    assert (
        table[["net_pct", "held_days", "buys", "same_buys", "dd_pct"]].eq(0).all().all()
    )
    assert pd.read_csv(out / "half_buys.csv").empty
    # Equal and opposite phantom components can pass the NAV identity.
    report = out / "half_summary.csv"
    saved = report.read_bytes()
    audit = path / "return_audit.csv"
    frame = pd.read_csv(audit)
    frame.loc[len(frame) - 1, ["night", "day"]] = [0.01, -0.01]
    frame.to_csv(audit, index=False)
    with pytest.raises(ValueError):
        study(sample, ("case",), out)
    assert report.read_bytes() == saved
