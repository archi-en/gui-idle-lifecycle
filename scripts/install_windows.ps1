# Install/update GUI Idle Lifecycle on Windows.
# -Mode Task (default): Scheduled Task at user logon in the interactive desktop/RDP session.
#   Run as a normal (non-elevated) user; files live under %LOCALAPPDATA%.
# -Mode Service: NSSM-managed Windows service (session 0, headless / auto-update).
#   Run elevated; files live under %ProgramData%\gui-idle-lifecycle with admin-only write ACLs.
param(
    [ValidateSet("Task", "Service")]
    [string]$Mode = "Task",
    [string]$RepoUrl = "https://github.com/archi-en/gui-idle-lifecycle.git",
    [string]$Branch = "main",
    [string]$InstallDir = ""
)
$ErrorActionPreference = "Stop"
$TaskName = "GuiIdleLifecycle"
$ServiceName = "GuiIdleLifecycle"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($Mode -eq "Task" -and $isAdmin) {
    throw "Task mode must be run as the normal desktop user (not elevated). Use -Mode Service from an elevated shell for NSSM."
}
if ($Mode -eq "Service" -and -not $isAdmin) {
    throw "Service mode requires an elevated PowerShell (NSSM service + ProgramData install)."
}
if (-not $InstallDir) {
    if ($Mode -eq "Service") { $InstallDir = Join-Path $env:ProgramData "gui-idle-lifecycle" }
    else { $InstallDir = Join-Path $env:LOCALAPPDATA "gui-idle-lifecycle" }
}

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

function Invoke-Checked {
    param([string]$Exe, [string[]]$ArgList, [string]$What)
    & $Exe @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit $LASTEXITCODE)" }
}

$python = Resolve-Python
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$appDir = Join-Path $InstallDir "app"
$config = Join-Path $InstallDir "config.json"
$bootstrap = Join-Path $InstallDir "bootstrap.py"
$mirrorLauncher = Join-Path $appDir "run_idle_lifecycle.py"

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
if ($Mode -eq "Service") {
    # Only SYSTEM and Administrators may modify code/config; Users get read/execute only.
    & icacls $InstallDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-32-545:(OI)(CI)RX" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls failed on $InstallDir" }
}

Write-Host "[1/5] syncing code mirror into $appDir"
if (Test-Path (Join-Path $appDir ".git")) {
    Invoke-Checked "git" @("-C", $appDir, "remote", "set-url", "origin", $RepoUrl) "git remote set-url"
    Invoke-Checked "git" @("-C", $appDir, "fetch", "--quiet", "origin", $Branch) "git fetch"
    Invoke-Checked "git" @("-C", $appDir, "reset", "--hard", "--quiet", "origin/$Branch") "git reset"
} else {
    if (Test-Path $appDir) {
        $legacy = "$appDir.legacy-" + (Get-Date -Format "yyyyMMdd-HHmmss")
        Move-Item -Path $appDir -Destination $legacy -Force
    }
    Invoke-Checked "git" @("clone", "--quiet", "--branch", $Branch, $RepoUrl, $appDir) "git clone"
}

Write-Host "[2/5] ensuring config at $config"
if (-not (Test-Path $config)) {
    Invoke-Checked $python @($mirrorLauncher, "--config", $config, "init-config", "--branch", $Branch, "--repo-url", $RepoUrl) "init-config"
}

if ($Mode -eq "Service") {
    & icacls $config /inheritance:r /grant:r "*S-1-5-18:F" "*S-1-5-32-544:F" "*S-1-5-32-545:R" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls failed on $config" }
}

Write-Host "[3/5] deploying managed release"
Invoke-Checked $python @($mirrorLauncher, "--config", $config, "sync-release", "--repo", $appDir, "--force") "sync-release"
if (-not (Test-Path $bootstrap)) { throw "bootstrap missing after sync-release" }

if ($Mode -eq "Service") {
    $nssm = Get-Command nssm -ErrorAction SilentlyContinue
    if (-not $nssm) {
        $candidate = Join-Path $PSScriptRoot "nssm.exe"
        if (Test-Path $candidate) { $nssm = @{ Source = $candidate } } else { throw "nssm not found in PATH (or scripts\nssm.exe)" }
    }
    $nssmExe = $nssm.Source
    Write-Host "[4/5] installing NSSM service $ServiceName (session 0 / headless)"
    $existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existing) {
        & $nssmExe stop $ServiceName | Out-Null
        for ($i = 0; $i -lt 60; $i++) {
            $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
            if (-not $svc -or $svc.Status -eq "Stopped") { break }
            Start-Sleep -Milliseconds 500
        }
        Invoke-Checked $nssmExe @("remove", $ServiceName, "confirm") "nssm remove existing service"
    }
    $logFile = Join-Path $InstallDir "gui-idle-lifecycle.log"
    $params = "`"$bootstrap`" --config `"$config`" --log `"$logFile`" run"
    Invoke-Checked $nssmExe @("install", $ServiceName, $python, $params) "nssm install"
    Invoke-Checked $nssmExe @("set", $ServiceName, "AppDirectory", $InstallDir) "nssm AppDirectory"
    Invoke-Checked $nssmExe @("set", $ServiceName, "Start", "SERVICE_AUTO_START") "nssm Start"
    Invoke-Checked $nssmExe @("set", $ServiceName, "AppStdout", (Join-Path $InstallDir "nssm-stdout.log")) "nssm AppStdout"
    Invoke-Checked $nssmExe @("set", $ServiceName, "AppStderr", (Join-Path $InstallDir "nssm-stderr.log")) "nssm AppStderr"
    Invoke-Checked $nssmExe @("set", $ServiceName, "AppExit", "Default", "Restart") "nssm AppExit"
    Invoke-Checked $nssmExe @("set", $ServiceName, "AppRestartDelay", "5000") "nssm AppRestartDelay"
    Invoke-Checked $nssmExe @("start", $ServiceName) "nssm start"
    Start-Sleep -Seconds 2
    $svc = Get-Service -Name $ServiceName
    if ($svc.Status -ne "Running") { throw "Service $ServiceName is $($svc.Status), expected Running" }
    Write-Host "[5/5] service status: $($svc.Status)"
    Write-Host "NOTE: NSSM service runs in session 0 and cannot observe interactive HID input."
    Write-Host "      Use Task mode for desktop/RDP app wake+sleep; Service mode is for headless/self-update."
} else {
    Write-Host "[4/5] installing Scheduled Task $TaskName (current user logon, interactive session)"
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        for ($i = 0; $i -lt 60; $i++) {
            $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            if (-not $task -or $task.State -ne "Running") { break }
            Start-Sleep -Milliseconds 500
        }
    }
    $logFile = Join-Path $InstallDir "gui-idle-lifecycle.log"
    $arguments = "`"$bootstrap`" --config `"$config`" --log `"$logFile`" run"
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $InstallDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew -StartWhenAvailable
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
    $task = Get-ScheduledTask -TaskName $TaskName
    Write-Host "[5/5] task status: $($task.State)"
}

& $python $bootstrap --config $config status
