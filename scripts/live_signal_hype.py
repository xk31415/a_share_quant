"""观察池策略实盘信号桥接：把 hype_watch 的目标权重转成委托单。

为什么不改 hype_watch.py
------------------------
`hype_watch.py` 的 `paper_only` 是硬锁（必须为 True）。**这个锁不该被拆**。
本脚本是独立的桥接层：只调 `generate_target()` 拿权重，然后走 `diff_orders()`
出委托单。这不是买卖建议，也不表示规则已通过研究判定。

题材来源
--------
hype_watch 的纯规则路径需要题材成员。本脚本按优先级取：
1. `--themes`（CSV，symbol,theme,start_date[,end_date]）—— 正确做法
2. `instruments.industry` —— 静态分类代理。只允许 as_of 等于数据最后一个
   交易日（当天仿真）。更早的日期直接拒绝：用现在的行业回放历史是前视。

股票池与 live_signal.py 同一套 universe.yaml：板块白名单、上市天数、
ST/停牌/退市。指数代码 000300 始终排除。000852 是基准也是石化机械，
不因为当基准就被剔出股票池。

断路器
------
hype_watch 的 `observe_equity` 由引擎调用。实盘没有引擎，这里维护
`live/equity_history.csv`（账户估值：现金 + 持仓市值），每次出信号前喂给策略。
`--dry-run` 不写这个文件，也不写 orders.csv。

用法
----
    python scripts/live_signal_hype.py --data-dir data/processed_2025_2026 \
        --cash 1000000 --holdings live/holdings.csv \
        --as-of 2026-10-24 --out-dir live

输出与 live_signal.py 一致：live/<as_of>/orders.csv
没传 --position 时读 config/live.yaml 的 position，不默认满仓。
数据距今超过 15 天拒绝出单（与 live_signal.py 相同）。
"""
from __future__ import annotations

import argparse
import json
import os
import traceback
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from a_share_quant.data.loader import LocalFileProvider  # noqa: E402
from a_share_quant.live.signal import (  # noqa: E402
    DEFAULT_LOT_SIZE,
    DEFAULT_MIN_TRADE_VALUE,
    diff_orders,
    unique_run_dir,
)
from a_share_quant.strategies.hype_watch import (  # noqa: E402
    HypeWatchParams,
    HypeWatchStrategy,
    PAPER_DISCLAIMER,
    load_theme_map_csv,
)
from a_share_quant.universe.builder import UniverseBuilder, UniverseRules  # noqa: E402

EQ_HISTORY = "equity_history.csv"
# cooldown 跨进程状态：跟 out_dir 走，演练的 out_dir=live/_dryrun 天然隔离生产。
# 回测不用这个文件——同一个策略实例跨天递减，落盘只服务每天新进程的实盘。
COOLDOWN_STATE = "circuit_cooldown.json"
# 与 scripts/live_signal.py 的 MAX_STALE_DAYS 相同；测试锁住这两个常数。
MAX_STALE_DAYS = 15
MIN_UNIVERSE = 200


