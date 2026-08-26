<#
.SYNOPSIS
    Registers the PI Enablement Lite daily pipeline as a Windows scheduled task.

.DESCRIPTION
    Reads scheduled_task\config.json, validates the Reporting/ structure, generates
    a Task Scheduler XML, and registers the task via Register-ScheduledTask.

    Must be run as Administrator (right-click → Run as Administrator, or from an
    elevated PowerShell terminal).

    To unregister / remove the task later:
        Unregister-ScheduledTask -TaskName "PI Enablement Lite — Daily Pipeline" -Confirm:$false

    To check task status:
        Get-ScheduledTask -TaskName "PI Enablement Lite — Daily Pipeline"

    To run the task immediately (for testing):
        Start-ScheduledTask -TaskName "PI Enablement Lite — Daily Pipeline"

.PARAMETER DryRun
    Print what would be registered without actually creating the task.

.PARAMETER Force
    Replace an existing task with the same name without prompting.

.EXAMPLE
    .\setup_task.ps1
    .\setup_task.ps1 -DryRun
    .\setup_task.ps1 -Force
#>

[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$DryRun,
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ── Resolve paths ──────────────────────────────────────────────────────────────
$ScriptDir     = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReportingRoot = Split-Path -Parent $ScriptDir
$SetupPy       = Join-Path $ScriptDir "scheduler_setup.py"
$ConfigPath    = Join-Path $ScriptDir "config.json"
$RunScript     = Join-Path $ScriptDir "run_scheduled.ps1"
$XmlPath       = Join-Path $ScriptDir "pi_enablement_lite.xml"

Write-Host ""
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host "  PI Enablement Lite — Task Scheduler Setup" -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host "  Reporting root : $ReportingRoot"
Write-Host "  Config         : $ConfigPath"
Write-Host "  Run script     : $RunScript"
Write-Host ""

# ── Check admin ────────────────────────────────────────────────────────────────
$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $IsAdmin -and -not $DryRun) {
    Write-Error "This script must be run as Administrator to register scheduled tasks.`nRight-click setup_task.ps1 and choose 'Run as Administrator'."
    exit 1
}

# ── Locate Python ──────────────────────────────────────────────────────────────
$Cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json

$PythonExe = $null
if ($Cfg.python_exe -and (Test-Path $Cfg.python_exe)) {
    $PythonExe = $Cfg.python_exe
}
if (-not $PythonExe) {
    $Found = Get-Command python -ErrorAction SilentlyContinue
    if ($Found) { $PythonExe = $Found.Source }
}
if (-not $PythonExe) {
    Write-Error "Python not found. Set python_exe in config.json or add Python to PATH."
    exit 1
}
Write-Host "  Python         : $PythonExe"

# ── Run Python pre-flight + generate XML ──────────────────────────────────────
Write-Host "  Running pre-flight validation..."
$PyArgs = @($SetupPy, "--root", $ReportingRoot, "--write-xml", $XmlPath)
& $PythonExe @PyArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "Pre-flight validation failed (exit $LASTEXITCODE). Fix errors above and re-run."
    exit 1
}

# ── Dry run stops here ─────────────────────────────────────────────────────────
if ($DryRun) {
    Write-Host ""
    Write-Host "[DRY RUN] Task XML generated at:" -ForegroundColor Yellow
    Write-Host "  $XmlPath" -ForegroundColor Yellow
    Write-Host "[DRY RUN] Register-ScheduledTask would be called next." -ForegroundColor Yellow
    Write-Host ""
    exit 0
}

# ── Register with Task Scheduler ───────────────────────────────────────────────
$TaskName = $Cfg.task_name

# Remove existing task if --Force
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Existing) {
    if ($Force) {
        Write-Host "  Replacing existing task '$TaskName'..."
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    } else {
        $Choice = Read-Host "  Task '$TaskName' already exists. Replace it? [y/N]"
        if ($Choice -notmatch '^[Yy]') {
            Write-Host "  Cancelled — no changes made."
            exit 0
        }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
}

Write-Host "  Registering task '$TaskName'..."
$XmlContent = Get-Content -Raw -Encoding Unicode $XmlPath
Register-ScheduledTask -TaskName $TaskName -Xml $XmlContent -Force | Out-Null

# ── Confirm ────────────────────────────────────────────────────────────────────
$Registered = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Registered) {
    $NextRun = ($Registered | Get-ScheduledTaskInfo).NextRunTime
    Write-Host ""
    Write-Host "  ✓ Task registered successfully!" -ForegroundColor Green
    Write-Host "  Next run     : $NextRun"
    Write-Host "  Task name    : $TaskName"
    Write-Host "  Logs folder  : $ReportingRoot\orchestrator\logs\scheduled\"
    Write-Host ""
    Write-Host "  Useful commands:"
    Write-Host "    # Run immediately (test):"
    Write-Host "    Start-ScheduledTask -TaskName '$TaskName'"
    Write-Host ""
    Write-Host "    # View in Task Scheduler UI:"
    Write-Host "    taskschd.msc"
    Write-Host ""
    Write-Host "    # Remove the task:"
    Write-Host "    Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
} else {
    Write-Error "Task registration appeared to fail — task not found after registration."
    exit 1
}
