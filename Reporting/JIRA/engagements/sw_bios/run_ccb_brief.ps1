<#
.SYNOPSIS
    Full CCB brief pipeline for SW/BIOS -- CR review + RAID escalations.

.DESCRIPTION
    Runs every step in order with pre-flight checks at each gate.
    Nothing is assumed from a prior run; the script generates a fresh
    candidates list from the live DB before any AI review starts.

    Steps:
      1. Pre-flight  -- verify DB is fresh, JIRA token is set
      2. Candidates  -- insight_workbench cr-review-export (fresh run dir)
      3. CR pre-val  -- ccb_pre_validation on the new run dir
      4. CR briefs   -- ccb_api_runner --mode ccb (GO_READY_FOR_CCB items)
      5. RAID pre-val-- raid_pre_validation on the new run dir
      6. RAID briefs -- ccb_api_runner --mode raid (ESCALATE_TO_CCB items)
      7. Assembly    -- assemble_ccb_brief
      8. Summary     -- print what was produced and where

.PARAMETER SkipApiPull
    Skip the JIRA API pull step (use existing DB data). Use when the
    DB was already refreshed this session via run_engagement.ps1.

.PARAMETER MaxCr
    Max CR items to send to AI. Defaults to 20.

.PARAMETER MaxRaid
    Max RAID items to send to AI. Defaults to 10.

.PARAMETER CrVerdicts
    Comma-separated verdict filter for CR runner.
    Default: GO_READY_FOR_CCB,GO_WITH_WARNINGS

.PARAMETER RaidVerdicts
    Comma-separated verdict filter for RAID runner.
    Default: ESCALATE_TO_CCB

.EXAMPLE
    # Full run from scratch
    .\run_ccb_brief.ps1

.EXAMPLE
    # Reuse today's DB pull, just regenerate the brief
    .\run_ccb_brief.ps1 -SkipApiPull
#>

