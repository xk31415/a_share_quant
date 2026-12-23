"""Regression coverage for the simulated jointrisk deployment."""

import pandas as pd
import pytest


def test_independent_cooldown_restarts_without_losing_long_peak():
    from a_share_quant.strategies.jointrisk import risk_window, scale

    eq = pd.Series(
        [100, 100, 80, 80, 80, 80, 80, 80, 80, 70],
        index=pd.bdate_range("2026-01-01", periods=10),
    )
    for i, left in enumerate([0, 0, 0, 4, 3, 2, 1, 0, 0, 0]):
        window, remaining = risk_window(eq.iloc[: i + 1])
        assert remaining == left
    assert window.index[0] == eq.index[6]
    assert scale(-0.04, -0.16) == 0.5
    assert scale(-0.065, -0.22) == 0.25
    assert scale(-0.04, 0) == 0.75
    assert scale(-0.06, 0) == 0.5
    assert scale(None, 0) == 1
    with pytest.raises(ValueError):
        risk_window(eq.iloc[::-1])


def test_adaptive_weights_and_filter():
    from a_share_quant.strategies.jointrisk import targets, filter_orders
    from scripts.ai_hybrid import weights

    sleeves = [{str(i * 9 + j): (j // 3, 0.3) for j in range(9)} for i in range(5)]
    event = {"a": ("x", 0.2)}
    for gate in [0, 0.5, 1]:
        assert targets(sleeves, event, gate, 0.48) == weights(
            "jointrisk", sleeves, event, gate, 0.48
        )
    orders = [
        dict(symbol=s, amount=v, side=side, shares=100)
        for s, v, side in [
            ("a", 999, "buy"),
            ("b", 999, "sell"),
            ("c", 999, "sell"),
            ("d", 999, "buy"),
            ("e", 1000, "sell"),
        ]
    ]
    actual = filter_orders(orders, dict(a=200, b=200, c=100, e=200), 100000)
    assert [r["symbol"] for r in actual] == ["c", "d", "e"]


def test_jointrisk_replay_matches_research():
    from pathlib import Path
    from scripts.ai_main import period, indices, H, MAP
    from scripts.live_signal_hype import live_excluded_symbols
    from a_share_quant.data.loader import LocalFileProvider
    from a_share_quant.universe.builder import UniverseRules
    from a_share_quant.strategies.jointrisk import (
        decide_joint,
        replay_builder,
        risk_window,
        scale,
    )

    p = Path("results/ai_hybrid/2026/jointrisk_0")
    if not p.exists():
        pytest.skip("requires local hybrid results")
    folder, days, offset = period("2026")
    provider = LocalFileProvider(Path("data") / folder)
    rules = UniverseRules.from_yaml(Path("config/universe.yaml"))
    x = indices(days)
    m = pd.read_csv(H / "themes.csv", dtype=str)
    m = m[m.theme.isin(MAP)].copy()
    m["chain"] = m.theme.map(MAP)

    def source(idx, window):
        return x.loc[idx], {
            d: m[(m.start_date <= str(d.date())) & (m.end_date >= str(d.date()))]
            .groupby("chain")
            .symbol.agg(set)
            .to_dict()
            for d in window
        }

    signal = pd.read_csv(p / "signals.csv", dtype={"symbol": str})
    eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    bars = pd.read_parquet(Path("data") / folder / "bars.parquet")
    bars.trade_date = pd.to_datetime(bars.trade_date)
    state = pd.read_csv(p.parent / "state.csv", index_col=0, parse_dates=True)
    active = state.loc[
        state.index.isin(pd.to_datetime(signal[signal.selected].trade_date))
    ]
    for d in [active[active.gate == g].index[j] for g in [1, 0.5] for j in [0, -1]] + [
        days[-1]
    ]:
        ds = days[days <= d]
        w, info = decide_joint(
            ds,
            bars,
            replay_builder(provider, rules, ds),
            live_excluded_symbols(rules.excluded_symbols),
            source,
        )
        trace = eq.iloc[offset:].loc[:d]
        window, left = risk_window(trace)
        assert left == 0
        factor = scale(
            trace.iloc[-1] / window.tail(30).max() - 1,
            trace.iloc[-1] / trace.tail(120).max() - 1,
        )
        expected = (
            signal[(signal.trade_date == str(d.date())) & signal.selected]
            .set_index("symbol")
            .weight.to_dict()
        )
        assert info["gate"] == state.loc[d, "gate"]
        assert {s: v * factor for s, v in w.items()} == pytest.approx(expected)


def test_dualguardrisk_replay_matches_research():
    from pathlib import Path
    from scripts.ai_main import period, indices, H, MAP
    from scripts.live_signal_hype import live_excluded_symbols
    from a_share_quant.data.loader import LocalFileProvider
    from a_share_quant.universe.builder import UniverseRules
    from a_share_quant.strategies.jointrisk import (
        decide_joint,
        replay_builder,
        risk_window,
        scale,
    )

    p = Path("results/core_defense/2026/dualguardrisk_0")
    if not p.exists():
        pytest.skip("requires local hybrid results")
    folder, days, offset = period("2026")
    provider = LocalFileProvider(Path("data") / folder)
    rules = UniverseRules.from_yaml(Path("config/universe.yaml"))
    x = indices(days)
    m = pd.read_csv(H / "themes.csv", dtype=str)
    m = m[m.theme.isin(MAP)].copy()
    m["chain"] = m.theme.map(MAP)

    from functools import lru_cache

    @lru_cache(None)
    def panel(d):
        day = str(d.date())
        return (
            m[(m.start_date <= day) & (m.end_date >= day)]
            .groupby("chain")
            .symbol.agg(set)
            .to_dict()
        )

    def source(idx, window):
        return x.loc[idx], {d: panel(d) for d in window}

    signal = pd.read_csv(p / "signals.csv", dtype={"symbol": str})
    eq = pd.read_csv(p / "equity_curve.csv", index_col=0, parse_dates=True).equity
    bars = pd.read_parquet(Path("data") / folder / "bars.parquet")
    bars.trade_date = pd.to_datetime(bars.trade_date)
    state = pd.read_csv(p.parent / "filters.csv", index_col=0, parse_dates=True)
    from a_share_quant.strategies.dualguardrisk import decide_dual

    for d in pd.to_datetime(
        ["2026-05-20", "2026-07-02", "2026-08-27", "2026-09-23", "2026-12-11"]
    ):
        ds = days[days <= d]
        w, info = decide_dual(
            ds,
            bars,
            replay_builder(provider, rules, ds),
            live_excluded_symbols(rules.excluded_symbols),
            source,
        )
        trace = eq.iloc[offset:].loc[:d]
        window, left = risk_window(trace)
        assert left == 0
        factor = scale(
            trace.iloc[-1] / window.tail(30).max() - 1,
            trace.iloc[-1] / trace.tail(120).max() - 1,
        )
        expected = (
            signal[(signal.trade_date == str(d.date())) & signal.selected]
            .set_index("symbol")
            .weight.to_dict()
        )
        for key in ["top", "confirm", "protect", "breadth"]:
            assert info[key] == pytest.approx(state.loc[d, key])
        shadow, _ = decide_joint(
            ds,
            bars,
            replay_builder(provider, rules, ds),
            live_excluded_symbols(rules.excluded_symbols),
            source,
        )
        assert info["shadow"]["weights"] == pytest.approx(shadow)
        assert info["gate"] == state.loc[d, "gate"]
        assert {s: v * factor for s, v in w.items()} == pytest.approx(expected)


def test_dualguardrisk_default_and_dry_run_isolation():
    from scripts.live_auto import config, dry_trade_root

    cfg = config()
    assert dry_trade_root(cfg) == "live/_dryrun/dualguardrisk"
    assert dry_trade_root({"strategy": "ai_full"}) == "live/_dryrun/ai_full"
    assert dry_trade_root({"strategy": "hype_watch"}) == "live/_dryrun"
    assert (cfg["strategy"], cfg["out_dir"], cfg["holdings"], cfg["fills_dir"]) == (
        "dualguardrisk",
        "live/dualguardrisk",
        "live/dualguardrisk/holdings.csv",
        "fills/dualguardrisk",
    )
    assert cfg["position"] == 1 and cfg["slippage_rate"] == 0.00075


@pytest.mark.parametrize("name", ["dualguardrisk", "jointrisk"])
def test_adaptive_dispatch_and_settlement(tmp_path, monkeypatch, name):
    """Exercise both stage entry points without connecting to the broker."""
    import io, json
    from types import SimpleNamespace
    from scripts import live_auto as a

    cfg = a.config()
    cfg.update(
        strategy=name,
        out_dir=f"live/{name}",
        holdings=f"live/{name}/holdings.csv",
        fills_dir=f"fills/{name}",
    )
    active = name
    monkeypatch.setattr(a, "ROOT", tmp_path)
    calls = []
    header = "symbol,side,shares,price,amount,note\n"

    def step(name, cmd, *args, **kwargs):
        calls.append(name)

        def option(key):
            return tmp_path / cmd[cmd.index(key) + 1]

        if name == "pull-holdings":
            cash = option("--cash-out")
            cash.parent.mkdir(parents=True, exist_ok=True)
            assert cash.parent == tmp_path / f"live/_dryrun/{active}"
            cash.write_text("100000")
        elif name == f"live_signal[{active}]":
            assert f"--{active}" in cmd and "--ai-full" not in cmd
            assert option("--out-dir") == tmp_path / f"live/_dryrun/{active}"
            bundle = option("--out-dir") / "day"
            bundle.mkdir()
            (bundle / "orders.csv").write_text(header)
            (bundle / "summary.json").write_text(
                json.dumps(
                    {
                        "strategy": active,
                        "ai": {"gate": 0},
                        "run_id": kwargs["extra_env"]["AI_RUN_ID"],
                    }
                )
            )
        elif name == "place-orders(dry-run)":
            assert "--dry-run" in cmd and "--require-cap" in cmd
            assert (
                option("--orders").parent.parent == tmp_path / f"live/_dryrun/{active}"
            )
        elif name == "pull-fills":
            assert option("--out").parent == tmp_path / f"fills/{active}"
        elif name == "reconcile":
            assert option("--orders") == prod / "no_submission.csv"
            assert option("--save-holdings") == tmp_path / f"live/{active}/holdings.csv"
        else:
            pytest.fail(name)
        return 0

    monkeypatch.setattr(a, "run_step", step)
    monkeypatch.setattr(a, "run_step_retry", step)
    assert a.stage_trade(cfg, io.StringIO(), SimpleNamespace(dry_run=True)) == 0
    assert calls == ["pull-holdings", f"live_signal[{active}]", "place-orders(dry-run)"]
    prod = tmp_path / cfg["out_dir"] / "day"
    assert not prod.parent.exists()
    prod.mkdir(parents=True)
    (prod / "orders.csv").write_text(header)
    (prod / "no_submission.csv").write_text(header)
    summary = prod / "summary.json"
    for meta in [
        {"strategy": "ai_full"},
        {"strategy": "jointrisk" if active == "dualguardrisk" else "dualguardrisk"},
        {},
    ]:
        summary.write_text(json.dumps(meta))
        assert a.stage_settle(cfg, io.StringIO(), SimpleNamespace(dry_run=False)) == 2
        assert "reconcile" not in calls
    summary.write_text(json.dumps({"strategy": active}))
    assert a.stage_settle(cfg, io.StringIO(), SimpleNamespace(dry_run=False)) == 0
    assert calls[-1] == "reconcile"
