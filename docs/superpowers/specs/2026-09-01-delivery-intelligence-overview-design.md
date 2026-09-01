# Delivery Intelligence Overview — AI Upgrade & Layout Restructure

**Date:** 2026-09-01
**Status:** Draft — awaiting implementation plan
**Scope:** `generate_structural_findings.py`, `ai_models.json`, `app.html`, `intelligence_manual_overrides.json`

---

## Problem Statement

The Delivery Intelligence → Overview page has three compounding problems:

1. **Weak content.** The headline is manually maintained in an override file. KTK bullets and delivery_momentum use Haiku with prompts that produce status summaries ("71 features in UAT") rather than decision-driving insights. `kpi_context` subtext is hardcoded in the override file, never refreshes.

2. **Sections don't connect.** KTK, Delivery Insights, and Named Findings surface overlapping information (e.g., Sean Denihan's test load appears in all three) with no thread linking them and no explanation of why they're separate. Readers don't know which panel to act on.

3. **No exec / PMO hierarchy.** An executive sponsor and a delivery manager are forced to read the same wall of content with no visual separation of what's strategic vs. operational.

---

## Goals

- Surface the most pertinent, impactful information each day — not a static template
- AI decides what signals matter today, not hardcoded tile labels
- Every insight answers "what decision does this drive?" not just "what is the pattern?"
- Clear two-audience layout: exec gets a 60-second read above the fold; PMO gets depth below
- Near the Finish Line and Critical Items lead with business outcomes, not JIRA IDs
- Sections have distinct mandates so there is no redundancy

---

## Architecture Overview

### Current state

Three separate AI calls at pipeline time:
- `generate_release_narratives()` → Sonnet, per-release headline (20 words max)
- `generate_delivery_insights()` → Haiku, delivery_momentum + feature_highlights + critical_item_context
- `generate_ktk_insights()` → Haiku, 4-6 KTK bullets

Plus fully deterministic sections: findings, verdict, headline (template string), kpi_context (manually maintained).

### Target state

One comprehensive Sonnet synthesis call (`generate_intelligence_synthesis`) replaces all three. It receives the full program data context and returns a single coherent intelligence package. Haiku calls are retired. Release narrative headlines remain as a separate lightweight Haiku call (short, per-release, low value to consolidate).

**Why one call beats three:**
- Coherent output — KPI signals, KTK, and the executive brief reference the same reasoning pass and don't contradict each other
- AI can cross-reference patterns across releases before deciding what to emphasise
- Extended thinking is available on a single Sonnet call; not viable across three Haiku calls
- Cost is comparable: one Sonnet call at ~2500 input tokens vs. three Haiku calls with weaker output

---

## Phase 1: Backend — `generate_structural_findings.py`

### 1.1 New function: `generate_intelligence_synthesis()`

Replaces `generate_delivery_insights()` and `generate_ktk_insights()`. Called once per pipeline run after findings are computed.

**Model:** `claude-sonnet-4-6` via `ai_call("intelligence_synthesis", ...)` with `thinking={"type": "enabled", "budget_tokens": 4000}` passed as an override.

**Output schema** (returned as JSON from the AI):

```json
{
  "executive_brief": "3-5 sentence paragraph...",
  "headline": "One sharp sentence — the single most important thing to know right now.",
  "kpi_signals": [
    {
      "label": "Nov UAT Concentration",
      "value": "41%",
      "signal": "red",
      "context": "Sean Denihan owns 31 of 75 features — single point of failure at the release gate.",
      "related_finding": "auto-conc-2026.Nov",
      "delta": "+6% since last run"
    }
  ],
  "key_things_to_know": [
    {
      "severity": "critical",
      "text": "...",
      "related_finding": "auto-conc-2026.Nov"
    }
  ],
  "momentum_by_release": {
    "November 2026": {
      "trajectory_verdict": "AT RISK",
      "one_line_summary": "..."
    }
  },
  "feature_highlights": [
    {
      "key": "BDEV-41614",
      "summary": "Enable Canadian Bank Accounts for Receivables",
      "status": "UAT Testing",
      "release": "November 2026",
      "business_outcome": "Finance teams can process Canadian receipts directly in Oracle, eliminating the current manual reconciliation parallel run.",
      "blocker_warning": "Blocked by BDEV-XXXXX — [blocker summary]"
    }
  ],
  "critical_item_context": [
    {
      "key": "BDEV-52155",
      "type": "RAID",
      "summary": "DT Resource Constraint for Tax Team",
      "business_exposure": "France e-invoicing compliance cannot ship until tax team capacity is secured — Q4 Nov ships without EU regulatory coverage if unresolved before the August 24 SIT gate.",
      "blocks_count": 4
    }
  ]
}
```

