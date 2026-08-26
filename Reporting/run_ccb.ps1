<#
.SYNOPSIS
    PI Enablement Lite — CCB Brief Pipeline Launcher

.DESCRIPTION
    Runs the full 4-step CCB briefing workflow:
      0. Candidate export   (insight_workbench.py — fresh cr_review_candidates.csv)
      1. Pre-validation     (ccb_pre_validation.py — status gate; writes ccb_readiness_report.csv)
      2. Brief generation   (ccb_api_runner.py — only GO_* items receive AI briefs)
      3. Brief assembly     (assemble_ccb_brief.py — composes final .md)
      4. HTML conversion    (build_ccb_pdf.py --html-only — produces final .html)

    Step 1 is the critical filter: items with status Approved, Abandoned, Workstream Review,
    Endorser Review, or New are held (HOLD_*) and never reach the AI step.

    By default targets the most-recent cr_review run folder automatically.
    Pass -RunDir to target a specific run.

.PARAMETER Mode
    cr    — Change Request briefs from ccb_readiness_report.csv  (default)
    raid  — RAID item briefs from raid_readiness_report.csv

.PARAMETER Max
    Maximum issues to process in this run (cost guard). Default: 5.

.PARAMETER RunDir
    Path to a specific run folder. Default: auto-detect latest cr_review folder.

.PARAMETER DryRun
    Print prompts and plan without calling the API.

.PARAMETER SkipAssembly
    Stop after brief generation; do not run assemble_ccb_brief.py.

.PARAMETER Open
    Open the assembled CCB Briefing HTML in the default browser when done.

.PARAMETER Issues
    Comma-separated list of issue keys to process (e.g. BDEV-12345,BDEV-67890).
    Bypasses the readiness CSV filter.

.EXAMPLE
    # Standard CR brief run (latest folder, up to 5 issues)
    .\run_ccb.ps1

.EXAMPLE
    # RAID briefs, up to 10 items
    .\run_ccb.ps1 -Mode raid -Max 10

.EXAMPLE
    # Dry-run to preview prompts
    .\run_ccb.ps1 -DryRun

.EXAMPLE
    # Process specific CRs
    .\run_ccb.ps1 -Issues BDEV-63290,BDEV-63230

.EXAMPLE
    # Open result in browser when done
    .\run_ccb.ps1 -Open
#>

