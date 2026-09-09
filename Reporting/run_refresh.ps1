<#
.SYNOPSIS
    Full platform refresh: pipeline (with AI narrative) then server up.
.PARAMETER Port
    Port for the platform server. Default 8427.
.PARAMETER Skip
    Comma-separated step IDs to skip (passed to orchestrator --skip).
.PARAMETER NoBrowser
    Suppress browser launch after server starts.
.EXAMPLE
    .\run_refresh.ps1
    .\run_refresh.ps1 -Port 8430 -Skip meeting_minutes_qualify -NoBrowser
#>
param(
    [int]$Port = 8427,
    [string]$Skip = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Python = "C:\Python314\python.exe"

Set-Location $Root

# Kill any existing server on this port
$existing = Get-WmiObject Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*platform_server*" -and $_.CommandLine -like "*$Port*" }
if ($existing) {
    $existing | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host "[run_refresh] Killed existing server on port $Port."
}

# Build orchestrator args
$orchArgs = @(
    "orchestrator/scripts/orchestrator.py",
    "--root", $Root,
    "--no-gate",
    "--continue-on-error",
    "--no-diag"
)
if ($Skip) { $orchArgs += "--skip", $Skip }

Write-Host "[run_refresh] Starting pipeline..."
$sw = [System.Diagnostics.Stopwatch]::StartNew()
& $Python @orchArgs
$exitCode = $LASTEXITCODE
$sw.Stop()
$elapsed = [math]::Round($sw.Elapsed.TotalMinutes, 1)
Write-Host "[run_refresh] Pipeline complete in $elapsed min (exit $exitCode)."

# Start server
$serverArgs = "platform_server.py --root . --port $Port --no-browser"
Write-Host "[run_refresh] Starting server on port $Port..."
Start-Process -FilePath $Python -ArgumentList $serverArgs -WorkingDirectory $Root -WindowStyle Hidden

Start-Sleep 2
Write-Host "[run_refresh] Ready -> http://localhost:$Port"

if (-not $NoBrowser) {
    Start-Process "http://localhost:$Port"
}
