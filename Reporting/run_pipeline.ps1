<#
.SYNOPSIS
    PI Enablement Lite — pipeline launcher.

.DESCRIPTION
    Convenience wrapper around the Python orchestrator.  Run from anywhere;
    the script always resolves the Reporting/ directory relative to itself.

.PARAMETER Run
    Comma-separated list of step IDs to run (whitelist).
    Available step IDs: jira, ss_extract, ss_pipeline, qualify
    Default: all enabled steps in orchestrator_config.json.

.PARAMETER Skip
    Comma-separated list of step IDs to skip.

.PARAMETER DryRun
    Print the execution plan without running anything.

.PARAMETER ContinueOnError
    Continue to later steps even if an earlier step fails.

.PARAMETER NoEnv
    Do not load .env files — environment variables must already be set.

.PARAMETER Config
    Path to an alternative orchestrator_config.json.

.EXAMPLE
    # Full end-to-end run
    .\run_pipeline.ps1

.EXAMPLE
    # Skip the live API call — use the most-recent extract on disk
    .\run_pipeline.ps1 -Skip ss_extract

.EXAMPLE
    # Run only JIRA ingest and qualification
    .\run_pipeline.ps1 -Run jira,qualify

.EXAMPLE
    # Preview what would run
    .\run_pipeline.ps1 -DryRun

.EXAMPLE
    # Keep going even if one step fails
    .\run_pipeline.ps1 -ContinueOnError
#>

[CmdletBinding()]
param (
    # Accept as array so both -Run qualify and -Run jira,qualify work without quoting
    [string[]] $Run             = @(),
    [string[]] $Skip            = @(),
    [switch]   $DryRun,
    [switch]   $ContinueOnError,
    [switch]   $NoEnv,
    [switch]   $NoGate = $true,
    [string]   $Config          = "",
    [string]   $LogDir          = ""
)

Set-StrictMode -Version Latest

# Resolve paths relative to this script's location (Reporting/)
$ReportingRoot = $PSScriptRoot
$OrchestratorScript = Join-Path $ReportingRoot "orchestrator\scripts\orchestrator.py"

if (-not (Test-Path $OrchestratorScript)) {
    Write-Error "Orchestrator not found: $OrchestratorScript"
    exit 1
}

# ── Pipeline lock — prevent concurrent runs that corrupt the SQLite DB ────────
$LockFile = Join-Path $ReportingRoot ".pipeline.lock"
if (-not $DryRun) {
    if (Test-Path $LockFile) {
        $lockContent = Get-Content $LockFile -Raw
        Write-Warning "Pipeline is already running (lock: $LockFile)"
        Write-Warning "Lock contents: $lockContent"
        Write-Warning "If the previous run crashed, delete the lock file and retry."
        exit 1
    }
    $lockInfo = "PID=$PID  Started=$(Get-Date -Format 'yyyy-MM-ddTHH:mm:ss')"
    Set-Content $LockFile $lockInfo -Encoding utf8
}
# ─────────────────────────────────────────────────────────────────────────────

# Build argument list
$PythonArgs = @(
    $OrchestratorScript,
    "--root", $ReportingRoot
)

if ($Run.Count -gt 0)  { $PythonArgs += "--run",  ($Run  -join ",") }
if ($Skip.Count -gt 0) { $PythonArgs += "--skip", ($Skip -join ",") }
if ($DryRun)          { $PythonArgs += "--dry-run"          }
if ($ContinueOnError) { $PythonArgs += "--continue-on-error" }
if ($NoEnv)           { $PythonArgs += "--no-env"            }
if ($NoGate)          { $PythonArgs += "--no-gate"           }
if ($Config)          { $PythonArgs += "--config", $Config  }
if ($LogDir)          { $PythonArgs += "--log-dir", $LogDir }

Write-Host ""
Write-Host "PI Enablement Lite  |  run_pipeline.ps1" -ForegroundColor Cyan
Write-Host "Reporting root : $ReportingRoot"
Write-Host "Orchestrator   : $OrchestratorScript"
if ($DryRun)           { Write-Host "Mode           : DRY RUN" -ForegroundColor Yellow }
if ($Run.Count -gt 0)  { Write-Host "Run filter     : $($Run -join ', ')" }
if ($Skip.Count -gt 0) { Write-Host "Skip           : $($Skip -join ', ')" }
Write-Host ""

# Force UTF-8 I/O for all Python subprocesses (avoids cp1252 encode errors on Windows)
$env:PYTHONUTF8 = "1"

# Run
try {
    python @PythonArgs
    $ExitCode = $LASTEXITCODE
} finally {
    # Always release the lock — even on Ctrl+C or crash
    if (-not $DryRun -and (Test-Path $LockFile)) {
        Remove-Item $LockFile -Force -ErrorAction SilentlyContinue
    }
}

if ($ExitCode -ne 0) {
    Write-Host ""
    Write-Host "Pipeline completed with errors (exit $ExitCode)." -ForegroundColor Red
    exit $ExitCode
}

Write-Host ""
Write-Host "Pipeline completed successfully." -ForegroundColor Green
exit 0
