$root = Split-Path -Parent $PSScriptRoot
$root = Split-Path -Parent $root
$scriptPath = Join-Path $root "scripts\jira_harness.py"
$configPath = Join-Path $root "config\profiles\jira_pipeline_config_sw_bios.json"
python $scriptPath validate --root $root --config $configPath --check-connectivity
