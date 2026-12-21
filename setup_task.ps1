# Registers a Windows scheduled task that runs update.py every hour (no console window).
# Run once:  powershell -ExecutionPolicy Bypass -File setup_task.ps1
# Remove:    Unregister-ScheduledTask -TaskName AIUsageDashboard -Confirm:$false
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + (Join-Path $root 'update.py') + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(2)) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName 'AIUsageDashboard' -Description 'Hourly update of the AI usage dashboard (update.py)' `
  -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "Registered scheduled task 'AIUsageDashboard' -> $pythonw"
