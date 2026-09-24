# Hot Topics Generation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an on-demand agentic pipeline that generates the BIOS Weekly Update HTML email digest from SQLite, with in-SPA refinement, a 14-point QC checker, and governed archival.

**Architecture:** A two-stage pipeline — `hot_topics_assemble.py` builds a lightweight bootstrap from the DB; `hot_topics_synthesize.py` runs Opus in a tool-calling loop (up to 20 calls across 6 query tools) to draft 7–12 items, then renders Outlook-safe HTML and runs automated QC. Five FastAPI endpoints in `platform_server.py` drive the SPA, which provides generate → preview → refine → issue flow.

**Tech Stack:** Python 3.x, SQLite (`reporting.db`), `anthropic` SDK (direct — not via `ai_client.py`), FastAPI (`platform_server.py`), vanilla JS (`app.html`), `pytest`

**Spec:** `docs/superpowers/specs/2026-09-24-hot-topics-design.md`

## Global Constraints

- DB path: `Reporting/reporting.db` (never hardcode; always resolve via `--root` arg)
- Opus model string: `"claude-opus-4-8"` (read from config; do not hardcode)
- Color palette: navy `#1e2b4a`, steel-blue `#2d5fa6` body; amber `#D97706` on ⚠ symbol ONLY
- HTML output: all styles inline; no `<style>` block; no `<div>` inside `<td>`; no `border-radius`; no `margin-top` on `<table>`; fully table-based layout
- Item count: 7–12 total across all sections
- Section order: Program Operations → NOAM Coil → August Releases (omit if empty) → November Q4
- February 2027 Q1 content → Program Pulse sub-section only; never its own section heading
- Named individuals: scrubbed at the tool layer before Opus sees any data
- Footer verbatim: `"This summary reflects program status as of the Issue Date above and may not capture developments since publication."`
- Exit codes: 0 = success, 1 = fatal error, 2 = degraded/warn
- All scripts accept `--root <path>` arg pointing to the `Reporting/` directory

## Review Focus

1. **Empty meeting minutes this week** — `meeting_sessions_this_week: []` in bootstrap; `get_meeting_insights` returns `[]`; Opus must draft from JIRA/SS data alone without crashing. Test: assemble with fixture DB containing no sessions in the current week window.
2. **First run (no prior archive)** — `prior_issue_available: false`; `prior_issue` key absent from context JSON; Opus must not hallucinate carryforward items. Test: assemble with empty `outputs/` directory.
3. **Max tool calls reached** — loop must fire the "draft now" fallback message and return parseable JSON, not raise. Test: mock the Anthropic client so every response is `tool_use`; verify fallback triggers after `max_tool_calls` iterations.
4. **Opus returns no JSON block** — `_parse_draft` must raise a descriptive `ValueError`, not a generic `AttributeError`. Synthesize script must catch it, write an error JSON to `outputs/`, and exit 1 so the SPA surfaces a readable message.
5. **Hard QC fail at issuance** — `POST /api/hot-topics/issue` must read `hot_topics_qc.json`, check for hard fails, and return HTTP 409 with `{"status": "qc_blocked", "failed_checks": [...]}` before touching the archive. Test: write a fixture `qc.json` with a hard fail and assert the endpoint rejects.

---

## File Map

**New files:**
- `Reporting/hot_topics/config/hot_topics_config.json` — runtime config (model, limits, section map)
- `Reporting/hot_topics/scripts/hot_topics_tools.py` — 6 DB query tool functions + name scrubber
- `Reporting/hot_topics/scripts/hot_topics_assemble.py` — Stage 1 bootstrap (CLI entry point)
- `Reporting/hot_topics/scripts/hot_topics_render.py` — Outlook-safe HTML renderer (pure fn)
- `Reporting/hot_topics/scripts/hot_topics_qc.py` — 14-point QC checker (pure fn)
- `Reporting/hot_topics/scripts/hot_topics_synthesize.py` — Stage 2 agentic loop (CLI entry point)
- `Reporting/hot_topics/scripts/tests/test_tools.py`
- `Reporting/hot_topics/scripts/tests/test_assemble.py`
- `Reporting/hot_topics/scripts/tests/test_render.py`
- `Reporting/hot_topics/scripts/tests/test_qc.py`
- `Reporting/hot_topics/scripts/tests/test_synthesize.py`

**Modified files:**
- `Reporting/platform_server.py` — 5 new endpoints
- `Reporting/platform_server/app.html` — new nav entry + Hot Topics view section
- `Reporting/platform_hub/scripts/platform_hub.py` — new Hot Topics card

---

## Task 1: Directory scaffold and config

**Files:**
- Create: `Reporting/hot_topics/config/hot_topics_config.json`
- Create: `Reporting/hot_topics/outputs/.gitkeep`
- Create: `Reporting/hot_topics/scripts/tests/__init__.py`

- [ ] **Step 1: Create directory structure**

```powershell
$base = "Reporting\hot_topics"
New-Item -ItemType Directory -Force "$base\config"
New-Item -ItemType Directory -Force "$base\outputs"
New-Item -ItemType Directory -Force "$base\scripts\tests"
"" | Out-File "$base\outputs\.gitkeep" -Encoding utf8
"" | Out-File "$base\scripts\tests\__init__.py" -Encoding utf8
```

- [ ] **Step 2: Write config**

`Reporting/hot_topics/config/hot_topics_config.json`:
```json
{
  "max_tool_calls": 20,
  "week_window_days": 7,
  "item_count_min": 7,
  "item_count_max": 12,
  "opus_model": "claude-opus-4-8",
  "outputs_dir": "hot_topics/outputs",
  "release_section_map": {
    "NOAM Coil": "NOAM Coil",
    "November Q4": "November Q4",
    "August Q3": "August Releases",
    "August Retro": "August Releases",
    "February 2027 Q1": "Program Pulse"
  }
}
```

- [ ] **Step 3: Commit**

```bash
git add Reporting/hot_topics/
git commit -m "chore: scaffold hot_topics directory and config"
```

---

## Task 2: `hot_topics_tools.py` — DB query layer and name scrubber

**Files:**
- Create: `Reporting/hot_topics/scripts/hot_topics_tools.py`
- Test: `Reporting/hot_topics/scripts/tests/test_tools.py`

**Interfaces:**
- Produces: `scrub_names(text: str) -> str`, `get_jira_features(db_path, release, status=None, date_range=None) -> list[dict]`, `get_raid_items(db_path, release, severity=None) -> list[dict]`, `get_cr_summary(db_path, release, status=None) -> list[dict]`, `get_milestone_signals(db_path, release, date_range=None) -> list[dict]`, `get_task_signals(db_path, release, status=None, date_range=None) -> list[dict]`, `get_meeting_insights(db_path, date_range, topic=None) -> list[dict]`

**Schema verification note:** Before writing SQL, run the following against `reporting.db` to confirm RAID/CR issue types and the active release detection column:
```sql
SELECT DISTINCT issue_type FROM issue_current LIMIT 30;
SELECT DISTINCT status FROM ss_ipp_row_current LIMIT 20;
SELECT DISTINCT release FROM ss_ipp_row_current WHERE status NOT IN ('Complete','Cancelled') LIMIT 20;
```
Adjust the `issue_type` filters in `get_raid_items` and `get_cr_summary` to match actual values.

- [ ] **Step 1: Write test fixture and first failing tests**

`Reporting/hot_topics/scripts/tests/test_tools.py`:
```python
import sqlite3
import pytest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_tools import (
    scrub_names, get_jira_features, get_raid_items,
    get_milestone_signals, get_task_signals, get_meeting_insights,
)

@pytest.fixture
def db_path(tmp_path):
    db = tmp_path / "test.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE issue_current (
            client TEXT, account TEXT, issue_key TEXT,
            issue_type TEXT, status TEXT, summary TEXT,
            updated_at TEXT, resolved_at TEXT,
            extras_json TEXT DEFAULT '{}',
            active_flag INTEGER DEFAULT 1,
            row_hash TEXT DEFAULT 'x',
            last_seen_batch_id INTEGER DEFAULT 1,
            current_version_id INTEGER,
            PRIMARY KEY(client, account, issue_key)
        );
        CREATE TABLE issue_fix_version (
            ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT, account TEXT, issue_key TEXT,
            issue_type TEXT, fix_version_name TEXT,
            status TEXT, status_class TEXT, priority TEXT,
            fix_version_count INTEGER DEFAULT 1,
            is_multi_release INTEGER DEFAULT 0,
            canonical_release_flag INTEGER DEFAULT 1,
            non_canonical_fix_versions TEXT,
            refreshed_utc TEXT DEFAULT '2026-09-19'
        );
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            parent_id TEXT, activity TEXT, release TEXT,
            team_responsible TEXT, activity_owner TEXT,
            depth TEXT, depth_level INTEGER,
            status TEXT, start_date TEXT, end_date TEXT,
            project_milestone TEXT, percent_complete REAL,
            duration TEXT, workstreams_json TEXT, flags TEXT,
            archive TEXT, tracking_a INTEGER,
            predecessor_raw TEXT, links_raw TEXT,
            jira_issue_keys_json TEXT, update_owner TEXT,
            last_updated_by TEXT, last_updated_date TEXT,
            row_hash TEXT DEFAULT 'x',
            extras_json TEXT,
            first_seen_batch_id INTEGER DEFAULT 1,
            last_seen_batch_id INTEGER DEFAULT 1,
            PRIMARY KEY(row_id, client, account)
        );
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, source_ref TEXT,
            session_title TEXT, session_date TEXT,
            meeting_type TEXT, recurring_cadence TEXT,
            series_key TEXT, attendees_normalized TEXT,
            takeaways TEXT, decisions TEXT, risks TEXT,
            ai_themes TEXT, brief_text TEXT,
            ingested_at TEXT, extracted_at TEXT
        );
        CREATE TABLE meeting_action_item (
            id TEXT PRIMARY KEY, identity_key TEXT,
            owner TEXT, description TEXT, due_date TEXT,
            status TEXT, inferred_priority TEXT,
            confidence REAL, recurrence_count INTEGER,
            first_seen_date TEXT, last_seen_date TEXT,
            linked_jira_key TEXT, linked_ss_row_id TEXT
        );
        CREATE TABLE meeting_action_item_session (
            action_item_id TEXT, session_id TEXT,
            PRIMARY KEY(action_item_id, session_id)
        );

        INSERT INTO issue_current VALUES ('c','a','BIOS-1','Story','Done','Feature A',
            '2026-09-19','2026-09-19','{}',1,'h',1,1);
        INSERT INTO issue_fix_version(client,account,issue_key,issue_type,fix_version_name,status,status_class,refreshed_utc)
            VALUES ('c','a','BIOS-1','Story','November Q4','Done','done','2026-09-19');

        INSERT INTO issue_current VALUES ('c','a','RAID-1','Risk','Open','Data conversion risk',
            '2026-09-18',NULL,'{}',1,'h',1,1);
        INSERT INTO issue_fix_version(client,account,issue_key,issue_type,fix_version_name,status,status_class,refreshed_utc)
            VALUES ('c','a','RAID-1','Risk','NOAM Coil','Open','open','2026-09-18');

        INSERT INTO ss_ipp_row_current(row_id,client,account,activity,release,depth_level,status,start_date,end_date,project_milestone)
            VALUES ('r1','c','a','SIT Cycle 3','November Q4',3,'In Progress','2026-09-18','2026-09-25','Yes');

        INSERT INTO meeting_session(id,session_title,session_date,brief_text,decisions,risks)
            VALUES ('s1','BIOS Program Sync','2026-09-22','Test brief','["Decision A"]','["Risk B"]');
        INSERT INTO meeting_action_item(id,identity_key,owner,description,status)
            VALUES ('ai1','k1','Test Team','Complete cutover plan','open');
        INSERT INTO meeting_action_item_session VALUES ('ai1','s1');
    """)
    conn.close()
    return db

def test_scrub_names_full_name():
    assert "[team/role]" in scrub_names("John Smith confirmed the plan")

def test_scrub_names_email():
    assert "[contact]" in scrub_names("contact jsmith@deloitte.com for details")

def test_scrub_names_passthrough():
    assert scrub_names("No names here, only facts.") == "No names here, only facts."

def test_get_jira_features_by_release(db_path):
    rows = get_jira_features(db_path, "November Q4")
    assert len(rows) == 1
    assert rows[0]["issue_key"] == "BIOS-1"

def test_get_jira_features_status_filter(db_path):
    rows = get_jira_features(db_path, "November Q4", status="In Progress")
    assert rows == []

def test_get_raid_items_by_release(db_path):
    rows = get_raid_items(db_path, "NOAM Coil")
    assert len(rows) == 1
    assert rows[0]["issue_key"] == "RAID-1"

def test_get_milestone_signals_by_release(db_path):
    rows = get_milestone_signals(db_path, "November Q4")
    assert len(rows) == 1
    assert rows[0]["activity"] == "SIT Cycle 3"

def test_get_task_signals_depth_filter(db_path):
    rows = get_task_signals(db_path, "November Q4")
    assert len(rows) == 1

def test_get_meeting_insights_by_date_range(db_path):
    rows = get_meeting_insights(db_path, {"start": "2026-09-21", "end": "2026-09-27"})
    assert len(rows) == 1
    assert "Test brief" in rows[0]["brief_text"]

def test_get_meeting_insights_empty_window(db_path):
    rows = get_meeting_insights(db_path, {"start": "2026-09-01", "end": "2026-09-07"})
    assert rows == []

def test_tool_results_have_no_named_individuals(db_path):
    # Any string field in results must not contain raw email patterns
    import re
    email_re = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
    rows = get_meeting_insights(db_path, {"start": "2026-09-21", "end": "2026-09-27"})
    for row in rows:
        for v in row.values():
            if isinstance(v, str):
                assert not email_re.search(v), f"Email found in tool output: {v}"
```

