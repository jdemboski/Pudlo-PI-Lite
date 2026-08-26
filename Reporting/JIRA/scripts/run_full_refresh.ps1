param(
    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(Mandatory = $false)]
    [string]$ConfigPath = "",

    [Parameter(Mandatory = $false)]
    [ValidateSet("baseline", "incremental")]
    [string]$RunType = "incremental",

    [Parameter(Mandatory = $false)]
    [string]$Client = "",

    [Parameter(Mandatory = $false)]
    [string]$Account = "",

    [Parameter(Mandatory = $false)]
    [string]$ApiRunLabel = "",

    [Parameter(Mandatory = $false)]
    [ValidateSet("smart", "full")]
    [string]$SelectionMode = "smart",

    [Parameter(Mandatory = $false)]
    [switch]$ForceInsightExport,

    [Parameter(Mandatory = $false)]
    [switch]$ForcePmHandoff
)

function New-StepRecord {
    param([string]$Name, [string]$Status, [double]$DurationSeconds, [string]$Detail = "")
    return [ordered]@{
        step             = $Name
        status           = $Status
        duration_seconds = [math]::Round($DurationSeconds, 2)
        detail           = $Detail
    }
}

$runStartUtc = [DateTime]::UtcNow
$steps = New-Object System.Collections.Generic.List[object]

function Write-FinalSummary {
    param([string]$OverallStatus, [string]$FailureMessage = "")

    $runEndUtc = [DateTime]::UtcNow
    $summary = [ordered]@{
        run_started_utc   = $runStartUtc.ToString("o")
        run_ended_utc     = $runEndUtc.ToString("o")
        root              = $Root
        client            = $script:resolvedClient
        account           = $script:resolvedAccount
        run_type          = $RunType
        status            = $OverallStatus
        failure_message   = $FailureMessage
        ingest_failure_count = $script:ingestFailureCount
        steps             = $steps
    }

    $logsDir = Join-Path $Root "logs"
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
    $stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
    $summaryPath = Join-Path $logsDir "full_refresh_summary_$stamp.json"
    $summary | ConvertTo-Json -Depth 6 | Set-Content -Path $summaryPath -Encoding utf8

    $summaryJson = $summary | ConvertTo-Json -Depth 6
    Write-Output $summaryJson
    Write-Output "Summary written to: $summaryPath"
}

$pipelineScriptPath = Join-Path $Root "scripts\run_jira_pipeline.ps1"
$insightScriptPath = Join-Path $Root "scripts\insight_workbench.py"
$pmHandoffScriptPath = Join-Path $Root "scripts\build_pm_recommendation_handoff.py"
$configPath = if ($ConfigPath -ne "") { $ConfigPath } else { Join-Path $Root "config\jira_pipeline_config.json" }

if (-not (Test-Path -Path $pipelineScriptPath)) {
    throw "Pipeline orchestration script not found at $pipelineScriptPath"
}
if (-not (Test-Path -Path $configPath)) {
    throw "Config file not found at $configPath"
}

$config = Get-Content -Raw -Path $configPath | ConvertFrom-Json
$resolvedClient = if ($Client -ne "") { $Client } elseif ($null -ne $config.client -and "$($config.client)".Trim() -ne "") { [string]$config.client } else { "" }
$resolvedAccount = if ($Account -ne "") { $Account } elseif ($null -ne $config.account -and "$($config.account)".Trim() -ne "") { [string]$config.account } else { "" }
if ($resolvedClient -eq "" -or $resolvedAccount -eq "") {
    throw "Client/account must be provided explicitly or present in the selected config."
}
if ($resolvedClient -eq "default_client" -or $resolvedAccount -eq "default_account") {
    throw "Legacy default_client/default_account values are deprecated. Use an engagement-specific config or pass -Client/-Account explicitly."
}
$script:resolvedClient = $resolvedClient
$script:resolvedAccount = $resolvedAccount
$script:ingestFailureCount = $null

