# Hot Topics Generation — Design Spec
**Date:** 2026-09-24  
**Status:** Awaiting user review  
**Deliverable:** BIOS Weekly Update | Key Things to Know — native platform capability

---

## 1. Purpose

Generate the weekly BIOS Hot Topics HTML email digest as an on-demand, agentic capability inside the Delivery/Program Intelligence platform. The output is a fully Outlook-safe HTML email (7–12 items, fixed section order, strict language rules) produced by an Opus-powered agentic loop that queries the platform's SQLite database directly. No file uploads. No orchestrator scheduling. Author-driven with in-SPA refinement and archival.

---

## 2. Canonical Output Standard

All output must conform to the authoring spec document provided by the deliverable owner. The spec is the authoritative reference for:
- HTML template structure and Outlook-safe constraints (inline styles, table-based layout, no `<div>` inside `<td>`, no `border-radius`, no `margin-top` on tables)
- Color palette: navy `#1e2b4a`, steel-blue `#2d5fa6` body only; amber `#D97706` on ⚠ symbol exclusively
- Section order: Program Operations → NOAM Coil → August Releases (omit if empty) → November Q4
- Item count: 7–12 total
- Language rules: no relative time, no adverbs, no filler, no named individuals, ~50–70 words per item
- Footer verbatim: *"This summary reflects program status as of the Issue Date above and may not capture developments since publication."*

The legacy skill implementation (Deloitte-green `#86BC25`, three-format output, Occurred/Means/Impact framework) is explicitly superseded by this spec and must not be referenced during implementation.

---

## 3. Data Sources

All data comes from the platform's SQLite database. No file parsing at generation time.

| Source | Tables / Artifacts | What it provides |
|---|---|---|
| Smartsheet pipeline | SS task/milestone tables | Task status, milestone dates, workstream, at-risk flags, % complete |
| Meeting minutes pipeline | `meeting_session`, `meeting_action_item`, `meeting_pattern` | Session briefs, decisions, risks, open dependencies, next steps |
| JIRA pipeline | JIRA issue, RAID, CR tables (verify exact names against live schema) | Feature delivery, RAID items, Change Requests, fix version tracking |
| Existing active release flags | Release/track tables in SS or JIRA schema | Which tracks are currently active — no separate config |
| Prior issued HTML | `hot_topics/outputs/hot_topics_YYYY-MM-DD.html` (most recent) | Carryforward context — prior week's items in plain text |

**Schema verification note:** Exact JIRA table names must be confirmed against the live database schema during Stage 1 of implementation. Do not hardcode table names from memory or prior references.

---

## 4. Architecture Overview

```
[on-demand trigger from SPA]
        │
        ▼
┌─────────────────────────┐
│  Stage 1                │
│  hot_topics_assemble.py │  ──► hot_topics_context.json (bootstrap)
│  (lightweight DB query) │
└─────────────────────────┘
        │
        ▼
┌──────────────────────────────────────────────────────┐
│  Stage 2                                             │
│  hot_topics_synthesize.py (agentic Opus loop)        │
│                                                      │
│  Opus ◄──► tool calls (SQLite query functions)       │
│            get_jira_features()                       │
│            get_raid_items()                          │
│            get_cr_summary()                          │
│            get_milestone_signals()                   │
│            get_task_signals()                        │
│            get_meeting_insights()                    │
│                                                      │
│  → draft 7–12 items + governance exclusions          │
│  → render Outlook-safe HTML                          │
│  → run 14-point QC check                            │
└──────────────────────────────────────────────────────┘
        │
        ├──► hot_topics_latest.html
        ├──► hot_topics_qc.json
        └──► hot_topics_excluded.json

[feedback loop]
  Author submits revision text → re-run Stage 2 only
  Opus may re-query DB tools freely on each feedback run

[mark as issued]
  hot_topics_latest.html → hot_topics_YYYY-MM-DD.html (archived)
  Next generation auto-loads most recent archive as carryforward
```

---

## 5. Directory Structure