[CmdletBinding()]
param (
    [ValidateSet("cr","raid")]
    [string] $Mode         = "cr",
    [int]    $Max          = 5,
    [string] $RunDir       = "",
    [switch] $DryRun,
    [switch] $SkipAssembly,
    [switch] $SkipCandidateExport,
    [switch] $Open,
    [string] $Issues       = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ── Resolve paths ────────────────────────────────────────────────────────────

$ReportingRoot      = $PSScriptRoot
$JiraRoot           = Join-Path $ReportingRoot "JIRA"
$RunnerScript       = Join-Path $JiraRoot "scripts\ccb_api_runner.py"
$PreValidationScript= Join-Path $JiraRoot "scripts\ccb_pre_validation.py"
$AssemblerScript    = Join-Path $JiraRoot "scripts\assemble_ccb_brief.py"
$PdfBuilderScript   = Join-Path $JiraRoot "scripts\build_ccb_pdf.py"
$WorkbenchScript    = Join-Path $JiraRoot "scripts\insight_workbench.py"
$RunsRoot           = Join-Path $JiraRoot "outputs\insight\runs"

# ── Banner ───────────────────────────────────────────────────────────────────

Write-Host ""
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host "  PI Enablement Lite  --  CCB Brief Pipeline" -ForegroundColor Cyan
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host "  Mode       : $Mode" -ForegroundColor White
Write-Host "  Max issues : $Max" -ForegroundColor White
if ($DryRun)       { Write-Host "  Dry-run    : YES" -ForegroundColor Yellow }
if ($Issues)       { Write-Host "  Issues     : $Issues" -ForegroundColor White }
Write-Host ""

# ── Validate scripts ─────────────────────────────────────────────────────────

if (-not (Test-Path $RunnerScript)) {
    Write-Error "ccb_api_runner.py not found: $RunnerScript"
    exit 1
}
if (-not (Test-Path $AssemblerScript) -and -not $SkipAssembly) {
    Write-Error "assemble_ccb_brief.py not found: $AssemblerScript"
    exit 1
}

# ── Find or create run folder ─────────────────────────────────────────────────

if ($RunDir) {
    $TargetRunDir = $RunDir
    if (-not (Test-Path $TargetRunDir)) {
        Write-Error "Run folder not found: $TargetRunDir"
        exit 1
    }
    Write-Host "[0/3] Skipping candidate export -- using specified run folder:" -ForegroundColor DarkGray
    Write-Host "      $TargetRunDir" -ForegroundColor Gray
    Write-Host ""
} elseif ($SkipCandidateExport) {
    # Reuse the most-recent existing folder without refreshing candidates.
    # Sort by the embedded timestamp in the folder name, NOT LastWriteTime —
    # writing responses into an old folder updates its mtime and would make it
    # appear newer than a freshly-created empty folder.
    $AllRuns = Get-ChildItem -Path $RunsRoot -Directory |
               Where-Object { $_.Name -match "\d{8}T\d{6}Z" -and $_.Name -like "*_cr_review" } |
               Sort-Object { [regex]::Match($_.Name, '\d{8}T\d{6}Z').Value } -Descending
    if ($AllRuns.Count -eq 0) {
        Write-Error "No *_cr_review run folders found in: $RunsRoot"
        exit 1
    }
    $TargetRunDir = $AllRuns[0].FullName
    Write-Host "[0/3] -SkipCandidateExport: reusing $($AllRuns[0].Name)" -ForegroundColor Yellow
    Write-Host ""
} else {
    # Always generate a fresh candidate export so the readiness report
    # reflects current JIRA status (avoids briefs for already-Approved items
    # and ensures new Ready-for-CCB items are captured).
    Write-Host "[0/3] Generating fresh candidate export from live JIRA data..." -ForegroundColor Cyan
    $WorkbenchArgs = @(
        $WorkbenchScript,
        "--root",    $JiraRoot,
        "--client",  "SW",
        "--account", "BIOS",
        "--mode",    "cr-review-export",
        "--selection-mode", "smart",
        "--include-raid", "true"
    )
    python @WorkbenchArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  Candidate export failed (exit $LASTEXITCODE) -- falling back to latest existing folder." -ForegroundColor Yellow
    }
    $AllRuns = Get-ChildItem -Path $RunsRoot -Directory |
               Where-Object { $_.Name -like "*_cr_review" } |
               Sort-Object -Property LastWriteTime -Descending
    if ($AllRuns.Count -eq 0) {
        Write-Error "No *_cr_review run folders found in: $RunsRoot"
        exit 1
    }
    $TargetRunDir  = $AllRuns[0].FullName
    $RunFolderName = $AllRuns[0].Name
    Write-Host "  Fresh run folder: $RunFolderName" -ForegroundColor Green
    Write-Host ""
}

# ── Show pre-validation summary if CSV exists ─────────────────────────────────

$ReadinessCSV = if ($Mode -eq "raid") {
    Join-Path $TargetRunDir "raid_readiness_report.csv"
} else {
    Join-Path $TargetRunDir "ccb_readiness_report.csv"
}