**`kpi_signals` rules (enforced in the system prompt):**
- Always exactly 4 items
- AI freely selects which 4 metrics best characterise today's delivery state — not a fixed list
- Candidate dimensions the AI may draw from (illustrative, not exhaustive — AI may use any numeric signal present in its context): UAT/SIT concentration by person, features per stage per release, days to next milestone gate, open blocker count, stale decisions age, escalation count, week-over-week stage movement
- Signal color: `"red"` / `"amber"` / `"green"` — AI assigns based on severity
- `delta` field: populated if the value changed materially since the previous run; null otherwise

**`key_things_to_know` rules:**
- 3-5 items (not 4-6)
- 50-60 words per item (not 35 — gives room for the "so what")
- Every item must have a `related_finding` linking it to a Named Finding
- Focus on decision implications, not pattern description

### 1.2 System prompt design

The synthesis system prompt has four structural sections:

**Audience framing (opening):**
> You are writing a daily intelligence brief for a SW/BIOS ERP program. Two audiences read this: (1) an executive sponsor who has 60 seconds and needs to know whether to escalate; (2) a delivery manager who will take action today. The brief must be useful to both without asking either to read what is meant for the other.

**Anti-pattern rules:**
> Prohibited: restating counts that are already visible in the data ("71 features in UAT"), hedge language ("this may be a concern", "could potentially"), conclusions that apply to any program ("delivery momentum is important"), generic role labels without names ("the team", "stakeholders"). Every sentence must be specific to this program, these releases, these people.

**Few-shot examples (inline in prompt):**

*Weak KTK item:*
> "November 2026 has features concentrated with one assignee."

*Strong KTK item:*
> "Sean Denihan is the November release gate — 41% of UAT scope is on him and there is no buffer pipeline. If he slows down, the release date moves. Assess whether his queue can be redistributed before the UAT exit review."

*Weak business_outcome:*
> "Closes Oracle Cloud integration gap for Canadian receivables operations."

*Strong business_outcome:*
> "Finance teams can process Canadian bank receipts directly in Oracle, eliminating the manual reconciliation workaround that currently runs in parallel and creates month-end close risk."

**Output instruction:**
> Return ONLY valid JSON matching the schema exactly. No preamble, no markdown fences. For kpi_signals: choose the 4 metrics that best characterise today's delivery risk — these must not be the same 4 every day. For feature business_outcome: write for a VP who has never opened JIRA. For critical business_exposure: name the specific release and the specific business consequence.

### 1.3 Data context assembled for the synthesis call

All assembled into a single JSON object passed as the user message:

| Context key | Source | Notes |
|---|---|---|
| `findings` | Auto-generated findings array | Full finding objects including severity, title, metric, evidence |
| `release_picture` | `_funnel_by_release()` + `_qual_signals()` + `_pressure_by_release()` | Per-release: stage distribution, completion %, critical bugs open, CRs open, RAID escalated |
| `owner_concentration` | Concentration findings | Per-release: top assignee, share %, total features |
| `near_done_features` | `_near_done_features()` enriched | Add: first 300 chars of `extras_json->'$.description'` if present, open blocker count + keys |
| `critical_open_items` | `_critical_open_issues()` enriched | Add: first 300 chars of `extras_json->'$.description'` if present, downstream blocked count |
| `milestone_gates` | `_upcoming_milestone_gates()` (new) | Next 3 critical milestone dates with days-until |
| `delta_signals` | Previous run comparison | Week-over-week stage counts, any signal that moved materially |
| `previous_verdict` | Previous `intelligence_latest.json` | `overall_verdict` from last run, for directional framing |

### 1.4 New SQL helper functions

**`_open_blockers_for_issues(conn, issue_keys)`**

Queries `issue_link` for inward `Blocks` links against the given issue keys where the blocking issue is still open. Returns dict keyed by issue_key → list of `{key, summary, status}`. Used to populate `blocker_warning` on near-done features.

