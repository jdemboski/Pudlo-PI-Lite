# Delivery Intelligence Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the hygiene-findings-driven intelligence synthesis with a delivery-context-driven engine that tells executives what the program is building, how delivery is progressing per release phase, and what has a documented blocking consequence.

**Architecture:** A new shared module `delivery_context.py` builds a per-release delivery picture from SQL (workstream features, blocking RAID/CRs via `issue_link`, velocity, defect signals, gate proximity). Both `generate_structural_findings.py` and `program_ops_brief.py` import this module, consume the delivery context, and replace their current hygiene-heavy synthesis inputs. The auto-generated findings (`generate_findings()`) continue to run for the Findings tab but no longer drive the executive brief.

**Tech Stack:** Python 3.12, SQLite (via `sqlite3`), Anthropic SDK via `ai_client.py`, pytest

**Spec:** `docs/superpowers/specs/2026-09-08-delivery-intelligence-redesign.md`

## Global Constraints

- All DB queries use parameterised SQL — no f-string interpolation of user values
- `delivery_context.py` must never raise — all query functions catch exceptions and return empty/default structures
- Client/account hardcoded to `'SW'` / `'BIOS'` matching existing query patterns in `generate_structural_findings.py`
- `NEAR_TERM_RELEASES` list sourced from `generate_structural_findings.NEAR_TERM_RELEASES` in callers — not redefined in the shared module
- Tests use in-memory SQLite (`sqlite3.connect(":memory:")`) with minimal schema — no fixtures hitting the real DB
- Every commit: `git add <specific files> && git commit -m "feat/fix/refactor: ..."`
- Run `C:\Python314\python.exe -m pytest <test file> -v` from `Reporting/` after each task

---

## File Map

| File | Action | Responsibility |
|------|--------|---------------|
| `Reporting/shared/scripts/delivery_context.py` | **Create** | Public `build_delivery_context()` + 7 internal SQL/Python functions |
| `Reporting/tests/shared/test_delivery_context.py` | **Create** | Unit tests for all delivery_context functions |
| `Reporting/exec_report/scripts/generate_structural_findings.py` | **Modify** | Import shared module; replace 6 synthesis inputs with delivery_context; rewrite `_SYNTHESIS_SYSTEM` |
| `Reporting/tests/exec_report/test_generate_structural_findings.py` | **Modify** | Add tests for new synthesis input shape |
| `Reporting/program_ops/scripts/program_ops_brief.py` | **Modify** | Import shared module; add `_build_release_narration_ctx()`; replace `assemble_program_digest()` as primary context |

---

## Task 1: `delivery_context.py` skeleton + `_derive_active_stage`

**Files:**
- Create: `Reporting/shared/scripts/delivery_context.py`
- Create: `Reporting/tests/shared/__init__.py` (empty)
- Create: `Reporting/tests/shared/test_delivery_context.py`

**Interfaces:**
- Produces: `_derive_active_stage(stage_dist: dict) -> str` (pure Python, no DB)

- [ ] **Step 1: Create the test file with `_derive_active_stage` tests**

```python
# Reporting/tests/shared/test_delivery_context.py
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'shared', 'scripts'))

from delivery_context import _derive_active_stage


def test_derive_active_stage_uat_dominant():
    dist = {"backlog": 5, "in_progress": 3, "sit": 2, "uat": 20, "done": 10}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_sit_when_no_uat():
    dist = {"backlog": 5, "in_progress": 3, "sit": 15, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "sit"


def test_derive_active_stage_in_progress():
    dist = {"backlog": 3, "in_progress": 12, "sit": 0, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "in_progress"


def test_derive_active_stage_planning():
    dist = {"backlog": 20, "in_progress": 2, "sit": 0, "uat": 0, "done": 5}
    assert _derive_active_stage(dist) == "planning"


def test_derive_active_stage_closing():
    dist = {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 50}
    assert _derive_active_stage(dist) == "closing"


def test_derive_active_stage_empty():
    assert _derive_active_stage({}) == "closing"


def test_derive_active_stage_uat_threshold_exactly_10pct():
    # 10 UAT out of 100 remaining = exactly 10% → should be "uat"
    dist = {"backlog": 40, "in_progress": 40, "sit": 10, "uat": 10, "done": 0}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_uat_below_threshold():
    # 5 UAT out of 100 remaining = 5% → not uat, check sit
    dist = {"backlog": 40, "in_progress": 40, "sit": 15, "uat": 5, "done": 0}
    assert _derive_active_stage(dist) == "sit"
```

- [ ] **Step 2: Run tests to confirm they fail**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: `ModuleNotFoundError: No module named 'delivery_context'`

- [ ] **Step 3: Create `delivery_context.py` with skeleton and `_derive_active_stage`**

```python
# Reporting/shared/scripts/delivery_context.py
"""
delivery_context.py — Shared delivery picture builder for intelligence synthesis.

Computes a per-release delivery context from the reporting DB: workstream features,
blocking RAID/CR consequences, velocity, defect signals, and milestone gate proximity.

Public API:
    build_delivery_context(conn, near_term_releases, all_releases) -> dict[str, dict]

Each release entry contains:
    stage_distribution, active_stage, velocity, workstreams, defect_signals,
    milestone_gates, open_crs

Never raises — all query functions return empty/default structures on error.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_FUNNEL_STAGE_MAP = {
    "Backlog": "backlog", "New": "backlog", "To Do": "backlog",
    "Refinement": "backlog", "Analysis": "backlog", "Plan": "backlog",
    "In Progress": "in_progress", "Ready for Development": "in_progress",
    "Assessment": "in_progress", "Review": "in_progress",
    "Workstream Review": "in_progress", "Endorser Review": "in_progress",
    "SIT Testing": "sit", "Ready for SIT": "sit",
    "UAT Testing": "uat", "Ready for UAT": "uat",
    "Done": "done", "Closed": "done", "Resolved": "done",
    "Cancelled": "done", "Not Applicable": "done",
}

_DONE_STATUSES = {"Done", "Closed", "Resolved", "Cancelled", "Not Applicable"}


def _derive_active_stage(stage_dist: dict) -> str:
    """Classify the current delivery phase of a release from its stage distribution."""
    remaining = (
        stage_dist.get("backlog", 0)
        + stage_dist.get("in_progress", 0)
        + stage_dist.get("sit", 0)
        + stage_dist.get("uat", 0)
    )
    if remaining == 0:
        return "closing"
    uat_share = stage_dist.get("uat", 0) / max(remaining, 1)
    sit_share = stage_dist.get("sit", 0) / max(remaining, 1)
    if uat_share >= 0.10:
        return "uat"
    if sit_share >= 0.10:
        return "sit"
    if stage_dist.get("in_progress", 0) > stage_dist.get("backlog", 0):
        return "in_progress"
    return "planning"


def build_delivery_context(
    conn: sqlite3.Connection,
    near_term_releases: list[str],
    all_releases: list[str],
) -> dict[str, dict]:
    """Return a per-release delivery picture for all near-term releases."""
    result: dict[str, dict] = {}
    for release in near_term_releases:
        result[release] = _empty_release_context()
    return result


def _empty_release_context() -> dict:
    return {
        "stage_distribution": {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 0},
        "active_stage": "planning",
        "velocity": {"completion_delta_14d": None, "trajectory": "unknown"},
        "workstreams": {},
        "defect_signals": {
            "open_p1_p2": 0, "trend_direction": "stable",
            "late_breaking_count": 0, "oldest_critical_days": None,
        },
        "milestone_gates": [],
        "open_crs": [],
    }
```