- [ ] **Step 2: Run tests — expect ImportError (module not written yet)**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_tools.py -v 2>&1 | head -20
```
Expected: `ModuleNotFoundError: No module named 'hot_topics_tools'`

- [ ] **Step 3: Write `hot_topics_tools.py`**

`Reporting/hot_topics/scripts/hot_topics_tools.py`:
```python
import re
import sqlite3
from pathlib import Path
from typing import Optional

_NAME_RE = re.compile(r'\b[A-Z][a-z]+\s+[A-Z][a-z]+\b')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')

def scrub_names(text: str) -> str:
    if not text:
        return text
    text = _NAME_RE.sub('[team/role]', text)
    text = _EMAIL_RE.sub('[contact]', text)
    return text

def _scrub(row: dict) -> dict:
    return {k: scrub_names(v) if isinstance(v, str) else v for k, v in row.items()}

def _rows(conn: sqlite3.Connection, sql: str, params: list) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [_scrub(dict(r)) for r in conn.execute(sql, params).fetchall()]

def get_jira_features(db_path: Path, release: str,
                      status: Optional[str] = None,
                      date_range: Optional[dict] = None) -> list[dict]:
    # Verify issue_type values for Story/Feature/Epic against live DB before deploying
    where = [
        "ifv.fix_version_name = ?",
        "ic.issue_type IN ('Story','Feature','Epic','Sub-task')",
    ]
    params: list = [release]
    if status:
        where.append("ic.status = ?")
        params.append(status)
    if date_range:
        if "start" in date_range:
            where.append("(ic.updated_at >= ? OR ic.resolved_at >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("(ic.updated_at <= ? OR ic.resolved_at <= ?)")
            params += [date_range["end"], date_range["end"]]
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status,
               ifv.fix_version_name, ic.issue_type,
               ic.resolved_at, ic.updated_at
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.updated_at DESC
        LIMIT 50
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)

def get_raid_items(db_path: Path, release: str,
                   severity: Optional[str] = None) -> list[dict]:
    # Verify RAID issue_type values (Risk/Action/Issue/Decision) against live DB
    where = [
        "ifv.fix_version_name = ?",
        "ic.issue_type IN ('Risk','Action','Issue','Decision','RAID')",
        "ic.status NOT IN ('Done','Closed','Resolved')",
    ]
    params: list = [release]
    if severity:
        where.append("ic.priority = ?")
        params.append(severity)
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status,
               ic.issue_type, ic.priority, ic.updated_at
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.priority, ic.updated_at DESC
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)

def get_cr_summary(db_path: Path, release: str,
                   status: Optional[str] = None) -> list[dict]:
    # Verify CR issue_type value ('Change Request' or similar) against live DB
    where = [
        "ifv.fix_version_name = ?",
        "ic.issue_type IN ('Change Request','CR')",
    ]
    params: list = [release]
    if status:
        where.append("ic.status = ?")
        params.append(status)
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status, ic.updated_at
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.updated_at DESC
        LIMIT 20
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)

def get_milestone_signals(db_path: Path, release: str,
                          date_range: Optional[dict] = None) -> list[dict]:
    where = ["release = ?", "project_milestone = 'Yes'"]
    params: list = [release]
    if date_range:
        if "start" in date_range:
            where.append("(end_date >= ? OR start_date >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("(start_date <= ?)")
            params.append(date_range["end"])
    sql = f"""
        SELECT activity, status, start_date, end_date,
               flags, workstreams_json, percent_complete
        FROM ss_ipp_row_current
        WHERE {' AND '.join(where)}
        ORDER BY end_date
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)

def get_task_signals(db_path: Path, release: str,
                     status: Optional[str] = None,
                     date_range: Optional[dict] = None) -> list[dict]:
    where = ["release = ?", "depth_level IN (3, 4)"]
    params: list = [release]
    if status:
        where.append("status = ?")
        params.append(status)
    if date_range:
        if "start" in date_range:
            where.append("(end_date >= ? OR start_date >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("start_date <= ?")
            params.append(date_range["end"])
    sql = f"""
        SELECT activity, team_responsible, status,
               start_date, end_date, flags, workstreams_json
        FROM ss_ipp_row_current
        WHERE {' AND '.join(where)}
        ORDER BY end_date
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)

def get_meeting_insights(db_path: Path, date_range: dict,
                         topic: Optional[str] = None) -> list[dict]:
    where = ["ms.session_date >= ?", "ms.session_date <= ?"]
    params: list = [date_range.get("start", ""), date_range.get("end", "9999")]
    if topic:
        where.append("(ms.brief_text LIKE ? OR ms.session_title LIKE ?)")
        params += [f"%{topic}%", f"%{topic}%"]
    sql = f"""
        SELECT ms.id, ms.session_title, ms.session_date,
               ms.brief_text, ms.decisions, ms.risks,
               GROUP_CONCAT(mai.description, ' | ') AS action_items
        FROM meeting_session ms
        LEFT JOIN meeting_action_item_session mais ON mais.session_id = ms.id
        LEFT JOIN meeting_action_item mai ON mai.id = mais.action_item_id
        WHERE {' AND '.join(where)}
        GROUP BY ms.id
        ORDER BY ms.session_date DESC
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)
```

- [ ] **Step 4: Run tests — all should pass**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_tools.py -v
```
Expected: all 11 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add Reporting/hot_topics/scripts/hot_topics_tools.py Reporting/hot_topics/scripts/tests/test_tools.py
git commit -m "feat(hot-topics): DB query tool layer with name scrubber"
```

---

## Task 3: `hot_topics_assemble.py` — Stage 1 bootstrap

**Files:**
- Create: `Reporting/hot_topics/scripts/hot_topics_assemble.py`
- Test: `Reporting/hot_topics/scripts/tests/test_assemble.py`

**Interfaces:**
- Consumes: `reporting.db` (direct SQL), `hot_topics/config/hot_topics_config.json`, `hot_topics/outputs/hot_topics_YYYY-MM-DD.html` (most recent)
- Produces: `hot_topics/outputs/hot_topics_context.json` (schema in spec Section 6)

- [ ] **Step 1: Write failing tests**

`Reporting/hot_topics/scripts/tests/test_assemble.py`:
```python
import json
import sqlite3
import pytest
from pathlib import Path
from datetime import date
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_assemble import build_bootstrap, load_config

@pytest.fixture
def root(tmp_path):
    (tmp_path / "hot_topics" / "config").mkdir(parents=True)
    (tmp_path / "hot_topics" / "outputs").mkdir(parents=True)
    cfg = {
        "max_tool_calls": 20, "week_window_days": 7,
        "item_count_min": 7, "item_count_max": 12,
        "opus_model": "claude-opus-4-8",
        "outputs_dir": "hot_topics/outputs",
        "release_section_map": {
            "November Q4": "November Q4",
            "NOAM Coil": "NOAM Coil"
        }
    }
    (tmp_path / "hot_topics" / "config" / "hot_topics_config.json").write_text(json.dumps(cfg))
    db = tmp_path / "reporting.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            release TEXT, status TEXT, depth_level INTEGER,
            activity TEXT, project_milestone TEXT,
            start_date TEXT, end_date TEXT,
            row_hash TEXT DEFAULT 'x',
            first_seen_batch_id INTEGER DEFAULT 1,
            last_seen_batch_id INTEGER DEFAULT 1,
            PRIMARY KEY(row_id, client, account)
        );
        CREATE TABLE issue_fix_version (
            ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT, account TEXT, issue_key TEXT,
            fix_version_name TEXT, status TEXT,
            issue_type TEXT, status_class TEXT,
            refreshed_utc TEXT DEFAULT '2026-09-19',
            fix_version_count INTEGER DEFAULT 1,
            is_multi_release INTEGER DEFAULT 0,
            canonical_release_flag INTEGER DEFAULT 1
        );
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, session_title TEXT,
            session_date TEXT, brief_text TEXT,
            decisions TEXT, risks TEXT,
            attendees_normalized TEXT, takeaways TEXT,
            ai_themes TEXT, ingested_at TEXT, extracted_at TEXT,
            source_ref TEXT, meeting_type TEXT,
            recurring_cadence TEXT, series_key TEXT
        );
        INSERT INTO ss_ipp_row_current(row_id,client,account,release,status,depth_level,activity)
            VALUES ('r1','c','a','November Q4','In Progress',3,'Task A');
        INSERT INTO ss_ipp_row_current(row_id,client,account,release,status,depth_level,activity)
            VALUES ('r2','c','a','NOAM Coil','At Risk',3,'Task B');
        INSERT INTO issue_fix_version(client,account,issue_key,fix_version_name,status,issue_type)
            VALUES ('c','a','BIOS-1','November Q4','Done','Story');
        INSERT INTO meeting_session(id,session_title,session_date,brief_text,decisions,risks)
            VALUES ('s1','Weekly Sync','2026-09-22','Brief text','[]','[]');
    """)
    conn.close()
    return tmp_path

