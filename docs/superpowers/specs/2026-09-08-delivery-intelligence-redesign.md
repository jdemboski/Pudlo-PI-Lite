# Delivery Intelligence Redesign — Design Spec
**Date:** 2026-09-08

---

## Problem

The Delivery Intelligence page produces PMO hygiene output — unowned escalation counts, overdue field ages, concentration metrics — rather than executive delivery intelligence. The root cause is architectural: the synthesis is fed a `findings` list generated from JIRA field states (owner assigned Y/N, record age, assignee share %) rather than from the actual delivery picture. No amount of prompt instruction fixes this when the input data is hygiene-shaped.

The executive needs to understand: what the program is actively building, how delivery is progressing for each release based on where it actually stands, and what has a documented, current consequence for timely delivery.

---

## Design Principles

1. **Data-derived, not config-driven.** Workstream context and release phase come from the JIRA and IPP data — not from a static JSON file that goes stale.
2. **Phase-aware, not phase-assumed.** The synthesis receives the full delivery picture and determines what's significant based on where each release actually is — not pre-filtered to UAT/SIT or any assumed phase.
3. **Consequence-linked, not hygiene-filtered.** RAID and CR items reach the synthesis only if they have a documented `Blocks` link to a feature in an active delivery stage for a near-term release. No block link = not in the executive brief.
4. **Every pipeline run.** The delivery context is pre-computed via SQL on every `structural_findings` step execution, same cadence as today.

---

## Architecture

### What Changes

Replace the current synthesis input assembly — which feeds six separate lists (`findings`, `release_picture`, `owner_concentration`, `near_done_features`, `item_content`, `milestone_gates`) — with a single `_build_delivery_context()` function that returns one coherent delivery picture per release.

The synthesis task reframes from:
> "Here are findings — find executive insight"

To:
> "Here is the full delivery picture per release — determine what phase delivery is in, what's being built, how it's moving, and what has a documented blocking consequence"

### What Stays the Same

- The AI call: Sonnet with extended thinking (8k token budget), same model, same `ai_call()` pattern
- The output schema: `executive_brief`, `key_things_to_know`, `why_status`, `feature_highlights`, `kpi_signals`, `critical_item_context` — same fields, fundamentally different content
- `intelligence_latest.json` and the merge/override logic
- The Findings tab in the SPA — the auto-generated findings (`auto-unowned-escalations`, etc.) are preserved for that tab; they just no longer drive the executive brief

---

## Delivery Context Builder

### `_build_delivery_context(conn, near_term_releases, root)` → `dict`

Single entry point. Returns a dict keyed by release name. Called once per `generate()` execution, replacing `_near_done_features()`, `_synthesis_item_content()`, `_upcoming_milestone_gates()`, `_top_assignee_by_release()`, and the findings assembly as synthesis inputs.

```python
{
  "November 2026": {
    "stage_distribution": {
      "backlog": 12, "in_progress": 8, "sit": 14, "uat": 45, "done": 48
    },
    "active_stage": "uat",          # derived: the stage with the most features right now
    "velocity": {
      "completion_delta_14d": 3.7,   # pp change in JIRA done% over 14 days
      "trajectory": "flat"           # accelerating | flat | stalling (from qualification_history)
    },
    "workstreams": {
      "PMX": {
        "features_by_stage": {
          "uat": [
            {"key": "BDEV-12345", "summary": "Batch close integrity for Coil sites", "assignee": "..."},
            ...
          ],
          "sit": [...],
          "in_progress": [...],
          "backlog": [...]
        },
        "blocking_consequences": [
          {
            "raid_key": "BDEV-60715",
            "raid_type": "Risk",
            "action_priority": "Critical",
            "situation": "PMX boundary application readiness unvalidated in EJHP-Test...",
            "blocks_features": [
              {"key": "BDEV-12345", "summary": "Batch close integrity", "stage": "uat"}
            ]
          }
        ]
      },
      "ITC": { ... }
    },
    "defect_signals": {
      "open_p1_p2": 21,
      "trend_direction": "worsening",
      "late_breaking_count": 8,
      "oldest_critical_days": 44
    },
    "milestone_gates": [
      {"name": "UAT Exit", "planned_date": "2026-09-17", "days_until": 9, "status": "Not Started"},
      {"name": "Go-Live", "planned_date": "2026-11-01", "days_until": 53, "status": "Not Started"}
    ],
    "open_crs": [
      {
        "key": "BDEV-55073",
        "summary": "Redwood Finance scope addition",
        "age_days": 96,
        "status": "Open",
        "blocks_features": [...]
      }
    ]
  },
  "Q4 Nov 2026": { ... },
  "August 2026": { ... }
}
```

