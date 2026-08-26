# Versioning and Release Notes

## Versioning policy

- `MAJOR`
  - breaking config schema change
  - breaking output naming/shape change
  - incompatible deployment/runtime expectation change
- `MINOR`
  - new preset, command, output, or reusable extension point
  - backward-compatible config additions
- `PATCH`
  - bug fix
  - validation improvement
  - documentation or operability improvement

## Release note template

For each release capture:

1. Version
2. Date
3. Summary
4. Config impact
5. Output impact
6. Deployment impact
7. Verification run

## Current implementation milestone

### 0.4.0 - Reusable harness baseline

Summary:

- added reusable init / validate / run harness
- added presets, schema artifacts, and commented example config
- added deployment assets
- added package-level extension and handover docs

Config impact:

- new optional top-level sections:
  - `artifacts`
  - `outputs`
  - `workspace`
  - `deployment`

Output impact:

- workbook artifact discovery now prefers artifact manifests

Verification:

- `python scripts\jira_pipeline.py --root . --config config\jira_pipeline_config.json --mode validate-config`
- `python scripts\jira_harness.py validate --root . --config config\jira_pipeline_config.json`
- `python scripts\run_characterization_checks.py --root .`
- `python scripts\run_qa_persona_checks.py --root . --client default_client --account default_account`
