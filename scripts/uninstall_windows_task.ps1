<#
.SYNOPSIS
    Stops and removes the CloudBridge Windows background Scheduled Task.
#>
param(
    [string]$TaskName = "CloudBridge-MigrationService"
)

$ErrorActionPreference = "SilentlyContinue"
Stop-ScheduledTask -TaskName $TaskName
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Removed scheduled task '$TaskName'. Your local SQLite state in data/ was preserved." -ForegroundColor Yellow
