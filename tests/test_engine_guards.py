"""引擎启动阶段的守卫测试：数据校验、涨跌停列、暖机期。

这些测试锁定的都是"静默失效"类缺陷——配置或数据有问题时必须显式暴露，
而不是让回测悄悄跑出一个看起来正常的错误结果。
"""
import pandas as pd
import pytest

from a_share_quant.backtest import BacktestConfig, BacktestEngine
from a_share_quant.backtest.costs import CostModel
from a_share_quant.data.validation import DataValidationError
from a_share_quant.portfolio import PortfolioRules
from a_share_quant.strategies import EqualWeightStrategy, Strategy, TargetPortfolio
from a_share_quant.universe import UniverseBuilder, UniverseRules

from helpers import make_bars, make_provider


def _engine(provider, strategy=None, **kw):
    return BacktestEngine(
        provider=provider,
        strategy=strategy or EqualWeightStrategy(max_positions=2),
        universe_builder=UniverseBuilder(provider, UniverseRules(min_list_days=0)),
        portfolio_rules=PortfolioRules(max_positions=2, max_weight_per_stock=0.5),
        cost_model=kw.pop("cost_model", CostModel(slippage_rate=0.0)),
        config=BacktestConfig(start_date=kw.pop("start", "2021-01-04"),
                              end_date=kw.pop("end", "2021-01-15"),
                              rebalance_frequency=kw.pop("freq", "W")),
        **kw)


# ---------- 涨跌停列缺失 ----------

def test_missing_limit_columns_raises_instead_of_silently_ignoring():
    dates = pd.bdate_range("2021-01-04", periods=6)
    bars = make_bars(dates, ["AAA"]).drop(columns=["limit_up", "limit_down"])
    provider = make_provider(dates, ["AAA"], bars=bars)
    with pytest.raises(DataValidationError, match="limit_up"):
        _engine(provider).run()


def test_all_nan_limit_columns_raises():
    dates = pd.bdate_range("2021-01-04", periods=6)
    bars = make_bars(dates, ["AAA"])
    bars["limit_up"] = float("nan")
    bars["limit_down"] = float("nan")
    provider = make_provider(dates, ["AAA"], bars=bars)
    with pytest.raises(DataValidationError, match="limit_up"):
        _engine(provider).run()


def test_enforce_limit_false_allows_missing_limit_columns():
    dates = pd.bdate_range("2021-01-04", periods=6)
    bars = make_bars(dates, ["AAA"]).drop(columns=["limit_up", "limit_down"])
    provider = make_provider(dates, ["AAA"], bars=bars)
    result = _engine(provider, enforce_limit=False).run()
    assert len(result.equity_curve) == len(dates)


# ---------- 引擎自带数据校验 ----------

def test_engine_runs_validation_without_script():
    """编程式调用（不经过 scripts/）也必须触发幸存者偏差哨兵。

    历史缺陷：validate_dataset 只在 run_baseline_backtest.py 里调用，
    QUICKSTART 教的编程式用法完全绕过数据校验。
    """
    dates = pd.bdate_range("2021-01-04", periods=200)
    rows = []
    for d in dates[:60]:
        rows.append({"trade_date": d, "symbol": "BBB", "open": 10.0, "high": 10.5,
                     "low": 9.5, "close": 10.0, "volume": 1e6, "amount": 1e7,
                     "adj_close": 10.0, "limit_up": 11.0, "limit_down": 9.0})
    for sym in ("AAA",):
        for d in dates:
            rows.append({"trade_date": d, "symbol": sym, "open": 10.0, "high": 10.5,
                         "low": 9.5, "close": 10.0, "volume": 1e6, "amount": 1e7,
                         "adj_close": 10.0, "limit_up": 11.0, "limit_down": 9.0})
    bars = pd.DataFrame(rows)
    instruments = pd.DataFrame([
        {"symbol": s, "name": s, "list_date": dates[0] - pd.Timedelta(days=365),
         "delist_date": pd.NaT} for s in ("AAA", "BBB")])
    provider = make_provider(dates, ["AAA", "BBB"], bars=bars, instruments=instruments)
    result = _engine(provider, freq="M", end=str(dates[-1].date())).run()
    assert any("survivorship" in w for w in result.validation_warnings)


def test_validation_can_be_disabled_explicitly():
    dates = pd.bdate_range("2021-01-04", periods=6)
    provider = make_provider(dates, ["AAA"])
    result = _engine(provider, validate=False).run()
    # validate=False 关的是数据校验；股票池的运行期诊断（例如未配板块白名单）
    # 仍会保留，因此这里只断言"数据校验类"告警不再出现。
    assert not any("survivorship" in w or "NaN" in w
                   for w in result.validation_warnings)


# ---------- 暖机期 ----------

class _SlowStrategy(Strategy):
    name = "slow"
    warmup = 100

    def generate_target(self, as_of, bars, universe):
        return TargetPortfolio(as_of=pd.Timestamp(as_of).normalize(), weights={})


def test_warmup_longer_than_window_warns():
    dates = pd.bdate_range("2021-01-04", periods=15)
    provider = make_provider(dates, ["AAA"])
    result = _engine(provider, strategy=_SlowStrategy(),
                     end=str(dates[-1].date())).run()
    assert any(w.startswith("warmup:") for w in result.validation_warnings)


def test_warmup_within_window_is_silent():
    dates = pd.bdate_range("2021-01-04", periods=15)
    provider = make_provider(dates, ["AAA"])

    class _Ok(Strategy):
        name = "ok"
        warmup = 3

        def generate_target(self, as_of, bars, universe):
            return TargetPortfolio(as_of=pd.Timestamp(as_of).normalize(), weights={})

    result = _engine(provider, strategy=_Ok(), end=str(dates[-1].date())).run()
    assert not any(w.startswith("warmup:") for w in result.validation_warnings)


# ---------- 基准 ----------

def test_benchmark_without_adj_close_falls_back_to_close():
    """bars 无 adj_close 列时加载基准不应抛 KeyError（旧实现的缺陷）。"""
    dates = pd.bdate_range("2021-01-04", periods=8)
    bars = make_bars(dates, ["AAA", "000300"]).drop(columns=["adj_close"])
    provider = make_provider(dates, ["AAA", "000300"], bars=bars)
    engine = BacktestEngine(
        provider=provider,
        strategy=EqualWeightStrategy(max_positions=1),
        universe_builder=UniverseBuilder(provider, UniverseRules(min_list_days=0)),
        portfolio_rules=PortfolioRules(max_positions=1, max_weight_per_stock=1.0),
        cost_model=CostModel(slippage_rate=0.0),
        config=BacktestConfig(start_date=str(dates[0].date()),
                              end_date=str(dates[-1].date()),
                              rebalance_frequency="W", benchmark="000300"))
    result = engine.run()
    assert result.benchmark is not None
    assert result.benchmark.name == "000300"


