# Meeting Insights Improvements Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver six Meeting Insights improvements: new minutes ingest, collapsible filter UI, search bar polish, action item completion detection (JIRA + AI + manual), parsing fix for Q&A/header misclassification, and clickable JIRA IDs.

**Architecture:** Bounded UI changes touch `app.html` directly; the completion detection system adds a migration, a new pipeline script (`meeting_minutes_qualify.py` at orchestrator order 4), a PATCH API endpoint in `platform_server.py`, and UI badges/toggles. All human override decisions persist via `manual_override=1` and are never touched by the pipeline.

**Tech Stack:** Python 3, SQLite (ALTER TABLE migration), Starlette (async PATCH route), vanilla JS/CSS in `app.html`, Claude Haiku via `ai_client.call()`.

**Spec:** `docs/superpowers/specs/2026-09-01-meeting-insights-improvements-design.md`

## Global Constraints

- All Python scripts: `main() -> int`, `--root`, `--dry-run` flags, `print(f"[{SCRIPT_NAME}] ...", flush=True)` logging
- Upsert/idempotent — safe to re-run
- Use `--pi-*` CSS tokens; never hard-code color hex values
- `manual_override=1` items are skipped unconditionally in all pipeline passes
- Haiku model for qualify task: `claude-haiku-4-5-20251001`
- Migration numbering is sequential: next is `0016`
- Orchestrator step IDs are stable — never rename them

---

## File Map

| Action | Path | Purpose |
|--------|------|---------|
| Modify | `Reporting/meeting_minutes/scripts/meeting_minutes_ingest.py` | Add Q&A/heading pre-filter in `_parse_action_item_line()` |
| Modify | `Reporting/meeting_minutes/config/meeting_minutes_config.json` | Add `jira_base_url` key |
| Modify | `Reporting/shared/config/ai_models.json` | Add `meeting_minutes_qualify` task entry |
| Create | `Reporting/shared/migrations/0016_action_item_completion.sql` | Add completion columns + cache table |
| Create | `Reporting/meeting_minutes/scripts/meeting_minutes_qualify.py` | New pipeline stage 4 — JIRA + AI completion detection |
| Modify | `Reporting/orchestrator/config/orchestrator_config.json` | Register qualify as order 4, depends_on meeting_minutes_brief |
| Modify | `Reporting/platform_server.py` | Add PATCH `/api/meeting-minutes/action-items/{item_id}/status` |
| Modify | `Reporting/platform_server/app.html` | Collapsible filters, search bar CSS, clickable JIRA, completion badges + toggle |

---

## Task 1: Run Pipeline for New Minutes

**Files:**
- No code changes — pipeline execution only

**Purpose:** Ingest the newly dropped HTML files from `Reporting/meeting_minutes/inputs/` through all existing stages (ingest → extract → brief).

- [ ] **Step 1: Verify new files are present**

```powershell
Get-ChildItem "Reporting\meeting_minutes\inputs\" -Filter "*.html" | Sort-Object LastWriteTime -Descending | Select-Object -First 10 Name, LastWriteTime
```

- [ ] **Step 2: Run meeting minutes pipeline stages**

From `Reporting/` in PowerShell:
```powershell
.\run_pipeline.ps1 -Run meeting_minutes_ingest
.\run_pipeline.ps1 -Run meeting_minutes_extract
.\run_pipeline.ps1 -Run meeting_minutes_brief
```

Or run full pipeline:
```powershell
.\run_pipeline.ps1
```

- [ ] **Step 3: Verify sessions ingested**

```powershell
python -c "import sqlite3; c=sqlite3.connect('shared/db/reporting.db'); print(c.execute('SELECT COUNT(*) FROM meeting_session').fetchone()); c.close()"
```

Expected: count increased from 57.

- [ ] **Step 4: Commit** *(no code changes — skip commit)*

---

## Task 2: Fix Action Item Parsing — Q&A and Heading Misclassification

**Files:**
- Modify: `Reporting/meeting_minutes/scripts/meeting_minutes_ingest.py` (around lines 165–220)

**Problem:** Lines like `Question | Answer Provided | Answered By` pass through `_parse_action_item_line()` as descriptions because the fallback branch accepts any non-empty line. A pre-filter must reject them before the regex and fallback.

- [ ] **Step 1: Add the blocked-prefix constant after the existing `_ACTION_ITEM_RE` block (around line 171)**

Find the line:
```python
_ACTION_ITEM_RE = re.compile(
```

Add the following constant immediately after the `_ACTION_ITEM_RE` block ends:

```python
# First-segment keywords that indicate non-action content (Q&A, headers, roles).
_NON_ACTION_PREFIXES: frozenset[str] = frozenset({
    "question", "q", "answer", "answered by", "answered",
    "decision", "risk", "note", "discussion", "topic",
    "agenda", "attendee", "presenter", "facilitator",
})
```

- [ ] **Step 2: Add the pre-filter at the top of `_parse_action_item_line()`**

Find the function definition:
```python
def _parse_action_item_line(line: str) -> "dict | None":
    """Parse 'Owner: description (due Date)' bullet line. Returns None if no description."""
    m = _ACTION_ITEM_RE.match(line.strip())
```

Replace it with:
```python
def _parse_action_item_line(line: str) -> "dict | None":
    """Parse 'Owner: description (due Date)' bullet line. Returns None if no description."""
    stripped = line.strip()
    if not stripped:
        return None
    # Reject Q&A format: "Question | ..." or "Answer | ..." — pipe-delimited non-action rows.
    first_segment = re.split(r"[|]", stripped)[0].strip().lower()
    if first_segment in _NON_ACTION_PREFIXES:
        return None
    m = _ACTION_ITEM_RE.match(stripped)
```

