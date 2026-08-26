# Add a New Persona

## Current persona surface

Persona-oriented behavior currently lives primarily in:

- `control_tower` scoring and focus logic
- `insight_workbench.py`
- consumer output selection and packaging

## Recommended approach

1. define the persona objective first
2. decide whether it needs:
   - a new scoring lens
   - a new export package
   - a new workbook tab
3. add config-driven weights or enablement before adding code branches

## Practical steps

1. Add persona config under `outputs` or a new persona-focused config block
2. Extend `insight_workbench.py` only where the persona truly needs a distinct export or prompt package
3. Prefer reuse of existing route, SLA, volatility, and relationship signals
4. Add a consumer output or queue only when the persona cannot be served by an existing one
5. Document the new persona in config reference and onboarding docs
