# PI Enablement Lite Reporting

This folder contains the non-Project Office delivery-intelligence platform for PI Enablement Lite.

## Scope

In scope here:
- JIRA ingestion and reporting
- Smartsheet ingestion and reporting
- cross-source qualification and drift detection
- executive/platform reporting surfaces
- shared platform utilities, migrations, and orchestration

Out of scope for this package:
- `Project_Office/`

## Primary entry points

- [launch.ps1](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/launch.ps1>) - interactive operator launcher
- [run_pipeline.ps1](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/run_pipeline.ps1>) - PowerShell wrapper around the Python orchestrator
- [orchestrator.py](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/orchestrator/scripts/orchestrator.py>) - step runner and structured pipeline logger
- [platform_server.py](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/platform_server.py>) - local FastAPI server / SPA host

## Canonical v1 surfaces

- **Landing page**: `platform_hub.html`
- **Primary release-status view**: `release_hub_*_latest.html`
- **Executive narrative brief**: `exec_report_*_latest.html`
- **Operator execution surface**: `launch.ps1` or the SPA hosted by `platform_server.py`
- **Supporting analytical view**: `release_dashboard_*_latest.html`

See [PERSONAS.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/PERSONAS.md>) for the routing matrix.

## Module map

- [JIRA/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/JIRA>) - JIRA ingest, normalization, dashboards, CCB support
- [Smartsheet/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/Smartsheet>) - IPP extract and milestone analytics
- [cross_source/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/cross_source>) - qualification, gap review, trend, drift
- [exec_report/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/exec_report>) - executive HTML and release status reporting
- [release_dashboard/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/release_dashboard>) - interactive release dashboard
- [health_report/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/health_report>) - program health report
- [meeting_minutes/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/meeting_minutes>) - meeting minutes ingestion and intelligence
- [shared/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/shared>) - shared config, migrations, DB helpers, AI client

## Generated artifact policy

Do not manually edit generated files under:
- `*/outputs/`
- `JIRA/Extracts/`
- `JIRA/Extracts_Archive/`
- `shared/db/`
- root generated files such as `platform_hub.html`

Manual exceptions that are intended to stay curated:
- `exec_report/outputs/payloads/intelligence_manual_overrides.json`
- `exec_report/outputs/payloads/manual_findings.json`

If a generated file is currently tracked by git, it should be removed from the index before the first GitHub push so future runs do not create noisy diffs.

## Current pre-push guardrails

- The canonical shared SQLite path is `shared/db/reporting.db`; use helpers from [shared_lib.py](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/shared/scripts/shared_lib.py>) instead of hardcoding alternate paths.
- The Meeting Minutes pipeline is enabled again in [orchestrator_config.json](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/orchestrator/config/orchestrator_config.json>) now that recurrence is session-agnostic and reruns are idempotent.
- The Meeting Minutes UI now supports search, sort controls, recurring meeting-series detection, and AI-generated executive recaps for selected time windows when `ANTHROPIC_API_KEY` is available.
- Prefer explicit client/account configuration over legacy `default_client` / `default_account` fallbacks.

## Validation commands

From [Reporting/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting>):

```powershell
python -m pytest --collect-only -q
python orchestrator\scripts\config_sentinel.py --root .
python orchestrator\scripts\orchestrator.py --root . --dry-run
```

## health_report anchor-driven flow

The [health_report/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/health_report>) pipeline now supports anchor-driven standing-report generation:

- `areas_requiring_update` is the single entry point for release or workstream anchors.
- `resolution` controls manifest caching under `health_report/manifests/` and low-confidence review gating.
- `windows` defines business-day lookback, lookahead, and milestone horizon using weekends plus US holidays.
- `field_map` keeps source-column vocabulary out of business logic.
- `raid_filter` and `delivery_filter` drive deterministic retrieval from confirmed manifest values.
- `health_report\authoring\style_guide.md` centralizes executive authoring tone, and `health_report\authoring\config.yaml` controls the authoring call settings.
- Section authoring now leads with a `bottom_line` punchline, prioritizes near-term open milestones plus in-window completions, and uses feature/bug delivery metrics as executive context rather than raw field updates.
- Meeting notes remain supporting context for authoring, but the surfaced activity lists focus on milestone movement and delivery outcomes.
- Health Report section authoring now uses the higher-capability Claude section task configuration in [ai_models.json](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/shared/config/ai_models.json>) with a larger token budget and retry guidance when drafts come back too mechanical.

Example config blocks:

```json
{
  "areas_requiring_update": ["November 2026"],
  "resolution": {
    "confidence_threshold": 0.75,
    "cache_dir": "./manifests",
    "reresolve": "deltas_only"
  },
  "windows": {
    "report_date": "auto",
    "lookback": { "unit": "business_days", "value": 10 },
    "lookahead": { "unit": "business_days", "value": 10 },
    "milestone_horizon": { "unit": "business_days", "value": 30 }
  }
}
```

Dry-run remains the cheapest operator check:

```powershell
python health_report\scripts\health_report.py --root . --generate --dry-run
```

It prints the proposed or confirmed manifests plus per-workstream counts before authoring.