### Sub-queries

**`_workstream_features(conn, release, near_term_releases)`**

Groups all features for a near-term release by their `components` field (from `issue_history.payload_json`) or by workstream label if components are empty. Returns features by stage with summary text. This is how the synthesis knows what each workstream is building — from the actual feature descriptions, not a static translation table.

```sql
-- Core query pattern (components extracted from extras_json or issue_history payload)
SELECT 
    ic.issue_key,
    ic.summary,
    ifv.status,
    ic.assignee,
    ic.extras_json  -- contains components field
FROM issue_fix_version ifv
JOIN issue_current ic ON ic.issue_key = ifv.issue_key
WHERE ifv.ipp_release = ?
  AND ifv.issue_type = 'Feature'
  AND ic.active_flag = 1
ORDER BY ifv.status, ic.issue_key
```

Components are extracted from `extras_json` or `issue_history.payload_json` at the Python layer via the existing `parse_extras()` pattern in `raid_hygiene.py`. Features with no component are grouped under an "Unassigned" bucket — not excluded.

**`_blocking_consequences(conn, release)`**

RAID and CR items with an outbound `Blocks` link to an active (non-Done) feature in the given release. Filtered to `action_priority IN ('Critical', 'High')`. Pulls `description` from `raid_hygiene_finding` as the situation text; falls back to `issue_current` summary if description is empty.

```sql
SELECT 
    rf.issue_key AS raid_key,
    rf.issue_type AS raid_type,
    rf.action_priority,
    rf.description AS situation,
    il.target_issue_key_hint AS blocked_feature_key,
    ic_feat.summary AS blocked_feature_summary,
    ic_feat.status AS blocked_feature_status,
    ifv.ipp_release
FROM raid_hygiene_finding rf
JOIN issue_link il 
    ON il.issue_key = rf.issue_key
    AND il.link_type = 'Blocks'
    AND il.link_direction = 'outward'
JOIN issue_current ic_feat 
    ON ic_feat.issue_key = il.target_issue_key_hint
JOIN issue_fix_version ifv 
    ON ifv.issue_key = il.target_issue_key_hint
WHERE ifv.ipp_release = ?
  AND rf.action_priority IN ('Critical', 'High')
  AND ic_feat.status NOT IN ('Done', 'Closed', 'Resolved', 'Cancelled')
  AND ic_feat.active_flag = 1
ORDER BY rf.action_priority DESC, rf.issue_key
```

**`_open_crs_for_release(conn, release)`**

Change Requests linked to features in the release (via `issue_fix_version` where `issue_type = 'Change Request'`) or with outbound block links to features in the release. Filtered to open status. Age computed from `issue_history.valid_from_utc` (first seen date).

**`_defect_signals(conn, release, fix_version)`**

Reads from `cs_jira_release_pressure` (latest row) and `_defect_trend_context()` (existing function). Returns `open_p1_p2`, `trend_direction`, `late_breaking_count`, `oldest_critical_days`. This function already exists — reuse it.

**`_release_velocity(conn, release)`**