Also update the fallback at the end of the function — find:
```python
    # Fallback: treat whole line as description, no owner/due
    line = line.strip()
    if line:
        return {"owner": None, "description": line, "due_date": None}
    return None
```

Replace with:
```python
    # Fallback: treat whole line as description, no owner/due
    if stripped:
        return {"owner": None, "description": stripped, "due_date": None}
    return None
```

- [ ] **Step 3: Manually verify with a representative bad line**

```python
python -c "
import re
_NON_ACTION_PREFIXES = frozenset({'question','q','answer','answered by','answered','decision','risk','note','discussion','topic','agenda','attendee','presenter','facilitator'})
line = 'Question | Answer Provided | Answered By'
first_segment = re.split(r'[|]', line)[0].strip().lower()
print('blocked:', first_segment in _NON_ACTION_PREFIXES)  # expect: True

line2 = 'Geoffrey D Kohler: Continue working with Dromont team'
first_segment2 = re.split(r'[|]', line2)[0].strip().lower()
print('blocked:', first_segment2 in _NON_ACTION_PREFIXES)  # expect: False
"
```

- [ ] **Step 4: Re-run ingest to clean up existing bad rows**

```powershell
.\run_pipeline.ps1 -Run meeting_minutes_ingest
.\run_pipeline.ps1 -Run meeting_minutes_extract
.\run_pipeline.ps1 -Run meeting_minutes_brief
```

- [ ] **Step 5: Verify action item count is reduced and no Q&A rows remain**

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
rows = c.execute(\"SELECT description FROM meeting_action_item WHERE description LIKE 'Question%' OR description LIKE 'Answer%'\").fetchall()
print('Bad rows remaining:', len(rows))
for r in rows[:5]: print(' ', r[0][:80])
c.close()
"
```

Expected: 0 bad rows.

- [ ] **Step 6: Commit**

```powershell
git add Reporting/meeting_minutes/scripts/meeting_minutes_ingest.py
git commit -m "fix(meeting-minutes): reject Q&A and header lines from action item parsing"
```

---

## Task 3: UI — Collapsible Series/Theme Filters + Search Bar Visibility

**Files:**
- Modify: `Reporting/platform_server/app.html` (lines ~6229, ~6481–6484, ~6500–6520, and the theme chips block)

**Changes:**
1. Add `seriesExpanded` and `themesExpanded` to `minutesState` (line 6229)
2. Wrap series pills in a collapsible container with toggle button
3. Wrap theme chips in a collapsible container with toggle button
4. Give search input a visible border, white/surface background, and clearer placeholder

- [ ] **Step 1: Add expanded flags to `minutesState` at line 6229**

Find:
```javascript
const minutesState = {
```

The object will have several existing keys. Add two new keys anywhere inside it:
```javascript
  seriesExpanded: false,
  themesExpanded: false,
```

- [ ] **Step 2: Make the search bar visually prominent**

Find the search input element (around line 6481):
```javascript
<input type="text" id="mm-search-input" placeholder="Search sessions, themes, summaries…"
  value="${esc(minutesState.searchQuery)}"
  oninput="minutesState.searchQuery=this.value;renderMinutes()"
  style="flex:1 1 380px;min-width:260px;box-sizing:border-box;padding:8px 12px;border:1px solid var(--pi-border);border-radius:var(--pi-r-md);background:var(--pi-surface);color:var(--pi-text);font-family:var(--pi-font);font-size:13px;outline:none">
```

Replace the `style` attribute value (keep all other attributes identical):
```javascript
<input type="text" id="mm-search-input" placeholder="Search sessions, themes, summaries…"
  value="${esc(minutesState.searchQuery)}"
  oninput="minutesState.searchQuery=this.value;renderMinutes()"
  style="flex:1 1 380px;min-width:260px;box-sizing:border-box;padding:8px 14px;border:2px solid var(--pi-accent);border-radius:var(--pi-r-md);background:var(--pi-surface);color:var(--pi-text);font-family:var(--pi-font);font-size:13px;font-weight:500;outline:none;transition:border-color var(--pi-duration-fast)">
```

- [ ] **Step 3: Wrap the series pills in a collapsible block**

Find the series pills section. It will look like this (around lines 6510–6520):
```javascript
t1 += `<div style="...">SERIES</div>`;
for (const series of recurringSeries) {
  const count = sessions.filter(s => s.series_key === series).length;
  t1 += `<button class="btn ${minutesState.seriesFilter===series?'btn-primary':'btn-secondary'}" style="font-size:11px"
    onclick="mmFilterSeries('${esc(series).replace(/'/g,"\\'")}')">${esc(series)} (${count})</button>`;
}
```

Replace the entire series section (the label div + the for-loop) with:
```javascript
t1 += `<div style="display:flex;align-items:center;gap:6px;flex-wrap:nowrap;margin-bottom:2px">
  <span style="font-size:10px;font-weight:700;letter-spacing:.06em;color:var(--text-m);text-transform:uppercase">Series</span>
  <button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4"
    onclick="minutesState.seriesExpanded=!minutesState.seriesExpanded;renderMinutes()">
    ${minutesState.seriesExpanded ? '▴ hide' : '▾ ' + recurringSeries.length}
  </button>
  ${minutesState.seriesFilter ? `<button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4;color:var(--pi-accent)" onclick="mmFilterSeries('')">✕ clear</button>` : ''}
</div>`;
if (minutesState.seriesExpanded) {
  for (const series of recurringSeries) {
    const count = sessions.filter(s => s.series_key === series).length;
    t1 += `<button class="btn ${minutesState.seriesFilter===series?'btn-primary':'btn-secondary'}" style="font-size:11px"
      onclick="mmFilterSeries('${esc(series).replace(/'/g,"\\'")}')">${esc(series)} (${count})</button>`;
  }
}
```

- [ ] **Step 4: Wrap the themes chips in a collapsible block**

Find the themes section. It will have a `THEMES` label and a loop over themes. Apply the same pattern:

```javascript
t1 += `<div style="display:flex;align-items:center;gap:6px;flex-wrap:nowrap;margin-bottom:2px">
  <span style="font-size:10px;font-weight:700;letter-spacing:.06em;color:var(--text-m);text-transform:uppercase">Themes</span>
  <button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4"
    onclick="minutesState.themesExpanded=!minutesState.themesExpanded;renderMinutes()">
    ${minutesState.themesExpanded ? '▴ hide' : '▾ ' + themes.length}
  </button>
  ${minutesState.themeFilter ? `<button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4;color:var(--pi-accent)" onclick="mmFilterTheme('')">✕ clear</button>` : ''}