if (Test-Path $ReadinessCSV) {
    Write-Host "[Pre-validation] Readiness CSV found: $(Split-Path $ReadinessCSV -Leaf)" -ForegroundColor White
    # Count eligible items (simple CSV parse via PowerShell)
    try {
        $Rows = Import-Csv $ReadinessCSV
        $Total    = ($Rows | Measure-Object).Count
        $Eligible = ($Rows | Where-Object { $_.ai_eligible -eq "true" -or $_.ai_eligible -eq "True" } | Measure-Object).Count
        $Hold     = ($Rows | Where-Object { $_.verdict -eq "HOLD" } | Measure-Object).Count
        $Escalate = ($Rows | Where-Object { $_.verdict -eq "ESCALATE_TO_CCB" } | Measure-Object).Count
        Write-Host "      Total items   : $Total" -ForegroundColor Gray
        Write-Host "      AI-eligible   : $Eligible  (max this run: $Max)" -ForegroundColor Gray
        if ($Escalate -gt 0) {
            Write-Host "      ESCALATE_TO_CCB: $Escalate" -ForegroundColor Yellow
        }
        if ($Hold -gt 0) {
            Write-Host "      HOLD (skipped) : $Hold" -ForegroundColor DarkGray
        }
    } catch {
        Write-Host "      (Could not parse readiness CSV)" -ForegroundColor DarkGray
    }
    Write-Host ""
} else {
    Write-Host "[Pre-validation] No readiness CSV found yet -- Step 1 will generate it." -ForegroundColor DarkGray
    Write-Host ""
}

# ── Step 1: Run ccb_pre_validation.py (STATUS GATE) ──────────────────────────
# CRITICAL: this filters the candidates by JIRA status before any AI call.
# Without it, Approved / Abandoned / Workstream / Endorser / New items all get
# AI briefs — which is wrong.  Only "Ready for CCB" items are eligible.

Write-Host "[1/4] Running pre-validation scorecard (ccb_pre_validation.py)..." -ForegroundColor Cyan

$PreValArgs = @(
    $PreValidationScript,
    "--root",    $JiraRoot,
    "--run-dir", $TargetRunDir
)
if ($Mode -ne "raid") {
    python @PreValArgs
    $ExitCode = $LASTEXITCODE
    if ($ExitCode -ne 0) {
        Write-Host ""
        Write-Host "Pre-validation failed (exit $ExitCode)." -ForegroundColor Red
        exit $ExitCode
    }
    Write-Host ""
    Write-Host "  Pre-validation complete -- ccb_readiness_report.csv written." -ForegroundColor Green
    Write-Host ""

    # Refresh the display now that the report exists
    $ReadinessCSV = Join-Path $TargetRunDir "ccb_readiness_report.csv"
    if (Test-Path $ReadinessCSV) {
        try {
            $Rows     = Import-Csv $ReadinessCSV
            $Total    = ($Rows | Measure-Object).Count
            $Eligible = ($Rows | Where-Object { $_.ai_eligible -eq "true" -or $_.ai_eligible -eq "True" } | Measure-Object).Count
            $HoldCnt  = $Total - $Eligible
            Write-Host "  Scorecard: $Total candidates -> $Eligible AI-eligible, $HoldCnt HOLD" -ForegroundColor White
            Write-Host ""
        } catch {}
    }
} else {
    Write-Host "  (RAID mode -- pre-validation handled by raid_pre_validation.py; run separately if needed)" -ForegroundColor DarkGray
    Write-Host ""
}

# ── Step 2: Run ccb_api_runner.py ─────────────────────────────────────────────

Write-Host "[2/4] Running brief generator (ccb_api_runner.py)..." -ForegroundColor Cyan

$RunnerArgs = @(
    $RunnerScript,
    "--root",    $JiraRoot,
    "--run-dir", $TargetRunDir,
    "--mode",    $Mode,
    "--max",     $Max
)
if ($DryRun)  { $RunnerArgs += "--dry-run" }
if ($Issues)  { $RunnerArgs += "--issues", $Issues }

python @RunnerArgs
$ExitCode = $LASTEXITCODE
if ($ExitCode -ne 0) {
    Write-Host ""
    Write-Host "Brief generator failed (exit $ExitCode)." -ForegroundColor Red
    exit $ExitCode
}
Write-Host ""
Write-Host "  Brief generation complete." -ForegroundColor Green
Write-Host ""

# Count briefs actually written so assembly can be skipped cleanly when queue is empty
$BriefCount = 0
$ResponsesDir = Join-Path $TargetRunDir "responses"
if (Test-Path $ResponsesDir) {
    $BriefCount = (Get-ChildItem $ResponsesDir -Filter "*_brief.md" -ErrorAction SilentlyContinue | Measure-Object).Count
}