# ---------------------------------------------------------------- R08 F-44
def test_momentum_top_n_follows_max_positions():
    """R08 F-44：动量的 `top_n` 必须跟 `--max-positions` 走，且传入 liquidity_pct / capacity_aum。

    原来写死配置里的 50，于是 `--max-positions 10` 时动量仍选 50 只，再由
    `build_target_weights` 按「权重降序、同权重字典序」截到 10 只。动量是**等权**，
    所以截断完全按代码字典序——名次信息在截断那一步丢光（实测拿到 000000~000009）。

    低波分支一直用的是 `top_n=max_pos`，只有动量分支是例外，这里防它退回去。
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1]
           / "scripts" / "run_baseline_backtest.py").read_text(encoding="utf-8")

    i = src.index('elif args.strategy == "momentum":')
    seg = src[i:src.index("else:", i)]
    assert "top_n=max_pos" in seg, "动量 top_n 必须跟 max_pos"
    assert "liquidity_pct=args.liquidity" in seg, "动量必须接入 liquidity_pct"
    assert "capacity_aum=args.capacity_aum" in seg, "动量必须接入 capacity_aum"
    assert 'top_n=pf.get("max_positions"' not in seg, \
        "不能再写死配置里的 max_positions"



# ---------------------------------------------------------------- gm_bridge 符号换算
def test_gm_symbol_conversion_covers_all_three_exchanges():
    """R09：下单方向对不上下错市场就是真金白银的事故，换算必须锁住。

    内部用 6 位纯代码（`000001`），掘金用 `SZSE.000001`。
    6/9 开头沪市、0/1/2/3 深市、4/8 北交所。
    """
    import importlib.util
    from pathlib import Path

    p = Path(__file__).resolve().parents[1] / "scripts" / "gm_bridge.py"
    spec = importlib.util.spec_from_file_location("gm_bridge", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cases = [
        ("600000", "SHSE.600000"),   # 沪主板
        ("688521", "SHSE.688521"),   # 科创板
        ("900901", "SHSE.900901"),   # 沪 B
        ("000001", "SZSE.000001"),   # 深主板
        ("300561", "SZSE.300561"),   # 创业板
        ("002258", "SZSE.002258"),   # 深主板小板
        ("430047", "BJSE.430047"),   # 北交所
        ("830799", "BJSE.830799"),
    ]
    for code, expected in cases:
        assert mod.to_gm_symbol(code) == expected, f"{code} -> {mod.to_gm_symbol(code)}"
        assert mod.from_gm_symbol(expected) == code

    # 已带前缀的原样返回
    assert mod.to_gm_symbol("SHSE.600000") == "SHSE.600000"
    # 非法输入要报错，不能猜
    for bad in ("60000", "abc", "6000001", ""):
        try:
            mod.to_gm_symbol(bad)
        except ValueError:
            continue
        raise AssertionError(f"应当拒绝 {bad!r}")


# ---------------------------------------------------------------- 钉钉推送
def test_dingtalk_sign_algorithm_matches_official_spec():
    """钉钉加签：HMAC-SHA256(secret, "{ts}\n{secret}") -> base64 -> urlencode。

    算法错了消息就发不出去，而且报错是「签名不匹配」，很不直观。
    """
    import base64, hashlib, hmac, urllib.parse
    secret = "SECxxxx"
    ts = "1792810000000"
    string_to_sign = f"{ts}\n{secret}"
    code = hmac.new(secret.encode(), string_to_sign.encode(),
                    digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(code))
    # 复算一次必须一致
    code2 = hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                     digestmod=hashlib.sha256).digest()
    assert base64.b64encode(code) == base64.b64encode(code2)
    # urlencode 后不能有裸的 + / = 等
    assert all(ch.isalnum() or ch in "-_.%~" for ch in sign), sign
    # string_to_sign 必须是 "ts\nsecret"，不是 "secret\nts"
    assert hmac.new(secret.encode(), f"{secret}\n{ts}".encode(),
                    digestmod=hashlib.sha256).digest() != code, \
        "顺序错了：必须是 timestamp 在前"


def test_notify_config_is_optional_and_non_blocking():
    """没有 config/notify.yaml 时推送静默跳过，绝不让主流程崩。"""
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "scripts" / "live_auto.py"
    spec = importlib.util.spec_from_file_location("live_auto", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 缺配置 → 返回 False，不抛异常
    saved = mod._load_notify
    mod._load_notify = lambda: {}
    try:
        assert mod.dingtalk_push("t", "x") is False
    finally:
        mod._load_notify = saved


# ---------------------------------------------------------------- 单一解释器（gmtrade 已移除）
def test_gm_bridge_does_not_import_gmtrade():
    """交易只走 gm SDK 策略模式。`gmtrade` 在 3.24.2.1 终端上已不可用，
    代码里再出现它只有一个结果：静默失败或挂死，所以直接从入口层禁止。"""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "scripts" / "gm_bridge.py").read_text(encoding="utf-8")
    assert "import gmtrade" not in src
    assert "from gmtrade" not in src


def test_live_yaml_has_single_interpreter_without_python_trade():
    """分离的"交易解释器"是 gmtrade 时代的产物，已随 gmtrade 一起移除。

    两个 key 指向同一路径是纯负担：谁把 python_trade 指回 3.10，gm 就 import 不到，
    而报错埋在子进程 stderr 里，排查成本极高。
    """
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "config" / "live.yaml").read_text(encoding="utf-8")
    assert "python_trade" not in text
    assert "python_data" in text


def test_config_drops_legacy_python_trade_with_warning(tmp_path, monkeypatch, capsys):
    """旧配置文件里的 python_trade 被丢弃并告警，不能静默继续。"""
    import importlib.util
    from pathlib import Path

    p = Path(__file__).resolve().parents[1] / "scripts" / "live_auto.py"
    spec = importlib.util.spec_from_file_location("live_auto_cfg", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "live.yaml").write_text(
        "python_data:  " + r"C:\py312\python.exe" + "\n"
        "python_trade: " + r"C:\py310\python.exe" + "\n"
        "position: 0.5\n",
        encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)

    cfg = mod.config()
    assert "python_trade" not in cfg
    assert cfg["python_data"] == r"C:\py312\python.exe"
    assert "python_trade" in capsys.readouterr().out, "必须告警，不能静默丢弃"


# ---------------------------------------------------------------- 执行日涨跌停闸门
def _load_script(name: str):
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace(".py", "_t"), p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_execution_gate_matches_backtest_semantics():
    """下单层闸门与 backtest/execution.py 逐条同口径（2026-10-27 修）。

    旧口径在信号层用 t 日收盘对 t+1 开盘做近似，hype_watch 的候选恰是涨停股，
    实测 3/3 被 blocked:limit_up，策略永远买不进。判定挪到下单时：
    用执行日现价（盘前 = 集合竞价参考价）对执行日官方涨跌停价。

    口径（execution.py 买卖都拦触板，**不看是否持有**）：
      买 价 >= 涨停价            -> blocked:limit_up
      卖 价 <= 跌停价            -> blocked:limit_down
      停牌                      -> blocked:suspended
      缺行情                    -> blocked:no_quote
      涨跌停价缺失/非正          -> blocked:no_limit_data
      未持有的跌停股可以买       （卖难买易，execution.py 只拦卖）
    """
    mod = _load_script("gm_bridge.py")
    quotes = {
        "AAA": {"price": 11.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False},  # 涨停
        "BBB": {"price": 9.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False},   # 跌停
        "CCC": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False},  # 正常
        "DDD": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": True},   # 停牌
        "EEE": {"price": None, "limit_up": 11.0, "limit_down": 9.0, "suspended": False},  # 无行情
        "FFF": {"price": 10.0, "limit_up": 0.0, "limit_down": 0.0, "suspended": False},   # 无涨跌停价
    }

    def od(sym, side, shares=100):
        return {"symbol": sym, "side": side, "shares": shares, "price": 10.0,
                "amount": 1000.0, "note": "rebalance"}

    orders = [od("AAA", "buy"), od("AAA", "buy", 50), od("BBB", "sell", 200),
              od("BBB", "buy"), od("CCC", "buy"), od("CCC", "sell"),
              od("DDD", "sell", 300), od("EEE", "buy"), od("FFF", "buy"),
              od("GGG", "buy"),                                   # 完全没有行情
              {"symbol": "HHH", "side": "hold", "shares": 0,
               "price": 10.0, "amount": 0.0, "note": "blocked:old"}]   # hold 行透传
    out = mod.apply_execution_gate(orders, quotes)
    by = {}
    for r in out:
        by[(r["symbol"], r.get("note", ""))] = r

    lu = [r for r in out if r["symbol"] == "AAA"]
    assert all(r["side"] == "hold" and r["note"] == "blocked:limit_up" for r in lu), \
        "涨停不追买——且不看是否持有（execution.py 也不看）"
    sell_bbb = [r for r in out if r["symbol"] == "BBB" and r["shares"] in (0, 200)][0]
    assert sell_bbb["side"] == "hold" and sell_bbb["note"] == "blocked:limit_down"
    buy_bbb = [r for r in out if r["symbol"] == "BBB" and r["shares"] == 100][0]
    assert buy_bbb["side"] == "buy", "未持有的跌停股可以买（卖难买易）"
    assert by[("CCC", "rebalance")]["side"] == "buy" or any(
        r["symbol"] == "CCC" and r["side"] == "sell" for r in out), "正常股不受影响"
    ddd = [r for r in out if r["symbol"] == "DDD"][0]
    assert ddd["note"] == "blocked:suspended"
    assert by[("EEE", "blocked:no_quote")]["side"] == "hold"
    assert by[("FFF", "blocked:no_limit_data")]["side"] == "hold"
    assert by[("GGG", "blocked:no_quote")]["side"] == "hold"
    assert by[("HHH", "blocked:old")]["side"] == "hold", "hold 行原样透传，不重复加工"
    # 被拦下的行必须把股数/金额清零，否则对账会当成"该成交而没成交"
    for r in out:
        if str(r.get("note", "")).startswith("blocked:"):
            assert r["shares"] == 0 and float(r["amount"]) == 0.0


def test_orders_for_reconcile_prefers_fresh_placement(tmp_path):
    """对账必须用「实际发送」的 placement.csv，否则闸门拦下的单会被算成未成交，
    8 周要测的成交率直接被污染。"""
    mod = _load_script("live_auto.py")
    orders = tmp_path / "2026-10-27" / "orders.csv"
    orders.parent.mkdir(parents=True)
    orders.write_text("symbol,side\nAAA,buy\n", encoding="utf-8")
    assert mod.orders_for_reconcile(orders) == orders, "没有 placement.csv 时退回 orders.csv"

    placement = orders.parent / "placement.csv"
    placement.write_text("symbol,side\nAAA,buy\n", encoding="utf-8")
    import os
    os.utime(placement, (orders.stat().st_mtime + 5, orders.stat().st_mtime + 5))
    assert mod.orders_for_reconcile(orders) == placement, "新的 placement.csv 优先"

    # placement 比 orders 旧 = 属于上一轮，不能用
    os.utime(placement, (orders.stat().st_mtime - 500, orders.stat().st_mtime - 500))
    assert mod.orders_for_reconcile(orders) == orders


# ---------------------------------------------------------------- 独立看门狗
def test_watchdog_flags_missing_and_failed_runs_and_dedupes():
    """看门狗存在的理由：进程没起来时（2026-10-26/27 计划任务路径错、
    Python 退出码 2），进程内推送是沉默的——必须从外面按时刻表核对心跳。

    判定规则：到点+宽限仍无心跳 -> missing；有心跳但 rc!=0 -> failed；
    dry_run 心跳不算数；同类告警只报一次；周末不判；16:00 后发当日汇总。
    """
    import datetime as dt
    mod = _load_script("watchdog.py")
    wed = dt.datetime(2026, 10, 28, 9, 5)      # 周三，data 宽限已过(09:00)

    # 1) 没心跳 -> data missing；trade/settle 未到点不判
    alerts, alerted, sent = mod.check(wed, {}, {}, set())
    assert [a["stage"] for a in alerts] == ["data"] and alerts[0]["kind"] == "missing"

    # 2) 同类不重复报
    alerts2, alerted2, _ = mod.check(wed, {}, alerted, sent)
    assert alerts2 == [], "同一 (日, stage, kind) 只报一次"

    # 3) 演练心跳不算跑过
    hb = {"2026-10-28": {"data": {"rc": 0, "at": "x", "dry_run": True}}}
    alerts3, _, _ = mod.check(wed, hb, {}, set())
    assert alerts3[0]["kind"] == "missing", "dry-run 心跳不能把坏任务掩盖掉"

    # 4) 跑了但失败 -> failed（进程内推送的兜底第二只眼）
    hb = {"2026-10-28": {"data": {"rc": 2, "at": "x", "dry_run": False}}}
    alerts4, _, _ = mod.check(wed, hb, {}, set())
    assert alerts4[0]["kind"] == "failed" and "rc=2" in alerts4[0]["text"]

    # 5) rc=0 正常 -> 不报
    hb = {"2026-10-28": {"data": {"rc": 0, "at": "x", "dry_run": False}}}
    alerts5, _, _ = mod.check(wed, hb, {}, set())
    assert alerts5 == []

    # 6) 周末不判
    sat = dt.datetime(2026, 10, 31, 10, 0)
    alerts6, _, _ = mod.check(sat, {}, {}, set())
    assert alerts6 == []

    # 7) 16:00 后发当日汇总（看门狗自身的存活证明），且只发一次
    eve = dt.datetime(2026, 10, 28, 16, 5)
    hb = {"2026-10-28": {s: {"rc": 0, "at": "09:00", "dry_run": False}
                         for s in mod.SCHEDULE}}
    alerts7, _, sent7 = mod.check(eve, hb, {}, set())
    kinds = [a["kind"] for a in alerts7]
    assert kinds == ["summary"], f"当日全正常时只应有汇总，实际 {kinds}"
    alerts8, _, sent8 = mod.check(eve, hb, {}, sent7)
    assert not any(a["kind"] == "summary" for a in alerts8), "汇总一天只发一次"


def test_write_heartbeat_isolates_dry_run(tmp_path, monkeypatch):
    """演练心跳写到 live/_dryrun，不能碰生产心跳（2026-10-28 实测的漏）。

    外部看门狗只看文件 mtime，分不出演练与真跑。前一晚一次演练把心跳续到 22:37，
    本该 09:35 触发的「今天整天没跑」要拖到 16:37 ——已过监控时段，兜底失效。
    """
    import json
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    cfg = {"out_dir": "live"}
    mod.write_heartbeat(cfg, [("data", 0)], dry_run=True)
    mod.write_heartbeat(cfg, [("trade", 2)], dry_run=False)
    day = mod.today()

    prod = json.loads((tmp_path / "live" / "heartbeat.json").read_text(encoding="utf-8"))
    assert "data" not in prod[day], "演练不能写生产心跳"
    assert prod[day]["trade"]["dry_run"] is False and prod[day]["trade"]["rc"] == 2

    drill = json.loads((tmp_path / "live" / "_dryrun" / "heartbeat.json")
                       .read_text(encoding="utf-8"))
    assert drill[day]["data"]["dry_run"] is True, "演练记录自己留着，便于排查"


# ---------------------------------------------------------------- 查询命令有数据时（评审 P0-1 回归）
_FAKE_GM_API = '''
"""假 gm SDK：测试专用。有持仓/有成交，逼出生成代码里的 NameError 类缺陷。"""
MODE_LIVE = 1
OrderSide_Buy, OrderSide_Sell = 1, 2
OrderType_Limit, OrderType_Market = 1, 2
PositionEffect_Open, PositionEffect_Close = 1, 2
OrderDuration_GFD = 3

def set_account_id(a): pass

class Cash:
    nav = 1000000.0
    available = 1000000.0
def get_cash(): return Cash()

class Pos:
    symbol = "SZSE.000001"; volume = 100; cost_price = 10.0; price = 11.0
def get_position(): return [Pos()]

class ExecBuy:
    symbol = "SZSE.000001"; side = 1; volume = 100; price = 10.5; fee = 5.0
class ExecSell:
    symbol = "SHSE.600000"; side = 2; volume = 200; price = 8.0; fee = 3.0
def get_execution_reports(): return [ExecBuy(), ExecSell()]

class _FakeDF:
    def __init__(self, rows): self._rows = rows
    def __len__(self): return len(self._rows)
    def to_dict(self, orient=None): return self._rows

def get_history_instruments(symbols=None, start_date=None, end_date=None,
                            fields=None, df=False):
    return _FakeDF([{"symbol": s, "upper_limit": 99.0, "lower_limit": 1.0,
                     "is_suspended": False} for s in (symbols or [])])

def current(syms):
    return [{"symbol": s, "price": 50.0, "open": 50.0} for s in (syms or [])]

def order_volume(**kw): return "ORDER1"
def order_cancel_all(): return 0
def stop(): pass

def run(filename=None, mode=None, token=None):
    import __main__
    __main__.init(None)
'''


@pytest.fixture()
def fake_gm(tmp_path):
    """只隔离本次加载的桥接模块。子进程显式从临时根目录加载假 SDK。"""
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    mod = _load_script("gm_bridge.py")
    mod._ROOT = tmp_path
    mod._TMP_DIR = tmp_path / "generated scripts"
    mod._load_account = lambda: ("faketok", "fakeacc")
    gm_dir = tmp_path / "gm"
    gm_dir.mkdir()
    (gm_dir / "__init__.py").write_text("", encoding="utf-8")
    (gm_dir / "api.py").write_text(_FAKE_GM_API, encoding="utf-8")

    def isolated(cmd, **kwargs):
        script = Path(cmd[1]).resolve()
        assert script.parent == mod._TMP_DIR.resolve()
        # 禁用外部 PYTHONPATH、用户和系统站点钩子。写出 JSON 后异常退出也须报错。
        child = subprocess.run(
            [cmd[0], "-I", "-S", "-X", "utf8", *cmd[1:]], **kwargs
        )
        assert child.returncode == 0, (child.stdout, child.stderr)
        return child

    mod.subprocess = SimpleNamespace(run=isolated, TimeoutExpired=subprocess.TimeoutExpired)
    return mod


def test_status_and_pull_holdings_with_positions(fake_gm, capsys, tmp_path):
    """有持仓时 status / pull-holdings 必须 rc=0 且数值正确（评审 P0-1 回归锁）。

    旧缺陷：生成的子进程模块里引用了 gm_bridge 自己的 from_gm_symbol——
    空仓时循环体不执行看着全绿，有持仓必 NameError，实盘链路直接断。
    """
    import argparse
    mod = fake_gm

    rc = mod.cmd_status(argparse.Namespace())
    out = capsys.readouterr().out
    assert rc == 0
    assert "1,000,000" in out, f"nav 应可读，实际输出 {out!r}"
    assert "000001" in out and "SZSE." not in out, f"符号应剥掉交易所前缀：{out!r}"

    h = tmp_path / "h.csv"
    rc = mod.cmd_pull_holdings(argparse.Namespace(out=str(h),
                                                  cash_out=str(tmp_path / "c.txt")))
    assert rc == 0
    text = h.read_text(encoding="utf-8")
    assert "000001" in text and "100" in text, f"持仓行应含 000001,100：{text!r}"
    assert "SZSE." not in text


def test_pull_fills_directions_when_there_are_fills(fake_gm, tmp_path):
    """有成交时 pull-fills 必须 rc=0 且买卖方向判定正确（评审 P0-1 回归锁）。

    同一缺陷的第三处只在有成交时才执行到；方向判错会让对账把买卖记反。
    """
    import argparse
    mod = fake_gm

    f = tmp_path / "f.csv"
    rc = mod.cmd_pull_fills(argparse.Namespace(out=str(f)))
    assert rc == 0
    rows = [ln.split(",") for ln in f.read_text(encoding="utf-8").strip().splitlines()[1:]]
    by = {r[0]: r for r in rows}
    assert by["000001"][1] == "buy", f"side=1 应判 buy：{rows}"
    assert by["600000"][1] == "sell", f"side=2 应判 sell：{rows}"
    assert by["000001"][2] == "100" and by["600000"][2] == "200"
    assert by["000001"][4] == "5.00", f"成交回报自带 fee 必须入账：{rows}"
    assert by["600000"][4] == "3.00"


def test_pull_fills_allocates_cum_commission_delta_when_reports_have_no_fee(monkeypatch, tmp_path):
    """GM 成交回报的 fee 恒 0，真费用只能从账户累计佣金差额拿。

    cum_commission 是账户权威值；按成交额占比摊到各笔，保证当日合计分毫不差。
    """
    import argparse
    import csv

    mod = _load_script("gm_bridge.py")
    calls = []

    def fake_run(body, timeout=120):
        calls.append(body)
        n = len(calls)
        return {
            "ok": True,
            "fills": [
                ["000001", "buy", 100, 10.0, 0.0],
                ["600000", "sell", 200, 8.0, 0.0],
            ],
            "cum_commission": 1000.0 if n == 1 else 1042.0,
        }

    monkeypatch.setattr(mod, "_run_in_context", fake_run)
    state = tmp_path / "fee_state.json"
    out1 = tmp_path / "d1.csv"
    out2 = tmp_path / "d2.csv"
    assert mod.cmd_pull_fills(argparse.Namespace(out=str(out1), fee_state=str(state))) == 0
    assert mod.cmd_pull_fills(argparse.Namespace(out=str(out2), fee_state=str(state))) == 0

    rows = list(csv.DictReader(out2.open(encoding="utf-8")))
    assert sum(float(r["fee"]) for r in rows) == pytest.approx(42.0)
    by = {r["symbol"]: r for r in rows}
    assert float(by["600000"]["fee"]) > float(by["000001"]["fee"]), "卖出含印花税，费用应更高"
    # 同一份 cum_commission 不能重复扣
    assert mod.cmd_pull_fills(argparse.Namespace(out=str(tmp_path / "d3.csv"),
                                                 fee_state=str(state))) == 0
    rows3 = list(csv.DictReader((tmp_path / "d3.csv").open(encoding="utf-8")))
    assert sum(float(r["fee"]) for r in rows3) == pytest.approx(0.0)


def test_pull_fills_falls_back_to_rate_when_account_has_no_commission(monkeypatch, tmp_path):
    """没有累计佣金（演练/旧账户）时按已实测费率出费用，不能又写 0。"""
    import argparse
    import csv

    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_run_in_context", lambda body, timeout=120: {
        "ok": True,
        "fills": [["000001", "buy", 1000, 10.0, 0.0],
                  ["600000", "sell", 1000, 8.0, 0.0]],
        "cum_commission": None,
    })
    out = tmp_path / "d.csv"
    assert mod.cmd_pull_fills(argparse.Namespace(out=str(out),
                                                 fee_state=str(tmp_path / "fee_state.json"))) == 0
    rows = {r["symbol"]: r for r in csv.DictReader(out.open(encoding="utf-8"))}
    assert float(rows["000001"]["fee"]) == pytest.approx(2.1)   # 10000 * 0.00021
    assert float(rows["600000"]["fee"]) == pytest.approx(9.68)  # 8000 * 0.00121


def test_real_place_orders_is_not_retried():
    """真实下单不得包在 run_step_retry 里（评审 P0-2 回归锁）。

    cmd_place_orders 部分委托异常时返回 2，重试会把 orders.csv 整批重发，
    已成功的委托重复买入。演练（dry-run）幂等，保留 retry 无所谓。
    """
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "scripts" / "live_auto.py").read_text(encoding="utf-8")
    assert 'run_step_retry("place-orders"' not in src, "真实下单禁止重试（重复下单风险）"
    assert 'run_step("place-orders"' in src
    assert 'run_step_retry("place-orders(dry-run)"' in src, "演练幂等，可保留 retry"


# ---------------------------------------------------------------- 闸门全拦的退出码（评审 P1-A）
def test_gate_blocks_all_on_missing_data_exits_nonzero(tmp_path, monkeypatch, capsys):
    """涨跌停价没取到时"全部拦下"不能当成功。

    旧行为 return 0：stage_trade 以为下单成功、钉钉推 ✅，实际一笔没发。
    数据缺口必须交人工（退出码 2）。
    """
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_fetch_execution_quotes", lambda codes, date: {})
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price,amount,note\n"
                      "600000,buy,100,10.00,1000,x\n", encoding="utf-8")
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=False,
        order_type="limit", sells_first=True, max_orders=200))
    out = capsys.readouterr().out
    assert rc == 2, f"数据缺失导致全拦必须退出码 2，实际 {rc}；输出 {out!r}"
    assert "数据没取到" in out
    assert not (tmp_path / "placement.csv").exists(), "一笔没发就不能写 placement.csv"


def test_gate_blocks_all_on_limit_up_exits_zero(tmp_path, monkeypatch, capsys):
    """全部涨停买不进是正常业务结果，退出码仍是 0（否则每个一字板日都告警）。"""
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    quotes = {"600000": {"price": 11.0, "limit_up": 11.0,
                         "limit_down": 9.0, "suspended": False}}
    monkeypatch.setattr(mod, "_fetch_execution_quotes", lambda codes, date: quotes)
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price,amount,note\n"
                      "600000,buy,100,11.00,1100,x\n", encoding="utf-8")
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=False,
        order_type="limit", sells_first=True, max_orders=200))
    out = capsys.readouterr().out
    assert rc == 0, f"触板属正常业务，应 0；实际 {rc}；输出 {out!r}"
    assert "正常业务" in out


# ---------------------------------------------------------------- 看门狗认交易日历（评审 P1-C）
def test_watchdog_skips_exchange_holiday():
    """日历范围内的休市日不巡检。2026-10-02 是国庆假期（周五），旧代码报假警。"""
    import datetime as dt
    mod = _load_script("watchdog.py")
    cal = ({"2026-09-30", "2026-10-08", "2026-10-09"}, "2026-10-09")
    alerts, _, _ = mod.check(dt.datetime(2026, 10, 2, 10, 0), {}, {}, set(), cal)
    assert alerts == [], f"国庆假期不该告警，实际 {alerts}"


def test_watchdog_still_alerts_when_calendar_is_stale():
    """日历没覆盖今天时必须照常巡检。

    否则数据一停更（正是最该报警的时候），看门狗反而对所有工作日闭嘴。
    """
    import datetime as dt
    mod = _load_script("watchdog.py")
    cal = ({"2026-09-30", "2026-10-08"}, "2026-10-08")
    alerts, _, _ = mod.check(dt.datetime(2026, 10, 27, 10, 0), {}, {}, set(), cal)
    assert [a["kind"] for a in alerts] == ["missing", "missing"], \
        f"日历只到 10-08，10-27 必须照常告警，实际 {alerts}"


def test_watchdog_without_calendar_keeps_old_behavior():
    """读不到日历时退回只按周末判（宁可误报不可漏报）。"""
    import datetime as dt
    mod = _load_script("watchdog.py")
    alerts, _, _ = mod.check(dt.datetime(2026, 10, 27, 10, 0), {}, {}, set(), None)
    assert len(alerts) == 2
    alerts, _, _ = mod.check(dt.datetime(2026, 10, 31, 10, 0), {}, {}, set(), None)
    assert alerts == []


def test_trade_day_ok_treats_beyond_calendar_as_possible():
    """超出日历范围 ≠ 休市，而是"日历还没更新"，必须放行。"""
    mod = _load_script("watchdog.py")
    cal = ({"2026-10-08"}, "2026-10-08")
    assert mod._trade_day_ok("2026-10-08", cal) is True
    assert mod._trade_day_ok("2026-10-05", cal) is False     # 日历内但没有该日 = 休市
    assert mod._trade_day_ok("2026-10-27", cal) is True      # 超出日历范围
    assert mod._trade_day_ok("2026-10-27", None) is True


# ---------------------------------------------------------------- 部分数据缺口不能推 ✅（评审 P2-4）
def _two_orders(tmp_path):
    o = tmp_path / "orders.csv"
    o.write_text("symbol,side,shares,price,amount,note\n"
                 "600000,buy,100,10.00,1000,x\n"
                 "000001,buy,200,12.00,2400,y\n", encoding="utf-8")
    return o


def _partial_gap_quotes(codes, date):
    """600000 正常放行；000001 只有价格、没有涨跌停价 → blocked:no_limit_data。"""
    return {"600000": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0,
                       "suspended": False},
            "000001": {"price": 12.0, "limit_up": 0.0, "limit_down": 0.0,
                       "suspended": False}}


def test_gate_partial_data_gap_exits_nonzero_but_still_sends(tmp_path, monkeypatch, capsys):
    """一笔放行、一笔数据缺失时也必须退出码 2（评审 P2-4）。

    8ba876e 只修了「全部拦下」，部分缺口时 sent 非空 → return 0 → stage_trade
    当成功、钉钉推 ✅，那只根本没拿到涨跌停价的票就此消失，没人会去看行情源。
    但已放行的单必须照常发送并写 placement.csv——不能因为一笔缺数据就全盘不发。
    """
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_fetch_execution_quotes", _partial_gap_quotes)
    sent_bodies = []
    monkeypatch.setattr(mod, "_run_in_context",
                        lambda body, timeout=120: (sent_bodies.append(body),
                                                   {"ok": True, "orders": []})[1])

    orders = _two_orders(tmp_path)
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=False,
        order_type="limit", sells_first=True, max_orders=200))
    out = capsys.readouterr().out

    assert rc == 2, f"部分数据缺口必须交人工，实际 rc={rc}；输出 {out!r}"
    assert "no_limit_data 1" in out, f"要指出缺口类型与笔数：{out!r}"
    assert "已发出 1 笔" in out, f"要说明放行的单已发出、照常对账：{out!r}"
    placement = tmp_path / "placement.csv"
    assert placement.exists(), "放行的单照常写 placement.csv（对账口径）"
    assert "600000" in placement.read_text(encoding="utf-8")
    assert "000001" not in placement.read_text(encoding="utf-8"), \
        "被拦下的票不能进 placement.csv，否则对账会算成未成交"
    skipped = (tmp_path / "placement_skipped.csv").read_text(encoding="utf-8")
    assert "000001" in skipped and "blocked:no_limit_data" in skipped
    assert sent_bodies and "SHSE.600000" in sent_bodies[0]


def test_gate_dry_run_reports_gap_but_does_not_fail(tmp_path, monkeypatch, capsys):
    """演练遇到数据缺口要能看见，但不退出非零（演练不发单，失败也没意义）。"""
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_fetch_execution_quotes", _partial_gap_quotes)
    orders = _two_orders(tmp_path)
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=True,
        order_type="limit", sells_first=True, max_orders=200))
    out = capsys.readouterr().out
    assert rc == 0, "演练不阻断"
    assert "1 笔因行情/涨跌停价缺失被拦下" in out, f"演练也要看得见缺口：{out!r}"
    assert not (tmp_path / "placement.csv").exists()


def test_skipped_summary_surfaces_gap_in_dingtalk(tmp_path, monkeypatch):
    """钉钉文案要能看出「拦下几笔、其中几笔是数据缺失」（评审 P2-4）。

    退出码只说"有问题"，不说"少了哪几笔"；数据缺口和封板买不进是两回事，
    前者要人去查行情源，必须在推送里单独点出来。
    """
    mod = _load_script("live_auto.py")
    day = tmp_path / "live" / "2026-10-27"
    day.mkdir(parents=True)
    (day / "orders.csv").write_text("symbol,side\n", encoding="utf-8")
    (day / "placement_skipped.csv").write_text(
        "symbol,side,shares,price,amount,note\n"
        "600519,buy,0,10.00,0,blocked:limit_up\n"
        "000001,buy,0,12.00,0,blocked:no_limit_data\n", encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)

    text = mod.skipped_summary({"out_dir": "live"})
    assert "闸门拦下" in text and "2 笔" in text, text
    assert "数据缺失 1" in text, f"缺口必须单独点出：{text}"
    assert "触板/停牌 1" in text

    # 全是触板时不提"数据缺失"（一字板日不该喊人查行情源）
    (day / "placement_skipped.csv").write_text(
        "symbol,side,shares,price,amount,note\n"
        "600519,buy,0,10.00,0,blocked:limit_up\n", encoding="utf-8")
    text = mod.skipped_summary({"out_dir": "live"})
    assert "数据缺失" not in text and "触板/停牌 1" in text, text

    # 没有 skipped 文件（只算不下 / dry-run）就不加这行
    (day / "placement_skipped.csv").unlink()
    assert mod.skipped_summary({"out_dir": "live"}) == ""


def test_data_gap_notes_stay_in_sync_across_scripts():
    """live_auto 的判别口径必须和 gm_bridge 一致（它按设计不 import 那个模块）。"""
    bridge = _load_script("gm_bridge.py")
    auto = _load_script("live_auto.py")
    assert tuple(bridge.DATA_GAP_NOTES) == tuple(auto.DATA_GAP_NOTES), \
        f"gm_bridge={bridge.DATA_GAP_NOTES} live_auto={auto.DATA_GAP_NOTES}"


# ---------------------------------------------------------------- 零股不进对账口径（2026-10-27 探针）
def test_zero_share_orders_do_not_enter_placement(tmp_path, monkeypatch, capsys):
    """0 股委托不发单，也不能进 placement.csv——它是对账口径。

    原顺序是「先写盘、再判 shares<=0」，0 股那笔照样落进 placement.csv，
    reconcile 会记成"该成交而没成交"，白白拉低成交率。实盘里
    build_plan 在资金不足时会出 0 股行，不是理论情形。
    """
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_fetch_execution_quotes", lambda codes, date: {
        "600000": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False},
        "000001": {"price": 12.0, "limit_up": 13.2, "limit_down": 10.8, "suspended": False},
    })
    monkeypatch.setattr(mod, "_run_in_context",
                        lambda body, timeout=120: {"ok": True, "orders": []})
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price,amount,note\n"
                      "600000,buy,0,10.00,0,zero\n"
                      "000001,buy,100,12.00,1200,ok\n", encoding="utf-8")
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=False,
        order_type="limit", sells_first=True, max_orders=200))
    assert rc == 0
    text = (tmp_path / "placement.csv").read_text(encoding="utf-8")
    assert "000001" in text
    assert "600000" not in text, f"0 股委托不能进对账口径：{text!r}"
    assert "shares=0" in capsys.readouterr().out


def test_all_zero_share_orders_writes_no_placement(tmp_path, monkeypatch, capsys):
    """全都 0 股时连 placement.csv 都不该写（否则对账拿到一份空的"已发送"）。"""
    import argparse
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_fetch_execution_quotes", lambda codes, date: {
        "600000": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False}})
    monkeypatch.setattr(mod, "_run_in_context",
                        lambda body, timeout=120: {"ok": True, "orders": []})
    orders = tmp_path / "orders.csv"
    orders.write_text("symbol,side,shares,price,amount,note\n"
                      "600000,buy,0,10.00,0,zero\n", encoding="utf-8")
    rc = mod.cmd_place_orders(argparse.Namespace(
        orders=str(orders), placement=None, dry_run=False,
        order_type="limit", sells_first=True, max_orders=200))
    assert rc == 0
    assert "股数全为 0" in capsys.readouterr().out
    assert not (tmp_path / "placement.csv").exists()


# ---------------------------------------------------------------- 演练不能污染生产目录
def test_dry_run_writes_signals_to_isolated_dir(tmp_path, monkeypatch):
    """演练的委托必须落在 live/_dryrun，不能留在生产目录。

    PR #12 让 live_signal_hype 的 --dry-run 不写盘，但 live_auto 从没把 --dry-run
    传给信号脚本——演练照样写 live/<date>/orders.csv，下一轮 find_recent_orders
    会把它当成真委托发出去。修法：演练写到隔离目录，仍能过闸门，生产目录零污染。
    """
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "scripts" / "live_auto.py").read_text(
        encoding="utf-8")
    assert '        sig_out = dry_trade_root(cfg)' in src, "演练必须写到隔离目录"
    assert '        sig_out = cfg["out_dir"]' in src, "正式运行仍写生产目录"
    assert "find_recent_orders(cfg, out_dir=sig_out)" in src, \
        "取委托也要去隔离目录，否则会翻到生产目录的上一轮"

    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    prod = tmp_path / "live" / "2026-10-27"
    prod.mkdir(parents=True)
    (prod / "orders.csv").write_text("symbol,side\n000001,buy\n", encoding="utf-8")

    assert mod.find_recent_orders({"out_dir": "live"}) == prod / "orders.csv"
    assert mod.find_recent_orders({"out_dir": "live"}, out_dir="live/_dryrun") is None, \
        "隔离目录为空时必须返回 None，不能退回去读生产目录"


# ---------------------------------------------------------------- 控制台不能吞告警
def test_run_step_console_keeps_warn_outside_tail(capsys):
    """控制台摘要只取尾部 12 行，但 [warn] 不能被截掉。

    2026-10-28 实测：信号脚本把「数据最新只到 X，当日日线尚未生成」打在 stdout
    第 1 行，后面还有十几行，`tail 12` 把整条告警截了——文案改准了也白改，
    只看控制台的人依然看不见。缺数据的告警是硬规则 7 的出口，不能被刷屏逻辑吃掉。
    """
    import io
    import sys

    mod = _load_script("live_auto.py")
    import tempfile
    from pathlib import Path

    script = Path(tempfile.mkdtemp()) / "noisy.py"
    script.write_text(
        "print('[warn] 关键告警在很前面')\n"
        "for i in range(20):\n"
        "    print('普通输出 %d' % i)\n", encoding="utf-8")

    rc = mod.run_step("noisy", [sys.executable, str(script)], io.StringIO(), timeout=90)
    out = capsys.readouterr().out
    assert rc == 0, rc
    assert "关键告警在很前面" in out, f"warn 被 tail 截掉了：{out!r}"
    assert "普通输出 19" in out, f"尾部仍要显示：{out!r}"
    assert "普通输出 0" not in out, f"中间普通行仍应截断（不刷屏）：{out!r}"


def test_run_step_console_still_truncates_without_warn(capsys):
    """没有告警时行为不变：仍然只显示尾部 12 行。"""
    import io
    import sys
    import tempfile
    from pathlib import Path

    mod = _load_script("live_auto.py")
    script = Path(tempfile.mkdtemp()) / "plain.py"
    script.write_text(
        "for i in range(20):\n    print('line %d' % i)\n", encoding="utf-8")

    rc = mod.run_step("plain", [sys.executable, str(script)], io.StringIO(), timeout=90)
    out = capsys.readouterr().out
    assert rc == 0
    assert "line 19" in out and "line 8" in out, out
    assert "line 7" not in out, f"超过 12 行的普通输出仍要截断：{out!r}"


# ---------------------------------------------------------------- 演练必须隔离持仓与现金
def test_stage_trade_dry_run_keeps_holdings_and_cash_off_production(monkeypatch, tmp_path):
    """演练要连持仓与现金一起隔离，不只是 orders.csv。

    2026-10-28 实测后果：`pull-holdings` 把演练时拉到的真实持仓写进生产
    `live/holdings.csv`，15:35 的 reconcile 把它当「期初持仓」、当日成交再加一遍
    —— 000678 从 10400 变成 20800（翻倍）。只隔离 orders.csv 挡不住这个，
    而且演练本来只想看「会出什么单」，不该动账户账本。
    """
    import argparse
    import os
    from pathlib import Path

    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-10-28")
    monkeypatch.setattr(mod, "find_recent_orders", lambda cfg, out_dir=None: None)
    seen = {}

    def fake_retry(name, cmd, log, **kw):
        seen[name] = cmd
        return 0

    def fake_step(name, cmd, log, **kw):
        seen[name] = cmd
        return 0

    monkeypatch.setattr(mod, "run_step_retry", fake_retry)
    monkeypatch.setattr(mod, "run_step", fake_step)

    cfg = {"python_data": "py", "data_dir": "data/x", "holdings": "live/holdings.csv",
           "out_dir": "live", "log_dir": "live/logs", "position": 0.5,
           "strategy": "hype_watch", "themes": None}
    devnull = open(os.devnull, "w", encoding="utf-8")

    rc = mod.stage_trade(cfg, devnull, argparse.Namespace(dry_run=True))
    assert rc == 0, rc
    pull = seen["pull-holdings"]
    assert pull[pull.index("--out") + 1] == "live/_dryrun/holdings.csv", \
        f"演练仍写生产持仓：{pull}"
    assert "_dryrun" in pull[pull.index("--cash-out") + 1], f"现金也要隔离：{pull}"
    sig = seen["live_signal[hype_watch]"]
    assert sig[sig.index("--holdings") + 1] == "live/_dryrun/holdings.csv", \
        f"信号要读隔离持仓，否则与 --out 不一致：{sig}"

    # 正式运行仍然写生产路径（默认分支不变）
    seen.clear()
    rc = mod.stage_trade(cfg, devnull, argparse.Namespace(dry_run=False))
    assert rc == 0
    pull = seen["pull-holdings"]
    assert pull[pull.index("--out") + 1] == "live/holdings.csv", pull
    cash_arg = pull[pull.index("--cash-out") + 1]
    assert cash_arg.endswith("cash_2026-10-28.txt") and "_dryrun" not in cash_arg, cash_arg
    sig = seen["live_signal[hype_watch]"]
    assert sig[sig.index("--holdings") + 1] == "live/holdings.csv", sig
    devnull.close()


# ---------------------------------------------------------------- 执行日实时价定价（方案 A）
def test_execution_pricing_uses_live_price_not_signal_close():
    """挂单价必须来自执行日实时价，不是 orders.csv 里的信号日收盘价。

    2026-10-28 实测三笔全错、方向还不一致：000678 挂 16.01（昨收）而当日最低 16.66
    ——真实市场整天买不到，仿真凭空 +10%；601086 挂 12.62 而开盘 12.26，多付 3%。
    回测 `backtest/execution.py` 用的是 `price_col="open"`（t+1 开盘价 + 滑点），
    实盘挂信号日收盘价等于假设「任何票都能按昨收价买到」，系统性偏乐观。
    """
    mod = _load_script("gm_bridge.py")
    quotes = {
        "AAA": {"price": 16.96, "limit_up": 17.61, "limit_down": 14.41, "suspended": False},
        "BBB": {"price": 12.26, "limit_up": 13.88, "limit_down": 11.36, "suspended": False},
    }
    rows = [
        {"symbol": "AAA", "side": "buy", "shares": 10400, "price": 16.01, "amount": 166504.0},
        {"symbol": "BBB", "side": "sell", "shares": 1000, "price": 12.62, "amount": 12620.0},
        {"symbol": "CCC", "side": "hold", "shares": 0, "price": 1.0, "amount": 0.0},
    ]
    out, st = mod.apply_execution_pricing(rows, quotes, slippage_rate=0.0005)

    assert out[0]["price"] == 16.97, out[0]        # 16.96×1.0005=16.9685 -> 向上取整到分
    assert out[0]["amount"] == round(10400 * 16.97, 2)
    assert out[1]["price"] == 12.25, out[1]        # 12.26×0.9995=12.2539 -> 向下取整到分
    assert out[2] == rows[2], "hold 行必须原样透传，不参与定价"
    assert st["repriced"] == 2 and st["scaled"] == 1.0
    # 原始 orders 不能被就地改写（对账还要看意图价）
    assert rows[0]["price"] == 16.01


def test_execution_pricing_clamps_to_limit_prices():
    """挂单价不能越过当日涨跌停价（真实市场也不允许越界报价）。"""
    mod = _load_script("gm_bridge.py")
    quotes = {
        "UP": {"price": 17.60, "limit_up": 17.61, "limit_down": 14.41, "suspended": False},
        "DN": {"price": 14.42, "limit_up": 17.61, "limit_down": 14.41, "suspended": False},
    }
    out, _ = mod.apply_execution_pricing(
        [{"symbol": "UP", "side": "buy", "shares": 100, "price": 16.01, "amount": 1601.0},
         {"symbol": "DN", "side": "sell", "shares": 100, "price": 15.00, "amount": 1500.0}],
        quotes, slippage_rate=0.01)
    assert out[0]["price"] == 17.61, f"买入价不能超过涨停价：{out[0]}"
    assert out[1]["price"] == 14.41, f"卖出价不能低于跌停价：{out[1]}"


def test_execution_pricing_scales_buys_to_cash_in_lots():
    """现金不足时按比例缩减全部买单（整手），不是按顺序丢掉靠后的标的。

    与 `ExecutionSimulator` 同口径：按序丢弃会造成与代码字典序相关的偏差。
    """
    mod = _load_script("gm_bridge.py")
    quotes = {s: {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False}
              for s in ("A", "B")}
    rows = [{"symbol": s, "side": "buy", "shares": 10000, "price": 9.0, "amount": 90000.0}
            for s in ("A", "B")]
    # 每笔 10000×10.01=100,100，合计 200,200；预算 100,000 -> 需缩到约 45%
    out, st = mod.apply_execution_pricing(rows, quotes, slippage_rate=0.001, cash=100_000.0)

    assert st["scaled"] < 1.0, st
    for r in out:
        assert r["shares"] % mod.LOT_SIZE == 0, f"必须整手：{r}"
        assert r["shares"] > 0, f"两笔都要保留（比例缩减不是按序丢弃）：{out}"
    total = sum(r["shares"] * r["price"] for r in out)
    assert total <= 100_000.0 + 1e-6, f"缩完仍超预算：{total}"
    # 两笔股数应当一致（标的对称、价相同）
    assert out[0]["shares"] == out[1]["shares"], out


def test_execution_pricing_without_cash_does_not_scale():
    """没传 --cash 就不约束（手动调 gm_bridge 时的默认行为）。"""
    mod = _load_script("gm_bridge.py")
    quotes = {"A": {"price": 10.0, "limit_up": 11.0, "limit_down": 9.0, "suspended": False}}
    rows = [{"symbol": "A", "side": "buy", "shares": 10000, "price": 9.0, "amount": 90000.0}]
    out, st = mod.apply_execution_pricing(rows, quotes)
    assert out[0]["shares"] == 10000 and st["scaled"] == 1.0


# ---------------------------------------------------------------- 等到开盘再下单
def test_wait_until_skips_when_past_or_bad_format(monkeypatch):
    """已过目标时刻就立即下单（机器晚开机），格式错只告警不等待。"""
    mod = _load_script("live_auto.py")
    slept = []
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))

    assert mod._wait_until("00:00:01") == 0.0, "已过的时刻不该等"
    assert mod._wait_until("bad") == 0.0, "格式错不该等"
    assert slept == [], f"这两种情况都不该 sleep：{slept}"


def test_wait_until_sleeps_to_target(monkeypatch):
    """未到目标时刻就 sleep 到那一刻（下单时才有开盘价）。"""
    mod = _load_script("live_auto.py")
    slept = []
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    wait = mod._wait_until("23:59:59")
    assert wait > 0, wait
    assert len(slept) == 1 and slept[0] == wait, slept


def test_stage_trade_waits_for_order_time_before_placing(monkeypatch, tmp_path):
    """真实下单前必须等到 order_time（09:30:05），不能 09:15 拉完信号就挂单。

    计划任务固定在 09:29 启动，而修改任务时间要重新输入注册时那个管理员密码
    （Windows 对「存储密码」的任务，任何配置变更都要求重输）——所以等待放在脚本里。
    这条测试锁住「等待确实发生在 place-orders 之前」，与计划任务的时间无关。
    """
    import argparse
    import os
    from pathlib import Path

    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-10-28")

    orders_file = Path(tmp_path) / "live" / "2026-10-27" / "orders.csv"
    orders_file.parent.mkdir(parents=True)
    orders_file.write_text("symbol,side,shares,price,amount,note\n"
                           "600000,buy,100,10.0,1000,x\n", encoding="utf-8")
    monkeypatch.setattr(mod, "find_recent_orders", lambda cfg, out_dir=None: orders_file)
    monkeypatch.setattr(mod, "run_step_retry", lambda *a, **k: 0)
    monkeypatch.setattr(mod, "run_step", lambda *a, **k: 0)

    waited = []
    monkeypatch.setattr(mod, "_wait_until",
                        lambda t, log=None: (waited.append(t), 0.0)[1])
    # 下单窗口闸门与本研究无关（这条锁的是"等待发生在 place-orders 之前"），
    # 何况测试是在晚上跑的，真实时间早就过了 09:50。
    monkeypatch.setattr(mod, "trade_window_ok", lambda cfg, now=None: (True, "09:50"))

    cfg = {"python_data": "py", "data_dir": "data/x", "holdings": "live/holdings.csv",
           "out_dir": "live", "log_dir": "live/logs", "position": 0.5,
           "strategy": "hype_watch", "themes": None,
           "order_time": "09:30:05", "auto_trade": True,
           "order_type": "limit", "max_orders": 200, "slippage_rate": 0.0005}
    devnull = open(os.devnull, "w", encoding="utf-8")

    rc = mod.stage_trade(cfg, devnull, argparse.Namespace(dry_run=False))
    assert rc == 0, rc
    assert waited == ["09:30:05"], f"真实下单前必须等到 order_time：{waited}"

    # 演练随时可跑，不等到点
    waited.clear()
    rc = mod.stage_trade(cfg, devnull, argparse.Namespace(dry_run=True))
    assert rc == 0
    assert waited == [], f"dry-run 不该等：{waited}"

    # --no-wait 供手动测试绕过
    waited.clear()
    rc = mod.stage_trade(cfg, devnull, argparse.Namespace(dry_run=False, no_wait=True))
    assert rc == 0
    assert waited == [], f"--no-wait 不该等：{waited}"
    devnull.close()


# ---------------------------------------------------------------- 推送要带交易内容
def _seed_live(tmp_path):
    """造一套 live/ 目录：委托、成交、净值历史。"""
    from pathlib import Path
    d = Path(tmp_path) / "live" / "2026-10-29"
    d.mkdir(parents=True)
    (d / "orders.csv").write_text(
        "symbol,side,shares,price,amount,note\n000530,buy,20800,8.23,171184,x\n",
        encoding="utf-8")
    (d / "placement.csv").write_text(
        "symbol,side,shares,price,amount,note\n"
        "002164,sell,10000,17.2,172000,clear\n"
        "000530,buy,20800,8.41,174928,rebalance\n"
        "002943,buy,6200,26.63,165106,rebalance\n", encoding="utf-8")
    fills = Path(tmp_path) / "fills"
    fills.mkdir()
    (fills / "2026-10-30.csv").write_text(
        "symbol,side,shares,price,fee\n"
        "000530,buy,20800,8.4100,0.00\n002164,sell,10000,17.2000,0.00\n", encoding="utf-8")
    (Path(tmp_path) / "live" / "equity_history.csv").write_text(
        "trade_date,equity\n2026-10-20,1000000.0\n2026-10-29,1030831.82\n", encoding="utf-8")


def test_trade_lines_use_placement_not_signal_price(tmp_path, monkeypatch):
    """推送里的委托要念**实际挂单价**（placement.csv），不是信号日意图价。

    两者常差好几个点（10-29 的 000678：意图 17.61、实挂 18.86）。念 orders.csv 等于
    告诉人一个当天根本没挂过的价格。卖出要排在买入前面（与下单顺序一致）。
    """
    from pathlib import Path
    _seed_live(tmp_path)
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))

    lines = mod.trade_lines({"out_dir": "live"})
    text = "\n".join(lines)
    assert "今日委托 3 笔" in text, text
    assert "8.41" in text and "8.23" not in text, f"应为实挂价而非意图价：{text}"
    assert text.index("卖 002164") < text.index("买 000530"), "先卖后买"
    assert "买入 2 笔 340,034" in text and "卖出 1 笔 172,000" in text, text


def test_settle_lines_include_fills_positions_and_pnl(tmp_path, monkeypatch):
    """收盘推送要有成交、持仓、净值、日盈亏、累计。"""
    from pathlib import Path
    _seed_live(tmp_path)
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "account_id": "A1", "nav": 990495.83, "available": 505675.82,
        "positions": [{"symbol": "000530", "volume": 20800, "cost_price": 0.0,
                       "price": 7.92}]})

    text = "\n".join(mod.settle_lines({"out_dir": "live", "fills_dir": "fills"}, "2026-10-30"))
    assert "今日成交 2 笔" in text, text
    assert "持仓 1 只" in text and "164,736" in text, text
    assert "净值 990,495.83" in text, text
    assert "-40,335.99" in text and "-3.91%" in text, f"日盈亏要算出来：{text}"
    assert "-0.95%" in text, f"累计要用 equity_history 首行作基数：{text}"


def test_settle_lines_skip_pnl_when_no_history(tmp_path, monkeypatch):
    """没有净值历史时不硬编日盈亏（宁可少一行，也不要编一个错的）。"""
    from pathlib import Path
    d = Path(tmp_path) / "fills"
    d.mkdir()
    (d / "2026-10-30.csv").write_text(
        "symbol,side,shares,price,fee\n000530,buy,100,8.41,0.00\n", encoding="utf-8")
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "nav": 990495.83, "available": 500000.0, "positions": []})

    text = "\n".join(mod.settle_lines({"out_dir": "live", "fills_dir": "fills"}, "2026-10-30"))
    assert "净值 990,495.83" in text, text
    assert "较上日" not in text, f"没有历史就不该编日盈亏：{text}"


def test_account_snapshot_returns_none_instead_of_raising(tmp_path, monkeypatch):
    """账户拉不到只返回 None——推送不能因为拿不到净值就让跑完的交易报错。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    assert mod.account_snapshot({"python_data": "definitely-not-a-python"}) is None


