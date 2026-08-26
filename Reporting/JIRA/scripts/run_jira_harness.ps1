param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("init", "validate", "run")]
    [string]$Command,

    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CommandArgs
)

$scriptPath = Join-Path $Root "scripts\jira_harness.py"
if (-not (Test-Path -Path $scriptPath)) {
    throw "Harness script not found at $scriptPath"
}

$argsList = @($scriptPath, $Command, "--root", $Root)
if ($CommandArgs) {
    $argsList += $CommandArgs
}

python @argsList
if (-not $?) {
    throw "Harness command failed."
}
