param(
    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(Mandatory = $false)]
    [string]$BindAddress = "127.0.0.1",

    [Parameter(Mandatory = $false)]
    [int]$Port = 8765
)

$scriptPath = Join-Path $Root "scripts\jira_setup_gui.py"
if (-not (Test-Path -Path $scriptPath)) {
    throw "GUI script not found at $scriptPath"
}

python $scriptPath --root $Root --host $BindAddress --port $Port