def test_status_json_is_parseable_and_text_mode_unchanged(monkeypatch, capsys):
    """`status --json` 给推送用；不带 --json 时仍是原来那份文本。"""
    import argparse
    import json
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_run_in_context", lambda body, timeout=120: {
        "ok": True, "account_id": "A1",
        "cash": {"nav": 990495.83, "available": 505675.82},
        "positions": [{"symbol": "000530", "volume": 20800,
                       "cost_price": 0.0, "price": 7.92}]})

    assert mod.cmd_status(argparse.Namespace(as_json=True)) == 0
    data = json.loads(capsys.readouterr().out.strip())
    assert data["nav"] == 990495.83 and data["available"] == 505675.82
    assert data["positions"][0]["symbol"] == "000530"

    assert mod.cmd_status(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "净值 nav" in out and "990,495.83" in out and "000530" in out, out


# ---------------------------------------------------------------- 推送要带交易内容
def _seed_live(tmp_path):
    """造一套 live/ 目录：委托、成交、净值历史。"""
    from pathlib import Path
    d = Path(tmp_path) / "live" / "2026-10-29"
    d.mkdir(parents=True)
    (d / "orders.csv").write_text(
        "symbol,side,shares,price,amount,note\n000530,buy,20800,8.23,171184,x\n",
        encoding="utf-8")
    (d / "placement.csv").write_text(
        "symbol,side,shares,price,amount,note\n"
        "002164,sell,10000,17.2,172000,clear\n"
        "000530,buy,20800,8.41,174928,rebalance\n"
        "002943,buy,6200,26.63,165106,rebalance\n", encoding="utf-8")
    fills = Path(tmp_path) / "fills"
    fills.mkdir()
    (fills / "2026-10-30.csv").write_text(
        "symbol,side,shares,price,fee\n"
        "000530,buy,20800,8.4100,0.00\n002164,sell,10000,17.2000,0.00\n", encoding="utf-8")
    (Path(tmp_path) / "live" / "equity_history.csv").write_text(
        "trade_date,equity\n2026-10-20,1000000.0\n2026-10-29,1030831.82\n", encoding="utf-8")


def test_trade_lines_use_placement_not_signal_price(tmp_path, monkeypatch):
    """推送里的委托要念**实际挂单价**（placement.csv），不是信号日意图价。

    两者常差好几个点（10-29 的 000678：意图 17.61、实挂 18.86）。念 orders.csv 等于
    告诉人一个当天根本没挂过的价格。卖出要排在买入前面（与下单顺序一致）。
    """
    from pathlib import Path
    _seed_live(tmp_path)
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))

    lines = mod.trade_lines({"out_dir": "live"})
    text = "\n".join(lines)
    assert "今日委托 3 笔" in text, text
    assert "8.41" in text and "8.23" not in text, f"应为实挂价而非意图价：{text}"
    assert text.index("卖 002164") < text.index("买 000530"), "先卖后买"
    assert "买入 2 笔 340,034" in text and "卖出 1 笔 172,000" in text, text