Reads from `qualification_history` for the last two run dates and computes 14-day delta. Already computed by `exec_report.py` via `_load_completion_deltas()` — extract to shared function or reuse the existing pattern.

**`_milestone_gates_for_release(conn, release)`**

Same as existing `_upcoming_milestone_gates()` but scoped per release rather than returning next 3 globally. Returns all upcoming gates for the given release ordered by `planned_finish ASC`.

---

## Active Stage Derivation

A key input to the synthesis is understanding what phase each release is currently in. Derived deterministically from `stage_distribution`:

```python
def _derive_active_stage(stage_dist: dict) -> str:
    """Return the most delivery-relevant current stage for a release."""
    # If significant UAT presence (>10% of remaining work) → uat
    # Elif significant SIT presence → sit  
    # Elif significant in_progress → in_progress
    # Elif mostly backlog → planning
    # Elif mostly done (>90%) → closing
    remaining = stage_dist.get("backlog", 0) + stage_dist.get("in_progress", 0) \
              + stage_dist.get("sit", 0) + stage_dist.get("uat", 0)
    if remaining == 0:
        return "closing"
    uat_share = stage_dist.get("uat", 0) / max(remaining, 1)
    sit_share = stage_dist.get("sit", 0) / max(remaining, 1)
    if uat_share > 0.10:
        return "uat"
    if sit_share > 0.10:
        return "sit"
    if stage_dist.get("in_progress", 0) > stage_dist.get("backlog", 0):
        return "in_progress"
    return "planning"
```

This is passed to the synthesis so the AI knows the current phase context for each release without having to infer it.

---

## Synthesis Prompt Reframe

### System prompt — replaces `_SYNTHESIS_SYSTEM`

```
You are writing daily delivery intelligence for the SW/BIOS ERP program — Oracle Cloud 
replacing Oracle 11i across manufacturing, distribution, and finance operations.

You receive a structured delivery picture for each near-term release. Your job is to 
write executive intelligence that answers three questions:

1. WHAT is being built and why it matters — grounded in the actual feature summaries 
   and workstream data provided. Derive workstream meaning from the feature descriptions 
   in the data; do not invent context not present.

2. WHERE delivery stands right now — appropriate to the active_stage of each release. 
   If a release is in UAT, surface UAT-relevant signals. If in SIT, surface SIT signals. 
   If in planning, surface scope and resourcing signals. Let the data tell you what phase 
   matters; do not assume.

3. WHAT specifically threatens timely delivery — only items present in blocking_consequences 
   or open_crs with documented block links. If a RAID or CR is not in the data provided, 
   do not surface it. Situation text in the data is the source of business stakes — use it.

WRITING STANDARDS:
- This is a status update, not a decision memo. Do not tell leaders what to do.
- Business outcomes over feature counts. "Coil batch manufacturing closes" over "3 features done."
- Movement over snapshots. "UAT throughput has stalled with 9 days to the exit gate" over 
  "45 features in UAT."
- Consequence over hygiene. Never surface a RAID or CR item because it is old, unowned, or 
  overdue — only because it blocks something in the data provided.
- No individual names unless the data establishes a concentration risk that cannot be 
  described without naming who holds what share.

PROHIBITED:
- Directives, asks, recommendations ("should", "must", "requires action", "decision needed")
- Governance hygiene surfaced as insight (unowned counts, record ages, overdue flags alone)
- Capability inventory openers ("November 2026 carries X, Y, Z...")  
- Content not grounded in the delivery_context data provided
- Banned filler: "progressing well", "various", "some", "ongoing efforts", "as needed"
- JIRA keys in executive_brief or key_things_to_know (use description, not key)
```

### Synthesis task — replaces current analytical_task