def atomic_write(path: Path, text: str) -> None:
    """临时文件 + replace：中途断电不会留下半截 JSON 把状态文件写坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_cooldown_state(out_dir: Path, as_of: str, days: int, *, before=None) -> None:
    """落盘剩余冷静期。days 必须非负整数，拒绝绕过冷却的各种写法。"""
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError(f"cooldown days 必须是非负整数，收到 {days!r}")
    payload = json.dumps(
        {"date": str(as_of), "cooldown_left": int(days), **({} if before is None else {"before": before})},
        ensure_ascii=False, indent=1)
    atomic_write(out_dir / COOLDOWN_STATE, payload)


def load_cooldown_state(out_dir: Path, as_of: str) -> int:
    """读剩余冷静期。文件不存在视作 0（首次运行）；损坏或日期错乱显式拒绝。"""
    path = out_dir / COOLDOWN_STATE
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise SystemExit(
            f"cooldown 状态文件损坏：{path}（{exc}）。"
            "不要删文件绕过熔断；确认后手工修正 date 与 cooldown_left 两个字段。")
    days = data.get("cooldown_left") if isinstance(data, dict) else None
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise SystemExit(
            f"cooldown 状态文件字段非法：{path} 的 cooldown_left={days!r}，必须是非负整数。")
    saved = str(data.get("date", ""))
    today = str(as_of)
    import datetime
    try:
        if datetime.date.fromisoformat(saved).isoformat() != saved:
            raise ValueError
    except ValueError:
        raise SystemExit("cooldown 日期非法")
    if "before" in data and (type(data["before"]) is not int or
                             data["before"] not in ({days + 1} if days else {0, 1})):
        raise SystemExit("cooldown 计数不一致")
    if saved > today:
        raise SystemExit(
            f"cooldown 状态文件日期（{saved}）晚于本次信号日（{today}），"
            f"目录或时钟错乱，拒绝出信号。")
    return days


def _load_holdings(path: str | None) -> dict[str, int]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"持仓文件不存在：{p}")
    from a_share_quant.live.book import read_holdings
    return read_holdings(p)


def _resolve_as_of(cal, requested: str | None) -> pd.Timestamp:
    """把 --as-of 落到数据集里真实存在的交易日。

    自动化按**执行日**跑（今天），而数据集里当天 bar 还没生成（08:30 当日尚未收盘），
    所以每个交易日都会回滚到上一交易日——这是设计，不是异常。两种回滚要分开说，
    否则「不是交易日」会让人以为交易日历坏了（2026-10-28 首跑实测，每天一条）：
      * ``ts`` 晚于数据最新日 -> 当日日线尚未生成，回滚（常态）
      * ``ts`` 在数据范围内却不在其中 -> 确实不是交易日（周末/假日/数据缺口）
    与 scripts/live_signal.py 的同名函数保持一致；测试锁住两处文案。
    """
    dates = cal.dates
    if requested:
        ts = pd.Timestamp(requested).normalize()
        if ts in cal:
            return ts
        earlier = dates[dates <= ts]
        if len(earlier) == 0:
            raise SystemExit(f"--as-of {requested} 早于数据起点 {dates[0].date()}")
        latest = pd.Timestamp(dates[-1]).normalize()
        if ts > latest:
            print(f"[warn] 数据最新只到 {latest.date()}（{ts.date()} 的日线尚未生成），"
                  f"信号日取 {earlier[-1].date()}", flush=True)
        else:
            print(f"[warn] {requested} 不在数据集的交易日里（非交易日或数据缺口），"
                  f"信号日取 {earlier[-1].date()}", flush=True)
        return earlier[-1]
    return dates[-1]


def _latest_prices(bars: pd.DataFrame, symbols: set[str],
                   as_of: pd.Timestamp) -> dict[str, float]:
    """as_of 当日收盘价；当日没有的，取之前最近一个。停牌股给最后价。"""
    b = bars.loc[(bars["trade_date"] <= as_of) & (bars["symbol"].isin(symbols))]
    if b.empty:
        return {}
    b = b.sort_values("trade_date")
    last = b.groupby("symbol").last()
    return {str(s): float(r["close"]) for s, r in last.iterrows()}


def _load_bars(data_dir: Path) -> pd.DataFrame:
    p = data_dir / "bars.parquet"
    if not p.exists():
        raise SystemExit(f"缺 {p}")
    b = pd.read_parquet(p)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.normalize()
    b["symbol"] = b["symbol"].astype(str)
    return b


def _load_instruments(data_dir: Path) -> pd.DataFrame:
    p = data_dir / "instruments.parquet"
    if not p.exists():
        raise SystemExit(f"缺 {p}")
    inst = pd.read_parquet(p)
    inst["symbol"] = inst["symbol"].astype(str)
    return inst


def _load_benchmark(data_dir: Path, code: str) -> pd.Series:
    p = data_dir / "benchmark.csv"
    if not p.exists():
        raise SystemExit(f"缺 {p}。hype_watch 的超额门槛需要基准序列。")
    df = pd.read_csv(p, dtype={"symbol": str})
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    rows = df.loc[df["symbol"] == code]
    if rows.empty:
        raise SystemExit(f"benchmark.csv 里没有 {code}")
    s = rows.set_index("trade_date")["close"].sort_index()
    s.index = s.index.normalize()
    if s.index.has_duplicates:
        raise SystemExit("基准日期重复")
    s = s.dropna()
    return s


def _build_theme_map_from_instruments(inst: pd.DataFrame) -> pd.DataFrame:
    """用 instruments.industry 当题材代理。

    实盘只看当天，静态分类没有前视问题。回测不要用这个路径。
    """
    if "industry" not in inst.columns:
        raise SystemExit(
            "instruments 没有 industry 列，也未提供 --themes。"
            "纯规则路径必须有题材成员——请提供 themes.csv（symbol,theme,start_date）。")
    rows = []
    for r in inst.itertuples(index=False):
        ind = getattr(r, "industry", None)
        if pd.isna(ind) or not str(ind).strip():
            continue
        ld = getattr(r, "list_date", None)
        dd = getattr(r, "delist_date", None)
        rows.append({
            "symbol": str(r.symbol),
            "theme": str(ind).strip(),
            "start_date": ld if pd.notna(ld) else pd.Timestamp("2010-01-01"),
            "end_date": dd if dd is not None and pd.notna(dd) else pd.NaT,
        })
    df = pd.DataFrame(rows)
    print(f"[info] 题材代理：instruments.industry，{df['theme'].nunique()} 个行业 / "
          f"{len(df)} 只。静态分类有前视（实盘无碍，回测勿用）。")
    return df


def _load_equity_history(path: Path) -> pd.Series:
    if not path.exists():
        return pd.Series(dtype="float64")
    df = pd.read_csv(path)
    if "trade_date" not in df.columns or "equity" not in df.columns:
        raise SystemExit("净值历史缺列")
    s = pd.Series(
        df["equity"].astype(float).values,
        index=pd.to_datetime(df["trade_date"]).dt.normalize(),
        name="equity")
    if s.index.has_duplicates or s.index.hasnans or not ((s > 0) & (s < float("inf"))).all():
        raise SystemExit("净值历史非法")
    return s.sort_index()


def live_excluded_symbols(excluded) -> list[str]:
    """与回测入口同一口径：universe.yaml 的剔除名单，并始终去掉 000300。

    基准代码 000852 同时是石化机械。指数价格在 benchmark.csv，
    不能因为当了基准就把这只股票剔出股票池。
    """
    out = [str(s) for s in (excluded or [])]
    if "000300" not in set(out):
        out.append("000300")
    return out


def assert_data_fresh(as_of, today=None, max_stale: int = MAX_STALE_DAYS) -> None:
    """数据过期就拒绝出单。与 live_signal.py 同一阈值。"""
    today_ts = (pd.Timestamp.today().normalize() if today is None
                else pd.Timestamp(today).normalize())
    stale_days = (today_ts - pd.Timestamp(as_of).normalize()).days
    if stale_days > max_stale:
        raise SystemExit(
            f"数据最后交易日 {pd.Timestamp(as_of).date()}，距今 {stale_days} 天 "
            f"（阈值 {max_stale}）。先用 update_dataset 更新数据，"
            f"不要用过期行情出单。")


def resolve_position(cli, configured) -> float:
    """命令行优先；否则用 live.yaml。两边都没有就拒绝，不默认满仓。"""
    if cli is not None:
        value = float(cli)
    elif configured is not None:
        value = float(configured)
    else:
        raise SystemExit(
            "请显式传 --position，或在 config/live.yaml 写 position。"
            "不会默认满仓。")
    if not 0.0 < value <= 1.0:
        raise SystemExit(f"position 必须在 (0, 1]，收到 {value}")
    return value


def account_capital(cash, capital_arg, held_value: float, fallback: float) -> float:
    """总资产。给了现金就用现金 + 持仓市值；否则用传入的总资产，不再把市值加一遍。"""
    if cash is not None:
        return float(cash) + float(held_value)
    if capital_arg is not None:
        return float(capital_arg)
    return float(fallback)


def require_prices(symbols, prices: dict, what: str) -> None:
    """缺价拒绝出单。静默跳过会把持仓估值算少，或把选中的票从委托里丢掉。"""
    missing = []
    for sym in symbols:
        px = prices.get(sym)
        if px is None or not (float(px) > 0.0):
            missing.append(str(sym))
    if missing:
        raise SystemExit(
            f"{what} {missing[:8]} 没有正的收盘价，拒绝出单。"
            f"请确认行情覆盖到这些代码。")


def refuse_static_theme_replay(as_of, last_date) -> None:
    """静态行业只能用于数据里的最后一个交易日。更早的 as_of 是前视。"""
    if pd.Timestamp(as_of).normalize() < pd.Timestamp(last_date).normalize():
        raise SystemExit(
            "as_of 早于数据最后一个交易日，不能用 instruments.industry 当题材。"
            "静态分类回放历史是前视。请传 --themes themes.csv（含 start_date）。")


def _append_equity(path: Path, ts: pd.Timestamp, equity: float) -> None:
    rows = _load_equity_history(path)
    # 追加或覆盖当日
    rows.loc[ts] = equity
    rows = rows.sort_index()
    out = pd.DataFrame({"trade_date": rows.index, "equity": rows.values})
    path.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(path, index=False, encoding="utf-8")


def write_live_bundle(*, dry_run: bool, date_dir: Path, orders_df: pd.DataFrame,
                      log_df: pd.DataFrame, summary: dict, eq_path: Path,
                      equity_ts, equity: float) -> bool:
    """写委托、信号日志和断路器用的权益。dry-run 什么都不写。"""
    if dry_run:
        return False
    date_dir.mkdir(parents=True, exist_ok=True)
    orders_df.to_csv(date_dir / "orders.csv", index=False, encoding="utf-8")
    log_df.to_csv(date_dir / "signal_log.csv", index=False, encoding="utf-8")
    (date_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    _append_equity(eq_path, pd.Timestamp(equity_ts), float(equity))
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="观察池策略实盘信号桥接")
    ap.add_argument("--data-dir", default="data/processed_2025_2026")
    ap.add_argument("--config", default="config/settings.yaml")
    ap.add_argument("--universe-config", default="config/universe.yaml")
    ap.add_argument("--live-config", default="config/live.yaml",
                    help="没传 --position 时读这里的 position")
    ap.add_argument("--themes", default=None,
                    help="题材成员 CSV（symbol,theme,start_date[,end_date]）。"
                         "不给则仅在数据最后一个交易日用 instruments.industry 当代理")
    ap.add_argument("--holdings", default=None, help="当前持仓 CSV（symbol,shares）")
    ap.add_argument("--cash", type=float, default=None, help="账户可用现金")
    ap.add_argument("--capital", type=float, default=None, help="账户总资产")
    ap.add_argument("--as-of", default=None, help="信号日（默认数据最后一个交易日）")
    ap.add_argument("--out-dir", default="live")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument("--position", type=float, default=None,
                    help="目标仓位 (0, 1]。缺省读 live.yaml，不默认 1")
    ap.add_argument("--ignore-quarter", action="store_true",
                    help="hype_watch 是日频，此参数无效（兼容 live_auto 调用）")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--ai-full", action="store_true")
    group.add_argument("--dualguardrisk", action="store_true")
    group.add_argument("--jointrisk", action="store_true")
    args = ap.parse_args()
    adaptive = args.jointrisk or args.dualguardrisk
    adaptive_name = "dualguardrisk" if args.dualguardrisk else "jointrisk"
    is_ai = args.ai_full or adaptive
    if adaptive and (Path(args.out_dir).name != adaptive_name or args.themes):
        ap.error(f"{adaptive_name} requires independent output and point-in-time themes")

    root = ROOT
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = root / data_dir
    if not data_dir.exists():
        raise SystemExit(f"数据目录不存在：{data_dir}")

    # ---- 数据 ----
    provider = LocalFileProvider(data_dir)
    cal = provider.get_calendar()
    as_of = _resolve_as_of(cal, args.as_of)
    assert_data_fresh(as_of)
    bars = _load_bars(data_dir)
    inst = _load_instruments(data_dir)

    # ---- 参数 ----
    import yaml
    settings = yaml.safe_load(
        (root / args.config).read_text(encoding="utf-8")) or {}
    live_cfg = {}
    live_path = root / args.live_config
    if live_path.exists():
        live_cfg = yaml.safe_load(live_path.read_text(encoding="utf-8")) or {}
    hw_cfg = settings.get("hype_watch") or {}
    params = HypeWatchParams.from_mapping(hw_cfg)
    position = resolve_position(args.position, live_cfg.get("position"))
    market = settings.get("market_rules") or {}
    lot_size = int(market.get("lot_size", 100))
    min_trade = 0 if is_ai else DEFAULT_MIN_TRADE_VALUE
    fallback_capital = float((settings.get("backtest") or {}).get(
        "initial_capital", 1_000_000))

    # ---- 股票池（与回测同一套规则，含科创板/北交所排除）----
    uni_path = root / args.universe_config
    rules = (UniverseRules.from_yaml(uni_path) if uni_path.exists()
             else UniverseRules())
    builder = UniverseBuilder(provider, rules)
    universe = builder.get_universe(as_of)
    for msg in list(builder.warnings) + list(builder.finalize_warnings()):
        print(f"[warn] {msg}", flush=True)
    if len(universe) < MIN_UNIVERSE:
        raise SystemExit(
            f"股票池只有 {len(universe)} 只，明显异常，拒绝出信号")
    print(f"股票池 {len(universe)} 只", flush=True)

    # ---- 题材 ----
    if is_ai:
        theme_map=None
    elif args.themes:
        tp = Path(args.themes)
        if not tp.is_absolute():
            tp = root / tp
        theme_map = load_theme_map_csv(tp)
        print(f"[info] 题材表：{tp}（{theme_map['theme'].nunique()} 个题材）")
    else:
        refuse_static_theme_replay(as_of, cal.dates[-1])
        theme_map = _build_theme_map_from_instruments(inst)

    # ---- 基准 ----
    bench_code = str(params.benchmark or "000852")
    # jointrisk uses the three technology indices inside decide_joint.
    if adaptive:
        from dataclasses import replace
        params = replace(params, min_theme_excess=None)
        benchmark = None
    else:
        benchmark = _load_benchmark(data_dir, bench_code)

    if params.excess_gate_active("rules"):
        pair = cal.dates[cal.dates <= as_of][-2:]
        values = benchmark.reindex(pair)
        if len(pair) != 2 or not ((values > 0) & (values < float("inf"))).all():
            raise SystemExit("基准缺信号日或前一交易日有效价格，拒绝出单")

    # ---- 排除指数代码，保留与指数撞码的个股（000852 = 石化机械）----
    excluded = live_excluded_symbols(rules.excluded_symbols)

    # ---- 策略 ----
    strategy_type = HypeWatchStrategy
    if is_ai:
        from a_share_quant.strategies.ai_live import LiveAI, decide
        from dataclasses import replace
        from gm.api import set_token
        from gm_bridge import _load_account
        set_token(_load_account()[0])
        params = replace(params, input_mode='rules')
        strategy_type = LiveAI
    strategy = strategy_type(
        params=params, theme_map=theme_map,
        benchmark=benchmark, excluded_symbols=excluded)

    if is_ai:
        days = cal.dates[cal.dates <= as_of]
        if adaptive:
            from a_share_quant.strategies.jointrisk import (
                decide_joint, replay_builder, risk_window, scale, filter_orders)
            if (params.circuit_enabled, params.circuit_lookback, params.circuit_min_points,
                    params.circuit_max_drawdown, params.circuit_cooldown_days) != (True, 30, 3, -0.08, 5):
                raise SystemExit(f"{adaptive_name} 断路参数与研究版不符")
            strategy.ai_name = adaptive_name
            builder = replay_builder(provider, rules, days)
            decide = decide_joint
            if args.dualguardrisk:
                from a_share_quant.strategies.dualguardrisk import decide_dual
                decide = decide_dual
        strategy.ai_weights, strategy.ai_info = decide(days, bars, builder, excluded)
        if adaptive:
            for msg in builder.warnings:
                print(f"[warn] {msg}", flush=True)
        print("AI", strategy.ai_info, flush=True)

    # ---- 断路器：喂历史权益 + 恢复跨进程 cooldown ----
    # 实盘每天新进程、新实例，_cooldown_left 不持久化就会天天归零（cooldown 形同虚设）。
    # 状态文件跟 out_dir 走：演练 out_dir=live/_dryrun，自然不碰生产状态。
    out_dir = root / args.out_dir
    eq_path = out_dir / EQ_HISTORY
    equity_hist = _load_equity_history(eq_path)
    # 执行日相同则重放当日决策，跨执行日才继续倒计时。
    state_key = (pd.Timestamp(args.as_of).strftime("%Y-%m-%d")
                 if args.as_of else as_of.strftime("%Y-%m-%d"))
    restored_days = load_cooldown_state(out_dir, state_key)
    if restored_days > 0:
        print(f"[info] 恢复断路器冷静期：剩 {restored_days} 个信号日", flush=True)
    holdings = _load_holdings(args.holdings) if args.holdings else {}
    need_prices = set(holdings)
    prices = _latest_prices(bars, need_prices, as_of)
    require_prices(holdings, prices, "持仓")
    # ---- 资金：现金 + 持仓市值。没给现金时用总资产，不再把市值加一遍 ----
    held_value = sum(sh * prices[s] for s, sh in holdings.items())
    capital = account_capital(
        args.cash, args.capital, held_value, fallback_capital)
    if args.cash is None and holdings:
        print(f"[warn] 未传 --cash，用总资产 {capital:,.0f} 出单；"
              f"持仓市值已经含在总资产里，不会再加一遍。"
              f"更可靠的是 --cash。", flush=True)

    import math
    if not math.isfinite(capital) or capital <= 0:
        raise SystemExit("账户估值非法")
    if adaptive:
        if eq_path.exists() != (out_dir / COOLDOWN_STATE).exists() or (
                eq_path.exists() and (equity_hist.empty or equity_hist.index[-1] > as_of)):
            raise SystemExit(f"{adaptive_name} 净值和冷静期状态异常")
    equity_hist.loc[as_of] = capital
    # Replay the pre-decision counter, including on the final flat day.
    state_file = out_dir / COOLDOWN_STATE
    if state_file.exists():
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if state["date"] == state_key:
            restored_days = state.get("before", restored_days + 1 if restored_days else 0)
    history = equity_hist
    if adaptive:
        history, remaining = risk_window(equity_hist)
        # Same-day replays recompute the trigger from the pre-decision history.
        if state_file.exists() and state["date"] != state_key and remaining != restored_days:
            raise SystemExit(f"{adaptive_name} 冷静期与净值回放不一致")
        restored_days = remaining
    strategy.restore_cooldown(restored_days)
    strategy.observe_equity(as_of, history)
    if adaptive:
        long_dd = float(capital / equity_hist.tail(120).max() - 1)
        factor = scale(strategy._last_dd, long_dd)
        strategy.ai_weights = {s: w * factor for s, w in strategy.ai_weights.items()}
        strategy.ai_info.update(short_dd=strategy._last_dd, long_dd=long_dd,
                                scale=factor, observations=len(equity_hist))

    # ---- 出信号 ----
    target = strategy.generate_target(as_of, bars, universe)
    weights = target.weights   # {symbol: weight}

    if weights and not args.themes and not is_ai:
        sectors = inst.loc[inst["symbol"].isin(weights), "industry"].dropna().unique()
        if len(sectors) == 1:
            strategy.warnings.append(
                f"观察池集中于同一行业 {sectors[0]}，目标占总资产 {sum(weights.values()) * position:.1%}。"
                "行业仅作题材代理，信号收益未经独立验证。")

    # ---- 价格 ----
    prices.update(_latest_prices(bars, set(weights), as_of))
    require_prices(weights, prices, "观察池")

    # ---- 权重 → 目标股数 ----
    target_shares: dict[str, int] = {}
    for sym, w in weights.items():
        px = prices[sym]
        amount = float(w) * capital * position
        shares = int(amount / px / lot_size) * lot_size
        if shares > 0:
            target_shares[sym] = shares

    # ---- 出委托 ----
    orders = diff_orders(target_shares, holdings, prices,
                         lot_size=lot_size, min_trade_value=min_trade)

    if adaptive:
        count = len(orders)
        orders = filter_orders(orders, holdings, capital)
        strategy.ai_info.update(filtered=count - len(orders), cooldown_left=strategy.cooldown_left)

    # 涨跌停不在这里拦：本策略的候选恰恰是涨停股，用信号日收盘价拦等于永远买不进
    # （2026-10-27 实测 3/3 被 blocked:limit_up）。判定在**下单时**做——
    # gm_bridge.place-orders 的执行日闸门，口径与 backtest/execution.py 一致。
    # orders.csv 是策略意图；实际发送的见 placement.csv。

    orders_df = pd.DataFrame(orders,
                             columns=["symbol", "side", "shares", "price",
                                      "amount", "note"]) if orders else pd.DataFrame(
        columns=["symbol", "side", "shares", "price", "amount", "note"])
    log_df = pd.DataFrame(strategy.signal_log)
    summary = {
        "as_of": as_of.isoformat(),
        "strategy": strategy.ai_name if adaptive else ("ai_full" if is_ai else "hype_watch"),
        "mode": strategy._mode,
        "pool_size": (45 if adaptive else 9) if is_ai else params.pool_size,
        "position": position,
        "weights": {k: round(v, 4) for k, v in weights.items()},
        "target_shares": target_shares,
        "capital": round(capital, 2),
        "opening_holdings": holdings,
        "n_orders": len(orders),
        "circuit_flat": strategy._circuit_flat,
        "circuit_reason": strategy._circuit_reason,
        "warnings": strategy.warnings,
        "disclaimer": PAPER_DISCLAIMER,
    }

    # ---- 打印 ----
    if is_ai:
        if os.environ.get("AI_RUN_ID"):
            summary["run_id"] = os.environ["AI_RUN_ID"]
        summary["ai"] = strategy.ai_info
        summary["position"] = min(1.0, sum(weights.values()) * position)
    print(f"\n策略 {summary['strategy']}  信号日 {as_of.date()}  模式 {strategy._mode}  "
          f"资金 {capital:,.0f}  仓位 {summary['position']:.0%}")
    if strategy._circuit_flat:
        print(f"  **断路器触发**（{strategy._circuit_reason}），目标空仓")
    if weights:
        print(f"  观察池 {len(weights)} 只:")
        for sym, w in sorted(weights.items(), key=lambda x: -x[1]):
            sh = target_shares.get(sym, 0)
            px = prices.get(sym, 0)
            print(f"    {sym}  权重 {w:.3f}  {sh} 股 @ {px:.2f}")
    else:
        print("  今日无触发（空仓）")
    for w in strategy.warnings:
        print(f"  [warn] {w}")

    # as_of 回退时同一信号日可能在不同执行日重跑，独立目录保住上一轮委托。
    run_dir = unique_run_dir(out_dir, as_of, args.as_of)
    # 断路器记的是出信号时的账户估值（现金 + 持仓市值），不是目标仓位的市值。
    wrote = write_live_bundle(
        dry_run=bool(args.dry_run),
        date_dir=run_dir,
        orders_df=orders_df,
        log_df=log_df,
        summary=summary,
        eq_path=eq_path,
        equity_ts=as_of,
        equity=capital)
    if not wrote:
        print("\n--dry-run：未写文件（含 cooldown 状态）。")
        return
    # 落盘的是 generate_target 递减后的剩余天数：触发当日 5→4，次日 4→3 …
    # 只在 bundle 真正写成功后保存，避免信号没落盘却把 cooldown 扣掉。
    save_cooldown_state(out_dir, state_key, strategy.cooldown_left,
                        before=strategy.cooldown_left + 1 if strategy._circuit_flat else 0)
    print(f"\n已写入 {run_dir}")
    print(f"委托 {len(orders)} 笔（orders.csv）")
    if strategy.cooldown_left > 0:
        print(f"断路器冷静期剩 {strategy.cooldown_left} 个信号日，已落盘")

    # Only acknowledge a complete bundle, including both account state files.
    if is_ai and summary.get("run_id"):
        print("AI_SIGNAL_DONE:" + summary["run_id"], flush=True)


def cli():
    try:
        main()
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code in (None, 0):
            raise
        # The SDK may override a failing interpreter exit during shutdown.
        # All context managers inside main have already unwound at this point.
        try:
            traceback.print_exc()
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(2)


if __name__ == "__main__":
    cli()
