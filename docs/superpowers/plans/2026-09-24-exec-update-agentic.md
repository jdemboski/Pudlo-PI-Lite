# Agentic BIOS Executive Update Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace deterministic narrative generation in the BIOS Executive Update with a Claude Opus agent loop that discovers program signals via 8 SQLite tools and produces structured Progress / Watch Areas / Focus Areas JSON consumed by both the slide and HTML renderers.

**Architecture:** A single discovery agent (`claude-opus-4-8`) with 8 SQLite-querying tools assembles a structured JSON output keyed to three slide zones. That JSON is adapted for `narrative_auditor.py` validation, then consumed by two renderers: `exec_update_render_slides.py` (PPTX zones) and `exec_update_render_html.py` (7-section HTML). A new platform server SPA section provides generate/refine/status flow with a hub card showing last-issued state.

**Tech Stack:** Python 3.11+, `anthropic` SDK, SQLite (`reporting.db`), python-pptx (existing), Flask (existing platform server), HTML/CSS/JS (existing app.html patterns)

**Spec:** `docs/superpowers/specs/2026-09-24-exec-update-agentic-design.md`

## Global Constraints

- DB path: `{root}/shared/db/reporting.db` — never hardcode, always derive from `--root` arg
- Model: `claude-opus-4-8` for synthesis (from `ai_models.json` `exec_update_synthesis` task)
- Max tool calls: 20; inject forcing message at call 18
- Output item counts: Progress 3–5, Watch Areas 3–5, Focus Areas 2–3
- No IPP% vs JIRA% comparison in any generated item
- No named individuals — roles only (PMI, Solution Lead, Test Factory, Program Leadership)
- No relative dates — absolute dates or working-day counts only
- Every item must carry a source tag: `JIRA | SS | RAID | CR | MEETING`
- `narrative_auditor.py` is not modified — pipeline adapts to its interface via an adapter
- PPTX assembly and design tokens in `generate_exec_slides.py` are not modified

## Review Focus

- **Agent stops before forcing message fires:** QC validates item counts regardless of how the loop ended — not only when forced. Test cold path where agent produces `end_turn` early with insufficient items.
- **Source tags silently missing:** Agent may omit source tags on some items. QC rejects items with empty/missing `source` — test this explicitly, not just count validation.
- **Empty section collapsing in HTML:** If agent produces 0 `focus_areas` (QC should reject, but defensive rendering matters) — renderer must not emit an empty blue band. Test graceful collapse explicitly.
- **Cold start — no prior output JSON:** `exec_update_assemble.py` must handle first-run where `exec_update_draft.json` does not yet exist, without raising. Test this scenario.
- **Auditor payload shape mismatch:** `narrative_auditor.py` expects `executive_summary.narrative_paragraphs` — adapter must produce that key from agent zone content, not leave it absent.

---

### Task 1: Data Assembly (`exec_update_assemble.py`)

**Files:**
- Create: `Reporting/exec_report/scripts/exec_update_assemble.py`
- Create: `Reporting/exec_report/tests/test_exec_update_assemble.py`

**Interfaces:**
- Produces: `build_context(root: str) -> dict` written to `exec_report/outputs/exec_update_context.json`
- Context shape:
```python
{
    "generated_at": "ISO-8601Z",
    "as_of_date": "YYYY-MM-DD",
    "working_days_to_nov4": int,
    "active_releases": [
        {
            "name": str,
            "ss_release": str,
            "jira_fix_version": str,
            "signal_counts": {
                "p1_p2_open": int,
                "milestones_overdue": int,
                "ss_at_risk": int,
                "features_in_dev": int,
            }
        }
    ],
    "prior_output_available": bool,
    "prior_output": dict | None,
}
```

- [ ] **Step 1: Write failing tests**

```python
# Reporting/exec_report/tests/test_exec_update_assemble.py
import sqlite3, json, pytest
from pathlib import Path
from exec_update_assemble import build_context, _working_days_to_nov4


def _make_db(tmp: Path) -> str:
    db_dir = tmp / "shared" / "db"
    db_dir.mkdir(parents=True)
    con = sqlite3.connect(db_dir / "reporting.db")
    con.executescript("""
        CREATE TABLE ss_ipp_row_current (
            release TEXT, status TEXT, row_type TEXT, depth INTEGER, due_date TEXT
        );
        INSERT INTO ss_ipp_row_current VALUES ('Q4 Nov 2026','In Progress','task',3,NULL);
        INSERT INTO ss_ipp_row_current VALUES ('Q4 Nov 2026','At Risk','milestone',2,'2026-10-15');
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status_class TEXT,
            priority TEXT, issue_type TEXT, status TEXT, summary TEXT
        );
        INSERT INTO issue_fix_version VALUES ('BDEV-1','2026.Q4.Nov','active','P1','Bug','In Progress','Defect');
        INSERT INTO issue_fix_version VALUES ('BDEV-2','2026.Q4.Nov','active','P2','Bug','Open','Defect2');
        INSERT INTO issue_fix_version VALUES ('BDEV-3','2026.Q4.Nov','active','Medium','Story','In Progress','Feature');
        CREATE TABLE cross_source_qualification (
            ipp_release TEXT, jira_fix_version TEXT, signal TEXT,
            ipp_completion_pct REAL, jira_done_pct REAL, delta_pct REAL
        );
        INSERT INTO cross_source_qualification VALUES
            ('Q4 Nov 2026','2026.Q4.Nov','significant_gap',88.0,45.0,43.0);
    """)
    con.close()
    return str(tmp)


def test_build_context_returns_required_keys(tmp_path):
    root = _make_db(tmp_path)
    ctx = build_context(root)
    assert "generated_at" in ctx
    assert "active_releases" in ctx
    assert "prior_output_available" in ctx
    assert isinstance(ctx["working_days_to_nov4"], int)


def test_active_releases_signal_counts(tmp_path):
    root = _make_db(tmp_path)
    ctx = build_context(root)
    releases = {r["ss_release"]: r for r in ctx["active_releases"]}
    assert "Q4 Nov 2026" in releases
    counts = releases["Q4 Nov 2026"]["signal_counts"]
    assert counts["p1_p2_open"] == 2


def test_cold_start_no_prior_output(tmp_path):
    root = _make_db(tmp_path)
    ctx = build_context(root)
    assert ctx["prior_output_available"] is False
    assert ctx["prior_output"] is None


def test_prior_output_loaded_when_exists(tmp_path):
    root = _make_db(tmp_path)
    out_dir = tmp_path / "exec_report" / "outputs"
    out_dir.mkdir(parents=True)
    prior = {"headline_summary": "Prior week summary.", "progress": []}
    (out_dir / "exec_update_draft.json").write_text(json.dumps(prior))
    ctx = build_context(root)
    assert ctx["prior_output_available"] is True
    assert ctx["prior_output"]["headline_summary"] == "Prior week summary."


def test_working_days_to_nov4_positive():
    from datetime import date
    days = _working_days_to_nov4(date(2026, 9, 24))
    assert days > 0


def test_context_written_to_outputs(tmp_path):
    root = _make_db(tmp_path)
    build_context(root)
    out = tmp_path / "exec_report" / "outputs" / "exec_update_context.json"
    assert out.exists()
    data = json.loads(out.read_text())
    assert "active_releases" in data


def test_jira_fix_version_resolved_from_cross_source(tmp_path):
    root = _make_db(tmp_path)
    ctx = build_context(root)
    release = next(r for r in ctx["active_releases"] if r["ss_release"] == "Q4 Nov 2026")
    assert release["jira_fix_version"] == "2026.Q4.Nov"
```

- [ ] **Step 2: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_assemble.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_assemble'`

- [ ] **Step 3: Implement `exec_update_assemble.py`**

