<#
.SYNOPSIS
  Registers / Unregisters the hourly Local Info Hub sync task in Windows Task Scheduler.
.DESCRIPTION
  Runs quietly every hour for WeChat, DingTalk and QQ/TIM.
  If a client is not running, the task skips that platform cleanly.
.EXAMPLE
  .\schedule_task.ps1 -Action Register
  .\schedule_task.ps1 -Action Unregister
  .\schedule_task.ps1 -Action Status
#>
param (
    [ValidateSet("Register", "Unregister", "Status")]
    [string]$Action = "Status"
)

$TaskName = "LocalInfoHubSync"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$HubCtl = Join-Path $ProjectRoot "hubctl.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Python virtual environment not found at: $PythonExe"
    exit 1
}

switch ($Action) {
    "Register" {
        Write-Host "正在注册 Windows 任务计划 [$TaskName] (微信/钉钉/QQ 统一增量同步，每 1 小时执行一次)..."

        $TaskAction = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$HubCtl`" sync --silent --platform all" -WorkingDirectory $ProjectRoot

        $TaskTrigger = New-ScheduledTaskTrigger -Daily -At "00:00"
        $TaskTrigger.RepetitionInterval = (New-TimeSpan -Hours 1)
        $TaskTrigger.RepetitionDuration = (New-TimeSpan -Days 3650)

        $TaskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -Hidden

        Register-ScheduledTask -TaskName $TaskName -Action $TaskAction -Trigger $TaskTrigger -Settings $TaskSettings -Force | Out-Null
        Write-Host "✅ 任务计划 [$TaskName] 注册成功！"
        Write-Host "执行频率: 每 1 小时执行一次"
        Write-Host "策略: 客户端未启动时自动静默跳过，无黑框弹窗"
    }

    "Unregister" {
        Write-Host "正在注销 Windows 任务计划 [$TaskName]..."
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "✅ 任务计划 [$TaskName] 已成功注销。"
    }

    "Status" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($task) {
            $info = Get-ScheduledTaskInfo -TaskName $TaskName
            Write-Host "任务名称: $($task.TaskName)"
            Write-Host "任务状态: $($task.State)"
            Write-Host "上次运行时间: $($info.LastRunTime)"
            Write-Host "上次运行结果: $($info.LastTaskResult)"
            Write-Host "下次运行时间: $($info.NextRunTime)"
        } else {
            Write-Host "任务 [$TaskName] 尚未注册。使用 -Action Register 即可一键注册。"
        }
    }
}