def test_settle_lines_include_fills_positions_and_pnl(tmp_path, monkeypatch):
    """收盘推送要有成交、持仓、净值、日盈亏、累计。"""
    from pathlib import Path
    _seed_live(tmp_path)
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "account_id": "A1", "nav": 990495.83, "available": 505675.82,
        "positions": [{"symbol": "000530", "volume": 20800, "cost_price": 0.0,
                       "price": 7.92}]})

    text = "\n".join(mod.settle_lines({"out_dir": "live", "fills_dir": "fills"}, "2026-10-30"))
    assert "今日成交 2 笔" in text, text
    assert "持仓 1 只" in text and "164,736" in text, text
    assert "净值 990,495.83" in text, text
    assert "-40,335.99" in text and "-3.91%" in text, f"日盈亏要算出来：{text}"
    assert "-0.95%" in text, f"累计要用 equity_history 首行作基数：{text}"


def test_settle_lines_skip_pnl_when_no_history(tmp_path, monkeypatch):
    """没有净值历史时不硬编日盈亏（宁可少一行，也不要编一个错的）。"""
    from pathlib import Path
    d = Path(tmp_path) / "fills"
    d.mkdir()
    (d / "2026-10-30.csv").write_text(
        "symbol,side,shares,price,fee\n000530,buy,100,8.41,0.00\n", encoding="utf-8")
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "nav": 990495.83, "available": 500000.0, "positions": []})

    text = "\n".join(mod.settle_lines({"out_dir": "live", "fills_dir": "fills"}, "2026-10-30"))
    assert "净值 990,495.83" in text, text
    assert "较上日" not in text, f"没有历史就不该编日盈亏：{text}"


