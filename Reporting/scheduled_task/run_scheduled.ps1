<#
.SYNOPSIS
    Daily runner for PI Enablement Lite. Called by Windows Task Scheduler.

.DESCRIPTION
    Invokes orchestrator.py with non-interactive flags, streams output to a
    dated log file under orchestrator/logs/scheduled/, rotates old logs, and
    returns the orchestrator exit code so Task Scheduler can report success or
    failure.

    This script is designed to be called by Task Scheduler and should not
    normally be run manually (use run_pipeline.ps1 for manual runs).

    Log location: <Reporting>\orchestrator\logs\scheduled\scheduled_YYYYMMDD_HHMMSS.log
    Configuration: <Reporting>\scheduled_task\config.json

.NOTES
    Requires: Python 3.10+ in PATH or configured in config.json > python_exe.
    Task Scheduler should run this with: powershell.exe -NonInteractive -ExecutionPolicy Bypass -File "<path>"
#>

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ── Resolve paths ──────────────────────────────────────────────────────────────
$ScriptDir      = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReportingRoot  = Split-Path -Parent $ScriptDir
$OrchestratorPy = Join-Path $ReportingRoot "orchestrator\scripts\orchestrator.py"
$ConfigPath     = Join-Path $ScriptDir "config.json"
$LogBaseDir     = Join-Path $ReportingRoot "orchestrator\logs\scheduled"

# ── Load config ────────────────────────────────────────────────────────────────
if (-not (Test-Path $ConfigPath)) {
    Write-Error "config.json not found at $ConfigPath"
    exit 1
}
$Cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json

$RetentionDays = if ($null -ne $Cfg.log_retention_days) { [int]$Cfg.log_retention_days } else { 30 }
$ExtraFlags    = if ($null -ne $Cfg.orchestrator_flags)  { [string[]]$Cfg.orchestrator_flags } else { @("--no-gate") }

# ── Find Python ────────────────────────────────────────────────────────────────
$PythonExe = $null
if ($Cfg.python_exe -and (Test-Path $Cfg.python_exe)) {
    $PythonExe = $Cfg.python_exe
}
if (-not $PythonExe) {
    $Found = Get-Command python -ErrorAction SilentlyContinue
    if ($Found) { $PythonExe = $Found.Source }
}
if (-not $PythonExe) {
    Write-Error "Python not found. Set python_exe in scheduled_task\config.json or add Python to PATH."
    exit 1
}

# ── Set up log file ────────────────────────────────────────────────────────────
New-Item -ItemType Directory -Force -Path $LogBaseDir | Out-Null
$Stamp   = Get-Date -Format "yyyyMMdd_HHmmss"
$LogFile = Join-Path $LogBaseDir "scheduled_$Stamp.log"

function Write-Log {
    param([string]$Line)
    $Line | Tee-Object -FilePath $LogFile -Append | Write-Host
}

# ── Header ─────────────────────────────────────────────────────────────────────
$StartTime = Get-Date
Write-Log "=== PI Enablement Lite — Scheduled Run ==="
Write-Log "Started   : $StartTime"
Write-Log "Root      : $ReportingRoot"
Write-Log "Python    : $PythonExe"
Write-Log "Flags     : $($ExtraFlags -join ' ')"
Write-Log "Log       : $LogFile"
Write-Log ""

# ── Verify orchestrator exists ─────────────────────────────────────────────────
if (-not (Test-Path $OrchestratorPy)) {
    Write-Log "ERROR: orchestrator.py not found at $OrchestratorPy"
    exit 1
}

# ── Build command ──────────────────────────────────────────────────────────────
$ArgList = @($OrchestratorPy, "--root", $ReportingRoot) + $ExtraFlags

# ── Run orchestrator ───────────────────────────────────────────────────────────
$ExitCode = 0
try {
    # Stream stdout + stderr together so the log is complete
    & $PythonExe @ArgList 2>&1 | ForEach-Object {
        "$_" | Tee-Object -FilePath $LogFile -Append | Write-Host
    }
    $ExitCode = $LASTEXITCODE
}
catch {
    Write-Log "FATAL: $_"
    $ExitCode = 1
}

# ── Footer ─────────────────────────────────────────────────────────────────────
$EndTime  = Get-Date
$Duration = [math]::Round(($EndTime - $StartTime).TotalSeconds, 1)
Write-Log ""
Write-Log "Finished  : $EndTime"
Write-Log "Duration  : ${Duration}s"
Write-Log "Exit code : $ExitCode"

if ($ExitCode -ne 0) {
    Write-Log ""
    Write-Log "PIPELINE FAILED — check log above for details."
    Write-Log "Log file  : $LogFile"
}

# ── Rotate old logs ────────────────────────────────────────────────────────────
$Cutoff     = (Get-Date).AddDays(-$RetentionDays)
$OldLogs    = Get-ChildItem -Path $LogBaseDir -Filter "scheduled_*.log" -ErrorAction SilentlyContinue |
              Where-Object { $_.LastWriteTime -lt $Cutoff }
$DeletedCnt = ($OldLogs | Measure-Object).Count
if ($OldLogs) {
    $OldLogs | Remove-Item -Force -ErrorAction SilentlyContinue
    Write-Host "Rotated $DeletedCnt log(s) older than $RetentionDays days."
}

exit $ExitCode
