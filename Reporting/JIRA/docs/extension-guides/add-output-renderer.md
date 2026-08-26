# Add a New Output Renderer

## Goal

Create a new consumer output format without breaking the stable CSV/database contracts.

## Recommended approach

1. source from the database or consumer outputs, not ad hoc raw files
2. prefer artifact-manifest-backed discovery
3. keep renderer-specific options in config

## Practical steps

1. Decide whether the renderer should read:
   - SQLite tables directly
   - `outputs\consumer\` CSVs
2. Implement the renderer under `scripts\`
3. Add enablement/config under `outputs`
4. Write the renderer output path into the artifact manifest
5. If the workbook or downstream docs depend on it, update those references explicitly

## Example fit

- Power BI export package
- HTML summary pack
- ZIP handoff bundle
- team-specific workbook variant