def test_account_snapshot_returns_none_instead_of_raising(tmp_path, monkeypatch):
    """账户拉不到只返回 None——推送不能因为拿不到净值就让跑完的交易报错。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    assert mod.account_snapshot({"python_data": "definitely-not-a-python"}) is None


def test_status_json_is_parseable_and_text_mode_unchanged(monkeypatch, capsys):
    """`status --json` 给推送用；不带 --json 时仍是原来那份文本。"""
    import argparse
    import json
    mod = _load_script("gm_bridge.py")
    monkeypatch.setattr(mod, "_load_account", lambda: ("tok", "acc"))
    monkeypatch.setattr(mod, "_run_in_context", lambda body, timeout=120: {
        "ok": True, "account_id": "A1",
        "cash": {"nav": 990495.83, "available": 505675.82},
        "positions": [{"symbol": "000530", "volume": 20800,
                       "cost_price": 0.0, "price": 7.92}]})

    assert mod.cmd_status(argparse.Namespace(as_json=True)) == 0
    data = json.loads(capsys.readouterr().out.strip())
    assert data["nav"] == 990495.83 and data["available"] == 505675.82
    assert data["positions"][0]["symbol"] == "000530"

    assert mod.cmd_status(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "净值 nav" in out and "990,495.83" in out and "000530" in out, out


# ---------------------------------------------------------------- 推送带股票名称
def test_symbol_names_reads_real_instruments():
    """名字来自 instruments.parquet 的 name 列（推送里只显示代码看不出是哪只票）。"""
    mod = _load_script("live_auto.py")
    names = mod.symbol_names({"data_dir": "data/processed_2025_2026"})
    assert len(names) > 4000, f"只读到 {len(names)} 只"
    assert names.get("600000") == "浦发银行", names.get("600000")


def test_symbol_names_degrades_to_empty(tmp_path, monkeypatch):
    """读不到就返回空字典——名字只是好看，不能因此让推送发不出去。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    assert mod.symbol_names({"data_dir": "data/nonexistent"}) == {}
    assert mod.symbol_names({}) == {}, "没配 data_dir 也不该抛"


