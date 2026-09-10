# Weekly Executive Slide Generator — Design Spec

**Date:** 2026-09-09  
**Status:** Draft — Pending User Review  
**Author:** Claude Code  

---

## Overview

A Friday-cadence pipeline that reads six delivery intelligence data sources, synthesizes a week-in-review narrative via two-pass Opus synthesis, and emits two artifacts:
- A native PowerPoint (`.pptx`) for direct stakeholder distribution
- An HTML render for platform embed / browser preview

Output is two or more slides:
1. **Program Headlines** — cross-all-active-releases, executive summary
2. **Deep-dive per active release** — one slide per release enabled in `health_report_config.json` (e.g., NOAM Coil / November 2026, Nov Q4)

The "week" is the **5 preceding business days** relative to the run date (default: Friday). Business days are Mon–Fri; holiday exclusion is out of scope for v1.

---

## Slide Anatomy

Each slide has four zones matching the attached corporate aesthetic:

```
┌─────────────────────────────────────────────────────────────┐
│  HEADER: "BIOS | Program Headlines"              navy bg    │
│  SUBHEADER: one-sentence punchline                          │
├───────────────────────────┬─────────────────────────────────┤
│  PROGRESS                 │  KEY WATCH AREAS                │
│  (green header)           │  (orange header)                │
│  • Bold lead-in: detail   │  • Bold lead-in: detail         │
│  • 4–5 bullets            │  • 3–4 bullets                  │
│  Feature/delivery gains,  │  Open critical RAIDs/CRs,       │
│  test milestones, scope   │  defect trends, atypical        │
│  changes, key starts/ends │  patterns, major changes        │
├───────────────────────────┴─────────────────────────────────┤
│  FOCUS AREAS (slate-blue band)                              │
│  • Near-term commitments and how they're being delivered    │
│  • 2–3 bullets                                              │
├─────────────────────────────────────────────────────────────┤
│  Week of Mon DD – Fri DD, YYYY          [slide N of N]      │
└─────────────────────────────────────────────────────────────┘
```

### Color Palette (extracted from reference slides)

| Zone | Background | Text |
|------|-----------|------|
| Header bar | `#1F3648` (dark navy) | White |
| Progress header chip | `#548135` (forest green) | White |
| Progress body | White | Dark charcoal |
| Watch Areas header chip | `#C55A11` (burnt orange) | White |
| Watch Areas body | White | Dark charcoal |
| Focus Areas band | `#4472C4` (slate blue) | White |

Bold lead-in text uses the same color as its section header chip (green/orange/white respectively).