```python
# Reporting/exec_report/scripts/exec_update_assemble.py
"""Bootstrap context builder for the agentic exec update pipeline."""
from __future__ import annotations
import json, sqlite3, sys
from datetime import date, datetime, timedelta
from pathlib import Path

_NOV4_2026 = date(2026, 11, 4)


def _working_days_to_nov4(from_date: date | None = None) -> int:
    today = from_date or date.today()
    if today >= _NOV4_2026:
        return 0
    count, d = 0, today
    while d < _NOV4_2026:
        d += timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return count


def _db_path(root: str) -> Path:
    return Path(root) / "shared" / "db" / "reporting.db"


def _query_active_releases(con: sqlite3.Connection) -> list[str]:
    rows = con.execute("""
        SELECT DISTINCT release FROM ss_ipp_row_current
        WHERE status NOT IN ('Complete','Not Applicable','Cancelled')
        ORDER BY release
    """).fetchall()
    return [r[0] for r in rows]


def _signal_counts(con: sqlite3.Connection, ss_release: str) -> dict:
    p1p2 = con.execute("""
        SELECT COUNT(*) FROM issue_fix_version
        WHERE fix_version_name = ? AND status_class != 'done'
          AND priority IN ('P1','P2','Highest','High') AND issue_type = 'Bug'
    """, (ss_release,)).fetchone()[0]
    overdue = con.execute("""
        SELECT COUNT(*) FROM ss_ipp_row_current
        WHERE release = ? AND status = 'At Risk'
          AND row_type IN ('milestone','Milestone')
    """, (ss_release,)).fetchone()[0]
    at_risk = con.execute("""
        SELECT COUNT(*) FROM ss_ipp_row_current
        WHERE release = ? AND status = 'At Risk'
    """, (ss_release,)).fetchone()[0]
    in_dev = con.execute("""
        SELECT COUNT(*) FROM issue_fix_version
        WHERE fix_version_name = ? AND status_class = 'active'
          AND issue_type = 'Story'
    """, (ss_release,)).fetchone()[0]
    return {
        "p1_p2_open": p1p2,
        "milestones_overdue": overdue,
        "ss_at_risk": at_risk,
        "features_in_dev": in_dev,
    }


def _load_prior_output(root: str) -> dict | None:
    path = Path(root) / "exec_report" / "outputs" / "exec_update_draft.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def build_context(root: str) -> dict:
    db = _db_path(root)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row

    releases_raw = _query_active_releases(con)
    active = []
    for ss_release in releases_raw:
        row = con.execute("""
            SELECT jira_fix_version FROM cross_source_qualification
            WHERE ipp_release = ? ORDER BY rowid DESC LIMIT 1
        """, (ss_release,)).fetchone()
        jira_fv = row["jira_fix_version"] if row else ss_release
        active.append({
            "name": ss_release,
            "ss_release": ss_release,
            "jira_fix_version": jira_fv,
            "signal_counts": _signal_counts(con, ss_release),
        })
    con.close()

    prior = _load_prior_output(root)
    ctx = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "as_of_date": date.today().isoformat(),
        "working_days_to_nov4": _working_days_to_nov4(),
        "active_releases": active,
        "prior_output_available": prior is not None,
        "prior_output": prior,
    }

    out_dir = Path(root) / "exec_report" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "exec_update_context.json").write_text(
        json.dumps(ctx, indent=2, default=str), encoding="utf-8"
    )
    return ctx


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    args = p.parse_args(argv)
    build_context(args.root)
    print("[assemble] exec_update_context.json written.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests — confirm all pass**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_assemble.py -v
```
Expected: 7 tests pass.

- [ ] **Step 5: Commit**

```bash
git add Reporting/exec_report/scripts/exec_update_assemble.py \
        Reporting/exec_report/tests/test_exec_update_assemble.py
git commit -m "feat(exec-update): data assembly bootstrap context builder"
```

---

### Task 2: Agent Tool Functions (`exec_update_tools.py`)

**Files:**
- Create: `Reporting/exec_report/scripts/exec_update_tools.py`
- Create: `Reporting/exec_report/tests/test_exec_update_tools.py`

**Interfaces:**
- Produces 8 functions, all signature: `fn(db_path: Path, **kwargs) -> list[dict]`
- All consumed by `_dispatch_tool()` in Task 3

- [ ] **Step 1: Write failing tests**

```python
# Reporting/exec_report/tests/test_exec_update_tools.py
import sqlite3, pytest
from pathlib import Path
from exec_update_tools import (
    get_jira_defects, get_jira_features, get_milestone_signals,
    get_task_signals, get_raid_items, get_cr_summary,
    get_meeting_insights, get_release_pressure,
)


def _fixture_db(tmp_path: Path) -> Path:
    db = tmp_path / "reporting.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, issue_type TEXT,
            status TEXT, status_class TEXT, priority TEXT, summary TEXT
        );
        INSERT INTO issue_fix_version VALUES
            ('BDEV-1','2026.Q4.Nov','Bug','In Progress','active','P1','Critical defect'),
            ('BDEV-2','2026.Q4.Nov','Story','In Progress','active','Medium','Feature work'),
            ('BDEV-3','2026.Q4.Nov','Bug','Done','done','P1','Resolved bug');
        CREATE TABLE ss_ipp_row_current (
            release TEXT, row_name TEXT, status TEXT, row_type TEXT,
            depth INTEGER, due_date TEXT
        );
        INSERT INTO ss_ipp_row_current VALUES
            ('Q4 Nov 2026','UAT Exit','At Risk','milestone',2,'2026-10-15'),
            ('Q4 Nov 2026','Regression Testing','In Progress','task',3,NULL),
            ('Q4 Nov 2026','Smoke Test','In Progress','task',4,NULL);
        CREATE TABLE raid_item (
            issue_key TEXT, fix_version_name TEXT, issue_type TEXT,
            status TEXT, summary TEXT, priority TEXT
        );
        INSERT INTO raid_item VALUES
            ('BDEV-R1','2026.Q4.Nov','Risk','Open','Cutover risk','Critical');
        CREATE TABLE change_request (
            issue_key TEXT, fix_version_name TEXT, status TEXT,
            summary TEXT, target_date TEXT
        );
        INSERT INTO change_request VALUES
            ('CR-1','2026.Q4.Nov','Approved','Label printer fix','2026-10-01');
        CREATE TABLE meeting_session (
            session_id INTEGER PRIMARY KEY, session_title TEXT, session_date TEXT
        );
        CREATE TABLE meeting_brief (
            session_id INTEGER, brief_text TEXT, decisions TEXT, action_items TEXT
        );
        INSERT INTO meeting_session VALUES (1,'BIOS Leadership','2026-09-22');
        INSERT INTO meeting_brief VALUES
            (1,'UAT discussed','Go-live reaffirmed','Arjun to fix Oracle reports');
        CREATE TABLE cross_source_qualification (
            ipp_release TEXT, jira_fix_version TEXT, signal TEXT,
            ipp_completion_pct REAL, jira_done_pct REAL, delta_pct REAL
        );
        INSERT INTO cross_source_qualification VALUES
            ('Q4 Nov 2026','2026.Q4.Nov','significant_gap',88.0,45.0,43.0);
    """)
    con.close()
    return db


def test_get_jira_defects_returns_open_p1p2(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_jira_defects(db, release="2026.Q4.Nov")
    assert any(r["priority"] == "P1" for r in rows)
    # Resolved bug should be excluded
    assert all(r["status_class"] != "done" for r in rows)


def test_get_jira_features_filters_stories(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_jira_features(db, release="2026.Q4.Nov")
    assert all(r["issue_type"] == "Story" for r in rows)


def test_get_milestone_signals_returns_milestones(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_milestone_signals(db, release="Q4 Nov 2026")
    assert any(r["row_type"] == "milestone" for r in rows)


def test_get_task_signals_returns_depth_3_or_4(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_task_signals(db, release="Q4 Nov 2026")
    assert all(r["depth"] >= 3 for r in rows)
    assert len(rows) == 2


def test_get_raid_items_returns_open(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_raid_items(db, release="2026.Q4.Nov")
    assert len(rows) >= 1
    assert rows[0]["issue_key"] == "BDEV-R1"


def test_get_cr_summary_returns_crs(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_cr_summary(db, release="2026.Q4.Nov")
    assert rows[0]["status"] == "Approved"


def test_get_meeting_insights_date_range(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_meeting_insights(
        db, date_range={"start": "2026-09-20", "end": "2026-09-26"}
    )
    assert len(rows) >= 1
    assert "brief_text" in rows[0]


def test_get_meeting_insights_outside_range_returns_empty(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_meeting_insights(
        db, date_range={"start": "2026-08-01", "end": "2026-08-15"}
    )
    assert rows == []


def test_get_release_pressure_returns_gap_signal(tmp_path):
    db = _fixture_db(tmp_path)
    rows = get_release_pressure(db, release="Q4 Nov 2026")
    assert rows[0]["signal"] == "significant_gap"
```

- [ ] **Step 2: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_tools.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_tools'`

- [ ] **Step 3: Implement `exec_update_tools.py`**