def test_build_bootstrap_active_releases(root):
    ctx = build_bootstrap(root)
    names = [r["name"] for r in ctx["active_releases"]]
    assert "November Q4" in names
    assert "NOAM Coil" in names

def test_build_bootstrap_meeting_sessions_in_window(root):
    ctx = build_bootstrap(root, week_start=date(2026, 9, 21), week_end=date(2026, 9, 27))
    assert len(ctx["meeting_sessions_this_week"]) == 1
    assert ctx["meeting_sessions_this_week"][0]["title"] == "Weekly Sync"

def test_build_bootstrap_no_sessions_empty_list(root):
    ctx = build_bootstrap(root, week_start=date(2026, 9, 1), week_end=date(2026, 9, 7))
    assert ctx["meeting_sessions_this_week"] == []

def test_build_bootstrap_no_prior_issue(root):
    ctx = build_bootstrap(root)
    assert ctx["prior_issue_available"] is False
    assert "prior_issue" not in ctx

def test_build_bootstrap_prior_issue_loaded(root):
    prior = root / "hot_topics" / "outputs" / "hot_topics_2026-09-18.html"
    prior.write_text("<html>Prior issue content</html>")
    ctx = build_bootstrap(root)
    assert ctx["prior_issue_available"] is True
    assert ctx["prior_issue"]["date"] == "2026-09-18"

def test_build_bootstrap_signal_counts_present(root):
    ctx = build_bootstrap(root)
    for release in ctx["active_releases"]:
        assert "signal_counts" in release

def test_build_bootstrap_schema_complete(root):
    ctx = build_bootstrap(root)
    assert "generated_at" in ctx
    assert "week_window" in ctx
    assert "active_releases" in ctx
    assert "meeting_sessions_this_week" in ctx
```

- [ ] **Step 2: Run tests — expect ImportError**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_assemble.py -v 2>&1 | head -10
```

- [ ] **Step 3: Write `hot_topics_assemble.py`**

`Reporting/hot_topics/scripts/hot_topics_assemble.py`:
```python
import argparse
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

def load_config(root: Path) -> dict:
    cfg_path = root / "hot_topics" / "config" / "hot_topics_config.json"
    with open(cfg_path) as f:
        return json.load(f)

def _current_week(window_days: int = 7) -> tuple[date, date]:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=window_days - 1)

def _active_releases(conn: sqlite3.Connection, section_map: dict) -> list[dict]:
    """Derive active releases from SS rows with non-terminal status.
    VERIFY: confirm this matches the platform's definition of 'active'.
    """
    rows = conn.execute("""
        SELECT DISTINCT release
        FROM ss_ipp_row_current
        WHERE status NOT IN ('Complete', 'Cancelled', 'Archived')
          AND release IS NOT NULL
          AND release != ''
        ORDER BY release
    """).fetchall()
    result = []
    for (rel,) in rows:
        if rel not in section_map:
            continue  # skip releases not in the section map (retired tracks)
        result.append({
            "name": rel,
            "section": section_map[rel],
            "signal_counts": _signal_counts(conn, rel),
        })
    return result

def _signal_counts(conn: sqlite3.Connection, release: str) -> dict:
    ss_in_progress = conn.execute(
        "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release=? AND status='In Progress'",
        [release]
    ).fetchone()[0]
    ss_at_risk = conn.execute(
        "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release=? AND status='At Risk'",
        [release]
    ).fetchone()[0]
    jira_done = conn.execute(
        """SELECT COUNT(*) FROM issue_fix_version
           WHERE fix_version_name=? AND status_class='done'""",
        [release]
    ).fetchone()[0]
    jira_in_progress = conn.execute(
        """SELECT COUNT(*) FROM issue_fix_version
           WHERE fix_version_name=? AND status_class NOT IN ('done','cancelled')""",
        [release]
    ).fetchone()[0]
    return {
        "ss_tasks_in_progress": ss_in_progress,
        "ss_tasks_at_risk": ss_at_risk,
        "jira_features_delivered_this_week": jira_done,
        "jira_features_in_progress": jira_in_progress,
    }

def _meeting_sessions(conn: sqlite3.Connection, week_start: date, week_end: date) -> list[dict]:
    rows = conn.execute(
        """SELECT id, session_title, session_date
           FROM meeting_session
           WHERE session_date >= ? AND session_date <= ?
           ORDER BY session_date""",
        [week_start.isoformat(), week_end.isoformat()]
    ).fetchall()
    return [{"session_id": r[0], "title": r[1], "date": r[2]} for r in rows]

def _load_prior_issue(outputs_dir: Path) -> Optional[dict]:
    pattern = re.compile(r"hot_topics_(\d{4}-\d{2}-\d{2})\.html$")
    candidates = sorted(
        [p for p in outputs_dir.glob("hot_topics_*.html") if pattern.match(p.name)],
        key=lambda p: p.name,
        reverse=True
    )
    if not candidates:
        return None
    p = candidates[0]
    m = pattern.match(p.name)
    raw_html = p.read_text(encoding="utf-8")
    # Strip HTML tags for plain text context
    plain = re.sub(r'<[^>]+>', ' ', raw_html)
    plain = re.sub(r'\s+', ' ', plain).strip()
    return {"date": m.group(1), "items_plain_text": plain[:8000]}

def build_bootstrap(root: Path,
                    week_start: Optional[date] = None,
                    week_end: Optional[date] = None) -> dict:
    cfg = load_config(root)
    db_path = root / "reporting.db"
    outputs_dir = root / cfg["outputs_dir"]
    section_map: dict = cfg.get("release_section_map", {})
    window_days: int = cfg.get("week_window_days", 7)

    if week_start is None or week_end is None:
        week_start, week_end = _current_week(window_days)

    with sqlite3.connect(str(db_path)) as conn:
        active = _active_releases(conn, section_map)
        sessions = _meeting_sessions(conn, week_start, week_end)

    prior = _load_prior_issue(outputs_dir)
    ctx: dict = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "week_window": {"start": week_start.isoformat(), "end": week_end.isoformat()},
        "active_releases": active,
        "meeting_sessions_this_week": sessions,
        "prior_issue_available": prior is not None,
    }
    if prior:
        ctx["prior_issue"] = prior
    return ctx

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        ctx = build_bootstrap(root)
    except Exception as exc:
        print(f"[assemble] FATAL: {exc}")
        return 1
    cfg = load_config(root)
    out = root / cfg["outputs_dir"] / "hot_topics_context.json"
    out.write_text(json.dumps(ctx, indent=2), encoding="utf-8")
    print(f"[assemble] Bootstrap written → {out}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run tests**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_assemble.py -v
```
Expected: all 7 tests PASS.

- [ ] **Step 5: Smoke test against live DB**

```bash
python hot_topics_assemble.py --root "../../"
```
Inspect `hot_topics/outputs/hot_topics_context.json`. Verify `active_releases` contains the expected tracks. If the list is empty, run the schema verification queries from Task 2 to identify the correct `status` values.

- [ ] **Step 6: Commit**

```bash
git add Reporting/hot_topics/scripts/hot_topics_assemble.py Reporting/hot_topics/scripts/tests/test_assemble.py
git commit -m "feat(hot-topics): Stage 1 bootstrap assembler"
```

---

## Task 4: `hot_topics_render.py` — Outlook-safe HTML renderer

**Files:**
- Create: `Reporting/hot_topics/scripts/hot_topics_render.py`
- Test: `Reporting/hot_topics/scripts/tests/test_render.py`

**Interfaces:**
- Consumes: `items: list[dict]` (each: `section`, `title`, `body`, `status: "on_track"|"open_risk"`, `august_prefix: str|None`), `issue_date: str`
- Produces: `str` (complete Outlook-safe HTML)

- [ ] **Step 1: Write failing tests**

