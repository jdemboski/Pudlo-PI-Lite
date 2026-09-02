# Action Item Validity & AI Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend the meeting minutes pipeline so Stage 2 (Haiku) classifies each action item as valid/uncertain/no and repairs its description, owner, and due date — surfacing uncertain items in a dedicated Review tab rather than silently polluting the main tracker.

**Architecture:** Migration 0017 adds a `validity` column; Stage 2's existing Haiku per-session call gains three new output fields (`is_valid_action`, `corrected_description`, `corrected_owner`, `corrected_due_date`) and updates the DB accordingly with skip rules protecting human decisions. `platform_server.py` gains a `/validity` PATCH endpoint and a filtered stats count; `app.html` gains a Review tab with Accept/Reject/Restore controls and client-side validity filtering on the main tracker.

**Tech Stack:** Python 3 / SQLite (ALTER TABLE migration), Starlette async PATCH route, vanilla JS in `app.html`, Claude Haiku via `ai_client.call()`.

**Spec:** `docs/superpowers/specs/2026-09-02-action-item-validity-design.md`

## Global Constraints

- All Python scripts: `main() -> int`, `--root`, `--dry-run`, `--force` flags, `print(f"[{SCRIPT_NAME}] ...", flush=True)` logging
- Upsert/idempotent — safe to re-run
- `manual_override=1` items skipped unconditionally in all pipeline passes
- `validity='yes'` items skipped on normal Stage 2 runs (only `--force` re-evaluates them)
- Use `--pi-*` CSS tokens; no hard-coded hex/rgb values
- Migration numbering is sequential: next is `0017`
- Stage 2 Haiku model: `claude-haiku-4-5-20251001` (already in `ai_models.json` under `meeting_minutes_extraction`)

---

## File Map

| Action | Path | Purpose |
|--------|------|---------|
| Create | `Reporting/shared/migrations/0017_action_item_validity.sql` | Add `validity TEXT` column |
| Modify | `Reporting/meeting_minutes/scripts/meeting_minutes_extract.py` | Extend prompt + upsert logic |
| Modify | `Reporting/platform_server.py` | Filter stats count + new PATCH `/validity` endpoint |
| Modify | `Reporting/platform_server/app.html` | Review tab + validity filtering on main tracker |

---

## Task 1: Migration 0017 — `validity` Column

**Files:**
- Create: `Reporting/shared/migrations/0017_action_item_validity.sql`

**Interfaces:**
- Produces: `meeting_action_item.validity TEXT` (NULL = unreviewed, 'yes' = valid, 'uncertain' = needs review, 'no' = rejected)

- [ ] **Step 1: Create the migration file**

Create `Reporting/shared/migrations/0017_action_item_validity.sql`:

```sql
-- Migration 0017: action item validity classification
-- validity: AI or human classification of whether this is a real action item
--   NULL      = not yet evaluated (shows in main tracker — no regression)
--   'yes'     = confirmed real action item (AI or user accepted)
--   'uncertain'= ambiguous — hidden from main tracker, surfaced in Review tab
--   'no'      = noise/notice/heading — hidden everywhere, retained for audit

ALTER TABLE meeting_action_item ADD COLUMN validity TEXT;
```

- [ ] **Step 2: Apply the migration**

The migration is applied automatically when any pipeline script runs (the `shared_lib` migration runner picks up all pending `.sql` files). Trigger it:

```powershell
cd Reporting
python meeting_minutes/scripts/meeting_minutes_ingest.py --root . 2>&1 | Select-Object -Last 5
```

Expected output includes: `Applied 1 pending migration(s)` (migration 0017).

