# JIRA Reporting Instructions

## Reusable Harness Quick Start

- Initialize a new engagement config and workspace:
  - `python scripts\jira_harness.py init --root .`
- Validate config only:
  - `python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json`
- Validate config plus Jira connectivity:
  - `python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --check-connectivity --check-reports`
- Run the configured pipeline:
  - `python scripts\jira_harness.py run --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --mode api-pull-ingest --run-type incremental`
- Windows wrapper:
  - `powershell .\scripts\run_jira_harness.ps1 init`

The harness writes:

- a validated engagement config under `config\profiles\`
- a workspace scaffold under `engagements\`
- a `.env.example` file showing which credential variables to populate

## Recommended Extract Cadence

- **Monday:** Run a **full baseline** Jira extract.
- **Tuesday-Friday:** Run **incremental extracts** only (changed-focused).
- For incremental queries, use a **2-day overlap** window to avoid missing boundary-time updates.

## Suggested Query Approach

- Incremental pattern: `updated >= -2d`
- Baseline pattern: full reporting scope without tight `updated` filter

## API + Manual Dual-Mode Operating Model

- **Manual/non-API mode remains supported**:
  - Drop one or more CSV files into `Extracts\`
  - Run pipeline in `ingest` (or `dry-run`) mode as before.
- **API mode adds automated pull support**:
  - Configure `jira_api` in `config\jira_pipeline_config.json` (or profile config).
  - Retry controls for transient API/network errors are under `jira_api.request`:
    - `max_attempts`
    - `backoff_seconds`
    - `max_backoff_seconds`
  - Set credentials in environment variables:
    - `JIRA_API_EMAIL`
    - `JIRA_API_TOKEN`
  - Pull only (writes CSV files into `Extracts\`):
    - `.\scripts\run_jira_pipeline.ps1 -Mode api-pull`
  - Pull then ingest (recommended for scheduled daily runs):
    - `.\scripts\run_jira_pipeline.ps1 -Mode api-pull-ingest`

## BIOS Dedicated Engagement Runner

Use the BIOS engagement wrapper so BIOS runs stay isolated from other engagement wrappers/config paths:

- Validate BIOS engagement:
   - `powershell .\engagements\sw_bios\validate_engagement.ps1`
- Run BIOS daily incremental:
   - `powershell .\engagements\sw_bios\run_engagement.ps1 -Mode api-pull-ingest -RunType incremental`

Credential handling for scheduled runs:

- Do not embed secrets in the scheduled task command.
- Set `JIRA_API_EMAIL` and `JIRA_API_TOKEN` as user environment variables for the task account.

## Daily Multi-Report Pull Design

- Define each report in `jira_api.reports` with:
  - `name`
  - `jql`
  - `fields`
- Recommended daily cadence:
  - Morning run: `api-pull-ingest` using incremental JQL (`updated >= -2d`)
  - Weekly baseline run (e.g., Monday): broader/full-scope JQL
- Use one scheduled task for daily incremental pull+ingest; optional second task for weekly baseline.

## Extract Folder Hygiene (Automated)

- `run_jira_pipeline.ps1` now auto-archives old CSVs from `Extracts` before ingest when running with no explicit `-InputFile`.
- Old files are moved to:
  - `Extracts_Archive\YYYY\MM\DD\`
- `Extracts` stays focused on today’s files only.

Optional controls:

- Disable auto-archive for a run:
  - `-ArchivePreviousExtracts:$false`
- Set a custom archive location:
  - `-ExtractArchiveRoot "C:\path\to\archive"`

## Insight Run Operating Model

- Default mode should be **smart selection** so unchanged items are skipped for AI review.
- Use **full selection** only when a complete refresh is required.

## CR Review Agent Package (P1/P2 Near-Term CCB)

Use the CR review export mode when you need the BIOS CCB persona package (summary + executive + PM + technical lenses).

- Targeting logic:
  - Includes only **Change Request** items
  - Includes only priorities **P1 Critical** or **P2 High**
  - Includes only items with a **near-term due date** (default: from 7 days stale through 30 days ahead)
  - `Ready for CCB` is prioritized in queue scoring, but not required
  - Includes linked **Feature/Epic/Story** context in candidate scoring and prompt data (active linked features are prioritized higher)
  - Emits a `feature_impact_severity` label (`low` / `medium` / `high`) in CR review artifacts for fast triage
- Mode options:
  - `api` = generates Claude-first API job manifest
  - `no-api` = generates deterministic analyst brief template files (manual completion path)
  - `both` = produces both artifacts (recommended)
- Prompt suite configuration:
  - Default prompt suite is embedded and can be overridden via `-CrPromptSuiteFile`
  - Prompt version tracking uses `-PromptVersion` and is written to CR review history for learn/tune cycles

Examples:

- Export CR package with both API + no-API artifacts:
  - `.\scripts\run_insight_workbench.ps1 -Mode cr-review-export -Client default_client -Account default_account -SelectionMode smart -CrReviewExecutionMode both`
- Narrow due-date window to next 14 days:
  - `.\scripts\run_insight_workbench.ps1 -Mode cr-review-export -CrNearTermLookaheadDays 14`
- Use a custom prompt suite JSON:
  - `.\scripts\run_insight_workbench.ps1 -Mode cr-review-export -CrPromptSuiteFile ".\config\templates\cr_review_prompt_suite_custom.json"`

## Key Review Bundle for Local LLM GUI (CR + RAID)

Use this when you want a **single bundle** of top active items with:
- top-item filtering (criticality + expected completion + recent updates)
- key review fields in CSV/XLSX
- one per-item prompt bundle file ready for local GUI runs (reduced artifact count)
- hard context quality gate: only issues with required LLM context are included
  - required: summary, description, comments, team metadata, product metadata
  - exception: P1 Critical items in `Ready for CCB` are included even when team/product metadata is missing

Recommended command:

- `.\scripts\run_insight_workbench.ps1 -Mode key-review-export -SelectionMode smart -TopCount 40 -MaxDaysSinceUpdate 21 -IncludeRaid true -CrNearTermLookaheadDays 30 -CrStalePastDays 7`
- Most efficient single-file upload mode (recommended):
  - `.\scripts\run_insight_workbench.ps1 -Mode key-review-export -SelectionMode smart -TopCount 40 -MaxDaysSinceUpdate 21 -IncludeRaid true -WritePerIssueFolders false`

Outputs in the run folder include:
- `key_review_handoff.csv`
- `key_review_handoff.xlsx`
- `key_review_bundle_manifest.json`
- `llm_review_bundle_all_issues.txt` (single upload file for local LLM)
- Optional when `-WritePerIssueFolders true`:
  - `prompts\<ISSUE_KEY>\review_input_data.txt`
  - `prompts\<ISSUE_KEY>\llm_review_bundle.txt`

This mode uses local database data only. It does not require Jira API calls.

## Jira API Pull Field Coverage (CR + RAID + Defects + Features)

`jira_pipeline_config.json` now configures these API reports:
- `change_requests_daily`
- `raid_items_daily`
- `defects_daily`
- `features_daily`

These reports are configured with:
- baseline mode: `include_all_fields_baseline: true`
- incremental mode: `include_all_fields_incremental: false` (core field set only)
- `expand: ["names"]`
- explicit baseline fields including `summary`, `description`, and `comment`

This keeps baseline pulls rich for discovery/reconciliation while keeping daily incremental pulls smaller and faster.

For relationship-aware reporting, the API extract also preserves:
- `Parent id`
- `Parent key`
- `Linked issues`
- `Issue links detail` (JSON payload with direction + link type + target issue key/id)

## Insight Artifacts (Consolidated Form)

Each export now writes into a single run folder and packaged zip:

- Run folder: `outputs\insight\runs\<client>_<account>_<timestamp>\`
- Run bundle zip: `outputs\insight\packages\insight_run_<client>_<account>_<timestamp>.zip`
- Latest run pointer: `outputs\insight\latest_run.json`

Key operational queue files remain stable in consumer outputs:

- `outputs\consumer\smart_review_queue_<client>_<account>.csv`
- `outputs\consumer\smart_review_queue_active_only_<client>_<account>.csv`

Use the **active-only** queue for daily token-efficient review.

Additional relationship and defect-aware consumer outputs now include:

- `outputs\consumer\issue_relationship_bridge_<client>_<account>.csv`
- `outputs\consumer\relationship_summary_by_type_<client>_<account>.csv`
- `outputs\consumer\change_request_dependency_rollup_<client>_<account>.csv`
- `outputs\consumer\raid_dependency_rollup_<client>_<account>.csv`
- `outputs\consumer\orphan_critical_defects_<client>_<account>.csv`

## Consumer Output Folder

All CSV consumer outputs are in `outputs\consumer\`. The Excel dashboard consolidates them into a single workbook.

### RAID Action Recommendations Workbook (New Independent Output)

To generate PM-facing RAID next-action recommendations from the existing RAID extract output (without rerunning or mutating refresh artifacts):

```
python scripts\build_raid_action_recommendations.py --root . --client default_client --account default_account --route raid
```

CR route:

```
python scripts\build_raid_action_recommendations.py --root . --client default_client --account default_account --route change
```

Output workbook:

- `outputs\consumer\RAID_Action_Recommendations_<client>_<account>.xlsx`
- `outputs\consumer\CR_Action_Recommendations_<client>_<account>.xlsx`

Key behavior:

- reads `source_file` from `outputs\consumer\latest_artifacts_<client>_<account>.json` (or `--input` override)
- uses existing config schema/vocabulary from `config\jira_pipeline_config.json`
- performs deterministic one-degree related-item traversal and enriches related status/summary from existing artifacts
- lowers confidence and routes to manual review when one-degree related context cannot be resolved
- de-weights dwell-driven recommendations when status dwell must use `updated_at` fallback
- writes only a new workbook output (never mutates source CSV)

Operational notes:

- Auto-run after ingest/reprocess can be enabled via:
  - `outputs.recommendation_workbooks.enabled`
  - `outputs.recommendation_workbooks.routes` (e.g., `["raid", "change"]`)
- To improve status-dwell reliability for incremental extracts, map Jira fields by display name in config:
  - `jira_api.additional_field_display_names: ["Custom field (Status Change History)"]`
  - The extractor resolves display names to field IDs and emits both raw ID and friendly column names when available.

### Excel Dashboard (Auto-Rebuilt on Every Ingest)

`JIRA_Team_Dashboard_SW_BIOS.xlsx` is automatically rebuilt after every `ingest` or `reprocess` run via `run_jira_pipeline.ps1`. Sheets included:

| Sheet | Source |
|---|---|
| Overview | Auto-generated TOC with hyperlinks |
| Executive Focus (Top) | DB: issue_current + issue_sla_snapshot (multi-signal flags) |
| Master RAID | DB: all RAID issues, key + contextual fields |
| Master Change Requests | DB: all Change Requests, key + contextual fields |
| Master Defects | DB: all Defects/Bugs, key + contextual fields |
| Master Agile (Feature/Epic) | DB: all Agile-route issues (Feature/Epic/Story/Task), key + contextual fields |
| Executive Dashboard | executive_hygiene_dashboard CSV |
| Control Tower Queue | control_tower_priority_queue CSV (single cross-issue action queue) |
| Relationship Integrity Actions | Derived from Control Tower Queue (active delivery statuses with relationship exceptions only) |
| Active AI Queue | smart_review_queue_active_only CSV |
| Full AI Queue | smart_review_queue CSV |
| Active Worklist | active_worklist CSV |
| SLA Breaches | status_sla_breaches CSV |
| SLA Summary | status_sla_summary CSV |
| Status Dwell Watchlist | status_dwell_watchlist CSV (current-status dwell time vs route/type SLA thresholds) |
| Volatility & Reopen Watchlist | volatility_and_reopen_watchlist CSV (churn and reopen signals for stability assessment) |
| Hygiene by Team | hygiene_findings_by_team CSV |
| Decision Register | decision_register CSV |
| Insight Register | insight_register CSV |
| Workflow Summary | status_workflow_summary CSV |
| Daily Change Trend | daily_change_trend CSV |
| Route Snapshot | route_snapshot CSV |
| Issue Relationship Bridge | issue_relationship_bridge CSV |
| Relationship Summary | relationship_summary_by_type CSV |
| Critical Path Chains | critical_path_chain_rollup CSV (cross-issue dependency chain rollup) |
| CR Dependency Rollup | change_request_dependency_rollup CSV |
| RAID Dependency Rollup | raid_dependency_rollup CSV |
| Orphan Critical Defects | orphan_critical_defects CSV |
| Role Cheat Sheet | file_opening_cheat_sheet_by_role_SW_BIOS CSV |

To rebuild the dashboard manually (e.g., after `insight_workbench` adds new queue data):
```
python scripts\build_team_dashboard_excel.py --root . --client-label SW --account-label BIOS --client SW --account BIOS
```

### Feature Data Feed (Enabled)

`features_daily` is enabled in `jira_pipeline_config.json` with:

- baseline JQL: `project = BDEV and issuetype = feature and createdDate >= startOfYear() ORDER BY updated ASC`
- incremental JQL: `project = BDEV and issuetype = feature and updated >= -2d ORDER BY updated ASC`

Status workflow and relationship context are pre-configured through the `agile` route plus issue-type-specific workflow rules.

### Detailed Design / QA Reference

For full architecture, calculations, scoring logic, and QA/refinement process:

- `JIRA_SOLUTION_DESIGN_QA.md`

Run QA persona checks:

```powershell
python scripts\run_qa_persona_checks.py --root . --client default_client --account default_account
```



Use the watcher script to auto-rename dropped LLM output files in run folders.

- Script: `scripts\watch_insight_outputs.ps1`
- Default naming context: `Client=SW`, `Account=BIOS`
- Naming pattern: `llm_output_<client>_<account>_<runstamp>.csv` (or `.jsonl`)

Examples:

- One-time rename scan:
  - `.\scripts\watch_insight_outputs.ps1 -Mode once`
- Continuous watch mode:
  - `.\scripts\watch_insight_outputs.ps1 -Mode watch -IntervalSeconds 15`
