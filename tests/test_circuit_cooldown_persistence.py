"""断路器 cooldown 跨进程持久化：实盘每天新建策略实例，倒计时不能天天归零。

回测里同一个策略实例跨天调用，_cooldown_left 天然递减；实盘 live_signal_hype
每次起新进程、新实例，必须把剩余天数落盘、次日恢复，否则 cooldown 形同虚设
（2026-12-03 实测：每日 signal_log 全是 circuit_breaker，从无 circuit_cooldown）。
"""
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = str(ROOT / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from a_share_quant.strategies.hype_watch import (  # noqa: E402
    HypeWatchParams, HypeWatchStrategy)
import live_signal_hype as hype  # noqa: E402

from test_hype_watch import _bench, _params  # noqa: E402


def _bars_at_limit(dates, symbols=("600001", "600002", "600003")):
    """构造最后一天全涨停的 bars，让规则本身会选出票（否则测不出 cooldown 是否压住开仓）。"""
    rows = []
    for d in dates:
        for s in symbols:
            rows.append({
                "trade_date": d, "symbol": s, "open": 10.0, "high": 11.0,
                "low": 10.0, "close": 11.0, "adj_close": 11.0,
                "volume": 1e6, "amount": 1e8, "pre_close": 10.0,
                "limit_up": 11.0, "limit_down": 9.0,
                "is_st": False, "suspended": False,
                "industry": "测试题材",
            })
    return pd.DataFrame(rows)


def test_restore_cooldown_makes_a_fresh_instance_honor_prior_countdown():
    """新实例注入剩余天数后，即使权益已恢复，也必须走 cooldown 继续空仓。"""
    dates = pd.bdate_range("2024-01-02", periods=20)
    symbols = ["600001", "600002", "600003"]
    bars = _bars_at_limit(dates, symbols)
    params = _params(circuit_enabled=True, circuit_lookback=20,
                     circuit_max_drawdown=-0.08, circuit_cooldown_days=5)

    # 昨天：新策略实例触发熔断，generate_target 把倒计时从 5 减到 4。
    yesterday = HypeWatchStrategy(params=params, benchmark=_bench(dates))
    eq = pd.Series(100.0, index=dates)
    eq.iloc[-1] = 90.0
    yesterday.observe_equity(dates[-1], eq)
    yesterday.generate_target(dates[-1], bars, symbols)
    assert yesterday.cooldown_left == 4

    # 今天：全新进程/实例，只恢复"剩 4 天"；权益已创新高，仍须冷却。
    today = HypeWatchStrategy(params=params, benchmark=_bench(dates))
    today.restore_cooldown(yesterday.cooldown_left)
    assert today.cooldown_left == 4
    recovered = pd.Series(200.0, index=dates)
    today.observe_equity(dates[-1], recovered)
    target = today.generate_target(dates[-1], bars, symbols)
    assert today._circuit_reason == "circuit_cooldown"
    assert target.weights == {}
    assert today.cooldown_left == 3


def test_restore_cooldown_rejects_negative_and_non_int():
    params = _params(circuit_enabled=True)
    strat = HypeWatchStrategy(params=params, benchmark=_bench(pd.bdate_range("2024-01-02", periods=3)))
    for bad in (-1, -5):
        with pytest.raises(ValueError, match="cooldown"):
            strat.restore_cooldown(bad)
    with pytest.raises((ValueError, TypeError)):
        strat.restore_cooldown("3")
    assert strat.cooldown_left == 0


def test_cooldown_state_roundtrip_and_negative_is_rejected(tmp_path):
    """状态文件写读对称；损坏/负数必须显式拒绝，不能静默当 0 绕过熔断。"""
    hype.save_cooldown_state(tmp_path, as_of="2026-12-03", days=4)
    assert (tmp_path / hype.COOLDOWN_STATE).exists()
    assert hype.load_cooldown_state(tmp_path, as_of="2026-12-03") == 4

    (tmp_path / hype.COOLDOWN_STATE).write_text("broken-json", encoding="utf-8")
    with pytest.raises(SystemExit, match="cooldown"):
        hype.load_cooldown_state(tmp_path, as_of="2026-12-03")

    hype.save_cooldown_state(tmp_path, as_of="2026-12-03", days=0)
    assert hype.load_cooldown_state(tmp_path, as_of="2026-12-03") == 0
    with pytest.raises(ValueError, match="days"):
        hype.save_cooldown_state(tmp_path, as_of="2026-12-03", days=-1)


def test_cooldown_state_is_per_out_dir_so_dryrun_cannot_touch_production(tmp_path):
    """演练把 out_dir 指到 _dryrun，状态必须跟着 out_dir 走，不污染生产。"""
    prod = tmp_path / "live"
    dry = tmp_path / "live" / "_dryrun"
    hype.save_cooldown_state(prod, as_of="2026-12-03", days=4)
    hype.save_cooldown_state(dry, as_of="2026-12-03", days=0)
    assert hype.load_cooldown_state(prod, as_of="2026-12-03") == 4
    assert hype.load_cooldown_state(dry, as_of="2026-12-03") == 0


def test_stale_cooldown_state_is_rejected(tmp_path):
    """状态文件日期晚于本次信号日 → 时钟/目录错乱，拒绝而不是猜。"""
    hype.save_cooldown_state(tmp_path, as_of="2026-12-05", days=3)
    with pytest.raises(SystemExit, match="未来|晚于"):
        hype.load_cooldown_state(tmp_path, as_of="2026-12-03")


def test_save_cooldown_state_uses_atomic_replace(tmp_path):
    """写入用临时文件 + replace，避免中途断电留下半截 JSON 把卷成损坏。"""
    src = tmp_path / "payload.json"
    src.write_text('{"cooldown_left": 4, "date": "2026-12-03"}', encoding="utf-8")
    dst = tmp_path / hype.COOLDOWN_STATE
    hype.atomic_write(dst, src.read_text(encoding="utf-8"))
    assert json.loads(dst.read_text(encoding="utf-8"))["cooldown_left"] == 4
    assert not list(tmp_path.glob("*.tmp"))


def test_main_wires_restore_before_observe_and_save_after_bundle():
    """main 需要数据目录才能跑，守住接线顺序：先恢复再评估，bundle 写成才落盘。

    顺序错了会出现两种静默失效：restore 在 observe 之后 → 本该 cooldown 的天
    被重新评估成 breaker；save 在 wrote 判断之前 → dry-run 也扣掉 cooldown。
    """
    src = (ROOT / "scripts" / "live_signal_hype.py").read_text(encoding="utf-8")
    i_restore = src.index("strategy.restore_cooldown(restored_days)")
    i_observe = src.index("strategy.observe_equity(as_of, equity_hist)")
    i_wrote = src.index("if not wrote:")
    i_save = src.index("save_cooldown_state(out_dir", i_wrote)
    assert i_restore < i_observe, "restore 必须在 observe_equity 之前"
    assert i_wrote < i_save, "save 必须在 bundle 写成功之后"
    assert "load_cooldown_state(out_dir" in src[:i_restore]
