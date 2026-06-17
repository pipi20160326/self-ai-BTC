$ErrorActionPreference = "Stop"

$taskName = "CryptoStrategyScheduler"
$workDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python).Source
$script = Join-Path $workDir "scheduler.py"

$action = New-ScheduledTaskAction `
  -Execute $python `
  -Argument "`"$script`"" `
  -WorkingDirectory $workDir

$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Days 7) `
  -RestartCount 3 `
  -RestartInterval (New-TimeSpan -Minutes 5)

Register-ScheduledTask `
  -TaskName $taskName `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Description "Sync Binance klines to MySQL and send strategy alerts." `
  -Force | Out-Null

Write-Host "Installed scheduled task: $taskName"
Write-Host "It starts at Windows logon; scheduler.py handles periodic updates."
