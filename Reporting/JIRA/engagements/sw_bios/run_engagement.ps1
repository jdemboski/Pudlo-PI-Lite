param(
    [string]$Mode = "api-pull-ingest",
    [string]$RunType = "incremental",
    [string]$InputFile = ""
)

$root = Split-Path -Parent $PSScriptRoot
$root = Split-Path -Parent $root
$scriptPath = Join-Path $root "scripts\jira_harness.py"
$configPath = Join-Path $root "config\profiles\jira_pipeline_config_sw_bios.json"
$argsList = @("run", "--root", $root, "--config", $configPath, "--mode", $Mode, "--run-type", $RunType)
if ($InputFile -ne "") { $argsList += @("--input", $InputFile) }
python $scriptPath @argsList