```
Reporting/
└── hot_topics/
    ├── scripts/
    │   ├── hot_topics_assemble.py
    │   ├── hot_topics_synthesize.py
    │   └── tests/
    │       ├── test_assemble.py
    │       └── test_synthesize.py
    ├── config/
    │   └── hot_topics_config.json        # max_tool_calls, week_window_days, item_count_min/max
    └── outputs/
        ├── hot_topics_latest.html         # current draft
        ├── hot_topics_context.json        # bootstrap (Stage 1 output)
        ├── hot_topics_qc.json             # 14-point QC results
        ├── hot_topics_excluded.json       # governance-flagged items
        └── hot_topics_YYYY-MM-DD.html     # issued archives (carryforward source)
```

---

## 6. Stage 1 — `hot_topics_assemble.py`

**Trigger:** Called first on every fresh generation. Skipped on feedback re-runs.

**Responsibilities:**
1. Query existing active release flags → build ordered active track list with section mapping (Program Operations / NOAM Coil / August Releases / November Q4 / Program Pulse)
2. Query `meeting_session` for sessions whose date falls within the configured week window (default: current week Mon–Sun)
3. Load most recent `hot_topics_YYYY-MM-DD.html` from `outputs/` if it exists; extract plain text for carryforward context (strip HTML tags, preserve item titles and body text)
4. Compute signal count summaries per active release (row counts from SS, JIRA, RAID, meeting tables — not full records)

**Output:** `hot_topics_context.json`

```json
{
  "generated_at": "ISO-8601 timestamp",
  "week_window": { "start": "YYYY-MM-DD", "end": "YYYY-MM-DD" },
  "active_releases": [
    {
      "name": "NOAM Coil",
      "section": "NOAM Coil",
      "go_live_date": "2026-11-01",
      "signal_counts": {
        "ss_tasks_in_progress": 0,
        "ss_tasks_at_risk": 0,
        "jira_features_delivered_this_week": 0,
        "jira_features_in_progress": 0,
        "raid_open": 0,
        "cr_open": 0
      }
    }
  ],
  "meeting_sessions_this_week": [
    { "title": "string", "date": "YYYY-MM-DD", "session_id": "int" }
  ],
  "prior_issue": {
    "date": "YYYY-MM-DD",
    "items_plain_text": "string"
  },
  "prior_issue_available": true
}
```

**Exit codes:** 0 = success, 1 = fatal error (no DB, no active releases found).

---

## 7. Stage 2 — `hot_topics_synthesize.py`

**Trigger:** Called after Stage 1 on fresh generation; called alone (with `--feedback "text"` arg) on refinement runs.

### 7.1 Tool definitions

Each tool executes a parameterized SQLite query and returns structured JSON. All tools share a single read-only DB connection opened at script start.

**`get_jira_features(release: str, status: str | None, date_range: dict | None) → list[dict]`**
- Filters JIRA issues by fix version matching the release, optional status filter, optional date range on resolution/updated date
- Returns: `[{ "key", "summary", "status", "fix_version", "issue_type", "resolution_date", "description" }]`
- Max rows returned: 50 (summarise if exceeded)

**`get_raid_items(release: str, severity: str | None) → list[dict]`**
- Returns open RAID items for the release, optionally filtered by severity
- Returns: `[{ "type", "description", "status", "severity", "escalation_flag", "raised_date", "owner_team" }]`
- Names scrubbed to team/role at query time before returning to Opus

**`get_cr_summary(release: str, status: str | None) → list[dict]`**
- Returns Change Requests for the release
- Returns: `[{ "cr_id", "title", "status", "impact_summary", "approval_state", "submitted_date" }]`

**`get_milestone_signals(release: str, date_range: dict | None) → list[dict]`**
- Returns SS milestone-level records for the release within the date range
- Returns: `[{ "name", "planned_date", "actual_date", "status", "late_flag", "workstream" }]`

**`get_task_signals(release: str, status: str | None, date_range: dict | None) → list[dict]`**
- Returns SS task records at depth 3–4 for the release
- Returns: `[{ "activity", "workstream", "status", "start_date", "end_date", "late_flag", "comments" }]`
- Max rows: 30 per call

**`get_meeting_insights(date_range: dict, topic: str | None) → list[dict]`**
- Returns session briefs and action items from `meeting_session` / `meeting_action_item` for the given date range
- Optional topic keyword filter on brief text
- Returns: `[{ "session_title", "date", "brief_text", "decisions", "action_items" }]`
- Named individuals scrubbed to role/team at query time