def test_order_line_includes_name_when_available():
    mod = _load_script("live_auto.py")
    row = {"symbol": "600000", "side": "buy", "shares": 100, "price": 10.0}
    assert mod._order_line(row, {"600000": "浦发银行"}) == "- 买 600000 浦发银行 100 股 @ 10.00"
    assert mod._order_line(row, None) == "- 买 600000 100 股 @ 10.00", "没有名字就只显示代码"
    assert mod._order_line(row, {}) == "- 买 600000 100 股 @ 10.00"


def test_settle_lines_add_position_names(tmp_path, monkeypatch):
    """持仓行也要名字。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "symbol_names", lambda cfg: {"000530": "示例股份"})
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "nav": 990495.83, "available": 505675.82,
        "positions": [{"symbol": "000530", "volume": 20800,
                       "cost_price": 0.0, "price": 7.92}]})
    text = "\n".join(mod.settle_lines({"out_dir": "live", "fills_dir": "fills"}, "2026-10-30"))
    assert "000530 示例股份" in text, text
    assert "市值 164,736" in text, text

# ---------------------------------------------------------------- 推送带涨跌幅
def test_prev_bars_takes_last_trading_day_before_date():
    """基准必须取 **严格早于 date** 的最后一个交易日，不是"最新一行"。"""
    mod = _load_script("live_auto.py")
    day, bars = mod.prev_bars({"data_dir": "data/processed_2025_2026"}, "2026-10-21")
    assert day == "2026-10-20", day
    assert bars["605179"]["close"] == 21.16 and bars["605179"]["limit_up"] == 22.36
    # 再往前挪一天，基准就退到 10-19，不能被"最新一行"带跑
    day2, _ = mod.prev_bars({"data_dir": "data/processed_2025_2026"}, "2026-10-20")
    assert day2 == "2026-10-19", day2


def test_basis_for_refuses_pct_when_bars_lag_calendar(monkeypatch):
    """行情落后于交易日历时不出涨跌幅。

    否则 bars 停在哪天，"那天到现在"的累计涨幅就被当成"当日涨跌幅"报出去
    （实测能把跨 9 个月的 +45% 标成当天）。宁可少一行数字。
    """
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "prev_bars", lambda cfg, date=None: (
        "2026-10-20", {"000530": {"close": 8.17, "limit_up": 8.58, "limit_down": 7.02}}))
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-10-19", "2026-10-20", "2026-10-21"])
    assert mod.basis_for({"data_dir": "x"}, "2026-10-22") == ({}, "；涨跌幅未算（行情最新 10-20）")


def test_basis_for_keeps_pct_when_aligned():
    """行情对齐（bars 最新 == calendar 的前一交易日）时才给基准。"""
    mod = _load_script("live_auto.py")
    bars, vs = mod.basis_for({"data_dir": "data/processed_2025_2026"}, "2026-10-21")
    assert vs == "；涨跌幅 vs 10-20 收盘", vs
    assert bars["605179"]["close"] == 21.16


def test_basis_for_degrades_to_empty():
    """没有 data_dir / 目录不存在时返回空，不抛。"""
    mod = _load_script("live_auto.py")
    assert mod.basis_for({}, "2026-10-21") == ({}, "")
    assert mod.basis_for({"data_dir": "data/does_not_exist"}, "2026-10-21") == ({}, "")


def test_chg_text_and_limit_marks():
    mod = _load_script("live_auto.py")
    bar = {"close": 9.0, "limit_up": 0.0, "limit_down": 0.0}
    assert mod._chg(10.0, bar) == "+11.11%"
    assert mod._chg(9.0, bar) == "+0.00%"
    assert mod._chg(8.0, bar) == "-11.11%"
    assert mod._chg(10.0, {"close": 9.0, "limit_up": 10.0, "limit_down": 8.1}) == "+11.11% 涨停"
    assert mod._chg(8.1, {"close": 9.0, "limit_up": 10.0, "limit_down": 8.1}) == "-10.00% 跌停"
    assert mod._chg(10.0, None) == "", "没有基准就不给数字"
    assert mod._chg(10.0, {"close": 0.0, "limit_up": 0.0, "limit_down": 0.0}) == ""


def test_order_line_appends_change_only_when_basis():
    """有基准才追加涨跌幅；没基准保持原格式（老测试断言的就是这个）。"""
    mod = _load_script("live_auto.py")
    row = {"symbol": "600000", "side": "buy", "shares": 100, "price": 10.0}
    assert mod._order_line(row) == "- 买 600000 100 股 @ 10.00"
    assert (mod._order_line(row, None, {"600000": {"close": 10.0, "limit_up": 0,
                                                   "limit_down": 0}})
            == "- 买 600000 100 股 @ 10.00　+0.00%")


def test_settle_lines_have_pct_and_sorted_by_market_value(tmp_path, monkeypatch):
    """持仓行带涨跌幅，且按市值从大到小排（重仓一眼可见）。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "symbol_names", lambda cfg: {})
    monkeypatch.setattr(mod, "account_snapshot", lambda cfg: {
        "nav": 990495.83, "available": 505675.82,
        "positions": [
            {"symbol": "002943", "volume": 6200, "cost_price": 0.0, "price": 25.66},
            {"symbol": "000530", "volume": 20800, "cost_price": 0.0, "price": 7.92}]})
    text = "\n".join(mod.settle_lines(
        {"out_dir": "live", "fills_dir": "fills",
         # ROOT 被指到 tmp，行情只能用绝对路径指回去
         "data_dir": str(Path("data/processed_2025_2026").resolve())},
        "2026-10-21"))
    lines = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert lines[0].startswith("- 000530"), f"000530 市值更大，应排第一：{lines}"
    assert "-3.06%" in text, f"000530：7.92 vs 10-20 收盘 8.17：{text}"
    assert "+8.68%" in text, f"002943：25.66 vs 23.61：{text}"
    assert "涨跌幅 vs 10-20 收盘" in text, text
    assert "占净值 33%" in text and "仓位 33%" in text, text

