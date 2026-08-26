# JIRA Reporting Solution Design, QA, and Refinement Guide

## 1) Purpose

This document defines the JIRA reporting solution architecture, operational behavior, scoring/calculation logic, QA checks, and refinement workflow.  
It is intended to keep implementation quality high while making the solution reusable across future engagements.

## 2) Design Ethos

1. **Redeployable and scalable**
   - Behavior is driven primarily by `config/jira_pipeline_config.json`.
   - New issue types, route mappings, workflow states, and scoring weights can be added without code rewrites.
2. **Less is more**
   - Baseline pulls are rich for discovery; daily pulls are incremental and core-field focused.
   - One consolidated cross-issue priority queue is preferred over many fragmented files.
3. **Best-practice tenets**
   - Deterministic ingestion with file hash lineage.
   - Explicit status/required-field validation.
   - Relationship-aware analytics (parent/linked issue fidelity).
4. **QA + refinement first**
   - Every run emits manifest + run summaries.
   - Rule misses and status anomalies are surfaced as structured findings.

## 3) End-to-End Architecture

1. **API Extraction** (`scripts/jira_api_extract.py`)
   - Pulls multiple report streams (CR, RAID, Defect, Feature).
   - Supports:
     - `baseline` run type (year-to-date/full-scope logic)
     - `incremental` run type (`updated >= -2d`)
   - Supports all-field vs core-field extraction per run type:
     - `include_all_fields_baseline`
     - `include_all_fields_incremental`
2. **Pipeline Ingestion** (`scripts/jira_pipeline.py`)
   - Canonicalizes fields.
   - Validates required fields and status-required rules.
   - Tracks status transitions and SLA snapshots.
   - Persists issue history, links, and hygiene findings.
3. **Consumer Outputs**
   - Consolidated operational outputs in `outputs/consumer`.
   - Relationship and governance rollups.
   - New consolidated queue: `control_tower_priority_queue_<client>_<account>.csv`
4. **Workbook Build** (`scripts/build_team_dashboard_excel.py`)
   - Rebuilds `JIRA_Team_Dashboard_SW_BIOS.xlsx` after ingest/reprocess.
   - Includes master tabs by route and curated operational sheets.

## 4) Current Report Streams and Query Approach

Configured streams:
- `change_requests_daily`
- `raid_items_daily`
- `defects_daily`
- `features_daily`

Run model:
- **Baseline** (recommended weekly): richer all-field extraction.
- **Incremental** (recommended daily): changes-only + core fields for efficiency.

## 5) Relationship and Status Governance Controls

### 5.1 Relationship fidelity
- Parent and linked context is captured through:
  - `Parent id`
  - `Parent key`
  - `Linked issues`
  - `Issue links detail`
- Links are normalized into `issue_link` and resolved against current issue key/id.

### 5.2 Status governance
- Route-level workflow validation (`status_workflow.by_route`).
- Issue-type-level overrides (`status_workflow.by_issue_type`) for tighter control.
- Status-required field rules enforce readiness quality.

### 5.3 Hygiene findings
Examples:
- `status_required_field_missing`
- `unknown_status_in_workflow`
- `status_jump_detected`
- `sla_breach`
- `decision_missing_linkage`

## 6) Control Tower Priority Queue (Consolidated)

Output:
- `outputs/consumer/control_tower_priority_queue_<client>_<account>.csv`

Purpose:
- One prioritized operational queue across CR/RAID/Defect/Feature to reduce output sprawl.
- A strict PMO action view is derived in-workbook (no extra CSV) for active delivery statuses that have relationship integrity exceptions.

### 6.1 Input dimensions
- Priority (P1/P2 weighting)
- Due date urgency (overdue / near-term)
- SLA breach flag
- Relationship completeness (required links by route)
- Unresolved links
- Linked feature delivery impact (count of linked agile Feature/Epic/Story items, with extra weight for active/open)
- Status transition volatility (last N days)
- Status-rule hygiene findings
- `Ready for CCB` + open linked P1/P2 defects signal

### 6.2 Config block
`control_tower` in `jira_pipeline_config.json` controls:
- `max_rows`
- `due_soon_days`
- `volatility_window_days`
- `volatility_transition_threshold`
- `focus_routes`
- `required_link_by_route`
- `score_weights`

### 6.3 Scoring model
Total `priority_score` is additive by enabled drivers:
- `p1_priority`
- `p2_priority`
- `overdue`
- `due_soon`
- `sla_breach`
- `missing_required_links`
- `unresolved_links`
- `volatility`
- `status_rule_findings`
- `ready_for_ccb_with_open_p1p2_defects`

Rows with score `<= 0` are excluded from the queue.

### 6.4 Relationship Integrity Actions (Derived View)
- Rendered as workbook sheet: `Relationship Integrity Actions`
- Source: `control_tower_priority_queue`
- Filter logic:
  - `active_delivery_status_flag = 1`
  - `relationship_integrity_exception_flag = 1`
- Prioritization: `priority_score` desc, then unresolved links, then open linked P1/P2 defects.

## 6B) Critical Path Chain Rollup (Phase 1)

Output:
- `outputs/consumer/critical_path_chain_rollup_<client>_<account>.csv`

Purpose:
- Surface linked dependency chains (not single tickets) across change/raid/agile/defect.
- Prioritize chains by severity and execution risk.

Key calculations:
- Connected components from resolved issue links.
- Includes only chains with at least 2 issues and at least one governance route (`change`/`raid`/`agile`).
- Chain score drivers:
  - worst priority (P1/P2)
  - overdue active issues
  - near-term due pressure
  - unresolved links
  - open P1/P2 defects in chain

