# Action Item Validity & AI Repair — Design Spec
**Date:** 2026-09-02

---

## Problem

Stage 1 (regex ingest) produces false positives — Q&A rows, notices, headings, and pipe-delimited metadata — that surface in the Action Item Tracker. Discovery is reactive: bad rows are found visually and patched ad-hoc. There is no systematic quality signal, no feedback loop, and no way for the pipeline to self-correct.

---

## Solution Overview

Extend Stage 2 (Haiku extraction) to do two things it doesn't today:

1. **Validate** each extracted item — classify it as `yes` (real action item), `uncertain` (ambiguous), or `no` (noise/notice/heading).
2. **Repair** each item — correct the description, infer the owner from session context, and extract embedded due dates.

Validity is stored in a new `validity` column. The UI hides `uncertain` and `no` items from the main tracker and surfaces `uncertain` items in a dedicated **Review** tab where users accept or reject with one click. Rejections are permanent (`manual_override=1`); a collapsed "Show dismissed" section allows restoration if the AI or user erred.

---

## Data Layer

**Migration:** `shared/migrations/0017_action_item_validity.sql`

```sql
ALTER TABLE meeting_action_item ADD COLUMN validity TEXT;
```

| Value | Meaning |
|-------|---------|
| `NULL` | Not yet evaluated by Stage 2 — appears in main tracker (no regression on existing data) |
| `'yes'` | AI or user confirmed as a real action item |
| `'uncertain'` | AI unsure — hidden from main tracker, shown in Review tab |
| `'no'` | AI or user rejected — hidden everywhere, retained in DB for audit |

**Write-back safety:** Stage 2 only updates `description`, `owner`, `due_date`, and `validity` when `manual_override = 0`. Human decisions are never overwritten by the pipeline.

---

## Stage 2 Changes (`meeting_minutes_extract.py`)

### Prompt Extension

Add to the existing per-session Haiku enrichment prompt:

```
For each action item also return:
- is_valid_action: "yes" if clearly a concrete assigned task; "uncertain" if ambiguous
  (embedded Q&A, vague, unclear ownership); "no" if a notice, heading, or non-action
  (e.g. "No action items identified", a question, a date label, a role name).
- corrected_description: cleaned task text only — no pipe-delimited metadata,
  no embedded owner or timing suffixes.
- corrected_owner: inferred from session context if the stored owner is null or
  "unattributed"; otherwise return the original value. Use the raw_text to find
  who was assigned or who spoke about this item.
- corrected_due_date: extracted from the description if a date or timeframe is
  embedded (e.g. "| This week / early next week"); otherwise return the original.
```

### Response Schema (per item)

```json
{
  "description_snippet": "<first 60 chars — match key>",
  "inferred_priority": "High | Medium | Low",
  "confidence": 0.85,
  "owner": "<original or re-normalized name>",
  "is_valid_action": "yes | uncertain | no",
  "corrected_description": "<cleaned text>",
  "corrected_owner": "<inferred or original>",
  "corrected_due_date": "<ISO date or timeframe string or null>"
}
```

### Upsert Logic

For each enriched item (matched by `session_id` + `description_snippet`):

1. Write `validity` from `is_valid_action`
2. Write `description` from `corrected_description` (if different and `manual_override=0`)
3. Write `owner` from `corrected_owner` (if different and `manual_override=0`)
4. Write `due_date` from `corrected_due_date` (if different and `manual_override=0`)
5. Write `inferred_priority` and `confidence` as before
6. **Skip** items where `manual_override=1`

### Re-evaluation Behavior

| Current state | Normal run | `--force` run |
|---|---|---|
| `validity = NULL` | Evaluate — write AI result | Evaluate |
| `validity = 'uncertain'` | Re-evaluate — AI may upgrade or keep | Re-evaluate |
| `validity = 'yes'` and `manual_override = 0` | Skip — AI already decided valid; prevents flip-flopping | Re-evaluate |
| `validity = 'yes'` and `manual_override = 1` | Skip — user accepted | Skip |
| `validity = 'no'` and `manual_override = 1` | Skip — user rejected | Skip |

`--force` re-evaluates all items except those with `manual_override = 1`.

---

## API

### New endpoint

`PATCH /api/meeting-minutes/action-items/{item_id}/validity`
Body: `{"validity": "yes" | "uncertain" | "no"}`

| Action | DB writes |
|---|---|
| Accept (`"yes"`) | `validity='yes'`, `manual_override=1` |
| Reject (`"no"`) | `validity='no'`, `manual_override=1` |
| Restore (`"uncertain"`) | `validity='uncertain'`, `manual_override=0` |

Returns `{"ok": true, "id": <id>, "validity": <new_value>}`.
Returns 400 for invalid validity value, 404 if item not found.

---

## UI (`app.html`)

### Main Tracker Filter Change

Add `AND (validity IS NULL OR validity = 'yes')` to the action items query used by `_load_minutes_actions()` in `platform_server.py`. Pre-existing `NULL` items still appear — zero regression.

### New "Review" Tab

Added alongside Open / Carried / Closed / All in the Action Item Tracker header. Shows a badge count of `validity = 'uncertain'` items.

**Tab contents:**
- Same columns as main tracker
- "Closed by" and "Action" columns replaced with **Accept** and **Reject** buttons
- Accept → calls `PATCH /validity` with `"yes"` → item moves to main tracker on next render
- Reject → calls `PATCH /validity` with `"no"` → item disappears from Review tab

**Collapsed "Show dismissed (N)" section** at bottom of Review tab:
- Expands to show `validity = 'no'` items
- Per-row **Restore** button → calls `PATCH /validity` with `"uncertain"` → item re-enters Review queue
- Default: collapsed

### `mmValidityToggle()` JS helper

```javascript
async function mmValidityToggle(itemId, validity) {
  const res = await fetch(`/api/meeting-minutes/action-items/${itemId}/validity`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ validity }),
  });
  const data = await res.json();
  if (!data.ok) { console.error('validity update failed:', data.error); return; }
  await loadMinutes(true);
  renderMinutes();
}
```

---

## Success Criteria

1. Stage 2 writes `validity`, `corrected_description`, `corrected_owner`, `corrected_due_date` for all newly processed items
2. Main tracker shows only `validity IN ('yes', NULL)` items — no `uncertain` or `no` items visible by default
3. Review tab shows `uncertain` items with Accept/Reject buttons; count badge is accurate
4. Accept moves item to main tracker immediately; Reject removes from Review tab immediately
5. "Show dismissed" toggle reveals `no` items with Restore button
6. `manual_override=1` items are never modified by Stage 2 re-runs
7. `--force` on `meeting_minutes_extract.py` re-evaluates all items regardless of override
8. Pipe-delimited descriptions corrected in DB after Stage 2 runs
9. "Unattributed" owners resolved from session context where the AI can determine who the item belongs to
