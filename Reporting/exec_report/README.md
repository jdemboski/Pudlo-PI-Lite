# exec_report — Executive Intelligence Report

Assembles a structured HTML report for program executives, SteerCo, and PMO
audiences from consumer CSVs already produced by the SS, JIRA, and cross-source
pipelines.

## Key design principles

- **Consumer only.** Reads from existing output CSVs. Never touches the DB,
  never calls upstream pipelines. Safe to run at any time.
- **Graceful degradation.** Every section handles a missing CSV by rendering
  an empty section — no hard crashes.
- **Deterministic narrative.** Without `--narrative`, Sections 1 and 7 use a
  rules-based prose engine that is always available. Phase 3 adds the AI layer.

---

## Directory layout

```
exec_report/
  config/
    exec_report_config.json   ← engagement settings, section toggles, thresholds
  scripts/
    exec_report.py            ← main script
  outputs/
    reports/                  ← HTML reports (timestamped + _latest stable copy)
    payloads/                 ← JSON payloads for audit/replay
  README.md
```

---

## Usage

### Standalone

```powershell
# From Reporting/
python exec_report\scripts\exec_report.py --root .

# Dry run (print summary, no files written)
python exec_report\scripts\exec_report.py --root . --dry-run

# With AI narrative (Phase 3 — requires ANTHROPIC_API_KEY env var)
python exec_report\scripts\exec_report.py --root . --narrative
```

### Via orchestrator

The `exec_report` step runs automatically after `ss_brief`, `qualify`, and
`cs_jira_enrichment`:

```powershell
.\run_pipeline.ps1                        # full pipeline including exec_report
.\run_pipeline.ps1 -Skip jira,ss_extract  # re-use existing data
.\run_pipeline.ps1 -Run exec_report       # exec_report only (assumes data on disk)
```

---

## Seven report sections

| # | Section | Audience | Primary data sources |
|---|---------|----------|----------------------|
| 1 | AI Executive Summary | Exec, SteerCo | All sections (synthesised) |
| 2 | Release Health Radar | All | ss_ipp_release_readiness, ss_ipp_release_momentum, cross_source_qualification, cs_jira_release_pressure |
| 3 | Escalation Radar | SteerCo, PMO | raid_readiness_report.csv (insight/runs/), CCB brief responses |
| 4 | Decisions Needed | SteerCo, PMO | decision_register, status_dwell_watchlist |
| 5 | IPP/JIRA Data Integrity | All | cross_source_qualification, gap_review_summary |
| 6 | Operational Pulse | PMO | hygiene_findings_summary, status_sla_summary, volatility_and_reopen_watchlist, ss_ipp_implicit_risk |
| 7 | Next Period Focus | All | All sections (synthesised) |

---

## Outputs

| File | Description |
|------|-------------|
| `outputs/reports/exec_report_{token}_{timestamp}.html` | Timestamped HTML report |
| `outputs/reports/exec_report_{token}_latest.html` | Stable path — always the most recent run |
| `outputs/payloads/exec_report_payload_{token}_{timestamp}.json` | Full structured payload for audit/replay |

---

## Configuration (`exec_report_config.json`)

Key settings:

- **`sources`** — consumer-file token suffixes for SS (`sw_bios_bios_ipp`),
  JIRA (`sw_bios`), and cross-source (`sw_bios_bios_ipp`). Must match the
  filenames produced by upstream pipelines.
- **`active_releases`** — which releases to include in the health table and
  which to mark as near-term (highlighted).
- **`thresholds`** — numeric thresholds that drive health-verdict and
  narrative logic.
- **`ai.narrative_enabled`** — set to `true` in Phase 3 to activate Claude
  API narrative synthesis. Requires `ANTHROPIC_API_KEY` environment variable.

---

## Build phases

| Phase | Status | Description |
|-------|--------|-------------|
| 1 — Data wiring | ✅ Complete | All CSV reads, payload assembly, orchestrator integration, stub HTML |
| 2 — HTML rendering | 🔜 Next | Full seven-section report with release health table, RAID cards, gap visualisation |
| 3 — AI narrative | 🔜 Later | Claude API integration for Sections 1 and 7 |
| 4 — Polish & delivery | 🔜 Later | Print stylesheet, data freshness timestamps, distribution workflow |