## 6C) Status Dwell-Time and Stuck-State SLA (Phase 2)

Output:
- `outputs/consumer/status_dwell_watchlist_<client>_<account>.csv`

Purpose:
- Detect latent schedule risk before due-date breaches by measuring how long an issue has remained in its current status.

Key calculations:
- `status_since_utc`: latest transition timestamp into the current status (falls back to issue `updated_at` when needed).
- `status_dwell_days`: days elapsed since `status_since_utc`.
- `status_dwell_threshold_days`: resolved from config in this order:
  1) issue-type-specific threshold  
  2) route threshold  
  3) default threshold
- `stuck_flag`: `1` when `status_dwell_days > status_dwell_threshold_days`.

Config block:
- `status_dwell_sla` in `jira_pipeline_config.json`
  - `enabled`
  - `max_rows`
  - `default_threshold_days`
  - `threshold_days_by_route`
  - `threshold_days_by_issue_type`

  ## 6D) Volatility and Reopen Intelligence (Phase 3)

  Output:
  - `outputs/consumer/volatility_and_reopen_watchlist_<client>_<account>.csv`

  Purpose:
  - Surface instability signals (churn and reopens) to identify issues at risk of rework, scope creep, or delivery confidence issues.
  - Enable proactive stabilization before approach commitment or go-live readiness.

  Key calculations:
  - `status_transition_count_21d`: count of status transitions in last 21 days (churn proxy).
  - `volatility_flag`: `1` when `status_transition_count_21d >= churn_threshold`.
  - `reopen_count_60d`: count of transitions from closed/done/resolved back to active statuses in last 60 days.
  - `reopen_flag`: `1` when `reopen_count_60d >= reopen_threshold`.
  - `instability_flag`: `1` when volatility_flag or reopen_flag is `1`.
  - `severity`: escalated from "low" to "high" based on transition/reopen counts (configurable thresholds).

  Config block:
  - `volatility_and_reopen_intelligence` in `jira_pipeline_config.json`
    - `enabled`
    - `max_rows`
    - `volatility_window_days`
    - `reopen_window_days`
    - `churn_transition_threshold`
    - `reopen_threshold`
    - `severity_by_transition_count` (thresholds mapping)
    - `severity_by_reopen_count` (thresholds mapping)

  ## 7) Master Data Surfaces in Workbook

`JIRA_Team_Dashboard_SW_BIOS.xlsx` includes:
- `Master Change Requests`
- `Master RAID`
- `Master Defects`
- `Master Agile (Feature/Epic)`
- `Control Tower Queue`
- Relationship and SLA/hygiene supporting sheets

## 8) QA Checklist (Run-Level)

After any configuration or logic change:
1. Validate JSON and Python syntax.
2. Run pipeline `dry-run`.
3. Run API pull in incremental mode.
4. Run ingest and confirm:
   - no hard failures
   - route summaries classify correctly
   - relationship outputs generated
   - workbook rebuilt
5. Spot-check:
   - `control_tower_priority_queue` scoring reasons are intelligible
   - Feature issues appear in agile route outputs
   - Ready-for-CCB CRs with linked open P1/P2 defects are surfaced

## 9) Refinement Workflow

Use this loop each week:
1. Review queue false positives/false negatives.
2. Adjust only config first (weights/thresholds/required links/status states).
3. Re-run incremental pull + ingest.
4. Compare movement in:
   - queue membership
   - SLA breaches
   - unresolved links
   - status jump findings
5. Document decisions and rationale in this file.

## 9A) Six-Phase Implementation Roadmap (Persona-Anchored)

1. **Critical-path chain rollup (Product + PMO + Systems)**
   - Goal: chain-level dependency visibility across CR/Defect/Feature/RAID.
2. **Status dwell-time and stuck-state SLA (PMO + Systems) — Implemented**
   - Goal: identify latent schedule risk before due-date breach.
3. **Volatility/reopen intelligence (PMO + QA) — Implementing**
   - Goal: stability signal for readiness confidence.
4. **Incremental reconciliation guardrails (Systems + QA)**
   - Goal: prove changes-only pulls remain complete enough.
5. **Control-tower calibration sprint (Product + PMO + QA)**
   - Goal: tune weights/thresholds against false positives/negatives.
6. **Automated CCB brief package (Product + PMO + Systems)**
   - Goal: one-click multi-audience briefing.

## 9B) QA Persona and TDD-Inspired Gates

The QA persona validates output behavior on every change with deterministic checks.

Run:
`python scripts\run_qa_persona_checks.py --root . --client default_client --account default_account`

Current checks:
- control tower schema and scoring sanity
- relationship exception flag correctness
- critical path chain schema and chain integrity checks
- route coverage in `route_snapshot`
- feature presence in active worklist (guards feature-route regressions)
- status dwell watchlist schema + stuck-flag/severity consistency checks
- volatility and reopen watchlist schema + flag/severity consistency checks

## 10) Reusability Harness Pattern (Future Engagements)

To redeploy:
1. Copy folder structure and scripts.
2. Create engagement-specific config profile:
   - issue type routes
   - workflow states
   - required fields
   - scoring weights
3. Keep code unchanged where possible; tune with config.
4. Keep this document as the source-of-truth QA/operating contract.

## 11) Known Operational Note

If Extract archive step encounters a locked CSV, the runner now logs a warning and continues (`run_jira_pipeline.ps1`).  
This prevents non-critical file locks from blocking daily operations.