```python
# Reporting/exec_report/scripts/exec_update_tools.py
"""SQLite tool functions for the agentic exec update synthesis loop."""
from __future__ import annotations
import sqlite3
from pathlib import Path


def _con(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    return con


def get_jira_defects(
    db_path: Path, release: str, priority: str | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT issue_key, issue_type, status, status_class, priority, summary
           FROM issue_fix_version
           WHERE fix_version_name = ? AND issue_type = 'Bug'
             AND status_class != 'done'"""
    params: list = [release]
    if priority:
        q += " AND priority = ?"
        params.append(priority)
    q += " ORDER BY priority, issue_key LIMIT 50"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_jira_features(
    db_path: Path, release: str, status: str | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT issue_key, issue_type, status, status_class, priority, summary
           FROM issue_fix_version
           WHERE fix_version_name = ? AND issue_type = 'Story'"""
    params: list = [release]
    if status:
        q += " AND status_class = ?"
        params.append(status)
    q += " ORDER BY status_class, issue_key LIMIT 50"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_milestone_signals(
    db_path: Path, release: str, date_range: dict | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT row_name, status, row_type, depth, due_date
           FROM ss_ipp_row_current
           WHERE release = ? AND row_type IN ('milestone','Milestone')"""
    params: list = [release]
    if date_range:
        if date_range.get("start"):
            q += " AND (due_date IS NULL OR due_date >= ?)"
            params.append(date_range["start"])
        if date_range.get("end"):
            q += " AND (due_date IS NULL OR due_date <= ?)"
            params.append(date_range["end"])
    q += " ORDER BY due_date LIMIT 30"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_task_signals(
    db_path: Path, release: str, status: str | None = None,
    date_range: dict | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT row_name, status, row_type, depth, due_date
           FROM ss_ipp_row_current
           WHERE release = ? AND depth >= 3"""
    params: list = [release]
    if status:
        q += " AND status = ?"
        params.append(status)
    q += " ORDER BY status, row_name LIMIT 50"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_raid_items(
    db_path: Path, release: str, severity: str | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT issue_key, issue_type, status, summary, priority
           FROM raid_item
           WHERE fix_version_name = ?
             AND status NOT IN ('Done','Closed','Resolved')"""
    params: list = [release]
    if severity:
        q += " AND priority = ?"
        params.append(severity)
    q += " ORDER BY priority, issue_key LIMIT 30"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_cr_summary(
    db_path: Path, release: str, status: str | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT issue_key, status, summary, target_date
           FROM change_request WHERE fix_version_name = ?"""
    params: list = [release]
    if status:
        q += " AND status = ?"
        params.append(status)
    q += " ORDER BY target_date LIMIT 30"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_meeting_insights(
    db_path: Path, date_range: dict, topic: str | None = None
) -> list[dict]:
    con = _con(db_path)
    q = """SELECT ms.session_id, ms.session_title, ms.session_date,
                  mb.brief_text, mb.decisions, mb.action_items
           FROM meeting_session ms
           LEFT JOIN meeting_brief mb ON ms.session_id = mb.session_id
           WHERE ms.session_date >= ? AND ms.session_date <= ?"""
    params: list = [date_range.get("start", ""), date_range.get("end", "")]
    if topic:
        q += " AND (mb.brief_text LIKE ? OR ms.session_title LIKE ?)"
        params += [f"%{topic}%", f"%{topic}%"]
    q += " ORDER BY ms.session_date DESC LIMIT 20"
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    return rows


def get_release_pressure(db_path: Path, release: str) -> list[dict]:
    con = _con(db_path)
    rows = con.execute("""
        SELECT ipp_release, jira_fix_version, signal,
               ipp_completion_pct, jira_done_pct, delta_pct
        FROM cross_source_qualification
        WHERE ipp_release = ? ORDER BY rowid DESC LIMIT 5
    """, (release,)).fetchall()
    result = [dict(r) for r in rows]
    con.close()
    return result
```

- [ ] **Step 4: Run tests — confirm all pass**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_tools.py -v
```
Expected: 9 tests pass.

- [ ] **Step 5: Commit**

```bash
git add Reporting/exec_report/scripts/exec_update_tools.py \
        Reporting/exec_report/tests/test_exec_update_tools.py
git commit -m "feat(exec-update): 8 SQLite tool functions for agent synthesis loop"
```

---

### Task 3: Agent Synthesis (`exec_update_synthesize.py`)

**Files:**
- Create: `Reporting/exec_report/scripts/exec_update_synthesize.py`
- Create: `Reporting/exec_report/tests/test_exec_update_synthesize.py`

**Interfaces:**
- Consumes: `ctx: dict` (Task 1 output), `db_path: Path`, `api_key: str`, `config: dict`
- Produces: `run_synthesis(ctx, db_path, api_key, config, feedback=None) -> dict`
- Output shape:
```python
{
    "generated_at": "ISO-8601Z",
    "headline_summary": str,
    "progress":    [{"title": str, "body": str, "source": str}],   # 3–5
    "watch_areas": [{"title": str, "body": str, "source": str}],   # 3–5
    "focus_areas": [{"title": str, "body": str, "source": str}],   # 2–3
}
```

- [ ] **Step 1: Write failing tests**

```python
# Reporting/exec_report/tests/test_exec_update_synthesize.py
import json, pytest
from pathlib import Path
from exec_update_synthesize import _validate_output, _dispatch_tool, _parse_draft

_VALID = {
    "generated_at": "2026-09-24T00:00:00Z",
    "headline_summary": "NOAM COIL go-live is 31 working days out.",
    "progress": [
        {"title": "Go-Live Reaffirmed", "body": "Nov 4 confirmed in writing.", "source": "MEETING"},
        {"title": "CR Cleared", "body": "BDEV-66311 closed.", "source": "JIRA"},
        {"title": "Training Locked", "body": "Logistics confirmed.", "source": "SS"},
    ],
    "watch_areas": [
        {"title": "UAT Exit Not Achieved", "body": "P1/P2 defects remain.", "source": "JIRA"},
        {"title": "Defect Load Worsening", "body": "17 open P1/P2.", "source": "JIRA"},
        {"title": "Cutover Gaps", "body": "Printers unvalidated.", "source": "JIRA"},
    ],
    "focus_areas": [
        {"title": "Oracle Reports", "body": "Complete 16 by Oct 5.", "source": "MEETING"},
        {"title": "Go/No-Go Metrics", "body": "Lock before downstream.", "source": "MEETING"},
    ],
}


def test_validate_passes_valid_draft():
    assert _validate_output(_VALID) == []


def test_validate_rejects_too_few_progress():
    d = {**_VALID, "progress": _VALID["progress"][:1]}
    errors = _validate_output(d)
    assert any("progress" in e.lower() for e in errors)


def test_validate_rejects_too_many_focus():
    d = json.loads(json.dumps(_VALID))
    d["focus_areas"] = _VALID["focus_areas"] * 3
    errors = _validate_output(d)
    assert any("focus" in e.lower() for e in errors)


def test_validate_rejects_missing_source():
    d = json.loads(json.dumps(_VALID))
    d["progress"][0]["source"] = ""
    errors = _validate_output(d)
    assert any("source" in e.lower() for e in errors)


def test_validate_rejects_missing_headline():
    d = {**_VALID, "headline_summary": ""}
    errors = _validate_output(d)
    assert any("headline" in e.lower() for e in errors)


def test_parse_draft_fenced_json():
    text = "```json\n" + json.dumps(_VALID) + "\n```"
    assert _parse_draft(text)["headline_summary"] == _VALID["headline_summary"]


def test_parse_draft_bare_json():
    assert "progress" in _parse_draft(json.dumps(_VALID))


def test_dispatch_tool_unknown_returns_error(tmp_path):
    db = tmp_path / "r.db"
    import sqlite3; sqlite3.connect(db).close()
    result = _dispatch_tool("nonexistent_tool", {}, db)
    assert "error" in result


def test_dispatch_tool_routes_get_jira_defects(tmp_path):
    import sqlite3
    db = tmp_path / "r.db"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE issue_fix_version (
        issue_key TEXT, fix_version_name TEXT, issue_type TEXT,
        status TEXT, status_class TEXT, priority TEXT, summary TEXT)""")
    con.close()
    result = _dispatch_tool("get_jira_defects", {"release": "2026.Q4.Nov"}, db)
    assert isinstance(result, list)


def test_validate_catches_early_end_turn_with_insufficient_items():
    # Simulates agent producing end_turn before forcing message with too few items
    d = json.loads(json.dumps(_VALID))
    d["progress"] = _VALID["progress"][:2]   # only 2, minimum is 3
    errors = _validate_output(d)
    assert any("progress" in e for e in errors)
```

- [ ] **Step 2: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_synthesize.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_synthesize'`

- [ ] **Step 3: Implement `exec_update_synthesize.py`**

```python
# Reporting/exec_report/scripts/exec_update_synthesize.py
"""Agentic synthesis loop for the BIOS Executive Update."""
from __future__ import annotations
import json, sys
from datetime import datetime
from pathlib import Path

import anthropic

from exec_update_tools import (
    get_jira_defects, get_jira_features, get_milestone_signals,
    get_task_signals, get_raid_items, get_cr_summary,
    get_meeting_insights, get_release_pressure,
)

_SYSTEM = """\
You are the author of the BIOS Executive Update — a weekly program status for VP-level leadership.

DATA GUIDANCE:
- Each active release has ss_release (Smartsheet) and jira_fix_version (JIRA).
- Pass ss_release to: get_milestone_signals, get_task_signals, get_release_pressure
- Pass jira_fix_version to: get_jira_defects, get_jira_features, get_raid_items, get_cr_summary
- Pass date ranges to: get_meeting_insights

