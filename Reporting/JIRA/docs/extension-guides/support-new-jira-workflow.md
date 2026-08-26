# Support a New JIRA Workflow

## Goal

Add a new status flow or issue-type family for a different engagement with minimal code change.

## First choice: config, not code

Most workflow changes should be handled by:

- `issue_type_routes`
- `status_workflow.by_route`
- `status_workflow.by_issue_type`
- `required_field_validation.status_required_rules`
- `status_dwell_sla`
- `control_tower.active_delivery_status_*`
- `closed_status_keywords`

## Practical steps

1. Start from the closest preset in `config\presets\`
2. Update issue-type mapping in `issue_type_routes`
3. Add route-specific workflow states
4. Adjust active-delivery semantics for control tower
5. Add or refine required-field rules for key statuses
6. Validate with:
   - `jira_harness.py validate`
   - sample export profiling if available

## When code change is actually needed

Only change code when:

- route inference itself must change
- the workflow requires a new derived metric
- a downstream renderer assumes a fixed route set

If a code change is needed, keep the new behavior behind config keys and add characterization coverage.