### 7.2 Name scrubbing

All tool functions apply name scrubbing before returning data to Opus. Any string field is passed through a scrubber that replaces known name patterns (firstname lastname, email addresses) with `[role/team]`. Opus must never receive a named individual in tool output — scrubbing is the tool layer's responsibility, not Opus's.

### 7.3 Agentic loop

```
1. Load hot_topics_context.json (bootstrap)
2. If --feedback provided: append feedback text to system prompt
3. Build Opus messages:
   - System: authoring spec rules (language, structure, section order, color palette, QC requirements, governance routing)
   - User: bootstrap context JSON + "Draft the weekly issue. Use tools to query what you need."
4. Tool-calling loop (max_tool_calls from config, default 20):
   a. Send messages to Opus with tool definitions
   b. If response contains tool_use blocks: execute each tool, append results, continue
   c. If response is text only: draft received — exit loop
   d. If max_tool_calls reached: send "You have reached the tool call limit. Draft now with what you have."
5. Parse draft response:
   - Extract items array (title, body, status: on_track | open_risk, section, symbol: ✓ | ⚠)
   - Extract excluded array (content, routing_reason: "Leadership Brief — governance content")
6. Render HTML from items array (see Section 7.4)
7. Run QC check (see Section 8)
8. Write outputs
```

**Opus model:** `claude-opus-4-8` (consistent with exec slides).

### 7.4 Opus output schema

Opus must return a JSON block (fenced, parseable) alongside or instead of prose. The synthesize script parses this block — not free text — to drive rendering.

```json
{
  "issue_date": "YYYY-MM-DD",
  "items": [
    {
      "section": "Program Operations | NOAM Coil | August Releases | November Q4 | Program Pulse",
      "title": "string (bold card title)",
      "body": "string (~50-70 words, no relative time, no adverbs, no names)",
      "status": "on_track | open_risk",
      "august_prefix": "August Retro | August Q3 | null"
    }
  ],
  "excluded": [
    {
      "title": "string",
      "body": "string",
      "routing_reason": "string"
    }
  ]
}
```

### 7.5 HTML rendering

The renderer iterates `items`, groups by `section`, and emits the canonical HTML from the authoring spec:
- Section headers: `<table>` with `border-bottom:2px solid #1e2b4a` pattern
- Item cards: two-cell `<table>` — symbol cell (28px wide) + content cell
- `on_track` → `&#10003;` in `#2D5FA6`; `open_risk` → `&#9888;` in `#D97706`
- August Releases section emitted only if items exist for it
- February 2027 Q1 content routed to Program Pulse sub-section regardless of section field returned by Opus
- Full document wrapped in skeleton from spec Section 6
- Issue date in the HTML header is substituted from `items[0].issue_date` (Opus should default this to today); at "Mark as Issued" the SPA prompts the author to confirm or override the date, and that confirmed date is used for the archive filename — the two are independent (HTML header date ≠ must match archive filename date, but will typically be the same)

### 7.6 Feedback re-runs

```bash
python hot_topics_synthesize.py --feedback "Move the SIT item to Program Operations. Make the NOAM Coil section more concise."
```

- Loads existing `hot_topics_context.json` (same bootstrap data)
- Appends feedback as an additional user message before the tool-calling loop
- Opus may re-query tools freely (no caching of prior tool results)
- Overwrites `hot_topics_latest.html`, `hot_topics_qc.json`, `hot_topics_excluded.json`

---

## 8. Quality Checklist — `hot_topics_qc.json`

14-point automated check run after every synthesis. Each check is `pass | fail | warn`.

