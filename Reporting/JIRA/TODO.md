# JIRA Pipeline TODO

- [x] Step 2: Add JIRA API extraction capability with manual CSV fallback
  - Added `scripts\jira_api_extract.py` and `run_jira_pipeline.ps1` modes:
    - `api-pull`
    - `api-pull-ingest`
  - Added config scaffolding under `jira_api` for multiple daily report pulls

- [ ] Step 3 (Later): Add daily scheduling with Windows Task Scheduler
  - Suggested sequence: dry-run first, then ingest after quality checks pass
  - Include alert/review workflow for quarantined files before next scheduled ingest
