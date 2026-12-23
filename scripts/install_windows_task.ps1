<#
.SYNOPSIS
    Installs CloudBridge as an auto-starting Windows background Scheduled Task.
.DESCRIPTION
    Runs CloudBridge in the background whenever you log in to Windows (no admin required).
    Automatically restarts on failure and resumes any cloud-to-cloud transfer from the exact byte offset.
#>
param(
    [string]$TaskName = "CloudBridge-MigrationService",
    [string]$PythonExe = (Get-Command python).Source
)

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ConfigPath = Join-Path $ProjectDir "config.yaml"

if (-not (Test-Path $ConfigPath)) {
    Write-Error "config.yaml not found at $ConfigPath. Run 'python -m cloudbridge init' and authenticate first."
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "-m cloudbridge -c `"$ConfigPath`" run --watch" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Resumable streaming cloud drive migration service (CloudBridge)." `
    -Force | Out-Null

Write-Host "Installed Windows background task '$TaskName'." -ForegroundColor Green
Write-Host "Start now with:   Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Check dashboard:  http://127.0.0.1:8765"
Write-Host "Uninstall with:   .\scripts\uninstall_windows_task.ps1"