```json
{
  "run_at": "ISO-8601",
  "overall": "pass | fail",
  "checks": [
    { "id": "item_count", "label": "7–12 items total", "result": "pass | fail", "detail": "Found N items" },
    { "id": "section_order", "label": "Section order correct", "result": "pass | fail", "detail": "" },
    { "id": "august_conditional", "label": "August Releases omitted when empty", "result": "pass | fail", "detail": "" },
    { "id": "feb27_in_pulse", "label": "Feb 2027 content in Program Pulse only", "result": "pass | fail", "detail": "" },
    { "id": "no_named_individuals", "label": "No named individuals", "result": "pass | fail", "detail": "Flagged: []" },
    { "id": "no_relative_time", "label": "No relative time references", "result": "pass | fail", "detail": "Flagged: []" },
    { "id": "no_adverbs", "label": "No adverbs", "result": "warn | pass", "detail": "Flagged: []" },
    { "id": "no_filler", "label": "No filler phrases", "result": "warn | pass", "detail": "Flagged: []" },
    { "id": "no_urgency_language", "label": "No urgency language", "result": "warn | pass", "detail": "Flagged: []" },
    { "id": "amber_symbol_only", "label": "Amber (#D97706) on ⚠ symbol only", "result": "pass | fail", "detail": "" },
    { "id": "footer_verbatim", "label": "Footer text matches verbatim standard", "result": "pass | fail", "detail": "" },
    { "id": "inline_styles_only", "label": "No <style> block or external CSS", "result": "pass | fail", "detail": "" },
    { "id": "no_div_in_td", "label": "No <div> inside <td>", "result": "pass | fail", "detail": "" },
    { "id": "no_border_radius", "label": "No border-radius", "result": "pass | fail", "detail": "" }
  ]
}
```

**Hard fails** (block "Mark as Issued"): checks 1, 2, 3, 4, 5, 6, 10, 11, 12, 13, 14.  
**Warns** (surfaced but do not block issuance): checks 7, 8, 9.

Name detection: regex patterns for `[A-Z][a-z]+ [A-Z][a-z]+` in body/title text, plus email pattern. False positive rate is acceptable at this stage; author can dismiss a flagged check before issuing.

Relative time detection: keyword list — "last week," "next week," "recently," "soon," "yesterday," "tomorrow," "last month," "next month," "this week," "earlier today."

---

## 9. SPA Integration