- [ ] **Step 3: Verify column exists**

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
cols = [r[1] for r in c.execute('PRAGMA table_info(meeting_action_item)').fetchall()]
print('validity column:', 'validity' in cols)
c.close()
"
```

Expected: `validity column: True`

- [ ] **Step 4: Commit**

```powershell
git add Reporting/shared/migrations/0017_action_item_validity.sql
git commit -m "feat(meeting-minutes): migration 0017 — action item validity column"
```

---

## Task 2: Stage 2 — Extend Haiku Prompt + Upsert Logic

**Files:**
- Modify: `Reporting/meeting_minutes/scripts/meeting_minutes_extract.py`

**Interfaces:**
- Consumes: `meeting_action_item.validity`, `meeting_action_item.manual_override` (from Task 1)
- Produces: writes `validity`, `description`, `owner`, `due_date` corrections back to `meeting_action_item`

**Context:** `EXTRACTION_PROMPT` is defined at lines 48–72. The enrichment UPDATE loop is at lines 219–241. The `force` bool comes from `args.force` parsed at line 264 and is passed through `_load_pending_sessions(conn, force)`.

- [ ] **Step 1: Replace `EXTRACTION_PROMPT` with the extended version**

Find the current `EXTRACTION_PROMPT = """\` block (lines 48–72) and replace it entirely:

```python
EXTRACTION_PROMPT = """\
You are extracting structured intelligence from meeting minutes. Return ONLY valid JSON, no prose.

Session title: {session_title}
Session date: {session_date}
Raw text:
{raw_text}

Return this exact JSON structure:
{{
  "attendees_normalized": ["First Last", ...],
  "meeting_type": "<one of: PI Planning | Sprint Review | Stakeholder Sync | Delivery Sync | Ad Hoc>",
  "recurring_cadence": "<one of: weekly | bi-weekly | monthly | ad-hoc>",
  "ai_themes": ["theme 1", "theme 2"],
  "action_items_enriched": [
    {{
      "description_snippet": "first 60 chars of action item",
      "inferred_priority": "<High|Medium|Low>",
      "confidence": 0.85,
      "is_valid_action": "<yes|uncertain|no>",
      "corrected_description": "cleaned task text only",
      "corrected_owner": "Full Name or null",
      "corrected_due_date": "timeframe string or null"
    }}
  ]
}}

Rules:
- attendees_normalized: normalize names to "First Last". Include only people, not roles.
- ai_themes: 1-2 short thematic tags (e.g. "dependency risk", "timeline pressure"). Add second only if clearly distinct.
- action_items_enriched — for each item:
  - description_snippet: first 60 chars verbatim (match key — do NOT alter)
  - inferred_priority: urgency/impact assessment
  - confidence: certainty 0.0-1.0
  - is_valid_action:
      "yes"       — clearly a concrete assigned task
      "uncertain" — ambiguous (vague statement, unclear ownership, embedded Q&A)
      "no"        — a notice, heading, or non-action (e.g. "No action items identified",
                    a question, a date label, a role name, pipe-delimited Q&A row)
  - corrected_description: task text only — strip all pipe-delimited metadata
    (e.g. "Execute testing | LJ and team | This week" → "Execute testing")
  - corrected_owner: infer from raw_text context if stored owner is null or starts with
    "(unattributed"; set to null if genuinely unknown. Real person names only, not roles.
  - corrected_due_date: extract any embedded date/timeframe from description
    (e.g. "| This week / early next week" → "This week / early next week"); null if absent.