- [ ] **Step 4: Run tests — all should pass**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: 8 PASSED

- [ ] **Step 5: Commit**

```
git add Reporting/shared/scripts/delivery_context.py Reporting/tests/shared/__init__.py Reporting/tests/shared/test_delivery_context.py
git commit -m "feat(delivery-context): scaffold module with _derive_active_stage and empty build_delivery_context"
```

---

## Task 2: `_workstream_features` — features grouped by component and stage

**Files:**
- Modify: `Reporting/shared/scripts/delivery_context.py`
- Modify: `Reporting/tests/shared/test_delivery_context.py`

**Interfaces:**
- Consumes: `conn: sqlite3.Connection`, `release: str`
- Produces: `_workstream_features(conn, release) -> dict[str, dict]`
  ```python
  # Return shape:
  {
    "PMX": {
      "features_by_stage": {
        "uat": [{"key": "BDEV-1", "summary": "...", "assignee": "...", "status": "UAT Testing"}],
        "sit": [], "in_progress": [], "backlog": [], "done": []
      }
    },
    "Unclassified": { ... }
  }
  ```

- [ ] **Step 1: Add test DB helper and `_workstream_features` tests**

Append to `Reporting/tests/shared/test_delivery_context.py`:

```python
import sqlite3


def _make_db(features: list[dict]) -> sqlite3.Connection:
    """Create in-memory DB with minimal schema for workstream feature tests."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY,
            summary TEXT,
            status TEXT,
            issue_type TEXT,
            assignee TEXT,
            active_flag INTEGER DEFAULT 1,
            extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT,
            fix_version_name TEXT,
            status TEXT,
            issue_type TEXT,
            route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1,
            client TEXT,
            account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT,
            jira_fix_version TEXT
        );
        CREATE TABLE issue_link (
            issue_key TEXT,
            link_type TEXT,
            link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY,
            issue_type TEXT,
            action_priority TEXT,
            description TEXT,
            summary TEXT
        );
        CREATE TABLE qualification_history (
            run_date TEXT,
            ipp_release TEXT,
            jira_done_pct REAL,
            ipp_completion_pct REAL
        );
        CREATE TABLE ss_ipp_row_current (
            row_type TEXT,
            row_label TEXT,
            planned_finish TEXT,
            ipp_release TEXT,
            status TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    for f in features:
        conn.execute(
            "INSERT INTO issue_current VALUES (?,?,?,?,?,1,?)",
            (f["key"], f["summary"], f["status"], "Feature",
             f.get("assignee", "Alice"), json.dumps({"components": f.get("components", [])}))
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
            (f["key"], "Nov26", f["status"], "Feature", "feature")
        )
    conn.commit()
    return conn


from delivery_context import _workstream_features


def test_workstream_features_groups_by_component():
    conn = _make_db([
        {"key": "BDEV-1", "summary": "Batch close", "status": "UAT Testing", "components": ["PMX"]},
        {"key": "BDEV-2", "summary": "Bank integration", "status": "SIT Testing", "components": ["ITC"]},
    ])
    result = _workstream_features(conn, "November 2026")
    assert "PMX" in result
    assert "ITC" in result
    assert any(f["key"] == "BDEV-1" for f in result["PMX"]["features_by_stage"]["uat"])
    assert any(f["key"] == "BDEV-2" for f in result["ITC"]["features_by_stage"]["sit"])


def test_workstream_features_no_component_goes_to_unclassified():
    conn = _make_db([
        {"key": "BDEV-3", "summary": "Orphan feature", "status": "In Progress", "components": []},
    ])
    result = _workstream_features(conn, "November 2026")
    assert "Unclassified" in result
    assert any(f["key"] == "BDEV-3" for f in result["Unclassified"]["features_by_stage"]["in_progress"])


def test_workstream_features_done_features_in_done_bucket():
    conn = _make_db([
        {"key": "BDEV-4", "summary": "Done feature", "status": "Done", "components": ["PMX"]},
    ])
    result = _workstream_features(conn, "November 2026")
    assert any(f["key"] == "BDEV-4" for f in result["PMX"]["features_by_stage"]["done"])


def test_workstream_features_empty_release():
    conn = _make_db([])
    result = _workstream_features(conn, "November 2026")
    assert result == {}


def test_workstream_features_multiple_components_uses_first():
    conn = _make_db([
        {"key": "BDEV-5", "summary": "Multi-ws", "status": "UAT Testing",
         "components": ["PMX", "ITC"]},
    ])
    result = _workstream_features(conn, "November 2026")
    # Feature appears under first component only
    keys_in_pmx = [f["key"] for f in result.get("PMX", {}).get("features_by_stage", {}).get("uat", [])]
    keys_in_itc = [f["key"] for f in result.get("ITC", {}).get("features_by_stage", {}).get("uat", [])]
    assert "BDEV-5" in keys_in_pmx
    assert "BDEV-5" not in keys_in_itc
```

- [ ] **Step 2: Run tests — they should fail**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py::test_workstream_features_groups_by_component -v
```
Expected: `ImportError` or `AttributeError` — `_workstream_features` not yet defined.

- [ ] **Step 3: Implement `_workstream_features` in `delivery_context.py`**

Add after `_empty_release_context()`:

```python
def _workstream_features(conn: sqlite3.Connection, release: str) -> dict[str, dict]:
    """Features for a release grouped by first component, then by delivery stage."""
    try:
        rows = conn.execute("""
            SELECT ic.issue_key, ic.summary, ifv.status, ic.assignee, ic.extras_json
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            WHERE rm.ipp_release = ?
              AND ifv.issue_type = 'Feature'
              AND ic.active_flag = 1
            ORDER BY ifv.status, ic.issue_key
        """, [release]).fetchall()
    except Exception:
        return {}

    result: dict[str, dict] = {}
    empty_stages = lambda: {"backlog": [], "in_progress": [], "sit": [], "uat": [], "done": []}

    for row in rows:
        extras = {}
        try:
            extras = json.loads(row["extras_json"] or "{}")
        except Exception:
            pass
        components = extras.get("components") or []
        workstream = components[0] if components else "Unclassified"

        stage = _FUNNEL_STAGE_MAP.get(row["status"], "in_progress")
        feature = {
            "key": row["issue_key"],
            "summary": row["summary"],
            "assignee": row["assignee"] or "",
            "status": row["status"],
        }
        ws = result.setdefault(workstream, {"features_by_stage": empty_stages(), "blocking_consequences": []})
        ws["features_by_stage"].setdefault(stage, []).append(feature)

    return result
```

- [ ] **Step 4: Run all delivery_context tests**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: All `test_workstream_features_*` pass. Earlier `_derive_active_stage` tests still pass.

- [ ] **Step 5: Commit**

```
git add Reporting/shared/scripts/delivery_context.py Reporting/tests/shared/test_delivery_context.py
git commit -m "feat(delivery-context): implement _workstream_features grouped by component and stage"
```

---

## Task 3: `_blocking_consequences` — RAID/CR items with documented block links

**Files:**
- Modify: `Reporting/shared/scripts/delivery_context.py`
- Modify: `Reporting/tests/shared/test_delivery_context.py`

**Interfaces:**
- Consumes: `conn`, `release: str`
- Produces: `_blocking_consequences(conn, release) -> list[dict]`
  ```python
  [
    {
      "raid_key": "BDEV-9999",
      "raid_type": "Risk",
      "action_priority": "Critical",
      "situation": "OSD cloud migration...",
      "blocks_features": [
        {"key": "BDEV-1", "summary": "Batch close", "stage": "uat"}
      ]
    }
  ]
  ```

- [ ] **Step 1: Add `_blocking_consequences` tests**

Append to `Reporting/tests/shared/test_delivery_context.py`:

```python
from delivery_context import _blocking_consequences


