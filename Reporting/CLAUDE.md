# PI Enablement Lite — Claude Code Instructions

## Project context

Consulting program intelligence platform for the SW / BIOS ERP implementation.
Generates self-contained HTML reports, dashboards, and briefing documents from
SQLite data via Python scripts.  All HTML is opened locally from disk — no web
server.  Scripts live under `Reporting/`; the shared Python library is at
`shared/scripts/shared_lib.py`.

For GitHub publish scope, branch expectations, and local-vs-published boundaries,
see `AGENT_GITHUB_CONTEXT.md`.

---

## Frontend design direction

<pi_design_system>

### Aesthetic — "Enterprise Intelligence"

Base aesthetic: **SaaS Minimalist** — one accent color, generous spacing,
card-based layouts, strong hierarchy, nothing decorative that doesn't earn
its place.

Tailored for: data-forward enterprise reporting — darker chrome for navigation
clarity, confident typographic scale, signal-color discipline.

### Typography

**Always load DM Sans + DM Mono from Google Fonts:**
```html
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:ital,opsz,wght@0,9..40,300;0,9..40,400;0,9..40,500;0,9..40,600;0,9..40,700;0,9..40,800;1,9..40,400&family=DM+Mono:wght@300;400;500&display=swap" rel="stylesheet">
```

Font stacks:
- Body / UI: `"DM Sans", -apple-system, "Segoe UI", system-ui, sans-serif`
- Code / data values: `"DM Mono", "Cascadia Code", ui-monospace, monospace`

**Weight extremes, not middle weights:** 300/400 for body, 600/700 for labels
and card titles, 800 for display figures and headers.  Never use 500 as a
headline weight — it reads as timid.

**Size jumps must be decisive:** 3× minimum from body → display.  Use the
defined scale (`--pi-text-*` tokens), not arbitrary values.

**Never use:** Inter, Roboto, Arial, Open Sans, or bare `system-ui` as the
primary typeface.

### Color system

Single `--pi-brand-hue: 222` (deep blue-indigo) drives the entire palette via
OKLCH math.  **One accent color only** — no secondary accents, no competing
hue families.

```css
--pi-accent: oklch(0.520 0.205 var(--pi-brand-hue));  /* deep indigo-blue */
```

Signal colors (fixed hues — do not invent new signal colors):
- Success / green: hue 142
- Warning / amber: hue 68
- Danger / red:    hue 22

Chrome (header, sidebar) is **always dark** regardless of page light/dark mode.
Content area follows the OS theme preference.

**Never use:** purple gradients on white, arbitrary hex values outside the token
system, more than one accent hue.

### Design tokens

Import from `shared/scripts/shared_design.py` in every HTML generator:

```python
from shared_design import GOOGLE_FONTS_LINK, CSS_BASE, CSS_COMPONENTS, JS_COPY_CMD
from shared_design import cmd_block, health_dot, head_block
```

Token prefix: `--pi-*` for all design tokens, `--sp-N` for spacing.
Never hard-code color hex/rgb values inside HTML generators — always use tokens.

### Layout

- 4-pt spacing grid (`--sp-1` … `--sp-16`).
- Content areas: `--sp-5` / `--sp-6` padding.
- Cards: `border-radius: var(--pi-r-md)` (10px), `box-shadow: var(--pi-shadow-sm)`.
- Sidebar width: 220px fixed; header height: 52px fixed.
- Main content: scrollable, padding `--sp-5`.

### Motion

Page-load stagger via `.pi-animate` + `.pi-animate-N` classes (CSS only).
High-impact moments only: one orchestrated entrance, not scattered transitions.
Transition duration: `var(--pi-duration-fast)` (120ms) for hover states,
`var(--pi-duration-slow)` (350ms) for entrance animations.

### What to avoid

- Rounded corners > `--pi-r-lg` (16px) on data containers
- Drop shadows stronger than `--pi-shadow-md`
- Emojis as the primary icon system in header/nav (use them sparingly in section titles)
- Color gradients on text
- More than 3 font sizes on any single card
- Tables without proper `th` column headers
- Any inline style `color:` value that isn't a `--pi-*` token

</pi_design_system>

---

## HTML generation conventions

Every Python HTML generator must:

1. **Import shared_design** — do not inline the design token CSS.  Call
   `shared_design.head_block()` to build the `<head>` contents.

2. **Use semantic sections** — `<header>`, `<nav>`, `<main>`, `<section>`.

3. **Be self-contained** — all CSS and JS inline; no external requests except
   Google Fonts (which is always the font import link).

4. **Support light and dark themes** — use `--pi-*` tokens throughout; never
   hard-code light or dark colors.

5. **Include a `<title>`** with the page name.

6. **Write to `<module>/outputs/<filename>.html`** and keep a `_latest` copy
   (symlink or copy) for stable deep-links.

---

## Python script conventions

- CLI entry point: `main() -> int` returning an exit code.
- `--root <Reporting/>` for all scripts; resolved via `_find_root()`.
- `--dry-run` flag on any script that writes files.
- Upsert (not insert) to SQLite; idempotent across re-runs.
- Consumer CSVs use the token suffix pattern: `<name>_<token>.csv`.
- Logging: `print(f"[{script_name}] {message}", flush=True)`.
- Exit codes: 0 = success, 1 = error, 2 = actionable signal (e.g. drift detected).

---

## Manual overrides — protecting curated content from pipeline overwrites

**Rule: never commit files under `*/outputs/`. Commit sidecar override files instead.**

Pipeline scripts regenerate output files on every run. Any manual edits to an
output file will be silently overwritten. The correct pattern is a sidecar
`*_manual_overrides.json` (or `*_manual.json`) file that the pipeline script
reads *after* computing auto values, applying the manual values last so they win.

| Curated content | Sidecar to edit & commit | Script that reads it |
| --- | --- | --- |
| Intelligence headline, KPI cards, verdict scope | `exec_report/outputs/payloads/intelligence_manual_overrides.json` | `generate_structural_findings.py` |
| Manual findings (discovered patterns) | `exec_report/outputs/payloads/manual_findings.json` | `generate_structural_findings.py` |

**Workflow for Intelligence page changes:**

1. Edit `exec_report/outputs/payloads/intelligence_manual_overrides.json` with the
   curated `headline`, `kpi_context`, `verdict_scope`, or `key_things_to_know` values.
2. `git add` and `git commit` that file immediately.
3. Run `.\run_pipeline.ps1 -Run structural_findings` (or let the full pipeline run) —
   the overrides will be applied automatically.

**Never commit `intelligence_latest.json`** — it is gitignored and regenerated every run.

**Near-term releases in scope** (edit `NEAR_TERM_RELEASES` in `generate_structural_findings.py`
if the active release list changes):

```python
NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]
```

---

## Orchestrator

Config at `orchestrator/config/orchestrator_config.json` (current v2.4.0).
Step IDs are stable identifiers — never rename them.  `platform_hub` is always
the final step (order 20) and must remain enabled.

Run commands (from `Reporting/` in PowerShell):
```powershell
.\run_pipeline.ps1               # full run
.\run_pipeline.ps1 -DryRun       # preview
.\run_ccb.ps1                    # CCB CR brief pipeline
.\launch.ps1                     # interactive menu
```