AUTHORING RULES (non-negotiable):
- Progress (3-5 items): Material advances only. Confirmed capability movement, cleared blockers, resolved dependencies. NOT tracking events, NOT count reductions, NOT administrative closures.
- Watch Areas (3-5 items): Each must name what is at risk AND what it blocks AND a date or consequence. Never restate a JIRA field value as a watch area.
- Focus Areas (2-3 items): Each must name the action, the owner role, and the consequence of inaction.
- Every title: verdict-first. "NOAM COIL UAT Behind Pace" not "UAT Exit Milestone was marked complete."
- Every body: 50-70 words. Business consequence mandatory. No separate implication sentence.
- No relative dates. Use absolute dates or working-day counts (e.g. "31 working days to Nov 4").
- No named individuals. Use roles: PMI, Solution Lead, Test Factory, Program Leadership.
- Never compare IPP completion % to JIRA completion % in any item.
- Source tag required on every item: JIRA | SS | RAID | CR | MEETING
- If a milestone is marked Complete but work remains, state the gap inline.
- Topic exclusivity: a topic in Progress cannot appear in Watch Areas.

OUTPUT FORMAT - return a fenced JSON block:
```json
{
  "generated_at": "ISO-8601Z",
  "headline_summary": "One sentence: program state and primary tension.",
  "progress": [{"title": "...", "body": "...", "source": "JIRA|SS|RAID|CR|MEETING"}],
  "watch_areas": [{"title": "...", "body": "...", "source": "JIRA|SS|RAID|CR|MEETING"}],
  "focus_areas": [{"title": "...", "body": "...", "source": "JIRA|SS|RAID|CR|MEETING"}]
}
```
"""

_TOOLS = [
    {"name": "get_jira_defects", "description": "Get open JIRA defects for a release. Pass jira_fix_version.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}, "priority": {"type": "string"}}, "required": ["release"]}},
    {"name": "get_jira_features", "description": "Get JIRA features/stories for a release. Pass jira_fix_version.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}, "status": {"type": "string"}}, "required": ["release"]}},
    {"name": "get_milestone_signals", "description": "Get Smartsheet milestones for a release. Pass ss_release.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"},
         "date_range": {"type": "object", "properties": {"start": {"type": "string"}, "end": {"type": "string"}}}},
         "required": ["release"]}},
    {"name": "get_task_signals", "description": "Get Smartsheet depth-3/4 tasks for a release. Pass ss_release.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}, "status": {"type": "string"}}, "required": ["release"]}},
    {"name": "get_raid_items", "description": "Get open RAID items for a release. Pass jira_fix_version.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}, "severity": {"type": "string"}}, "required": ["release"]}},
    {"name": "get_cr_summary", "description": "Get Change Requests for a release. Pass jira_fix_version.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}, "status": {"type": "string"}}, "required": ["release"]}},
    {"name": "get_meeting_insights",
     "description": "Get meeting briefs, decisions, action items for a date range.",
     "input_schema": {"type": "object", "properties": {
         "date_range": {"type": "object", "properties": {
             "start": {"type": "string"}, "end": {"type": "string"}}},
         "topic": {"type": "string"}}, "required": ["date_range"]}},
    {"name": "get_release_pressure",
     "description": "Get cross-source qualification signals for a release. Pass ss_release.",
     "input_schema": {"type": "object", "properties": {
         "release": {"type": "string"}}, "required": ["release"]}},
]


def _dispatch_tool(name: str, args: dict, db_path: Path) -> list | dict:
    dispatch = {
        "get_jira_defects":      lambda a: get_jira_defects(db_path, **a),
        "get_jira_features":     lambda a: get_jira_features(db_path, **a),
        "get_milestone_signals": lambda a: get_milestone_signals(db_path, **a),
        "get_task_signals":      lambda a: get_task_signals(db_path, **a),
        "get_raid_items":        lambda a: get_raid_items(db_path, **a),
        "get_cr_summary":        lambda a: get_cr_summary(db_path, **a),
        "get_meeting_insights":  lambda a: get_meeting_insights(db_path, **a),
        "get_release_pressure":  lambda a: get_release_pressure(db_path, **a),
    }
    fn = dispatch.get(name)
    if fn is None:
        return {"error": f"Unknown tool: {name}"}
    try:
        return fn(args)
    except Exception as exc:
        return {"error": str(exc)}


def _parse_draft(text: str) -> dict:
    start = text.find("{")
    end = text.rfind("}") + 1
    if start == -1 or end <= start:
        raise ValueError("No JSON object found in agent response.")
    return json.loads(text[start:end])


def _validate_output(draft: dict) -> list[str]:
    errors: list[str] = []
    for zone, lo, hi in [("progress", 3, 5), ("watch_areas", 3, 5), ("focus_areas", 2, 3)]:
        items = draft.get(zone, [])
        if not (lo <= len(items) <= hi):
            errors.append(f"{zone}: expected {lo}-{hi} items, got {len(items)}")
        for i, item in enumerate(items):
            if not item.get("source", "").strip():
                errors.append(f"{zone}[{i}]: missing source tag")
            if not item.get("title", "").strip():
                errors.append(f"{zone}[{i}]: missing title")
            if not item.get("body", "").strip():
                errors.append(f"{zone}[{i}]: missing body")
    if not draft.get("headline_summary", "").strip():
        errors.append("headline_summary: missing")
    return errors


def run_synthesis(
    ctx: dict, db_path: Path, api_key: str, config: dict,
    feedback: str | None = None,
) -> dict:
    client = anthropic.Anthropic(api_key=api_key)
    model = config.get("model", "claude-opus-4-8")
    max_calls = config.get("max_tool_calls", 20)
    max_tokens = config.get("max_tokens", 4096)

    user_content = (
        f"Program context:\n\n```json\n{json.dumps(ctx, indent=2, default=str)}\n```\n\n"
        "Use your tools to discover what matters this week, then draft the Executive Update."
    )
    if feedback:
        user_content += f"\n\nRevision instructions:\n{feedback}"

    messages: list[dict] = [{"role": "user", "content": user_content}]
    call_count = 0

    while True:
        resp = client.messages.create(
            model=model, max_tokens=max_tokens,
            system=[{"type": "text", "text": _SYSTEM, "cache_control": {"type": "ephemeral"}}],
            tools=_TOOLS, messages=messages,
        )

        if resp.stop_reason == "end_turn":
            text = next((b.text for b in resp.content if b.type == "text"), "")
            draft = _parse_draft(text)
            draft.setdefault("generated_at", datetime.utcnow().isoformat() + "Z")
            return draft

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

            if call_count >= max_calls - 2:
                messages.append({"role": "user", "content": (
                    "Tool call limit approaching. Draft the Executive Update now "
                    "using the context you have gathered."
                )})
                resp2 = client.messages.create(
                    model=model, max_tokens=max_tokens,
                    system=[{"type": "text", "text": _SYSTEM}],
                    messages=messages,
                )
                text = next((b.text for b in resp2.content if b.type == "text"), "")
                draft = _parse_draft(text)
                draft.setdefault("generated_at", datetime.utcnow().isoformat() + "Z")
                return draft

        else:
            raise RuntimeError(f"Unexpected stop_reason: {resp.stop_reason}")


def main(argv: list[str] | None = None) -> int:
    import argparse, os
    from exec_update_assemble import build_context

    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    p.add_argument("--feedback", default="")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    root = args.root
    db_path = Path(root) / "shared" / "db" / "reporting.db"
    ctx_path = Path(root) / "exec_report" / "outputs" / "exec_update_context.json"
    ctx = json.loads(ctx_path.read_text(encoding="utf-8")) if ctx_path.exists() else build_context(root)

    if args.dry_run:
        print("[synthesize] dry-run: skipping API call.", flush=True)
        return 0

    cfg_path = Path(root) / "shared" / "config" / "ai_models.json"
    config = {}
    if cfg_path.exists():
        ai_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        config = ai_cfg.get("tasks", {}).get("exec_update_synthesis", {})

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    draft = run_synthesis(ctx, db_path, api_key, config, feedback=args.feedback or None)

    errors = _validate_output(draft)
    if errors:
        print(f"[synthesize] QC errors: {errors}", file=sys.stderr, flush=True)
        return 2  # signal exit — non-fatal in orchestrator

    out_path = Path(root) / "exec_report" / "outputs" / "exec_update_draft.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(draft, indent=2, default=str), encoding="utf-8")
    print(f"[synthesize] draft written → {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests — confirm all pass**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_synthesize.py -v
```
Expected: 11 tests pass.

- [ ] **Step 5: Commit**

```bash
git add Reporting/exec_report/scripts/exec_update_synthesize.py \
        Reporting/exec_report/tests/test_exec_update_synthesize.py
git commit -m "feat(exec-update): Opus agent synthesis loop with 8-tool discovery and QC"
```

---

### Task 4: HTML Renderer (`exec_update_render_html.py`)

**Files:**
- Create: `Reporting/exec_report/scripts/exec_update_render_html.py`
- Create: `Reporting/exec_report/tests/test_exec_update_render_html.py`

**Interfaces:**
- Consumes: agent draft dict (Task 3 output)
- Produces: `render_html(draft: dict) -> str`

Source → section mapping:
- `RAID` → "Escalation Radar"
- `CR` → "Decisions Needed"
- `MEETING` → "Operational Pulse"
- `JIRA` in watch_areas → "Defect Analytics"
- `JIRA` in progress / `SS` → "Release Health"
- Unmapped → "Executive Summary"

- [ ] **Step 1: Write failing tests**

```python
# Reporting/exec_report/tests/test_exec_update_render_html.py
import pytest
from exec_update_render_html import render_html, _map_item_to_section

_DRAFT = {
    "generated_at": "2026-09-24T00:00:00Z",
    "headline_summary": "NOAM COIL go-live is 31 working days out with UAT exit unresolved.",
    "progress": [
        {"title": "Go-Live Reaffirmed", "body": "Nov 4 confirmed.", "source": "MEETING"},
        {"title": "CR Cleared", "body": "BDEV-66311 resolved.", "source": "JIRA"},
        {"title": "Training Locked", "body": "Logistics confirmed.", "source": "SS"},
    ],
    "watch_areas": [
        {"title": "UAT Exit Not Achieved", "body": "P1/P2 defects remain.", "source": "JIRA"},
        {"title": "Defect Load", "body": "17 open P1/P2.", "source": "JIRA"},
        {"title": "Cutover Gaps", "body": "Printers unvalidated.", "source": "SS"},
    ],
    "focus_areas": [
        {"title": "Oracle Reports", "body": "Complete by Oct 5.", "source": "MEETING"},
        {"title": "Go/No-Go Metrics", "body": "Lock before downstream.", "source": "MEETING"},
    ],
}


def test_render_html_contains_headline():
    html = render_html(_DRAFT)
    assert "31 working days out" in html


def test_render_html_contains_progress_title():
    html = render_html(_DRAFT)
    assert "Go-Live Reaffirmed" in html


def test_render_html_contains_watch_area_title():
    html = render_html(_DRAFT)
    assert "UAT Exit Not Achieved" in html


def test_render_html_contains_focus_area():
    html = render_html(_DRAFT)
    assert "Oracle Reports" in html


def test_render_html_has_source_chips():
    html = render_html(_DRAFT)
    assert "source-chip" in html


def test_render_html_collapses_empty_focus_section():
    draft = {**_DRAFT, "focus_areas": []}
    html = render_html(draft)
    assert "<html" in html
    assert "eu-zone-focus" not in html


def test_map_item_raid_goes_to_escalation_radar():
    item = {"title": "X", "body": "Y", "source": "RAID", "zone": "watch_areas"}
    assert _map_item_to_section(item) == "Escalation Radar"


def test_map_item_meeting_goes_to_operational_pulse():
    item = {"title": "X", "body": "Y", "source": "MEETING", "zone": "focus_areas"}
    assert _map_item_to_section(item) == "Operational Pulse"


def test_map_item_cr_goes_to_decisions_needed():
    item = {"title": "X", "body": "Y", "source": "CR", "zone": "watch_areas"}
    assert _map_item_to_section(item) == "Decisions Needed"
```

- [ ] **Step 2: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_render_html.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_render_html'`

- [ ] **Step 3: Implement `exec_update_render_html.py`**

```python
# Reporting/exec_report/scripts/exec_update_render_html.py
"""HTML renderer: maps agent JSON zones to 7-section exec report HTML."""
from __future__ import annotations
import html as _html, json, sys
from pathlib import Path

_SOURCE_SECTION: dict[str, str] = {
    "RAID":    "Escalation Radar",
    "CR":      "Decisions Needed",
    "MEETING": "Operational Pulse",
}
_SEVEN_SECTIONS = [
    "Executive Summary", "Release Health", "Defect Analytics",
    "Escalation Radar", "Decisions Needed", "Operational Pulse", "Next Period Focus",
]


def _map_item_to_section(item: dict) -> str:
    source = item.get("source", "").upper()
    if source in _SOURCE_SECTION:
        return _SOURCE_SECTION[source]
    if item.get("zone") == "watch_areas":
        return "Defect Analytics"
    return "Release Health"


def _chip(source: str) -> str:
    s = _html.escape(source)
    return f'<span class="source-chip source-{s.lower()}">{s}</span>'


def _item_block(item: dict) -> str:
    t = _html.escape(item.get("title", ""))
    b = _html.escape(item.get("body", ""))
    src = item.get("source", "")
    return (
        f'<div class="eu-item">'
        f'<div class="eu-item-title"><strong>{t}</strong>{_chip(src)}</div>'
        f'<div class="eu-item-body">{b}</div>'
        f'</div>'
    )


def _zone_block(items: list[dict], label: str, cls: str) -> str:
    if not items:
        return ""
    rows = "".join(_item_block(i) for i in items)
    return (
        f'<div class="eu-zone eu-zone-{cls}">'
        f'<div class="eu-zone-label">{label}</div>{rows}</div>'
    )


def render_html(draft: dict) -> str:
    headline = _html.escape(draft.get("headline_summary", ""))
    ts = _html.escape(draft.get("generated_at", ""))

    all_items: list[dict] = []
    for zone in ("progress", "watch_areas", "focus_areas"):
        for item in draft.get(zone, []):
            all_items.append({**item, "zone": zone})

    sections: dict[str, list[dict]] = {s: [] for s in _SEVEN_SECTIONS}
    for item in all_items:
        sections[_map_item_to_section(item)].append(item)

    progress_html  = _zone_block(draft.get("progress", []),    "PROGRESS",        "progress")
    watch_html     = _zone_block(draft.get("watch_areas", []), "KEY WATCH AREAS", "watch")
    focus_html     = _zone_block(draft.get("focus_areas", []), "FOCUS AREAS",     "focus")

    sec_blocks = []
    for sec in _SEVEN_SECTIONS:
        items = sections[sec]
        if not items:
            continue
        rows = "".join(_item_block(i) for i in items)
        sid = sec.lower().replace(" ", "-")
        sec_blocks.append(
            f'<section class="eu-section" id="{sid}">'
            f'<h2 class="eu-section-title">{_html.escape(sec)}</h2>{rows}</section>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><title>BIOS Executive Update</title>
<style>
body{{font-family:'DM Sans',sans-serif;margin:0;padding:24px;background:#f5f6f8;color:#1a1d23}}
.eu-header{{background:#1a2744;color:#fff;padding:20px 24px;border-radius:8px;margin-bottom:16px}}
.eu-header h1{{margin:0;font-size:1.25rem;font-weight:700}}
.eu-headline{{margin:8px 0 0;font-size:.9rem;opacity:.85}}
.eu-meta{{font-size:.75rem;opacity:.6;margin-top:4px}}
.eu-zones{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:24px}}
.eu-zone{{background:#fff;border-radius:8px;padding:16px}}
.eu-zone-focus{{grid-column:1/-1;background:#1a2744;color:#fff}}
.eu-zone-label{{font-size:.7rem;font-weight:700;text-transform:uppercase;
  letter-spacing:.08em;margin-bottom:10px;opacity:.7}}
.eu-item{{margin-bottom:12px;padding-bottom:12px;border-bottom:1px solid #f0f1f3}}
.eu-item:last-child{{border-bottom:none;margin-bottom:0;padding-bottom:0}}
.eu-item-title{{font-size:.85rem;margin-bottom:4px}}
.eu-item-body{{font-size:.8rem;line-height:1.5;color:#444}}
.eu-zone-focus .eu-item-body{{color:#cdd0d8}}
.source-chip{{font-size:.65rem;font-weight:600;padding:1px 6px;border-radius:3px;
  background:#e8ecf4;color:#4a5568;vertical-align:middle;margin-left:4px}}
.eu-section{{background:#fff;border-radius:8px;padding:20px;margin-bottom:12px}}
.eu-section-title{{font-size:.9rem;font-weight:700;color:#1a2744;margin:0 0 12px;
  padding-bottom:8px;border-bottom:2px solid #e8ecf4}}
</style></head>
<body>
<div class="eu-header">
  <h1>BIOS | Executive Update</h1>
  <div class="eu-headline">{headline}</div>
  <div class="eu-meta">Generated {ts}</div>
</div>
<div class="eu-zones">{progress_html}{watch_html}{focus_html}</div>
{"".join(sec_blocks)}
</body></html>"""


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    args = p.parse_args(argv)
    draft_path = Path(args.root) / "exec_report" / "outputs" / "exec_update_draft.json"
    if not draft_path.exists():
        print(f"[render-html] draft not found: {draft_path}", file=sys.stderr)
        return 1
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    out = Path(args.root) / "exec_report" / "outputs" / "exec_update_latest.html"
    out.write_text(render_html(draft), encoding="utf-8")
    print(f"[render-html] written → {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests — confirm all pass**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_render_html.py -v
```
Expected: 9 tests pass.

- [ ] **Step 5: Commit**

```bash
git add Reporting/exec_report/scripts/exec_update_render_html.py \
        Reporting/exec_report/tests/test_exec_update_render_html.py
git commit -m "feat(exec-update): HTML renderer with 7-section layout and graceful collapse"
```

---

### Task 5: Slide Renderer (`exec_update_render_slides.py`)

**Files:**
- Create: `Reporting/exec_report/scripts/exec_update_render_slides.py`
- Modify: `Reporting/exec_slides/scripts/generate_exec_slides.py` — add agent payload passthrough
- Create: `Reporting/exec_report/tests/test_exec_update_render_slides.py`

**Interfaces:**
- Consumes: agent draft dict (Task 3)
- Produces: `build_slide_payload(draft: dict) -> dict` matching `generate_exec_slides.py` schema:
```python
{
    "slide_title": "BIOS | Program Headlines",
    "subheader": str,
    "progress":    [{"bold_lead": str, "body": str, "sources": list[str]}],
    "watch_areas": [{"bold_lead": str, "body": str, "sources": list[str]}],
    "focus_areas": [{"body": str, "sources": list[str]}],
}
```

- [ ] **Step 1: Write failing tests**

```python
# Reporting/exec_report/tests/test_exec_update_render_slides.py
import pytest
from exec_update_render_slides import build_slide_payload

_DRAFT = {
    "generated_at": "2026-09-24T00:00:00Z",
    "headline_summary": "NOAM COIL go-live is 31 working days out.",
    "progress": [
        {"title": "Go-Live Reaffirmed", "body": "Nov 4 confirmed.", "source": "MEETING"},
        {"title": "CR Cleared", "body": "BDEV-66311 closed.", "source": "JIRA"},
        {"title": "Training Locked", "body": "Logistics confirmed.", "source": "SS"},
    ],
    "watch_areas": [
        {"title": "UAT Exit Not Achieved", "body": "P1/P2 remain open.", "source": "JIRA"},
        {"title": "Defect Load Worsening", "body": "17 open P1/P2.", "source": "JIRA"},
        {"title": "Cutover Gaps", "body": "Printers unvalidated.", "source": "SS"},
    ],
    "focus_areas": [
        {"title": "Oracle Reports", "body": "Complete 16 by Oct 5.", "source": "MEETING"},
        {"title": "Go/No-Go Metrics", "body": "Lock before downstream.", "source": "MEETING"},
    ],
}


def test_slide_payload_has_required_keys():
    p = build_slide_payload(_DRAFT)
    for k in ("slide_title", "subheader", "progress", "watch_areas", "focus_areas"):
        assert k in p


def test_slide_title_is_fixed():
    assert build_slide_payload(_DRAFT)["slide_title"] == "BIOS | Program Headlines"


def test_subheader_matches_headline():
    assert build_slide_payload(_DRAFT)["subheader"] == _DRAFT["headline_summary"]


def test_progress_items_have_bold_lead_and_body():
    for item in build_slide_payload(_DRAFT)["progress"]:
        assert item["bold_lead"]
        assert item["body"]
        assert isinstance(item["sources"], list)


def test_watch_items_have_bold_lead():
    for item in build_slide_payload(_DRAFT)["watch_areas"]:
        assert item["bold_lead"]


def test_focus_items_merge_title_and_body():
    for item in build_slide_payload(_DRAFT)["focus_areas"]:
        assert item["body"]
        assert isinstance(item["sources"], list)


def test_source_tag_appears_in_sources():
    p = build_slide_payload(_DRAFT)
    assert any("MEETING" in s for s in p["progress"][0]["sources"])
```

- [ ] **Step 2: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_render_slides.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_render_slides'`

- [ ] **Step 3: Implement `exec_update_render_slides.py`**

```python
# Reporting/exec_report/scripts/exec_update_render_slides.py
"""Slide renderer: maps agent draft JSON to generate_exec_slides payload schema."""
from __future__ import annotations
import json, sys
from pathlib import Path


def build_slide_payload(draft: dict) -> dict:
    def to_sources(tag: str) -> list[str]:
        return [tag] if tag else []

    return {
        "slide_title": "BIOS | Program Headlines",
        "subheader": draft.get("headline_summary", ""),
        "progress": [
            {"bold_lead": i["title"], "body": i["body"], "sources": to_sources(i.get("source", ""))}
            for i in draft.get("progress", [])
        ],
        "watch_areas": [
            {"bold_lead": i["title"], "body": i["body"], "sources": to_sources(i.get("source", ""))}
            for i in draft.get("watch_areas", [])
        ],
        "focus_areas": [
            {"body": f"{i['title']} — {i['body']}", "sources": to_sources(i.get("source", ""))}
            for i in draft.get("focus_areas", [])
        ],
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    args = p.parse_args(argv)
    draft_path = Path(args.root) / "exec_report" / "outputs" / "exec_update_draft.json"
    if not draft_path.exists():
        print(f"[render-slides] draft not found: {draft_path}", file=sys.stderr)
        return 1
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    payload = build_slide_payload(draft)
    out = Path(args.root) / "exec_report" / "outputs" / "exec_update_slide_payload.json"
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[render-slides] slide payload written → {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Wire into `generate_exec_slides.py`**

Open `Reporting/exec_slides/scripts/generate_exec_slides.py`. After the existing imports, add:

```python
import json as _json
from pathlib import Path as _Path

def _load_agent_payload(reporting_root: str) -> dict | None:
    p = _Path(reporting_root) / "exec_report" / "outputs" / "exec_update_slide_payload.json"
    if not p.exists():
        return None
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
        if all(k in data for k in ("slide_title", "progress", "watch_areas", "focus_areas")):
            return data
    except Exception:
        pass
    return None
```

Then in the main slide generation function, before the `_generate_slide()` call, add:

```python
agent_payload = _load_agent_payload(reporting_root)
if agent_payload:
    print("[exec-slides] Using agentic exec update payload.", flush=True)
    slide_data = agent_payload
else:
    slide_data = _generate_slide(context, week_start, week_end, ...)
```

- [ ] **Step 5: Run tests — confirm all pass**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_render_slides.py -v
```
Expected: 7 tests pass.

- [ ] **Step 6: Commit**

```bash
git add Reporting/exec_report/scripts/exec_update_render_slides.py \
        Reporting/exec_report/tests/test_exec_update_render_slides.py \
        Reporting/exec_slides/scripts/generate_exec_slides.py
git commit -m "feat(exec-update): slide renderer + passthrough in generate_exec_slides"
```

---

### Task 6: Config, Audit Adapter & Orchestrator Steps

**Files:**
- Modify: `Reporting/shared/config/ai_models.json`
- Create: `Reporting/exec_report/scripts/exec_update_audit_adapter.py`
- Create: `Reporting/exec_report/tests/test_exec_update_audit_adapter.py`
- Modify: Orchestrator step config (locate with `Glob **/steps*.json` or `Glob **/orchestrator*.json`)

**Goal:** Wire `narrative_auditor.py` into the pipeline via an adapter that produces the `executive_summary.narrative_paragraphs` shape the auditor expects.

- [ ] **Step 1: Update `ai_models.json`**

Open `Reporting/shared/config/ai_models.json`. In the `"tasks"` object, add:

```json
"exec_update_synthesis": {
  "model": "claude-opus-4-8",
  "max_tokens": 4096,
  "description": "Agentic BIOS Executive Update — Opus discovery loop with 8 SQLite tools"
}
```

Add `"exec_update_synthesis"` to the `"opus_allowlist"` array.

- [ ] **Step 2: Write failing auditor adapter tests**

```python
# Reporting/exec_report/tests/test_exec_update_audit_adapter.py
import pytest
from exec_update_audit_adapter import build_auditor_payload

_DRAFT = {
    "generated_at": "2026-09-24T00:00:00Z",
    "headline_summary": "NOAM COIL go-live is 31 working days out.",
    "progress": [
        {"title": "Go-Live Reaffirmed", "body": "Nov 4 confirmed.", "source": "MEETING"},
        {"title": "CR Cleared", "body": "BDEV-66311 closed.", "source": "JIRA"},
        {"title": "Training Locked", "body": "Logistics confirmed.", "source": "SS"},
    ],
    "watch_areas": [
        {"title": "UAT Exit Not Achieved", "body": "P1/P2 remain.", "source": "JIRA"},
        {"title": "Defect Load", "body": "17 open.", "source": "JIRA"},
        {"title": "Cutover Gaps", "body": "Printers.", "source": "SS"},
    ],
    "focus_areas": [
        {"title": "Oracle Reports", "body": "Oct 5 deadline.", "source": "MEETING"},
        {"title": "Go/No-Go", "body": "Lock before downstream.", "source": "MEETING"},
    ],
}


def test_payload_has_executive_summary():
    p = build_auditor_payload(_DRAFT)
    assert "executive_summary" in p
    assert "narrative_paragraphs" in p["executive_summary"]


def test_narrative_paragraphs_contains_headline():
    p = build_auditor_payload(_DRAFT)
    paragraphs = p["executive_summary"]["narrative_paragraphs"]
    assert any("NOAM COIL" in para for para in paragraphs)


def test_next_period_focus_has_bullets():
    p = build_auditor_payload(_DRAFT)
    assert "next_period_focus" in p
    assert len(p["next_period_focus"]["bullets"]) >= 1


def test_narrative_source_is_agentic():
    p = build_auditor_payload(_DRAFT)
    assert p["executive_summary"]["narrative_source"] == "agentic"


def test_meta_has_program_name():
    p = build_auditor_payload(_DRAFT)
    assert p["meta"]["program_name"] == "BIOS"
```

- [ ] **Step 3: Run to confirm failure**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_audit_adapter.py -v
```
Expected: `ModuleNotFoundError: No module named 'exec_update_audit_adapter'`

- [ ] **Step 4: Implement `exec_update_audit_adapter.py`**

```python
# Reporting/exec_report/scripts/exec_update_audit_adapter.py
"""Adapts agent draft JSON to the shape narrative_auditor.py expects."""
from __future__ import annotations
import json, sys
from datetime import datetime
from pathlib import Path


def build_auditor_payload(draft: dict) -> dict:
    headline = draft.get("headline_summary", "")
    progress_text = " ".join(
        f"{i['title']}: {i['body']}" for i in draft.get("progress", [])
    )
    watch_text = " ".join(
        f"{i['title']}: {i['body']}" for i in draft.get("watch_areas", [])
    )
    focus_bullets = [
        f"{i['title']} — {i['body']}" for i in draft.get("focus_areas", [])
    ]
    return {
        "meta": {
            "program_name": "BIOS",
            "as_of": draft.get("generated_at", datetime.utcnow().isoformat()),
            "narrative_source": "agentic",
        },
        "executive_summary": {
            "narrative_paragraphs": [headline, progress_text, watch_text],
            "narrative_source": "agentic",
        },
        "next_period_focus": {
            "bullets": focus_bullets,
            "narrative_source": "agentic",
        },
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    args = p.parse_args(argv)
    draft_path = Path(args.root) / "exec_report" / "outputs" / "exec_update_draft.json"
    if not draft_path.exists():
        print(f"[audit-adapter] draft not found: {draft_path}", file=sys.stderr)
        return 1
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    payload = build_auditor_payload(draft)
    out = Path(args.root) / "exec_report" / "outputs" / "exec_update_audit_payload.json"
    out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"[audit-adapter] payload written → {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 5: Add orchestrator steps**

Locate the orchestrator step config file (`Glob **/orchestrator*.json` or check what the orchestrator script imports for its step list). Add these four entries after step 20, in order:

```json
{
  "id": "exec_update_assemble",
  "label": "Agentic Executive Update — Context Assembly",
  "enabled": true,
  "order": 21,
  "script": "exec_report/scripts/exec_update_assemble.py",
  "args": ["--root", "{{REPORTING_ROOT}}"],
  "env_file": ".env"
},
{
  "id": "exec_update_synthesize",
  "label": "Agentic Executive Update — Opus Synthesis",
  "enabled": true,
  "order": 22,
  "script": "exec_report/scripts/exec_update_synthesize.py",
  "args": ["--root", "{{REPORTING_ROOT}}"],
  "env_file": ".env",
  "signal_exit_codes": [2]
},
{
  "id": "exec_update_audit_adapt",
  "label": "Agentic Executive Update — Audit Adapter",
  "enabled": true,
  "order": 23,
  "script": "exec_report/scripts/exec_update_audit_adapter.py",
  "args": ["--root", "{{REPORTING_ROOT}}"]
},
{
  "id": "exec_update_render",
  "label": "Agentic Executive Update — Render HTML",
  "enabled": true,
  "order": 24,
  "script": "exec_report/scripts/exec_update_render_html.py",
  "args": ["--root", "{{REPORTING_ROOT}}"]
}
```

- [ ] **Step 6: Run adapter tests**

```
cd Reporting && python -m pytest exec_report/tests/test_exec_update_audit_adapter.py -v
```
Expected: 5 tests pass.

- [ ] **Step 7: Commit**

```bash
git add Reporting/shared/config/ai_models.json \
        Reporting/exec_report/scripts/exec_update_audit_adapter.py \
        Reporting/exec_report/tests/test_exec_update_audit_adapter.py
git commit -m "feat(exec-update): audit adapter, ai_models config entry, orchestrator steps 21-24"
```

---

### Task 7: Platform Server API Endpoints

**Files:**
- Modify: `Reporting/platform_server/platform_server.py`
- Create: `Reporting/platform_server/tests/test_exec_update_api.py`

**New routes:**
- `GET /api/exec_update/status` — returns last draft metadata
- `POST /api/exec_update/generate` — runs full pipeline
- `POST /api/exec_update/refine` — re-runs synthesis with feedback

- [ ] **Step 1: Write failing tests**

```python
# Reporting/platform_server/tests/test_exec_update_api.py
import json, sys, pytest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from platform_server import app


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def test_status_returns_200(client):
    resp = client.get("/api/exec_update/status")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert "status" in data


def test_generate_is_post_only(client):
    resp = client.get("/api/exec_update/generate")
    assert resp.status_code == 405


def test_refine_is_post_only(client):
    resp = client.get("/api/exec_update/refine")
    assert resp.status_code == 405


def test_refine_requires_feedback(client):
    resp = client.post(
        "/api/exec_update/refine",
        json={"feedback": ""},
        content_type="application/json",
    )
    assert resp.status_code == 400
    data = json.loads(resp.data)
    assert data["status"] == "error"
```

- [ ] **Step 2: Run to confirm failure (404)**

```
cd Reporting && python -m pytest platform_server/tests/test_exec_update_api.py::test_status_returns_200 -v
```
Expected: `AssertionError: assert 404 == 200`

- [ ] **Step 3: Add endpoints to `platform_server.py`**

Find the Hot Topics endpoint block (search `hot_topics`). Add immediately after:

```python
# ── Exec Update (Agentic) ─────────────────────────────────────────────────

@app.route("/api/exec_update/status", methods=["GET"])
def exec_update_status():
    draft_path = REPORTING_ROOT / "exec_report" / "outputs" / "exec_update_draft.json"
    html_path  = REPORTING_ROOT / "exec_report" / "outputs" / "exec_update_latest.html"
    if not draft_path.exists():
        return jsonify({"status": "no_draft", "generated_at": None, "html_href": None})
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    return jsonify({
        "status": "ok",
        "generated_at": draft.get("generated_at"),
        "item_counts": {
            "progress":    len(draft.get("progress", [])),
            "watch_areas": len(draft.get("watch_areas", [])),
            "focus_areas": len(draft.get("focus_areas", [])),
        },
        "html_href": "/outputs/exec_report/outputs/exec_update_latest.html"
            if html_path.exists() else None,
    })


@app.route("/api/exec_update/generate", methods=["POST"])
def exec_update_generate():
    body = request.get_json(silent=True) or {}
    return _run_exec_update(feedback=body.get("feedback", ""), skip_assemble=False)


@app.route("/api/exec_update/refine", methods=["POST"])
def exec_update_refine():
    body = request.get_json(silent=True) or {}
    feedback = body.get("feedback", "")
    if not feedback.strip():
        return jsonify({"status": "error", "error": "feedback required for refine"}), 400
    return _run_exec_update(feedback=feedback, skip_assemble=True)


def _run_exec_update(feedback: str = "", skip_assemble: bool = False):
    import subprocess, os
    root   = str(REPORTING_ROOT)
    scripts = REPORTING_ROOT / "exec_report" / "scripts"
    env    = {**os.environ}

    def run(script, extra_args=None):
        cmd = [sys.executable, str(scripts / script), "--root", root]
        if extra_args:
            cmd += extra_args
        return subprocess.run(cmd, capture_output=True, text=True, env=env)

    try:
        if not skip_assemble:
            r = run("exec_update_assemble.py")
            if r.returncode != 0:
                return jsonify({"status": "error", "error": r.stderr[-500:]}), 500

        synth_args = ["--feedback", feedback] if feedback else []
        r = run("exec_update_synthesize.py", synth_args)
        if r.returncode not in (0, 2):
            return jsonify({"status": "error", "error": r.stderr[-500:]}), 500

        run("exec_update_audit_adapter.py")
        run("exec_update_render_html.py")
        run("exec_update_render_slides.py")

        draft_path = REPORTING_ROOT / "exec_report" / "outputs" / "exec_update_draft.json"
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        return jsonify({
            "status": "ok",
            "generated_at": draft.get("generated_at"),
            "item_counts": {
                "progress":    len(draft.get("progress", [])),
                "watch_areas": len(draft.get("watch_areas", [])),
                "focus_areas": len(draft.get("focus_areas", [])),
            },
            "html_href": "/outputs/exec_report/outputs/exec_update_latest.html",
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500
```

- [ ] **Step 4: Run tests**

```
cd Reporting && python -m pytest platform_server/tests/test_exec_update_api.py -v
```
Expected: all 4 pass.

- [ ] **Step 5: Commit**

```bash
git add Reporting/platform_server/platform_server.py \
        Reporting/platform_server/tests/test_exec_update_api.py
git commit -m "feat(exec-update): platform server generate/refine/status API endpoints"
```

---

### Task 8: SPA Section & Hub Card

**Files:**
- Modify: `Reporting/platform_server/app.html`
- Modify: `Reporting/platform_hub.html`

- [ ] **Step 1: Add nav item to sidebar in `app.html`**

Find the Hot Topics nav item (search `hot-topics`). Add immediately after:

```html
<li class="nav-item" data-view="exec-update">
  <span class="nav-label">Executive Update</span>
</li>
```

- [ ] **Step 2: Add SPA section in `app.html`**

After the Hot Topics `<section>` block, add:

```html
<section id="exec-update" class="view" style="display:none">
  <div class="scroll-view">
    <div class="card">
      <div class="card-hdr">
        <span class="card-title">BIOS Executive Update — Generate</span>
      </div>
      <div class="card-body" style="display:flex;flex-direction:column;gap:12px">
        <textarea id="eu-feedback"
          placeholder="Optional revision instructions for the agent..."
          style="width:100%;min-height:80px;padding:8px;border:1px solid #dde1ea;
                 border-radius:6px;font-size:.85rem;resize:vertical"></textarea>
        <div style="display:flex;gap:8px">
          <button id="btn-eu-generate" class="action-btn primary">Generate</button>
          <button id="btn-eu-refine" class="action-btn secondary">Refine</button>
        </div>
      </div>
    </div>
    <div id="eu-status-card" class="card" style="display:none">
      <div class="card-hdr">
        <span class="card-title">Generation Result</span>
        <span id="eu-meta" class="card-meta"></span>
      </div>
      <div class="card-body">
        <div id="eu-counts" style="display:flex;gap:16px;margin-bottom:12px;font-size:.8rem"></div>
        <a id="eu-html-link" href="#" target="_blank"
           class="action-btn secondary" style="display:none">View HTML Report</a>
      </div>
    </div>
  </div>
</section>
```

- [ ] **Step 3: Add JavaScript for the SPA section in `app.html`**

After the Hot Topics JavaScript block:

```html
<script>
(function () {
  function euSetResult(data) {
    var card = document.getElementById('eu-status-card');
    card.style.display = '';
    document.getElementById('eu-meta').textContent =
      data.status === 'ok'
        ? 'Generated ' + (data.generated_at || '')
        : 'Error: ' + (data.error || 'unknown');
    if (data.item_counts) {
      document.getElementById('eu-counts').innerHTML =
        '<span>Progress: <strong>' + data.item_counts.progress + '</strong></span>' +
        '<span>Watch Areas: <strong>' + data.item_counts.watch_areas + '</strong></span>' +
        '<span>Focus Areas: <strong>' + data.item_counts.focus_areas + '</strong></span>';
    }
    var link = document.getElementById('eu-html-link');
    if (data.html_href) { link.href = data.html_href; link.style.display = ''; }
  }

  async function euRun(endpoint, feedback) {
    document.getElementById('btn-eu-generate').disabled = true;
    document.getElementById('btn-eu-refine').disabled = true;
    try {
      var resp = await fetch('/api/exec_update/' + endpoint, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({feedback: feedback}),
      });
      euSetResult(await resp.json());
    } catch (err) {
      alert('Exec Update error: ' + err.message);
    } finally {
      document.getElementById('btn-eu-generate').disabled = false;
      document.getElementById('btn-eu-refine').disabled = false;
    }
  }

  document.getElementById('btn-eu-generate').addEventListener('click', function () {
    euRun('generate', document.getElementById('eu-feedback').value);
  });
  document.getElementById('btn-eu-refine').addEventListener('click', function () {
    var fb = document.getElementById('eu-feedback').value;
    if (!fb.trim()) { alert('Enter revision instructions before refining.'); return; }
    euRun('refine', fb);
  });

  fetch('/api/exec_update/status').then(function (r) { return r.json(); })
    .then(function (data) { if (data.status === 'ok') euSetResult(data); })
    .catch(function () {});
})();
</script>
```

- [ ] **Step 4: Add hub card to `platform_hub.html`**

Find the Hot Topics hub card. Add an Executive Update card in the same grid:

```html
<div class="hub-card" id="hub-exec-update">
  <div class="hub-card-hdr">
    <span class="hub-card-title">Executive Update</span>
    <span id="hub-eu-badge" class="badge badge-neutral">Loading…</span>
  </div>
  <div class="hub-card-body">
    <div id="hub-eu-counts" class="hub-card-meta"></div>
    <a href="/app#exec-update" class="hub-card-action">Open in Hub →</a>
  </div>
</div>
<script>
fetch('/api/exec_update/status').then(function(r){return r.json();}).then(function(data){
  var badge = document.getElementById('hub-eu-badge');
  var counts = document.getElementById('hub-eu-counts');
  if (data.status === 'ok') {
    badge.textContent = 'Issued'; badge.className = 'badge badge-green';
    var ic = data.item_counts || {};
    counts.textContent = (ic.progress||0)+' progress · '+(ic.watch_areas||0)+' watch · '+(ic.focus_areas||0)+' focus';
  } else {
    badge.textContent = 'Not Generated'; badge.className = 'badge badge-neutral';
  }
}).catch(function(){ document.getElementById('hub-eu-badge').textContent = 'Unavailable'; });
</script>
```

- [ ] **Step 5: Verify DOM wiring**

```bash
grep -c "exec-update\|eu-feedback\|btn-eu-generate" Reporting/platform_server/app.html
grep -c "hub-exec-update\|hub-eu-badge" Reporting/platform_hub.html
```
Expected: first returns ≥ 3, second returns ≥ 2.

- [ ] **Step 6: Commit**

```bash
git add Reporting/platform_server/app.html Reporting/platform_hub.html
git commit -m "feat(exec-update): SPA generate/refine/status section and hub card"
```

---

## Self-Review

**Spec coverage:**
- [x] Single discovery agent with 8 tools → Tasks 2, 3
- [x] Assembly from SQLite, no CSV dependency → Task 1
- [x] System prompt editorial governance (verdict-first, consequence, no IPP% comparison, roles only, absolute dates, source citations, gap qualification) → Task 3 `_SYSTEM`
- [x] Max 20 tool calls, forcing at call 18 → Task 3 `run_synthesis`
- [x] QC validation (item counts, source tags, headline) → Task 3 `_validate_output`
- [x] Narrative auditor adapter → Task 6
- [x] HTML renderer, 7-section layout, graceful collapse → Task 4
- [x] Slide renderer, zones → payload schema → Task 5
- [x] `ai_models.json` entry + opus_allowlist → Task 6
- [x] Orchestrator steps 21–24 with `signal_exit_codes` → Task 6
- [x] Platform server generate/refine/status endpoints → Task 7
- [x] SPA generate/refine/status flow → Task 8
- [x] Hub card with last-issued state → Task 8

**Review Focus test coverage added:**
- Early `end_turn` with insufficient items → `test_validate_catches_early_end_turn_with_insufficient_items` (Task 3)
- Missing source tag → `test_validate_rejects_missing_source` (Task 3)
- Empty section collapse → `test_render_html_collapses_empty_focus_section` (Task 4)
- Cold start no prior output → `test_cold_start_no_prior_output` (Task 1)
- Auditor payload shape → `test_payload_has_executive_summary` (Task 6)

**Type consistency:** `build_context() -> dict` (T1) → `run_synthesis(ctx: dict, ...) -> dict` (T3) → `render_html(draft: dict)` (T4), `build_slide_payload(draft: dict)` (T5), `build_auditor_payload(draft: dict)` (T6). All consistent. `_dispatch_tool(name, args, db_path)` in T3 calls exact function signatures from T2. No naming drift found.