def _add_raid_and_link(conn, raid_key, priority, blocks_key, blocks_status="UAT Testing"):
    conn.execute(
        "INSERT OR IGNORE INTO raid_hygiene_finding VALUES (?,?,?,?,?)",
        (raid_key, "Risk", priority, f"Situation for {raid_key}", f"Summary of {raid_key}")
    )
    conn.execute(
        "INSERT INTO issue_link VALUES (?,?,?,?)",
        (raid_key, "Blocks", "outward", blocks_key)
    )
    conn.execute(
        "INSERT OR IGNORE INTO issue_current VALUES (?,?,?,?,?,1,?)",
        (blocks_key, f"Feature blocked by {raid_key}", blocks_status,
         "Feature", "Alice", "{}")
    )
    conn.execute(
        "INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
        (blocks_key, "Nov26", blocks_status, "Feature", "feature")
    )
    conn.commit()


def _base_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT,
            issue_type TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_link (
            issue_key TEXT, link_type TEXT, link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, action_priority TEXT,
            description TEXT, summary TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    conn.commit()
    return conn


def test_blocking_consequences_returns_critical_raid():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R1", "Critical", "BDEV-F1")
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["raid_key"] == "BDEV-R1"
    assert result[0]["action_priority"] == "Critical"
    assert len(result[0]["blocks_features"]) == 1
    assert result[0]["blocks_features"][0]["key"] == "BDEV-F1"


def test_blocking_consequences_excludes_medium_priority():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R2", "Medium", "BDEV-F2")
    result = _blocking_consequences(conn, "November 2026")
    assert result == []


def test_blocking_consequences_excludes_done_features():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R3", "Critical", "BDEV-F3", blocks_status="Done")
    result = _blocking_consequences(conn, "November 2026")
    assert result == []


def test_blocking_consequences_includes_high_priority():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R4", "High", "BDEV-F4")
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["action_priority"] == "High"


def test_blocking_consequences_groups_multiple_blocked_features():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R5", "Critical", "BDEV-F5a")
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-F5b','Feature B','UAT Testing','Feature','Bob',1,'{}')")
    conn.execute("INSERT INTO issue_fix_version VALUES ('BDEV-F5b','Nov26','UAT Testing','Feature','feature',1,'SW','BIOS')")
    conn.execute("INSERT INTO issue_link VALUES ('BDEV-R5','Blocks','outward','BDEV-F5b')")
    conn.commit()
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert len(result[0]["blocks_features"]) == 2


def test_blocking_consequences_empty_db():
    conn = _base_conn()
    result = _blocking_consequences(conn, "November 2026")
    assert result == []
```

- [ ] **Step 2: Run to confirm failures**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py::test_blocking_consequences_returns_critical_raid -v
```
Expected: `ImportError` — `_blocking_consequences` not yet defined.

- [ ] **Step 3: Implement `_blocking_consequences`**

Add to `delivery_context.py` after `_workstream_features`:

```python
def _blocking_consequences(conn: sqlite3.Connection, release: str) -> list[dict]:
    """RAID/CR items with outbound Blocks links to active features in this release.

    Filtered to action_priority IN ('Critical', 'High') and excludes features
    in a done/closed/resolved status. Groups multiple blocked features per RAID.
    """
    try:
        rows = conn.execute("""
            SELECT
                rf.issue_key    AS raid_key,
                rf.issue_type   AS raid_type,
                rf.action_priority,
                rf.description  AS situation,
                il.target_issue_key_hint AS blocked_key,
                ic.summary      AS blocked_summary,
                ic.status       AS blocked_status
            FROM raid_hygiene_finding rf
            JOIN issue_link il
                ON il.issue_key = rf.issue_key
                AND il.link_type = 'Blocks'
                AND il.link_direction = 'outward'
            JOIN issue_current ic
                ON ic.issue_key = il.target_issue_key_hint
            JOIN issue_fix_version ifv
                ON ifv.issue_key = il.target_issue_key_hint
            JOIN release_mapping rm
                ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ?
              AND rf.action_priority IN ('Critical', 'High')
              AND ic.status NOT IN ('Done', 'Closed', 'Resolved', 'Cancelled', 'Not Applicable')
              AND ic.active_flag = 1
            ORDER BY rf.action_priority DESC, rf.issue_key
        """, [release]).fetchall()
    except Exception:
        return []

    by_raid: dict[str, dict] = {}
    for row in rows:
        key = row["raid_key"]
        if key not in by_raid:
            by_raid[key] = {
                "raid_key": key,
                "raid_type": row["raid_type"] or "RAID",
                "action_priority": row["action_priority"],
                "situation": (row["situation"] or "")[:300],
                "blocks_features": [],
            }
        stage = _FUNNEL_STAGE_MAP.get(row["blocked_status"], "in_progress")
        by_raid[key]["blocks_features"].append({
            "key": row["blocked_key"],
            "summary": row["blocked_summary"],
            "stage": stage,
        })
    return list(by_raid.values())
```

- [ ] **Step 4: Run all tests**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: All tests pass.

- [ ] **Step 5: Commit**

```
git add Reporting/shared/scripts/delivery_context.py Reporting/tests/shared/test_delivery_context.py
git commit -m "feat(delivery-context): implement _blocking_consequences with issue_link Blocks filter"
```

---

## Task 4: Remaining SQL functions — velocity, defects, gates, CRs

**Files:**
- Modify: `Reporting/shared/scripts/delivery_context.py`
- Modify: `Reporting/tests/shared/test_delivery_context.py`

**Interfaces:**
- Produces:
  - `_release_velocity(conn, release) -> dict` — `{"completion_delta_14d": float|None, "trajectory": str}`
  - `_defect_signals(conn, release) -> dict` — `{"open_p1_p2": int, "trend_direction": str, "late_breaking_count": int, "oldest_critical_days": int|None}`
  - `_milestone_gates_for_release(conn, release) -> list[dict]` — `[{"name": str, "planned_date": str, "days_until": int, "status": str}]`
  - `_open_crs_for_release(conn, release) -> list[dict]` — `[{"key": str, "summary": str, "age_days": int, "status": str}]`

- [ ] **Step 1: Add tests for all four functions**

Append to `Reporting/tests/shared/test_delivery_context.py`:

```python
from delivery_context import (
    _release_velocity, _defect_signals,
    _milestone_gates_for_release, _open_crs_for_release,
)


def _velocity_conn(rows: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT, jira_done_pct REAL, ipp_completion_pct REAL)")
    for row in rows:
        conn.execute("INSERT INTO qualification_history VALUES (?,?,?,?)", row)
    conn.commit()
    return conn


def test_release_velocity_computes_14d_delta():
    from datetime import date, timedelta
    today = date.today().isoformat()
    two_weeks_ago = (date.today() - timedelta(days=14)).isoformat()
    conn = _velocity_conn([
        (today, "November 2026", 60.0, 55.0),
        (two_weeks_ago, "November 2026", 50.0, 45.0),
    ])
    v = _release_velocity(conn, "November 2026")
    assert abs(v["completion_delta_14d"] - 10.0) < 0.01
    assert v["trajectory"] == "accelerating"


def test_release_velocity_stalling_on_small_delta():
    from datetime import date, timedelta
    today = date.today().isoformat()
    two_weeks_ago = (date.today() - timedelta(days=14)).isoformat()
    conn = _velocity_conn([
        (today, "November 2026", 50.5, 50.0),
        (two_weeks_ago, "November 2026", 50.0, 49.5),
    ])
    v = _release_velocity(conn, "November 2026")
    assert v["trajectory"] == "flat"


def test_release_velocity_no_history():
    conn = _velocity_conn([])
    v = _release_velocity(conn, "November 2026")
    assert v["completion_delta_14d"] is None
    assert v["trajectory"] == "unknown"


def _gate_conn(gates: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE ss_ipp_row_current (row_type TEXT, row_label TEXT, planned_finish TEXT, ipp_release TEXT, status TEXT)")
    for g in gates:
        conn.execute("INSERT INTO ss_ipp_row_current VALUES (?,?,?,?,?)", g)
    conn.commit()
    return conn


def test_milestone_gates_returns_upcoming_only():
    from datetime import date, timedelta
    future = (date.today() + timedelta(days=9)).isoformat()
    past = (date.today() - timedelta(days=5)).isoformat()
    conn = _gate_conn([
        ("milestone", "UAT Exit", future, "November 2026", "Not Started"),
        ("milestone", "Kickoff", past, "November 2026", "Complete"),
    ])
    result = _milestone_gates_for_release(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["name"] == "UAT Exit"
    assert result[0]["days_until"] >= 8


def test_milestone_gates_empty():
    conn = _gate_conn([])
    assert _milestone_gates_for_release(conn, "November 2026") == []


def _cr_conn(crs: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT,
            issue_type TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, client TEXT, account TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    for cr in crs:
        conn.execute("INSERT INTO issue_current VALUES (?,?,?,?,?,1,'{}')", cr[:5])
        conn.execute("INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
                     (cr[0], "Nov26", cr[2], "Change Request", "cr"))
        conn.execute("INSERT INTO issue_history VALUES (?,?,'SW','BIOS')",
                     (cr[0], cr[5]))
    conn.commit()
    return conn


def test_open_crs_returns_open_only():
    conn = _cr_conn([
        ("BDEV-CR1", "Open CR", "Open", "Change Request", "Alice", "2026-01-01T00:00:00"),
        ("BDEV-CR2", "Done CR", "Done", "Change Request", "Bob", "2026-01-01T00:00:00"),
    ])
    result = _open_crs_for_release(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["key"] == "BDEV-CR1"
    assert result[0]["age_days"] > 0


def test_open_crs_empty():
    conn = _cr_conn([])
    assert _open_crs_for_release(conn, "November 2026") == []
```

- [ ] **Step 2: Run to confirm failures**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -k "velocity or gates or crs" -v
```
Expected: `ImportError` for all four functions.

- [ ] **Step 3: Implement all four functions in `delivery_context.py`**

Add after `_blocking_consequences`:

```python
def _release_velocity(conn: sqlite3.Connection, release: str) -> dict:
    """14-day completion delta from qualification_history."""
    try:
        rows = conn.execute("""
            SELECT run_date, jira_done_pct
            FROM qualification_history
            WHERE ipp_release = ?
            ORDER BY run_date DESC
            LIMIT 15
        """, [release]).fetchall()
    except Exception:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    if not rows:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    from datetime import date, timedelta
    today_str = date.today().isoformat()
    target_str = (date.today() - timedelta(days=14)).isoformat()

    latest_pct = rows[0]["jira_done_pct"]
    prior_pct = None
    for row in rows:
        if row["run_date"] <= target_str:
            prior_pct = row["jira_done_pct"]
            break

    if prior_pct is None:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    delta = round(latest_pct - prior_pct, 2)
    if delta >= 3.0:
        trajectory = "accelerating"
    elif delta >= 0.5:
        trajectory = "flat"
    elif delta >= -1.0:
        trajectory = "stalling"
    else:
        trajectory = "decelerating"

    return {"completion_delta_14d": delta, "trajectory": trajectory}


def _defect_signals(conn: sqlite3.Connection, release: str) -> dict:
    """Defect trend signals for a release — adapted from _defect_trend_context()."""
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    two_weeks_ago = (today - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    seven_days_ago = (today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

    default = {"open_p1_p2": 0, "trend_direction": "stable",
               "late_breaking_count": 0, "oldest_critical_days": None}
    try:
        current_open = conn.execute("""
            SELECT COUNT(*) FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ic.client = 'SW' AND ic.account = 'BIOS'
        """, [release]).fetchone()[0]

        two_wk_open = conn.execute("""
            SELECT COUNT(*) FROM issue_history ih
            JOIN issue_fix_version ifv ON ifv.issue_key = ih.issue_key
                AND ifv.client = ih.client AND ifv.account = ih.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ih.valid_from_utc <= ? AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
              AND ih.active_flag = 1 AND ifv.status_class IN ('active', 'backlog')
              AND ih.client = 'SW' AND ih.account = 'BIOS'
        """, [release, two_weeks_ago, two_weeks_ago]).fetchone()[0]

        delta = current_open - two_wk_open
        trend = "improving" if delta <= -1 else "worsening" if delta > 1 else "stable"

        late_breaking = conn.execute("""
            SELECT COUNT(*) FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN (
                SELECT issue_key, client, account, MIN(valid_from_utc) AS first_seen
                FROM issue_history GROUP BY client, account, issue_key
            ) fs ON fs.issue_key = ic.issue_key
                AND fs.client = ic.client AND fs.account = ic.account
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND COALESCE(fs.first_seen, '9999') >= ?
              AND ic.client = 'SW' AND ic.account = 'BIOS'
        """, [release, seven_days_ago]).fetchone()[0]

        crit_row = conn.execute("""
            SELECT ic.issue_key, MIN(ih.valid_from_utc) AS first_seen
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN issue_history ih ON ih.issue_key = ic.issue_key
                AND ih.client = ic.client AND ih.account = ic.account
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest')
              AND ifv.status_class IN ('active','backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ic.client = 'SW' AND ic.account = 'BIOS'
            GROUP BY ic.issue_key ORDER BY first_seen ASC LIMIT 1
        """, [release]).fetchone()

        oldest_age = None
        if crit_row and crit_row["first_seen"]:
            try:
                oldest_age = (today - datetime.fromisoformat(crit_row["first_seen"][:19])).days
            except ValueError:
                pass

        return {
            "open_p1_p2": current_open,
            "trend_direction": trend,
            "late_breaking_count": late_breaking,
            "oldest_critical_days": oldest_age,
        }
    except Exception:
        return default


def _milestone_gates_for_release(conn: sqlite3.Connection, release: str) -> list[dict]:
    """Upcoming milestone gates for a specific release, ordered by date."""
    try:
        rows = conn.execute("""
            SELECT row_label, planned_finish, status,
                   CAST(julianday(planned_finish) - julianday('now') AS INTEGER) AS days_until
            FROM ss_ipp_row_current
            WHERE row_type = 'milestone'
              AND planned_finish >= date('now')
              AND ipp_release = ?
            ORDER BY planned_finish ASC
            LIMIT 5
        """, [release]).fetchall()
    except Exception:
        return []
    return [
        {
            "name": r["row_label"],
            "planned_date": r["planned_finish"],
            "days_until": r["days_until"],
            "status": r["status"] or "Unknown",
        }
        for r in rows
    ]


def _open_crs_for_release(conn: sqlite3.Connection, release: str) -> list[dict]:
    """Open Change Requests linked to a release, sorted by age descending."""
    try:
        rows = conn.execute("""
            SELECT ic.issue_key, ic.summary, ic.status, ic.assignee,
                   CAST(julianday('now') - julianday(MIN(ih.valid_from_utc)) AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            LEFT JOIN issue_history ih ON ih.issue_key = ic.issue_key
            WHERE rm.ipp_release = ?
              AND ifv.issue_type = 'Change Request'
              AND ic.status NOT IN ('Done', 'Closed', 'Resolved', 'Rejected', 'Cancelled')
              AND ic.active_flag = 1
            GROUP BY ic.issue_key, ic.summary, ic.status, ic.assignee
            ORDER BY age_days DESC
            LIMIT 10
        """, [release]).fetchall()
    except Exception:
        return []
    return [
        {
            "key": r["issue_key"],
            "summary": r["summary"],
            "status": r["status"],
            "age_days": r["age_days"] or 0,
        }
        for r in rows
    ]
```

- [ ] **Step 4: Run all tests**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: All tests pass.

- [ ] **Step 5: Commit**

```
git add Reporting/shared/scripts/delivery_context.py Reporting/tests/shared/test_delivery_context.py
git commit -m "feat(delivery-context): implement velocity, defect signals, milestone gates, open CRs"
```

---

## Task 5: Wire `build_delivery_context` — full integration

**Files:**
- Modify: `Reporting/shared/scripts/delivery_context.py`
- Modify: `Reporting/tests/shared/test_delivery_context.py`

**Interfaces:**
- Consumes: all functions from Tasks 1-4
- Produces: `build_delivery_context(conn, near_term_releases, all_releases) -> dict[str, dict]`
  Full per-release context with all sub-fields populated.

- [ ] **Step 1: Add integration test for `build_delivery_context`**

Append to `Reporting/tests/shared/test_delivery_context.py`:

```python
from delivery_context import build_delivery_context


def _full_conn() -> sqlite3.Connection:
    """Minimal DB with one feature in UAT for November 2026."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT,
            priority TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT, issue_type TEXT,
            route_bucket TEXT, canonical_release_flag INTEGER DEFAULT 1,
            client TEXT, account TEXT, status_class TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_link (
            issue_key TEXT, link_type TEXT, link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, action_priority TEXT,
            description TEXT, summary TEXT
        );
        CREATE TABLE qualification_history (
            run_date TEXT, ipp_release TEXT, jira_done_pct REAL,
            ipp_completion_pct REAL
        );
        CREATE TABLE ss_ipp_row_current (
            row_type TEXT, row_label TEXT, planned_finish TEXT,
            ipp_release TEXT, status TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, valid_to_utc TEXT,
            active_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-1','Batch close','UAT Testing','Feature','Alice',1,'{\"components\":[\"PMX\"]}', NULL)")
    conn.execute("INSERT INTO issue_fix_version VALUES ('BDEV-1','Nov26','UAT Testing','Feature','feature',1,'SW','BIOS','active')")
    conn.commit()
    return conn


def test_build_delivery_context_returns_all_releases():
    conn = _full_conn()
    releases = ["November 2026", "Q4 Nov 2026"]
    result = build_delivery_context(conn, releases, releases)
    assert set(result.keys()) == {"November 2026", "Q4 Nov 2026"}


def test_build_delivery_context_has_required_keys():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    r = result["November 2026"]
    for key in ("stage_distribution", "active_stage", "velocity",
                "workstreams", "defect_signals", "milestone_gates", "open_crs"):
        assert key in r, f"Missing key: {key}"


def test_build_delivery_context_active_stage_derived():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    # BDEV-1 is in UAT Testing → stage should be uat
    assert result["November 2026"]["active_stage"] == "uat"


def test_build_delivery_context_workstreams_populated():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    ws = result["November 2026"]["workstreams"]
    assert "PMX" in ws
    assert any(f["key"] == "BDEV-1" for f in ws["PMX"]["features_by_stage"]["uat"])


def test_build_delivery_context_graceful_on_missing_tables():
    """Must not raise even if optional tables are absent."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT)")
    conn.commit()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    assert "November 2026" in result
```

- [ ] **Step 2: Run integration tests to confirm failures**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -k "build_delivery_context" -v
```
Expected: Multiple failures — `build_delivery_context` returns empty stubs.

- [ ] **Step 3: Wire `build_delivery_context` to call all sub-functions**

Replace the skeleton `build_delivery_context` in `delivery_context.py`:

```python
def build_delivery_context(
    conn: sqlite3.Connection,
    near_term_releases: list[str],
    all_releases: list[str],
) -> dict[str, dict]:
    """Return a per-release delivery picture for all near-term releases.

    Calls each sub-function independently so a failure in one does not
    prevent other releases or other data types from being populated.
    """
    result: dict[str, dict] = {}

    for release in near_term_releases:
        ctx = _empty_release_context()

        # Stage distribution (reuses existing funnel pattern)
        try:
            rows = conn.execute("""
                SELECT ifv.status, COUNT(*) AS n
                FROM issue_fix_version ifv
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ?
                  AND ifv.issue_type = 'Feature'
                GROUP BY ifv.status
            """, [release]).fetchall()
            dist: dict[str, int] = {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 0}
            for row in rows:
                bucket = _FUNNEL_STAGE_MAP.get(row["status"], "in_progress")
                dist[bucket] = dist.get(bucket, 0) + row["n"]
            ctx["stage_distribution"] = dist
            ctx["active_stage"] = _derive_active_stage(dist)
        except Exception:
            pass

        ctx["workstreams"] = _workstream_features(conn, release)

        # Attach blocking consequences to each workstream
        consequences = _blocking_consequences(conn, release)
        for bc in consequences:
            for feature in bc["blocks_features"]:
                # Find which workstream owns this feature
                for ws_name, ws_data in ctx["workstreams"].items():
                    for stage_features in ws_data["features_by_stage"].values():
                        if any(f["key"] == feature["key"] for f in stage_features):
                            existing_keys = [c["raid_key"] for c in ws_data["blocking_consequences"]]
                            if bc["raid_key"] not in existing_keys:
                                ws_data["blocking_consequences"].append(bc)

        ctx["velocity"] = _release_velocity(conn, release)
        ctx["defect_signals"] = _defect_signals(conn, release)
        ctx["milestone_gates"] = _milestone_gates_for_release(conn, release)
        ctx["open_crs"] = _open_crs_for_release(conn, release)

        result[release] = ctx

    return result
```

- [ ] **Step 4: Run all tests**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py -v
```
Expected: All tests pass.

- [ ] **Step 5: Commit**

```
git add Reporting/shared/scripts/delivery_context.py Reporting/tests/shared/test_delivery_context.py
git commit -m "feat(delivery-context): wire build_delivery_context — full per-release context from all sub-functions"
```

---

## Task 6: Modify `generate_structural_findings.py`

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py`
- Modify: `Reporting/tests/exec_report/test_generate_structural_findings.py`

**Interfaces:**
- Consumes: `build_delivery_context` from `shared.scripts.delivery_context`
- Produces: `generate_intelligence_synthesis(delivery_context, near_term_releases, prev_kpi_by_label, previous_verdict)` with new signature

- [ ] **Step 1: Add test for new synthesis input shape**

Find `Reporting/tests/exec_report/test_generate_structural_findings.py` and append:

```python
def test_generate_intelligence_synthesis_accepts_delivery_context(monkeypatch):
    """Synthesis function must accept delivery_context dict as first positional arg."""
    import exec_report.scripts.generate_structural_findings as gsf

    calls = []
    def fake_ai_call(task, messages, system=None, thinking=None, max_tokens=None):
        calls.append({"task": task, "system": system})
        # Return a valid synthesis-shaped response
        import types
        r = types.SimpleNamespace()
        r.content = '''{
            "executive_brief": "Test brief paragraph one.\\n\\nTest brief paragraph two.",
            "headline": "Test headline.",
            "kpi_signals": [
                {"label": "A", "value": "1", "signal": "green", "context": "c", "related_finding": null, "delta": null},
                {"label": "B", "value": "2", "signal": "amber", "context": "c", "related_finding": null, "delta": null},
                {"label": "C", "value": "3", "signal": "red", "context": "c", "related_finding": null, "delta": null},
                {"label": "D", "value": "4", "signal": "green", "context": "c", "related_finding": null, "delta": null}
            ],
            "key_things_to_know": [
                {"severity": "critical", "conclusion": "Test conclusion with exactly enough words here.",
                 "causal_explanation": "Test causal explanation sentence.", "business_stakes": "Test stakes.",
                 "resolution": "Test resolution.", "related_finding": null}
            ],
            "why_status": {"November 2026": {"verdict": "AT RISK", "explanation": "Test explanation with enough words to pass validation here yes."}},
            "momentum_by_release": {"November 2026": {"trajectory_verdict": "AT RISK", "one_line_summary": "Test summary."}},
            "feature_highlights": [
                {"domain": "PMX", "count": 3, "uat_count": 3, "sit_count": 0,
                 "business_outcome": "Test outcome.", "release": "November 2026", "status_note": "3 of 3 in UAT"}
            ],
            "critical_item_context": [
                {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "UAT Exit",
                 "root_cause": "Test root cause.", "consequence": "Test consequence.",
                 "blocked_work": "Test blocked work.", "blocks_count": 1}
            ]
        }'''
        r.ok = True
        return r

    monkeypatch.setattr(gsf, "ai_call", fake_ai_call)

    delivery_context = {
        "November 2026": {
            "stage_distribution": {"uat": 10, "sit": 0, "in_progress": 0, "backlog": 0, "done": 40},
            "active_stage": "uat",
            "velocity": {"completion_delta_14d": 3.0, "trajectory": "flat"},
            "workstreams": {"PMX": {"features_by_stage": {"uat": [{"key": "BDEV-1", "summary": "Batch close", "assignee": "Alice", "status": "UAT Testing"}], "sit": [], "in_progress": [], "backlog": [], "done": []}, "blocking_consequences": []}},
            "defect_signals": {"open_p1_p2": 5, "trend_direction": "stable", "late_breaking_count": 2, "oldest_critical_days": 10},
            "milestone_gates": [{"name": "UAT Exit", "planned_date": "2026-09-17", "days_until": 9, "status": "Not Started"}],
            "open_crs": [],
        }
    }

    result = gsf.generate_intelligence_synthesis(
        delivery_context=delivery_context,
        near_term_releases=["November 2026"],
        prev_kpi_by_label={},
        previous_verdict=None,
    )
    assert result is not None
    assert "executive_brief" in result
    assert len(calls) >= 1
```

- [ ] **Step 2: Run to confirm test fails**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/exec_report/test_generate_structural_findings.py::test_generate_intelligence_synthesis_accepts_delivery_context -v
```
Expected: `TypeError` — `generate_intelligence_synthesis` does not accept `delivery_context` keyword.

- [ ] **Step 3: Add import of `build_delivery_context` in `generate_structural_findings.py`**

Find the imports section (around line 365-372, after `from shared.scripts.ai_client import call as ai_call`). Add:

```python
try:
    from shared.scripts.delivery_context import build_delivery_context as _build_delivery_context
except Exception:
    _build_delivery_context = None  # type: ignore[assignment]
```

- [ ] **Step 4: Replace `generate_intelligence_synthesis` signature and user content**

Find the function `def generate_intelligence_synthesis(` (around line 669). Replace the entire function signature and body up to and including the `return None` at the end:

```python
def generate_intelligence_synthesis(
    delivery_context: dict,
    near_term_releases: list,
    prev_kpi_by_label: dict,
    previous_verdict,
) -> dict | None:
    """Synthesise executive delivery intelligence from the full delivery context.

    delivery_context: output of build_delivery_context() — per-release picture
    including workstream features, blocking consequences, velocity, defect signals,
    and milestone gates. Replaces the previous hygiene-findings-driven inputs.
    """
    if prev_kpi_by_label:
        delivery_context = dict(delivery_context)
        delivery_context["_delta_context"] = {
            "previous_kpi_signals": prev_kpi_by_label,
            "previous_verdict": previous_verdict,
        }

    analytical_task = (
        "ANALYTICAL TASK:\n"
        "For each release in delivery_context:\n"
        "1. Read active_stage — this is the current delivery phase for this release.\n"
        "2. Read workstreams.*.features_by_stage — understand what is being built "
        "from the actual feature summaries, grouped by the active stage.\n"
        "3. Read workstreams.*.blocking_consequences — these are the only RAID/CR items "
        "with documented blocking relationships to active features. "
        "Use their situation text as the source of business stakes. "
        "Do not surface any RAID or CR not present in this data.\n"
        "4. Read defect_signals and velocity — how delivery is moving.\n"
        "5. Read milestone_gates — urgency and schedule pressure.\n\n"
        "Write output that answers for an executive: what is being built, "
        "where delivery stands given the current phase, and what specifically — "
        "with a documented blocking relationship — threatens timely delivery.\n\n"
        "DELIVERY CONTEXT:\n"
    )
    user_content = analytical_task + json.dumps(delivery_context, default=str)

    try:
        from shared.scripts.shared_lib import load_ai_style_guide as _load_sg
        _style_addendum = _load_sg()
    except Exception:
        _style_addendum = ""
    _effective_system = (
        _SYNTHESIS_SYSTEM
        + ("\n\nADDITIONAL WRITING STANDARDS (apply to all output fields):\n" + _style_addendum
           if _style_addendum else "")
    )

    for attempt in range(2):
        try:
            result = ai_call(
                "intelligence_synthesis",
                [{"role": "user", "content": user_content}],
                system=_effective_system,
                thinking={"type": "enabled", "budget_tokens": 8000},
                max_tokens=16000,
            )
            raw = result.content.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
                raw = raw.rstrip().rstrip("`").rstrip()
            parsed = json.loads(raw)
            errors = _validate_synthesis(parsed)
            if not errors:
                return parsed
            retry_context = dict(delivery_context)
            retry_context["_fix_these_errors"] = errors
            user_content = analytical_task + json.dumps(retry_context, default=str)
        except Exception as exc:
            print(
                f"[generate_structural_findings] synthesis attempt {attempt + 1} failed: {exc}",
                flush=True,
            )
            if attempt == 1:
                return None

    return None
```

- [ ] **Step 5: Replace `_SYNTHESIS_SYSTEM` with the new phase-aware prompt**

Find `_SYNTHESIS_SYSTEM = """` (line ~408). Replace the entire string (everything from `_SYNTHESIS_SYSTEM = """` to the closing `"""`):

```python
_SYNTHESIS_SYSTEM = """You are writing daily delivery intelligence for the SW/BIOS ERP \
program — Oracle Cloud replacing Oracle 11i across manufacturing, distribution, and \
finance operations globally.

Program success means: the right business capabilities land on schedule with user \
communities ready to adopt them. This is the only anchor for what "matters."

YOUR JOB — answer three questions per near-term release:
1. WHAT is being built and why it matters — grounded in the workstream feature summaries \
provided. Derive what each workstream delivers from the actual feature descriptions in the \
data; do not invent context not present.
2. WHERE delivery stands right now — appropriate to the active_stage field for each \
release. UAT → surface UAT signals. SIT → surface SIT signals. Planning → surface scope \
and resourcing signals. Let the data tell you what phase matters.
3. WHAT specifically threatens timely delivery — only items present in \
blocking_consequences with documented block links. If a RAID or CR is not in \
blocking_consequences for a release, do not surface it. The situation field is the \
source of business stakes — use it verbatim or paraphrased, never invented.

WRITING STANDARDS:
- Status update, not a decision memo. Do not tell leaders what to do.
- Business outcomes over feature counts: "Coil batch manufacturing closes" over \
"3 features done."
- Movement over snapshots: "UAT throughput has stalled with 9 days to the exit gate" \
over "45 features in UAT."
- Consequence over hygiene: never surface a RAID or CR because it is old, unowned, or \
overdue — only because it appears in blocking_consequences in the provided data.
- Names only when the data establishes concentration risk that cannot be described \
without naming who holds what share. Prefer role or position description otherwise.

MISSION-CRITICAL FILTER — before including any item, ask: would a program executive \
reading only this item have information that changes their decision-making or risk \
exposure today? Automatically exclude:
- Open ticket counts, unassigned owner fields, escalations without a business consequence
- Status descriptions equally true for any large ERP program
- Items not present in the blocking_consequences data provided

PROHIBITED:
- Directives, asks, recommendations ("should", "must", "requires action", \
"requires a deliberate choice", "decision needed")
- Capability inventory openers ("November 2026 carries X, Y, Z...")
- Governance hygiene surfaced as insight (unowned counts, overdue flags alone)
- JIRA keys in executive_brief or key_things_to_know text — keys belong only in \
critical_item_context.key
- Banned filler: "progressing well", "various", "some", "ongoing efforts", "as needed"
- Content not grounded in the delivery_context data provided

Return ONLY valid JSON — no preamble, no markdown fences."""
```

- [ ] **Step 6: Replace `generate()` synthesis call (around line 1780)**

Find the block that assembles `synthesis = generate_intelligence_synthesis(findings=..., ...)`. Replace it:

```python
    # ── Build delivery context (replaces hygiene-finding inputs to synthesis) ──
    delivery_context: dict = {}
    if _build_delivery_context is not None:
        delivery_context = _build_delivery_context(conn, NEAR_TERM_RELEASES, cfg_releases)
    else:
        print("[generate_structural_findings] WARNING: delivery_context module not available; synthesis will be skipped", flush=True)

    # ── AI synthesis ──
    payload_dir = root / _PAYLOAD_DIR
    prev_kpi_by_label, previous_verdict = _delta_signals(payload_dir)

    synthesis = generate_intelligence_synthesis(
        delivery_context=delivery_context,
        near_term_releases=NEAR_TERM_RELEASES,
        prev_kpi_by_label=prev_kpi_by_label,
        previous_verdict=previous_verdict,
    ) if delivery_context else None
```

Note: `cfg_releases` is the full `active_releases` list from config — find where releases are loaded in `generate()` and use that variable. If the variable name differs, match it.

- [ ] **Step 7: Run the updated test**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/exec_report/test_generate_structural_findings.py -v
```
Expected: All tests including the new one pass.

- [ ] **Step 8: Run a dry-run of structural_findings to verify it doesn't crash**

```
cd Reporting && C:\Python314\python.exe exec_report/scripts/generate_structural_findings.py --root . --dry-run 2>&1 | head -40
```
Expected: Script starts, prints finding counts, exits 0. No `TypeError` or `AttributeError`.

- [ ] **Step 9: Commit**

```
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/tests/exec_report/test_generate_structural_findings.py
git commit -m "feat(intelligence): wire delivery_context into synthesis — replace hygiene findings as primary input"
```

---

## Task 7: Modify `program_ops_brief.py`

**Files:**
- Modify: `Reporting/program_ops/scripts/program_ops_brief.py`

**Interfaces:**
- Consumes: `build_delivery_context` from `shared.scripts.delivery_context`
- Produces: `_build_release_narration_ctx(release, dc, window) -> str` replacing `assemble_program_digest()` as primary context

No new test file needed — the narration call is an AI call that degrades gracefully; the existing dry-run smoke test is sufficient.

- [ ] **Step 1: Add `build_delivery_context` import to `program_ops_brief.py`**

Find the existing imports at the top of the file. After the `sys.path.insert` lines, add:

```python
try:
    from delivery_context import build_delivery_context as _build_dc
    _DC_AVAILABLE = True
except ImportError:
    _build_dc = None  # type: ignore[assignment]
    _DC_AVAILABLE = False
```

- [ ] **Step 2: Add `_build_release_narration_ctx` function**

Add this function before `_call_release_narration`:

```python
def _build_release_narration_ctx(release: str, dc: dict, window: int) -> str:
    """Build narration context from delivery context instead of signal digest.

    Produces a structured text block that _call_release_narration() uses
    as its user message. Grounded in what's being built and what's blocking it.
    """
    r = dc.get(release, {})
    active_stage = r.get("active_stage", "unknown")
    stage_dist = r.get("stage_distribution", {})
    velocity = r.get("velocity", {})
    defect = r.get("defect_signals", {})
    gates = r.get("milestone_gates", [])
    workstreams = r.get("workstreams", {})
    open_crs = r.get("open_crs", [])

    # What's actively being built in the current phase
    ws_lines = []
    for ws_name, ws_data in workstreams.items():
        by_stage = ws_data.get("features_by_stage", {})
        active_features = by_stage.get(active_stage, [])
        if active_features:
            summaries = [f["summary"] for f in active_features[:3]]
            ws_lines.append(f"  {ws_name}: {', '.join(summaries)}")
        elif any(by_stage.get(s) for s in ("uat", "sit", "in_progress")):
            # Workstream has features but not in the primary active stage
            for fallback in ("uat", "sit", "in_progress"):
                fbs = by_stage.get(fallback, [])
                if fbs:
                    ws_lines.append(f"  {ws_name} ({fallback}): {fbs[0]['summary']}")
                    break

    # Blocking consequences — consequence-linked RAID/CRs only
    block_lines = []
    seen_raids = set()
    for ws_data in workstreams.values():
        for bc in ws_data.get("blocking_consequences", []):
            if bc["raid_key"] in seen_raids:
                continue
            seen_raids.add(bc["raid_key"])
            blocked = [f["summary"] for f in bc.get("blocks_features", [])]
            situation = (bc.get("situation") or "")[:150].strip()
            block_lines.append(
                f"  {bc['raid_key']} ({bc['action_priority']}): {situation}"
                + (f" — blocks: {', '.join(blocked[:2])}" if blocked else "")
            )

    gate_strs = [f"{g['name']} in {g['days_until']}d" for g in gates[:3]]
    cr_strs = [f"{c['key']}: {c['summary'][:60]} ({c['age_days']}d old)" for c in open_crs[:3]]

    parts = [
        f"Release: {release}",
        f"Planning horizon: next {window} business days",
        f"Current delivery phase: {active_stage}",
        f"Stage distribution: backlog={stage_dist.get('backlog',0)} "
        f"in_progress={stage_dist.get('in_progress',0)} "
        f"sit={stage_dist.get('sit',0)} uat={stage_dist.get('uat',0)} "
        f"done={stage_dist.get('done',0)}",
        f"Completion velocity (14d): {velocity.get('completion_delta_14d','unknown')}pp "
        f"({velocity.get('trajectory','unknown')})",
        f"Defects: {defect.get('open_p1_p2',0)} P1/P2 open, "
        f"trend={defect.get('trend_direction','stable')}, "
        f"{defect.get('late_breaking_count',0)} late-breaking",
        "Upcoming gates: " + (", ".join(gate_strs) if gate_strs else "none in window"),
        "What's being built (" + active_stage + "):\n" + ("\n".join(ws_lines) if ws_lines else "  (no features in active stage)"),
        "Blocking consequences (documented block links only):\n" + ("\n".join(block_lines) if block_lines else "  none"),
        "Open change requests: " + (", ".join(cr_strs) if cr_strs else "none"),
    ]
    return "\n".join(parts)
```

- [ ] **Step 3: Build program-level narration context from delivery context**

Add this function after `_build_release_narration_ctx`:

```python
def _build_program_narration_ctx(dc: dict, window: int, near_term_releases: list) -> str:
    """Cross-release delivery context for the program-level narration."""
    lines = [f"Planning horizon: next {window} business days", ""]

    for release in near_term_releases:
        r = dc.get(release, {})
        active_stage = r.get("active_stage", "unknown")
        velocity = r.get("velocity", {})
        gates = r.get("milestone_gates", [])
        near_gate = gates[0] if gates else None

        blocks_summary = []
        seen = set()
        for ws_data in r.get("workstreams", {}).values():
            for bc in ws_data.get("blocking_consequences", []):
                if bc["raid_key"] not in seen:
                    seen.add(bc["raid_key"])
                    blocks_summary.append(bc["raid_key"])

        lines.append(f"Release: {release}")
        lines.append(f"  Phase: {active_stage}, velocity: {velocity.get('trajectory','unknown')}")
        if near_gate:
            lines.append(f"  Next gate: {near_gate['name']} in {near_gate['days_until']}d")
        if blocks_summary:
            lines.append(f"  Blocking items: {', '.join(blocks_summary[:4])}")
        lines.append("")

    return "\n".join(lines)
```

- [ ] **Step 4: Wire delivery context into `main()` — replace `assemble_program_digest` as primary context**

Find the `main()` function. Locate where `digest = assemble_program_digest(conn, config, ss_consumer_dir)` is called (around line 161). After that call, add delivery context assembly and update the release narration loop:

```python
        # Build delivery context if available — replaces assemble_program_digest
        # as the primary narration input. assemble_program_digest is preserved
        # for meeting action items and milestone dates only.
        dc: dict = {}
        if _DC_AVAILABLE and _build_dc is not None:
            try:
                scope_releases = [r["release"] for r in scope]
                dc = _build_dc(conn, scope_releases, scope_releases)
                print(f"[{SCRIPT_NAME}] Delivery context built for {len(dc)} release(s).", flush=True)
            except Exception as e:
                print(f"[{SCRIPT_NAME}] delivery_context unavailable: {e}; falling back to signal digest.", flush=True)
```

Then in the release narration loop, replace the `narration_context` variable build:

```python
            # Use delivery context if available, fall back to signal digest
            if dc.get(rel["release"]):
                narration_context = _build_release_narration_ctx(
                    rel["release"], dc, config.get("planning_window_days", 5)
                )
            else:
                narration_context = rel.get("narration_context", "")
```

Find where the program-level `_call_program_narration` is called and update its context argument similarly:

```python
        if dc:
            prog_ctx = _build_program_narration_ctx(
                dc, config.get("planning_window_days", 5),
                [r["release"] for r in scope]
            )
        else:
            prog_ctx = digest.get("program_context", "")
```

- [ ] **Step 5: Dry-run program_ops_brief to confirm no crash**

```
cd Reporting && C:\Python314\python.exe program_ops/scripts/program_ops_brief.py --root . --dry-run 2>&1 | head -30
```
Expected: Prints "Delivery context built for N release(s)." and exits cleanly (exit 0 or 2 for degraded/no API key).

- [ ] **Step 6: Commit**

```
git add Reporting/program_ops/scripts/program_ops_brief.py
git commit -m "feat(program-ops): wire delivery_context as primary narration input — replaces assemble_program_digest"
```

---

## Task 8: Integration smoke test + push

**Files:** None modified — run-only task.

- [ ] **Step 1: Run full test suite**

```
cd Reporting && C:\Python314\python.exe -m pytest tests/shared/test_delivery_context.py tests/exec_report/test_generate_structural_findings.py -v
```
Expected: All tests pass.

- [ ] **Step 2: Dry-run `generate_structural_findings.py`**

```
cd Reporting && C:\Python314\python.exe exec_report/scripts/generate_structural_findings.py --root . --dry-run 2>&1
```
Expected: Prints finding counts, delivery context build message, exits 0.

- [ ] **Step 3: Dry-run `program_ops_brief.py`**

```
cd Reporting && C:\Python314\python.exe program_ops/scripts/program_ops_brief.py --root . --dry-run 2>&1
```
Expected: Prints delivery context build message, exits 0 or 2.

- [ ] **Step 4: Orchestrator dry-run — confirm step ordering**

```
cd Reporting && C:\Python314\python.exe orchestrator/scripts/orchestrator.py --root . --dry-run 2>&1 | grep -E "PLAN|ERROR"
```
Expected: 30 PLAN lines, no ERROR lines.

- [ ] **Step 5: Push to origin**

```
git push origin main
```

- [ ] **Step 6: Trigger live synthesis run (optional — requires API key)**

```
cd Reporting && .\run_pipeline.ps1 -Run structural_findings
```

After completion, open `exec_report/outputs/payloads/intelligence_latest.json` and verify:
- `executive_brief` does not contain JIRA ticket keys
- `key_things_to_know` items can each be traced to a `blocking_consequence` in the delivery context
- `feature_highlights` covers workstreams present in the DB (PMX, ITC, etc.)
- `kpi_signals` has exactly 4 entries

---

## Self-Review

**Spec coverage check:**

| Spec requirement | Task |
|---|---|
| `delivery_context.py` as shared module | Tasks 1-5 |
| `_derive_active_stage` deterministic classification | Task 1 |
| `_workstream_features` from `extras_json` components | Task 2 |
| `_blocking_consequences` filtered to active features + high priority | Task 3 |
| `_release_velocity` from `qualification_history` | Task 4 |
| `_defect_signals` adapted from existing | Task 4 |
| `_milestone_gates_for_release` per release | Task 4 |
| `_open_crs_for_release` | Task 4 |
| `build_delivery_context` wires all sub-functions | Task 5 |
| Never raises on missing tables | Task 5 tests |
| `generate_structural_findings` imports shared module | Task 6 |
| New synthesis signature (`delivery_context` first arg) | Task 6 |
| `_SYNTHESIS_SYSTEM` rewritten phase-aware | Task 6 |
| Auto-findings preserved for Findings tab | Task 6 (findings still run, not removed) |
| `program_ops_brief` imports shared module | Task 7 |
| `_build_release_narration_ctx` from delivery context | Task 7 |
| `assemble_program_digest` preserved for supplementary signals | Task 7 |
| Tests for `delivery_context.py` | Tasks 1-5 |
| Tests for `generate_structural_findings` new input | Task 6 |
| Integration smoke tests | Task 8 |

**Placeholder scan:** No TBD, TODO, or "similar to Task N" in any step. All code blocks are complete.

**Type consistency:** `build_delivery_context` returns `dict[str, dict]`. Task 6 consumes it as `delivery_context: dict`. Task 7 consumes it as `dc: dict`. `_build_release_narration_ctx(release: str, dc: dict, window: int) -> str` — consistent. `_blocking_consequences` returns `list[dict]` with key `"raid_key"` — Task 5 reads `bc["raid_key"]` — consistent.