`Reporting/hot_topics/scripts/tests/test_render.py`:
```python
import re
import pytest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_render import render_html

SAMPLE_ITEMS = [
    {"section": "Program Operations", "title": "SIT Cycle 3 Entry Confirmed",
     "body": "SIT Cycle 3 entry criteria confirmed on September 18, 2026.",
     "status": "on_track", "august_prefix": None},
    {"section": "NOAM Coil", "title": "Cutover Under Review",
     "body": "Cutover sequencing remains under review pending data conversion window.",
     "status": "open_risk", "august_prefix": None},
    {"section": "November Q4", "title": "Mock Run 2 Complete COMPLETE",
     "body": "Mock Run 2 completed on September 19, 2026.",
     "status": "on_track", "august_prefix": None},
]

def test_render_returns_string():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert isinstance(html, str)

def test_render_contains_doctype():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "<!DOCTYPE html>" in html

def test_render_no_style_block():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "<style" not in html.lower()

def test_render_no_div_in_td():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    # No <div inside a <td (even across whitespace)
    assert not re.search(r'<td[^>]*>\s*<div', html, re.IGNORECASE)

def test_render_no_border_radius():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "border-radius" not in html

def test_render_amber_only_on_warning_symbol():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    # D97706 must only appear adjacent to the warning symbol entity
    for segment in re.findall(r'color:#D97706[^<]*', html, re.IGNORECASE):
        assert "9888" in segment or "⚠" in segment, \
            f"Amber color found outside warning symbol: {segment}"

def test_render_checkmark_is_steel_blue():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "#2D5FA6" in html or "#2d5fa6" in html

def test_render_footer_verbatim():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "This summary reflects program status as of the Issue Date above" in html

def test_render_issue_date_in_header():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "2026-09-24" in html

def test_render_august_releases_omitted_when_no_items():
    items = [i for i in SAMPLE_ITEMS if i["section"] != "August Releases"]
    html = render_html(items, "2026-09-24")
    assert "AUGUST RELEASES" not in html.upper()

def test_render_august_releases_present_when_items_exist():
    items = SAMPLE_ITEMS + [
        {"section": "August Releases", "title": "August Q3 Retro",
         "body": "Retro completed on September 10, 2026.",
         "status": "on_track", "august_prefix": "August Q3"}
    ]
    html = render_html(items, "2026-09-24")
    assert "AUGUST RELEASES" in html.upper() or "August Releases" in html

def test_render_section_order():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    po_pos = html.find("PROGRAM OPERATIONS")
    noam_pos = html.upper().find("NOAM COIL")
    nov_pos = html.upper().find("NOVEMBER Q4")
    assert po_pos < noam_pos < nov_pos

def test_render_feb27_routes_to_program_pulse():
    items = SAMPLE_ITEMS + [
        {"section": "February 2027 Q1", "title": "Early Planning",
         "body": "Early-stage planning for February 2027 track.",
         "status": "on_track", "august_prefix": None}
    ]
    html = render_html(items, "2026-09-24")
    assert "February 2027 Q1" not in html or "Program Pulse" in html
    assert "FEBRUARY 2027" not in html.upper().split("PROGRAM OPERATIONS")[0]
```

- [ ] **Step 2: Run tests — expect ImportError**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_render.py -v 2>&1 | head -10
```

- [ ] **Step 3: Write `hot_topics_render.py`**

`Reporting/hot_topics/scripts/hot_topics_render.py`:
```python
from __future__ import annotations
from typing import Optional

_SECTION_ORDER = ["Program Operations", "NOAM Coil", "August Releases", "November Q4"]

_HEADER = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>BIOS Weekly Update | Key Things to Know</title>
</head>
<body style="margin:0;padding:0;background:#eef1f5;font-family:Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef1f5;padding:24px 0;">
<tr><td align="center">
<table width="640" cellpadding="0" cellspacing="0" border="0" style="background:#ffffff;">
<tr>
  <td style="background:#1e2b4a;padding:18px 24px;">
    <p style="margin:0;font-size:18px;font-weight:700;color:#ffffff;">BIOS Weekly Update | Key Things to Know</p>
    <p style="margin:6px 0 0;font-size:11px;color:#c7d0de;">
      Issue Date: {issue_date} | For Internal Use Only &ndash; Do Not Distribute
    </p>
  </td>
</tr>
<tr>
  <td style="padding:20px 24px;">
    {body}
  </td>
</tr>
<tr>
  <td style="padding:14px 24px;border-top:1px solid #dde3ec;">
    <p style="margin:0;font-size:10.5px;color:#7a869a;">
      This summary reflects program status as of the Issue Date above and may not capture developments since publication.
    </p>
  </td>
