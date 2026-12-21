# 注册 Windows 计划任务：三个 stage 在交易日自动跑。
# 用法（服务器上，管理员 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File C:\AppData\a_share_quant\deploy\register_tasks.ps1
# 卸载：
#   powershell -ExecutionPolicy Bypass -File ...register_tasks.ps1 -Remove
#
# 三个坑，改这个文件前先读：
# 1. 用 /ru SYSTEM，不要用 /ru Administrator /rp <密码>。Password 登录在
#    Administrator 被爆破锁定时会整段失败（2026-11-18 三阶段全灭，TaskScheduler
#    Event 101/104、错误值 2147944309）；SYSTEM 不需要密码，也不受账户锁定影响。
#    反过来，Register-ScheduledTask + ServiceAccount 会退化成「只使用交互方式」，
#    RDP 一注销就不跑了——所以仍然走 schtasks /ru SYSTEM。
# 2. schtasks **没有工作目录参数**，/tr 里的脚本必须写绝对路径。
#    2026-10-26/27 三天相对路径 + 默认 cwd=System32，Python 报
#    can't open file 退出码 2，脚本一行没跑、一条告警都没有。

param(
    [switch]$Remove,
    [string]$Root = "C:\AppData\a_share_quant",
    [string]$PyData = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
)

$ErrorActionPreference = "Stop"

if ($Remove) {
    # watchdog 只删不建：巡检已停用，但旧机器可能还留着那个任务，卸载时顺手清掉。
    foreach ($n in @("a_share_quant_data","a_share_quant_trade","a_share_quant_settle","a_share_quant_watchdog")) {
        schtasks /delete /tn $n /f | Out-Null
        Write-Output "removed $n"
    }
    exit 0
}

$Script = Join-Path $Root "scripts\live_auto.py"     # 绝对路径，别用相对

$jobs = @(
    @{Name="a_share_quant_data";   Tr=('"'+$PyData+'" "'+$Script+'" --stage data');   At="08:30"},
    # 预留 245 秒给持仓查询、题材接口限流重试与信号计算。
    # 脚本仍等待 live.yaml 的 order_time（09:30:05），禁止提前委托。
    @{Name="a_share_quant_trade";  Tr=('"'+$PyData+'" "'+$Script+'" --stage trade');  At="09:26"},
    @{Name="a_share_quant_settle"; Tr=('"'+$PyData+'" "'+$Script+'" --stage settle'); At="15:35"}
)

foreach ($j in $jobs) {
    schtasks /create /tn $j.Name /tr $j.Tr `
        /sc weekly /d MON,TUE,WED,THU,FRI /st $j.At `
        /ru SYSTEM /rl HIGHEST /f | Out-Null
    Write-Output ("registered " + $j.Name + "  " + $j.At)
}

# 流水线内巡检（scripts/watchdog.py）已停用：不注册计划任务，也不由 live_auto 调用。
# 后果：计划任务没启动时脚本一行没跑，钉钉全程静默，只能靠人自己发现。

Write-Output ""
Write-Output "已注册 3 个任务（SYSTEM 身份，不需要密码；脚本均为绝对路径）。"
Write-Output "查看：schtasks /query /tn a_share_quant_trade /fo LIST /v"
Write-Output "手动触发：schtasks /run /tn a_share_quant_trade"
Write-Output "验证任务真的会跑：触发后看 live\logs\<今天>.log 是否更新、上次结果是否为 0"