## RAID Hygiene Console

Deterministic, daily data-quality and action-routing detection over JIRA RAID issues (`route_bucket = 'raid'`), modeled on the IPP Hygiene Console (`ss_hygiene`/`ss_hygiene_pov`) but reading the JIRA canonical tables (`issue_current`/`issue_change`/`issue_history`) that the `jira` orchestrator step already populates.

- **Daily detection**: `raid_hygiene` ([JIRA/scripts/raid_hygiene.py](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/JIRA/scripts/raid_hygiene.py>)) is enabled by default and runs on **every** orchestrator execution, immediately after `jira` in [orchestrator_config.json](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/orchestrator/config/orchestrator_config.json>) — there is no weekly cutoff or scheduler. It upserts `raid_hygiene_finding` / `raid_hygiene_item_snapshot` (migration `shared/migrations/0014_raid_hygiene.sql`), prunes findings that no longer reproduce, and writes `raid_hygiene_findings_*` / `raid_hygiene_queue_summary_*` consumer CSVs.
- **Client-specific calendar/policy**: business-day age/staleness math, `closed_statuses`, `status_cohorts`, `queue_rules`, and `action_priority` thresholds all come from the engagement config (`JIRA/config/profiles/raid_hygiene_config_sw_bios.json`) via the shared `BusinessCalendar` (`shared/scripts/business_calendar.py`), so a different client/account profile can define its own holidays and thresholds without code changes.
- **Three queues**: every active RAID issue lands in exactly one mutually exclusive Action Queue — `decision_required` (decision-review cohort), `pmo_remediation` (a centrally fixable data gap, or an `owner_action` SLA breach escalated to PMO), or `owner_action` (everything else).
- **Strict Approved/Done closure**: only the two literal statuses listed in `closed_statuses` (`Approved`, `Done` for this engagement) are treated as closed — `resolved_at` is never consulted, so an item with a populated `resolved_at` but a status of e.g. `Escalated` is still active for hygiene purposes.
- **Optional AI POV**: `raid_hygiene_pov` ([JIRA/scripts/raid_hygiene_pov.py](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/JIRA/scripts/raid_hygiene_pov.py>)) is disabled by default and depends on `raid_hygiene`. When enabled it drafts a cached, tentative point-of-view per actionable (pending/acknowledged) finding via the `raid_hygiene_pov` task in `ai_models.json`, using the same optional `ANTHROPIC_API_KEY` / `Reporting/.env` pattern as `ss_hygiene_pov` / `exec_report`. It never writes to Jira or to the routing-decision table.
- **API/UI**: `platform_server.py` exposes `/api/raid-hygiene/summary`, `/findings`, `/trends`, `/package`, and `/decision`; the SPA's **RAID Hygiene** nav view (`platform_server/app.html`) renders the three queues, a trend chart, and per-finding decision actions.
- **No auto-send / no Jira-write**: detection, POV drafting, and routing decisions are entirely local. Nothing in this feature calls out to Jira or sends anything automatically — every routing decision (`acknowledged` / `exception_reserved` / `routed` / `resolved`) is a human action taken in the SPA.
- **Exception workflow (reserved/TBD)**: the `exception_reserved` routing status plus `exception_reason`, `exception_reserved_by`, and `exception_expires_date` are captured and displayed today, but there is no automated job that reopens or expires a held exception once `exception_expires_date` passes — that reconciliation is reserved for a future iteration.

Manual commands, from [Reporting/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting>):

```powershell
python JIRA\scripts\raid_hygiene.py --root JIRA --config JIRA\config\profiles\raid_hygiene_config_sw_bios.json
python JIRA\scripts\raid_hygiene.py --root JIRA --dry-run
python JIRA\scripts\raid_hygiene_pov.py --root JIRA --max 25 --dry-run
python orchestrator\scripts\orchestrator.py --root . --run raid_hygiene
python orchestrator\scripts\orchestrator.py --root . --run raid_hygiene_pov
```

## Recent changes

- Added the RAID Hygiene Console: deterministic daily detection (`raid_hygiene`, enabled by default, order 4.1, depends on `jira`) plus optional AI point-of-view drafting (`raid_hygiene_pov`, disabled by default, order 4.2, depends on `raid_hygiene`) in `orchestrator_config.json` (v2.9.0). See [RAID Hygiene Console](#raid-hygiene-console) above.
- Added anchor resolution and manifest caching for [health_report/](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/health_report>).
- Added business-day window resolution with US holiday handling for standing-report pulls.
- Centralized health report authoring guidance in [style_guide.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite.worktrees/pasted-text-processing/Reporting/health_report/authoring/style_guide.md>).

## Related docs

- [BACKLOG.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/BACKLOG.md>)
- [PERSONAS.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/PERSONAS.md>)
- [CLAUDE.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/CLAUDE.md>)
- [JIRA/README.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/JIRA/README.md>)
- [cross_source/README.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/cross_source/README.md>)
- [exec_report/README.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/exec_report/README.md>)
- [shared/README.md](<C:/Users/bpudlo/OneDrive - Deloitte (O365D)/Documents/PI_Enablement_Lite/Reporting/shared/README.md>)