</div>`;
if (minutesState.themesExpanded) {
  // existing theme chip rendering loop goes here unchanged
}
```

- [ ] **Step 5: Reload the Meeting Insights page and verify**

- Series section shows "Series ▾ 12" (or actual count) — collapsed by default
- Click toggle → pills expand
- Theme section same behavior
- Search bar shows blue accent border
- Active filter shows "✕ clear" button

- [ ] **Step 6: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(meeting-insights): collapsible series/theme filters, prominent search bar"
```

---

## Task 4: UI — Clickable JIRA IDs

**Files:**
- Modify: `Reporting/meeting_minutes/config/meeting_minutes_config.json` (add `jira_base_url`)
- Modify: `Reporting/platform_server/app.html` (lines ~6637 and ~6428)
- Modify: `Reporting/platform_server.py` (pass `jira_base_url` to the meeting minutes payload)

**Note:** The JIRA base URL must come from config so it's not hard-coded in the HTML. The server reads it when building the minutes payload.

- [ ] **Step 1: Add `jira_base_url` to meeting_minutes_config.json**

Find `meeting_minutes_config.json`. Add a new top-level key:
```json
{
  "version": "1.0.0",
  "jira_base_url": "https://bios-erp.atlassian.net",
  ...
}
```

Replace `https://bios-erp.atlassian.net` with the actual JIRA instance URL. Check existing code for the URL — search `platform_server.py` for any existing JIRA URL reference:
```powershell
Select-String -Path "Reporting\platform_server.py" -Pattern "atlassian|jira.*http" | Select-Object -First 5
```

- [ ] **Step 2: Find where `platform_server.py` loads the meeting minutes config and passes data to the frontend**

```powershell
Select-String -Path "Reporting\platform_server.py" -Pattern "meeting_minutes_config|mm_config|jira_base" | Select-Object -First 10
```

In the function that builds the meeting minutes API response (likely a `/api/meeting-minutes` GET handler), load `jira_base_url` from config and include it in the response payload:

```python
import json
from pathlib import Path

# Inside the meeting minutes API handler, after loading existing config:
mm_config_path = root / "meeting_minutes" / "config" / "meeting_minutes_config.json"
mm_cfg = json.loads(mm_config_path.read_text(encoding="utf-8")) if mm_config_path.exists() else {}
jira_base_url = mm_cfg.get("jira_base_url", "")

# Include in the returned payload dict:
payload["jira_base_url"] = jira_base_url
```

- [ ] **Step 3: In `app.html`, pass `jira_base_url` into the render context**

Find where the meeting minutes data is fetched and stored (search for `minutesData` or the fetch call to `/api/meeting-minutes`). Ensure `jira_base_url` is accessible in the render scope, e.g.:
```javascript
const jiraBase = (minutesData.jira_base_url || '').replace(/\/$/, '');
```

Place this near the top of `renderMinutes()` or the action item render function.

- [ ] **Step 4: Replace the JIRA chip span with an anchor tag in the action item table row**

Find (around line 6637):
```javascript
<td>${a.linked_jira_key ? `<span class="mm-chip mm-jira-chip">${esc(a.linked_jira_key)}</span>` : ''}</td>
```

Replace with:
```javascript
<td>${a.linked_jira_key ? (jiraBase ? `<a href="${jiraBase}/browse/${esc(a.linked_jira_key)}" target="_blank" rel="noopener" class="mm-chip mm-jira-chip" style="text-decoration:none">${esc(a.linked_jira_key)}</a>` : `<span class="mm-chip mm-jira-chip">${esc(a.linked_jira_key)}</span>`) : ''}</td>
```

- [ ] **Step 5: Apply the same change to the session detail view (around line 6428)**

Search for the second occurrence of `mm-jira-chip` in `app.html` and apply the same anchor pattern.

- [ ] **Step 6: Verify in browser**

- JIRA chip in Action Item Tracker is a clickable link
- Opens correct JIRA issue URL in new tab
- Falls back to plain chip if `jira_base_url` is empty

- [ ] **Step 7: Commit**

```powershell
git add Reporting/meeting_minutes/config/meeting_minutes_config.json
git add Reporting/platform_server.py
git add Reporting/platform_server/app.html
git commit -m "feat(meeting-insights): clickable JIRA ID chips linking to JIRA instance"
```

