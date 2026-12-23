# 仿真盘自动化部署说明

> **目的**：8 周 paper trading，验证「数据 → 信号 → 下单 → 对账」这条执行链路
> 能不能全自动跑稳。**不是验证策略赚钱**——`reports/` 里的结论是「没有策略通过
> 实盘门槛」，仿真账户赚了或亏了都不构成对策略的判断。

当前掘金仿真使用 [科技核心50双广度与下跌保护](reports/core_defense.md) `dualguardrisk`。从 2025-12-31 起按历史成分复原选股。强市采用信号驱动调仓，波动率目标 35%。半档采用最近五批等额滚动，波动率目标 15%，仓位再乘 0.5。非强势档按核心指数趋势和波动率连续缩放，需站上 MA20。未站上 MA60 时还需 MA20 高于五日前且 20 日方向效率大于 0.25。核心50和全池各自站上个股 MA20 的比例均达一半时保留目标，仅一组达标则减半，均未达标则清零。外层倍数 1.0，单股目标最高 12%，每组最多三分之一预算。委托滑点 0.00075，仍受执行报价、整手、现金及未成交卖出约束。净值从首轮信号的实际账户权益起算，30 个信号日内回撤达 4% 或 6% 时分别保留 75% 或 50% 目标，达 8% 时空仓五个信号日（含触发日）。期满以最后一个冷静日重设短期参考点。120 个信号日内回撤达 15% 或 20% 时上限为目标的 50% 或 25%，两者取低。旧策略的冷静期和净值不参与计算。已有持仓调整不足账户权益 1% 时跳过，新建和清仓除外。

以昨日成分计指数收益，每日按近 20 日平均成交额重选 50 只，缺失退出价冻结并告警。核查最近 61 日七链及核心池，候选数量不足 200 时拒绝出单。旧版 `jointrisk` 只计算风控前目标，保存在同轮摘要 `ai.shadow`，不生成委托或单独计入净值。原账本留在 `live/jointrisk/`。

检查摘要的 `ai.top`、`ai.breadth`、`ai.confirm`、`ai.protect`、`ai.mode`、`ai.gate`、`ai.scale`、`ai.observations` 和 `ai.cooldown_left`。首次正式出信号后开始累计观察天数，演练独立记账。建议至少观察 60 个交易日，逐日核对实际成交、滑点和回撤。

委托、持仓和断路状态放在 `live/dualguardrisk/`，成交回报在 `fills/dualguardrisk/`，监控心跳仍为 `live/heartbeat.json`。需要 requests、掘金、ZZShare 同花顺概念历史和中证指数接口。演练用 `--stage trade --dry-run`，只写 `live/_dryrun/dualguardrisk/` 下的交易文件。回滚前先确认无挂单并核对仿真持仓，服务器上一版程序和配置备份在 `live/_tmp/dualguardrisk_20261223/backup/`。

## 1. 架构

```
Windows 计划任务（周一~周五）
   │
   ├─ 08:30  live_auto.py --stage data     → update_dataset.py   （gm 数据源）
   │
   ├─ 09:26  live_auto.py --stage trade
   │            ├─ gm_bridge.py pull-holdings   （gm SDK 策略模式）
   │            ├─ live_signal_hype.py --dualguardrisk（AI 信号）
   │            ├─ （等到 09:30:05 才下单）        order_time
   │            └─ gm_bridge.py place-orders    （gm SDK 策略模式）
   │
   └─ 15:35  live_auto.py --stage settle
                ├─ gm_bridge.py pull-fills      （gm SDK 策略模式）
                └─ reconcile.py                 （对账 / pandas）
```

**只有一个解释器**（3.12，装了 `gm` 与 pandas）。`live_auto.py` 是纯标准库，
负责编排，不 import 任何一个。

**为什么交易要走 gm SDK 的策略模式**：掘金终端的交易接口只对 `gm` 的 `run()`
策略上下文开放，普通脚本直接调 `get_cash()` 会挂死。`gm_bridge.py` 每次操作
都是"写临时策略 → 子进程 run() → 读 JSON → 删临时文件"，子进程隔离掉事件循环。

## 2. 服务器环境（已就绪）

| 项 | 值 |
|---|---|
| 服务器 | 阿里云 ECS `8.134.172.15`，Windows Server |
| 部署目录 | `C:\AppData\a_share_quant` |
| Python（全部） | `...\Python312\python.exe`（gm 3.0.191 / pandas 3.1.0） |
| 默认 `python` | **3.12**（PATH 已调序） |
| 掘金终端 | `emgm3.exe` 运行中，已登录 |
| 仿真账户 | `test`（普通，模拟撮合 7×24），account_id 见 `config/gm_account.yaml` |
| 初始资金 | 100 万（仿真） |

`config/gm_account.yaml` 存 token 与 account_id，**不进 git**。

## 3. 你要做的（一次性）

1. **确认掘金终端已登录**（登录态掉了交易就取不到账户）。
2. 核对仿真账户的实际净值、现金、持仓与未成交委托。100 万是初始资金，切换策略时不重置账户资金。
3. `auto_trade` 已设为 `true`，计划任务已注册——**周一 08:30 开始自动跑**。
   想先停：`deploy\register_tasks.ps1 -Remove`。