```sql
SELECT il.issue_key, il.target_issue_key_hint AS blocker_key,
       ic.summary AS blocker_summary, ic.status AS blocker_status
FROM issue_link il
JOIN issue_current ic
  ON ic.issue_key = il.target_issue_key_hint
  AND ic.client = il.client AND ic.account = il.account
WHERE il.issue_key IN (?)
  AND il.link_type = 'Blocks'
  AND il.link_direction = 'inward'
  AND ic.status NOT IN ('Done', 'Done / Change Implemented', 'Closed', 'Resolved', 'Rejected')
  AND il.client = 'SW' AND il.account = 'BIOS'
```

**`_downstream_blocked_by_issues(conn, issue_keys)`**

Queries `issue_link` for outward `Blocks` links from the given issue keys where the blocked target is still open. Returns dict keyed by issue_key → count of open blocked issues. Used to populate `blocks_count` on critical items.

```sql
SELECT il.issue_key, COUNT(*) AS blocks_count
FROM issue_link il
JOIN issue_current ic
  ON ic.issue_key = il.target_issue_key_hint
  AND ic.client = il.client AND ic.account = il.account
WHERE il.issue_key IN (?)
  AND il.link_type = 'Blocks'
  AND il.link_direction = 'outward'
  AND ic.status NOT IN ('Done', 'Done / Change Implemented', 'Closed', 'Resolved', 'Rejected')
  AND il.client = 'SW' AND il.account = 'BIOS'
GROUP BY il.issue_key
```

**`_upcoming_milestone_gates(conn)`**

Queries `ss_ipp_row_current` for the next 3 milestone rows with a planned finish date in the future, filtered to near-term releases, ordered by planned date ascending. Returns list of `{release, milestone_name, planned_date, days_until}`.

```sql
SELECT rm.ipp_release AS release,
       sr.row_label   AS milestone_name,
       sr.planned_finish AS planned_date,
       CAST(julianday(sr.planned_finish) - julianday('now') AS INTEGER) AS days_until
FROM ss_ipp_row_current sr
JOIN release_mapping rm ON rm.ipp_release = sr.ipp_release
WHERE sr.row_type = 'milestone'
  AND sr.planned_finish >= date('now')
  AND rm.ipp_release IN (NEAR_TERM_RELEASES)
ORDER BY sr.planned_finish ASC
LIMIT 3
```

If `ss_ipp_row_current` has no `row_type` column or milestone rows cannot be identified, this function returns an empty list and is omitted from the context (non-fatal).

**`_delta_signals(root)`**

Loads the existing `intelligence_latest.json` (if it exists) and compares stage distribution and KPI values against the freshly computed values. Returns a dict of signals that changed materially (>5% movement). Used to populate `delta` on `kpi_signals` and to pass `previous_verdict` to the AI.

If `intelligence_latest.json` does not exist (first run), returns an empty dict and `previous_verdict = None` — no delta chips are shown and the AI is not given a comparison.

### 1.5 Output validation and retry

After the AI call, validate the response against required schema keys before accepting it:

- Required top-level keys: `executive_brief`, `headline`, `kpi_signals`, `key_things_to_know`, `momentum_by_release`, `feature_highlights`, `critical_item_context`
- `kpi_signals` must have exactly 4 items, each with `label`, `value`, `signal`, `context`
- `key_things_to_know` must have 3-5 items, each with `severity` and `text` and `related_finding`
- `signal` values must be one of `red`, `amber`, `green`

If validation fails: retry once with the validation errors appended to the user message. If the retry also fails: log the error and fall back to the deterministic path for the failed sections only (not the entire call).

### 1.6 Auto-compute `kpi_context` removal

The four `kpi_context` fields in `intelligence_manual_overrides.json` are retired. The KPI strip is now driven by AI-curated `kpi_signals`. The override file's `kpi_context` key is ignored if present (backward-compatible read, but no longer written).

### 1.7 Manual override compatibility

`intelligence_manual_overrides.json` gains an `executive_brief` key. Override logic (applied after AI generation):

```
if override.executive_brief exists → use it (replaces AI output)
if override.headline exists → use it (replaces AI output)
if override.key_things_to_know exists → use it (replaces AI output)
```

`kpi_signals` is not overridable at the individual signal level (the AI selects them); a future `kpi_signals_override` array can be added if needed.

---

## Phase 2: `ai_models.json`

Add task entry:

