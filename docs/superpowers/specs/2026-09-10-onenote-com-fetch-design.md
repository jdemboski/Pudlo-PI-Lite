# OneNote COM Fetch — Design Spec

**Date:** 2026-09-10  
**Status:** Approved  
**Scope:** Stage 0 fetch script that pulls new meeting minutes pages from OneNote via Windows COM into `meeting_minutes/inputs/`, enabling incremental automated ingestion without Azure AD registration.

---

## Problem

The meeting minutes pipeline requires manual HTML exports from OneNote before each ingest run. There is no Azure AD app registration available in the Deloitte tenant, so Graph API is not viable for v1.

---

## Solution

A new `meeting_minutes_fetch.py` script (Stage 0) connects to the locally-installed OneNote application via Windows COM (`pywin32`), walks the notebook hierarchy to the configured section, filters pages by a persisted date watermark, and exports new pages as HTML directly into `inputs/`. The existing 3-stage pipeline (ingest → extract → brief) runs unchanged after this step.

---

## Target OneNote Structure

- **Notebook:** `Sherwin Williams BIOS BTO`
- **Section:** `Client Meetings`

Both are stored in config so they can be changed without touching the script.

---

## Architecture

```text
[OneNote App] ──COM──► meeting_minutes_fetch.py
                              │
                    ┌─────────▼──────────┐
                    │  fetch_watermark.json  │  (persisted watermark)
                    └─────────┬──────────┘
                              │ pages newer than watermark
                    ┌─────────▼──────────┐
                    │  inputs/*.html      │  (existing + new files)
                    └─────────┬──────────┘
                              │
              ┌───────────────┼───────────────┐
              ▼               ▼               ▼
        ingest.py       extract.py        brief.py
       (unchanged)     (unchanged)      (unchanged)
```

---

## New File

### `Reporting/meeting_minutes/scripts/meeting_minutes_fetch.py`

**Responsibilities:**

1. Load config (`meeting_minutes_config.json`) and resolve `inputs/` dir
2. Resolve watermark (see Watermark Logic below)
3. Connect to OneNote via `win32com.client.Dispatch("OneNote.Application")`
4. Call `GetHierarchy("", hsNotebooks)` → parse XML → locate notebook by `name`
5. Call `GetHierarchy(notebook_id, hsSections)` → locate section by `name`
6. Call `GetHierarchy(section_id, hsPages)` → get all pages with `dateTime` + `name`
7. Filter: keep pages where `dateTime > watermark_date`
8. For each new page:
   - Derive filename: `{M-D} {sanitized_title}.html` from `dateTime` and `name`
   - Skip if file already exists in `inputs/` (idempotent)
   - Call `onenote.Publish(page_id, abs_output_path, pfHTML=7, "")`
   - Log: `[meeting_minutes_fetch] Exported: {filename}`
9. Update `fetch_watermark.json` with `watermark_date` = max `dateTime` of fetched pages
10. Print summary: `[meeting_minutes_fetch] Fetched {n} new pages`
11. Exit 0

**CLI:**

```sh
python meeting_minutes/scripts/meeting_minutes_fetch.py [--root <Reporting/>] [--dry-run]
```

`--dry-run`: lists pages that would be exported without writing any files or updating the watermark.

---

## Watermark Logic

### First run (no `fetch_watermark.json` exists)

- Scan all `.html` / `.htm` files in `inputs/`
- Take `max(os.path.getmtime(...))` across all files
- Use that timestamp as `watermark_date`
- This ensures existing files are the baseline — nothing older gets re-pulled

### Subsequent runs

- Read `watermark_date` from `fetch_watermark.json`
- After a successful fetch, update `watermark_date` to the `createdDateTime` of the newest page pulled (uses OneNote's dates, not wall-clock time)

### Watermark file location

`Reporting/meeting_minutes/outputs/fetch_watermark.json`

```json
{
  "watermark_date": "2026-09-01T14:32:00Z",
  "last_fetch_at": "2026-09-10T09:15:00Z",
  "pages_fetched_last_run": 3
}
```

---

## File Naming

- Source fields: `dateTime` (ISO 8601) + `name` (page title) from OneNote page XML
- Date prefix: parse `dateTime` → `{month}-{day}` (no zero-padding, matches existing convention: `9-1`, `8-27`)
- Title: strip characters illegal on Windows filesystems (`\ / : * ? " < > |`), collapse whitespace
- Extension: `.html`
- Example: `9-10 BIOS Program Ops Update.html`
- Collision: if derived filename already exists, skip (do not overwrite)

---

## Error Handling

| Condition | Behaviour |
| --- | --- |
| `win32com` not installed | Print install instruction (`pip install pywin32`), exit 1 |
| OneNote COM dispatch fails | Print "Open OneNote and ensure the notebook is synced", exit 1 |
| Notebook name not found | Print available notebook names, exit 1 |
| Section name not found | Print available section names in that notebook, exit 1 |
| Individual page export fails | Log warning with page title, continue — partial success is valid |
| `inputs/` dir missing | Create it |
| No new pages found | Log "No new pages since {watermark_date}", exit 0 (not exit 2) |

---

## Config Changes

Add `com_api` block to `meeting_minutes/config/meeting_minutes_config.json`:

```json
"com_api": {
  "enabled": true,
  "notebook_name": "Sherwin Williams BIOS BTO",
  "section_names": ["Client Meetings"]
}
```

`section_names` is a list so additional sections (e.g. "Leadership Meetings") can be added later without code changes.

---

## Orchestrator Changes

Add one new step in `orchestrator/config/orchestrator_config.json` before the existing `meeting_minutes_ingest` step:

```json
{
  "id": "meeting_minutes_fetch",
  "label": "OneNote Fetch",
  "script": "meeting_minutes/scripts/meeting_minutes_fetch.py",
  "order": 0,
  "enabled": true,
  "exit_2_is_warning": false
}
```

Step IDs are stable — do not rename.

---

## Dependencies

- `pywin32` — Windows COM bridge. Add to `requirements.txt`.
- OneNote must be installed and open with the target notebook synced before the script runs.

---

## Testing

- **Unit:** mock `win32com.client.Dispatch` to return a fake COM object with canned XML; verify watermark logic, filename derivation, skip-if-exists behaviour, and error branches
- **Integration / manual:** run `--dry-run` against live OneNote to confirm page discovery before first real export
- No new DB schema; no changes to existing tests

---

## Out of Scope (v1)

- Graph API / Azure AD auth
- Interactive page selection UI
- Section group traversal (top-level sections only)
- Handling duplicate page titles on the same date (last-writer wins via skip-if-exists)