```
For each release in the delivery context:
1. Read active_stage — this tells you what delivery phase this release is in right now.
2. Read the workstream features — understand WHAT is being built from the feature summaries.
3. Read blocking_consequences — these are the only RAID/CR items with documented delivery 
   impact. Use their situation text as the source of business stakes.
4. Read defect_signals and velocity — how delivery is moving.
5. Read milestone_gates — urgency context.

Write output that tells an executive: what this release is delivering to the business, 
where delivery stands given the current phase, and what specifically — with a documented 
blocking relationship — threatens the timeline.

Do not invent risk. Do not surface items not present in this data.
```

---

## Output Schema Changes

The existing schema is preserved. Content generation changes fundamentally.

| Field | Current source | New source |
|-------|---------------|------------|
| `executive_brief` | Synthesized from hygiene findings | Synthesized from `delivery_context` per release — capability narrative + delivery status + blocking consequences |
| `key_things_to_know` | Auto-findings (hygiene) | Only items grounded in `blocking_consequences` or `defect_signals` from the delivery context |
| `feature_highlights` | Synthesis grouping of near_done_features | Synthesis grouping of workstream features from delivery context — now includes all stages, not just near-done |
| `why_status` | Already good — keep as-is | Unchanged |
| `kpi_signals` | Abstract metrics | 4 signals derived from delivery context: active features in testing, completion velocity, defect trend, days to nearest gate |
| `critical_item_context` | Escalated RAIDs (all) | Only items present in `blocking_consequences` across all near-term releases |

### `kpi_signals` targets (4 required)

Replace abstract x-of-y counts with delivery-trajectory signals:

1. **Features in active testing** — count of features in UAT+SIT across near-term releases; signal red if gate proximity < 14 days and UAT share < 80%
2. **Completion velocity** — 14-day delta pp across near-term releases combined; signal red if stalling or negative
3. **Defect trend** — direction (improving/worsening/stable) + late-breaking count; signal red if worsening + late_breaking > 10
4. **Gate proximity** — days to nearest near-term milestone gate; signal red if < 14 days with active blocking consequences

---

---

## Shared Module: `shared/scripts/delivery_context.py`

The delivery context builder is extracted as a shared module rather than a private function inside `generate_structural_findings.py`. This makes it a platform-level building block that any pipeline step can import and reuse — today `generate_structural_findings.py` and `program_ops_brief.py`, and future consumers without duplicating SQL.

### Public API

```python
def build_delivery_context(
    conn: sqlite3.Connection,
    near_term_releases: list[str],
    all_releases: list[str],
) -> dict[str, ReleaseDeliveryContext]:
    """
    Returns a per-release delivery picture for all near-term releases.
    Gracefully returns empty structures for releases with no data.
    """
```

Where `ReleaseDeliveryContext` is a typed dict matching the structure defined in the Architecture section above: `stage_distribution`, `active_stage`, `velocity`, `workstreams` (with `features_by_stage` and `blocking_consequences`), `defect_signals`, `milestone_gates`, `open_crs`.

### Internal functions (not exported)

- `_workstream_features(conn, release)` — features by component grouped by stage
- `_blocking_consequences(conn, release)` — RAID/CR items filtered to those blocking active features
- `_open_crs_for_release(conn, release)` — open CRs linked to release scope
- `_defect_signals(conn, release, fix_version)` — wraps existing defect trend logic
- `_release_velocity(conn, release)` — 14-day delta from `qualification_history`
- `_milestone_gates_for_release(conn, release)` — upcoming gates scoped per release
- `_derive_active_stage(stage_dist)` — deterministic phase classification

### Import pattern for consumers

```python
from shared.scripts.delivery_context import build_delivery_context
```

Both `generate_structural_findings.py` and `program_ops_brief.py` call `build_delivery_context()` once at the top of their respective `generate()` / `main()` functions, passing the shared DB connection. The function runs once per call — no caching needed at this layer since each pipeline step runs in a fresh process.

---

## Program Ops Brief Redesign

### Current problem