```json
"intelligence_synthesis": {
  "model": "claude-sonnet-4-6",
  "max_tokens": 4000,
  "description": "Daily intelligence synthesis: executive brief, AI-curated KPI signals, KTK, momentum, feature highlights, critical items"
}
```

Remove `ktk_insights` and `delivery_insights` entries entirely (the new task name `intelligence_synthesis` is the replacement; no need to keep retired names in config).

---

## Phase 3: Frontend — `app.html`

### 3.1 Two-zone layout

The `loadIntelligence()` function is restructured into two rendering passes:

**Zone 1 — Executive Brief** (rendered first, above the fold)

```
┌─ verdict badge ─────────────────────────────────────────────┐
│  AT RISK — November 2026, Q4 Nov 2026    Generated by Claude │
│                                                              │
│  [executive_brief — 3-5 sentences]          [Copy brief □]  │
├──────────────────────────────────────────────────────────────┤
│ ● CRITICAL  [ktk text — 50-60 words]              → finding  │
│ ● CRITICAL  [ktk text]                            → finding  │
│ ● WARNING   [ktk text]                            → finding  │
│                                            + N more patterns │
├──────────┬──────────┬──────────┬───────────────────────────-┤
│ [label]  │ [label]  │ [label]  │ [label]   ← AI-selected    │
│ [value]  │ [value]  │ [value]  │ [value]                    │
│ [delta]  │          │ [delta]  │                            │
│ [context]│ [context]│ [context]│ [context]                  │
└──────────┴──────────┴──────────┴────────────────────────────┘
```

**Zone 2 — PMO Detail** (below the fold, under a visible section divider)

Sections in order:
1. **Release Status** — per-release card using `momentum_by_release`: status chip (AT RISK / WATCH / ON TRACK), one-line summary, key ask. Replaces the `delivery_momentum` paragraph.
2. **Near the Finish Line** — outcome-led cards (see 3.3)
3. **Critical Items** — exposure-led cards (see 3.3)
4. **Delivery Overview** — Pipeline Funnel + Test Load charts (existing, no structural change)
5. **Named Findings preview** — top 4, with KTK link indicator on rows that have a `related_finding` match

### 3.2 AI-curated KPI tiles

Tiles are rendered from `intel.kpi_signals` (array), not hardcoded HTML. Each tile:

```js
kpi_signals.forEach(sig => {
  // label from sig.label (AI-chosen)
  // value from sig.value
  // border color from sig.signal → var(--red) / var(--amber) / var(--green)
  // delta chip: if sig.delta → small ↑/↓ chip with delta text
  // context from sig.context (AI-written, replaces kpi_context)
  // onclick: if sig.related_finding → jumpToFindingById(sig.related_finding)
})
```

Delta chip renders as a small `<span>` adjacent to the value when `sig.delta` is non-null. Color is driven by `sig.signal` (not raw arrow direction): `red`/`amber` signal → amber chip (worsening); `green` signal → green chip (improving). Arrow direction (`↑`/`↓`) reflects whether the numeric value increased or decreased. This handles both risk metrics (higher = worse) and progress metrics (higher = better) without the frontend needing metric semantics. No delta chip if `sig.delta` is null.

### 3.3 Outcome-led cards for Near the Finish Line and Critical Items

**Near the Finish Line card layout:**

```
┌────────────────────────────────────────────────────────────┐
│ [business_outcome — 1-2 sentences, prominent]              │
│                                                            │
│ If blocker_warning set:                                    │
│ ⚠ Blocked by BDEV-XXXXX — [blocker summary]               │
│                                                            │
│ BDEV-41614  ·  November 2026  ·  UAT Testing              │
└────────────────────────────────────────────────────────────┘
```

- `business_outcome` is the headline — large, readable
- JIRA key + release + status rendered as small secondary metadata row
- If `blocker_warning` is non-null: amber warning strip with blocker key and summary
- `feat-highlight-title` (current: shows JIRA summary) replaced with `business_outcome`
- JIRA key demoted to the meta row alongside release and status

**Critical Items card layout:**

```
┌────────────────────────────────────────────────────────────┐
│ [business_exposure — 1-2 sentences, prominent]             │
│                                                            │
│ If blocks_count > 0:                                       │
│ Blocking N open items downstream                           │
│                                                            │
│ BDEV-52155  ·  RAID  ·  Q4 Nov 2026                       │
└────────────────────────────────────────────────────────────┘
```

