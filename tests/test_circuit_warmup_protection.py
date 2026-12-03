"""暖机期熔断保护：不足 lookback 个点时也要按已有数据评估回撤。

2026-12-03 实盘事故：净值表从 10-20 开始，到 11-24 才凑满 20 个点，
期间 observe_equity 一路返回 circuit_warmup、不做任何回撤检查。
11-16→11-25 最陡的一段下跌正好落在这段真空里，熔断 11-25 才生效。
"""
import pandas as pd
import pytest

from a_share_quant.strategies.hype_watch import HypeWatchParams, HypeWatchStrategy


def _params(**kw) -> HypeWatchParams:
    base = dict(
        circuit_enabled=True,
        circuit_lookback=20,
        circuit_max_drawdown=-0.08,
        circuit_cooldown_days=3,
        min_limitup_count=3,
        min_theme_members=3,
        pool_size=3,
        max_themes=3,
    )
    base.update(kw)
    return HypeWatchParams(**base)


def _strat(dates, **kw):
    return HypeWatchStrategy(
        params=_params(**kw),
        benchmark=pd.Series(1000.0, index=pd.DatetimeIndex(dates)))


def test_short_history_trips_when_drawdown_exceeds_threshold():
    """3 个点（远不足 20）跌破 -8% 也必须熔断——这是本次修复的核心。"""
    dates = pd.bdate_range("2024-01-02", periods=3)
    eq = pd.Series([100.0, 100.0, 91.0], index=dates)
    s = _strat(dates)
    s.observe_equity(dates[-1], eq)
    assert s._circuit_reason == "circuit_breaker"
    assert s._circuit_flat is True
    assert s.cooldown_left == 3


def test_short_history_below_threshold_stays_open():
    """短序列也不能一有波动就熔断：-7% 应放行，避免误伤。"""
    dates = pd.bdate_range("2024-01-02", periods=3)
    eq = pd.Series([100.0, 100.0, 93.0], index=dates)
    s = _strat(dates)
    s.observe_equity(dates[-1], eq)
    assert s._circuit_reason != "circuit_breaker"
    assert s._circuit_flat is False


def test_too_few_points_still_waits():
    """不足最小点数（默认 3）时没有可信峰值，仍然 warmup，不硬猜。"""
    dates = pd.bdate_range("2024-01-02", periods=2)
    eq = pd.Series([100.0, 91.0], index=dates)
    s = _strat(dates)
    s.observe_equity(dates[-1], eq)
    assert s._circuit_reason == "circuit_warmup"
    assert s._circuit_flat is False


def test_warmup_uses_all_available_points_not_a_fixed_short_window():
    """峰值出现在第 1 个点、第 5 个点回撤 -9%：用全部 5 点才算得出来。"""
    dates = pd.bdate_range("2024-01-02", periods=5)
    eq = pd.Series([100.0, 98.0, 97.0, 96.0, 91.0], index=dates)
    s = _strat(dates)
    s.observe_equity(dates[-1], eq)
    assert s._circuit_reason == "circuit_breaker"


def test_full_lookback_behavior_unchanged():
    """满 20 点时窗口取法不变：-7.9% 不触发、-8% 触发。"""
    dates = pd.bdate_range("2024-01-02", periods=20)
    eq = pd.Series(100.0, index=dates)
    almost = eq.copy()
    almost.iloc[-1] = 92.1
    s = _strat(dates)
    s.observe_equity(dates[-1], almost)
    assert s._circuit_reason != "circuit_breaker"

    hit = eq.copy()
    hit.iloc[-1] = 92.0
    s2 = _strat(dates)
    s2.observe_equity(dates[-1], hit)
    assert s2._circuit_reason == "circuit_breaker"


def test_real_incident_window_would_have_tripped_earlier():
    """事故复现：截至 11-20 只有 16 个点、回撤 -11.9%，旧代码不评估，新代码应熔断。"""
    data = """2026-10-20,1000000.0
2026-10-27,1000000.0
2026-10-28,1023531.12
2026-10-29,1030831.82
2026-10-30,990495.83
2026-11-02,1019407.83
2026-11-03,1010707.82
2026-11-04,1035295.82
2026-11-05,1020395.36
2026-11-06,998212.42
2026-11-09,1005921.49
2026-11-10,1005297.37
2026-11-11,1026071.74
2026-11-12,1024895.67
2026-11-13,1030385.18
2026-11-16,986847.04
2026-11-19,930354.13
2026-11-20,912026.81"""
    rows = [line.split(",") for line in data.splitlines()]
    dates = pd.DatetimeIndex([pd.Timestamp(r[0]) for r in rows])
    eq = pd.Series([float(r[1]) for r in rows], index=dates)
    s = _strat(dates)
    s.observe_equity(dates[-1], eq)
    assert s._circuit_reason == "circuit_breaker", "11-20 回撤 -11.9%，不该裸奔到第 20 个点"


def test_min_points_validation():
    """最小点数必须 >= 2 且 <= lookback，否则要么恒不触发、要么暖机形同虚设。"""
    with pytest.raises(ValueError, match="circuit_min_points"):
        _params(circuit_min_points=1)
    with pytest.raises(ValueError, match="circuit_min_points"):
        _params(circuit_lookback=4, circuit_min_points=5)