# Step 1: pull + ingest + dashboard rebuild + RAID/Change recommendation workbooks
# (all handled by run_jira_pipeline.ps1 -Mode api-pull-ingest, which now fails hard on any step)
$stepStart = Get-Date
try {
    $pipelineArgs = @{
        Root       = $Root
        ConfigPath = $configPath
        Mode       = "api-pull-ingest"
        RunType    = $RunType
        Client     = $resolvedClient
        Account    = $resolvedAccount
        FailOnError = $true
    }
    if ($ApiRunLabel -ne "") {
        $pipelineArgs["ApiRunLabel"] = $ApiRunLabel
    }
    & $pipelineScriptPath @pipelineArgs
    if (-not $?) {
        throw "run_jira_pipeline.ps1 -Mode api-pull-ingest failed."
    }
    $steps.Add((New-StepRecord -Name "pull_ingest_dashboard_recommendations" -Status "ran" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds))
} catch {
    $steps.Add((New-StepRecord -Name "pull_ingest_dashboard_recommendations" -Status "failed" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds -Detail $_.Exception.Message))
    Write-FinalSummary -OverallStatus "failed" -FailureMessage $_.Exception.Message
    exit 1
}

# Step 2: defense-in-depth cross-check against the latest ingest run summary.
try {
    $logsDir = Join-Path $Root "logs"
    $latestRunSummary = Get-ChildItem -Path $logsDir -Filter "run_summary_*.json" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
    if ($null -ne $latestRunSummary) {
        $runSummaryPayload = Get-Content -Raw -Path $latestRunSummary.FullName | ConvertFrom-Json
        $script:ingestFailureCount = [int]$runSummaryPayload.failure_count
        if ($script:ingestFailureCount -gt 0) {
            Write-Warning ("Latest run summary ({0}) reports failure_count={1} even though the pipeline call exited successfully. Review quarantine before trusting this refresh." -f $latestRunSummary.Name, $script:ingestFailureCount)
        }
    }
} catch {
    Write-Warning ("Could not read latest run summary for cross-check: {0}" -f $_.Exception.Message)
}

# Step 3: Insight export bundle (config-gated; prepares a bundle for manual LLM review, not a fully automated output)
$insightCfg = $config.outputs.insight_workbench
$insightEnabled = $false
if ($null -ne $insightCfg -and $null -ne $insightCfg.enabled) {
    $insightEnabled = [bool]$insightCfg.enabled
}
if ($insightEnabled -or $ForceInsightExport) {
    $stepStart = Get-Date
    try {
        $insightArgs = @(
            $insightScriptPath,
            "--root", $Root,
            "--client", $resolvedClient,
            "--account", $resolvedAccount,
            "--mode", "export",
            "--selection-mode", $SelectionMode
        )
        python @insightArgs
        if (-not $?) {
            throw "insight_workbench.py --mode export failed."
        }
        $steps.Add((New-StepRecord -Name "insight_export" -Status "ran" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds))
    } catch {
        $steps.Add((New-StepRecord -Name "insight_export" -Status "failed" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds -Detail $_.Exception.Message))
        Write-FinalSummary -OverallStatus "failed" -FailureMessage $_.Exception.Message
        exit 1
    }
} else {
    $steps.Add((New-StepRecord -Name "insight_export" -Status "skipped_by_config" -DurationSeconds 0))
}

# Step 4: PM recommendation handoff bundle (config-gated; also ends in a manual LLM-review step)
$pmHandoffCfg = $config.outputs.pm_recommendation_handoff
$pmHandoffEnabled = $false
if ($null -ne $pmHandoffCfg -and $null -ne $pmHandoffCfg.enabled) {
    $pmHandoffEnabled = [bool]$pmHandoffCfg.enabled
}
if ($pmHandoffEnabled -or $ForcePmHandoff) {
    $stepStart = Get-Date
    try {
        $pmHandoffArgs = @(
            $pmHandoffScriptPath,
            "--root", $Root,
            "--client", $resolvedClient,
            "--account", $resolvedAccount
        )
        python @pmHandoffArgs
        if (-not $?) {
            throw "build_pm_recommendation_handoff.py failed."
        }
        $steps.Add((New-StepRecord -Name "pm_recommendation_handoff" -Status "ran" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds))
    } catch {
        $steps.Add((New-StepRecord -Name "pm_recommendation_handoff" -Status "failed" -DurationSeconds ((Get-Date) - $stepStart).TotalSeconds -Detail $_.Exception.Message))
        Write-FinalSummary -OverallStatus "failed" -FailureMessage $_.Exception.Message
        exit 1
    }
} else {
    $steps.Add((New-StepRecord -Name "pm_recommendation_handoff" -Status "skipped_by_config" -DurationSeconds 0))
}

Write-FinalSummary -OverallStatus "success"
exit 0
