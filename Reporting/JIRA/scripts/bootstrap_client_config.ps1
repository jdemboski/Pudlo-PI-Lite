param(
    [Parameter(Mandatory = $true)]
    [string]$Client,

    [Parameter(Mandatory = $true)]
    [string]$Account,

    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA"
)

$templatePath = Join-Path $Root "config\jira_pipeline_config.json"
if (-not (Test-Path -Path $templatePath)) {
    throw "Canonical config not found: $templatePath"
}

$profilesDir = Join-Path $Root "config\profiles"
New-Item -ItemType Directory -Force -Path $profilesDir | Out-Null

$safeClient = ($Client -replace '[^A-Za-z0-9]+', '_').ToLower().Trim('_')
$safeAccount = ($Account -replace '[^A-Za-z0-9]+', '_').ToLower().Trim('_')
$targetPath = Join-Path $profilesDir ("jira_pipeline_config_{0}_{1}.json" -f $safeClient, $safeAccount)

$config = Get-Content -Raw -Path $templatePath | ConvertFrom-Json
$config.client = $Client
$config.account = $Account
$config.jira_api.enabled = $false
$config.jira_api.base_url = "https://your-domain.atlassian.net"
foreach ($report in $config.jira_api.reports) {
    if ($report.name -eq "change_requests_daily") {
        $report.jql_baseline = 'issuetype = "Change Request" AND project = YOUR_PROJECT_KEY'
        $report.jql_incremental = 'issuetype = "Change Request" AND project = YOUR_PROJECT_KEY AND updated >= -2d'
    }
    elseif ($report.name -eq "raid_items_daily") {
        $report.jql_baseline = 'project = YOUR_PROJECT_KEY AND issuetype in ("RAID: Action Item", "RAID: Assumption", "RAID: Decision", "RAID: Issue", "RAID: Risk")'
        $report.jql_incremental = 'project = YOUR_PROJECT_KEY AND issuetype in ("RAID: Action Item", "RAID: Assumption", "RAID: Decision", "RAID: Issue", "RAID: Risk") AND updated >= -2d'
    }
    elseif ($report.name -eq "defects_daily") {
        $report.jql_baseline = 'project = YOUR_PROJECT_KEY AND issuetype = Bug'
        $report.jql_incremental = 'project = YOUR_PROJECT_KEY AND issuetype = Bug AND updated >= -2d'
    }
    elseif ($report.name -eq "features_daily") {
        $report.jql_baseline = 'project = YOUR_PROJECT_KEY AND issuetype = Feature ORDER BY updated ASC'
        $report.jql_incremental = 'project = YOUR_PROJECT_KEY AND issuetype = Feature AND updated >= -2d ORDER BY updated ASC'
    }
}
[System.IO.File]::WriteAllText(
    $targetPath,
    ($config | ConvertTo-Json -Depth 100),
    (New-Object System.Text.UTF8Encoding($false))
)

Write-Output "Created client profile: $targetPath"
