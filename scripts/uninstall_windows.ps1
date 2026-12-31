param(
    [switch]$Purge,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "gui-idle-lifecycle")
)
$ErrorActionPreference = "Continue"
$TaskName = "GuiIdleLifecycle"
$ServiceName = "GuiIdleLifecycle"

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 60; $i++) {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $t -or $t.State -ne "Running") { break }
        Start-Sleep -Milliseconds 500
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    if ($?) { Write-Host "removed scheduled task $TaskName" } else { Write-Warning "failed to remove task $TaskName" }
}

$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($svc) {
    $nssm = Get-Command nssm -ErrorAction SilentlyContinue
    if ($nssm) {
        & $nssm.Source stop $ServiceName | Out-Null
        for ($i = 0; $i -lt 60; $i++) {
            $s = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
            if (-not $s -or $s.Status -eq "Stopped") { break }
            Start-Sleep -Milliseconds 500
        }
        & $nssm.Source remove $ServiceName confirm | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host "removed NSSM service $ServiceName" } else { Write-Warning "failed to remove NSSM service $ServiceName" }
    } else {
        Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
        & sc.exe delete $ServiceName | Out-Null
        Write-Host "requested deletion of service $ServiceName (nssm not in PATH)"
    }
}

if ($Purge) {
    Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
    Write-Host "purged $InstallDir (if present)"
}
