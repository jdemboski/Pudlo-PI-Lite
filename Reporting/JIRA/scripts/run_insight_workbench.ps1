param(
    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(Mandatory = $true)]
    [ValidateSet("export", "import", "cr-review-export", "key-review-export")]
    [string]$Mode,

    [Parameter(Mandatory = $false)]
    [string]$Client = "default_client",

    [Parameter(Mandatory = $false)]
    [string]$Account = "default_account",

    [Parameter(Mandatory = $false)]
    [int]$Limit = 0,

    [Parameter(Mandatory = $false)]
    [int]$BatchSize = 150,

    [Parameter(Mandatory = $false)]
    [ValidateSet("smart", "full")]
    [string]$SelectionMode = "smart",

    [Parameter(Mandatory = $false)]
    [string]$InputFile = "",

    [Parameter(Mandatory = $false)]
    [string]$AnalystName = "analyst",

    [Parameter(Mandatory = $false)]
    [string]$ModelLabel = "enterprise_gui_llm",

    [Parameter(Mandatory = $false)]
    [string]$PromptVersion = "v1",

    [Parameter(Mandatory = $false)]
    [ValidateSet("api", "no-api", "both")]
    [string]$CrReviewExecutionMode = "both",

    [Parameter(Mandatory = $false)]
    [string]$CrPromptSuiteFile = "",

    [Parameter(Mandatory = $false)]
    [int]$CrNearTermLookaheadDays = 30,

    [Parameter(Mandatory = $false)]
    [int]$CrStalePastDays = 7,
    [Parameter(Mandatory = $false)]
    [int]$TopCount = 40,

    [Parameter(Mandatory = $false)]
    [int]$MaxDaysSinceUpdate = 21,

    [Parameter(Mandatory = $false)]
    [ValidateSet("true", "false")]
    [string]$IncludeRaid = "true",

    [Parameter(Mandatory = $false)]
    [ValidateSet("true", "false")]
    [string]$WritePerIssueFolders = "false"
)

$scriptPath = Join-Path $Root "scripts\insight_workbench.py"
if (-not (Test-Path -Path $scriptPath)) {
    throw "Insight workbench script not found at $scriptPath"
}

$argsList = @(
    $scriptPath,
    "--root", $Root,
    "--mode", $Mode,
    "--client", $Client,
    "--account", $Account,
    "--limit", $Limit,
    "--batch-size", $BatchSize,
    "--selection-mode", $SelectionMode,
    "--analyst-name", $AnalystName,
    "--model-label", $ModelLabel,
    "--prompt-version", $PromptVersion,
    "--cr-review-execution-mode", $CrReviewExecutionMode,
    "--cr-near-term-lookahead-days", $CrNearTermLookaheadDays,
    "--cr-stale-past-days", $CrStalePastDays,
    "--top-count", $TopCount,
    "--max-days-since-update", $MaxDaysSinceUpdate,
    "--include-raid", $IncludeRaid,
    "--write-per-issue-folders", $WritePerIssueFolders
)

if ($CrPromptSuiteFile -ne "") {
    $argsList += @("--cr-prompt-suite-file", $CrPromptSuiteFile)
}

if ($Mode -eq "import") {
    if ($InputFile -eq "") {
        throw "Import mode requires -InputFile"
    }
    $argsList += @("--input-file", $InputFile)
}

python @argsList