# ---------------------------------------------------------------- 失败要说明白
def _seed_fail_log(tmp_path, body: str, day: str = "2026-11-02"):
    from pathlib import Path
    d = Path(tmp_path) / "live" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{day}.log").write_text(body, encoding="utf-8")


GM_DOWN_LOG = """\n######################################################################
# live_auto stage=trade dry_run=False at 2026-11-02 09:29:03
######################################################################

======================================================================
[09:29:03] pull-holdings
$ python.exe scripts/gm_bridge.py pull-holdings --out live/holdings.csv
gm.api._errors.GmError: {"status": 1010, "message": "无法获取掘金服务器地址列表", "function": "run"}
[exit 1] pull-holdings
  [retry] pull-holdings rc=1, attempt 2
[exit 1] pull-holdings

[live_auto] done rc=1
"""


def test_failure_hint_says_no_order_was_sent(tmp_path, monkeypatch):
    """gm 掉线时必须写明「一笔委托都没发出去」。

    2026-11-02：推送只有「❌ trade 失败 rc=1」，人看不出今天到底下没下单，
    还得 ssh 翻日志。失败消息要把这句最要紧的结论直接给出来。
    """
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _seed_fail_log(tmp_path, GM_DOWN_LOG)
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")

    lines, gm_down = mod.failure_hint({"log_dir": "live/logs"})
    text = "\n".join(lines)
    assert gm_down is True, "1010 要判成 gm 掉线"
    assert "无法获取掘金服务器地址列表" in text, text
    assert "gm 1010" in text and "SDK 版本被终端拒绝" in text, text
    assert "卡在: pull-holdings" in text or "**卡在**: pull-holdings" in text, text
    assert "一笔委托都没发出去" in text, text


