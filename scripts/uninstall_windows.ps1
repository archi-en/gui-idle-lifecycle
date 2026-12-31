param(
    [switch]$Purge,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "gui-idle-lifecycle")
)
$ErrorActionPreference = "SilentlyContinue"
$TaskName = "GuiIdleLifecycle"
$ServiceName = "GuiIdleLifecycle"

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
& sc.exe stop $ServiceName | Out-Null
& sc.exe delete $ServiceName | Out-Null
Write-Host "removed Windows task/service (if present)"
if ($Purge) {
    Remove-Item -Recurse -Force $InstallDir
    Write-Host "purged $InstallDir"
}
