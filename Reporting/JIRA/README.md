# JIRA Delivery-Intelligence Platform

Config-driven JIRA ingestion, normalization, prioritization, and reporting for delivery intelligence across multiple engagements.

## What it does

- ingests JIRA data from API pulls or manual CSV exports
- normalizes engagement-specific schemas into a canonical issue model
- scores and prioritizes focus areas across change, RAID, defect, and agile work
- writes lineage-rich SQLite history plus consumer CSV outputs
- builds an Excel dashboard and optional insight workbench exports
- now includes a reusable harness for initializing, validating, and running new engagements without editing source code

## Quick start

### Business-friendly setup (local GUI)

```powershell
powershell .\scripts\run_jira_setup_gui.ps1
```

Then open `http://127.0.0.1:8765`.

The GUI is operational (not read-only): when you click **Generate Configuration and Workspace**, it executes the same harness init flow and writes:

- `config\profiles\jira_pipeline_config_<client>_<account>.json`
- `engagements\<workspace_slug>\` scaffold files

Wizard flow:
- Step 1: Connection
- Step 2: Delivery Scope
- Step 3: Outputs
- Step 4: Review and Generate

Optional launcher overrides:
```powershell
powershell .\scripts\run_jira_setup_gui.ps1 -BindAddress 127.0.0.1 -Port 8765
```

### 1. Initialize a new engagement

```powershell
python scripts\jira_harness.py init --root .
```

The setup wizard includes plain-language guidance, examples, constrained menu choices, inline input checks, and a final confirmation summary so first-time/non-technical users can complete setup without editing code.

### 2. Validate the generated config

```powershell
python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json
```

Optional connectivity probe:

```powershell
python scripts\jira_harness.py validate --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --check-connectivity --check-reports
```

### 3. Run the pipeline

API pull + ingest:

```powershell
python scripts\jira_harness.py run --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --mode api-pull-ingest --run-type incremental
```

Manual CSV ingest:

```powershell
python scripts\jira_harness.py run --root . --config config\profiles\jira_pipeline_config_<client>_<account>.json --mode ingest --input C:\path\to\extract.csv
```

## Windows wrappers

- `scripts\run_jira_harness.ps1`
- `scripts\run_jira_pipeline.ps1`
- engagement-specific wrappers generated under `engagements\<workspace_slug>\`

## Containerized run

Build:

```powershell
docker compose build
```

Run:

```powershell
docker compose run --rm jira-runner run --root /workspace --config /workspace/config/profiles/jira_pipeline_config_<client>_<account>.json --mode api-pull-ingest --run-type incremental
```

## Repository layout

- `config\`
  - canonical live config
  - schema
  - templates
  - presets
  - engagement profiles
- `scripts\`
  - ingestion, pipeline, workbook, insight, and harness entry points
- `db\`
  - SQLite persistence
- `outputs\`
  - consumer-facing outputs
- `manifests\`
  - per-file and artifact manifests
- `engagements\`
  - generated workspace scaffolds
- `docs\agent\`
  - phased architecture/evaluation/hardening artifacts

## Architecture

### Runtime flow

1. `jira_harness.py`
   - init / validate / run orchestration
2. `jira_api_extract.py`
   - optional API pull into `Extracts\`
3. `jira_pipeline.py`
   - routing, canonicalization, persistence, scoring, output generation
4. `build_team_dashboard_excel.py`
   - workbook packaging from consumer outputs and database slices
5. `insight_workbench.py`
   - optional insight/export package generation

### Key reusable seams

- `jira_shared.py`
  - config loading
  - config validation
  - artifact manifest helpers
  - canonical issue record model
- `config\presets\`
  - reusable engagement starting points
- `config\schema\jira_engagement.schema.json`
  - structural config contract
- `outputs` / `workspace` / `deployment` config sections
  - harness-level orchestration and deployment metadata

## Current supported operating modes

- manual CSV ingest
- dry-run / config validation
- JIRA API pull only
- JIRA API pull + ingest
- quarantine reprocess
- dashboard rebuild after ingest
- optional insight workbench follow-on

## Current quality gates

- config validation via `jira_pipeline.py --mode validate-config`
- harness validation via `jira_harness.py validate`
- characterization checks via `scripts\run_characterization_checks.py`
- existing persona QA via `scripts\run_qa_persona_checks.py`

## Extension points

See:

- `docs\extension-guides\add-data-source.md`
- `docs\extension-guides\add-persona.md`
- `docs\extension-guides\add-output-renderer.md`
- `docs\extension-guides\support-new-jira-workflow.md`

## Core operational docs

- `JIRA_REPORT_INSTRUCTIONS.md`
- `docs\agent\04-config-reference.md`
- `docs\agent\04-onboarding-guide.md`
- `CONTRIBUTING.md`
- `MAINTAINER_RUNBOOK.md`
- `HANDOVER.md`

## Current state

The current engagement remains supported, but the package is now substantially more reusable:

- validated config contract
- reusable presets and templates
- guided init/validate/run harness
- manifest-backed artifact discovery
- reproducible Docker path
- package-level docs and handover material
