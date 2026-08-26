# Reporting Personas and Canonical Views

This file defines which surface each persona should use first so the platform does not present multiple competing "primary" entry points.

## Canonical routing

| Persona | Start here | Secondary views | Notes |
|---|---|---|---|
| Executive / Sponsor | `platform_hub.html` | `exec_report_*_latest.html`, `release_hub_*_latest.html` | Start from the landing page, then open the executive brief or release hub from there. |
| PMO / Program Ops | `platform_hub.html` | `exec_report_*_latest.html`, `orch_ui.html`, `health_report_latest.html` | Use the hub for navigation; use the exec report for decisions and data-integrity sections. |
| Release Lead | `release_hub_*_latest.html` | `release_*_latest.html`, gap-review CSVs | `release_hub` is the primary release-status surface; per-release pages are drill-down detail. |
| Operator | `launch.ps1` or the SPA in `platform_server.py` | `orch_ui.html`, pipeline logs | Use launcher/SPA for execution and operational status, not the release dashboards. |
| Analyst / Contributor | `README.md` | module READMEs, `BACKLOG.md` | Start with source/ownership docs before using generated outputs. |

## Canonical product surfaces

- **Landing page**: `platform_hub.html`
- **Primary release-status view**: `release_hub_*_latest.html`
- **Executive narrative brief**: `exec_report_*_latest.html`
- **Per-release drill-down**: `release_*_latest.html`
- **Operator run-history/detail view**: `orch_ui.html`
- **Legacy/supporting release table**: `release_dashboard_*_latest.html`

## Current positioning

- `release_dashboard` remains useful as a supporting analytical table, but it should not be treated as the primary v1 landing page.
- `health_report` remains secondary to the core landing/release views, but it can now consume fresh Meeting Minutes content again because recurrence tracking is idempotent on rerun.
- Meeting Minutes action items now use session-agnostic identity plus a session junction table, so repeated runs do not inflate recurrence counts.