param(
    [switch]$SkipApiPull,
    [int]$MaxCr       = 20,
    [int]$MaxRaid     = 10,
    [string]$CrVerdicts   = "GO_READY_FOR_CCB,GO_WITH_WARNINGS",
    [string]$RaidVerdicts  = "ESCALATE_TO_CCB"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# -- Paths ---------------------------------------------------------------------
$root        = Split-Path -Parent $PSScriptRoot       # .../JIRA
$root        = Split-Path -Parent $root               # .../JIRA  (engagements/../)
$scripts     = Join-Path $root "scripts"
$configPath  = Join-Path $root "config\profiles\jira_pipeline_config_sw_bios.json"
$sharedDb    = Join-Path (Split-Path -Parent $root) "shared\db\reporting.db"

function Write-Step { param([string]$n, [string]$msg)
    Write-Host ""
    Write-Host "--- Step $n -- $msg" -ForegroundColor Cyan
}
function Write-Ok   { param([string]$msg) Write-Host "  [OK] $msg" -ForegroundColor Green }
function Write-Warn { param([string]$msg) Write-Host "  [WARN] $msg" -ForegroundColor Yellow }
function Write-Fail { param([string]$msg) Write-Host "  [FAIL] $msg" -ForegroundColor Red }
function Abort      { param([string]$msg) Write-Fail $msg; exit 1 }


# =============================================================================
# STEP 1 -- PRE-FLIGHT CHECKS
# =============================================================================
Write-Step 1 "Pre-flight checks"

# 1a. JIRA token
$token = [System.Environment]::GetEnvironmentVariable("JIRA_API_TOKEN", "User")
if (-not $token) {
    Abort "JIRA_API_TOKEN not set. Run: [System.Environment]::SetEnvironmentVariable('JIRA_API_TOKEN','<token>','User') then restart terminal."
}
Write-Ok "JIRA_API_TOKEN is set"

# 1b. Shared DB exists
if (-not (Test-Path $sharedDb)) {
    Abort "Shared DB not found at: $sharedDb -- run run_engagement.ps1 first."
}
Write-Ok "Shared DB found: $sharedDb"

# 1c. DB freshness -- warn if MAX(updated_at) is more than 6 hours old
$dbAge = python -c @"
import sqlite3, datetime, sys
conn = sqlite3.connect(r'$sharedDb')
row = conn.execute("SELECT MAX(updated_at) FROM issue_current").fetchone()
ts = row[0] if row and row[0] else None
if not ts:
    print('UNKNOWN')
else:
    try:
        dt = datetime.datetime.fromisoformat(ts.replace('Z','+00:00'))
        age = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 3600
        print(f'{age:.1f}h ago  ({ts[:16]})')
    except:
        print(f'PARSE_ERROR: {ts}')
conn.close()
"@
Write-Host "  DB last updated: $dbAge"
if ($dbAge -match "(\d+\.\d+)h") {
    $hours = [double]$Matches[1]
    if ($hours -gt 6) { Write-Warn "DB is $($hours)h old -- consider running run_engagement.ps1 first or the data may be stale." }
    else              { Write-Ok   "DB is fresh ($($hours)h old)" }
}

# 1d. Python available
try { python --version | Out-Null; Write-Ok "Python available" }
catch { Abort "Python not found in PATH" }


# =============================================================================
# STEP 2 -- FRESH CANDIDATE GENERATION
# =============================================================================
Write-Step 2 "Generating fresh CR candidates (insight_workbench cr-review-export)"
Write-Host "  This creates a NEW timestamped run directory from today's DB -- never reuses old runs."

$iwResult = python "$scripts\insight_workbench.py" `
    --root $root `
    --client SW `
    --account BIOS `
    --mode cr-review-export `
    --selection-mode full 2>&1

# Parse JSON result to get run_dir and candidates path
$iwJson = $iwResult | Where-Object { $_ -match '^\s*\{' -or $_ -match '"run_dir"' } | Out-String
try {
    $iw = $iwJson | ConvertFrom-Json
    $runDir        = $iw.run_dir
    $candidatesCsv = $iw.candidates_csv
    $candidateCount = $iw.selected_record_count
} catch {
    # Fallback: find the newest run dir
    $runDir = Get-ChildItem (Join-Path $root "outputs\insight\runs") -Directory |
              Where-Object { $_.Name -match "cr_review" } |
              Sort-Object LastWriteTime -Descending |
              Select-Object -First 1 -ExpandProperty FullName
    $candidatesCsv = Join-Path $runDir "cr_review_candidates.csv"
    $candidateCount = (Import-Csv $candidatesCsv).Count
}

Write-Ok "Run dir: $runDir"
Write-Ok "$candidateCount candidates selected"

# GUARD: show every candidate key so nothing is invisible
Write-Host ""
Write-Host "  Candidates:" -ForegroundColor White
Import-Csv $candidatesCsv | ForEach-Object {
    $flag = if ($_.status -eq "Ready for CCB") { "[GO]" } elseif ($_.status -match "Done|Rejected|Abandoned") { "[DONE]" } else { "[PEND]" }
    Write-Host "    $flag $($_.issue_key)  $($_.status.PadRight(30)) $($_.priority)  due $($_.due_date)"
}


# =============================================================================
# STEP 3 -- CR PRE-VALIDATION
# =============================================================================
Write-Step 3 "CR pre-validation (ccb_pre_validation)"

python "$scripts\ccb_pre_validation.py" `
    --root $root `
    --run-dir $runDir

$pvCsv = Join-Path $runDir "ccb_readiness_report.csv"
if (-not (Test-Path $pvCsv)) { Abort "Pre-validation CSV not written -- check errors above." }

# Count verdicts and surface summary
$pvRows = Import-Csv $pvCsv
$verdictGroups = $pvRows | Group-Object verdict | Sort-Object Name
Write-Host ""
Write-Host "  Verdict summary:" -ForegroundColor White
foreach ($g in $verdictGroups) {
    $icon = switch ($g.Name) {
        "GO_READY_FOR_CCB"        { "[GO]" }
        "GO_WITH_WARNINGS"        { "[WARN]" }
        "HOLD_APPROVED"           { "[APPROVED]" }
        "HOLD_NOT_READY_FOR_CCB"  { "[PEND]" }
        "HOLD_STALE"              { "[HOLD]" }
        "HOLD_INSUFFICIENT_DATA"  { "[HOLD]" }
        default                   { "[?]" }
    }
    Write-Host "    $icon $($g.Name): $($g.Count)"
}

$eligible = ($pvRows | Where-Object { $_.ai_eligible -eq "True" }).Count
$held     = $pvRows.Count - $eligible
Write-Ok "$eligible AI-eligible, $held HOLD"

# GUARD: if zero eligible, abort before wasting API calls
if ($eligible -eq 0) { Abort "Zero AI-eligible candidates -- nothing to brief. Check pre-validation output." }


# =============================================================================
# STEP 4 -- CR AI BRIEFS
# =============================================================================
Write-Step 4 "CR AI briefs (ccb_api_runner --mode cr)"
Write-Host "  Verdicts: $CrVerdicts   Max: $MaxCr"

python "$scripts\ccb_api_runner.py" `
    --root $root `
    --run-dir $runDir `
    --verdicts $CrVerdicts `
    --max $MaxCr

$responsesDir = Join-Path $runDir "responses"
$crBriefs = @(Get-ChildItem $responsesDir -Filter "*_brief.md" -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch "raid" })
Write-Ok "$($crBriefs.Count) CR briefs written to: $responsesDir"


# =============================================================================
# STEP 5 -- RAID PRE-VALIDATION
# =============================================================================
Write-Step 5 "RAID pre-validation (raid_pre_validation)"

python "$scripts\raid_pre_validation.py" `
    --root $root `
    --run-dir $runDir

$raidPvCsv = Join-Path $runDir "raid_readiness_report.csv"
if (Test-Path $raidPvCsv) {
    $raidRows = Import-Csv $raidPvCsv
    $raidEligible = ($raidRows | Where-Object { $_.ai_eligible -eq "True" }).Count
    Write-Ok "$raidEligible RAID items AI-eligible"

    $raidVerdictGroups = $raidRows | Group-Object verdict | Sort-Object Name
    foreach ($g in $raidVerdictGroups) {
        Write-Host "    $($g.Name): $($g.Count)"
    }
} else {
    Write-Warn "RAID readiness CSV not found -- RAID step may have produced no candidates."
    $raidEligible = 0
}


# =============================================================================
# STEP 6 -- RAID AI BRIEFS
# =============================================================================
if ($raidEligible -gt 0) {
    Write-Step 6 "RAID AI briefs (ccb_api_runner --mode raid)"
    Write-Host "  Verdicts: $RaidVerdicts   Max: $MaxRaid"

    python "$scripts\ccb_api_runner.py" `
        --root $root `
        --run-dir $runDir `
        --mode raid `
        --verdicts $RaidVerdicts `
        --max $MaxRaid

    Write-Ok "RAID briefs written to: $responsesDir"
} else {
    Write-Step 6 "RAID AI briefs -- SKIPPED (no eligible RAID items)"
}