`program_ops_brief.py` calls `assemble_program_digest()` from `program_ops_signals.py`, which reads overdue milestone flags and signal types from Smartsheet consumer CSVs. This produces the same hygiene-heavy input problem as Delivery Intelligence — the narration context string going into `_call_release_narration()` is built from milestone overdue labels and signal counts, not from what's actually being delivered.

The narration prompts themselves (`_call_release_narration`, `_call_program_narration`) are well-framed ("delivery posture, RAID and CR risk, defect status, milestone proximity — no reporting hygiene") — they just receive hygiene-shaped input. The fix is the input, not the prompt.

### What changes

**Replace `assemble_program_digest()` as the primary context source** with `build_delivery_context()` from the shared module. The existing signal assembly (`assemble_program_digest`) is preserved as a **secondary supplement** — it still runs but contributes only meeting action items and upcoming milestone dates (its two non-hygiene signals) rather than forming the primary narration context.

**New narration context per release** (passed to `_call_release_narration`):

```python
def _build_release_narration_ctx(release: str, dc: dict, window: int) -> str:
    """Build narration context from delivery context rather than signal digest."""
    r = dc.get(release, {})
    active_stage = r.get("active_stage", "unknown")
    stage_dist = r.get("stage_distribution", {})
    velocity = r.get("velocity", {})
    defect = r.get("defect_signals", {})
    gates = r.get("milestone_gates", [])
    workstreams = r.get("workstreams", {})

    # What's being built (workstream summaries)
    ws_lines = []
    for ws_name, ws_data in workstreams.items():
        by_stage = ws_data.get("features_by_stage", {})
        active_features = by_stage.get(active_stage, [])
        if active_features:
            summaries = [f["summary"] for f in active_features[:3]]
            ws_lines.append(f"{ws_name}: {', '.join(summaries)}")

    # Blocking consequences (consequence-linked only)
    block_lines = []
    for ws_data in workstreams.values():
        for bc in ws_data.get("blocking_consequences", []):
            blocked = [f["summary"] for f in bc.get("blocks_features", [])]
            block_lines.append(
                f"{bc['raid_key']} ({bc['action_priority']}): {bc['situation'][:120]} "
                f"— blocks {', '.join(blocked[:2])}"
            )

    ctx_parts = [
        f"Release: {release}",
        f"Active phase: {active_stage}",
        f"Stage distribution: {stage_dist}",
        f"14-day velocity: {velocity.get('completion_delta_14d', 'unknown')}pp ({velocity.get('trajectory', 'unknown')})",
        f"Defects: {defect.get('open_p1_p2', 0)} P1/P2 open, trend {defect.get('trend_direction', 'unknown')}, {defect.get('late_breaking_count', 0)} late-breaking",
        f"Upcoming gates: {[f\"{g['name']} in {g['days_until']}d\" for g in gates[:2]]}",
        f"What's being built ({active_stage}): {'; '.join(ws_lines[:4]) or 'no features in active stage'}",
        f"Blocking consequences: {'; '.join(block_lines[:3]) or 'none documented'}",
    ]
    return "\n".join(ctx_parts)
```

**New program-level narration context** (passed to `_call_program_narration`):
Aggregates cross-release signals from the delivery context: which releases are at risk (from `active_stage` + velocity trajectory), which blocking consequences span multiple releases, gate proximity across all near-term releases.

### What stays the same

- `_call_release_narration()` and `_call_program_narration()` prompts — already well-framed, no changes needed
- Output payload schema: `program.narration`, `releases[].narration`, `releases[].kpi`, `releases[].signals` — unchanged
- HTML renderer (`_render_html`) — unchanged
- Orchestrator wiring (step 21, `program_ops_brief`) — unchanged

### KPI fields updated

The `releases[].kpi` dict currently contains `features_total`, `features_done`, `bugs_p1_open`, `raid_open` from the signal digest. Replace with delivery-context equivalents: `features_in_active_stage`, `features_done_pct`, `completion_delta_14d`, `days_to_nearest_gate`. These surface delivery trajectory rather than snapshot counts.