</tr>
</table>
</td></tr>
</table>
</body>
</html>"""

def _section_header(label: str) -> str:
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:22px 0 10px;">'
        '<tr><td style="border-bottom:2px solid #1e2b4a;padding-bottom:6px;">'
        f'<span style="font-size:13px;font-weight:700;color:#1e2b4a;text-transform:uppercase;letter-spacing:0.6px;">{label}</span>'
        '</td></tr></table>'
    )

def _sub_section_header(label: str) -> str:
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:14px 0 8px;">'
        '<tr><td style="padding-bottom:4px;">'
        f'<span style="font-size:12px;font-weight:700;color:#2d5fa6;text-transform:uppercase;letter-spacing:0.4px;">{label}</span>'
        '</td></tr></table>'
    )

def _item_card(title: str, body: str, status: str) -> str:
    if status == "open_risk":
        sym_color = "#D97706"
        sym = "&#9888;"
    else:
        sym_color = "#2D5FA6"
        sym = "&#10003;"
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:12px;">'
        '<tr>'
        f'<td width="28" valign="top" style="padding:14px 0 14px 14px;border:1px solid #c7d0de;background:#ffffff;">'
        f'<span style="color:{sym_color};font-size:15px;font-weight:700;">{sym}</span>'
        '</td>'
        '<td valign="top" style="padding:14px 14px 14px 10px;border:1px solid #c7d0de;border-left:none;background:#ffffff;">'
        f'<p style="margin:0 0 4px 0;font-size:13px;font-weight:700;color:#1e2b4a;">{title}</p>'
        f'<p style="margin:0;font-size:12.5px;color:#333333;line-height:1.55;">{body}</p>'
        '</td>'
        '</tr></table>'
    )

def render_html(items: list[dict], issue_date: str) -> str:
    # Group items by effective section
    # February 2027 Q1 always routes to Program Pulse (sub-section of Program Operations)
    buckets: dict[str, list[dict]] = {s: [] for s in _SECTION_ORDER}
    pulse_items: list[dict] = []

    for item in items:
        sec = item.get("section", "Program Operations")
        if sec == "February 2027 Q1" or sec == "Program Pulse":
            pulse_items.append(item)
        elif sec in buckets:
            buckets[sec].append(item)
        else:
            buckets["Program Operations"].append(item)

    parts: list[str] = []

    for section in _SECTION_ORDER:
        sec_items = buckets[section]
        if section == "August Releases" and not sec_items:
            continue  # omit entirely when empty

        parts.append(_section_header(section))

        if section == "Program Operations":
            # Render regular PO items first
            for item in sec_items:
                parts.append(_item_card(item["title"], item["body"], item["status"]))
            # Program Pulse sub-section
            if pulse_items:
                parts.append(_sub_section_header("Program Pulse"))
                for item in pulse_items:
                    parts.append(_item_card(item["title"], item["body"], item["status"]))
        else:
            for item in sec_items:
                title = item["title"]
                if section == "August Releases" and item.get("august_prefix"):
                    title = f"{item['august_prefix']} &mdash; {title}"
                parts.append(_item_card(title, item["body"], item["status"]))

    body = "\n".join(parts)
    return _HEADER.format(issue_date=issue_date, body=body)
```

- [ ] **Step 4: Run tests**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_render.py -v
```
Expected: all 13 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add Reporting/hot_topics/scripts/hot_topics_render.py Reporting/hot_topics/scripts/tests/test_render.py
git commit -m "feat(hot-topics): Outlook-safe HTML renderer"
```

---

## Task 5: `hot_topics_qc.py` — 14-point quality checker

**Files:**
- Create: `Reporting/hot_topics/scripts/hot_topics_qc.py`
- Test: `Reporting/hot_topics/scripts/tests/test_qc.py`

**Interfaces:**
- Consumes: `html: str`, `item_count: int`
- Produces: `dict` matching `hot_topics_qc.json` schema (spec Section 8)

Hard fails (block issuance): `item_count`, `section_order`, `august_conditional`, `feb27_in_pulse`, `no_named_individuals`, `no_relative_time`, `amber_symbol_only`, `footer_verbatim`, `inline_styles_only`, `no_div_in_td`, `no_border_radius`  
Warns only: `no_adverbs`, `no_filler`, `no_urgency_language`

- [ ] **Step 1: Write failing tests**

`Reporting/hot_topics/scripts/tests/test_qc.py`:
```python
import pytest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_qc import run_qc, HARD_FAIL_IDS
from hot_topics_render import render_html

GOOD_ITEMS = [
    {"section": "Program Operations", "title": "Test Item",
     "body": "SIT Cycle 3 entry criteria confirmed on September 18, 2026.",
     "status": "on_track", "august_prefix": None},
] * 7  # 7 items — minimum valid count

def _good_html():
    return render_html(GOOD_ITEMS, "2026-09-24")

def test_qc_passes_on_valid_html():
    result = run_qc(_good_html(), len(GOOD_ITEMS))
    fails = [c for c in result["checks"] if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    assert fails == [], f"Unexpected hard fails: {fails}"

def test_qc_item_count_fail_below_min():
    html = render_html(GOOD_ITEMS[:3], "2026-09-24")
    result = run_qc(html, 3)
    check = next(c for c in result["checks"] if c["id"] == "item_count")
    assert check["result"] == "fail"

def test_qc_item_count_fail_above_max():
    items = GOOD_ITEMS * 2  # 14 items
    html = render_html(items, "2026-09-24")
    result = run_qc(html, len(items))
    check = next(c for c in result["checks"] if c["id"] == "item_count")
    assert check["result"] == "fail"

def test_qc_named_individual_detected():
    items = [{"section": "Program Operations",
              "title": "Update from John Smith",
              "body": "Confirmed by John Smith on September 18, 2026.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    check = next(c for c in result["checks"] if c["id"] == "no_named_individuals")
    assert check["result"] == "fail"

def test_qc_relative_time_detected():
    items = [{"section": "Program Operations",
              "title": "Last Week Update",
              "body": "Completed last week, with next steps due soon.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    check = next(c for c in result["checks"] if c["id"] == "no_relative_time")
    assert check["result"] == "fail"

def test_qc_amber_outside_symbol_fails():
    # Inject amber color on a border — should fail
    html = _good_html().replace("#c7d0de", "#D97706", 1)
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "amber_symbol_only")
    assert check["result"] == "fail"

def test_qc_div_in_td_fails():
    html = _good_html().replace("<td ", "<td ><div>X</div><td ", 1)
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "no_div_in_td")
    assert check["result"] == "fail"

def test_qc_border_radius_fails():
    html = _good_html() + "border-radius:4px"
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "no_border_radius")
    assert check["result"] == "fail"

def test_qc_footer_verbatim_fails_when_missing():
    html = _good_html().replace(
        "This summary reflects program status as of the Issue Date above", "REMOVED")
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "footer_verbatim")
    assert check["result"] == "fail"

def test_qc_overall_fail_when_hard_fail_present():
    html = render_html(GOOD_ITEMS[:3], "2026-09-24")
    result = run_qc(html, 3)
    assert result["overall"] == "fail"

def test_qc_overall_pass_when_only_warns():
    # An adverb warning should not set overall to fail
    items = [{"section": "Program Operations",
              "title": "Successfully Completed",
              "body": "The team successfully completed the milestone on September 18, 2026.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    hard_fails = [c for c in result["checks"] if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    assert hard_fails == []

def test_qc_result_schema():
    result = run_qc(_good_html(), len(GOOD_ITEMS))
    assert "run_at" in result
    assert "overall" in result
    assert len(result["checks"]) == 14
    for c in result["checks"]:
        assert "id" in c and "label" in c and "result" in c and "detail" in c
```

- [ ] **Step 2: Run tests — expect ImportError**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_qc.py -v 2>&1 | head -10
```

- [ ] **Step 3: Write `hot_topics_qc.py`**

`Reporting/hot_topics/scripts/hot_topics_qc.py`:
```python
from __future__ import annotations
import re
from datetime import datetime

HARD_FAIL_IDS = {
    "item_count", "section_order", "august_conditional", "feb27_in_pulse",
    "no_named_individuals", "no_relative_time", "amber_symbol_only",
    "footer_verbatim", "inline_styles_only", "no_div_in_td", "no_border_radius",
}

_NAME_RE = re.compile(r'\b[A-Z][a-z]+\s+[A-Z][a-z]+\b')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_REL_TIME = re.compile(
    r'\b(last week|next week|recently|soon|yesterday|tomorrow|'
    r'last month|next month|this week|earlier today|last year|next year)\b',
    re.IGNORECASE
)
_ADVERBS = re.compile(
    r'\b(successfully|effectively|efficiently|quickly|rapidly|significantly|'
    r'importantly|critically|urgently|immediately|carefully|proactively|'
    r'currently|actively|directly|closely|strongly|clearly|recently|'
    r'substantially|fully|largely|broadly|further)\b',
    re.IGNORECASE
)
_FILLER = re.compile(
    r"(it'?s worth noting|importantly|as a reminder|please note|"
    r"it is important to note|as mentioned)",
    re.IGNORECASE
)
_URGENCY = re.compile(
    r'\b(critical|urgent|blocker|must be resolved immediately|'
    r'asap|immediately|high priority alert)\b',
    re.IGNORECASE
)
_FOOTER = "This summary reflects program status as of the Issue Date above and may not capture developments since publication."
_SECTION_MARKERS = ["PROGRAM OPERATIONS", "NOAM COIL", "NOVEMBER Q4"]

def _check(id_: str, label: str, passed: bool, detail: str = "") -> dict:
    return {"id": id_, "label": label,
            "result": "pass" if passed else "fail", "detail": detail}

def _warn(id_: str, label: str, flagged: list[str]) -> dict:
    return {"id": id_, "label": label,
            "result": "warn" if flagged else "pass",
            "detail": f"Flagged: {flagged}" if flagged else ""}

def run_qc(html: str, item_count: int) -> dict:
    checks: list[dict] = []
    upper = html.upper()

    # 1. item_count
    checks.append(_check("item_count", "7–12 items total",
                          7 <= item_count <= 12, f"Found {item_count} items"))

    # 2. section_order
    positions = [upper.find(m) for m in _SECTION_MARKERS]
    order_ok = all(p >= 0 for p in positions) and positions == sorted(positions)
    checks.append(_check("section_order", "Section order correct", order_ok))

    # 3. august_conditional (August Releases omitted when empty — hard to check from HTML alone;
    #    check that "AUGUST RELEASES" only appears when content follows it)
    aug_pos = upper.find("AUGUST RELEASES")
    if aug_pos == -1:
        aug_ok = True  # section absent — correct if caller didn't include it
    else:
        # There should be item content after the section header
        after = html[aug_pos:aug_pos + 500]
        aug_ok = "&#10003;" in after or "&#9888;" in after
    checks.append(_check("august_conditional", "August Releases omitted when empty", aug_ok))

    # 4. feb27_in_pulse
    feb_standalone = bool(re.search(r'February 2027', html)) and \
                     "PROGRAM OPERATIONS" not in upper.split("February 2027")[0].upper()
    checks.append(_check("feb27_in_pulse",
                          "Feb 2027 content in Program Pulse only",
                          not feb_standalone))

    # 5. no_named_individuals
    body_text = re.sub(r'<[^>]+>', ' ', html)
    names_found = _NAME_RE.findall(body_text) + _EMAIL_RE.findall(body_text)
    checks.append(_check("no_named_individuals", "No named individuals",
                          len(names_found) == 0, f"Flagged: {names_found[:5]}"))

    # 6. no_relative_time
    rel = _REL_TIME.findall(body_text)
    checks.append(_check("no_relative_time", "No relative time references",
                          len(rel) == 0, f"Flagged: {list(set(rel))[:5]}"))

    # 7. no_adverbs (warn)
    adv = _ADVERBS.findall(body_text)
    checks.append(_warn("no_adverbs", "No adverbs", list(set(adv))[:5]))

    # 8. no_filler (warn)
    fill = _FILLER.findall(body_text)
    checks.append(_warn("no_filler", "No filler phrases", fill[:3]))

    # 9. no_urgency_language (warn)
    urg = _URGENCY.findall(body_text)
    checks.append(_warn("no_urgency_language", "No urgency language", list(set(urg))[:3]))

    # 10. amber_symbol_only — #D97706 must only appear alongside &#9888;
    amber_hits = list(re.finditer(r'#D97706', html, re.IGNORECASE))
    amber_bad = []
    for m in amber_hits:
        window = html[max(0, m.start()-80):m.end()+80]
        if "9888" not in window and "&#9888;" not in window:
            amber_bad.append(window[:40])
    checks.append(_check("amber_symbol_only",
                          "Amber (#D97706) on ⚠ symbol only",
                          len(amber_bad) == 0, f"Violations: {amber_bad[:2]}"))

    # 11. footer_verbatim
    checks.append(_check("footer_verbatim", "Footer text matches verbatim standard",
                          _FOOTER in html))

    # 12. inline_styles_only
    has_style_block = bool(re.search(r'<style[\s>]', html, re.IGNORECASE))
    checks.append(_check("inline_styles_only", "No <style> block or external CSS",
                          not has_style_block))

    # 13. no_div_in_td
    has_div_in_td = bool(re.search(r'<td[^>]*>\s*<div', html, re.IGNORECASE))
    checks.append(_check("no_div_in_td", "No <div> inside <td>", not has_div_in_td))

    # 14. no_border_radius
    checks.append(_check("no_border_radius", "No border-radius",
                          "border-radius" not in html.lower()))

    hard_fails = [c for c in checks if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    return {
        "run_at": datetime.utcnow().isoformat() + "Z",
        "overall": "fail" if hard_fails else "pass",
        "checks": checks,
    }
```

- [ ] **Step 4: Run tests**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_qc.py -v
```
Expected: all 12 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add Reporting/hot_topics/scripts/hot_topics_qc.py Reporting/hot_topics/scripts/tests/test_qc.py
git commit -m "feat(hot-topics): 14-point automated QC checker"
```

---

## Task 6: `hot_topics_synthesize.py` — agentic Opus loop

**Files:**
- Create: `Reporting/hot_topics/scripts/hot_topics_synthesize.py`
- Test: `Reporting/hot_topics/scripts/tests/test_synthesize.py`

**Interfaces:**
- Consumes: `hot_topics/outputs/hot_topics_context.json`, `--feedback "text"` (optional), `.env` for `ANTHROPIC_API_KEY`
- Produces: `hot_topics_latest.html`, `hot_topics_qc.json`, `hot_topics_excluded.json`

- [ ] **Step 1: Write failing tests**

`Reporting/hot_topics/scripts/tests/test_synthesize.py`:
```python
import json
import pytest
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_synthesize import _parse_draft, _build_tool_definitions, _dispatch_tool

# --- _parse_draft tests ---

VALID_DRAFT = json.dumps({
    "issue_date": "2026-09-24",
    "items": [
        {"section": "Program Operations", "title": "T1",
         "body": "Body text here.", "status": "on_track", "august_prefix": None}
    ],
    "excluded": []
})

def test_parse_draft_valid_fenced():
    result = _parse_draft(f"Some preamble.\n```json\n{VALID_DRAFT}\n```\nTrailing.")
    assert result["issue_date"] == "2026-09-24"
    assert len(result["items"]) == 1

def test_parse_draft_valid_bare_json():
    result = _parse_draft(VALID_DRAFT)
    assert result["items"][0]["title"] == "T1"

def test_parse_draft_raises_on_no_json():
    with pytest.raises(ValueError, match="No parseable JSON"):
        _parse_draft("Just plain prose with no JSON block.")

def test_parse_draft_raises_on_missing_items_key():
    bad = json.dumps({"issue_date": "2026-09-24", "excluded": []})
    with pytest.raises(ValueError, match="missing 'items'"):
        _parse_draft(f"```json\n{bad}\n```")

# --- Tool dispatch tests ---

def test_dispatch_tool_unknown_name(tmp_path):
    db_path = tmp_path / "test.db"
    import sqlite3
    sqlite3.connect(str(db_path)).close()
    result = _dispatch_tool("nonexistent_tool", {}, db_path)
    assert "error" in result

def test_build_tool_definitions_returns_list():
    tools = _build_tool_definitions()
    assert isinstance(tools, list)
    assert len(tools) == 6
    names = {t["name"] for t in tools}
    assert "get_jira_features" in names
    assert "get_meeting_insights" in names

# --- Agentic loop tests (mocked Anthropic client) ---

def _make_text_response(text: str):
    block = MagicMock()
    block.type = "text"
    block.text = text
    resp = MagicMock()
    resp.stop_reason = "end_turn"
    resp.content = [block]
    return resp

def _make_tool_response(tool_name: str, tool_id: str, inputs: dict):
    block = MagicMock()
    block.type = "tool_use"
    block.name = tool_name
    block.id = tool_id
    block.input = inputs
    resp = MagicMock()
    resp.stop_reason = "tool_use"
    resp.content = [block]
    return resp

def test_loop_terminates_on_end_turn(tmp_path):
    from hot_topics_synthesize import run_agentic_loop
    ctx = {
        "generated_at": "2026-09-24T00:00:00Z",
        "week_window": {"start": "2026-09-21", "end": "2026-09-27"},
        "active_releases": [],
        "meeting_sessions_this_week": [],
        "prior_issue_available": False,
    }
    draft_text = f"```json\n{VALID_DRAFT}\n```"
    db_path = tmp_path / "reporting.db"
    import sqlite3; sqlite3.connect(str(db_path)).close()

    with patch("hot_topics_synthesize.anthropic.Anthropic") as MockClient:
        instance = MockClient.return_value
        instance.messages.create.return_value = _make_text_response(draft_text)
        result = run_agentic_loop(ctx, db_path=db_path, api_key="test-key",
                                  config={"max_tool_calls": 5, "opus_model": "claude-opus-4-8"})
    assert result["items"][0]["title"] == "T1"

def test_loop_calls_fallback_at_max_tool_calls(tmp_path):
    from hot_topics_synthesize import run_agentic_loop
    ctx = {
        "generated_at": "2026-09-24T00:00:00Z",
        "week_window": {"start": "2026-09-21", "end": "2026-09-27"},
        "active_releases": [],
        "meeting_sessions_this_week": [],
        "prior_issue_available": False,
    }
    db_path = tmp_path / "reporting.db"
    import sqlite3; sqlite3.connect(str(db_path)).close()
    draft_text = f"```json\n{VALID_DRAFT}\n```"

    with patch("hot_topics_synthesize.anthropic.Anthropic") as MockClient:
        instance = MockClient.return_value
        # First 3 calls: tool_use; 4th call: end_turn (fallback draft)
        tool_resp = _make_tool_response("get_jira_features", "tid1", {"release": "November Q4"})
        end_resp = _make_text_response(draft_text)
        instance.messages.create.side_effect = [tool_resp, tool_resp, tool_resp, end_resp]
        result = run_agentic_loop(ctx, db_path=db_path, api_key="test-key",
                                  config={"max_tool_calls": 3, "opus_model": "claude-opus-4-8"})
    assert result["items"][0]["title"] == "T1"
    # Fallback message should have been sent (4 calls total)
    assert instance.messages.create.call_count == 4
```

- [ ] **Step 2: Run tests — expect ImportError**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_synthesize.py -v 2>&1 | head -10
```

- [ ] **Step 3: Write `hot_topics_synthesize.py`**

`Reporting/hot_topics/scripts/hot_topics_synthesize.py`:
```python
from __future__ import annotations
import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

import anthropic

# Resolve shared scripts on path
_SCRIPTS = Path(__file__).parent
sys.path.insert(0, str(_SCRIPTS))

from hot_topics_tools import (
    get_jira_features, get_raid_items, get_cr_summary,
    get_milestone_signals, get_task_signals, get_meeting_insights,
)
from hot_topics_render import render_html
from hot_topics_qc import run_qc

_SYSTEM = """You are the author of the BIOS Weekly Update | Key Things to Know.

