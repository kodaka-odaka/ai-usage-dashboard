# Sets up this PC for the AI usage dashboard and registers a scheduled task that runs update.py every N minutes.
# Run once per PC (after git clone):
#   powershell -ExecutionPolicy Bypass -File setup_task.ps1 -PcName "Desktop"      (every 10 minutes)
#   powershell -ExecutionPolicy Bypass -File setup_task.ps1 -Minutes 60
# -PcName is shown on the dashboard (avoid personal names). It is saved in config.local.json (not uploaded).
# Remove:  Unregister-ScheduledTask -TaskName AIUsageDashboard -Confirm:$false
param([int]$Minutes = 10, [string]$PcName = '')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$script = Join-Path $root 'update.py'

# Commit identity for the data commits (GitHub noreply address, only inside this repository)
Push-Location $root
try {
  if (-not (git config --local --get user.email)) {
    git config --local user.name 'kodaka-odaka'
    git config --local user.email '273479182+kodaka-odaka@users.noreply.github.com'
  }
} finally { Pop-Location }

# First run in the foreground: saves the PC name, reads this PC's Claude Code logs and pushes.
# GitHub may ask you to sign in once here. Reading the logs can take a minute the first time.
$env:PYTHONIOENCODING = 'utf-8'
$runArgs = @($script)
if ($PcName) { $runArgs += @('--pc-name', $PcName) }
& $python @runArgs
if ($LASTEXITCODE -ne 0) { Write-Warning "update.py failed (see state\update.log). The task is registered anyway." }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $script + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName 'AIUsageDashboard' -Description "Update the AI usage dashboard every $Minutes minutes (update.py)" `
  -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "Registered scheduled task 'AIUsageDashboard' every $Minutes min -> $pythonw"