## 4. 验收步骤

```powershell
cd C:\AppData\a_share_quant
$Py = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

# 1) 账户通不通（只读）
& $Py scripts\gm_bridge.py status

# 2) 交易演练，读取仿真持仓，只写隔离目录和日志
& $Py scripts\live_auto.py --stage trade --dry-run

# 3) 核对任务时间与当日日志
Get-ScheduledTask -TaskName a_share_quant* | Get-ScheduledTaskInfo
Get-Content "live\logs\$(Get-Date -Format yyyy-MM-dd).log" -Tail 40
```

## 5. 日常

| 想做什么 | 命令 |
|---|---|
| 看今天跑得怎么样 | `type live\logs\<日期>.log` |
| 看账户 | `& $Py scripts\gm_bridge.py status` |
| 手动触发一次 | `Start-ScheduledTask -TaskName a_share_quant_trade` |
| 紧急撤单 | `& $Py scripts\gm_bridge.py cancel-all` |
| 核对当日目标 | 查看 `live/dualguardrisk/<运行目录>/summary.json` 中的 `ai`、`position`、`circuit_flat` |
| 停掉自动化 | `deploy\register_tasks.ps1 -Remove` |

## 6. 关键约定

* AI 策略每天检查交易资格和仓位，季度限制仅适用于等权策略。配置倍数 1.0 允许模型使用完整预算，当日目标可能为零。
* AI 买单使用限价，按执行报价和滑点定价。先卖后买，未确认卖出不释放额度。实际成交以掘金回报为准。
* 首轮从零冷静日启动。权益写入 `live/dualguardrisk/equity_history.csv`，冷静期写入同目录 `circuit_cooldown.json`，同一执行日重跑不重复扣减。
* **防呆**：单次超过 `max_orders`（默认 200）笔直接拒绝。
* 题材成员请求串行复用连接，相邻请求间额外等待 0.6 秒。指数与题材 HTTP 读取遇到 429、500、502、503、504、超时或连接错误，最多重试三次，分别至少等 5、15、60 秒。服务端要求更久时遵守 Retry-After，超过 120 秒直接终止本轮。信号总超时 600 秒。下单请求不随数据重试。
* 主控给每次 AI 信号分配独立的 `AI_RUN_ID`。检查信号输出的 `AI_SIGNAL_DONE` 与本轮 `summary.json` 的 `run_id` 是否一致。信号异常或验证失败时交易阶段返回 2，超时返回 124。核查当日心跳、日志和成交回报，禁止拿历史委托补发。盘后复算请复制期初持仓、权益和冷静期到独立目录，仅运行信号脚本。
* **重复入账**：`reconcile.py` 自带指纹，同一批成交再跑会退出码 1 并拒绝写盘。
* **日志**：`live/logs/<日期>.log`，每个 stage 追加，失败也写在里面。

## 7. 与回测口径的差异（重要）

| 项 | 回测 | 仿真 | 影响 |
|---|---|---|---|
| 成交价 | t+1 开盘 + 滑点模型 | 执行日 09:30 实时价 ×(1±滑点) 挂限价，成交以实际回报为准 | 口径已对齐（2026-10-28 起）；仍不可直接比收益 |
| 下单时刻 | t+1 开盘 | 09:30:05（计划任务 09:26 启动、脚本等到此刻） | 09:15-09:25 只是竞价申报与撮合，无真实价格 |
| 涨跌停判定 | 执行日开盘价 vs 当日涨跌停价 | 执行日 09:30 现价 vs 当日官方涨跌停价 | 口径已对齐，罕见分歧 |
| 跌停能否买入 | 可以 | 可以（已对齐） | 一致 |
| 涨停能否加仓 | 不可以（不看持仓） | 不可以（同） | 一致 |
| 缺涨跌停价 | `blocked:no_limit_data` | 同（含无涨跌幅新股会被拦） | 新股可交易性分歧 |
| 现金不足 | 按比例缩减全部买单 | 同（比例缩减、整手向下取整） | 一致 |
| 整手约束 | 100 股 | 100 股 | 一致 |
| 成本 | 佣金/印花税/滑点模型 | 仿真按规则收 | 大致一致 |

下单时的涨跌停闸门（`gm_bridge.py place-orders`）把结果落两份文件：
`placement.csv`（发送前记录的委托，存在该文件不能证明下单成功）与
`placement_skipped.csv`（被拦下的 + 原因）。`orders.csv` 是策略意图，不改动。

**结论用途**：8 周后看的是「链路是否无人值守跑稳、成交率如何、滑点多少」，
不是「策略赚不赚钱」。

## 8. 已知边界

* 掘金终端必须保持登录；登录态掉了 `pull-holdings` 会失败，日志里能看到。
* `pull-fills` 的成交回报字段名以实际返回为准，做了防御式取值；
  第一次跑 settle 后**人工核对** `fills/dualguardrisk/<日期>.csv` 与终端里的成交是否一致。
* 数据更新依赖 gm 源；`update_dataset` 失败会让 `live_signal` 因数据过期拒绝出信号
  （这是设计，不是 bug）。
