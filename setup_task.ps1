# Registers a Windows scheduled task that runs update.py every N minutes (no console window).
# Run once:  powershell -ExecutionPolicy Bypass -File setup_task.ps1            (every 10 minutes)
#            powershell -ExecutionPolicy Bypass -File setup_task.ps1 -Minutes 60
# Remove:    Unregister-ScheduledTask -TaskName AIUsageDashboard -Confirm:$false
param([int]$Minutes = 10)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + (Join-Path $root 'update.py') + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName 'AIUsageDashboard' -Description "Update the AI usage dashboard every $Minutes minutes (update.py)" `
  -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "Registered scheduled task 'AIUsageDashboard' every $Minutes min -> $pythonw"