def test_failure_hint_warns_partial_orders_on_place_orders(tmp_path, monkeypatch):
    """下单环节出错不能说"没下单"——可能已经发出了一部分。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _seed_fail_log(tmp_path, "\n# live_auto stage=trade dry_run=False at x\n"
                             "[exit 1] live_signal\n[exit 2] place-orders\n")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")

    lines, gm_down = mod.failure_hint({"log_dir": "live/logs"})
    text = "\n".join(lines)
    assert gm_down is False
    assert "可能有部分委托已发出" in text, text
    assert "一笔委托都没发出去" not in text, "这里不能给「没下单」的结论"


def test_failure_hint_only_looks_at_last_run(tmp_path, monkeypatch):
    """同一天重跑过，只看最后一次——早上失败、下午修好后成功，不该再报早上的错。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    body = (GM_DOWN_LOG
            + "\n# live_auto stage=trade dry_run=False at 2026-11-02 14:00:00\n"
              "[exit 0] pull-holdings\n[exit 0] live_signal\n[exit 0] place-orders\n")
    _seed_fail_log(tmp_path, body)
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")

    lines, gm_down = mod.failure_hint({"log_dir": "live/logs"})
    assert lines == [] and gm_down is False, f"最后一次是成功的，不该报旧错：{lines}"


def test_failure_hint_degrades_when_log_missing(tmp_path, monkeypatch):
    """没有日志就返回空，不抛——推送不能因为诊断逻辑再挂一次。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")
    assert mod.failure_hint({"log_dir": "live/logs"}) == ([], False)

# ---------------------------------------------------------------- 数据过期要自愈
def _fake_bars(tmp_path, days):
    """造一个只有 trade_date 列的 bars.parquet（本地 data/ 与服务器不同源，不能依赖）。"""
    from pathlib import Path
    import pandas as pd
    d = Path(tmp_path) / "data"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"trade_date": pd.to_datetime(days),
                  "symbol": ['000001'] * len(days)}).to_parquet(d / "bars.parquet")


def test_data_freshness_detects_stale(tmp_path, monkeypatch):
    """数据最新日 < 交易日历的前一交易日 = 过期。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-10-28", "2026-10-29"])        # bars 停在 10-29
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-10-29", "2026-10-30", "2026-11-02"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert (stale, latest, expected) == (True, "2026-10-29", "2026-10-30")


def _fake_heartbeat(tmp_path, day, rc=0):
    """造 live/heartbeat.json：`day` 当天 data 段留痕（rc=0 成功 / 非 0 失败）。"""
    import json
    from pathlib import Path
    d = Path(tmp_path) / "live"
    d.mkdir(parents=True, exist_ok=True)
    (d / "heartbeat.json").write_text(
        json.dumps({day: {"data": {"rc": rc, "at": day + "T08:31:11",
                                   "dry_run": False}}}),
        encoding="utf-8")


def test_data_freshness_ok_when_caught_up(tmp_path, monkeypatch):
    """bars 到前一交易日就不算过期。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-10-29", "2026-10-30"])
    _fake_heartbeat(tmp_path, "2026-11-02")       # 周一：08:30 的 data 已经跑过
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-10-29", "2026-10-30", "2026-11-02"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert stale is False and latest == expected == "2026-10-30", (stale, latest, expected)


def test_data_freshness_treats_unreadable_as_stale(tmp_path, monkeypatch):
    """读不到数据必须当作过期——当作"够新"就等于放行旧数据。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-02")
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-10-30", "2026-11-02"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data/nope"})
    assert stale is True and latest == "" and expected == "2026-10-30"


def test_data_freshness_catches_calendar_stall(tmp_path, monkeypatch):
    """日历与行情同源停更时，expected 会被算成停更日——兜底必须自己发现。

    2026-11-19 实测：Administrator 被暴力破解锁死，08:30 的 data 段没起来，
    行情停在 11-16，`calendar.csv` 也停在 11-16，于是 `latest < expected`
    恒不成立，trade 拿着 11-16 的信号照常下单。
    """
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-11-13", "2026-11-16"])
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-19")       # 周四
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-11-13", "2026-11-16"])  # 日历同源停更
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert stale is True, (stale, latest, expected)
    assert latest == "2026-11-16" and expected.startswith("2026-11-16"), \
        (latest, expected)


def test_data_freshness_trusts_heartbeat_when_calendar_stalled(tmp_path,
                                                              monkeypatch):
    """今天 data 段确实跑成功过，就不重复补。

    长假后首个交易日同样会出现"日历最新日距今天 ≥2 天"，靠 heartbeat 区分
    "真没跑"与"跑了但没新交易日"。
    """
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-11-13", "2026-11-16"])
    _fake_heartbeat(tmp_path, "2026-11-19")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-19")
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-11-13", "2026-11-16"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert stale is False, (stale, latest, expected)


def test_data_freshness_stale_when_today_data_failed(tmp_path, monkeypatch):
    """心跳里今天 data 段 rc≠0（跑了但失败）仍要补，不能当"跑过"放行。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-11-13", "2026-11-16"])
    _fake_heartbeat(tmp_path, "2026-11-19", rc=3)
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-19")
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-11-13", "2026-11-16"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert stale is True, (stale, latest, expected)


def test_data_freshness_quiet_on_weekend(tmp_path, monkeypatch):
    """非工作日不因为"差 2 天"去补数据。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _fake_bars(tmp_path, ["2026-11-13", "2026-11-16"])
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-21")       # 周六
    monkeypatch.setattr(mod, "trading_days",
                        lambda cfg: ["2026-11-13", "2026-11-16"])
    stale, latest, expected = mod.data_freshness({"data_dir": "data"})
    assert stale is False, (stale, latest, expected)


def test_update_dataset_failure_counts_as_no_order():
    """补数据失败也是"没下单"，推送不能含糊。"""
    mod = _load_script("live_auto.py")
    assert "update_dataset" in mod.NO_ORDER_STEPS


# ---------------------------------------------------------------- 钉钉换行
def test_md_hard_break_adds_two_spaces():
    """钉钉会把单个 \\n 当空格吃掉，必须转成行尾两个空格的硬换行。"""
    mod = _load_script("live_auto.py")
    assert mod.md_hard_break("第一行\n第二行") == "第一行  \n第二行"
    # 空行是段落分隔，保持原样（不能变成"两个空格的行"）
    assert mod.md_hard_break("a\n\nb") == "a  \n\nb"
    # 已经有硬换行的不叠加成四个（多两个无害，但要可预期）
    assert mod.md_hard_break("a  \nb") == "a    \nb"


def test_dingtalk_push_converts_newlines(monkeypatch):
    """真正发出去的 payload 里必须已经是硬换行。"""
    import json as _json
    import urllib.request
    mod = _load_script("live_auto.py")
    sent = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"errcode":0,"errmsg":"ok"}'

    def fake_urlopen(req, timeout=10):
        sent["payload"] = _json.loads(req.data.decode("utf-8"))
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod, "_load_notify",
                        lambda: {"webhook_url": "http://example.invalid/x", "secret": ""})

    assert mod.dingtalk_push("标题", "stage: data\n时间: 08:30\n结果: 成功") is True
    body = sent["payload"]["markdown"]["text"]
    assert "stage: data  \n时间: 08:30  \n结果: 成功" in body, repr(body)


# ---------------------------------------------------------------- 补跑不能乱下单
def test_trade_window_allows_on_time():
    """09:29 启动、09:30 下单，窗口内。"""
    import datetime as dt
    mod = _load_script("live_auto.py")
    ok, deadline = mod.trade_window_ok({}, dt.datetime(2026, 11, 3, 9, 29, 0))
    assert ok is True and deadline == "09:50"


def test_trade_window_blocks_late_rerun():
    """StartWhenAvailable 补跑拖到 11:00，必须挡住——那不是 9:30 的信号价了。"""
    import datetime as dt
    mod = _load_script("live_auto.py")
    ok, deadline = mod.trade_window_ok({}, dt.datetime(2026, 11, 3, 11, 0, 0))
    assert ok is False and deadline == "09:50"
    # 边界：09:50 整还算窗口内，09:51 就不算
    assert mod.trade_window_ok({}, dt.datetime(2026, 11, 3, 9, 50, 0))[0] is True
    assert mod.trade_window_ok({}, dt.datetime(2026, 11, 3, 9, 51, 0))[0] is False


def test_trade_window_is_configurable():
    import datetime as dt
    mod = _load_script("live_auto.py")
    ok, deadline = mod.trade_window_ok({"trade_deadline": "10:10"},
                                       dt.datetime(2026, 11, 3, 10, 5, 0))
    assert ok is True and deadline == "10:10"


def test_failure_hint_explains_missed_window(tmp_path, monkeypatch):
    """被窗口闸门拦下时，推送要说清"今天不交易"及其原因。"""
    from pathlib import Path
    mod = _load_script("live_auto.py")
    _seed_fail_log(tmp_path, "\n# live_auto stage=trade dry_run=False at x\n"
                             "[abort] 现在 11:03:12，已过下单窗口 09:50，放弃下单\n",
                   day="2026-11-03")
    monkeypatch.setattr(mod, "ROOT", Path(tmp_path))
    monkeypatch.setattr(mod, "today", lambda: "2026-11-03")

    lines, gm_down = mod.failure_hint({"log_dir": "live/logs"})
    text = "\n".join(lines)
    assert "今天不下单" in text, text
    assert gm_down is False

def test_fake_gm_is_scoped_to_bridge(fake_gm):
    """The temporary SDK must not intercept unrelated subprocesses in pytest."""
    import subprocess
    import sys
    subprocess.run([sys.executable, "-I", "-S", "-c", "pass"],check=True)