---

## Files Changed

**New:** `Reporting/shared/scripts/delivery_context.py`

- `build_delivery_context(conn, near_term_releases, all_releases)` — public API
- Internal query functions: `_workstream_features`, `_blocking_consequences`, `_open_crs_for_release`, `_defect_signals`, `_release_velocity`, `_milestone_gates_for_release`, `_derive_active_stage`

**Modified:** `Reporting/exec_report/scripts/generate_structural_findings.py`

- Import `build_delivery_context` from `shared.scripts.delivery_context`
- `generate_intelligence_synthesis()` — new input: `delivery_context` dict instead of six separate lists
- `_SYNTHESIS_SYSTEM` — replaced with phase-aware, consequence-grounded prompt
- Remove as synthesis inputs: findings assembly passed to synthesis, `owner_concentration`
- Preserved: `generate_findings()` and all auto-finding generators — still run, populate `key_findings` for Findings tab, no longer passed to `generate_intelligence_synthesis()`

**Modified:** `Reporting/program_ops/scripts/program_ops_brief.py`

- Import `build_delivery_context` from `shared.scripts.delivery_context`
- Replace `assemble_program_digest()` as primary narration context source with `_build_release_narration_ctx()` built from delivery context
- `assemble_program_digest()` preserved as supplementary source for meeting action items and milestone dates only
- `releases[].kpi` fields updated to delivery-trajectory metrics

**No changes required:** `platform_server.py`, `app.html`, `intelligence_latest.json` schema, `program_ops_payload` schema, orchestrator config, AI model registry, `program_ops_signals.py` (preserved, used only for supplementary signals)

---

## Handling Missing Data Gracefully

The delivery context builder must not crash if data is partial:

- No `raid_hygiene_finding` rows → `blocking_consequences` returns `[]` for all releases; synthesis notes no blocking consequences are documented
- No `qualification_history` rows → `velocity` returns `{"completion_delta_14d": null, "trajectory": "unknown"}`
- No `issue_link` rows → same as no blocking consequences
- Feature with no component in `extras_json` → grouped under `"workstream": "Unclassified"`, not excluded
- Empty near-term release → included with `stage_distribution` all zeros; synthesis notes release is pre-active

---

## Testing

**Unit tests** (add to `tests/exec_report/test_generate_structural_findings.py`):
- `test_build_delivery_context_returns_per_release_structure` — verify keys and shape
- `test_blocking_consequences_filters_to_active_features_only` — verify done/closed features are excluded
- `test_blocking_consequences_filters_to_high_priority_only` — verify Medium/Routine RAID items excluded
- `test_derive_active_stage_uat_dominant` — verify UAT classification
- `test_derive_active_stage_planning` — verify planning classification when backlog dominant
- `test_build_delivery_context_graceful_with_empty_db` — verify no crash on empty tables

**Integration verification:**
Run `.\run_pipeline.ps1 -Run structural_findings` after implementation. Confirm:
1. `intelligence_latest.json` `executive_brief` contains no JIRA ticket keys
2. `key_things_to_know` items all have a corresponding entry in `blocking_consequences` (not from auto-findings)
3. `feature_highlights` covers all near-term releases, not just near-done features
4. `kpi_signals` has exactly 4 entries with delivery-trajectory labels
5. Script completes within prior runtime range (~15-20 minutes with extended thinking)

---

## Success Criteria

An executive reading the Delivery Intelligence page should be able to answer in under 60 seconds:
- What is the program actively delivering for each near-term release?
- Is delivery on track, stalling, or accelerating for each release?
- What specific items — with a documented blocking relationship to active features — threaten the timeline?
- What business capabilities are close to landing and what stands between here and there?

They should NOT see: unowned escalation counts, record age-based flags, concentration percentages without delivery consequence, or capability inventory lists.