---

## Task 5: DB Migration — Action Item Completion Columns

**Files:**
- Create: `Reporting/shared/migrations/0016_action_item_completion.sql`

**Purpose:** Add completion tracking columns to `meeting_action_item` and create the AI qualification cache table. Migrations are applied by the orchestrator or `shared_lib` on startup.

- [ ] **Step 1: Create the migration file**

Create `Reporting/shared/migrations/0016_action_item_completion.sql` with exactly this content:

```sql
-- Migration 0016: action item completion detection
-- closed_by: which signal closed the item (jira | ai | manual)
-- closed_signal: evidence text (JIRA key, session title, or "manual")
-- closed_date: ISO date when closed
-- manual_override: 1 = human decision; pipeline skips this item unconditionally

ALTER TABLE meeting_action_item ADD COLUMN closed_by       TEXT;
ALTER TABLE meeting_action_item ADD COLUMN closed_signal   TEXT;
ALTER TABLE meeting_action_item ADD COLUMN closed_date     TEXT;
ALTER TABLE meeting_action_item ADD COLUMN manual_override INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS mm_qualify_session_cache (
    session_id    INTEGER NOT NULL,
    item_ids_hash TEXT    NOT NULL,
    result_json   TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (session_id, item_ids_hash)
);
```

- [ ] **Step 2: Apply the migration**

Check how existing migrations are applied in this project:
```powershell
Select-String -Path "Reporting\shared\scripts\shared_lib.py" -Pattern "migration|0015|apply_migration" | Select-Object -First 10
```

Then apply it (likely one of these patterns):
```powershell
# Option A — run pipeline (migrations auto-applied on startup):
.\run_pipeline.ps1 -Run meeting_minutes_ingest

# Option B — apply directly:
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
c.executescript(open('shared/migrations/0016_action_item_completion.sql').read())
c.commit(); c.close(); print('done')
"
```

- [ ] **Step 3: Verify columns exist**

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
cols = [r[1] for r in c.execute('PRAGMA table_info(meeting_action_item)').fetchall()]
print('Has closed_by:', 'closed_by' in cols)
print('Has manual_override:', 'manual_override' in cols)
tables = [r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()]
print('Has cache table:', 'mm_qualify_session_cache' in tables)
c.close()
"
```

Expected: all three `True`.

- [ ] **Step 4: Commit**

```powershell
git add Reporting/shared/migrations/0016_action_item_completion.sql
git commit -m "feat(meeting-minutes): migration 0016 — action item completion columns + qualify cache table"
```

---

## Task 6: Register `meeting_minutes_qualify` Task in AI Models Config

**Files:**
- Modify: `Reporting/shared/config/ai_models.json`

**Purpose:** The qualify script calls `ai_call(task="meeting_minutes_qualify", ...)`. Without this entry, `ai_client.py` falls back to the default Haiku model — still correct, but explicit is better and allows future tuning.

- [ ] **Step 1: Add the task entry to `ai_models.json`**

Open `Reporting/shared/config/ai_models.json`. Find the `"tasks"` block. Add this entry (after `"meeting_minutes_brief"`, keeping JSON valid):

```json
"meeting_minutes_qualify": {
  "model": "claude-haiku-4-5-20251001",
  "max_tokens": 1024,
  "description": "Action item completion detection — evaluates subsequent sessions for closure evidence"
},
```

- [ ] **Step 2: Verify JSON is valid**

```powershell
python -c "import json; json.load(open('shared/config/ai_models.json')); print('valid')"
```

- [ ] **Step 3: Commit**

```powershell
git add Reporting/shared/config/ai_models.json
git commit -m "feat(meeting-minutes): register meeting_minutes_qualify Haiku task in ai_models.json"
```

---

## Task 7: New Pipeline Script — `meeting_minutes_qualify.py`

**Files:**
- Create: `Reporting/meeting_minutes/scripts/meeting_minutes_qualify.py`

**Interfaces:**
- Consumes: `meeting_action_item` (status, manual_override, linked_jira_key, last_seen_date), `issue_current` (issue_key, status), `meeting_session` (id, title, session_date, raw_text), `mm_qualify_session_cache`
- Produces: updates `meeting_action_item.status`, `.closed_by`, `.closed_signal`, `.closed_date`; writes `mm_qualify_session_cache` rows

- [ ] **Step 1: Create the script**

Create `Reporting/meeting_minutes/scripts/meeting_minutes_qualify.py` with the following content:

```python
"""meeting_minutes_qualify.py — Stage 4: action item completion detection.

Two passes:
  1. JIRA signal  — join against issue_current; free, no AI cost.
  2. AI signal    — Haiku evaluates subsequent sessions for closure evidence;
                    cached by SHA256(sorted_item_ids + session_id).

Retroactive: applies to all open action items in the DB, not just new ones.
Items with manual_override=1 are skipped unconditionally in both passes.

Usage
-----
    python meeting_minutes_qualify.py [--root <Reporting/>] [--dry-run] [--force]

    --force   Clear the AI cache before running (forces full re-evaluation).
"""

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path bootstrap — same pattern as other meeting_minutes scripts
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

try:
    from ai_client import call as ai_call, AIUnavailableError  # noqa: E402
    _AI_AVAILABLE = True
except ImportError:
    _AI_AVAILABLE = False

SCRIPT_NAME = "meeting_minutes_qualify"
_DB_PATH = _REPORTING_ROOT / "shared" / "db" / "reporting.db"

