"""实盘/仿真日循环主控：数据 -> 持仓 -> 信号 -> 下单 -> 对账。

设计
----
* **纯标准库**，不 import pandas / gm —— 不依赖调用方解释器里装了什么，
  具体工作全部 `subprocess` 交给 `config/live.yaml` 里指定的那个解释器
  （`python_data`，必须是装了 gm + pandas 的 3.12）。
* **幂等**：每个 stage 可以重复跑。持仓导出每次覆盖、委托有 `--max-orders`
  防呆、对账有指纹防重复入账（reconcile 自带）。
* **失败要响**：任何一步非零退出都写 `live/logs/<date>.log` 并以非零退出，
  计划任务里配邮件告警。**不静默吞错**。

三个 stage
----------
    data    （建议 08:30）更新行情数据到 T-1
    trade   （建议 09:26）导出持仓 -> 算信号 -> 等开盘 -> 下单
    settle  （建议 15:35）取成交回报 -> 对账 -> 更新持仓

用法
----
    python scripts/live_auto.py --stage data
    python scripts/live_auto.py --stage trade            # 实际下单
    python scripts/live_auto.py --stage trade --dry-run  # 只算不下
    python scripts/live_auto.py --stage settle
    python scripts/live_auto.py --stage all --dry-run    # 全链路演练

配置见 `config/live.yaml`。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Windows 控制台是 GBK，子进程输出里可能有替换符 \ufffd，print 会炸。
# 统一降级成可打印字符，**不让编码问题毁掉一次自动化运行**。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass


def _safe(s: str) -> str:
    return (s or "").encode("gbk", errors="replace").decode("gbk", errors="replace")


# ---------- 配置 ----------
def load_yaml(p: Path) -> dict:
    """最小 YAML 读取（只支持本项目 config 的扁平/两层结构），避免依赖 PyYAML。"""
    if not p.exists():
        return {}
    out: dict = {}
    stack: list[tuple[int, dict]] = [(-1, out)]
    for raw in p.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip().strip("'\"")
        # 去掉行内注释：`200  # 超过这个笔数` -> `200`
        if "#" in v:
            v = v.split("#", 1)[0].strip().strip("'\"")
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1] if stack else out
        if v == "":
            child: dict = {}
            parent[k] = child
            stack.append((indent, child))
        else:
            # 类型猜测：数字 / 布尔 / 字符串
            if v.lower() in ("true", "false"):
                parent[k] = v.lower() == "true"
            else:
                try:
                    parent[k] = int(v)
                except ValueError:
                    try:
                        parent[k] = float(v)
                    except ValueError:
                        parent[k] = v
    return out


def config() -> dict:
    c = load_yaml(ROOT / "config" / "live.yaml")
    c.setdefault("python_data", r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe")
    # 旧配置里的 python_trade（分离的交易解释器）已废弃：gm SDK 与信号/对账同跑 3.12。
    # 留着不报错，但显式提醒——否则有人把它改成别的解释器，会静默失效。
    if "python_trade" in c:
        print("[warn] config/live.yaml 的 python_trade 已废弃（gm SDK 与信号同跑 3.12），"
              "本次忽略，请删掉该行。", flush=True)
        c.pop("python_trade")
    if c.get("strategy") in ("jointrisk", "dualguardrisk"):
        strategy = c["strategy"]
        if (c.get("out_dir"), c.get("holdings"), c.get("fills_dir")) != (
                f"live/{strategy}", f"live/{strategy}/holdings.csv", f"fills/{strategy}"):
            raise ValueError(f"{strategy} requires independent account paths")
    c.setdefault("data_dir", "data/processed_2025_2026")
    c.setdefault("holdings", "live/holdings.csv")
    c.setdefault("fills_dir", "fills")
    c.setdefault("out_dir", "live")
    c.setdefault("sample", "live/sample.json")
    c.setdefault("position", 1.0)
    c.setdefault("auto_trade", False)
    c.setdefault("order_type", "limit")
    c.setdefault("max_orders", 200)
    c.setdefault("ignore_quarter", False)
    c.setdefault("log_dir", "live/logs")
    return c


# ---------- 基础设施 ----------
def log_dir(cfg: dict) -> Path:
    d = ROOT / cfg["log_dir"]
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_step(name: str, cmd: list[str], log, timeout: int = 1800,
             allow_fail: bool = False, extra_env: dict | None = None) -> int:
    """跑一步，输出同时进控制台与日志。返回退出码。"""
    printable = " ".join(cmd)
    log.write(f"\n{'='*70}\n[{dt.datetime.now():%H:%M:%S}] {name}\n$ {printable}\n")
    log.flush()
    print(f"\n--- {name} ---", flush=True)
    # 子进程统一输出 UTF-8：Windows 控制台默认 GBK，中文会被编码毁掉
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if extra_env:
        env.update(extra_env)
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), timeout=timeout,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env)
    except subprocess.TimeoutExpired:
        log.write(f"[FAIL] {name} 超时（>{timeout}s）\n")
        print(f"[FAIL] {name} 超时", flush=True)
        return 124
    except FileNotFoundError as e:
        log.write(f"[FAIL] 找不到可执行文件：{e}\n")
        print(f"[FAIL] 找不到可执行文件：{e}", flush=True)
        return 127

    for stream, tag in ((p.stdout, "out"), (p.stderr, "err")):
        if stream:
            log.write(stream)
            if not stream.endswith("\n"):
                log.write("\n")
    run_id = (extra_env or {}).get("AI_RUN_ID")
    if run_id and p.returncode == 0:
        complete = f"AI_SIGNAL_DONE:{run_id}" in (p.stdout or "").splitlines()
        if not complete or "Traceback (most recent call last):" in (p.stdout or "") + (p.stderr or ""):
            log.write(f"[FAIL] {name} 子进程返回 0，但缺少完成标记或存在异常堆栈\n")
            p.returncode = 2
    log.write(f"[exit {p.returncode}] {name}\n")
    log.flush()

    # 控制台只给摘要，避免计划任务邮件被刷屏；但 [warn]/[FAIL] 必须优先带出来——
    # 它们正是「缺数据要显式告警」的出口，被 tail 截掉等于没有告警。
    # 2026-10-28 实测：信号脚本把「数据最新只到 X，当日日线尚未生成」打在 stdout
    # 第 1 行，后面还有十几行，tail 12 把它整条截掉，只看控制台发现不了。
    lines_out = (p.stdout or "").strip().splitlines()
    alerts = [ln for ln in lines_out if "[warn]" in ln or "[FAIL]" in ln]
    tail = lines_out[-12:]
    shown = alerts + [ln for ln in tail if ln not in alerts]
    for ln in shown:
        print(_safe(ln), flush=True)
    if p.returncode != 0:
        err_tail = (p.stderr or "").strip().splitlines()[-6:]
        for ln in err_tail:
            print("  ! " + _safe(ln), flush=True)
        if not allow_fail:
            print(f"[FAIL] {name} 退出码 {p.returncode}", flush=True)
    if name == "reconcile" and p.returncode == 1:
        import re
        if not re.search(r"(?m)^RECONCILE_DUPLICATE:[0-9a-f]{40}$", p.stdout or ""):
            log.write("[FAIL] 对账退出 1 但没有重复批次标记，请人工核查\n")
            return 2
    return p.returncode


def run_step_retry(name: str, cmd: list[str], log, max_retries: int = 3,
                   wait_seconds: int = 60, timeout: int = 1800,
                   extra_env: dict | None = None) -> int:
    """带重试的 run_step。掘金终端每天自动重启 1~2 次，连接会掉。

    对 **幂等** 的 gm 步骤（更新数据/拉持仓/拉成交/演练下单）自动重试。
    gm_bridge 内部已有连接层重试，这里是**进程级**兜底（终端在脚本执行中间挂掉）。
    非幂等步骤（真实下单）禁用本函数——部分成功再整批重发就是重复下单。
    """
    import time
    rc = run_step(name, cmd, log, timeout=timeout, allow_fail=True, extra_env=extra_env)
    for attempt in range(2, max_retries + 1):
        if rc == 0:
            break
        print(f"  {name} 失败（rc={rc}），等 {wait_seconds}s 重试 "
              f"（第 {attempt}/{max_retries} 次）", flush=True)
        log.write(f"  [retry] {name} rc={rc}, attempt {attempt}\n")
        time.sleep(wait_seconds)
        rc = run_step(name, cmd, log, timeout=timeout, allow_fail=True, extra_env=extra_env)
    if rc != 0:
        print(f"[FAIL] {name} 最终退出码 {rc}（重试 {max_retries} 次后）", flush=True)
    return rc


def today() -> str:
    return dt.date.today().isoformat()


def _wait_until(hhmmss: str, log=None) -> float:
    """等到当天 hh:mm:ss 再往下走；已过就立即返回。返回实际等待秒数。

    为什么需要等：**09:15 只是集合竞价的申报窗口**，09:20-09:25 不可撤单，
    09:25 才撮合出开盘价，09:30 才连续竞价。在 09:15 下单时没有任何真实成交价，
    只能拿信号日收盘价挂限价——2026-10-28 实测 3 笔里 2 笔真实买不到
    （000678 委托 16.01，当日最低 16.66），1 笔多付 3%。
    回测 `execution.py` 的口径是 t+1 **开盘价**，所以必须等开盘后再挂单。

    计划任务 09:26 启动，为接口重试预留时间。脚本等到秒级下单时刻。

    若启动时已过目标时刻（机器晚开机），立即下单——用当时的价格，不假装还赶得上开盘。
    """
    try:
        h, m, s = (int(x) for x in str(hhmmss).split(":"))
    except (TypeError, ValueError):
        print(f"[warn] order_time 格式应为 HH:MM:SS，收到 {hhmmss!r}，不等待", flush=True)
        return 0.0
    now = dt.datetime.now()
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    wait = (target - now).total_seconds()
    if wait <= 0:
        print(f"[info] order_time {target:%H:%M:%S} 已过（现在 {now:%H:%M:%S}），直接下单",
              flush=True)
        return 0.0
    msg = (f"等到 {target:%H:%M:%S} 再下单：09:15-09:25 是集合竞价的申报与撮合阶段"
           f"（09:25 才出开盘价），09:30 起连续竞价")
    print(f"\n{msg}，剩余 {wait / 60:.1f} 分钟", flush=True)
    if log is not None:
        log.write(f"[wait] {msg} wait={wait:.0f}s\n")
        log.flush()
    time.sleep(wait)
    return wait


def find_recent_orders(cfg: dict, max_age_hours: float = 24.0,
                       out_dir: str | None = None) -> Path | None:
    """找最近写入的 orders.csv。

    `live_signal.py` 按**数据日**（as_of）落盘到 `live/<as_of>/orders.csv`，
    而自动化按**执行日**运行，两者常常不是同一天（周五数据、周一执行）。
    所以这里按修改时间找最近 24 小时内的那份，而不是硬拼日期。

    ``out_dir`` 覆盖 cfg 里的目录：演练时信号写到 `live/_dryrun`，
    取委托也得去那儿找，否则会翻到生产目录里的上一轮委托。
    """
    import time
    root = ROOT / (out_dir or cfg["out_dir"])
    if not root.exists():
        return None
    candidates = sorted(root.glob("*/orders.csv"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    now = time.time()
    for p in candidates:
        if now - p.stat().st_mtime <= max_age_hours * 3600:
            return p
    return None


def orders_for_reconcile(orders_path: Path) -> Path:
    """对账口径用「实际发送」的 placement.csv，成交率才不含根本没发出去的单。

    `gm_bridge.py place-orders` 会把真实发送的委托写到同目录 `placement.csv`
    （被涨跌停闸门拦下的写 `placement_skipped.csv`）。没有 placement.csv
    （只算不下、dry-run、下单那步没跑完）就退回 orders.csv（策略意图）；
    只接受本轮 placement。观察池因额度归零时，另认同目录策略摘要和空委托标记。
    """
    p = orders_path.parent / "placement.csv"
    if p.exists() and p.stat().st_mtime >= orders_path.stat().st_mtime:
        return p
    empty = orders_path.with_name("no_submission.csv")
    if not empty.exists() or empty.stat().st_mtime_ns < orders_path.stat().st_mtime_ns:
        return orders_path
    summary_path = orders_path.with_name("summary.json")
    if not summary_path.exists():
        print("[warn] 缺少策略摘要，忽略 no_submission.csv", flush=True)
        return orders_path
    summary = json.loads(summary_path.read_text(encoding="utf-8-sig"))
    if not isinstance(summary, dict) or summary.get("strategy") not in ("hype_watch","ai_full","jointrisk","dualguardrisk"):
        print("[warn] 非观察池摘要，忽略 no_submission.csv", flush=True)
        return orders_path
    with empty.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f, strict=True)
        if (next(rows, None) != ["symbol", "side", "shares", "price", "amount", "note"]
                or next(rows, None) is not None):
            raise ValueError("no_submission.csv 必须只含标准委托表头")
    return empty


# 与 gm_bridge.DATA_GAP_NOTES 必须一致。live_auto 按设计不 import 那个模块
# （纯标准库，子进程隔离），所以这里是副本；test_engine_guards 有一条断言锁住两边相同。
DATA_GAP_NOTES = ("blocked:no_quote", "blocked:no_limit_data")


def skipped_summary(cfg: dict) -> str:
    """统计最近一次下单被闸门拦下的委托，把「缺数据」类单独点出来。

    为什么推送里要带这个：退出码只表达"有没有问题"，不表达"少了哪几笔"。
    部分数据缺口时单照常发（rc=2），钉钉若只说"失败"或只说"成功"，就丢失了
    "有几只票根本没拿到判定依据"这一层——那正是需要人去看行情源的地方
    （2026-10-27 评审 P2-4）。
    """
    orders = find_recent_orders(cfg)
    if orders is None:
        return ""
    p = orders.parent / "placement_skipped.csv"
    if not p.exists():
        return ""
    try:
        with p.open(encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.DictReader(f) if (r.get("symbol") or "").strip()]
    except (OSError, csv.Error):
        return ""
    if not rows:
        return ""
    gap = [r for r in rows if str(r.get("note", "")) in DATA_GAP_NOTES]
    parts = []
    if len(rows) - len(gap):
        parts.append(f"触板/停牌 {len(rows) - len(gap)}")
    if gap:
        parts.append(f"**数据缺失 {len(gap)}** ← 需人工查行情源")
    return f"\n**闸门拦下** {len(rows)} 笔（{'；'.join(parts)}）"


# ---------- 推送用的交易内容 ----------
def _read_rows(path: Path) -> list[dict]:
    """读 CSV，读不到返回空列表——推送不能因为读文件失败而整条不发。"""
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return [r for r in csv.DictReader(f) if (r.get("symbol") or "").strip()]
    except (OSError, csv.Error):
        return []


def _money(x: float) -> str:
    return f"{float(x):,.0f}"


def symbol_names(cfg: dict) -> dict[str, str]:
    """代码 -> 中文名，来自 `data/<dir>/instruments.parquet` 的 name 列。

    只在拼推送时用。**任何失败都返回空字典**——名字只是让消息好读，
    不该因为它让推送发不出去（pandas/pyarrow 缺失、文件正被写、列改名，都算）。
    拿不到名字就退回只显示代码。
    """
    data_dir = cfg.get("data_dir")
    if not data_dir:
        return {}
    try:
        import pandas as pd          # 只有这里用到，不放到模块顶部（保持主流程轻量）
        df = pd.read_parquet(ROOT / data_dir / "instruments.parquet",
                             columns=["symbol", "name"])
    except Exception:                # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    for s, n in zip(df["symbol"], df["name"]):
        name = str(n).strip()
        if name and name.lower() != "nan":
            out[str(s)] = name
    return out


def prev_bars(cfg: dict, date: str | None = None) -> tuple[str, dict[str, dict]]:
    """返回 `(基准日, {代码: {close, limit_up, limit_down}})`，用来算"当日涨跌幅"。

    基准取 `bars.parquet` 里**严格早于 date 的最后一个交易日**。为什么不用
    "最新一行"：行情每天 08:30 才补到前一交易日，T 日运行时最新一行正好是 T-1；
    但哪天更新漏了，最新一行会变成 T-2，拿它当"昨日"就把两天涨跌算成一天，
    而且从数字上看不出来。按 date 过滤 + 标题写明基准日，滞后时能当场看见。

    **任何失败返回 `("", {})`** —— 与 `symbol_names` 同理，涨跌幅只是让消息好读，
    不能因为它让推送发不出去。
    """
    data_dir = cfg.get("data_dir")
    if not data_dir:
        return "", {}
    try:
        import pandas as pd
        df = pd.read_parquet(ROOT / data_dir / "bars.parquet",
                             columns=["trade_date", "symbol", "close",
                                      "limit_up", "limit_down"])
    except Exception:                # noqa: BLE001
        return "", {}
    if date:
        try:
            df = df[df["trade_date"] < pd.Timestamp(str(date))]
        except (TypeError, ValueError):
            return "", {}
    if df.empty:
        return "", {}
    last = df["trade_date"].max()
    day = df[df["trade_date"] == last]
    num = lambda v: float(v) if pd.notna(v) else 0.0  # noqa: E731（NaN 是 truthy，`or 0` 拦不住）
    out = {str(s): {"close": num(c), "limit_up": num(lu), "limit_down": num(ld)}
           for s, c, lu, ld in zip(day["symbol"], day["close"],
                                   day["limit_up"], day["limit_down"])}
    return str(last)[:10], out


def trading_days(cfg: dict) -> list[str]:
    """`calendar.csv` 里的交易日（字符串，可逐个比较大小）。读不到返回空列表。"""
    data_dir = cfg.get("data_dir")
    if not data_dir:
        return []
    try:
        with (ROOT / data_dir / "calendar.csv").open(encoding="utf-8-sig", newline="") as f:
            return [r["trade_date"].strip() for r in csv.DictReader(f)
                    if (r.get("trade_date") or "").strip()]
    except (OSError, csv.Error, KeyError):
        return []


def basis_for(cfg: dict, date: str | None = None) -> tuple[dict[str, dict], str]:
    """涨跌幅基准 + 标题后缀：`({代码: bar}, "；涨跌幅 vs 10-29 收盘")`。

    这里多做一道校验：`bars` 的最新日必须正好是 `date` 的前一交易日。若行情停在
    更早的某天（data 段漏更新），`prev_bars` 给出的"基准"其实是好几天前——
    差额会被当成"当日涨跌幅"报出去（实测把 9 个月的 +45% 标成当天涨幅）。
    宁可少一个数字，也不能给一个看不出错的数字：这种情况下不返回基准，
    改在标题上写明行情停在哪天，那本身就是该告警的事。
    """
    day, bars = prev_bars(cfg, date or dt.date.today().isoformat())
    if not day:
        return {}, ""
    days = [d for d in trading_days(cfg) if d < (date or dt.date.today().isoformat())]
    if days and days[-1] != day:
        return {}, f"；涨跌幅未算（行情最新 {_md(day)}）"
    return bars, f"；涨跌幅 vs {_md(day)} 收盘"


def _md(day: str) -> str:
    """"2026-10-29" -> "10-29"：推送里省掉年份（当日的消息，跨年才需要年）。"""
    return day[5:] if len(day) == 10 else day


def _chg(px: float, bar: dict | None) -> str:
    """涨跌幅文本，如 `-4.39%`；封板时补 `涨停`/`跌停`。没有基准返回空串——不编造。"""
    if not bar:
        return ""
    base = float(bar.get("close") or 0)
    if base <= 0 or px <= 0:
        return ""
    s = f"{(px - base) / base:+.2%}"
    for key, tag in (("limit_up", "涨停"), ("limit_down", "跌停")):
        lim = float(bar.get(key) or 0)
        if lim > 0 and abs(px - lim) < 0.005:      # 浮点半分钱内算封板
            s += f" {tag}"
            break
    return s


def _label(sym: str, names: dict[str, str] | None) -> str:
    name = (names or {}).get(sym, "")
    return f"{sym} {name}".strip() if name else sym


def _order_line(r: dict, names: dict[str, str] | None = None,
                basis: dict[str, dict] | None = None) -> str:
    side = "卖" if (r.get("side") or "").lower() == "sell" else "买"
    shares = int(float(r.get("shares") or 0))
    price = float(r.get("price") or 0)
    line = f"- {side} {_label(r['symbol'], names)} {shares:,} 股 @ {price:.2f}"
    chg = _chg(price, (basis or {}).get(str(r["symbol"])))
    # 全角空格分隔：钉钉/markdown 会把连续半角空格折叠掉，字段就串在一起了。
    return f"{line}　{chg}" if chg else line


def dry_trade_root(cfg):
    name = cfg.get("strategy")
    return f"live/_dryrun/{name}" if name in ("ai_full", "jointrisk", "dualguardrisk") else "live/_dryrun"


def trade_lines(cfg: dict, dry_run: bool = False, date: str | None = None) -> list[str]:
    """「今日委托」块。取 placement.csv（**实际挂单价**），不是 orders.csv 的信号日意图价。

    为什么推送要带这个：光看「✅ trade 成功」不知道今天买了什么、挂的什么价。
    而挂单价和信号日价往往差好几个点（2026-10-29 的 000678：意图 17.61、实挂 18.86），
    这正是人要知道的那层信息。

    涨跌幅 = 挂单价 vs 前一交易日收盘（`date` 缺省为今天，即执行日）。
    """
    dry_root = dry_trade_root(cfg)
    orders = find_recent_orders(cfg, out_dir=dry_root if dry_run else None)
    if orders is None:
        return []
    rows = _read_rows(orders.parent / "placement.csv")
    if not rows:
        return []
    names = symbol_names(cfg)
    basis, vs = basis_for(cfg, date)
    buys = [r for r in rows if (r.get("side") or "").lower() == "buy"]
    sells = [r for r in rows if (r.get("side") or "").lower() == "sell"]
    amt = lambda rs: sum(int(float(r["shares"])) * float(r["price"]) for r in rs)  # noqa: E731
    out = [f"\n**今日委托 {len(rows)} 笔**（挂单价 = 执行日实时价 ×(1±滑点){vs}）"]
    out += [_order_line(r, names, basis) for r in sells + buys]
    out.append(f"买入 {len(buys)} 笔 {_money(amt(buys))} ｜ 卖出 {len(sells)} 笔 {_money(amt(sells))}")
    return out


def account_snapshot(cfg: dict) -> dict | None:
    """调 `gm_bridge.py status --json` 拿净值与持仓现价。任何失败都返回 None。

    推送是"锦上添花"，**绝不能因为它失败而让已经跑完的交易报错**。
    """
    import json as _json
    try:
        p = subprocess.run(
            [cfg["python_data"], "scripts/gm_bridge.py", "status", "--json"],
            cwd=str(ROOT), timeout=180, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    for ln in reversed((p.stdout or "").strip().splitlines()):
        s = ln.strip()
        if s.startswith("{"):
            try:
                return _json.loads(s)
            except ValueError:
                continue
    return None


def equity_series(cfg: dict) -> list[float]:
    """equity_history.csv 里的净值序列（signal 每天 09:26 写前一日收盘值）。"""
    path = ROOT / cfg["out_dir"] / "equity_history.csv"
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            raws = [r.get("equity") for r in csv.DictReader(f) if r.get("equity")]
    except (OSError, csv.Error):
        return []
    vals = []
    for v in raws:
        try:
            vals.append(float(v))
        except (TypeError, ValueError):
            continue
    return vals


def settle_lines(cfg: dict, date: str) -> list[str]:
    """「今日成交 + 持仓 + 账户」块。收盘后这几个数字才是当天的定论。"""
    out: list[str] = []
    names = symbol_names(cfg)
    basis, vs = basis_for(cfg, date)
    fills = _read_rows(ROOT / cfg["fills_dir"] / f"{date}.csv")
    if fills:
        buys = [r for r in fills if (r.get("side") or "").lower() == "buy"]
        sells = [r for r in fills if (r.get("side") or "").lower() == "sell"]
        amt = lambda rs: sum(int(float(r["shares"])) * float(r["price"]) for r in rs)  # noqa: E731
        out.append(f"\n**今日成交 {len(fills)} 笔**（买 {_money(amt(buys))}"
                   f" ｜ 卖 {_money(amt(sells))}{vs}）")
        out += [_order_line(r, names, basis) for r in sells + buys]

    acct = account_snapshot(cfg)
    if not acct:
        return out
    pos = acct.get("positions") or []
    nav = float(acct.get("nav", 0) or 0)
    mv = sum(int(p.get("volume", 0)) * float(p.get("price", 0) or 0) for p in pos)
    if pos:
        # 按市值降序：持仓多了以后，自己算哪个是重仓太费劲。
        ranked = sorted(
            ((int(p.get("volume", 0)) * float(p.get("price", 0) or 0),
              int(p.get("volume", 0)), float(p.get("price", 0) or 0), p) for p in pos),
            key=lambda t: -t[0])
        head = f"\n**持仓 {len(pos)} 只**（市值 {_money(mv)}"
        if nav > 0:
            head += f"　占净值 {mv / nav:.0%}"
        out.append(head + vs + "）")
        for mvv, vol, px, p in ranked[:10]:
            line = f"- {_label(p['symbol'], names)} {vol:,} 股 @ {px:.2f}"
            chg = _chg(px, basis.get(str(p["symbol"])))
            if chg:
                line += f"　{chg}"
            out.append(line + f"　市值 {_money(mvv)}")
        if len(pos) > 10:
            out.append(f"- …还有 {len(pos) - 10} 只")

    out.append("\n**账户**")
    line = f"净值 {nav:,.2f}"
    series = equity_series(cfg)
    if series:
        prev = series[-1]
        if prev > 0:
            line += f"　较上日 {nav - prev:+,.2f}（{(nav - prev) / prev:+.2%}）"
        if len(series) >= 2 and series[0] > 0:
            line += f"　累计 {(nav - series[0]) / series[0]:+.2%}"
    out.append(line)
    tail = f"可用 {float(acct.get('available', 0) or 0):,.2f} ｜ 持仓 {_money(mv)}"
    if nav > 0:
        tail += f"（仓位 {mv / nav:.0%}）"
    out.append(tail)
    return out


# ---------- 失败诊断（推送用） ----------
# gm 错误码 -> 人话。对照 https://myquant.cn/docs2/sdk/cpp/错误码.html，只留会遇上的。
GM_HINTS = {
    "1000": "token 无效",
    "1001": "终端服务连不上（掘金终端没开）",
    "1010": "终端没登录，或 SDK 版本被终端拒绝（重启终端 / 升级 SDK）",
    "1013": "交易服务调用错误（终端异常，需重启终端）",
    "1014": "历史行情服务调用错误",
    "1015": "策略服务调用错误",
    "1019": "交易网关服务调用错误",
    "1020": "ACCOUNT_ID 无效",
    "1025": "认证服务连不上",
    "1100": "交易消息服务连接失败",
}

# 走到这些步骤为止就失败 = 一笔委托都没发出去
NO_ORDER_STEPS = ("pull-holdings", "live_signal", "update_dataset")


def failure_hint(cfg: dict) -> tuple[list[str], bool]:
    """失败时回答两个问题：**为什么**、**有没有下单**。返回 (文本行, 是否 gm 掉线)。

    2026-11-02 的教训：掘金终端拒了老 SDK（1010），trade 第一步 pull-holdings 就挂，
    推送只有「❌ trade 失败 rc=1」。人从这条消息里看不出「今天一笔委托都没发出去」，
    还得 ssh 上去翻日志——而那正是失败当天最该知道的一句话。
    """
    path = log_dir(cfg) / f"{today()}.log"
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], False
    start = 0
    for i, ln in enumerate(raw):
        if ln.startswith("# live_auto stage="):
            start = i                     # 同一天可能重跑多次，只看最后一次
    tail = "\n".join(raw[start:][-150:])

    out: list[str] = []
    gm_down = False
    m = re.search(r'"status":\s*(\d+),\s*"message":\s*"([^"]+)"', tail)
    if m:
        code, msg = m.group(1), m.group(2)
        hint = GM_HINTS.get(code)
        gm_down = code in GM_HINTS
        out.append(f"**失败原因**: {msg}"
                   + (f" —— gm {code}：{hint}" if hint else f"（gm {code}）"))

    steps = [(c, s) for c, s in re.findall(r"\[exit (\d+)\] (\S+)", tail) if c != "0"]
    if "已过下单窗口" in tail:
        out.append("**影响**: 今天不下单——错过 09:30 的窗口，延后成交的价格不可信")
    elif steps:
        step = steps[-1][1]
        out.append(f"**卡在**: {step}")
        if step.startswith("live_signal[") and "HTTPError: 429" in tail:
            out.append("**失败原因** 数据接口限流（HTTP 429），未生成有效信号")
        if step in NO_ORDER_STEPS or step.startswith("live_signal["):
            out.append("**影响**: 一笔委托都没发出去（不是没成交，是没下单）")
        elif step == "place-orders":
            out.append("**影响**: 下单环节出错，**可能有部分委托已发出**，请人工核对成交")
        elif step in ("pull-fills", "reconcile"):
            out.append("**影响**: 当天成交未入账，live/holdings.csv 还是旧的，先别信")
    return out, gm_down


# ---------- 各 stage ----------
def gm_token() -> str:
    """数据源（gm history 接口）只认 GM_TOKEN 环境变量，不认终端登录态。

    2026-10-27 实测：计划任务没带 GM_TOKEN 时 update_dataset 报
    `1000: 错误或无效的token`，数据停在 10-20 五天没人发现。
    token 与交易同一个，统一放 `config/gm_account.yaml`（不入库）。
    """
    return str(load_yaml(ROOT / "config" / "gm_account.yaml").get("token", "") or "").strip()


def stage_data(cfg: dict, log, args) -> int:
    """更新行情数据。"""
    cmd = [cfg["python_data"], "scripts/update_dataset.py",
           "--data-dir", cfg["data_dir"], "--source", "gm"]
    if args.dry_run:
        cmd.append("--dry-run")
    env = {}
    tok = gm_token()
    if tok:
        env["GM_TOKEN"] = tok
    else:
        print("[warn] config/gm_account.yaml 里没有 token，"
              "update_dataset 将尝试 gm 缓存凭据（多半已经失效）", flush=True)
    rc = run_step_retry("update_dataset", cmd, log, timeout=1800, extra_env=env)
    return rc


def _data_ran_today(cfg: dict) -> bool:
    """今天有没有 `data` 段的**成功**记录（读 `live/heartbeat.json`）。

    用于区分"数据段根本没启动"与"启动了但源没有新交易日"：两者都会让行情/
    日历停在旧日，光看文件分不出来。
    """
    import json
    p = ROOT / str(cfg.get("heartbeat_dir") or cfg.get("out_dir") or "live") / "heartbeat.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    rec = (data or {}).get(today()) or {}
    try:
        return int(((rec or {}).get("data") or {}).get("rc", 1)) == 0
    except (TypeError, ValueError):          # 心跳被改坏：当作没跑，宁可多补一次
        return False


def data_freshness(cfg: dict) -> tuple[bool, str, str]:
    """数据是否落后于交易日历：返回 `(是否过期, 数据最新日, 应有最新日)`。

    读不到数据一律当作过期——静默当作"够新"比缺数据更危险。

    为什么 trade 要自己判断：08:30 的 data 段可能压根没被触发（README 第 37 条，
    2026-11-02 就是这样），而 09:29 的 trade 当天一定启动。少了这层判断，
    trade 会拿几天前的数据算信号、照常下单——你不知道自己按哪天的市场状态在买。

    **第二层判定（2026-11-19 补）**：`trading_days()` 读的 `calendar.csv` 与
    `bars.parquet` 同一个 data 目录、同一套更新流程，data 段停摆时两者一起停在
    旧日，`expected` 就被算成停更那天，上面那条 `latest < expected` 恒不成立——
    兜底会在最需要它的时候自我失效。实测：11-18 全天与 11-19 的 08:30 都因
    Administrator 账户被锁而没启动，行情停在 11-16，trade 照常拿 11-16 的信号
    下单。所以日历说"够新"之后还要看两个独立信号：距今天 ≥2 个自然日、且今天
    没有 data 成功留痕。周一距上周五本来就是 3 天，靠 heartbeat 那一层兜住误报；
    长假后首日同理（跑过就没新交易日，不该补）。
    """
    data_dir = cfg.get("data_dir")
    if not data_dir:
        return False, "", ""
    days = [d for d in trading_days(cfg) if d < today()]
    if not days:
        return False, "", ""                 # 没有日历就无从判断，交给消费端
    expected = days[-1]
    try:
        import pandas as pd
        df = pd.read_parquet(ROOT / data_dir / "bars.parquet", columns=["trade_date"])
        latest = str(df["trade_date"].max())[:10]
    except Exception:                        # noqa: BLE001
        return True, "", expected
    if latest < expected:
        return True, latest, expected

    try:
        day = dt.date.fromisoformat(today())
        last_day = dt.date.fromisoformat(latest)
    except ValueError:                       # 日期解析不了：按过期处理（fail-safe）
        return True, latest, expected
    if (day.weekday() < 5
            and (day - last_day).days >= 2
            and not _data_ran_today(cfg)):
        return True, latest, f"{expected}（日历与行情同源停更）"
    return False, latest, expected


def stage_trade(cfg: dict, log, args) -> int:
    """导出持仓 -> 算信号 -> 下单。"""
    py = cfg["python_data"]
    date = today()
    # 演练把持仓与现金也隔离到 live/_dryrun/。只隔离 orders.csv 不够：
    # pull-holdings 若写生产 holdings.csv，15:35 的 reconcile 会把它当「期初持仓」，
    # 再把当日成交加一遍 -> 持仓翻倍。2026-10-28 实测：10400 -> 20800。
    # 演练的目的是看「会出什么单」，不该动账户账本。
    if args.dry_run:
        sig_out = dry_trade_root(cfg)
        holdings_out = sig_out + "/holdings.csv"
        cash_file = ROOT / sig_out / "cash.txt"
    else:
        sig_out = cfg["out_dir"]
        holdings_out = cfg["holdings"]
        cash_file = ROOT / cfg["log_dir"] / f"cash_{date}.txt"

    # 数据兜底：08:30 的 data 段可能压根没被触发（README 第 37 条），
    #    只要 09:26 的 trade 起来了，这里就补一次再交易。trade 自己没启动时
    #    这层兜底同样失效（限制第 37、38 条：巡检已停，只能靠人查日志）。
    #    演练不补：演练不该改 data/。
    if not args.dry_run:
        stale, latest, expected = data_freshness(cfg)
        if stale:
            log.write(f"\n[warn] 数据过期：最新 {latest or '?'}，应为 {expected}，"
                      f"trade 前补一次\n")
            print(f"[warn] 数据过期（最新 {latest or '?'}，应为 {expected}），先补数据",
                  flush=True)
            rc = stage_data(cfg, log, args)
            if rc != 0:
                log.write(f"[error] 补数据失败 rc={rc}，拒绝交易——"
                          f"不用旧数据算信号下单\n")
                return rc
            stale, latest, expected = data_freshness(cfg)
            if stale:
                log.write(f"[error] 补完仍过期（最新 {latest}，应为 {expected}），"
                          f"拒绝交易\n")
                return 1
            log.write(f"[ok] 数据已补到 {latest}\n")

    # 1) 从掘金取持仓与现金
    rc = run_step_retry("pull-holdings", [
        py, "scripts/gm_bridge.py", "pull-holdings",
        "--out", holdings_out,
        "--cash-out", str(cash_file),
    ], log, timeout=120)
    if rc != 0:
        return rc

    cash = None
    if cash_file.exists():
        try:
            cash = float(cash_file.read_text(encoding="utf-8").strip())
        except ValueError:
            cash = None

    # 2) 算信号。--as-of 传【今天】，让季度判断用执行日的月份（R08 F-43）；
    #    数据不够新时 live_signal 自己会回滚到最近交易日。
    #    演练写到 live/_dryrun/ 而不是 live/<date>/：否则演练产出的 orders.csv
    #    会留在生产目录里，被下一轮的 find_recent_orders 当成真委托（PR #12 让
    #    信号脚本的 --dry-run 不写盘，但演练又要过闸门、需要这份文件，只能隔离）。
    strat = str(cfg.get("strategy", "equal_weight")).lower()
    if strat in ("hype_watch", "ai_full", "jointrisk", "dualguardrisk"):
        sig_cmd = [py, "scripts/live_signal_hype.py",
                   "--data-dir", cfg["data_dir"],
                   "--holdings", holdings_out,
                   "--out-dir", sig_out,
                   "--as-of", date,
                   "--position", str(cfg["position"])]
        if strat in ("jointrisk", "dualguardrisk"):
            if cash is None:
                print(f"[FAIL] {strat} 缺少仿真现金")
                return 2
            sig_cmd.append("--" + strat)
        elif strat == "ai_full":
            sig_cmd.append("--ai-full")
        themes = cfg.get("themes")
        if themes and str(themes).lower() not in ("null", "none", ""):
            sig_cmd += ["--themes", str(themes)]
    else:
        sig_cmd = [py, "scripts/live_signal.py",
                   "--data-dir", cfg["data_dir"],
                   "--holdings", holdings_out,
                   "--out-dir", sig_out,
                   "--sample", cfg["sample"],
                   "--as-of", date,
                   "--position", str(cfg["position"])]
    if cash is not None:
        sig_cmd += ["--cash", str(cash)]
    if cfg.get("ignore_quarter"):
        sig_cmd.append("--ignore-quarter")

    run_id = None
    if strat in ("ai_full", "jointrisk", "dualguardrisk"):
        sig_cmd.insert(1, "-u")
        run_id = uuid.uuid4().hex
    options = {"extra_env": {"AI_RUN_ID": run_id}} if run_id else {}
    rc = run_step(f"live_signal[{strat}]", sig_cmd, log, timeout=600, **options)
    if rc != 0:
        return rc

    orders = find_recent_orders(cfg, out_dir=sig_out)
    if run_id:
        try:
            if orders is None:
                raise ValueError("没有生成委托文件")
            meta = json.loads(orders.with_name("summary.json").read_text(encoding="utf8"))
            if (not isinstance(meta, dict) or meta.get("strategy") != strat
                    or not meta.get("ai") or meta.get("run_id") != run_id):
                raise ValueError("AI 委托与本轮信号不匹配")
        except (OSError, ValueError) as exc:
            message = f"[FAIL] {strat} 信号校验失败，拒绝下单：{exc}"
            log.write(message + f"\n[exit 2] live_signal[{strat}]\n")
            print(message, flush=True)
            return 2
    elif orders is None:
        print("最近 24 小时没有生成 orders.csv，不需下单。")
        return 0
    print(f"\n委托文件：{orders}")

    # 2.4) 下单窗口闸门：StartWhenAvailable 的补跑可能拖到下午，
    #      那时 09:30 的信号价已经不作数。--no-wait 视为人工显式放行。
    if not args.dry_run and not getattr(args, "no_wait", False):
        ok, deadline = trade_window_ok(cfg)
        if not ok:
            now_hhmm = dt.datetime.now().strftime("%H:%M:%S")
            log.write(f"[abort] 现在 {now_hhmm}，已过下单窗口 {deadline}，放弃下单\n")
            print(f"[abort] 已过下单窗口 {deadline}（现在 {now_hhmm}），不下单", flush=True)
            return 3

    # 2.5) 等开盘再下单（口径见 _wait_until）。演练与 --no-wait 不等。
    if not args.dry_run and not getattr(args, "no_wait", False):
        _wait_until(str(cfg.get("order_time", "09:30:05")), log)

    # 3) 下单
    #    执行日实时价定价（2026-10-28 方案 A）：挂单价由 gm_bridge 用 current() 的实时价
    #    ×(1±滑点) 重算，与回测 price_col="open" + 滑点对齐；--cash 让它按预算缩减股数。
    #    09:15 那版用信号日收盘价挂单，实测 3 笔里 2 笔真实买不到、1 笔多付 3%。
    price_args = ["--slippage", str(cfg.get("slippage_rate", 0.0005))]
    if strat in ("hype_watch", "ai_full", "jointrisk", "dualguardrisk"):
        price_args.append("--require-cap")
    if cash is not None:
        price_args += ["--cash", str(cash)]

    if args.dry_run or not cfg.get("auto_trade"):
        why = "--dry-run" if args.dry_run else "config live.yaml 的 auto_trade=false"
        print(f"\n{why}：跳过实际下单。委托文件在 {orders}")
        rc = run_step_retry("place-orders(dry-run)", [
            py, "scripts/gm_bridge.py", "place-orders",
            "--orders", str(orders), "--dry-run",
            "--max-orders", str(cfg["max_orders"]), *price_args,
        ], log, timeout=120)
        return rc

    # 真实下单**不能**用 run_step_retry：cmd_place_orders 部分委托异常时返回 2，
    # 重试会把 orders.csv 整批重发——已成功的委托重复买入（评审 P0-2，A.3 实测
    # run_step_retry 对 rc=2 跑满 3 次）。失败直接告警人工处理；真要补单，
    # 必须先查未完成委托与当日成交按 (symbol, side) 去重，本轮不做。
    return run_step("place-orders", [
        py, "scripts/gm_bridge.py", "place-orders",
        "--orders", str(orders),
        "--order-type", str(cfg["order_type"]),
        "--max-orders", str(cfg["max_orders"]), *price_args,
    ], log, timeout=300)


def trade_window_ok(cfg: dict, now: dt.datetime | None = None) -> tuple[bool, str]:
    """当前是否还在当天的下单窗口内。返回 `(是否可下单, 截止时刻)`。

    为什么需要这道闸门：计划任务一旦开了 `StartWhenAvailable`，**错过触发会补跑**。
    补跑可能拖到 11 点甚至下午——而 `_wait_until` 在 order_time 已过时是"直接下单"。
    策略是追涨停苗头，挂单价 = 执行日实时价，9:30 的信号到 11:00 早已不作数，
    按那时的价格成交等于换了个策略。宁可当天不做，也不能按错的价格做。

    2026-11-03 实测：trade 在 9:29 被"错过"（`NumberOfMissedRuns=1`），当天一笔没交易。
    开补跑是为了这个；但补跑必须带时间上限，否则把"漏一次"换成"做错一笔"。
    """
    deadline = str(cfg.get("trade_deadline", "09:50"))
    hhmm = (now or dt.datetime.now()).strftime("%H:%M")
    return hhmm <= deadline, deadline


def stage_settle(cfg: dict, log, args) -> int:
    """取成交回报 -> 对账 -> 更新持仓。"""
    py = cfg["python_data"]
    date = today()
    if args.dry_run:
        log.write("演练跳过结算，不拉成交、不写账\n")
        return 0
    fills_dir = ROOT / cfg["fills_dir"]
    fills_dir.mkdir(parents=True, exist_ok=True)
    fills = fills_dir / f"{date}.csv"
    orders = find_recent_orders(cfg)

    rc = run_step_retry("pull-fills", [
        py, "scripts/gm_bridge.py", "pull-fills",
        "--out", str(fills),
    ], log, timeout=120)
    if rc != 0:
        return rc

    if orders is None:
        print(f"\n最近 24 小时没有委托文件（今天没调仓），跳过对账。")
        return 0

    try:
        rec_orders = orders_for_reconcile(orders)
        if cfg.get("strategy") in ("jointrisk","dualguardrisk") or rec_orders.name == "no_submission.csv":
            meta = json.loads(orders.with_name("summary.json").read_text(encoding="utf-8-sig"))
            if not isinstance(meta, dict) or meta.get("strategy") != str(cfg.get("strategy", "equal_weight")).lower():
                raise ValueError("当前策略与对账委托摘要不匹配")
    except (OSError, ValueError, csv.Error) as exc:
        print(f"[FAIL] 对账来源校验失败，未更新持仓：{exc}", flush=True)
        return 2
    if rec_orders != orders:
        print(f"对账口径：{rec_orders.name}（实际发送的委托），"
              f"不含闸门拦下的 {orders.parent / 'placement_skipped.csv'}", flush=True)

    # reconcile 自带重复入账指纹：同一批成交再跑会退出码 1。
    # 这里把 1 当作"已经对过"，不算失败；其余非零才是问题。
    rc = run_step("reconcile", [
        py, "scripts/reconcile.py",
        "--orders", str(rec_orders),
        "--fills", str(fills),
        "--holdings", cfg["holdings"],
        "--save-holdings", cfg["holdings"],
        "--out", str(orders.parent),
    ], log, timeout=300, allow_fail=True)
    if rc == 1:
        print("这批成交已经入过账，跳过（正常）。")
        return 0
    return rc


STAGES = {
    "data": stage_data,
    "trade": stage_trade,
    "settle": stage_settle,
}


# ---------- 钉钉推送 ----------
def _load_notify() -> dict:
    """读 config/notify.yaml：webhook_url / secret / enabled。"""
    p = ROOT / "config" / "notify.yaml"
    if not p.exists():
        return {}
    c = load_yaml(p)
    if not c.get("enabled", True):
        return {}
    if not c.get("webhook_url"):
        return {}
    return c


def write_heartbeat(cfg: dict, results: list[tuple[str, int]], dry_run: bool) -> None:
    """每次 stage 结束写运行留痕（日期 / stage / rc / 时刻）。

    这也是服务器上 NightWatch「文件心跳」监控的 `live/heartbeat.json`。流水线内的
    `watchdog.py` 巡检已停用，但外部服务看的是文件 mtime，这行不能删。

    ``dry_run`` 的心跳写到 ``live/_dryrun/heartbeat.json``，不碰生产心跳：
    外部文件心跳只看 mtime，分不出演练与真跑——一次手动演练就会把
    「今天根本没跑」这件事掩盖掉（2026-10-28 实测：前一晚演练把心跳续到
    22:37，本该 09:35 报的故障要拖到 16:37，已出监控时段）。
    """
    import json
    out_dir = "live/_dryrun" if dry_run else cfg.get("heartbeat_dir", cfg["out_dir"])
    p = ROOT / out_dir / "heartbeat.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {}          # 心跳文件坏了就重写，不让它挡路
    day = today()
    dayrec = data.setdefault(day, {})
    for s, rc in results:
        dayrec[s] = {"rc": int(rc), "strategy": cfg.get("strategy"),
                     "at": dt.datetime.now().isoformat(timespec="seconds"),
                     "dry_run": bool(dry_run)}
    for k in sorted(data)[:-14]:      # 只留最近 14 天
        data.pop(k, None)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def md_hard_break(text: str) -> str:
    """把单换行换成 markdown 硬换行（行尾两个空格）。

    钉钉 markdown **会把单个 `\\n` 当空格吃掉**——2026-11-03 用户在桌面端截图实测：
    「**stage**: data 时间: 2026-11-03 08:30:43 结果: 成功」三行挤成一行，
    多行告警同样会被折叠。行尾两个空格是 markdown 的硬换行语法，钉钉认这个；
    空行保持原样（段落分隔）。放在 `dingtalk_push` 里统一处理，所有调用方
    都走同一个出口，不用各改一遍。
    """
    lines = text.split("\n")
    last = len(lines) - 1
    return "\n".join(f"{ln}  " if (ln.strip() and i < last) else ln
                     for i, ln in enumerate(lines))


def dingtalk_push(title: str, text: str, timeout: int = 10) -> bool:
    """钉钉自定义机器人（加签）。返回是否发送成功。

    失败只打印不抛：**通知挂了不能把交易也拖死**。
    """
    import base64
    import hashlib
    import hmac
    import json as _json
    import time
    import urllib.parse
    import urllib.request

    text = md_hard_break(text)

    cfg = _load_notify()
    if not cfg:
        return False
    url = str(cfg["webhook_url"])
    secret = str(cfg.get("secret", ""))
    if secret:
        ts = str(round(time.time() * 1000))
        string_to_sign = f"{ts}\n{secret}"
        hmac_code = hmac.new(secret.encode("utf-8"),
                             string_to_sign.encode("utf-8"),
                             digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        url = f"{url}&timestamp={ts}&sign={sign}"

    # markdown 比 text 好读，钉钉支持
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": f"### {title}\n\n{text}"},
    }
    data = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        ok = '"errcode":0' in body.replace(" ", "")
        if not ok:
            print(f"[warn] 钉钉返回非 0：{body[:200]}", flush=True)
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 钉钉推送失败：{type(e).__name__}: {e}", flush=True)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="实盘/仿真日循环主控")
    ap.add_argument("--stage", choices=["data", "trade", "settle", "all"],
                    required=True)
    ap.add_argument("--dry-run", action="store_true",
                    help="数据不写盘 / 下单不发送，全链路演练用")
    ap.add_argument("--no-wait", action="store_true",
                    help="不等 order_time 直接下单（手动测试用；生产不要加）")
    args = ap.parse_args()

    cfg = config()
    ld = log_dir(cfg)
    log_path = ld / f"{today()}.log"
    log = log_path.open("a", encoding="utf-8")
    log.write(f"\n{'#'*70}\n# live_auto stage={args.stage} dry_run={args.dry_run} "
              f"at {dt.datetime.now():%Y-%m-%d %H:%M:%S}\n{'#'*70}\n")

    print(f"stage={args.stage}  dry_run={args.dry_run}  日志 {log_path}", flush=True)

    stages = ["data", "trade", "settle"] if args.stage == "all" else [args.stage]
    worst = 0
    results = []          # (stage, rc) 供推送
    for s in stages:
        # --dry-run 下 data 阶段只预览，避免把"演练"和"真更新"混在一起
        rc = STAGES[s](cfg, log, args)
        results.append((s, rc))
        if rc != 0:
            worst = rc
            if s != "settle":     # settle 允许"已入账"软失败
                break
    log.write(f"\n[live_auto] done rc={worst}\n")
    log.close()

    # ---- 运行留痕（外部文件心跳看 mtime；必须先于推送写：推送挂了留痕也要在）----
    write_heartbeat(cfg, results, args.dry_run)

    # ---- 推送结果（失败不阻断）----
    if not args.dry_run:
        ok = worst == 0
        hint, gm_down = ([], False) if ok else failure_hint(cfg)
        if gm_down:
            # 失败当天最要紧的一句：终端没了，不是"下了单没成交"
            title = f"[量化] ⚠️ {args.stage} 中止：掘金终端不可用"
        else:
            title = ("[量化] " + ("✅ " if ok else "❌ ")
                     + f"{args.stage} {'成功' if ok else '失败 rc=' + str(worst)}")
        lines = [f"**stage**: {args.stage}",
                 f"**时间**: {dt.datetime.now():%Y-%m-%d %H:%M:%S}",
                 f"**结果**: {'成功' if ok else '失败 rc=' + str(worst)}"]
        if cfg.get("strategy") in ("jointrisk", "dualguardrisk"):
            lines.append("**策略** dualguardrisk 科技核心50、双广度与下跌保护"
                         if cfg["strategy"] == "dualguardrisk" else
                         "**策略** jointrisk 强市信号、半档滚动与独立账户风控")
            if ok and args.stage in ("trade", "all"):
                orders = find_recent_orders(cfg)
                if orders:
                    try:
                        meta = json.loads(orders.with_name("summary.json").read_text(encoding="utf-8"))
                        ai = meta["ai"]
                        if cfg["strategy"] == "dualguardrisk":
                            lines.append(f"核心广度 {ai['top']:.1%}，全池 {ai['breadth']:.1%}，"
                                         f"广度倍数 {ai['confirm']:.0%}，保护放行 {ai['protect']}，"
                                         f"原版影子仓位（风控前）{ai['shadow']['position']:.1%}")
                        lines.append(f"市场档位 {ai['gate']:.0%}，目标 {meta['position']:.1%}，"
                                     f"冷静期剩 {ai['cooldown_left']} 日，已记录 {ai['observations']} 个信号日")
                    except (OSError, ValueError, KeyError, TypeError):
                        lines.append("策略摘要读取失败，请核对信号文件")
        elif cfg.get("strategy") == "ai_full":
            lines.append("**策略** AI 产业链趋势与动态风控")
        for s, rc in results:
            lines.append(f"- {s}: {'✓' if rc == 0 else '✗ rc=' + str(rc)}")
        if hint:
            lines.append("")
            lines += hint
        if args.stage in ("trade", "all"):
            # 退出码之外把「今天下了什么单、拦下了哪几笔」带出来：
            # rc=2 只看到"失败"，还得翻日志才知道是没取到行情还是封板；
            # 而挂单价与信号日价往往差好几个点，那是人真正要看的信息。
            summary = skipped_summary(cfg)
            if summary:
                lines.append(summary)
            lines += trade_lines(cfg)
        if args.stage in ("settle", "all"):
            lines += settle_lines(cfg, today())
        lines.append(f"\n日志 {log_path.name}")
        if not ok:
            lines.append("\n**请尽快查看日志**")
        dingtalk_push(title, "\n".join(lines))
    return worst


if __name__ == "__main__":
    sys.exit(main())
