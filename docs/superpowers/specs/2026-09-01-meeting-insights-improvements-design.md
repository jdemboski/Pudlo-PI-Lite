# Meeting Insights Improvements — Design Spec
**Date:** 2026-09-01  
**Branch:** feat/raid-hygiene-ui-redesign  

---

## Overview

Six improvements to the Meeting Insights module spanning UI polish, parsing correctness, and a new action item completion detection subsystem.

Items 1, 2, 3, 5, 6 are bounded changes. Item 4 is a new analytical subsystem.

---

## Item 1 — Ingest New Minutes

Run `meeting_minutes_ingest.py` (order 1) followed by downstream brief/qualify steps to pick up newly dropped HTML files in `Reporting/meeting_minutes/inputs/`.

No code changes required.

---

## Item 2 — Collapsible Series & Theme Filter Pills

**Problem:** Series pills span 3 rows; theme chips take additional space — both are always visible.

**Change:** `Reporting/platform_server/app.html`
- Wrap series pills (lines ~6128–6140) in a disclosure container with a toggle button labeled `Series ▾ (N)` where N is the count
- Wrap theme chips similarly with `Themes ▾ (N)`
- Default state: collapsed
- Type filter buttons (All / Ad Hoc / Program Operations) remain always visible
- Pure JS/CSS — no backend changes

---

## Item 3 — Search Bar Visibility

**Problem:** `mm-search-input` blends into the card background.

**Change:** `Reporting/platform_server/app.html` CSS
- Add visible border, white background, and bolder placeholder styling to `mm-search-input`
- CSS-only change

---

## Item 4 — Action Item Completion Detection

### Purpose
Automatically detect when open action items have been resolved — via JIRA status, subsequent meeting content (AI), or manual user decision — and reflect that in the Action Item Tracker. Human decisions persist and are never overridden by the pipeline.

### Data Layer

**Migration:** `shared/migrations/0016_action_item_completion.sql`

Add 4 columns to `meeting_action_item`:

| Column | Type | Default | Purpose |
|---|---|---|---|
| `closed_by` | TEXT | NULL | `jira` / `ai` / `manual` |
| `closed_signal` | TEXT | NULL | Evidence (JIRA key, session title, or "manual") |
| `closed_date` | TEXT | NULL | ISO date of detection |
| `manual_override` | INTEGER | 0 | When 1, pipeline skips this item permanently |

The existing `status` field (`open` / `carried` / `closed`) remains the authoritative display value.

### Pipeline Script

**New file:** `Reporting/meeting_minutes/scripts/meeting_minutes_qualify.py`  
**Orchestrator order:** ~3.5 (after `meeting_minutes_brief.py`, before any reporting steps)

**Pass 1 — JIRA signal (no AI cost):**
- JOIN `meeting_action_item` → `issue_current` on `linked_jira_key`
- WHERE `issue_current.status IN ('Done', 'Closed', 'Resolved')` AND `manual_override = 0`
- Mark matches: `status='closed', closed_by='jira', closed_signal=linked_jira_key, closed_date=today`
- Reads from `issue_current` as-is; does not trigger JIRA refresh (that is `jira_pipeline.py`'s responsibility)

**Pass 2 — AI signal (Haiku, fingerprint-cached):**
- Collect open items where `manual_override = 0` and `closed_by IS NULL`
- For each subsequent session (`session_date > action_item.last_seen`) find sessions in scope
- **Batch by session:** one Haiku call per subsequent session, all open action items in that call
- Prompt returns JSON: `[{id, completed: bool, evidence: str}]`
- Cache key: `SHA256(sorted_open_item_ids + session_id)` — cache hit = skip call entirely
- Mark confirmed: `status='closed', closed_by='ai', closed_signal=evidence, closed_date=today`
- No-op if no sessions exist newer than the oldest open item

**Idempotency:** items with `manual_override=1` are skipped in both passes unconditionally.

**Retroactive sweep:** On first run, both passes apply to the full historical cohort of open action items — no date filter on ingestion time. This is intentional. The first run will have no cache hits (worst case ~57 Haiku calls, one per session); all subsequent runs will be mostly cache hits. Retroactive behavior is identical to forward-looking behavior — no special mode or flag required.

### API Endpoint

**File:** `Reporting/platform_server.py`  
**Route:** `PATCH /api/meeting-minutes/action-items/<id>/status`  
**Body:** `{"status": "open" | "closed"}`

- Close manually: `status='closed', closed_by='manual', closed_signal='manual', manual_override=1`
- Re-open manually: `status='open', closed_by=NULL, closed_signal=NULL, manual_override=1`
- `manual_override` remains 1 in both directions — pipeline never touches this item again

### UI Changes

**File:** `Reporting/platform_server/app.html`

- Existing Open / Carried / Closed filter tabs unchanged — Closed now captures all three signal types
- Add `closed_by` badge on closed rows: `JIRA` (blue) / `AI` (purple) / `Manual` (grey)
- `closed_signal` text shown as tooltip on the badge
- Per-row toggle button: "Mark complete" on open rows, "Re-open" on closed rows
- Button calls `PATCH` endpoint and refreshes the table row in place (no full page reload)

---

## Item 5 — Action Item Parsing Fix

**Problem:** Q&A-format content (`Question | Answer Provided | Answered By`) and section headings are being stored as action items.

**Change:** `Reporting/meeting_minutes/scripts/meeting_minutes_ingest.py`

In `_parse_action_item_line()`:
- Add pre-filter: reject lines whose first token (before `|` or `:`) matches known non-action keywords: `Question`, `Q`, `Answer`, `Answered By`, `Decision`, `Risk`, `Note`, `Discussion`
- Add heading filter: reject short lines (< 6 words) with no verb that match known section heading patterns
- Both filters log a debug-level skip message for auditability

---

## Item 6 — Clickable JIRA IDs

**Problem:** JIRA chips in the Action Item Tracker are display-only spans.

**Change:** `Reporting/platform_server/app.html` line ~6258  
- Replace `<span class="mm-jira-chip">` with `<a href="{jira_base_url}/browse/{key}" target="_blank" class="mm-jira-chip">`
- `jira_base_url` sourced from `meeting_minutes_config.json` (new `jira_base_url` key) with a sensible fallback
- Same change applied to the session detail view (~line 6428)

---

## Success Criteria

1. New HTML files ingested and visible in Session Timeline
2. Series and theme filters collapsed by default; expand on click showing correct count
3. Search bar clearly visible with border/background
4. Open action items auto-close when JIRA issue resolves or subsequent session confirms closure; manual toggle persists and is never overridden by pipeline
5. Q&A rows and headings no longer appear in Action Item Tracker
6. JIRA chips are clickable links opening in new tab