RULES (non-negotiable):
- Draft exactly 7–12 items total across all sections.
- Section order: Program Operations (with Program Pulse sub-section) → NOAM Coil → August Releases (omit if empty) → November Q4.
- February 2027 Q1 content goes in Program Pulse only — never its own section.
- Each item: bold title + one paragraph (~50–70 words). Facts first. No separate narration of implications.
- No relative time references (no "last week", "next week", "recently", "soon").
- No adverbs. No filler phrases. No urgency language.
- No named individuals anywhere — refer to role or team only.
- Completed events marked COMPLETE in the title.
- Governance criticism or pointed process critique → put in "excluded" array with routing_reason "Leadership Brief — governance content". Never in the email items.
- Prior issue context is for carryforward only — update language to reflect this week, never repeat verbatim.

OUTPUT FORMAT (required — return a fenced JSON block):
```json
{
  "issue_date": "YYYY-MM-DD",
  "items": [
    {
      "section": "Program Operations|NOAM Coil|August Releases|November Q4|Program Pulse",
      "title": "string",
      "body": "string",
      "status": "on_track|open_risk",
      "august_prefix": "August Retro|August Q3|null"
    }
  ],
  "excluded": [
    {"title": "string", "body": "string", "routing_reason": "string"}
  ]
}
```
"""

def _build_tool_definitions() -> list[dict]:
    return [
        {
            "name": "get_jira_features",
            "description": "Get JIRA features (Story/Feature/Epic) for a release. Use to find what was delivered or is in progress.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "Release/fix version name"},
                    "status": {"type": "string", "description": "Filter by status (e.g. 'Done', 'In Progress')"},
                    "date_range": {"type": "object", "description": "Optional {start, end} ISO date strings"}
                },
                "required": ["release"]
            }
        },
        {
            "name": "get_raid_items",
            "description": "Get open RAID items (Risk/Action/Issue/Decision) for a release.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string"},
                    "severity": {"type": "string", "description": "Filter by priority/severity (e.g. 'High')"}
                },
                "required": ["release"]
            }
        },
        {
            "name": "get_cr_summary",
            "description": "Get Change Requests for a release.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string"},
                    "status": {"type": "string"}
                },
                "required": ["release"]
            }
        },
        {
            "name": "get_milestone_signals",
            "description": "Get Smartsheet milestone-level rows for a release within a date window.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string"},
                    "date_range": {"type": "object", "description": "{start, end} ISO date strings"}
                },
                "required": ["release"]
            }
        },
        {
            "name": "get_task_signals",
            "description": "Get Smartsheet task rows (depth 3-4) for a release.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string"},
                    "status": {"type": "string"},
                    "date_range": {"type": "object"}
                },
                "required": ["release"]
            }
        },
        {
            "name": "get_meeting_insights",
            "description": "Get meeting session briefs, decisions, risks, and action items for a date range.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "date_range": {"type": "object", "description": "{start, end} ISO date strings (required)"},
                    "topic": {"type": "string", "description": "Optional keyword filter on brief text"}
                },
                "required": ["date_range"]
            }
        },
    ]

def _dispatch_tool(name: str, args: dict, db_path: Path) -> dict | list:
    dispatch = {
        "get_jira_features": lambda a: get_jira_features(db_path, **a),
        "get_raid_items": lambda a: get_raid_items(db_path, **a),
        "get_cr_summary": lambda a: get_cr_summary(db_path, **a),
        "get_milestone_signals": lambda a: get_milestone_signals(db_path, **a),
        "get_task_signals": lambda a: get_task_signals(db_path, **a),
        "get_meeting_insights": lambda a: get_meeting_insights(db_path, **a),
    }
    fn = dispatch.get(name)
    if fn is None:
        return {"error": f"Unknown tool: {name}"}
    try:
        return fn(args)
    except Exception as exc:
        return {"error": str(exc)}

def _parse_draft(text: str) -> dict:
    # Try fenced JSON block first
    m = re.search(r'```json\s*([\s\S]+?)\s*```', text)
    if m:
        raw = m.group(1)
    else:
        # Try bare JSON (entire response is JSON)
        raw = text.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"No parseable JSON in Opus response: {exc}") from exc
    if "items" not in data:
        raise ValueError("Opus response JSON missing 'items' key")
    return data

def run_agentic_loop(ctx: dict, db_path: Path, api_key: str, config: dict,
                     feedback: Optional[str] = None) -> dict:
    client = anthropic.Anthropic(api_key=api_key)
    tools = _build_tool_definitions()
    max_calls: int = config.get("max_tool_calls", 20)
    model: str = config.get("opus_model", "claude-opus-4-8")

    user_content = f"Here is the program context for this week:\n\n```json\n{json.dumps(ctx, indent=2)}\n```"
    if feedback:
        user_content += f"\n\nRevision instructions from the author:\n{feedback}"
    user_content += "\n\nDraft the weekly issue now. Use tools to query whatever context you need first."

    messages = [{"role": "user", "content": user_content}]
    call_count = 0

    while True:
        resp = client.messages.create(
            model=model,
            max_tokens=8192,
            system=[{"type": "text", "text": _SYSTEM,
                     "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
        )

        if resp.stop_reason == "end_turn":
            text = next((b.text for b in resp.content if b.type == "text"), "")
            return _parse_draft(text)

        if resp.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": resp.content})
            tool_results = []
            for block in resp.content:
                if block.type == "tool_use":
                    call_count += 1
                    result = _dispatch_tool(block.name, block.input, db_path)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(result, default=str),
                    })
            messages.append({"role": "user", "content": tool_results})

            if call_count >= max_calls:
                messages.append({
                    "role": "user",
                    "content": "Tool call limit reached. You must draft the weekly issue now using the context you have gathered."
                })
                resp2 = client.messages.create(
                    model=model, max_tokens=8192,
                    system=[{"type": "text", "text": _SYSTEM,
                             "cache_control": {"type": "ephemeral"}}],
                    tools=[], messages=messages,
                )
                text = next((b.text for b in resp2.content if b.type == "text"), "")
                return _parse_draft(text)

def _resolve_api_key(root: Path) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        env_file = root / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if line.startswith("ANTHROPIC_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not found in environment or .env")
    return key

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--feedback", type=str, default=None)
    args = parser.parse_args()
    root = args.root.resolve()

    from hot_topics_assemble import load_config
    cfg = load_config(root)
    outputs_dir = root / cfg["outputs_dir"]
    ctx_path = outputs_dir / "hot_topics_context.json"

    if not ctx_path.exists():
        print("[synthesize] FATAL: hot_topics_context.json not found — run assemble first")
        return 1

    ctx = json.loads(ctx_path.read_text())
    db_path = root / "reporting.db"
    api_key = _resolve_api_key(root)

    print("[synthesize] Starting agentic loop…")
    try:
        draft = run_agentic_loop(ctx, db_path=db_path, api_key=api_key,
                                 config=cfg, feedback=args.feedback)
    except ValueError as exc:
        error_out = outputs_dir / "hot_topics_error.json"
        error_out.write_text(json.dumps({"error": str(exc)}))
        print(f"[synthesize] FATAL: {exc}")
        return 1

    items = draft.get("items", [])
    excluded = draft.get("excluded", [])
    issue_date = draft.get("issue_date", "")

    html = render_html(items, issue_date)
    qc = run_qc(html, len(items))

    (outputs_dir / "hot_topics_latest.html").write_text(html, encoding="utf-8")
    (outputs_dir / "hot_topics_qc.json").write_text(json.dumps(qc, indent=2))
    (outputs_dir / "hot_topics_excluded.json").write_text(json.dumps(excluded, indent=2))

    hard_fails = [c["id"] for c in qc["checks"] if c["result"] == "fail"]
    print(f"[synthesize] Done — {len(items)} items, QC: {qc['overall']}"
          + (f", hard fails: {hard_fails}" if hard_fails else ""))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run tests**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/test_synthesize.py -v
```
Expected: all 8 tests PASS (Anthropic client mocked — no real API calls).

- [ ] **Step 5: Commit**

```bash
git add Reporting/hot_topics/scripts/hot_topics_synthesize.py Reporting/hot_topics/scripts/tests/test_synthesize.py
git commit -m "feat(hot-topics): agentic Opus synthesis loop with QC and HTML render"
```

---

## Task 7: Platform server endpoints

**Files:**
- Modify: `Reporting/platform_server.py`

Find the end of the program ops endpoint block (search for `# ── PROGRAM OPS` or the last `@app.post` in that section). Add the five new Hot Topics endpoints immediately after.

- [ ] **Step 1: Locate the insertion point**

```bash
grep -n "program.ops\|program_ops\|po_refresh\|hot.topics" Reporting/platform_server.py | tail -20
```
Note the line number of the last program ops endpoint so you know where to insert.

- [ ] **Step 2: Add the five endpoints**

Insert after the last program ops endpoint in `Reporting/platform_server.py`:

```python
# ── HOT TOPICS ────────────────────────────────────────────────────────────────

_HT_SCRIPTS = root / "hot_topics" / "scripts"
_HT_OUTPUTS = root / "hot_topics" / "outputs"


@app.post("/api/hot-topics/generate")
async def api_ht_generate():
    """Run Stage 1 (assemble) + Stage 2 (synthesize). Returns QC + excluded on completion."""
    assemble = _HT_SCRIPTS / "hot_topics_assemble.py"
    synthesize = _HT_SCRIPTS / "hot_topics_synthesize.py"
    for script in (assemble, synthesize):
        if not script.exists():
            return {"status": "error", "message": f"{script.name} not found"}
    import subprocess
    r1 = subprocess.run(
        [sys.executable, str(assemble), "--root", str(root)],
        capture_output=True, text=True, timeout=60,
    )
    if r1.returncode != 0:
        return {"status": "error", "stage": "assemble",
                "message": r1.stdout[-2000:] + r1.stderr[-500:]}
    r2 = subprocess.run(
        [sys.executable, str(synthesize), "--root", str(root)],
        capture_output=True, text=True, timeout=300,
    )
    status = "ok" if r2.returncode == 0 else "error"
    qc, excluded = {}, []
    qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
    exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
    if qc_path.exists():
        qc = json.loads(qc_path.read_text())
    if exc_path.exists():
        excluded = json.loads(exc_path.read_text())
    return {"status": status, "returncode": r2.returncode,
            "stdout": r2.stdout[-2000:], "qc": qc, "excluded": excluded}


@app.post("/api/hot-topics/refine")
async def api_ht_refine(request: Request):
    """Re-run Stage 2 only with author feedback. Skips assemble."""
    body = await request.json()
    feedback = body.get("feedback", "").strip()
    if not feedback:
        return {"status": "error", "message": "feedback is required"}
    synthesize = _HT_SCRIPTS / "hot_topics_synthesize.py"
    if not synthesize.exists():
        return {"status": "error", "message": "hot_topics_synthesize.py not found"}
    ctx_path = _HT_OUTPUTS / "hot_topics_context.json"
    if not ctx_path.exists():
        return {"status": "error", "message": "No context found — run generate first"}
    import subprocess
    r = subprocess.run(
        [sys.executable, str(synthesize), "--root", str(root), "--feedback", feedback],
        capture_output=True, text=True, timeout=300,
    )
    qc, excluded = {}, []
    qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
    exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
    if qc_path.exists():
        qc = json.loads(qc_path.read_text())
    if exc_path.exists():
        excluded = json.loads(exc_path.read_text())
    return {"status": "ok" if r.returncode == 0 else "error",
            "returncode": r.returncode, "stdout": r.stdout[-2000:],
            "qc": qc, "excluded": excluded}


@app.post("/api/hot-topics/issue")
async def api_ht_issue(request: Request):
    """Archive hot_topics_latest.html as a dated issued version."""
    body = await request.json()
    issue_date = body.get("issue_date", "").strip()
    if not issue_date:
        from datetime import date as _date
        issue_date = _date.today().isoformat()
    # Block if hard QC fails present
    qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
    if qc_path.exists():
        qc = json.loads(qc_path.read_text())
        hard_fail_ids = {
            "item_count","section_order","august_conditional","feb27_in_pulse",
            "no_named_individuals","no_relative_time","amber_symbol_only",
            "footer_verbatim","inline_styles_only","no_div_in_td","no_border_radius",
        }
        failed = [c["id"] for c in qc.get("checks", [])
                  if c["result"] == "fail" and c["id"] in hard_fail_ids]
        if failed:
            return JSONResponse(
                status_code=409,
                content={"status": "qc_blocked", "failed_checks": failed}
            )
    latest = _HT_OUTPUTS / "hot_topics_latest.html"
    if not latest.exists():
        return {"status": "error", "message": "No draft to issue — run generate first"}
    archive = _HT_OUTPUTS / f"hot_topics_{issue_date}.html"
    archive.write_bytes(latest.read_bytes())
    return {"status": "ok", "archived_as": archive.name, "issue_date": issue_date}


@app.get("/api/hot-topics/latest")
async def api_ht_latest():
    """Return current draft HTML path, QC results, excluded items, and archive list."""
    latest = _HT_OUTPUTS / "hot_topics_latest.html"
    qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
    exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
    archives = sorted(
        [p.name for p in _HT_OUTPUTS.glob("hot_topics_20*.html")],
        reverse=True
    )
    return {
        "has_draft": latest.exists(),
        "qc": json.loads(qc_path.read_text()) if qc_path.exists() else None,
        "excluded": json.loads(exc_path.read_text()) if exc_path.exists() else [],
        "last_issued": archives[0].replace("hot_topics_", "").replace(".html", "")
                       if archives else None,
        "archives": archives[:10],
    }


@app.get("/api/hot-topics/preview")
async def api_ht_preview():
    """Serve the latest draft HTML for iframe preview."""
    latest = _HT_OUTPUTS / "hot_topics_latest.html"
    if not latest.exists():
        return HTMLResponse("<p>No draft generated yet.</p>")
    from starlette.responses import HTMLResponse
    return HTMLResponse(latest.read_text(encoding="utf-8"))
```

Also add `from starlette.responses import JSONResponse` to the imports at the top of the file if not already present, and verify `Request` is imported from `starlette.requests` or `fastapi`.

- [ ] **Step 3: Smoke test endpoints**

Start the server and test each endpoint:
```bash
python Reporting/platform_server.py
# In another terminal:
curl -s http://localhost:8000/api/hot-topics/latest | python -m json.tool
curl -s -X POST http://localhost:8000/api/hot-topics/generate | python -m json.tool
```

- [ ] **Step 4: Commit**

```bash
git add Reporting/platform_server.py
git commit -m "feat(hot-topics): 5 platform server API endpoints"
```

---

## Task 8: App.html — Hot Topics SPA section

**Files:**
- Modify: `Reporting/platform_server/app.html`

- [ ] **Step 1: Add nav entry**

Search for the Program Operations nav entry in `app.html` (look for `view-program_ops` or `Program Ops` in the sidebar nav list). Add the Hot Topics nav entry immediately after it:

```html
<li onclick="showView('hot_topics')" id="nav-hot_topics">
  <span class="nav-icon">📋</span> Hot Topics
</li>
```

(Match the exact `<li>` structure of the adjacent Program Ops nav entry.)

- [ ] **Step 2: Add view section**

Find `<!-- ── PROGRAM OPS ── -->` and the closing `</div>` of its view div. Insert immediately after:

```html
<!-- ── HOT TOPICS ── -->
<div class="view" id="view-hot_topics" style="display:none;">
  <div class="scroll-view">
    <div style="padding:20px 24px 0;">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px;">
        <h2 style="margin:0;font-size:1.1rem;font-weight:700;">Hot Topics</h2>
        <span style="font-size:12px;color:var(--text-m);">BIOS Weekly Update | Key Things to Know</span>
        <span id="ht-last-issued" style="font-size:11px;color:var(--text-m);margin-left:auto;"></span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px;">
        <button id="ht-generate-btn" onclick="htGenerate()"
          style="padding:7px 18px;background:var(--accent);color:#fff;border:none;border-radius:var(--r-sm);font-weight:600;font-size:13px;cursor:pointer;">
          Generate
        </button>
        <span id="ht-status" style="font-size:12px;color:var(--text-m);align-self:center;"></span>
      </div>
    </div>

    <!-- Preview iframe -->
    <div style="padding:0 24px 16px;">
      <div style="border:1px solid var(--border);border-radius:var(--r-sm);overflow:hidden;min-height:200px;background:#eef1f5;">
        <iframe id="ht-preview-frame" src="about:blank" sandbox="allow-same-origin"
          style="width:100%;border:none;min-height:600px;"
          title="Hot Topics preview"></iframe>
      </div>
    </div>

    <!-- QC + Exclusions row -->
    <div style="padding:0 24px 16px;display:grid;grid-template-columns:1fr 1fr;gap:16px;">
      <!-- QC Panel -->
      <div style="border:1px solid var(--border);border-radius:var(--r-sm);padding:14px;">
        <div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--text-m);margin-bottom:10px;">
          Quality Checklist
        </div>
        <div id="ht-qc-list" style="font-size:12px;line-height:1.7;"></div>
      </div>
      <!-- Exclusions Panel -->
      <div style="border:1px solid var(--border);border-radius:var(--r-sm);padding:14px;">
        <div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--text-m);margin-bottom:10px;">
          Excluded Items
        </div>
        <div id="ht-excluded-list" style="font-size:12px;line-height:1.7;"></div>
      </div>
    </div>

    <!-- Feedback / Refine -->
    <div style="padding:0 24px 16px;">
      <div style="border:1px solid var(--border);border-radius:var(--r-sm);padding:14px;">
        <div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--text-m);margin-bottom:8px;">
          Refinement
        </div>
        <textarea id="ht-feedback-input" rows="3" placeholder="Enter revision instructions…"
          style="width:100%;box-sizing:border-box;font-size:12.5px;padding:8px;border:1px solid var(--border);border-radius:var(--r-sm);font-family:inherit;resize:vertical;"></textarea>
        <div style="margin-top:8px;display:flex;gap:8px;align-items:center;">
          <button onclick="htRefine()"
            style="padding:6px 16px;background:var(--surface);border:1px solid var(--border);border-radius:var(--r-sm);font-size:12px;font-weight:600;cursor:pointer;">
            Refine
          </button>
        </div>
      </div>
    </div>

    <!-- Mark as Issued -->
    <div style="padding:0 24px 32px;">
      <div style="display:flex;align-items:center;gap:12px;">
        <button id="ht-issue-btn" onclick="htIssue()" disabled
          style="padding:7px 18px;background:var(--accent);color:#fff;border:none;border-radius:var(--r-sm);font-weight:600;font-size:13px;cursor:pointer;opacity:0.5;">
          Mark as Issued
        </button>
        <input type="date" id="ht-issue-date"
          style="font-size:12px;padding:6px;border:1px solid var(--border);border-radius:var(--r-sm);" />
        <span id="ht-issue-status" style="font-size:12px;color:var(--text-m);"></span>
      </div>
    </div>
  </div>
</div>
```

- [ ] **Step 3: Add JavaScript**

Find the closing `</script>` tag (or the last JS function before it). Add the Hot Topics JS functions before it:

```javascript
// ── HOT TOPICS ──────────────────────────────────────────────────────────────

async function loadHotTopics() {
  try {
    const data = await fetch('/api/hot-topics/latest').then(r => r.json());
    _htRenderQC(data.qc);
    _htRenderExclusions(data.excluded || []);
    if (data.has_draft) {
      document.getElementById('ht-preview-frame').src = '/api/hot-topics/preview';
    }
    if (data.last_issued) {
      document.getElementById('ht-last-issued').textContent = `Last issued: ${data.last_issued}`;
    }
    // Set today as default issue date
    const today = new Date().toISOString().split('T')[0];
    document.getElementById('ht-issue-date').value = today;
    _htUpdateIssueBtn(data.qc);
  } catch(e) { console.error('Hot Topics load error:', e); }
}

async function htGenerate() {
  _htSetStatus('Assembling context…');
  document.getElementById('ht-generate-btn').disabled = true;
  try {
    const data = await fetch('/api/hot-topics/generate', {method:'POST'}).then(r => r.json());
    if (data.status === 'ok') {
      document.getElementById('ht-preview-frame').src = '/api/hot-topics/preview?' + Date.now();
      _htRenderQC(data.qc);
      _htRenderExclusions(data.excluded || []);
      _htUpdateIssueBtn(data.qc);
      _htSetStatus('Generated.');
    } else {
      _htSetStatus('Error: ' + (data.message || data.stdout || 'unknown'));
    }
  } catch(e) { _htSetStatus('Request failed: ' + e.message); }
  document.getElementById('ht-generate-btn').disabled = false;
}

async function htRefine() {
  const feedback = document.getElementById('ht-feedback-input').value.trim();
  if (!feedback) return;
  _htSetStatus('Refining…');
  try {
    const data = await fetch('/api/hot-topics/refine', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({feedback})
    }).then(r => r.json());
    if (data.status === 'ok') {
      document.getElementById('ht-preview-frame').src = '/api/hot-topics/preview?' + Date.now();
      _htRenderQC(data.qc);
      _htRenderExclusions(data.excluded || []);
      _htUpdateIssueBtn(data.qc);
      _htSetStatus('Refined.');
    } else {
      _htSetStatus('Error: ' + (data.message || data.stdout || 'unknown'));
    }
  } catch(e) { _htSetStatus('Request failed: ' + e.message); }
}

async function htIssue() {
  const issueDate = document.getElementById('ht-issue-date').value;
  document.getElementById('ht-issue-status').textContent = 'Issuing…';
  try {
    const resp = await fetch('/api/hot-topics/issue', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({issue_date: issueDate})
    });
    const data = await resp.json();
    if (resp.status === 409) {
      document.getElementById('ht-issue-status').textContent =
        'Blocked — QC hard fails: ' + data.failed_checks.join(', ');
    } else if (data.status === 'ok') {
      document.getElementById('ht-issue-status').textContent = `Issued as ${data.archived_as}`;
      document.getElementById('ht-last-issued').textContent = `Last issued: ${data.issue_date}`;
    } else {
      document.getElementById('ht-issue-status').textContent = 'Error: ' + (data.message || '');
    }
  } catch(e) { document.getElementById('ht-issue-status').textContent = 'Request failed.'; }
}

function _htSetStatus(msg) {
  document.getElementById('ht-status').textContent = msg;
}

function _htUpdateIssueBtn(qc) {
  const btn = document.getElementById('ht-issue-btn');
  if (!qc) { btn.disabled = true; btn.style.opacity = '0.5'; return; }
  const hardFailIds = new Set([
    'item_count','section_order','august_conditional','feb27_in_pulse',
    'no_named_individuals','no_relative_time','amber_symbol_only',
    'footer_verbatim','inline_styles_only','no_div_in_td','no_border_radius'
  ]);
  const hasFail = (qc.checks || []).some(c => c.result === 'fail' && hardFailIds.has(c.id));
  btn.disabled = hasFail;
  btn.style.opacity = hasFail ? '0.5' : '1';
}

function _htRenderQC(qc) {
  const el = document.getElementById('ht-qc-list');
  if (!qc || !qc.checks) { el.textContent = 'No QC data yet.'; return; }
  el.innerHTML = qc.checks.map(c => {
    const icon = c.result === 'pass' ? '✓' : c.result === 'warn' ? '⚠' : '✗';
    const color = c.result === 'pass' ? 'var(--success,#2d5fa6)' : c.result === 'warn' ? '#D97706' : '#c0392b';
    const detail = c.detail ? ` <span style="color:var(--text-m);font-size:11px;">${c.detail}</span>` : '';
    return `<div><span style="color:${color};font-weight:700;">${icon}</span> ${c.label}${detail}</div>`;
  }).join('');
}

function _htRenderExclusions(excluded) {
  const el = document.getElementById('ht-excluded-list');
  if (!excluded.length) { el.textContent = 'No excluded items.'; return; }
  el.innerHTML = excluded.map(e =>
    `<div style="margin-bottom:8px;padding:8px;background:var(--grey-bg,#f5f5f5);border-radius:var(--r-sm);">
      <div style="font-weight:600;">${e.title}</div>
      <div style="color:var(--text-m);font-size:11px;">${e.routing_reason}</div>
    </div>`
  ).join('');
}
```

- [ ] **Step 4: Wire `loadHotTopics()` into `showView`**

Find the `showView` function (or equivalent navigation handler) in `app.html`. Add a case for `hot_topics`:

```javascript
// Inside showView() or the nav click handler — add alongside other view cases:
if (view === 'hot_topics') loadHotTopics();
```

- [ ] **Step 5: Test in browser**

Start `platform_server.py`, navigate to Hot Topics section, click Generate. Verify preview iframe loads, QC panel populates, and "Mark as Issued" is disabled when hard fails are present.

- [ ] **Step 6: Commit**

```bash
git add Reporting/platform_server/app.html
git commit -m "feat(hot-topics): SPA section with generate/refine/issue flow"
```

---

## Task 9: Platform hub card

**Files:**
- Modify: `Reporting/platform_hub/scripts/platform_hub.py`

- [ ] **Step 1: Locate the hot topics outputs in the hub script**

Add a helper near the other output-path checks (around where `program_ops_brief_latest.html` is checked):

```python
# Hot Topics last issued — pick most recent dated archive
import re as _re
_ht_outputs = root / "hot_topics" / "outputs"
_ht_archives = sorted(
    [p for p in _ht_outputs.glob("hot_topics_20*.html")
     if _re.match(r"hot_topics_\d{4}-\d{2}-\d{2}\.html$", p.name)],
    key=lambda p: p.name, reverse=True
) if _ht_outputs.exists() else []
ht_last_issued = _ht_archives[0].name.replace("hot_topics_", "").replace(".html", "") \
                 if _ht_archives else None
```

- [ ] **Step 2: Build the card HTML string**

Near the other card link builders, add:

```python
if ht_last_issued:
    ht_link = (
        f'<a href="#" onclick="alert(\'Open the platform server and navigate to Hot Topics\')" '
        f'class="pi-btn pi-btn-ghost">📋 Hot Topics &rarr;</a>'
        f'<span style="font-size:var(--pi-text-xs);color:var(--pi-success);margin-left:var(--sp-1)">'
        f'Last issued: {ht_last_issued}</span>'
    )
else:
    ht_link = '<span class="pi-badge pi-badge-neutral">No issue on record</span>'
```

- [ ] **Step 3: Insert the card into the HTML template**

Find the Program Ops card block in the hub template (search for `id="program-ops-section"`). Add the Hot Topics card immediately after it:

```python
# In the f-string / template where cards are rendered:
"""
<!-- Hot Topics -->
<div class="pi-card pi-animate pi-animate-4" id="hot-topics-section">
  <div class="pi-card-title"><span class="icon">📋</span>Hot Topics</div>
  <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">BIOS Weekly Update — on-demand Opus-generated email digest with QC and governed archival.</p>
  <div style="display:flex;gap:var(--sp-2);flex-wrap:wrap;align-items:center">
    {ht_link}
  </div>