### 9.1 New API endpoints in `platform_server.py`

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/hot-topics/generate` | Run Stage 1 + Stage 2; streams progress via SSE or returns on completion |
| `POST` | `/api/hot-topics/refine` | Run Stage 2 only with `{ "feedback": "string" }` body |
| `POST` | `/api/hot-topics/issue` | Archive latest as `hot_topics_YYYY-MM-DD.html` with `{ "issue_date": "YYYY-MM-DD" }` |
| `GET`  | `/api/hot-topics/latest` | Returns latest HTML, QC results, excluded items, and issued archive list |
| `GET`  | `/api/hot-topics/archives` | Returns list of issued archives (filename, date) |

All endpoints write/read from `hot_topics/outputs/`. Scripts are invoked as subprocesses (consistent with other platform pipeline endpoints).

### 9.2 New SPA section in `app.html`

New navigation entry: **Hot Topics** (alongside Executive Intelligence, Release Hub, Program Ops, etc.).

**Section layout:**

```
┌─────────────────────────────────────────────────────────┐
│  HOT TOPICS                                             │
│  BIOS Weekly Update | Key Things to Know                │
│                                                         │
│  [Generate]                    Last issued: 2026-09-18  │
├─────────────────────────────────────────────────────────┤
│  ┌───────────────────────────────────────────────────┐  │
│  │  PREVIEW  (sandboxed iframe, hot_topics_latest)   │  │
│  └───────────────────────────────────────────────────┘  │
├────────────────────┬────────────────────────────────────┤
│  QC CHECKLIST      │  EXCLUSIONS (governance panel)     │
│  ✓ 7–12 items      │  ⚠ 1 item excluded                 │
│  ✓ Section order   │  [item title]                      │
│  ✗ No adverbs (2)  │  Reason: Leadership Brief —        │
│  ...               │  governance content                 │
│                    │                                     │
├────────────────────┴────────────────────────────────────┤
│  Refinement                                             │
│  ┌─────────────────────────────────────────────────┐   │
│  │  Enter revision instructions...                  │   │
│  └─────────────────────────────────────────────────┘   │
│  [Refine]                                               │
├─────────────────────────────────────────────────────────┤
│  [Mark as Issued]  (disabled when hard QC fails exist)  │
└─────────────────────────────────────────────────────────┘
```

**Behaviour:**
- "Generate" button → POST `/api/hot-topics/generate` → spinner → on completion, refresh preview + QC panel + exclusions panel
- Preview is a sandboxed `<iframe>` serving `hot_topics_latest.html` directly (no sanitisation needed — platform-internal only)
- QC panel renders each check as a badge (green ✓ / red ✗ / amber ⚠ for warns); failing hard checks shown in red with detail text
- Exclusions panel: collapsible list of excluded items showing title + routing reason — author visibility only, no action required
- "Refine" button → POST `/api/hot-topics/refine` with feedback text → same refresh flow
- "Mark as Issued" → prompts for issue date confirmation (defaults to today) → POST `/api/hot-topics/issue` → success toast + "Last issued" badge update; button disabled when any hard QC fail present
- Generation / refinement status: inline status line below "Generate" button showing current step ("Assembling context…", "Running synthesis…", "QC check…")

---

## 10. Platform Hub Integration

In `platform_hub.py`, add a Hot Topics card to the hub's card grid:
- Title: "Hot Topics"
- Subtitle: "BIOS Weekly Update"
- Body: "Last issued: [date]" (read from most recent `hot_topics_YYYY-MM-DD.html` filename) or "No issue on record"
- Link: opens platform server SPA at Hot Topics section
- Consistent styling with existing program ops / exec report cards

---

## 11. Carryforward Mechanism

On each `hot_topics_assemble.py` run:
1. Glob `hot_topics/outputs/hot_topics_YYYY-MM-DD.html` — sort by date descending
2. Load the most recent file; strip HTML to plain text (preserve item titles and bodies)
3. Embed as `prior_issue.items_plain_text` in `hot_topics_context.json`

Carryforward is applied by Opus via the authoring spec's rules (update language to reflect this week, retire resolved items, upgrade worsened items). Opus receives the prior text as reference context, not as a template to repeat.

If no archive exists (first-ever run), `prior_issue_available: false` — Opus proceeds from DB data only.

---

## 12. Config — `hot_topics_config.json`

```json
{
  "max_tool_calls": 20,
  "week_window_days": 7,
  "item_count_min": 7,
  "item_count_max": 12,
  "opus_model": "claude-opus-4-8",
  "outputs_dir": "hot_topics/outputs"
}
```

All values are runtime-readable — no hardcoding in scripts.

---

## 13. Testing

Each stage has its own test file. Tests follow the platform's existing pattern (pytest, real SQLite fixture DB, no mocks of the database layer).

**`test_assemble.py`:**
- Active release query returns ordered list
- Week window calculation correct for current week (Mon–Sun)
- Prior issue loaded from most recent archive filename
- Bootstrap JSON schema validates

**`test_synthesize.py`:**
- Each tool function returns expected schema against fixture DB
- Name scrubber removes firstname+lastname and email patterns
- HTML renderer produces valid Outlook-safe HTML (no `<div>` in `<td>`, no `border-radius`, no `<style>` block)
- QC check correctly identifies each failure type against crafted HTML fixtures
- Feedback arg is appended to system prompt correctly
- Section suppression: August Releases omitted when no items in that section

---

## 14. Out of Scope for This Build

- Executive PowerPoint slide (separate spec)
- Leadership Brief output (governance content flagged in SPA only — no separate deliverable generated)
- Orchestrator step (on-demand only)
- Graph API / OneNote fetch (meeting minutes data already in SQLite via existing pipeline)
- Multi-user authoring / locking (single-author assumed)

---

## 15. Open Questions for Implementation

1. **Exact JIRA table names** — verify against live schema before writing any SQL; do not assume from memory or prior scripts
2. **Active release flag column** — confirm the column name and table used to derive the active track list
3. **SS depth column** — confirm the column name and values used to filter depth 3–4 tasks
4. **Opus tool-calling API** — confirm the current SDK call pattern for tool use in `claude-opus-4-8` (consistent with exec slides implementation)
5. **SSE vs. polling for generation progress** — prefer SSE if already used elsewhere in `platform_server.py`; otherwise use the same polling pattern as other long-running pipeline endpoints
