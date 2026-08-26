# Full Refresh Automation Draft (JIRA Pipeline)

> Status: Implemented — see `scripts/run_full_refresh.ps1`. `run_jira_pipeline.ps1` was also fixed to fail hard (non-zero exit) instead of swallowing ingest/dashboard/recommendation-workbook failures as warnings. This document is kept as the original design record.

## Goal

Run the full reporting refresh automatically after new JIRA report extracts are stored, with clear fallbacks when no service account is available.

## Current State (Already Implemented)

- API pull + ingest is available:
  - `.\scripts\run_jira_pipeline.ps1 -Mode api-pull-ingest`
- Extract archive hygiene is built in (`Extracts_Archive\YYYY\MM\DD`).
- Duplicate hash skipping is built in for ingest.
- Pipeline writes run summaries and quarantine metadata:
  - `logs\run_summary_*.json`
  - `quarantine\...\*_error.json`
- Insight and dashboard scripts already exist:
  - `.\scripts\run_insight_workbench.ps1`
  - `python .\scripts\build_team_dashboard_excel.py --root . --client-label SW --account-label BIOS --client SW --account BIOS`

## What Is Needed to Complete End-to-End Automation

1. A single orchestrator script that runs all refresh steps in order.
2. A trigger mechanism (scheduler or manual fallback).
3. Runtime credentials available at execution time (`JIRA_API_EMAIL`, `JIRA_API_TOKEN`).
4. Failure gating (stop on pull/ingest failure or quarantine conditions).
5. Optional notification path (email/Teams/log review process).

## Constraint: No Service Account Available

You can still automate with your local machine, but with tradeoffs.

### Option A: Local Windows Task Scheduler (No Service Account)

Use your own user context:

- **Run only when user is logged on** (recommended first pass).
- Keep task non-interactive and call one wrapper script.
- Store API credentials as **user environment variables** for your account.
- Task runs only while your machine is on and your profile is usable.

Good for pilot/short term. Not ideal for durable production.

### Option B: Manual/One-Click Refresh (No Scheduler)

Create one wrapper script and run it manually each morning (or as needed).  
This is the lowest-risk option if scheduler availability is uncertain.

### Option C: Centralized Runner Later (Preferred Long Term)

When available, move to a managed runner/service account (server, automation agent, or enterprise scheduler) for reliability and auditability.

## Proposed Sequence for the Full Refresh Wrapper

1. Run API pull + ingest:
   - `.\scripts\run_jira_pipeline.ps1 -Mode api-pull-ingest -FailOnError`
2. Check latest run summary:
   - Ensure `failure_count = 0`
   - Optional: fail if any new quarantined files created
3. Run insight export:
   - `.\scripts\run_insight_workbench.ps1 -Mode export -SelectionMode smart`
   - Use `-SelectionMode full` for weekly full refresh
4. Build Excel dashboard workbook:
   - `python .\scripts\build_team_dashboard_excel.py --root "<JIRA_ROOT>" --client-label "<CLIENT>" --account-label "<ACCOUNT>"`
5. Write final success/failure log entry.

## Recommended Cadence

- **Daily**: incremental pull+ingest + smart insight export + dashboard build
- **Weekly (e.g., Monday)**: full-baseline JQL run + full insight selection refresh

## Draft Task Scheduler Setup (If You Use Local Scheduler)

- Program/script:
  - `powershell.exe`
- Arguments:
  - `-NoProfile -ExecutionPolicy Bypass -File "C:\...\run_full_refresh.ps1"`
- Start in:
  - `C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA`
- Account:
  - Your user account
- Trigger:
  - Daily at target time (plus optional weekly baseline task)

## Pre-Flight Checklist

- [ ] `python` resolves in your execution context.
- [ ] Required Python packages installed: `pip install -r requirements.txt`.
- [ ] `JIRA_API_EMAIL` and `JIRA_API_TOKEN` are set for the execution account.
- [ ] `.\scripts\run_jira_pipeline.ps1 -Mode api-pull-ingest` succeeds manually.
- [ ] `.\scripts\run_insight_workbench.ps1 -Mode export` succeeds manually.
- [ ] Dashboard script generates expected `.xlsx` output.

## Known Limitations Without Service Account

- Missed runs if laptop is off/sleeping.
- Dependency on your local login/profile.
- Harder operational continuity if you are unavailable.

## Suggested Next Step

Implement `run_full_refresh.ps1` as the single orchestrator, validate manually for 2-3 days, then decide between:

- keeping manual/one-click,
- enabling local Task Scheduler,
- or moving to a centralized runner when service-account support is available.
