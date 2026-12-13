import pytest

from scripts.pb_exits import eligible, stop_flags


def test_filter_both_dimensions():
    assert eligible("dual", "up", "expand")
    assert not eligible("dual", "down", "start")
    assert not eligible("joint", "range", "crowded")
    assert eligible("both", "down", "fade")


def test_stops_use_adjusted_prices_and_close_only():
    assert stop_flags(10, 9, 10.5, 10, 0.01, 0.02) == {"trail"}
    assert not stop_flags(10, 9, 10.2, 9.5, -0.01, 0.02)
    assert stop_flags(10, 9, 10.1, 8.9, -0.02, -0.01) == {"break", "fade"}
    with pytest.raises(ValueError):
        stop_flags(10, 9, 10.1, 9, float("nan"), 0.01)


def test_partial_exit_stays_cash_and_cannot_reenter():
    from types import SimpleNamespace

    import pandas as pd

    from scripts.pb_exits import Exits

    ds = pd.bdate_range("2025-07-01", periods=4)
    names = ["600001", "600002"]
    trial = Exits(benchmark=pd.Series(100.0, index=ds))
    trial.variant = "break"
    trial.events = {
        key: [
            SimpleNamespace(symbol=s, theme="x", market="up", stage="start")
            for s in names
        ]
        for key in ds
    }
    trial.marks = {(d, "x"): (0.0, 0.0) for d in ds}

    def decide(i):
        bars = pd.DataFrame(
            {
                "trade_date": ds[i],
                "symbol": names,
                "open": 10.0,
                "high": 10.0,
                "low": 8.0,
                "close": [7.0 if i == 1 else 10.0, 10.0],
                "adj_close": [7.0 if i == 1 else 10.0, 10.0],
            }
        )
        return trial.generate_target(ds[i], bars, names).weights

    assert decide(0) == dict.fromkeys(names, 0.5)
    assert decide(1) == decide(2) == {"600002": 0.5}
    assert decide(3) == dict.fromkeys(names, 0.5)


def test_adjusted_sell_and_buy_amount():
    from scripts.exit_study import cash_flow

    assert cash_flow("sell", 100, 5.0, 2.0, 1000.0, 100, 10.0) == 1000
    assert cash_flow("buy", 100, 5.0, 2.0, 0.0, 0, 10.0) == -500


def test_missed_return_excludes_pre_exit_change_and_late_window():
    from scripts.exit_study import missed

    opens = [1, 1, 10, 12, 11]
    assert abs(missed(opens, 0, 1) - 0.1) < 1e-10
    assert abs(missed(opens, 0, 2) - (11 / 12 - 1)) < 1e-10
    assert missed(opens[:4], 0, 2) is None
    with pytest.raises(ValueError):
        missed(opens, 0, 3)


def test_prior_mark_uses_last_quoted_session_no_future():
    import pandas as pd

    from scripts.exit_study import prior_marks

    frame = pd.DataFrame(
        {
            "symbol": ["x", "y", "x", "x"],
            "trade_date": [5, 3, 1, 4],
            "adj_close": [999.0, 17.0, 5.0, 7.0],
        }
    )
    actual = prior_marks(frame).set_index(["symbol", "trade_date"])
    assert actual.loc[("x", 4), "previous"] == 5
    assert actual.loc[("x", 5), "previous"] == 7
    assert pd.isna(actual.loc[("y", 3), "previous"])