_JIRA_CLOSED_STATUSES = {"Done", "Closed", "Resolved", "Won't Do", "Duplicate"}

_QUALIFY_SYSTEM = (
    "You are a meeting analyst. Determine which action items were resolved based on "
    "meeting session content. Respond ONLY with valid JSON — no explanation, no markdown."
)

_QUALIFY_PROMPT = """\
Review this meeting session and determine which open action items were confirmed as \
completed, resolved, or no longer needed.

Session: {session_title} ({session_date})

Content:
{session_content}

Open action items to evaluate (evaluate ALL of them):
{items_json}

Return a JSON array with one entry per action item:
[{{"id": <integer>, "completed": true|false, "evidence": "<direct quote or empty string>"}}]

Rules:
- Mark completed=true ONLY if the session explicitly confirms the item is done, \
resolved, or no longer applicable.
- If uncertain, mark completed=false.
- Include ALL item IDs in the response, even those not completed.
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _today() -> str:
    return date.today().isoformat()


def _cache_key(session_id: int, item_ids: list) -> str:
    payload = json.dumps(
        {"session_id": session_id, "item_ids": sorted(item_ids)}, sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _pass1_jira(conn: sqlite3.Connection, dry_run: bool) -> int:
    """Close action items whose linked JIRA issue is Done/Closed/Resolved."""
    placeholders = ",".join("?" * len(_JIRA_CLOSED_STATUSES))
    rows = conn.execute(
        f"""
        SELECT mai.id, mai.linked_jira_key
          FROM meeting_action_item mai
          JOIN issue_current ic ON mai.linked_jira_key = ic.issue_key
         WHERE ic.status IN ({placeholders})
           AND mai.status != 'closed'
           AND mai.manual_override = 0
        """,
        list(_JIRA_CLOSED_STATUSES),
    ).fetchall()

    count = 0
    for row in rows:
        print(
            f"[{SCRIPT_NAME}] JIRA signal: item {row['id']} → closed via {row['linked_jira_key']}",
            flush=True,
        )
        if not dry_run:
            conn.execute(
                """
                UPDATE meeting_action_item
                   SET status='closed', closed_by='jira',
                       closed_signal=?, closed_date=?
                 WHERE id=? AND manual_override=0
                """,
                (row["linked_jira_key"], _today(), row["id"]),
            )
        count += 1

    if not dry_run and count:
        conn.commit()
    return count


def _pass2_ai(conn: sqlite3.Connection, dry_run: bool) -> int:
    """Close action items confirmed as resolved by subsequent session AI analysis."""
    if not _AI_AVAILABLE:
        print(f"[{SCRIPT_NAME}] AI pass: ai_client not available — skipping", flush=True)
        return 0

    open_items = conn.execute(
        """
        SELECT id, description, last_seen_date
          FROM meeting_action_item
         WHERE status = 'open'
           AND manual_override = 0
           AND closed_by IS NULL
        """
    ).fetchall()

    if not open_items:
        print(f"[{SCRIPT_NAME}] AI pass: no open items to evaluate", flush=True)
        return 0

    min_date = min(
        (r["last_seen_date"] for r in open_items if r["last_seen_date"]),
        default=None,
    )
    if not min_date:
        print(f"[{SCRIPT_NAME}] AI pass: no last_seen_date on open items — skipping", flush=True)
        return 0

    subsequent_sessions = conn.execute(
        """
        SELECT id, title, session_date, raw_text
          FROM meeting_session
         WHERE session_date > ?
         ORDER BY session_date ASC
        """,
        (min_date,),
    ).fetchall()

    if not subsequent_sessions:
        print(f"[{SCRIPT_NAME}] AI pass: no subsequent sessions found", flush=True)
        return 0

    print(
        f"[{SCRIPT_NAME}] AI pass: {len(open_items)} open items × "
        f"{len(subsequent_sessions)} subsequent sessions",
        flush=True,
    )

    count = 0
    for session in subsequent_sessions:
        eligible = [
            r for r in open_items
            if r["last_seen_date"] and r["last_seen_date"] < session["session_date"]
        ]
        if not eligible:
            continue

        item_ids = [r["id"] for r in eligible]
        ck = _cache_key(session["id"], item_ids)

        cached = conn.execute(
            "SELECT result_json FROM mm_qualify_session_cache WHERE session_id=? AND item_ids_hash=?",
            (session["id"], ck),
        ).fetchone()

        if cached:
            print(
                f"[{SCRIPT_NAME}] AI pass: cache hit — session {session['id']} ({session['session_date']})",
                flush=True,
            )
            try:
                results = json.loads(cached["result_json"])
            except json.JSONDecodeError:
                results = []
        else:
            items_json = json.dumps(
                [{"id": r["id"], "description": r["description"]} for r in eligible],
                indent=2,
            )
            content = (session["raw_text"] or "")[:6000]
            prompt = _QUALIFY_PROMPT.format(
                session_title=session["title"] or "",
                session_date=session["session_date"] or "",
                session_content=content,
                items_json=items_json,
            )
            try:
                ai_result = ai_call(
                    task="meeting_minutes_qualify",
                    messages=[{"role": "user", "content": prompt}],
                    system=_QUALIFY_SYSTEM,
                )
                results = json.loads(ai_result.content)
            except AIUnavailableError as e:
                print(f"[{SCRIPT_NAME}] AI pass: AI unavailable for session {session['id']}: {e}", flush=True)
                continue
            except (json.JSONDecodeError, ValueError) as e:
                print(f"[{SCRIPT_NAME}] AI pass: JSON parse error for session {session['id']}: {e}", flush=True)
                continue

            if not dry_run:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO mm_qualify_session_cache
                        (session_id, item_ids_hash, result_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session["id"], ck, json.dumps(results), _today()),
                )

        for entry in results:
            if not entry.get("completed"):
                continue
            item_id = entry.get("id")
            evidence = (entry.get("evidence") or session["title"] or "").strip()
            print(
                f"[{SCRIPT_NAME}] AI signal: item {item_id} → closed via session {session['id']}",
                flush=True,
            )
            if not dry_run:
                conn.execute(
                    """
                    UPDATE meeting_action_item
                       SET status='closed', closed_by='ai',
                           closed_signal=?, closed_date=?
                     WHERE id=? AND manual_override=0 AND status='open'
                    """,
                    (evidence, _today(), item_id),
                )
            count += 1

        if not dry_run:
            conn.commit()

    return count


def main() -> int:
    ap = argparse.ArgumentParser(description="Qualify meeting action item completion.")
    ap.add_argument("--root", default=None, help="Path to Reporting/ root (auto-detected if omitted)")
    ap.add_argument("--dry-run", action="store_true", help="Read-only — print what would change")
    ap.add_argument("--force", action="store_true", help="Clear AI cache before running")
    args = ap.parse_args()

    conn = _connect()

    if args.force:
        conn.execute("DELETE FROM mm_qualify_session_cache")
        conn.commit()
        print(f"[{SCRIPT_NAME}] --force: AI qualify cache cleared", flush=True)

    j_count = _pass1_jira(conn, args.dry_run)
    ai_count = _pass2_ai(conn, args.dry_run)

    if args.dry_run:
        print(f"[{SCRIPT_NAME}] dry-run complete — would close: JIRA={j_count}, AI={ai_count}", flush=True)
    else:
        print(f"[{SCRIPT_NAME}] done — JIRA closed: {j_count}, AI closed: {ai_count}", flush=True)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: Dry-run verify it runs without error**

```powershell
cd Reporting
python meeting_minutes/scripts/meeting_minutes_qualify.py --dry-run
```

Expected: prints summary with no Python errors. JIRA and AI counts may be 0 if `issue_current` has no closed items or no subsequent sessions yet.

- [ ] **Step 3: Run for real (retroactive sweep)**

```powershell
python meeting_minutes/scripts/meeting_minutes_qualify.py
```

Watch for: `JIRA signal:` and `AI signal:` lines. First run will call Haiku for each subsequent session with open items.

- [ ] **Step 4: Verify results in DB**

```powershell
python -c "
import sqlite3
c = sqlite3.connect('shared/db/reporting.db')
rows = c.execute(\"SELECT closed_by, COUNT(*) FROM meeting_action_item WHERE status='closed' GROUP BY closed_by\").fetchall()
for r in rows: print(dict(r))
cached = c.execute('SELECT COUNT(*) FROM mm_qualify_session_cache').fetchone()[0]
print('Cache rows:', cached)
c.close()
"
```

- [ ] **Step 5: Commit**

```powershell
git add Reporting/meeting_minutes/scripts/meeting_minutes_qualify.py
git commit -m "feat(meeting-minutes): add meeting_minutes_qualify.py — JIRA + AI action item completion detection"
```

---

## Task 8: Register qualify Script in Orchestrator

**Files:**
- Modify: `Reporting/orchestrator/config/orchestrator_config.json`

**Purpose:** Add `meeting_minutes_qualify` as order 4, depending on `meeting_minutes_brief`.

- [ ] **Step 1: Find the `meeting_minutes_brief` entry in orchestrator_config.json**

It ends at order 3. Locate the closing `}` of its entry and add the new entry immediately after, before the next step.

- [ ] **Step 2: Add the qualify step**

Insert this JSON object (inside the `"steps"` array, after the `meeting_minutes_brief` entry):

```json
{
  "id": "meeting_minutes_qualify",
  "label": "Meeting Minutes — Action Item Qualify",
  "enabled": true,
  "order": 4,
  "script": "meeting_minutes/scripts/meeting_minutes_qualify.py",
  "args": ["--root", "{{REPORTING_ROOT}}"],
  "env_file": ".env",
  "depends_on": ["meeting_minutes_brief"],
  "_notes": "Stage 4: close open action items detected via JIRA status (free) or Haiku AI analysis of subsequent sessions (cached). Retroactive on first run. Skips manual_override=1 items."
}
```

**Important:** Verify the existing step that was at order 4 (if any) is shifted to order 5+ to avoid conflicts. Check:
```powershell
Select-String -Path "Reporting\orchestrator\config\orchestrator_config.json" -Pattern '"order": 4'
```

- [ ] **Step 3: Validate JSON**

```powershell
python -c "import json; json.load(open('Reporting/orchestrator/config/orchestrator_config.json')); print('valid')"
```

- [ ] **Step 4: Test orchestrator picks it up**

```powershell
.\run_pipeline.ps1 -DryRun
```

Look for `Meeting Minutes — Action Item Qualify` in the dry-run step list.

- [ ] **Step 5: Commit**

```powershell
git add Reporting/orchestrator/config/orchestrator_config.json
git commit -m "feat(meeting-minutes): register meeting_minutes_qualify in orchestrator at order 4"
```

---

## Task 9: API — Manual Override Endpoint

**Files:**
- Modify: `Reporting/platform_server.py`

**Purpose:** Allow the UI to mark an action item closed (manual) or re-open it. Sets `manual_override=1` in both directions so the pipeline never overrides the human decision.

- [ ] **Step 1: Find a good insertion point in platform_server.py**

Search for the meeting minutes API section:
```powershell
Select-String -Path "Reporting\platform_server.py" -Pattern "meeting.minutes|meeting_minutes" | Select-Object LineNumber, Line | Select-Object -First 20
```

Find the last meeting-minutes-related route and insert the new route after it.

- [ ] **Step 2: Add the PATCH route**

Add the following route. Match the exact import and async pattern used by existing routes in the file (check whether `from datetime import date` is already imported at the top; add it if not):

```python
@app.patch("/api/meeting-minutes/action-items/{item_id}/status")
async def api_mm_action_item_status(request: Request):
    """Mark a meeting action item closed (manual) or re-open it.
    Sets manual_override=1 so the pipeline never touches this item again.
    """
    try:
        item_id = int(request.path_params["item_id"])
    except (KeyError, ValueError):
        return JSONResponse({"ok": False, "error": "invalid item_id"}, status_code=400)

    body = await request.json()
    new_status = body.get("status")
    if new_status not in ("open", "closed"):
        return JSONResponse(
            {"ok": False, "error": "status must be 'open' or 'closed'"},
            status_code=400,
        )

    db_path = root / "shared" / "db" / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    row = conn.execute(
        "SELECT id FROM meeting_action_item WHERE id=?", (item_id,)
    ).fetchone()
    if not row:
        conn.close()
        return JSONResponse({"ok": False, "error": "action item not found"}, status_code=404)

    today = date.today().isoformat()
    if new_status == "closed":
        conn.execute(
            """
            UPDATE meeting_action_item
               SET status='closed', closed_by='manual',
                   closed_signal='manual', closed_date=?,
                   manual_override=1
             WHERE id=?
            """,
            (today, item_id),
        )
    else:  # re-open
        conn.execute(
            """
            UPDATE meeting_action_item
               SET status='open', closed_by=NULL,
                   closed_signal=NULL, closed_date=NULL,
                   manual_override=1
             WHERE id=?
            """,
            (item_id,),
        )

    conn.commit()
    conn.close()
    return JSONResponse({"ok": True, "id": item_id, "status": new_status})
```

**Note on imports:** The file likely already imports `sqlite3`, `JSONResponse`, and `Request`. If `date` is not imported, add `from datetime import date` near the top with other datetime imports.

- [ ] **Step 3: Verify the route is reachable**

Start the platform server (or use the existing dev server if running) and test:

```powershell
# Get a real action item ID first:
python -c "import sqlite3; c=sqlite3.connect('shared/db/reporting.db'); r=c.execute('SELECT id FROM meeting_action_item WHERE status=? LIMIT 1',('open',)).fetchone(); print(r[0] if r else 'none'); c.close()"

# Test the PATCH endpoint (replace 123 with actual ID):
python -c "
import urllib.request, json
data = json.dumps({'status':'closed'}).encode()
req = urllib.request.Request('http://localhost:5000/api/meeting-minutes/action-items/123/status', data=data, headers={'Content-Type':'application/json'}, method='PATCH')
resp = urllib.request.urlopen(req)
print(resp.read().decode())
"
```

Expected: `{"ok": true, "id": 123, "status": "closed"}`

- [ ] **Step 4: Verify manual_override persisted**

```powershell
python -c "import sqlite3; c=sqlite3.connect('shared/db/reporting.db'); r=c.execute('SELECT status,closed_by,manual_override FROM meeting_action_item WHERE id=123').fetchone(); print(r); c.close()"
```

Expected: `('closed', 'manual', 1)`

- [ ] **Step 5: Commit**

```powershell
git add Reporting/platform_server.py
git commit -m "feat(meeting-minutes): PATCH endpoint for manual action item completion override"
```

---

## Task 10: UI — Completion Badges and Manual Toggle

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Purpose:** Show `closed_by` badges (JIRA/AI/Manual) on closed rows, add "Mark complete" / "Re-open" toggle per row, ensure the API response refreshes the table.

The platform server must return `closed_by`, `closed_signal`, `closed_date`, and `manual_override` in the action items API response. Verify this first.

- [ ] **Step 1: Ensure the action items API returns new columns**

In `platform_server.py`, find the query that fetches action items for the meeting minutes API. Verify (or add) that it selects `closed_by`, `closed_signal`, `closed_date`, `manual_override`:

```powershell
Select-String -Path "Reporting\platform_server.py" -Pattern "SELECT.*meeting_action_item|FROM meeting_action_item" | Select-Object -First 10
```

If the SELECT uses `*`, the columns will come through automatically after the migration. If it's explicit, add the four new columns.

- [ ] **Step 2: Add `mmClosedByBadge()` helper function in app.html**

Find the area where other `mm*` helper functions are defined (search for `function mmPrioBadge` or `mmRecurBadge`). Add this new helper immediately after:

```javascript
function mmClosedByBadge(closedBy, closedSignal) {
  if (!closedBy) return '';
  const labels = { jira: 'JIRA', ai: 'AI', manual: 'Manual' };
  const colors = {
    jira: 'background:oklch(0.88 0.08 222);color:oklch(0.35 0.15 222)',
    ai:   'background:oklch(0.88 0.08 280);color:oklch(0.35 0.15 280)',
    manual: 'background:var(--pi-surface-raised);color:var(--text-m)',
  };
  const label = labels[closedBy] || closedBy;
  const style = colors[closedBy] || colors.manual;
  const title = closedSignal ? `title="${esc(closedSignal)}"` : '';
  return `<span class="mm-chip" style="font-size:10px;${style}" ${title}>${label}</span>`;
}
```

- [ ] **Step 3: Add the manual toggle button helper**

Add immediately after `mmClosedByBadge`:

```javascript
function mmStatusToggle(actionId, currentStatus) {
  if (currentStatus === 'closed') {
    return `<button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4"
      onclick="mmToggleActionStatus(${actionId},'open')">Re-open</button>`;
  }
  return `<button class="btn btn-secondary" style="font-size:10px;padding:2px 8px;line-height:1.4"
    onclick="mmToggleActionStatus(${actionId},'closed')">Mark done</button>`;
}
```

- [ ] **Step 4: Add the `mmToggleActionStatus` async function**

Add this function in the JS section (near other `mm*` functions):

```javascript
async function mmToggleActionStatus(actionId, newStatus) {
  try {
    const res = await fetch(`/api/meeting-minutes/action-items/${actionId}/status`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: newStatus }),
    });
    const data = await res.json();
    if (!data.ok) { console.error('mmToggleActionStatus error:', data.error); return; }
    // Re-fetch minutes data and re-render
    await loadMinutesData();
    renderMinutes();
  } catch (e) {
    console.error('mmToggleActionStatus fetch error:', e);
  }
}
```

*(If `loadMinutesData()` has a different name in this codebase, find the actual fetch function and call it here instead.)*

- [ ] **Step 5: Update the action item table row template to include badge + toggle**

Find the action item row template (around line 6631):
```javascript
  t2 += `<tr>
    <td style="font-size:11px;white-space:nowrap">${esc(a.owner||'—')}</td>
    <td style="max-width:320px;..."><span ...>${esc(a.description||'')}</span></td>
    <td>${mmPrioBadge(a.inferred_priority)}</td>
    <td style="font-size:11px;...">${esc(a.first_seen_date||'—')}</td>
    <td style="font-size:11px;...">${esc(a.last_seen_date||'—')}</td>
    <td>${mmRecurBadge(a.recurrence_count)}</td>
    <td>${a.linked_jira_key ? `<span class="mm-chip mm-jira-chip">...` : ''}</td>
  </tr>`;
```

Replace with (keep the JIRA chip change from Task 4 intact):
```javascript
  t2 += `<tr>
    <td style="font-size:11px;white-space:nowrap">${esc(a.owner||'—')}</td>
    <td style="max-width:320px;white-space:normal;overflow-wrap:anywhere"><span class="mm-session-excerpt" style="display:block;-webkit-line-clamp:3">${esc(a.description||'')}</span></td>
    <td>${mmPrioBadge(a.inferred_priority)}</td>
    <td style="font-size:11px;color:var(--text-m);white-space:nowrap">${esc(a.first_seen_date||'—')}</td>
    <td style="font-size:11px;color:var(--text-m);white-space:nowrap">${esc(a.last_seen_date||'—')}</td>
    <td>${mmRecurBadge(a.recurrence_count)}</td>
    <td>${a.linked_jira_key ? (jiraBase ? `<a href="${jiraBase}/browse/${esc(a.linked_jira_key)}" target="_blank" rel="noopener" class="mm-chip mm-jira-chip" style="text-decoration:none">${esc(a.linked_jira_key)}</a>` : `<span class="mm-chip mm-jira-chip">${esc(a.linked_jira_key)}</span>`) : ''}</td>
    <td>${mmClosedByBadge(a.closed_by, a.closed_signal)}</td>
    <td>${mmStatusToggle(a.id, a.status)}</td>
  </tr>`;
```

- [ ] **Step 6: Add two column headers to the action item table**

Find the `<tr>` with table headers in the action item tracker. Add after the existing JIRA header:
```javascript
<th style="...">Closed by</th>
<th style="...">Action</th>
```

Match the exact `th` style from adjacent columns.

- [ ] **Step 7: Verify in browser**

- Open Action Item Tracker
- Closed items (from Task 7's qualify run) show JIRA/AI badge with tooltip
- Open items show "Mark done" button
- Click "Mark done" → row updates to closed with Manual badge
- Click "Re-open" → row reverts to open
- Reload page → state persists

- [ ] **Step 8: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(meeting-insights): completion badges and manual override toggle in Action Item Tracker"
```

---

## Self-Review Checklist

- [x] Item 1 (new minutes ingest) — Task 1
- [x] Item 2 (collapsible series/theme filters) — Task 3
- [x] Item 3 (search bar visibility) — Task 3
- [x] Item 4 (completion detection — migration) — Task 5
- [x] Item 4 (completion detection — AI models config) — Task 6
- [x] Item 4 (completion detection — pipeline script) — Task 7
- [x] Item 4 (completion detection — orchestrator registration) — Task 8
- [x] Item 4 (completion detection — API) — Task 9
- [x] Item 4 (completion detection — UI badges + toggle) — Task 10
- [x] Item 5 (parsing fix) — Task 2
- [x] Item 6 (clickable JIRA IDs) — Task 4
- [x] Retroactive sweep — covered in Task 7 (qualify runs on all open items regardless of ingest date)
- [x] manual_override=1 persists in both close and re-open directions — Task 9 + Task 7 design
- [x] Cache table prevents repeated AI calls on same session — Task 5 migration + Task 7 script
- [x] First run cost note in spec reflected — Task 7 prints item × session count before AI pass