### PPTX Dimensions
- Widescreen 13.33" × 7.5" (standard 16:9)
- Fonts: **Calibri** for PPTX (matches the reference slides' PowerPoint origin); DM Sans used only in the HTML render

### HTML Render
The HTML renderer follows CLAUDE.md conventions: imports `shared_design.py` tokens, uses DM Sans + DM Mono, f-strings for templating (no Jinja2 — not in the project's dependency set), self-contained inline CSS/JS. Fixed 1280×720px viewport with `@media print` support for PDF export.

---

## Data Sources

The assembly layer pulls from **nine sources** and reduces them to a compact analyst bundle (never raw CSV rows). The bundle is the sole input to Opus — keeps token footprint controlled.

| # | Source | Table / File | What's extracted |
|---|--------|-------------|-----------------|
| 1 | Feature activity | `ss_ipp_row_change` (DB) | `status`, `percent_complete`, `flags` field changes in last 5 biz days, grouped by release and `team_responsible`; scope decisions (deliberate deferrals, cuts) flagged separately |
| 2 | Release qualification | `qualification_history` (DB) | IPP vs JIRA delta trend over last 5 biz days; signals that worsened or improved; `ipp_at_risk` flag changes; **delta direction** (improving vs. deteriorating, and rate of change); **cross-join** IPP completion % against open defect counts per release to surface premature-completion risk |
| 3 | Release pressure | `cs_jira_release_pressure_sw_bios_bios_ipp.csv` | Open/blocked/at-risk feature counts per release; **cross-release items** flagged (`non_canonical_fix_versions`) for Headlines cross-dependency context |
| 4 | Defect analytics | `defect_analytics.py` outputs (DB query) | P1/P2 open count, defect categories (device/printer/perf/data), **week-over-week velocity** (count change vs. 5 biz days prior), category concentration |
| 5 | Critical RAIDs / CRs | JIRA CCB `responses/` dir (`*_record.json` with `recommended_posture: ESCALATE_TO_CCB`) | Title, `blocking_fact`, `recommended_decision`, `cr_owner`; **last-activity date** to distinguish freshly escalated vs. long-standing items |
| 6 | Meeting minutes | `meeting_minutes` DB table | `ai_extract` from last 14 calendar days; filter rows where `topic_category` is not `'PMO Operations'` and not `'Administrative'`; include direct stakeholder language where present; **meeting date** included so reconciliation can determine before/after relative to feature changes |
| 7 | Scope churn | `cs_jira_fix_version_advisory_sw_bios_bios_ipp.csv` | Features that slipped between fix versions (`slipped_in`), multi-release assignments, unlinked items — invisible in IPP; distinguish expected retro/cleanup churn from anomalous mid-UAT scope additions |
| 8 | Release restructuring | `release_drift_warnings.json` (release sentinel) | Fix version renames/shifts meeting the **materiality threshold** (see below) |
| 9 | Prior week slide | `outputs/prior_week_slide.json` | Last week's generated slide JSON (if exists); used to close open loops and ensure narrative continuity |

**Business-day utility:** A `_biz_days(as_of: date, n: int) -> list[date]` helper returns the N most recent business days (Mon–Fri) ending on or before `as_of`. Used for all window queries.

### Materiality Threshold — Fix Version Shifts (Source 8)

A fix version change is only surfaced if it represents a **material program restructuring**, not a label correction. The threshold:

- **Surface**: release month or quarter changes (e.g., `2026.Oct` → `2026.Nov`, `2026.Q3.Aug` → `2026.Q4.Nov`)
- **Suppress**: cosmetic renames, capitalization/formatting fixes, label cleanup (e.g., `2026.NOAMCoil` → `2026.Nov.NOAMCoil`)

Implemented by comparing the resolved calendar month+quarter of the before/after fix_version values via `release_normalizer`. Only shifts where month or quarter changes are passed to the analyst bundle.

---

## Pipeline Architecture

```
generate_exec_slides.py  (entry point)
│
├─ [GUARD] pipeline_readiness_check()   # verify qualification_history.run_date == today
├─ [GATE]  friday self-gate or --force  # exit 0 silently if not Friday and no --force
│
├─ assemble_slide_context.py
│   ├─ _biz_days()                      # compute 5-biz-day window
│   ├─ query_feature_activity()         # ss_ipp_row_change + scope decisions
│   ├─ query_qualification()            # qualification_history diff + cross-join vs. defects
│   ├─ query_release_pressure()         # cs_jira_release_pressure + cross-release items
│   ├─ query_defects()                  # defect analytics + week-over-week velocity
│   ├─ query_raids_crs()                # JIRA CCB outputs + last-activity date tagging
│   ├─ query_meeting_minutes()          # meeting_minutes DB (non-PMO) + meeting dates
│   ├─ query_scope_churn()              # cs_jira_fix_version_advisory CSV
│   ├─ query_release_restructuring()    # release_drift_warnings.json (material only)
│   └─ load_prior_week()               # outputs/prior_week_slide.json (if exists)
│
├─ ai_client.call(task="exec_slide_synthesis_brief", ...)   # Pass 1: DECK-LEVEL brief
│
├─ for each slide scope:
│   └─ ai_client.call(task="exec_slide_synthesis_json", ...)  # Pass 2: per-slide JSON
│
├─ apply_overrides()                    # merge exec_slide_overrides.json (if exists)
├─ save outputs/prior_week_slide.json   # persist this week's JSON for next week's context
├─ slide_renderer_pptx.py              # python-pptx → .pptx
└─ slide_renderer_html.py              # f-string HTML → .html
```

### Pipeline Readiness Guard

Before any data assembly, `generate_exec_slides.py` checks that the orchestrator data pipeline has already run today: verifies `MAX(run_date)` in `qualification_history` equals today's date. If not, exits 1 with: `[exec_slides] Pipeline data is stale (last run: {date}). Run the full pipeline first or use --force to override.` The `--force` flag bypasses the guard for manual runs mid-week.

### Pass 1 — Deck-Level Analyst Brief (one call for the entire deck)

Pass 1 runs **once** across the full data bundle for all active releases. This ensures cross-slide coherence — the Headlines slide and the NOAM Coil deep-dive tell a progressive story, not independent summaries.

**Task:** `exec_slide_synthesis_brief` → `claude-opus-4-8`, max_tokens 2500

**System prompt purpose:** Senior program delivery analyst writing an internal briefing note for an executive communications writer. This is reasoning and analysis — it will never be shown to stakeholders.

**System prompt key instructions:**

*Temporal reconciliation — meeting signals vs. current data:*
Each meeting signal must be classified against the 5-biz-day data window before being used. The meeting date is provided; use it to determine whether the signal is before or after the data evidence.
- **Superseded**: meeting flagged a concern AND data shows resolution after the meeting date → do not surface in Watch Areas; evaluate whether the resolution is notable enough for Progress.
- **Corroborated**: meeting flagged a concern AND data confirms it is still active → strong dual-source signal; use both in the brief.
- **Unverified**: meeting flagged a concern AND no data movement either way → weaker signal; note as stakeholder-reported but do not state as confirmed fact.
- **Meeting-ahead-of-data**: meeting reported a completion but data hasn't caught up (likely entry lag) → treat as probable Progress signal, framed carefully ("confirmed via leadership alignment, data entry pending").
- **Forward-looking**: meeting flagged a future risk not yet reflected in data → candidate for Focus Areas only.
Do not surface the classification labels in the brief — use them to govern how you frame each claim.

*RAID and defect freshness:*
- A RAID that has been open and unchanged for >10 business days is long-standing background context, not a "this week" watch area. Only surface it if: (a) it was newly escalated or status-changed this week, (b) this week's data directly implicates it (e.g., defect surge aligns with the RAID's stated risk), or (c) a meeting referenced it this week.
- For defects: "high count" is only a watch area if the count materially increased week-over-week. Stable-but-elevated defect counts are context, not signal.

*Data-vs-data conflicts:*
Where IPP shows a feature complete but open P1/P2 defects exist against it in JIRA, reason through whether completion is premature. Do not surface the raw numbers — state the narrative conclusion (e.g., "declared complete in planning but active defects suggest the feature is not yet business-ready"). This informs how Progress and Watch Areas are framed without creating confusion for the reader.

*Prior week open loops:*
If prior week slide JSON is provided, explicitly address each Watch Area and Focus Area item from last week: did it resolve (→ may become this week's Progress), progress (→ update the narrative), or remain open (→ carry forward with updated context)? The deck should feel like a continuing story, not a fresh start each week.

*Scope decisions as valid Progress:*
Deliberate scope decisions — features deferred, capabilities cut or phased to protect a go-live date — are program progress, not failures. Frame them as active steering: "Leadership took a scope decision to protect the [date] go-live by deferring [capability] to a subsequent release." These belong in Progress if they happened this week.

*Cross-release interdependencies (Headlines layer only):*
Identify items from `non_canonical_fix_versions` or scope churn that create downstream risk across releases (e.g., an October issue that could pull scope into November). Surface in the Headlines Layer brief.

*Causal chain identification:*
Identify causal chains where visible (e.g., "defect surge correlates with this week's UAT site visit — suggests test execution uncovered latent issues rather than new development failures"). These make the narrative analytically credible, not just descriptive.

*Absence signals:*
Note risks mentioned in meeting minutes that have no corresponding RAID, and features with active defects but no escalation. These are gaps that inform framing but are not stated on the slide.

*Thin data handling:*
If the data bundle is sparse (few changes, limited meeting content, no new RAID activity), say so explicitly in the brief. Flag which sections may need to be held to fewer bullets this week rather than generating filler.

*Confidence tagging:*
Tag each material claim: `[DATA]` for quantified signals, `[MEETING]` for stakeholder-reported sentiment, `[INFERRED]` for reasonable conclusions not directly stated. Pass 2 will use these to frame language appropriately.

*Structure:*
Two explicit sections: `## Headlines Layer` (program-wide narrative) and `## [Release Name] Layer` per release (deeper on features, defect categories, workstream attribution). Pass 2 carves these separately.

**Output:** Free-text analyst brief (~800–1400 words). Internal reasoning only — never shown to stakeholders.

---

### Pass 2 — Per-Slide JSON (one call per slide)

**Task:** `exec_slide_synthesis_json` → `claude-opus-4-8`, max_tokens 1200

**Input:** The full Pass 1 brief + slide scope instruction (which layer to use, slide title, week dates).

**System prompt purpose:** Executive communications writer translating an analyst brief into slide content for VP-level program leadership and senior stakeholders. The audience has strategic visibility into the program but is not tracking delivery-level details day-to-day.

**System prompt key rules:**

*Audience and tone:*
- Write for VP-level program leadership and senior program stakeholders — not delivery PMs or PMO staff.
- No JIRA ticket IDs, field names, fix version identifiers, or system terminology. Translate everything to business language (not "2026.Nov fix version delta" — "the November release scope").
- Where meeting minutes contain direct stakeholder language that is more credible than paraphrase, use it (attributed if appropriate: "business stakeholders indicated...").

*Subheader formula:* Must contain all four elements: `[quantified or characterised status] + [trajectory or trend] + [organizational response or stakes] ≤ 180 chars`. Example: "NOAM Coil UAT is at 60% entering week three — behind pace — and cross-program resources have been redirected to close the gap before the Oct 30 blackout."

*Progress section (2–5 bullets — data-driven floor):*
- Each bullet = `bold_lead` (≤6 words, title-case) + `body` (1–2 sentences).
- **Do not pad to reach 4–5 bullets.** If the data supports only 2–3 strong, specific bullets this week, produce 2–3. Filler bullets that lack specific data grounding are worse than a shorter section.
- **Mandatory "so what"**: every body must answer what this enables, unblocks, or delivers for the program. "X completed" with no context is prohibited.
- Must include at least one feature-level insight (specific capability or functionality, not just release-level).
- **Scope decisions are valid Progress bullets** when they happened this week — frame as active program steering, not setbacks (e.g., "Leadership phased [capability] to a future release to protect the Nov 3 go-live date").
- `[MEETING]`-only claims may appear but must be framed as "stakeholder-reported" or "confirmed via leadership alignment."
- Bias toward delivery momentum and business outcomes — what moved forward and why it matters.

*Key Watch Areas (2–4 bullets — freshness gated):*
- Cannot reference anything marked complete in Progress — no contradictions across sections.
- Must name the specific **functionality** affected, not just the category. ("Print label formatting defects affecting Kankakee coil labeling workflows" not "printer defects.")
- **Only surface RAIDs that are fresh this week** (newly escalated, status-changed, or directly implicated by this week's data). Long-standing open RAIDs with no movement this week are background context, not watch areas.
- **Only surface defect counts as a watch area if week-over-week velocity is material** (significant increase). Stable-but-elevated counts are not a watch area.
- Must derive from RAIDs/CRs, defect velocity signals, scope churn anomalies, or meeting-minutes stakeholder concerns that survived temporal reconciliation.
- `[DATA]`-confirmed signals stated with specificity; `[MEETING]`-only signals framed as stakeholder concerns.
- Material fix version shifts (if present) surface here as program restructuring context.

*Focus Areas (2–3 bullets):*
- Forward-looking only. Time-bound where possible ("through [date]", "by [milestone]").
- State how the action is being delivered, not just what it is.
- No hygiene items (scheduling meetings, updating trackers) — only delivery-consequential commitments.

**Output:**
```json
{
  "slide_title": "BIOS | Program Headlines",
  "subheader": "...",
  "progress": [
    { "bold_lead": "UAT Entry Cleared", "body": "..." },
    ...
  ],
  "watch_areas": [
    { "bold_lead": "Device Defect Surge", "body": "..." },
    ...
  ],
  "focus_areas": [
    { "body": "..." },
    ...
  ]
}
```

---

## Dynamic Release Slide Discovery

On each run, `generate_exec_slides.py`:

1. Uses `NEAR_TERM_RELEASES` from `generate_structural_findings.py` as the canonical active release list (currently `["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]`). This is the same list that drives the exec_report pipeline — single source of truth.
2. For each release, resolves the JIRA fix_version via `release_normalizer` (e.g., "November 2026" → "2026.Nov").
3. Assembles a **combined analyst bundle** — all 8 data sources pulled for all active releases together, structured with a `headline_context` section (cross-program) and one `release_context` section per release. This single bundle feeds Pass 1.
4. Pass 1 produces a deck-level brief with explicit `## Headlines Layer` and `## [Release Name] Layer` sections.
5. Pass 2 runs once per slide, instructed which layer of the brief to draw from. Headlines slide = Headlines Layer only. Deep-dive slide = both layers (Headlines for framing, Release layer for specifics).
6. Slides are ordered: Program Headlines first, then releases by proximity to go-live (nearest first).

**Elaboration difference between slide types:** The Pass 2 prompt for deep-dive slides explicitly instructs the model to go further — feature-level specifics (named capabilities, not just release totals), defect category breakdowns by affected workflow, workstream attribution. The Headlines slide stays at the program-momentum level.

---

## File Layout

```
Reporting/exec_slides/
  scripts/
    generate_exec_slides.py         # entry point; --as-of YYYY-MM-DD, --force flags
    assemble_slide_context.py       # 9-source data assembly → combined analyst bundle
    slide_renderer_pptx.py          # python-pptx rendering
    slide_renderer_html.py          # f-string HTML rendering
    _biz_days.py                    # business-day utility
  exec_slide_overrides.json         # committed; editorial overrides applied before render
  outputs/                          # gitignored
    bios_exec_update_YYYY-MM-DD.pptx
    bios_exec_update_YYYY-MM-DD.html
    prior_week_slide.json           # persisted each run; feeds next week's Pass 1
```

---

## AI Model Config Changes

Add two new tasks to `Reporting/shared/config/ai_models.json`:

```json
"exec_slide_synthesis_brief": {
  "model": "claude-opus-4-8",
  "max_tokens": 2000,
  "description": "Pass 1: analyst brief synthesizing 5-biz-day delivery data into coherent narrative"
},
"exec_slide_synthesis_json": {
  "model": "claude-opus-4-8",
  "max_tokens": 1200,
  "description": "Pass 2: executive slide JSON from analyst brief — Progress / Watch / Focus structure"
}
```

Both added to `opus_allowlist`.

---

## Orchestrator Integration

New step in `orchestrator_config.json` (step 21, after platform_hub step 20 — platform_hub must remain last, so this step runs before it):

```json
{
  "step": 19,
  "name": "Weekly Executive Slides",
  "script": "exec_slides/scripts/generate_exec_slides.py",
  "enabled": true,
  "description": "Generates PPTX + HTML executive update from delivery intelligence (self-gates to Fridays)"
}
```

The orchestrator has no day-of-week gate. `generate_exec_slides.py` self-gates: if `datetime.today().weekday() != 4` (not Friday) and `--force` is not passed, it exits 0 immediately with a log line. This keeps the orchestrator step always-enabled but silently no-ops on non-Friday runs.

---

## HTML Render

Mirrors the PPTX layout in CSS. Follows all CLAUDE.md conventions:

- Imports `shared_design.py` (`CSS_BASE`, `CSS_COMPONENTS`, `head_block`) — no inline design token duplication
- DM Sans + DM Mono fonts (HTML only; PPTX uses Calibri)
- f-strings for templating — no Jinja2 dependency
- Fixed 1280×720px viewport (16:9 proportion), flexbox two-column body + bottom band
- Slide-specific colors (`#1F3648`, `#548135`, `#C55A11`, `#4472C4`) defined as local CSS vars, not embedded hex
- `@media print` for PDF export at landscape orientation
- Self-contained: all CSS/JS inline; only external request is Google Fonts

---

## Dependency

New Python dependency: `python-pptx>=1.0.2`. Added to `Reporting/requirements.txt` with a comment linking it to this pipeline.

---

## Editorial Overrides

`exec_slides/exec_slide_overrides.json` is committed to source control and applied after Pass 2, before rendering. Follows the same pattern as `intelligence_manual_overrides.json`. Structure:

```json
{
  "slides": {
    "BIOS | Program Headlines": {
      "subheader": "Override subheader text here",
      "progress": {
        "0": { "bold_lead": "Override lead", "body": "Override body" }
      },
      "watch_areas": {
        "1": { "body": "Override this watch area bullet body only" }
      }
    }
  }
}
```

Any key present in the override wins over the AI-generated value. Absent keys are left as generated. The file ships empty (`{"slides": {}}`) and is only populated when editorial correction is needed before distribution. **Never commit AI-generated output** — only human editorial corrections belong here.

---

## Error Handling & Degradation

| Failure | Behavior |
|---------|---------|
| `qualification_history` run_date is stale | Exit 1 with date mismatch message (unless `--force`) |
| AI unavailable (`AIUnavailableError`) | Exit 1 with clear message; no partial output written |
| A data source returns empty | Source omitted from bundle; warning logged; synthesis continues |
| `prior_week_slide.json` missing | Synthesis proceeds without prior context; logged as first-run |
| JSON parse failure on Pass 2 | Retry once with stricter JSON instruction; if still fails, exit 1 |
| No active releases found | Generate Headlines slide only; log warning |
| Pass 1 brief flags thin data | Pass 2 proceeds; bullet count may be below 4 (spec allows 2 minimum) |

---

## Out of Scope (v1)

- Holiday calendar awareness (business days = Mon–Fri only)
- Automated email distribution
- Slide deck cover / title page
- Multiple language variants

---

## V2 Backlog

- **Focus Areas milestone anchoring** — anchor Focus Areas bullets to specific known upcoming events (CCB date, UAT milestone, go-live blackout) using go-live dates from `qualification_history`
- **Defect-to-feature join** — join defect data to JIRA feature/story for Watch Areas bullet specificity beyond category level
- **Confidence output flag** — add a `_meta.review_recommended: true` field to the output JSON when Pass 1 brief flagged thin data, so the operator knows to review carefully before sending