if ($BriefCount -eq 0 -and -not $DryRun) {
    Write-Host "  CCB queue is empty -- no AI-eligible items after pre-validation." -ForegroundColor Yellow
    Write-Host "  Skipping assembly and HTML conversion." -ForegroundColor DarkGray
    Write-Host ""
}

# ── Step 3: Run assemble_ccb_brief.py ────────────────────────────────────────

if ($SkipAssembly) {
    Write-Host "[3/4] Assembly skipped (-SkipAssembly)." -ForegroundColor Yellow
} elseif ($DryRun) {
    Write-Host "[3/4] Assembly skipped (dry-run mode)." -ForegroundColor Yellow
} elseif ($BriefCount -eq 0) {
    Write-Host "[3/4] Assembly skipped -- no briefs to assemble." -ForegroundColor DarkGray
} else {
    Write-Host "[3/4] Assembling final briefing document (assemble_ccb_brief.py)..." -ForegroundColor Cyan

    $AssemblerArgs = @(
        $AssemblerScript,
        "--root",          $JiraRoot,
        "--run-dir",       $TargetRunDir,
        "--use-claude-cli"   # avoids SDK round-trip attempt; no API key in this env
    )

    python @AssemblerArgs
    $ExitCode = $LASTEXITCODE
    if ($ExitCode -ne 0) {
        Write-Host ""
        Write-Host "Assembler failed (exit $ExitCode)." -ForegroundColor Red
        exit $ExitCode
    }
    Write-Host ""
    Write-Host "  Briefing document assembled." -ForegroundColor Green
}

# ── Step 4: Convert assembled .md to .html ────────────────────────────────────

if (-not $SkipAssembly -and -not $DryRun -and $BriefCount -gt 0) {
    $AssembledMd = Get-ChildItem -Path $TargetRunDir -Filter "CCB_Readiness_Briefing_*.md" |
                   Sort-Object LastWriteTime -Descending |
                   Select-Object -First 1

    if ($AssembledMd -and (Test-Path $PdfBuilderScript)) {
        Write-Host "[4/4] Converting brief .md to .html (build_ccb_pdf.py)..." -ForegroundColor Cyan

        $HtmlArgs = @(
            $PdfBuilderScript,
            "--input",     $AssembledMd.FullName,
            "--html-only"
        )
        python @HtmlArgs
        $ExitCode = $LASTEXITCODE
        if ($ExitCode -ne 0) {
            Write-Host ""
            Write-Host "  HTML conversion failed (exit $ExitCode) -- brief .md is still usable." -ForegroundColor Yellow
        } else {
            Write-Host ""
            Write-Host "  HTML brief ready." -ForegroundColor Green
        }
    } else {
        Write-Host "[4/4] Skipped HTML conversion (no assembled .md found or script missing)." -ForegroundColor DarkGray
    }
}

# ── Find and report output ────────────────────────────────────────────────────

Write-Host ""
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Green
Write-Host "  CCB Pipeline Complete" -ForegroundColor Green
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Green

$OutputHtml = Get-ChildItem -Path $TargetRunDir -Filter "CCB_Readiness_Briefing_*.html" |
              Sort-Object LastWriteTime -Descending |
              Select-Object -First 1

if ($OutputHtml) {
    Write-Host "  Output : $($OutputHtml.FullName)" -ForegroundColor White
    if ($Open) {
        Write-Host "  Opening in browser..." -ForegroundColor White
        Start-Process $OutputHtml.FullName
    } else {
        Write-Host "  Tip    : run with -Open to open in browser" -ForegroundColor DarkGray
    }
} else {
    Write-Host "  Note: No assembled HTML found in run folder." -ForegroundColor Yellow
    $briefsDir = Join-Path $TargetRunDir "responses"
    Write-Host "  Individual briefs are in: $briefsDir" -ForegroundColor Gray
}

# Offer to regenerate the platform hub
Write-Host ""
Write-Host "  To refresh the platform hub with latest CCB links:" -ForegroundColor DarkGray
Write-Host "    python platform_hub\scripts\platform_hub.py --root $ReportingRoot" -ForegroundColor DarkGray
Write-Host ""

exit 0
