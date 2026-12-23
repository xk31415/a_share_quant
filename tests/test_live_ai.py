import pandas as pd
import pytest

from a_share_quant.strategies.ai_live import intervals, rebalance_days


def test_anchor():
    days = pd.bdate_range("2025-12-31", periods=14)
    assert rebalance_days(days).equals(days[10:])
    with pytest.raises(ValueError):
        rebalance_days(days[1:])


def test_exit_is_exclusive():
    a = [
        {
            "stock_code": "000001",
            "time_in": "2026-01-01",
            "time_out": "2026-01-03",
            "plate_code": "885728",
        }
    ]
    assert intervals(a, "885728", "2026-01-02") == {"000001"}
    assert not intervals(a, "885728", "2026-01-03")
    with pytest.raises(ValueError):
        intervals(a, "885756", "2026-01-02")


def test_matches_deployed_weights_and_cash():
    from pathlib import Path

    from a_share_quant.data.loader import LocalFileProvider
    from a_share_quant.strategies.ai_live import decide
    from a_share_quant.universe.builder import UniverseBuilder, UniverseRules
    from scripts.ai_main import MAP, H, indices, period
    from scripts.live_signal_hype import live_excluded_symbols

    path = Path("results/ai_chain/2026/full/signals.csv")
    if not path.exists():
        pytest.skip("local AI research run required")
    folder, days, _ = period("2026")
    rules = UniverseRules.from_yaml(Path("config/universe.yaml"))
    builder = UniverseBuilder(LocalFileProvider(Path("data") / folder), rules)
    bars = pd.read_parquet(Path("data") / folder / "bars.parquet")
    bars.trade_date = pd.to_datetime(bars.trade_date)
    m = pd.read_csv(H / "themes.csv", dtype=str)
    m = m[m.theme.isin(MAP)].copy()
    m["chain"] = m.theme.map(MAP)
    x = indices(days)
    signals = pd.read_csv(path, dtype={"symbol": str})

    def source(idx, window):
        return x.loc[idx], {
            d: m[(m.start_date <= str(d.date())) & (m.end_date >= str(d.date()))]
            .groupby("chain")
            .symbol.agg(set)
            .to_dict()
            for d in window
        }

    for day in ["2025-12-31", "2026-01-05", "2026-12-11"]:
        w, info = decide(
            days[days <= day],
            bars,
            builder,
            live_excluded_symbols(rules.excluded_symbols),
            source,
        )
        expected = (
            signals[(signals.trade_date == day) & signals.selected]
            .set_index("symbol")
            .weight.to_dict()
        )
        assert w == pytest.approx(expected)
        if day == "2026-12-11":
            assert info["gate"] == 0
        else:
            assert len(w) > 0


def test_ai_starts_with_independent_account_state():
    import tempfile
    from pathlib import Path

    from scripts import live_auto
    from scripts.live_signal_hype import load_cooldown_state

    cfg = live_auto.config()
    assert cfg["strategy"] == "dualguardrisk" and cfg["position"] == 1
    assert cfg["out_dir"] == "live/dualguardrisk"
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "circuit_cooldown.json").write_text(
            '{"date":"2026-12-11","cooldown_left":4}'
        )
        assert load_cooldown_state(base / "dualguardrisk", "2026-12-14") == 0