</div>
"""
```

- [ ] **Step 4: Regenerate the hub and verify**

```bash
python Reporting/platform_hub/scripts/platform_hub.py --root Reporting/
```
Open `Reporting/platform_hub.html` and confirm the Hot Topics card is visible with the correct last-issued date (or "No issue on record").

- [ ] **Step 5: Run full test suite to confirm no regressions**

```bash
cd "Reporting/hot_topics/scripts"
python -m pytest tests/ -v
```
All tests should pass.

- [ ] **Step 6: Final commit**

```bash
git add Reporting/platform_hub/scripts/platform_hub.py
git commit -m "feat(hot-topics): platform hub card with last-issued date"
```

---

## Self-Review Notes

**Spec coverage verified:**
- ✅ Three-source aggregation (SS via SQLite, meeting_minutes via SQLite, prior week HTML)
- ✅ JIRA features/RAID/CR via 3 dedicated tool functions
- ✅ Agentic Opus loop with 20-call budget
- ✅ Name scrubbing at tool layer
- ✅ Carryforward via prior archive loading
- ✅ Section order + August Releases conditional suppression
- ✅ February 2027 Q1 → Program Pulse routing
- ✅ 14-point QC with hard fail / warn split
- ✅ Governance exclusion panel in SPA
- ✅ "Mark as Issued" blocked on hard fails (409 response)
- ✅ Archive mechanism for carryforward enablement
- ✅ Platform hub card
- ✅ On-demand only (no orchestrator step)
- ✅ Outlook-safe HTML constraints enforced by renderer and tested by QC

**Review Focus items — tests added:**
1. Empty meeting minutes → `test_get_meeting_insights_empty_window` + `test_build_bootstrap_no_sessions_empty_list`
2. No prior archive → `test_build_bootstrap_no_prior_issue`
3. Max tool calls fallback → `test_loop_calls_fallback_at_max_tool_calls`
4. Opus returns no JSON → `test_parse_draft_raises_on_no_json`
5. Hard fail blocks issuance → `test_qc_overall_fail_when_hard_fail_present` (server-side) + `api_ht_issue` 409 response + `_htUpdateIssueBtn` disabling button client-side

**Open questions from spec (implementer must verify before writing SQL):**
1. Exact JIRA `issue_type` values for RAID items and CRs — run `SELECT DISTINCT issue_type FROM issue_current LIMIT 30`
2. Active release detection column — verify `status NOT IN ('Complete','Cancelled')` on `ss_ipp_row_current` matches the platform's definition, or find the actual active flag
3. SS `depth_level` values — verify 3 and 4 are the right depth filter values
4. Confirm `status_class` values in `issue_fix_version` for signal counts
5. Verify `Request` and `JSONResponse` import paths in `platform_server.py` before adding endpoints
