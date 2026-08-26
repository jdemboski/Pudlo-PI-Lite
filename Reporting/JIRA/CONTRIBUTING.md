# Contributing

## Working principles

- preserve current-engagement behavior unless the change explicitly updates the contract
- prefer additive, reversible changes
- keep engagement-specific values in config, not code
- validate before merging

## Setup

From `Reporting\JIRA\`:

```powershell
python -m py_compile scripts\jira_shared.py scripts\jira_pipeline.py scripts\jira_api_extract.py scripts\build_team_dashboard_excel.py scripts\jira_harness.py
python scripts\jira_pipeline.py --root . --config config\jira_pipeline_config.json --mode validate-config
python scripts\run_characterization_checks.py --root .
python scripts\run_qa_persona_checks.py --root . --client default_client --account default_account
```

## Change types

### Config-only changes

- update the relevant preset/template/profile
- run config validation
- if behavior changes, update `docs\agent\04-config-reference.md`

### Pipeline/runtime changes

- add or update characterization coverage where practical
- run compile check + config validation + characterization + persona QA
- preserve artifact names unless intentionally changing the consumer contract

### Output/workbook changes

- verify workbook resolution still succeeds
- prefer artifact manifests over folder scanning

## Review checklist

- no secrets committed
- no new hardcoded client/account/project/workflow assumptions
- config validates cleanly
- current default engagement still passes QA
- docs updated when command surfaces or config fields change

## Versioning and release notes

Use simple semantic versioning for packaged releases:

- MAJOR: public config or output contract break
- MINOR: backward-compatible feature or harness addition
- PATCH: bug fix or documentation-only runtime-safe improvement

Record release notes in `VERSIONING.md` using:

- summary
- changed commands/config sections
- backward-compatibility impact
- verification evidence
