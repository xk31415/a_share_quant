from scripts.compare_hype import choose


def test_three_rules():
    # return, at limit, turnover, turnover ratio, five-day return, positive sessions
    data = {
        "600001": (0.04, False, 100, 2, 0.08, 3),
        "600002": (0.03, False, 120, 2, 0.06, 3),
        "600003": (0.02, False, 90, 2, 0.05, 3),
    }
    groups = {"A": set(data)}
    w, hot = choose(groups, data, 0, set())
    assert w["early"] and not hot
    spike = {s: (0.10, True, v[2], 2, v[4], v[5]) for s, v in data.items()}
    w, hot = choose(groups, spike, 0, set())
    assert not w["early"] and hot == {"A"}
    assert w["hype_watch"][0] == "600002" and w["leader"] == ["600001"]
    down = {s: (-0.02, False, 50, 0.6, 0.04, 3) for s in data}
    w, hot = choose(groups, down, 0, hot)
    assert w["pullback"] and not hot
    assert not choose(groups, down, 0, hot)[0]["pullback"]


def test_missing_benchmark_does_not_silently_return_cash():
    import pytest

    with pytest.raises(ValueError):
        choose({"A": {"600001"}}, {}, float("nan"), set())


def test_daily_status_retains_last_known_without_future():
    import pandas as pd
    import pytest

    from scripts.compare_hype import DailyStatus

    days = pd.bdate_range("2024-01-02", periods=3)

    class Fake:
        def get_status(self, start, end):
            return pd.DataFrame(
                {
                    "symbol": ["600001"] * 2,
                    "trade_date": days[[0, 2]],
                    "is_st": [False, True],
                    "is_suspended": False,
                }
            )

    cached = DailyStatus(Fake(), days)
    assert not cached.get_status(days[0], days[1]).is_st.any()
    assert cached.get_status(days[0], days[2]).is_st.all()
    with pytest.raises(ValueError):
        cached.get_status(days[0], days[0])


def test_replay_records_candidate_even_if_account_is_flat():
    import pandas as pd

    from scripts.compare_hype import Trial

    date = pd.Timestamp("2024-01-04")
    trial = Trial(benchmark=pd.Series(100.0, index=[date]))
    trial.variant = "early"
    trial.schedule = {date: {"early": ["600001"]}}
    trial.restore_cooldown(1)
    trial.observe_equity(date, pd.Series(dtype=float))
    target = trial.generate_target(date, pd.DataFrame(), ["600001"])
    assert not target.weights
    row = trial.signal_log[0]
    assert row["triggered"] and not row["selected"] and row["rank"] == 1
