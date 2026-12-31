# Install/update GUI Idle Lifecycle on Windows.
# Default -Mode Task   : Scheduled Task at user logon (interactive desktop / RDP session,
#                        required for keyboard+mouse idle detection).
#         -Mode Service: Windows service (session 0; headless boxes, self-update/config-driven
#                        idle only, cannot see interactive HID idle or show GUI apps).
param(
    [ValidateSet("Task", "Service")]
    [string]$Mode = "Task",
    [string]$RepoUrl = "https://github.com/archi-en/gui-idle-lifecycle.git",
    [string]$Branch = "main",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "gui-idle-lifecycle")
)
$ErrorActionPreference = "Stop"
$TaskName = "GuiIdleLifecycle"
$ServiceName = "GuiIdleLifecycle"

function Resolve-Python {
    $py = $null
    try {
        $candidates = & py -3 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $candidates) { $py = ($candidates | Select-Object -First 1).Trim() }
    } catch {}
    if (-not $py) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $py = $cmd.Source }
    }
    if (-not $py) { throw "Python 3 not found. Install Python 3 and retry." }
    return $py
}

$python = Resolve-Python
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$appDir = Join-Path $InstallDir "app"
$config = Join-Path $InstallDir "config.json"
$launcher = Join-Path $appDir "run_idle_lifecycle.py"

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

Write-Host "[1/4] syncing code into $appDir"
if (Test-Path (Join-Path $appDir ".git")) {
    git -C $appDir fetch --quiet origin $Branch
    if ($LASTEXITCODE -ne 0) { throw "git fetch failed" }
    git -C $appDir reset --hard --quiet "origin/$Branch"
} else {
    New-Item -ItemType Directory -Force -Path $appDir | Out-Null
    git clone --quiet --branch $Branch $RepoUrl $appDir
}
if ($LASTEXITCODE -ne 0) { throw "git sync failed" }

Write-Host "[2/4] ensuring config at $config"
if (-not (Test-Path $config)) {
    & $python $launcher --config $config init-config
    if ($LASTEXITCODE -ne 0) { throw "init-config failed" }
}

if ($Mode -eq "Service") {
    Write-Host "[3/4] installing Windows service $ServiceName (session 0 / headless)"
    & sc.exe stop $ServiceName 2>$null | Out-Null
    & sc.exe delete $ServiceName 2>$null | Out-Null
    Start-Sleep -Seconds 1
    $binPath = "`"$python`" `"$launcher`" --service --config `"$config`""
    & sc.exe create $ServiceName "binPath= $binPath" "start= auto" "DisplayName= GUI Idle Lifecycle"
    if ($LASTEXITCODE -ne 0) { throw "sc.exe create failed" }
    & sc.exe description $ServiceName "Idle lifecycle daemon (headless/auto-update mode)"
    & sc.exe failure $ServiceName "reset= 86400" "actions= restart/60000/restart/60000/restart/60000"
    & sc.exe start $ServiceName
    Write-Host "[4/4] service status:"
    & sc.exe query $ServiceName
    Write-Host "NOTE: Service mode runs in session 0. For desktop/RDP app wake+sleep, use -Mode Task."
} else {
    Write-Host "[3/4] installing Scheduled Task $TaskName (current user logon, interactive session)"
    $arguments = "`"$launcher`" --config `"$config`" run"
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $appDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew -StartWhenAvailable
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Write-Host "[4/4] starting task"
    Start-ScheduledTask -TaskName $TaskName
    Get-ScheduledTask -TaskName $TaskName | Format-List TaskName, State
}

& $python $launcher --config $config status