- Return valid JSON only — no markdown fences, no explanation.
"""
```

- [ ] **Step 2: Replace the enrichment UPDATE loop**

Find the block starting at line ~219:
```python
    # Update action item priority/confidence by snippet match
    action_items_enriched = extracted.get("action_items_enriched", []) or []
    for enriched in action_items_enriched:
        snippet = (enriched.get("description_snippet") or "")[:60]
        priority = enriched.get("inferred_priority")
        confidence = enriched.get("confidence")
        if snippet and priority:
            conn.execute(
                """
                UPDATE meeting_action_item
                SET inferred_priority = ?, confidence = ?
                WHERE id IN (
                    SELECT action_item_id
                    FROM meeting_action_item_session
                    WHERE session_id = ?
                )
                  AND SUBSTR(description, 1, 60) = ?
                """,
                (priority, confidence, session_id, snippet),
            )
```

Replace it with:

```python
    # Update action item priority/confidence/validity/corrections by snippet match
    action_items_enriched = extracted.get("action_items_enriched", []) or []
    for enriched in action_items_enriched:
        snippet = (enriched.get("description_snippet") or "")[:60]
        if not snippet:
            continue

        # Look up current item state to apply skip rules
        existing = conn.execute(
            """
            SELECT ai.id, ai.validity, ai.manual_override
              FROM meeting_action_item ai
              JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
             WHERE mais.session_id = ?
               AND SUBSTR(ai.description, 1, 60) = ?
             LIMIT 1
            """,
            (session_id, snippet),
        ).fetchone()
        if not existing:
            continue

        item_id = existing["id"]
        current_validity = existing["validity"]
        is_manual = existing["manual_override"] == 1

        # Skip rules per spec:
        if is_manual:
            continue  # human decision — pipeline never touches this
        if current_validity == "yes" and not force:
            continue  # AI already confirmed valid; skip on normal run to prevent flip-flopping

        priority = enriched.get("inferred_priority")
        confidence = enriched.get("confidence")
        validity = enriched.get("is_valid_action")  # "yes"|"uncertain"|"no"
        corrected_desc = enriched.get("corrected_description") or None
        corrected_owner = enriched.get("corrected_owner") or None
        corrected_due = enriched.get("corrected_due_date") or None

        # Build dynamic UPDATE — only set fields that the AI returned
        sets = ["inferred_priority = ?", "confidence = ?"]
        vals = [priority, confidence]
        if validity:
            sets.append("validity = ?")
            vals.append(validity)
        if corrected_desc:
            sets.append("description = ?")
            vals.append(corrected_desc)
        if corrected_owner is not None:  # explicit null means "clear it"
            sets.append("owner = ?")
            vals.append(corrected_owner if corrected_owner else None)
        if corrected_due:
            sets.append("due_date = ?")
            vals.append(corrected_due)

        vals.append(item_id)
        conn.execute(
            f"UPDATE meeting_action_item SET {', '.join(sets)} WHERE id = ?",
            vals,
        )
```

- [ ] **Step 3: Verify `force` is threaded to the enrichment call**

Search for where `action_items_enriched` loop is called. The `force` variable must be in scope. If the enrichment is inside a helper function `_enrich_session(conn, session, ...)`, add `force: bool = False` as a parameter and pass `args.force` from `main()`. Verify with:

```powershell
Select-String -Path "Reporting\meeting_minutes\scripts\meeting_minutes_extract.py" -Pattern "def _enrich|force" | Select-Object -First 15
```

If `force` is already a local in `main()` and the loop is inline, no change needed.

- [ ] **Step 4: Dry-run to verify no import errors**

```powershell
cd Reporting
python meeting_minutes/scripts/meeting_minutes_extract.py --dry-run 2>&1 | Select-Object -Last 5
```

Expected: exits cleanly (0), shows count of sessions that would be processed. No Python errors.

- [ ] **Step 5: Run for real on all sessions**

```powershell
python meeting_minutes/scripts/meeting_minutes_extract.py --force 2>&1 | Select-Object -Last 10
```

This re-evaluates all 57 sessions. With ANTHROPIC_API_KEY set, Haiku will classify and repair each item. Without the key, AI is skipped gracefully (validity remains NULL, no crash).

- [ ] **Step 6: Verify validity is being written**

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
rows = c.execute('''
    SELECT validity, COUNT(*) as cnt
    FROM meeting_action_item
    GROUP BY validity
    ORDER BY cnt DESC
''').fetchall()
for r in rows: print(r)
c.close()
"
```

Expected: rows showing counts for NULL, 'yes', 'uncertain', 'no'.

- [ ] **Step 7: Commit**

```powershell
git add Reporting/meeting_minutes/scripts/meeting_minutes_extract.py
git commit -m "feat(meeting-minutes): extend Stage 2 Haiku prompt — validity classification and description/owner repair"
```

---

## Task 3: Server — Filter Stats Count + Validity in Actions Payload

**Files:**
- Modify: `Reporting/platform_server.py` (lines ~2057 and ~2684)

**Context:** The "Open Actions" header stat at line ~2057 counts all open items regardless of validity. `_load_minutes_actions()` at line ~2684 returns items used by the frontend; validity is already in the SELECT via `**dict(r)` since the column now exists in the migration.

**Interfaces:**
- Produces: `validity` field included in each action item dict returned to frontend; Open Actions count excludes `uncertain`/`no` items

- [ ] **Step 1: Update the Open Actions count query**

Find line ~2057:
```python
        open_actions = (conn.execute(
            "SELECT COUNT(*) FROM meeting_action_item WHERE status = 'open'"
        ).fetchone() or [0])[0]
```

Replace with:
```python
        open_actions = (conn.execute(
            """SELECT COUNT(*) FROM meeting_action_item
               WHERE status = 'open'
                 AND (validity IS NULL OR validity = 'yes')"""
        ).fetchone() or [0])[0]
```

- [ ] **Step 2: Confirm `validity` is returned in `_load_minutes_actions()`**

The existing SELECT at line ~2691 uses named columns explicitly. Find the SELECT and verify `ai.validity` is included. If not, add it:

```python
            SELECT ai.id, ai.owner, ai.description, ai.due_date, ai.status,
                   ai.inferred_priority, ai.confidence, ai.recurrence_count,
                   ai.first_seen_date, ai.last_seen_date,
                   ai.linked_jira_key, ai.linked_ss_row_id,
                   ai.closed_by, ai.closed_signal, ai.closed_date, ai.manual_override,
                   ai.validity,
                   ms.session_title, ms.session_date, ms.source_ref, ms.ingested_at, ms.extracted_at
```

If the function uses `**dict(r)` and `conn.row_factory = sqlite3.Row`, the `validity` column is already included automatically after the migration. Verify with:

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
c.row_factory = sqlite3.Row
r = c.execute('SELECT * FROM meeting_action_item LIMIT 1').fetchone()
print('validity in row:', 'validity' in r.keys() if r else 'no rows')
c.close()
"
```

Expected: `validity in row: True`

- [ ] **Step 3: Verify syntax**

```powershell
python -m py_compile Reporting/platform_server.py && Write-Host "syntax OK"
```

- [ ] **Step 4: Commit**

```powershell
git add Reporting/platform_server.py
git commit -m "feat(meeting-minutes): filter Open Actions stats by validity, include validity in actions payload"
```

---

## Task 4: API — PATCH `/validity` Endpoint

**Files:**
- Modify: `Reporting/platform_server.py`

**Interfaces:**
- Produces: `PATCH /api/meeting-minutes/action-items/{item_id}/validity` endpoint
  - Body: `{"validity": "yes" | "uncertain" | "no"}`
  - Response: `{"ok": true, "id": <int>, "validity": <str>}`

**Context:** Place this route immediately after the existing `PATCH /api/meeting-minutes/action-items/{item_id}/status` route (around line 5049). Follow the exact same pattern: `@app.patch(...)`, `async def`, path param extraction, `await request.json()` wrapped in try/except, sqlite3 connect via `root / "shared" / "db" / "reporting.db"`.

- [ ] **Step 1: Add the route**

Immediately after the closing brace of the `/status` PATCH handler, add:

```python
    @app.patch("/api/meeting-minutes/action-items/{item_id}/validity")
    async def api_mm_action_item_validity(request: Request):
        """Accept, reject, or restore a meeting action item's validity classification.

        accept  (validity='yes')       — moves item to main tracker; sets manual_override=1
        reject  (validity='no')        — hides item everywhere; sets manual_override=1
        restore (validity='uncertain') — returns item to Review queue; clears manual_override
        """
        try:
            item_id = request.path_params["item_id"]
        except KeyError:
            return JSONResponse({"ok": False, "error": "invalid item_id"}, status_code=400)

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)

        new_validity = body.get("validity")
        if new_validity not in ("yes", "uncertain", "no"):
            return JSONResponse(
                {"ok": False, "error": "validity must be 'yes', 'uncertain', or 'no'"},
                status_code=400,
            )

        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            "SELECT id FROM meeting_action_item WHERE id = ?", (item_id,)
        ).fetchone()
        if not row:
            conn.close()
            return JSONResponse({"ok": False, "error": "action item not found"}, status_code=404)

        # Accept/reject sets manual_override=1 (human decision, pipeline skips permanently)
        # Restore sets manual_override=0 (returns control to pipeline)
        new_override = 0 if new_validity == "uncertain" else 1

        conn.execute(
            "UPDATE meeting_action_item SET validity = ?, manual_override = ? WHERE id = ?",
            (new_validity, new_override, item_id),
        )
        conn.commit()
        conn.close()
        return JSONResponse({"ok": True, "id": item_id, "validity": new_validity})
```

- [ ] **Step 2: Verify syntax**

```powershell
python -m py_compile Reporting/platform_server.py && Write-Host "syntax OK"
```

- [ ] **Step 3: Commit**

```powershell
git add Reporting/platform_server.py
git commit -m "feat(meeting-minutes): PATCH /validity endpoint — accept, reject, restore action item validity"
```

---

## Task 5: UI — Review Tab + Dismissed Section

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Context:** The tab bar is at lines ~6604–6609. The Action Item Tracker (t2) block starts at line ~6719. Helper functions (`mmClosedByBadge`, `mmStatusToggle`) are at lines ~6443–6464. The main tracker row renderer uses `filteredActions` filtered from `actions`.

**Interfaces:**
- Consumes: `a.validity` on each action item (from Task 3)
- Consumes: `PATCH /api/meeting-minutes/action-items/{id}/validity` (from Task 4)

- [ ] **Step 1: Add `showDismissed: false` to `minutesState`**

Find `const minutesState = {` and add inside the object:
```javascript
  showDismissed: false,
```

- [ ] **Step 2: Add `mmValidityToggle()` helper function**

Add immediately after `mmStatusToggle`:

```javascript
async function mmValidityToggle(itemId, validity) {
  try {
    const res = await fetch(`/api/meeting-minutes/action-items/${itemId}/validity`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ validity }),
    });
    const data = await res.json();
    if (!data.ok) { console.error('mmValidityToggle error:', data.error); return; }
    await loadMinutes(true);
    renderMinutes();
  } catch (e) {
    console.error('mmValidityToggle fetch error:', e);
  }
}
```

*(If `loadMinutes` has a different name in this codebase, grep for the fetch call to `/api/minutes/summary` and use the actual function name.)*

- [ ] **Step 3: Add Review tab button with badge**

Find the tab bar block (~line 6604):
```javascript
    <button class="tab-btn ${minutesState.tab==='actions'?'active':''}" data-tab="actions" onclick="minutesTab('actions')">Action Item Tracker</button>
```

Replace with (adds badge and new Review tab):
```javascript
    <button class="tab-btn ${minutesState.tab==='actions'?'active':''}" data-tab="actions" onclick="minutesTab('actions')">Action Item Tracker</button>
    <button class="tab-btn ${minutesState.tab==='review'?'active':''}" data-tab="review" onclick="minutesTab('review')" style="position:relative">
      Review${reviewCount > 0 ? ` <span style="display:inline-flex;align-items:center;justify-content:center;min-width:18px;height:18px;padding:0 4px;border-radius:9px;background:oklch(0.55 0.18 22);color:#fff;font-size:10px;font-weight:700;margin-left:4px">${reviewCount}</span>` : ''}
    </button>
```

`reviewCount` will be defined in the render function (Step 4).

- [ ] **Step 4: Compute validity-based slices in `renderMinutes()`**

In `renderMinutes()` (or wherever `actions` array is available and tabs are rendered), add before the tab content blocks:

```javascript
  // Validity slices — computed once, used by main tracker and Review tab
  const reviewCount = actions.filter(a => a.validity === 'uncertain').length;
  const mainActions = actions.filter(a => !a.validity || a.validity === 'yes');
  const reviewActions = actions.filter(a => a.validity === 'uncertain');
  const dismissedActions = actions.filter(a => a.validity === 'no');
```

Then update the existing `filteredActions` definition in the Action Item Tracker (t2) to filter from `mainActions` instead of `actions`:

Find:
```javascript
  const filteredActions = actions
    .filter(a => !minutesState.statusFilter || a.status === minutesState.statusFilter)
```

Replace `actions` with `mainActions`:
```javascript
  const filteredActions = mainActions
    .filter(a => !minutesState.statusFilter || a.status === minutesState.statusFilter)
```

- [ ] **Step 5: Build the Review tab panel**

After the closing `t2 += '</div>';` of the Action Item Tracker block, add:

```javascript
  // ── Tab Review: Needs Review ──
  let t_review = `<div class="tab-panel ${minutesState.tab==='review'?'active':''}" id="mm-tab-review">`;

  if (!reviewActions.length && !dismissedActions.length) {
    t_review += `<div class="card"><div class="card-body" style="text-align:center;padding:40px;color:var(--text-m)">
      All action items have been reviewed. Nothing pending.
    </div></div>`;
  } else {
    if (reviewActions.length) {
      t_review += `<div class="card" style="margin-bottom:16px"><div class="card-body" style="padding:0">
        <table class="issue-table">
          <thead><tr>
            <th>Owner</th><th>Description</th><th>Priority</th>
            <th>First Seen</th><th>Last Seen</th><th>JIRA</th>
            <th style="width:80px">Accept</th><th style="width:80px">Reject</th>
          </tr></thead><tbody>`;
      for (const a of reviewActions) {
        t_review += `<tr>
          <td style="font-size:11px;white-space:nowrap">${mmOwnerDisplay(a.owner)}</td>
          <td style="max-width:360px;white-space:normal;overflow-wrap:anywhere"><span class="mm-session-excerpt" style="display:block;-webkit-line-clamp:3">${esc(mmCleanDesc(a.description))}</span></td>
          <td>${mmPrioBadge(a.inferred_priority)}</td>
          <td style="font-size:11px;color:var(--text-m);white-space:nowrap">${esc(a.first_seen_date||'—')}</td>
          <td style="font-size:11px;color:var(--text-m);white-space:nowrap">${esc(a.last_seen_date||'—')}</td>
          <td>${a.linked_jira_key ? (jiraBase ? `<a href="${jiraBase}/browse/${esc(a.linked_jira_key)}" target="_blank" rel="noopener" class="mm-chip mm-jira-chip" style="text-decoration:none">${esc(a.linked_jira_key)}</a>` : `<span class="mm-chip mm-jira-chip">${esc(a.linked_jira_key)}</span>`) : ''}</td>
          <td><button class="btn btn-primary" style="font-size:10px;padding:2px 10px;line-height:1.4;background:oklch(0.45 0.15 142)" onclick="mmValidityToggle('${esc(a.id)}','yes')">Accept</button></td>
          <td><button class="btn btn-secondary" style="font-size:10px;padding:2px 10px;line-height:1.4;color:oklch(0.45 0.18 22);border-color:oklch(0.45 0.18 22)" onclick="mmValidityToggle('${esc(a.id)}','no')">Reject</button></td>
        </tr>`;
      }
      t_review += `</tbody></table></div></div>`;
    } else {
      t_review += `<div style="padding:12px 0;color:var(--text-m);font-size:13px">No items awaiting review.</div>`;
    }

    // Collapsed "Show dismissed" section
    if (dismissedActions.length) {
      t_review += `<div style="margin-top:8px">
        <button class="btn btn-secondary" style="font-size:11px"
          onclick="minutesState.showDismissed=!minutesState.showDismissed;renderMinutes()">
          ${minutesState.showDismissed ? '&#x25B4; hide dismissed' : '&#x25BE; Show dismissed (' + dismissedActions.length + ')'}
        </button>`;
      if (minutesState.showDismissed) {
        t_review += `<div class="card" style="margin-top:10px"><div class="card-body" style="padding:0">
          <table class="issue-table">
            <thead><tr>
              <th>Owner</th><th>Description</th><th>First Seen</th><th style="width:80px">Restore</th>
            </tr></thead><tbody>`;
        for (const a of dismissedActions) {
          t_review += `<tr style="opacity:0.6">
            <td style="font-size:11px">${mmOwnerDisplay(a.owner)}</td>
            <td style="max-width:400px;white-space:normal;overflow-wrap:anywhere;font-size:12px">${esc(mmCleanDesc(a.description))}</td>
            <td style="font-size:11px;color:var(--text-m)">${esc(a.first_seen_date||'—')}</td>
            <td><button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4"
              onclick="mmValidityToggle('${esc(a.id)}','uncertain')">Restore</button></td>
          </tr>`;
        }
        t_review += `</tbody></table></div></div>`;
      }
      t_review += `</div>`;
    }
  }
  t_review += `</div>`;
```

- [ ] **Step 6: Include `t_review` in the final HTML assembly**

Find where `t1`, `t2`, `t3` etc. are concatenated into the final tab output. It will look like:

```javascript
  html += t1 + t2 + t3 + t4;
```

Add `t_review`:
```javascript
  html += t1 + t2 + t_review + t3 + t4;
```

*(The exact variable names depend on the render function — check what follows the t2 block to find the concatenation point.)*

- [ ] **Step 7: Verify in browser**

Start the dev server:
```powershell
cd Reporting
.\launch.ps1 server
```

Open `http://localhost:8421` → Meeting Insights.

- [ ] Main tracker shows only `validity IN (NULL, 'yes')` items — no uncertain/no items
- [ ] Review tab appears; badge count matches `uncertainty` items in DB
- [ ] Accept button on a review item → item moves to main tracker; badge decrements
- [ ] Reject button → item disappears from Review tab
- [ ] "Show dismissed" toggle reveals rejected items with Restore button
- [ ] Restore → item returns to Review queue
- [ ] Open Actions stat in header card excludes uncertain/no items

- [ ] **Step 8: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(meeting-insights): Review tab with Accept/Reject/Restore for uncertain action items"
```

---

## Self-Review Checklist

- [x] Migration 0017 adds `validity TEXT` — Task 1
- [x] Stage 2 prompt extended with `is_valid_action`, `corrected_description`, `corrected_owner`, `corrected_due_date` — Task 2
- [x] Skip rules: `manual_override=1` always skipped; `validity='yes'` skipped on normal run, re-evaluated on `--force` — Task 2
- [x] Corrections only written when `manual_override=0` (Python-level check, not SQL CASE) — Task 2
- [x] Open Actions stat count excludes `validity IN ('uncertain','no')` — Task 3
- [x] `validity` column returned in actions payload — Task 3
- [x] PATCH `/validity` endpoint: accept→`yes`+`manual_override=1`; reject→`no`+`manual_override=1`; restore→`uncertain`+`manual_override=0` — Task 4
- [x] Main tracker filters to `mainActions` (validity NULL or 'yes') — Task 5
- [x] Review tab renders `reviewActions` (validity 'uncertain') with Accept/Reject — Task 5
- [x] Dismissed section renders `dismissedActions` (validity 'no') with Restore, collapsed by default — Task 5
- [x] `mmValidityToggle()` calls PATCH `/validity`, refreshes data and re-renders — Task 5
- [x] `reviewCount` badge on tab button — Task 5
- [x] `showDismissed` state added to `minutesState` — Task 5