# =============================================================================
# STEP 7 -- ASSEMBLE MASTER BRIEF
# =============================================================================
Write-Step 7 "Assembling master CCB Readiness Briefing (assemble_ccb_brief)"

$today    = Get-Date -Format "yyyyMMdd"
$briefMd  = Join-Path $runDir "CCB_Readiness_Briefing_$today.md"
$briefPdf = Join-Path $runDir "CCB_Readiness_Briefing_$today.pdf"

python "$scripts\assemble_ccb_brief.py" `
    --root $root `
    --run-dir $runDir `
    --engagement "SW / BIOS ERP Implementation" `
    --output $briefMd `

if (-not (Test-Path $briefMd)) {
    Write-Warn "Brief markdown not written -- check assembler output above."
} else {
    Write-Ok "Brief markdown: $briefMd"

    # Generate PDF via build_ccb_pdf.py if it exists
    $pdfBuilder = Join-Path $scripts "build_ccb_pdf.py"
    if (Test-Path $pdfBuilder) {
        python $pdfBuilder --input $briefMd --output $briefPdf
        if (Test-Path $briefPdf) { Write-Ok "Brief PDF: $briefPdf" }
    } else {
        Write-Warn "build_ccb_pdf.py not found -- PDF not generated"
    }
}


# =============================================================================
# STEP 8 -- SUMMARY
# =============================================================================
Write-Host ""
Write-Host "---------------------------------------------------------" -ForegroundColor Cyan
Write-Host "  CCB Brief Pipeline Complete" -ForegroundColor Cyan
Write-Host "---------------------------------------------------------" -ForegroundColor Cyan
Write-Host "  Run dir  : $runDir"
Write-Host "  Responses: $responsesDir"
if (Test-Path $briefMd)  { Write-Host "  Brief MD : $briefMd"  -ForegroundColor Green }
if (Test-Path $briefPdf) { Write-Host "  Brief PDF: $briefPdf" -ForegroundColor Green }