- `business_exposure` is the headline
- `blocks_count` rendered as a small chip: `Blocking 4 items ↓` in red if > 2, amber if 1-2
- JIRA key + type + release as secondary metadata

### 3.4 KTK display changes

- Show top 3 by default (not all 5-6)
- "+ N more patterns" expand link reveals the rest inline (no tab switch)
- Each row that has a `related_finding` renders a `→` arrow that calls `jumpToFindingById()`
- KTK panel header updated: subtitle becomes *"Cross-release patterns — what decisions these drive"*

### 3.5 Copy brief button

Positioned top-right of the executive brief block. On click: copies `intel.executive_brief` plain text to clipboard via `navigator.clipboard.writeText()`. Button label: `Copy` → `Copied ✓` for 2 seconds, then resets.

### 3.6 Zone 2 section divider

A visible horizontal rule with label between Zone 1 and Zone 2:

```html
<div class="intel-zone-divider">
  <span class="intel-zone-label">Operational detail — for delivery teams</span>
</div>
```

Styled per design system: thin border, muted label text, full width.

### 3.7 Named Findings — KTK link indicator

Finding preview rows that have a `related_finding` match in `key_things_to_know` show a small `◈ Pattern` chip on the row. Clicking the chip scrolls back to the KTK panel and highlights the matching item briefly.

---

## Phase 4: `intelligence_manual_overrides.json`

Schema after this change:

```json
{
  "_doc": "...",
  "_last_updated": "YYYY-MM-DD",

  "executive_brief": null,
  "headline": null,
  "verdict_scope": null,
  "key_things_to_know": null
}
```

- `kpi_context` key removed (AI-curated `kpi_signals` replaces it)
- `executive_brief` added as new overridable field
- All fields default to `null` (no override); set a string/array to activate the override
- Existing non-null `headline` and `verdict_scope` values preserved on first migration

---

## Fallback behaviour

If `generate_intelligence_synthesis()` fails (AI unavailable, both attempts fail validation):

- `executive_brief` → omitted from output (Zone 1 shows headline only)
- `kpi_signals` → deterministic fallback: 4 fixed tiles (escalations, open decisions, sig_gaps, nov_uat_load) using auto-computed subtext from data — same as current behaviour minus the manual override text
- `key_things_to_know` → deterministic fallback: top 4 finding titles as info bullets (current behaviour)
- `momentum_by_release` → omitted (Release Status section in Zone 2 is hidden)
- `feature_highlights` / `critical_item_context` → deterministic fallback from SQL queries, without `business_outcome` / `business_exposure` (current behaviour)

The page renders in all cases; AI-enhanced sections degrade gracefully to their deterministic equivalents.

---

## Testing approach

- Unit test `generate_intelligence_synthesis()` with a mock `ai_call` returning valid and invalid JSON — verify validation passes, retry fires on first failure, fallback activates on second failure
- Unit test `_open_blockers_for_issues()` and `_downstream_blocked_by_issues()` against the live DB with known issue keys
- Unit test `_delta_signals()` with two fixture JSON files (previous + current) — verify delta detection
- Manual pipeline run with `--dry-run` flag to inspect the assembled context before AI call
- Frontend: load the page with a fixture `intelligence_latest.json` containing all new fields; verify two-zone layout, delta chips, blocker warnings, outcome-led cards, copy button

---

## Files changed

| File | Type of change |
|---|---|
| `exec_report/scripts/generate_structural_findings.py` | Replace 3 AI calls with `generate_intelligence_synthesis()`; add 4 new SQL helpers; add output validation + retry; add delta context assembly |
| `shared/config/ai_models.json` | Add `intelligence_synthesis`; retire `ktk_insights`, `delivery_insights` |
| `platform_server/app.html` | Two-zone layout; AI-curated KPI tiles; outcome-led cards; KTK expand; copy button; zone divider; KTK↔finding link indicators |
| `exec_report/outputs/payloads/intelligence_manual_overrides.json` | Add `executive_brief` key; remove `kpi_context` key |

---

## Out of scope

- Changes to the Findings tab or Actions tab rendering
- Changes to the release_card_headline AI call (per-release, Haiku — low value to consolidate)
- Changes to any other pipeline script
- New JIRA API extraction for issue descriptions (use what is already in the DB)
