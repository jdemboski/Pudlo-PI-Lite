# Maintainer Runbook

## Daily/operator checks

1. validate the target config
2. run connectivity probe when API mode is enabled
3. run the intended ingest mode
4. review run summaries and quarantine output
5. confirm consumer outputs / workbook refresh

## Primary commands

Validate:

`python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json`

Connectivity preflight:

`python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --check-connectivity --check-reports`

Daily incremental:

`python scripts\jira_harness.py run --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --mode api-pull-ingest --run-type incremental`

Weekly baseline:

`python scripts\jira_harness.py run --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --mode api-pull-ingest --run-type baseline`

## Key folders

- `logs\`
  - run summaries
- `manifests\`
  - file and artifact manifests
- `quarantine\`
  - rejected files plus error metadata
- `outputs\consumer\`
  - stable downstream CSVs
- `db\jira_reporting.db`
  - canonical history and current-state store

## Failure triage

### Config validation failure

- run `jira_harness.py validate`
- compare the failing profile to:
  - `config\templates\client_template.json`
  - `config\presets\*.json`
  - `docs\agent\04-config-reference.md`

### API auth/connectivity failure

- confirm required env vars are present
- run `validate --check-connectivity`
- verify `jira_api.base_url`
- confirm `jira_api.auth.mode`

### Bad report/JQL failure

- run `validate --check-connectivity --check-reports`
- inspect the reported `resolved_jql`
- adjust only the target report scope, not unrelated pipeline logic

### Workbook mismatch

- confirm latest artifact manifest exists
- verify `outputs\consumer\` contains the named files
- rerun workbook build directly if needed:
  - `python scripts\build_team_dashboard_excel.py --root . --client-label <client> --account-label <account> --client <client> --account <account>`

## Safe change order

1. config/preset/template update
2. validate-config
3. characterization
4. persona QA
5. only then wider rollout

## Next maintainer improvement targets

- stronger fixture-backed contract tests for JIRA extracts
- deeper live-Jira introspection during `init`
- optional scheduler/orchestrator wrapper for unattended enterprise runs
