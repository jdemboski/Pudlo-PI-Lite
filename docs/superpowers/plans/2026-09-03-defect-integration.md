# Defect Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Surface defect health (readiness gate + velocity trend, phase-stratified by SIT/UAT/Prod) on the Releases page cards, release detail drill-down, and Delivery Intelligence page.

**Architecture:** Three new FastAPI endpoints in `platform_server.py` expose per-release defect lists, weekly burn-down trends, and a multi-release trend summary. `generate_structural_findings.py` gains a pre-connection helper that enriches the AI synthesis prompt with defect context. Four frontend changes in `app.html` wire the data into cards, a new Defects tab, a KPI banner, and a DI trend panel.

**Tech Stack:** Python 3.x, FastAPI, SQLite (`sqlite3`), Chart.js 4.4.4, vanilla JS, OKLCH CSS tokens (DM Sans typography).

**Spec:** `docs/superpowers/specs/2026-09-03-defect-integration-design.md`

## Global Constraints

- All SQLite helpers follow the `_db_conn(root)` pattern: `conn.row_factory = sqlite3.Row`, `dict(r)` for serialization, `except Exception: return <empty>`, `finally: conn.close()`.
- `client = 'SW'`, `account = 'BIOS'` hardcoded (same as existing endpoints).
- Phase labels normalize to exactly one of: `Prod`, `UAT`, `SIT`, `Unknown`.
- Trend direction thresholds: delta `< -1` → `"improving"`, `> 1` → `"worsening"`, else `"stable"`. Delta = week[-1].open_total − week[-3].open_total (requires ≥ 3 weeks of data; default `"stable"` if fewer).
- Late-breaking threshold: `age_days <= 7`.
- CSS uses `--pi-*` tokens and OKLCH colors. DM Sans font. Never hard-code hex colors.
- Chart.js: always `destroy()` before recreating. Store instance in `state.charts.<key>`.
- Tests live in `Reporting/tests/platform_server/test_defect_endpoints.py`. Pattern mirrors `test_raid_hygiene_endpoint.py`: `_make_root()`, `_get_client(root)`, `_db_path()`, `_connect()`, `shutil.rmtree` in `finally`.

---

### Task 1: Backend helpers + endpoint 3a (`GET /api/data/release-defects`)

**Files:**
- Modify: `Reporting/platform_server.py` — add `_normalize_phase()` and `_load_release_defects()` near the other `_load_release_*` helpers (~line 584), add route near the other `/api/data/release-*` routes (~line 4428)
- Create: `Reporting/tests/platform_server/test_defect_endpoints.py`

**Interfaces:**
- Produces: `_normalize_phase(env: str | None) -> str`, `_load_release_defects(root: Path, release: str) -> dict` returning `{"defects": [...], "summary": {...}}`

---

- [ ] **Step 1: Create the test file with fixtures and test `_normalize_phase`**

```python
# Reporting/tests/platform_server/test_defect_endpoints.py
"""Tests for defect integration endpoints added to platform_server.py:
    GET /api/data/release-defects
    GET /api/data/release-defect-trend
    GET /api/data/defect-trend-summary
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPORTING = Path(__file__).resolve().parent.parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

from fastapi.testclient import TestClient  # noqa: E402
import platform_server as ps              # noqa: E402

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_DDL = """
CREATE TABLE IF NOT EXISTS issue_current (
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    issue_type TEXT, status TEXT, summary TEXT, assignee TEXT,
    resolved_at TEXT, route_bucket TEXT,
    active_flag INTEGER NOT NULL DEFAULT 1,
    extras_json TEXT NOT NULL DEFAULT '{}',
    row_hash TEXT NOT NULL DEFAULT '', last_seen_batch_id INTEGER NOT NULL DEFAULT 1,
    priority TEXT,
    PRIMARY KEY (client, account, issue_key)
);
CREATE TABLE IF NOT EXISTS issue_fix_version (
    ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    issue_type TEXT, route_bucket TEXT, status TEXT, status_class TEXT,
    priority TEXT, fix_version_name TEXT NOT NULL,
    fix_version_count INTEGER NOT NULL DEFAULT 1,
    is_multi_release INTEGER NOT NULL DEFAULT 0,
    refreshed_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00',
    UNIQUE (client, account, issue_key, fix_version_name)
);
CREATE TABLE IF NOT EXISTS release_mapping (
    ipp_release TEXT PRIMARY KEY, jira_fix_version TEXT,
    match_type TEXT NOT NULL DEFAULT 'auto',
    notes TEXT, rule_applied TEXT,
    first_seen_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00',
    last_verified_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00'
);
CREATE TABLE IF NOT EXISTS issue_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    batch_id INTEGER NOT NULL DEFAULT 1,
    valid_from_utc TEXT NOT NULL, valid_to_utc TEXT,
    is_current INTEGER NOT NULL DEFAULT 1,
    active_flag INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}'
);
"""


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _db_path(root: Path) -> Path:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "reporting.db"


def _connect(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(_db_path(root)))


def _seed(root: Path) -> None:
    conn = _connect(root)
    conn.executescript(_DDL)
    conn.commit()
    conn.close()


def _get_client(root: Path) -> TestClient:
    return TestClient(ps.create_app(root), raise_server_exceptions=True)


def _insert_defect(root, *, issue_key, priority="Medium", status="In Progress",
                   status_class="active", summary="A bug", assignee="Dev A",
                   active_flag=1, resolved_at=None, environment=None,
                   is_multi_release=0, fix_version="2026.Aug",
                   first_seen_utc="2026-08-01T00:00:00"):
    """Insert a defect into issue_current + issue_fix_version + issue_history."""
    conn = _connect(root)
    extras = json.dumps({"jira_field::Environments": environment} if environment else {})
    conn.execute(
        "INSERT OR REPLACE INTO issue_current "
        "(client, account, issue_key, issue_type, status, summary, assignee, "
        "resolved_at, route_bucket, active_flag, extras_json, priority) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "Bug", status, summary, assignee,
         resolved_at, "defect", active_flag, extras, priority),
    )
    conn.execute(
        "INSERT OR REPLACE INTO issue_fix_version "
        "(client, account, issue_key, issue_type, route_bucket, status, status_class, "
        "priority, fix_version_name, is_multi_release) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "Bug", "defect", status, status_class,
         priority, fix_version, is_multi_release),
    )
    conn.execute(
        "INSERT INTO issue_history "
        "(client, account, issue_key, valid_from_utc, active_flag) VALUES (?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, first_seen_utc, active_flag),
    )
    conn.commit()
    conn.close()


def _insert_mapping(root, ipp_release="August 2026", jira_fv="2026.Aug"):
    conn = _connect(root)
    conn.execute(
        "INSERT OR REPLACE INTO release_mapping (ipp_release, jira_fix_version) VALUES (?,?)",
        (ipp_release, jira_fv),
    )
    conn.commit()
    conn.close()


# ── _normalize_phase unit tests ───────────────────────────────────────────────

class TestNormalizePhase:

    def test_production_variants_map_to_prod(self):
        assert ps._normalize_phase("Production") == "Prod"
        assert ps._normalize_phase("Prod") == "Prod"
        assert ps._normalize_phase("PROD") == "Prod"

    def test_uat_maps_to_uat(self):
        assert ps._normalize_phase("UAT") == "UAT"
        assert ps._normalize_phase("uat") == "UAT"

    def test_sit_maps_to_sit(self):
        assert ps._normalize_phase("SIT") == "SIT"
        assert ps._normalize_phase("sit") == "SIT"

    def test_unknown_values_map_to_unknown(self):
        assert ps._normalize_phase(None) == "Unknown"
        assert ps._normalize_phase("") == "Unknown"
        assert ps._normalize_phase("Dev") == "Unknown"
```

- [ ] **Step 2: Run the test file to confirm it fails (function not yet defined)**

```
cd Reporting && python -m pytest tests/platform_server/test_defect_endpoints.py::TestNormalizePhase -v
```

Expected: `AttributeError: module 'platform_server' has no attribute '_normalize_phase'`

- [ ] **Step 3: Add `_normalize_phase` to `platform_server.py`**

Place near the other `_load_release_*` helpers (around line 584). Add the function before `_load_release_raid`:

```python
_PHASE_PROD = {"production", "prod"}
_PHASE_UAT  = {"uat", "user acceptance testing"}
_PHASE_SIT  = {"sit", "system integration testing"}

def _normalize_phase(env: "str | None") -> str:
    if not env:
        return "Unknown"
    v = env.strip().lower()
    if v in _PHASE_PROD:
        return "Prod"
    if v in _PHASE_UAT:
        return "UAT"
    if v in _PHASE_SIT:
        return "SIT"
    return "Unknown"
```

- [ ] **Step 4: Run test to confirm phase tests pass**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestNormalizePhase -v
```

Expected: 4 PASSED

- [ ] **Step 5: Add `TestReleaseDefectsEndpoint` tests to the test file**

```python
class TestReleaseDefectsEndpoint:

    def test_returns_empty_when_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["defects"] == []
            assert body["summary"]["open"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_phase_label_derived_from_environment_field(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="UAT", priority="High")
            _insert_defect(root, issue_key="BUG-2", environment=None, priority="Medium")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            body = resp.json()
            by_key = {d["issue_key"]: d for d in body["defects"]}
            assert by_key["BUG-1"]["phase_label"] == "UAT"
            assert by_key["BUG-2"]["phase_label"] == "Unknown"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_by_phase_counts_open_only(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="SIT", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", environment="UAT", active_flag=1)
            _insert_defect(root, issue_key="BUG-3", environment="UAT", active_flag=0,
                           status_class="done", resolved_at="2026-08-20")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            body = resp.json()
            assert body["summary"]["by_phase"]["SIT"] == 1
            assert body["summary"]["by_phase"]["UAT"] == 1  # BUG-3 resolved, not counted
            assert body["summary"]["open"] == 2
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_critical_counts_and_exit_proximity(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", priority="Critical", active_flag=1,
                           status_class="active")
            _insert_defect(root, issue_key="BUG-2", priority="Critical", active_flag=0,
                           status_class="done", resolved_at="2026-08-20")
            _insert_defect(root, issue_key="BUG-3", priority="High", active_flag=1,
                           status_class="active")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            s = resp.json()["summary"]
            assert s["criticals_total"] == 2   # BUG-1 + BUG-2
            assert s["critical_open"] == 1     # BUG-1 only (BUG-2 resolved)
            assert s["criticals_resolved"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_late_breaking_flagged_within_7_days(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            today = datetime.now(timezone.utc)
            recent = (today - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
            old = (today - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
            _insert_defect(root, issue_key="BUG-1", first_seen_utc=recent, active_flag=1)
            _insert_defect(root, issue_key="BUG-2", first_seen_utc=old, active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            s = resp.json()["summary"]
            assert s["late_breaking"] == 1
            bugs = {d["issue_key"]: d for d in resp.json()["defects"]}
            assert bugs["BUG-1"]["age_days"] <= 7
            assert bugs["BUG-2"]["age_days"] > 7
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_multi_release_flagged_in_summary(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", is_multi_release=1, active_flag=1)
            _insert_defect(root, issue_key="BUG-2", is_multi_release=0, active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            assert resp.json()["summary"]["multi_release"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_sort_order_prod_then_uat_then_sit_then_priority(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-SIT", environment="SIT", priority="Critical", active_flag=1)
            _insert_defect(root, issue_key="BUG-UAT", environment="UAT", priority="High", active_flag=1)
            _insert_defect(root, issue_key="BUG-PROD", environment="Prod", priority="Medium", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            keys = [d["issue_key"] for d in resp.json()["defects"] if d["status_class"] != "done"]
            assert keys.index("BUG-PROD") < keys.index("BUG-UAT")
            assert keys.index("BUG-UAT") < keys.index("BUG-SIT")
        finally:
            shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 6: Run to confirm these tests fail**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestReleaseDefectsEndpoint -v
```

Expected: `404 Not Found` or `AttributeError` — endpoint does not exist yet.

- [ ] **Step 7: Implement `_load_release_defects` in `platform_server.py`**

Add immediately before `_load_release_raid` (around line 584):

```python
def _load_release_defects(root: Path, release: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"defects": [], "summary": {
            "total": 0, "open": 0, "critical_open": 0,
            "by_phase": {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0},
            "multi_release": 0, "late_breaking": 0,
            "oldest_critical_key": None, "oldest_critical_age_days": None,
            "criticals_resolved": 0, "criticals_total": 0,
        }}
    try:
        rows = conn.execute("""
            SELECT
                ic.issue_key, ic.priority, ic.status, ifv.status_class,
                ic.summary, ic.assignee, ic.resolved_at, ifv.is_multi_release,
                json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
                MIN(ih.valid_from_utc) AS first_seen_utc
            FROM issue_current ic
            JOIN issue_fix_version ifv
                ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN issue_history ih
                ON ih.issue_key = ic.issue_key
                AND ih.client = ic.client AND ih.account = ic.account
            WHERE rm.ipp_release = ?
              AND ifv.route_bucket = 'defect'
            GROUP BY ic.issue_key
            ORDER BY
                CASE UPPER(COALESCE(json_extract(ic.extras_json,
                        '$."jira_field::Environments"'), ''))
                    WHEN 'PRODUCTION' THEN 1 WHEN 'PROD' THEN 1
                    WHEN 'UAT'        THEN 2
                    WHEN 'SIT'        THEN 3
                    ELSE 4
                END,
                CASE UPPER(COALESCE(ic.priority, ''))
                    WHEN 'CRITICAL' THEN 1 WHEN 'BLOCKER' THEN 1 WHEN 'HIGHEST' THEN 1
                    WHEN 'HIGH'     THEN 2
                    WHEN 'MEDIUM'   THEN 3
                    ELSE 4
                END,
                ic.status
        """, [release]).fetchall()
    except Exception:
        return {"defects": [], "summary": {
            "total": 0, "open": 0, "critical_open": 0,
            "by_phase": {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0},
            "multi_release": 0, "late_breaking": 0,
            "oldest_critical_key": None, "oldest_critical_age_days": None,
            "criticals_resolved": 0, "criticals_total": 0,
        }}
    finally:
        conn.close()

    today = datetime.utcnow()
    _CRITICAL_PRIORITIES = {"critical", "blocker", "highest"}
    _OPEN_CLASSES = {"active", "backlog"}

    defects = []
    for r in rows:
        d = dict(r)
        phase_label = _normalize_phase(d.get("environment"))
        first_seen = d.get("first_seen_utc")
        age_days = None
        if first_seen:
            try:
                fs = datetime.fromisoformat(first_seen[:19])
                age_days = (today - fs).days
            except ValueError:
                pass
        d["phase_label"] = phase_label
        d["age_days"] = age_days
        defects.append(d)

    # Summary computation in Python (no second query)
    open_defects = [d for d in defects if d.get("status_class") in _OPEN_CLASSES]
    criticals = [d for d in defects if (d.get("priority") or "").lower() in _CRITICAL_PRIORITIES]
    critical_open = [d for d in criticals if d.get("status_class") in _OPEN_CLASSES]

    by_phase: dict[str, int] = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
    for d in open_defects:
        by_phase[d["phase_label"]] = by_phase.get(d["phase_label"], 0) + 1

    late_breaking = sum(
        1 for d in open_defects if d.get("age_days") is not None and d["age_days"] <= 7
    )
    oldest_crit = sorted(critical_open, key=lambda d: d.get("first_seen_utc") or "")
    oldest = oldest_crit[0] if oldest_crit else None

    summary = {
        "total": len(defects),
        "open": len(open_defects),
        "critical_open": len(critical_open),
        "by_phase": by_phase,
        "multi_release": sum(1 for d in defects if d.get("is_multi_release")),
        "late_breaking": late_breaking,
        "oldest_critical_key": oldest["issue_key"] if oldest else None,
        "oldest_critical_age_days": oldest.get("age_days") if oldest else None,
        "criticals_resolved": len(criticals) - len(critical_open),
        "criticals_total": len(criticals),
    }
    return {"defects": defects, "summary": summary}
```

Also add `from datetime import datetime` to the imports block at the top of `platform_server.py` if not already present.

- [ ] **Step 8: Register the FastAPI route**

Find the block of routes near `@app.get("/api/data/release-raid")` (~line 4424) and add after it:

```python
# ── /api/data/release-defects ────────────────────────────────────────────────

@app.get("/api/data/release-defects")
async def api_data_release_defects(release: str):
    return _load_release_defects(root, release)
```

- [ ] **Step 9: Run all tests for Task 1**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestNormalizePhase tests/platform_server/test_defect_endpoints.py::TestReleaseDefectsEndpoint -v
```

Expected: all PASSED

- [ ] **Step 10: Commit**

```
git add Reporting/platform_server.py Reporting/tests/platform_server/test_defect_endpoints.py
git commit -m "feat(defects): add release-defects endpoint with phase normalization and summary"
```

---

### Task 2: Trend helpers + endpoint 3b (`GET /api/data/release-defect-trend`)

**Files:**
- Modify: `Reporting/platform_server.py` — add `_week_ends()`, `_compute_trend_direction()`, `_load_release_defect_trend()`; add route
- Modify: `Reporting/tests/platform_server/test_defect_endpoints.py` — add `TestComputeTrendDirection` and `TestReleaseDefectTrendEndpoint`

**Interfaces:**
- Consumes: `_normalize_phase()` from Task 1
- Produces: `_week_ends(n: int = 8) -> list[str]`, `_compute_trend_direction(totals: list[int]) -> tuple[str, int]`, `_load_release_defect_trend(root: Path, release: str) -> dict` returning `{"weeks": [...], "trend_direction": str, "trend_delta": int}`

---

- [ ] **Step 1: Add `TestComputeTrendDirection` tests to the test file**

```python
class TestComputeTrendDirection:

    def test_improving_when_delta_less_than_neg_1(self):
        # week[-1]=10, week[-3]=14, delta=-4 → improving
        direction, delta = ps._compute_trend_direction([14, 13, 12, 10])
        assert direction == "improving"
        assert delta == -4

    def test_worsening_when_delta_greater_than_1(self):
        # week[-1]=18, week[-3]=14, delta=+4 → worsening
        direction, delta = ps._compute_trend_direction([14, 15, 16, 18])
        assert direction == "worsening"
        assert delta == 4

    def test_stable_when_delta_within_range(self):
        direction, delta = ps._compute_trend_direction([10, 10, 10, 11])
        assert direction == "stable"
        assert delta == 1

    def test_stable_when_fewer_than_3_weeks(self):
        direction, delta = ps._compute_trend_direction([10, 12])
        assert direction == "stable"
        assert delta == 0

    def test_empty_list_returns_stable(self):
        direction, delta = ps._compute_trend_direction([])
        assert direction == "stable"
        assert delta == 0
```

- [ ] **Step 2: Run to confirm fail**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestComputeTrendDirection -v
```

Expected: `AttributeError: module 'platform_server' has no attribute '_compute_trend_direction'`

- [ ] **Step 3: Add `_week_ends` and `_compute_trend_direction` to `platform_server.py`**

Add immediately before `_normalize_phase`:

```python
def _week_ends(n: int = 8) -> list[str]:
    """Return n past ISO week-end timestamps (Sunday 23:59:59 UTC), ascending."""
    today = datetime.utcnow()
    days_since_sunday = (today.weekday() + 1) % 7
    last_sunday = today - timedelta(days=days_since_sunday)
    result = []
    for i in range(n - 1, -1, -1):
        w = last_sunday - timedelta(weeks=i)
        result.append(w.strftime("%Y-%m-%dT23:59:59"))
    return result


def _compute_trend_direction(totals: "list[int]") -> "tuple[str, int]":
    """Compare last week's open count to three weeks prior.
    Returns (direction, delta). Requires >= 3 data points.
    """
    if len(totals) < 3:
        return "stable", 0
    delta = totals[-1] - totals[-3]
    if delta < -1:
        return "improving", delta
    if delta > 1:
        return "worsening", delta
    return "stable", delta
```

Also add `from datetime import datetime, timedelta` if `timedelta` not already imported.

- [ ] **Step 4: Run trend direction tests**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestComputeTrendDirection -v
```

Expected: 5 PASSED

- [ ] **Step 5: Add `TestReleaseDefectTrendEndpoint` tests to the test file**

```python
class TestReleaseDefectTrendEndpoint:

    def test_returns_empty_weeks_when_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["weeks"] == []
            assert body["trend_direction"] == "stable"
            assert body["trend_delta"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_counts_open_defects_per_week_from_history(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="SIT",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", environment="UAT",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            body = resp.json()
            assert len(body["weeks"]) == 8
            # Most recent week should show both bugs as open
            last_week = body["weeks"][-1]
            assert last_week["open_total"] == 2
            assert "by_phase" in last_week
            assert last_week["by_phase"]["SIT"] == 1
            assert last_week["by_phase"]["UAT"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_trend_direction_reflects_improvement(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            today = datetime.now(timezone.utc)
            # Bug opened 7 weeks ago, closed 3 weeks ago — open_total drops over time
            bug1_open = (today - timedelta(weeks=7)).strftime("%Y-%m-%dT00:00:00")
            bug1_close = (today - timedelta(weeks=3)).strftime("%Y-%m-%dT00:00:00")
            conn = _connect(root)
            extras = json.dumps({})
            conn.execute(
                "INSERT OR REPLACE INTO issue_current "
                "(client, account, issue_key, issue_type, status, summary, assignee, "
                "route_bucket, active_flag, extras_json, priority) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", "Bug", "Done", "Old bug", "Dev",
                 "defect", 0, extras, "High"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO issue_fix_version "
                "(client, account, issue_key, route_bucket, status_class, "
                "fix_version_name, is_multi_release) VALUES (?,?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", "defect", "done", "2026.Aug", 0),
            )
            # Two history rows: active until bug1_close, then closed
            conn.execute(
                "INSERT INTO issue_history "
                "(client, account, issue_key, valid_from_utc, valid_to_utc, active_flag) "
                "VALUES (?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", bug1_open, bug1_close, 1),
            )
            conn.execute(
                "INSERT INTO issue_history "
                "(client, account, issue_key, valid_from_utc, active_flag) "
                "VALUES (?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", bug1_close, 0),
            )
            conn.commit()
            conn.close()

            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            body = resp.json()
            # Week 4+ ago should show open, recent weeks show 0 → improving
            assert body["trend_direction"] == "improving"
        finally:
            shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 6: Run to confirm fail**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestReleaseDefectTrendEndpoint -v
```

Expected: `404 Not Found`

- [ ] **Step 7: Implement `_load_release_defect_trend` in `platform_server.py`**

Add after `_load_release_defects`:

```python
def _load_release_defect_trend(root: Path, release: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"weeks": [], "trend_direction": "stable", "trend_delta": 0}
    try:
        weeks_data = []
        week_totals = []
        for week_end in _week_ends(8):
            try:
                rows = conn.execute("""
                    SELECT
                        json_extract(ic.extras_json,
                            '$."jira_field::Environments"') AS environment,
                        COUNT(*) AS open_count
                    FROM issue_history ih
                    JOIN issue_current ic
                        ON ic.issue_key = ih.issue_key
                        AND ic.client = ih.client AND ic.account = ih.account
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ih.issue_key
                        AND ifv.client = ih.client AND ifv.account = ih.account
                    JOIN release_mapping rm
                        ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE rm.ipp_release = ?
                      AND ifv.route_bucket = 'defect'
                      AND ih.valid_from_utc <= ?
                      AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                      AND ih.active_flag = 1
                    GROUP BY environment
                """, [release, week_end, week_end]).fetchall()
            except Exception:
                rows = []
            by_phase: dict[str, int] = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
            for r in rows:
                label = _normalize_phase(r["environment"])
                by_phase[label] = by_phase.get(label, 0) + r["open_count"]
            open_total = sum(by_phase.values())
            week_totals.append(open_total)
            # week_label: e.g. "Aug 3" from "2026-08-03T23:59:59"
            try:
                dt = datetime.fromisoformat(week_end[:10])
                week_label = dt.strftime("%b %-d") if hasattr(dt, "strftime") else week_end[:10]
            except Exception:
                week_label = week_end[:10]
            weeks_data.append({
                "week_label": week_label,
                "week_end_utc": week_end,
                "open_total": open_total,
                "by_phase": by_phase,
            })
        direction, delta = _compute_trend_direction(week_totals)
        return {"weeks": weeks_data, "trend_direction": direction, "trend_delta": delta}
    except Exception:
        return {"weeks": [], "trend_direction": "stable", "trend_delta": 0}
    finally:
        conn.close()
```

Note: `%-d` is Linux-only. For Windows compatibility use `%d` and strip the leading zero in Python: `dt.strftime("%b %d").replace(" 0", " ").strip()`. Or just use `%b %d` and accept zero-padded days.

- [ ] **Step 8: Register route in `platform_server.py`**

After the `release-defects` route:

```python
# ── /api/data/release-defect-trend ───────────────────────────────────────────

@app.get("/api/data/release-defect-trend")
async def api_data_release_defect_trend(release: str):
    return _load_release_defect_trend(root, release)
```

- [ ] **Step 9: Run all Task 2 tests**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestComputeTrendDirection tests/platform_server/test_defect_endpoints.py::TestReleaseDefectTrendEndpoint -v
```

Expected: all PASSED

- [ ] **Step 10: Commit**

```
git add Reporting/platform_server.py Reporting/tests/platform_server/test_defect_endpoints.py
git commit -m "feat(defects): add release-defect-trend endpoint with weekly burn-down"
```

---

### Task 3: Endpoint 3c (`GET /api/data/defect-trend-summary`)

**Files:**
- Modify: `Reporting/platform_server.py` — add `_load_defect_trend_summary()`; add route
- Modify: `Reporting/tests/platform_server/test_defect_endpoints.py` — add `TestDefectTrendSummaryEndpoint`

**Interfaces:**
- Consumes: `_week_ends()`, `_compute_trend_direction()`, `_normalize_phase()` from Tasks 1–2
- Produces: `_load_defect_trend_summary(root: Path, releases_csv: str) -> dict` returning `{"aggregate_weeks": [...], "trend_direction": str, "per_release": [...]}`

---

- [ ] **Step 1: Add `TestDefectTrendSummaryEndpoint` tests**

```python
class TestDefectTrendSummaryEndpoint:

    def test_returns_empty_on_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["aggregate_weeks"] == []
            assert body["per_release"] == []
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_aggregates_open_counts_across_releases(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root, "August 2026", "2026.Aug")
            _insert_mapping(root, "November 2026", "2026.Nov")
            _insert_defect(root, issue_key="BUG-1", fix_version="2026.Aug",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", fix_version="2026.Nov",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026,November 2026"})
            body = resp.json()
            assert len(body["aggregate_weeks"]) == 8
            last = body["aggregate_weeks"][-1]
            assert last["open_total"] == 2  # one bug per release
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_per_release_summary_rows_present(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root, "August 2026", "2026.Aug")
            _insert_defect(root, issue_key="BUG-1", fix_version="2026.Aug",
                           priority="Critical", active_flag=1,
                           first_seen_utc="2026-07-01T00:00:00")
            _insert_defect(root, issue_key="BUG-2", fix_version="2026.Aug",
                           active_flag=0, status_class="done",
                           resolved_at="2026-08-20",
                           first_seen_utc="2026-07-01T00:00:00")

            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026"})
            body = resp.json()
            assert len(body["per_release"]) == 1
            pr = body["per_release"][0]
            assert pr["release"] == "August 2026"
            assert pr["bugs_open"] == 1
            assert pr["bugs_critical_open"] == 1
            assert pr["criticals_total"] == 1
            assert pr["criticals_resolved"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run to confirm fail**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestDefectTrendSummaryEndpoint -v
```

Expected: `404 Not Found`

- [ ] **Step 3: Implement `_load_defect_trend_summary` in `platform_server.py`**

Add after `_load_release_defect_trend`:

```python
_CRITICAL_PRIORITIES_SET = {"critical", "blocker", "highest"}
_OPEN_STATUS_CLASSES = {"active", "backlog"}


def _load_defect_trend_summary(root: Path, releases_csv: str) -> dict:
    releases = [r.strip() for r in releases_csv.split(",") if r.strip()]
    if not releases:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    conn = _db_conn(root)
    if not conn:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    try:
        placeholders = ",".join("?" for _ in releases)

        # ── Weekly aggregate series ───────────────────────────────────────────
        aggregate_weeks = []
        aggregate_totals = []
        for week_end in _week_ends(8):
            try:
                rows = conn.execute(f"""
                    SELECT
                        json_extract(ic.extras_json,
                            '$."jira_field::Environments"') AS environment,
                        COUNT(*) AS open_count
                    FROM issue_history ih
                    JOIN issue_current ic
                        ON ic.issue_key = ih.issue_key
                        AND ic.client = ih.client AND ic.account = ih.account
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ih.issue_key
                        AND ifv.client = ih.client AND ifv.account = ih.account
                    JOIN release_mapping rm
                        ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE rm.ipp_release IN ({placeholders})
                      AND ifv.route_bucket = 'defect'
                      AND ih.valid_from_utc <= ?
                      AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                      AND ih.active_flag = 1
                    GROUP BY environment
                """, releases + [week_end, week_end]).fetchall()
            except Exception:
                rows = []
            by_phase: dict[str, int] = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
            for r in rows:
                label = _normalize_phase(r["environment"])
                by_phase[label] = by_phase.get(label, 0) + r["open_count"]
            open_total = sum(by_phase.values())
            aggregate_totals.append(open_total)
            try:
                dt = datetime.fromisoformat(week_end[:10])
                week_label = dt.strftime("%b %d").replace(" 0", " ").strip()
            except Exception:
                week_label = week_end[:10]
            aggregate_weeks.append({
                "week_label": week_label,
                "open_total": open_total,
                "by_phase": by_phase,
            })

        # ── Per-release summary rows ──────────────────────────────────────────
        per_release = []
        today = datetime.utcnow()
        for rel in releases:
            try:
                rows = conn.execute("""
                    SELECT
                        ic.issue_key, ic.priority, ifv.status_class,
                        ifv.is_multi_release,
                        MIN(ih.valid_from_utc) AS first_seen_utc
                    FROM issue_current ic
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ic.issue_key
                        AND ifv.client = ic.client AND ifv.account = ic.account
                    JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                    LEFT JOIN issue_history ih
                        ON ih.issue_key = ic.issue_key
                        AND ih.client = ic.client AND ih.account = ic.account
                    WHERE rm.ipp_release = ?
                      AND ifv.route_bucket = 'defect'
                    GROUP BY ic.issue_key
                """, [rel]).fetchall()
            except Exception:
                rows = []

            all_defects = [dict(r) for r in rows]
            open_d = [d for d in all_defects if d.get("status_class") in _OPEN_STATUS_CLASSES]
            criticals = [d for d in all_defects
                         if (d.get("priority") or "").lower() in _CRITICAL_PRIORITIES_SET]
            crit_open = [d for d in criticals if d.get("status_class") in _OPEN_STATUS_CLASSES]
            late_b = 0
            oldest_age = None
            oldest_key = None
            for d in crit_open:
                fs = d.get("first_seen_utc")
                if fs:
                    try:
                        age = (today - datetime.fromisoformat(fs[:19])).days
                        if oldest_age is None or age > oldest_age:
                            oldest_age = age
                            oldest_key = d["issue_key"]
                    except ValueError:
                        pass
            for d in open_d:
                fs = d.get("first_seen_utc")
                if fs:
                    try:
                        if (today - datetime.fromisoformat(fs[:19])).days <= 7:
                            late_b += 1
                    except ValueError:
                        pass

            # Trend: run single-release trend query using last 4 snapshots
            rel_totals = []
            for week_end in _week_ends(4):
                try:
                    cnt = conn.execute("""
                        SELECT COUNT(*) FROM issue_history ih
                        JOIN issue_fix_version ifv
                            ON ifv.issue_key = ih.issue_key
                            AND ifv.client = ih.client AND ifv.account = ih.account
                        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                        WHERE rm.ipp_release = ?
                          AND ifv.route_bucket = 'defect'
                          AND ih.valid_from_utc <= ?
                          AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                          AND ih.active_flag = 1
                    """, [rel, week_end, week_end]).fetchone()[0]
                    rel_totals.append(cnt)
                except Exception:
                    rel_totals.append(0)
            trend_dir, _ = _compute_trend_direction(rel_totals)

            per_release.append({
                "release": rel,
                "bugs_open": len(open_d),
                "bugs_critical_open": len(crit_open),
                "trend_direction": trend_dir,
                "multi_release": sum(1 for d in all_defects if d.get("is_multi_release")),
                "late_breaking": late_b,
                "oldest_critical_age_days": oldest_age,
                "oldest_critical_key": oldest_key,
                "criticals_resolved": len(criticals) - len(crit_open),
                "criticals_total": len(criticals),
            })

        direction, delta = _compute_trend_direction(aggregate_totals)
        return {
            "aggregate_weeks": aggregate_weeks,
            "trend_direction": direction,
            "per_release": per_release,
        }
    except Exception:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    finally:
        conn.close()
```

- [ ] **Step 4: Register route**

After the `release-defect-trend` route:

```python
# ── /api/data/defect-trend-summary ───────────────────────────────────────────

@app.get("/api/data/defect-trend-summary")
async def api_data_defect_trend_summary(releases: str):
    return _load_defect_trend_summary(root, releases)
```

- [ ] **Step 5: Run all Task 3 tests**

```
python -m pytest tests/platform_server/test_defect_endpoints.py::TestDefectTrendSummaryEndpoint -v
```

Expected: all PASSED

- [ ] **Step 6: Run full test suite to confirm no regressions**

```
python -m pytest tests/platform_server/ -v
```

Expected: all PASSED (including existing endpoint tests)

- [ ] **Step 7: Commit**

```
git add Reporting/platform_server.py Reporting/tests/platform_server/test_defect_endpoints.py
git commit -m "feat(defects): add defect-trend-summary endpoint for Delivery Intelligence panel"
```

---

### Task 4: `generate_structural_findings.py` — defect trend context in AI synthesis

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py` — add `_defect_trend_context()` helper; call it before `conn.close()`; add fields to `release_picture` entries
- Create: `Reporting/tests/exec_report/test_defect_context.py`

**Interfaces:**
- Produces: `_defect_trend_context(conn: sqlite3.Connection, releases: list[str]) -> dict[str, dict]` — keyed by `ipp_release`, values are `{bugs_open, late_breaking_count, trend_direction, oldest_critical_age_days}`

---

- [ ] **Step 1: Create the test file**

```python
# Reporting/tests/exec_report/test_defect_context.py
"""Tests for _defect_trend_context() added to generate_structural_findings.py."""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPORTING = Path(__file__).resolve().parent.parent.parent
_GSF_PATH = _REPORTING / "exec_report" / "scripts" / "generate_structural_findings.py"

# Import the target module by path to avoid package ambiguity
import importlib.util
spec = importlib.util.spec_from_file_location("gsf", str(_GSF_PATH))
gsf = importlib.util.load_from_spec(spec)
spec.loader.exec_module(gsf)

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_DDL = """
CREATE TABLE IF NOT EXISTS issue_current (
    client TEXT, account TEXT, issue_key TEXT PRIMARY KEY,
    priority TEXT, status TEXT, route_bucket TEXT,
    active_flag INTEGER DEFAULT 1,
    extras_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS issue_fix_version (
    ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT, account TEXT, issue_key TEXT,
    route_bucket TEXT, status_class TEXT,
    fix_version_name TEXT, is_multi_release INTEGER DEFAULT 0,
    refreshed_utc TEXT DEFAULT '2026-01-01T00:00:00'
);
CREATE TABLE IF NOT EXISTS release_mapping (
    ipp_release TEXT PRIMARY KEY, jira_fix_version TEXT
);
CREATE TABLE IF NOT EXISTS issue_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT, account TEXT, issue_key TEXT,
    valid_from_utc TEXT, valid_to_utc TEXT,
    active_flag INTEGER DEFAULT 1,
    row_hash TEXT DEFAULT '', batch_id INTEGER DEFAULT 1,
    is_current INTEGER DEFAULT 1, payload_json TEXT DEFAULT '{}'
);
"""


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_DDL)
    return conn


def _insert(conn, issue_key, priority="Medium", status_class="active",
            active_flag=1, fix_version="2026.Aug",
            first_seen_utc="2026-07-01T00:00:00"):
    extras = json.dumps({})
    conn.execute(
        "INSERT OR REPLACE INTO issue_current "
        "(client, account, issue_key, priority, route_bucket, active_flag, extras_json) "
        "VALUES (?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, priority, "defect", active_flag, extras),
    )
    conn.execute(
        "INSERT OR REPLACE INTO issue_fix_version "
        "(client, account, issue_key, route_bucket, status_class, fix_version_name) "
        "VALUES (?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "defect", status_class, fix_version),
    )
    conn.execute(
        "INSERT INTO issue_history "
        "(client, account, issue_key, valid_from_utc, active_flag) VALUES (?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, first_seen_utc, active_flag),
    )
    conn.commit()


def _insert_mapping(conn, ipp="August 2026", jira_fv="2026.Aug"):
    conn.execute("INSERT OR REPLACE INTO release_mapping VALUES (?,?)", (ipp, jira_fv))
    conn.commit()


class TestDefectTrendContext:

    def test_returns_empty_dict_for_release_with_no_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert "August 2026" in result
        r = result["August 2026"]
        assert r["bugs_open"] == 0
        assert r["late_breaking_count"] == 0
        assert r["trend_direction"] == "stable"

    def test_bugs_open_counts_active_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        _insert(conn, "BUG-1", active_flag=1, status_class="active")
        _insert(conn, "BUG-2", active_flag=0, status_class="done")
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert result["August 2026"]["bugs_open"] == 1

    def test_late_breaking_count_flags_recent_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        today = datetime.now(timezone.utc)
        recent = (today - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
        old = (today - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        _insert(conn, "BUG-NEW", active_flag=1, first_seen_utc=recent)
        _insert(conn, "BUG-OLD", active_flag=1, first_seen_utc=old)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert result["August 2026"]["late_breaking_count"] == 1

    def test_oldest_critical_age_computed_for_open_criticals(self):
        conn = _make_conn()
        _insert_mapping(conn)
        old_date = "2026-07-01T00:00:00"
        _insert(conn, "BUG-CRIT", priority="Critical", active_flag=1,
                status_class="active", first_seen_utc=old_date)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        age = result["August 2026"]["oldest_critical_age_days"]
        assert age is not None and age > 0
```

- [ ] **Step 2: Run to confirm fail**

```
python -m pytest tests/exec_report/test_defect_context.py -v
```

Expected: `AttributeError: module 'gsf' has no attribute '_defect_trend_context'`

- [ ] **Step 3: Add `_defect_trend_context` to `generate_structural_findings.py`**

Add a new helper function in the module, near the other `_*` data-fetching helpers (before the main `generate_structural_findings()` function). This function runs while the DB connection is still open:

```python
def _defect_trend_context(conn: sqlite3.Connection, releases: list) -> dict:
    """Return defect trend context keyed by ipp_release for AI prompt enrichment.

    Queries: bugs_open (current), late_breaking_count (first seen <= 7 days),
    trend_direction (14-day delta), oldest_critical_age_days.
    Runs while conn is open — call before conn.close().
    """
    result = {}
    today = datetime.utcnow()
    two_weeks_ago = (today - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    seven_days_ago = (today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    _CRIT = {"critical", "blocker", "highest"}
    _OPEN = {"active", "backlog"}

    for release in releases:
        try:
            # Current open count
            current_open = conn.execute("""
                SELECT COUNT(*) FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ifv.status_class IN ('active', 'backlog')
            """, [release]).fetchone()[0]

            # Two-week-ago snapshot from issue_history
            two_wk_open = conn.execute("""
                SELECT COUNT(*) FROM issue_history ih
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ih.issue_key
                    AND ifv.client = ih.client AND ifv.account = ih.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ih.valid_from_utc <= ?
                  AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                  AND ih.active_flag = 1
            """, [release, two_weeks_ago, two_weeks_ago]).fetchone()[0]

            delta = current_open - two_wk_open
            if delta < -1:
                trend = "improving"
            elif delta > 1:
                trend = "worsening"
            else:
                trend = "stable"

            # Late-breaking: open defects first seen within last 7 days
            late_breaking = conn.execute("""
                SELECT COUNT(*) FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                LEFT JOIN (
                    SELECT issue_key, client, account, MIN(valid_from_utc) AS first_seen
                    FROM issue_history GROUP BY client, account, issue_key
                ) fs ON fs.issue_key = ic.issue_key
                    AND fs.client = ic.client AND fs.account = ic.account
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ifv.status_class IN ('active', 'backlog')
                  AND COALESCE(fs.first_seen, '9999') >= ?
            """, [release, seven_days_ago]).fetchone()[0]

            # Oldest open critical
            crit_row = conn.execute("""
                SELECT ic.issue_key, MIN(ih.valid_from_utc) AS first_seen
                FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                LEFT JOIN issue_history ih
                    ON ih.issue_key = ic.issue_key
                    AND ih.client = ic.client AND ih.account = ic.account
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest')
                  AND ifv.status_class IN ('active','backlog')
                GROUP BY ic.issue_key
                ORDER BY first_seen ASC LIMIT 1
            """, [release]).fetchone()

            oldest_age = None
            if crit_row and crit_row["first_seen"]:
                try:
                    oldest_age = (today - datetime.fromisoformat(
                        crit_row["first_seen"][:19])).days
                except ValueError:
                    pass

        except Exception:
            current_open = 0
            trend = "stable"
            late_breaking = 0
            oldest_age = None

        result[release] = {
            "bugs_open": current_open,
            "late_breaking_count": late_breaking,
            "trend_direction": trend,
            "oldest_critical_age_days": oldest_age,
        }
    return result
```

Ensure `from datetime import datetime, timedelta` is imported at the top of `generate_structural_findings.py` (it almost certainly already is).

- [ ] **Step 4: Run tests**

```
python -m pytest tests/exec_report/test_defect_context.py -v
```

Expected: all PASSED

- [ ] **Step 5: Wire `_defect_trend_context` into the synthesis loop**

In `generate_structural_findings.py`, around line 1357–1363 (before `conn.close()`), add:

```python
    # existing lines:
    pressure_data = _pressure_by_release(conn, NEAR_TERM_RELEASES)
    qual_data = _qual_signals(conn, NEAR_TERM_RELEASES)
    near_done = _near_done_features(conn, NEAR_TERM_RELEASES)
    critical_items = _critical_open_issues(conn, NEAR_TERM_RELEASES)
    milestone_gates = _upcoming_milestone_gates(conn)
    defect_context = _defect_trend_context(conn, NEAR_TERM_RELEASES)  # ← add this line

    conn.close()
```

Then in the `release_picture.append({...})` block (lines 1377–1391), add the defect context fields:

```python
        d = defect_context.get(rel, {})
        release_picture.append({
            "release": rel,
            "features_done_pct": done_pct,
            "features_near_done_uat_sit": f.get("sit", 0) + f.get("uat", 0),
            "features_total": total,
            "stage_distribution": {
                "backlog": f.get("backlog", 0), "in_progress": f.get("in_progress", 0),
                "sit": f.get("sit", 0), "uat": f.get("uat", 0), "done": f.get("done", 0),
            },
            "plan_vs_delivery_signal": q.get("signal", "unknown"),
            "plan_completion_pct": q.get("ipp_completion_pct"),
            "milestones_at_risk": q.get("ipp_at_risk"),
            "critical_bugs_open": p.get("bugs_critical_open") or 0,
            "bugs_open": d.get("bugs_open", p.get("bugs_open") or 0),
            "bugs_multi_release": p.get("bugs_multi_release") or 0,
            "late_breaking_defect_count": d.get("late_breaking_count", 0),
            "defect_trend_direction": d.get("trend_direction", "stable"),
            "oldest_critical_defect_days": d.get("oldest_critical_age_days"),
            "change_requests_open": p.get("cr_open") or 0,
        })
```

- [ ] **Step 6: Run the full exec_report test suite**

```
python -m pytest tests/exec_report/ -v
```

Expected: all PASSED

- [ ] **Step 7: Commit**

```
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/tests/exec_report/test_defect_context.py
git commit -m "feat(defects): enrich AI synthesis prompt with defect trend context per release"
```

---

### Task 5: Frontend — release card defect chip (`app.html`)

**Files:**
- Modify: `Reporting/platform_server/app.html` — update `_renderReleaseCard()` to add defect chip

**Interfaces:**
- Consumes: `state.pressure` (already loaded) — `pressure.bugs_open`, `pressure.bugs_critical_open`

---

- [ ] **Step 1: Locate `_renderReleaseCard` and identify insertion point**

Find the function (around line 3855). Find this block which builds the risk chip:

```javascript
const raidN = pressure.raid_open || 0;
const crN   = pressure.cr_open   || 0;
const riskParts = [raidN && `${raidN} RAID`, crN && `${crN} CRs`].filter(Boolean);
const riskChip = riskParts.length
    ? `<span class="rel-risk-chip">${riskParts.join(' · ')}</span>` : '';
```

- [ ] **Step 2: Add defect chip HTML generation immediately after the risk chip block**

```javascript
// Defect chip — reads from pressure data already in state, no new fetch
const bugsOpen   = (pressure && pressure.bugs_open)          || 0;
const bugsCrit   = (pressure && pressure.bugs_critical_open) || 0;
let defectChip   = '';
if (bugsOpen > 0) {
    const bugLabel   = bugsCrit > 0
        ? `${bugsOpen} open · ${bugsCrit} critical`
        : `${bugsOpen} open`;
    const bugColor   = bugsCrit > 0
        ? 'var(--pi-amber, oklch(0.68 0.15 68))'
        : 'oklch(0.55 0.08 222)';
    defectChip = `<span class="rel-risk-chip"
        style="border-color:${bugColor};color:${bugColor}">🐛 ${bugLabel}</span>`;
}
```

- [ ] **Step 3: Add `defectChip` to the `.rel-verdict` render output**

Find the line that renders the verdict div (contains `${riskChip}`) and add `${defectChip}` adjacent to it:

```javascript
// Before (existing):
<div class="rel-verdict">...<div>${riskChip}</div></div>

// After:
<div class="rel-verdict">...<div>${riskChip}${defectChip}</div></div>
```

The exact line will depend on how the verdict div is structured. Look for the string `${riskChip}` in the template literal and append `${defectChip}` on the same line.

- [ ] **Step 4: Verify manually**

Start the platform server and open the Releases page:
```powershell
cd Reporting && python platform_server.py --root .
```
Open `http://localhost:8000` in a browser. Navigate to the Releases page. Verify:
- Releases with `bugs_open > 0` show a 🐛 chip
- Chip color is amber when `bugs_critical_open > 0`, neutral blue otherwise
- Releases with `bugs_open === 0` show no chip
- RAID/CR chip is unaffected

- [ ] **Step 5: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(defects): add defect chip to release cards"
```

---

### Task 6: Frontend — release detail Defects tab (`app.html`)

**Files:**
- Modify: `Reporting/platform_server/app.html`
  - Add `Defects` tab button to `showReleaseDetail()` tab bar
  - Add `rel-tab-defects` panel
  - Add `_loadDefectsTab(name)` function (fetches 3a + 3b in parallel)
  - Add `_renderDefectList(defects, summary)` function
  - Add `_renderDefectChart(weeks)` function (Chart.js line chart)
  - Add CSS for phase badges, carryover/late-breaking badges

---

- [ ] **Step 1: Add the Defects tab button**

In `showReleaseDetail()`, find the four existing `<button class="tab-btn"` elements and add a fifth:

```html
<button class="tab-btn" onclick="_relDetailTab('defects',this)">Defects (<span id="rel-defects-count">…</span>)</button>
```

- [ ] **Step 2: Add the `rel-tab-defects` panel div**

Find the four existing `<div id="rel-tab-*">` panel divs and add:

```html
<div id="rel-tab-defects" class="rel-tab-panel" style="display:none">
    <div class="rel-loading">Loading…</div>
</div>
```

- [ ] **Step 3: Add `_loadDefectsTab(name)` call to `showReleaseDetail()`**

In the block where the four `_load*Tab(name)` calls are made (~line 5125), add:

```javascript
_loadDefectsTab(name);
```

- [ ] **Step 4: Add CSS for defect-specific badges**

In the `<style>` block, add:

```css
.defect-phase-badge {
    display: inline-block; font-size: 10px; font-weight: 700;
    padding: 2px 6px; border-radius: 4px; letter-spacing: 0.04em;
    font-family: "DM Mono", monospace;
}
.phase-prod    { background: oklch(0.25 0.08 22 / 0.15); color: oklch(0.55 0.18 22); }
.phase-uat     { background: oklch(0.25 0.08 280 / 0.15); color: oklch(0.52 0.16 280); }
.phase-sit     { background: oklch(0.25 0.08 222 / 0.15); color: oklch(0.52 0.16 222); }
.phase-unknown { background: oklch(0.5 0 0 / 0.1); color: oklch(0.5 0 0); }
.defect-badge {
    display: inline-block; font-size: 10px; padding: 1px 5px;
    border-radius: 3px; margin-left: 4px; font-weight: 600;
}
.badge-carryover { background: oklch(0.68 0.12 68 / 0.15); color: oklch(0.55 0.15 68); }
.badge-new       { background: oklch(0.45 0.18 22 / 0.15); color: oklch(0.52 0.20 22); }
.defect-chart-wrap { height: 140px; margin-bottom: 16px; }
```

- [ ] **Step 5: Add `_loadDefectsTab`, `_renderDefectList`, `_renderDefectChart` functions**

Add these three functions in the `<script>` block, near the other `_load*Tab` functions:

```javascript
async function _loadDefectsTab(name) {
    const panel = document.getElementById('rel-tab-defects');
    if (!panel) return;
    panel.innerHTML = '<div class="rel-loading">Loading defects…</div>';
    try {
        const [defectData, trendData] = await Promise.all([
            get('/api/data/release-defects?release=' + encodeURIComponent(name)),
            get('/api/data/release-defect-trend?release=' + encodeURIComponent(name)),
        ]);
        // Update tab badge count
        const badge = document.getElementById('rel-defects-count');
        if (badge) badge.textContent = (defectData.summary && defectData.summary.open != null)
            ? defectData.summary.open : '…';

        const s = defectData.summary || {};
        const trendArrow = trendData.trend_direction === 'improving' ? '↓ improving'
            : trendData.trend_direction === 'worsening' ? '↑ worsening' : '→ stable';
        const trendColor = trendData.trend_direction === 'improving'
            ? 'var(--green, oklch(0.55 0.15 142))'
            : trendData.trend_direction === 'worsening'
            ? 'var(--red, oklch(0.52 0.20 22))'
            : 'oklch(0.5 0 0)';

        const exitText = s.criticals_total > 0
            ? `Exit: ${s.criticals_resolved ?? 0} of ${s.criticals_total} criticals resolved`
            : '';
        const statsBar = [
            s.open != null ? `${s.open} open` : null,
            s.critical_open ? `${s.critical_open} critical` : null,
            s.multi_release ? `${s.multi_release} carryover` : null,
            s.late_breaking ? `${s.late_breaking} late` : null,
        ].filter(Boolean).join('  ·  ');

        panel.innerHTML = `
            <div style="margin-bottom:8px">
                <div style="font-size:11px;font-weight:700;text-transform:uppercase;
                    letter-spacing:.08em;color:oklch(0.5 0 0);margin-bottom:6px">
                    Defect Burn-Down
                    <span style="float:right;color:${trendColor};font-weight:600;
                        text-transform:none;letter-spacing:0">${esc(trendArrow)}</span>
                </div>
                <div class="defect-chart-wrap">
                    <canvas id="defect-chart-${esc(name.replace(/\s+/g,'-'))}"></canvas>
                </div>
                <div style="font-size:10px;color:oklch(0.5 0 0);margin-bottom:4px">
                    <span style="color:oklch(0.52 0.16 222)">■</span> SIT &nbsp;
                    <span style="color:oklch(0.52 0.16 280)">■</span> UAT &nbsp;
                    <span style="color:oklch(0.55 0.18 22)">■</span> Prod
                </div>
            </div>
            <div style="font-size:12px;color:oklch(0.35 0 0);margin-bottom:4px">${esc(statsBar)}</div>
            ${exitText ? `<div style="font-size:11px;color:oklch(0.45 0 0);margin-bottom:12px">${esc(exitText)}</div>` : ''}
            ${_renderDefectList(defectData.defects || [])}
        `;
        _renderDefectChart(
            `defect-chart-${name.replace(/\s+/g,'-')}`,
            trendData.weeks || []
        );
    } catch (e) {
        panel.innerHTML = `<div class="rel-empty">Could not load defect data.</div>`;
    }
}

function _renderDefectList(defects) {
    if (!defects.length) return '<div class="rel-empty">No defects linked to this release.</div>';

    const phaseClass = { Prod: 'phase-prod', UAT: 'phase-uat', SIT: 'phase-sit', Unknown: 'phase-unknown' };
    const priorityDot = p => {
        const pl = (p || '').toLowerCase();
        if (['critical','blocker','highest'].includes(pl))
            return '<span style="color:oklch(0.52 0.20 22)">●</span>';
        if (pl === 'high')
            return '<span style="color:oklch(0.68 0.15 68)">●</span>';
        return '<span style="color:oklch(0.65 0 0)">●</span>';
    };

    const open   = defects.filter(d => d.status_class !== 'done');
    const closed = defects.filter(d => d.status_class === 'done');

    const rowHtml = d => {
        const phase = d.phase_label || 'Unknown';
        const carryover = d.is_multi_release
            ? '<span class="defect-badge badge-carryover">↩ carryover</span>' : '';
        const newBadge = (d.age_days != null && d.age_days <= 7 && d.status_class !== 'done')
            ? '<span class="defect-badge badge-new">new</span>' : '';
        const jiraBase = 'https://your-jira-instance.atlassian.net/browse/';
        return `<tr>
            <td style="white-space:nowrap">
                <a href="${jiraBase}${esc(d.issue_key)}" target="_blank"
                   style="color:var(--pi-accent);text-decoration:none;font-family:'DM Mono',monospace;
                   font-size:11px">${esc(d.issue_key)}</a>
            </td>
            <td><span class="defect-phase-badge ${phaseClass[phase] || 'phase-unknown'}">${esc(phase)}</span></td>
            <td style="white-space:nowrap">${priorityDot(d.priority)} ${esc(d.priority || '—')}</td>
            <td style="font-size:11px;color:oklch(0.5 0 0)">${esc(d.status || '—')}</td>
            <td style="font-size:12px;max-width:280px;overflow:hidden;text-overflow:ellipsis;
                white-space:nowrap" title="${esc(d.summary || '')}">${esc(d.summary || '—')}</td>
            <td style="font-size:11px;color:oklch(0.5 0 0);white-space:nowrap">
                ${esc(d.assignee || '—')}${carryover}${newBadge}
            </td>
        </tr>`;
    };

    const thead = `<thead><tr>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Key</th>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Phase</th>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Priority</th>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Status</th>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Summary</th>
        <th style="text-align:left;font-size:10px;font-weight:700;text-transform:uppercase;
            letter-spacing:.06em;padding:4px 8px;color:oklch(0.5 0 0)">Assignee</th>
    </tr></thead>`;

    const openRows  = open.map(rowHtml).join('');
    const closedSep = closed.length
        ? `<tr><td colspan="6" style="padding:6px 8px;font-size:10px;
            color:oklch(0.6 0 0);border-top:1px solid oklch(0.9 0 0)">
            ── Resolved (${closed.length}) ──────────────────────</td></tr>`
            + closed.map(rowHtml).join('')
        : '';

    return `<table style="width:100%;border-collapse:collapse;font-size:12px">
        ${thead}<tbody style="font-family:'DM Sans',sans-serif">
        ${openRows}${closedSep}
        </tbody></table>`;
}

function _renderDefectChart(canvasId, weeks) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || !weeks.length) return;
    const chartKey = 'defect_' + canvasId;
    if (state.charts[chartKey]) state.charts[chartKey].destroy();
    const labels   = weeks.map(w => w.week_label);
    const sitData  = weeks.map(w => (w.by_phase && w.by_phase.SIT)  || 0);
    const uatData  = weeks.map(w => (w.by_phase && w.by_phase.UAT)  || 0);
    const prodData = weeks.map(w => (w.by_phase && w.by_phase.Prod) || 0);
    state.charts[chartKey] = new Chart(canvas, {
        type: 'line',
        data: {
            labels,
            datasets: [
                {
                    label: 'Prod',
                    data: prodData,
                    borderColor: 'oklch(0.52 0.20 22)',
                    backgroundColor: 'oklch(0.52 0.20 22 / 0.12)',
                    fill: true, tension: 0.3, pointRadius: 3,
                },
                {
                    label: 'UAT',
                    data: uatData,
                    borderColor: 'oklch(0.52 0.16 280)',
                    backgroundColor: 'oklch(0.52 0.16 280 / 0.12)',
                    fill: true, tension: 0.3, pointRadius: 3,
                },
                {
                    label: 'SIT',
                    data: sitData,
                    borderColor: 'oklch(0.52 0.16 222)',
                    backgroundColor: 'oklch(0.52 0.16 222 / 0.10)',
                    fill: true, tension: 0.3, pointRadius: 3,
                },
            ],
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: {
                x: {
                    stacked: true,
                    ticks: { font: { family: 'DM Sans', size: 10 }, color: 'oklch(0.5 0 0)' },
                    grid: { color: 'oklch(0.5 0 0 / 0.08)' },
                },
                y: {
                    stacked: true,
                    beginAtZero: true,
                    ticks: { font: { family: 'DM Sans', size: 10 }, color: 'oklch(0.5 0 0)' },
                    grid: { color: 'oklch(0.5 0 0 / 0.08)' },
                },
            },
        },
    });
}
```

**Note on Jira URL:** Replace `'https://your-jira-instance.atlassian.net/browse/'` with the actual base URL — check how existing RAID item links are constructed in `_loadRisksTab()` and use the same pattern.

- [ ] **Step 6: Verify manually**

Open a release detail view. Click the **Defects** tab. Verify:
- Tab badge shows open count
- Burn-down chart renders with SIT/UAT/Prod area bands
- Defect list shows phase badge, priority dot, carryover/new badges
- Resolved defects appear below the divider
- Clicking an issue key opens Jira in a new tab
- Trend direction arrow and color match data direction

- [ ] **Step 7: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(defects): add Defects tab to release detail with burn-down chart and phase-stratified list"
```

---

### Task 7: Frontend — DI defect KPI banner + trend panel (`app.html`)

**Files:**
- Modify: `Reporting/platform_server/app.html`
  - Add `state.defectTrend = null` to state initializer
  - Fetch endpoint 3c in `loadIntelligence()` parallel `Promise.all`
  - Add `_renderDefectKPIBanner(intel, pressure, defectTrend)` function
  - Call it in the overview render sequence, after `_renderKPISignals`
  - Add `_renderDefectTrendPanel(defectTrend)` function
  - Restructure the funnel section into a two-column row (funnel left, trend panel right)
  - Add CSS for the two-column layout and per-release summary rows

---

- [ ] **Step 1: Add `defectTrend` to state initializer**

Find the `const state = { ... }` object (or wherever `state.funnel` is initialized) and add:

```javascript
defectTrend: null,
```

- [ ] **Step 2: Add endpoint 3c fetch to `loadIntelligence()`**

Find the `Promise.all` block (around line 2752) and add the defect trend fetch:

```javascript
// Before:
const [intel, qual, pressure, status, funnel] = await Promise.all([
    get('/api/intelligence'),
    get('/api/data/releases'),
    get('/api/data/pressure'),
    get('/api/status'),
    get('/api/data/funnel?releases=' + encodeURIComponent(NEAR_TERM_RELEASES.join(','))),
]);

// After:
const [intel, qual, pressure, status, funnel, defectTrend] = await Promise.all([
    get('/api/intelligence'),
    get('/api/data/releases'),
    get('/api/data/pressure'),
    get('/api/status'),
    get('/api/data/funnel?releases=' + encodeURIComponent(NEAR_TERM_RELEASES.join(','))),
    get('/api/data/defect-trend-summary?releases=' + encodeURIComponent(NEAR_TERM_RELEASES.join(','))),
]);
state.defectTrend = defectTrend;
```

- [ ] **Step 3: Add `_renderDefectKPIBanner` function**

```javascript
function _renderDefectKPIBanner(pressure, defectTrend) {
    // Sum open and critical_open across near-term releases from pressure data
    const pressureMap = {};
    (pressure || []).forEach(p => { pressureMap[p.ipp_release] = p; });
    let totalOpen = 0, totalCrit = 0;
    NEAR_TERM_RELEASES.forEach(rel => {
        const p = pressureMap[rel] || {};
        totalOpen += p.bugs_open || 0;
        totalCrit += p.bugs_critical_open || 0;
    });
    if (totalOpen === 0) return '';  // No defects — no banner

    const trend = (defectTrend && defectTrend.trend_direction) || 'stable';
    const arrow = trend === 'improving' ? '↓' : trend === 'worsening' ? '↑' : '→';
    const arrowColor = trend === 'improving'
        ? 'oklch(0.55 0.15 142)'
        : trend === 'worsening' ? 'oklch(0.52 0.20 22)' : 'oklch(0.6 0 0)';
    const critHtml = totalCrit > 0
        ? ` <span style="color:oklch(0.52 0.20 22);font-weight:700">${totalCrit} critical</span>` : '';

    return `<div style="display:flex;align-items:center;gap:12px;padding:8px 14px;
        margin-bottom:16px;border-radius:8px;
        background:oklch(0.97 0.01 222);border:1px solid oklch(0.9 0.02 222)">
        <span style="font-size:14px">🐛</span>
        <span style="font-size:13px;font-weight:600;color:oklch(0.25 0 0)">
            ${totalOpen} open defects (near-term)${critHtml}
        </span>
        <span style="font-size:12px;color:${arrowColor};font-weight:700;margin-left:auto">
            ${arrow} ${trend}
        </span>
    </div>`;
}
```

- [ ] **Step 4: Call `_renderDefectKPIBanner` in the overview render sequence**

Find where `_renderKPISignals(intel)` output is set into the DOM (in the overview tab render, after the KPI signals block). Insert the banner output immediately after:

```javascript
// After wherever _renderKPISignals is called and its HTML is injected:
const kpiBannerHtml = _renderDefectKPIBanner(state.pressure, state.defectTrend);
// Inject kpiBannerHtml into the DOM after the KPI grid, e.g.:
//   document.getElementById('kpi-signals-wrap').insertAdjacentHTML('afterend', kpiBannerHtml);
// The exact insertion approach depends on how _renderKPISignals output is placed.
// Find the container and insert adjacent to it.
```

Locate the exact DOM element containing KPI signals output and insert the banner HTML immediately after it using `insertAdjacentHTML('afterend', kpiBannerHtml)` or by adding it to the template string.

- [ ] **Step 5: Add `_renderDefectTrendPanel` function**

```javascript
function _renderDefectTrendPanel(defectTrend) {
    if (!defectTrend || !defectTrend.aggregate_weeks || !defectTrend.aggregate_weeks.length) {
        return `<div class="kpi-tile" style="padding:16px">
            <div class="kpi-label">Defect Trend</div>
            <div style="color:oklch(0.65 0 0);font-size:12px;margin-top:8px">No data available</div>
        </div>`;
    }
    const trend = defectTrend.trend_direction || 'stable';
    const arrowColor = trend === 'improving' ? 'oklch(0.55 0.15 142)'
        : trend === 'worsening' ? 'oklch(0.52 0.20 22)' : 'oklch(0.6 0 0)';

    const perReleaseHtml = (defectTrend.per_release || []).map(pr => {
        const exitText = pr.criticals_total > 0
            ? `${pr.criticals_resolved} of ${pr.criticals_total} criticals resolved` : '';
        const trendSymbol = pr.trend_direction === 'improving' ? '↓'
            : pr.trend_direction === 'worsening' ? '↑' : '→';
        const trendCol = pr.trend_direction === 'improving' ? 'oklch(0.55 0.15 142)'
            : pr.trend_direction === 'worsening' ? 'oklch(0.52 0.20 22)' : 'oklch(0.6 0 0)';
        const parts = [
            `${pr.bugs_open} open`,
            pr.bugs_critical_open ? `${pr.bugs_critical_open} critical` : null,
        ].filter(Boolean).join(' · ');
        const details = [
            exitText,
            pr.multi_release ? `${pr.multi_release} carryover` : null,
            pr.late_breaking ? `${pr.late_breaking} late-breaking` : null,
            pr.oldest_critical_age_days ? `Oldest critical: ${pr.oldest_critical_age_days}d` : null,
        ].filter(Boolean).join(' · ');

        if (pr.bugs_open === 0) {
            return `<div style="padding:8px 0;border-top:1px solid oklch(0.92 0 0)">
                <div style="font-size:12px;font-weight:600;color:oklch(0.35 0 0)">${esc(pr.release)}</div>
                <div style="font-size:11px;color:oklch(0.55 0.15 142);margin-top:2px">✓ No open defects</div>
            </div>`;
        }
        return `<details style="padding:8px 0;border-top:1px solid oklch(0.92 0 0)">
            <summary style="cursor:pointer;list-style:none;display:flex;
                justify-content:space-between;align-items:baseline">
                <span style="font-size:12px;font-weight:600;color:oklch(0.25 0 0)">${esc(pr.release)}</span>
                <span style="font-size:12px;color:${trendCol};font-weight:600">${trendSymbol} ${esc(parts)}</span>
            </summary>
            <div style="padding-top:4px;font-size:11px;color:oklch(0.5 0 0)">${esc(details)}</div>
        </details>`;
    }).join('');

    return `<div class="kpi-tile" style="padding:16px">
        <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px">
            <div class="kpi-label">Defect Trend — Near-Term</div>
            <span style="font-size:11px;color:${arrowColor};font-weight:700">
                ${trend === 'improving' ? '↓' : trend === 'worsening' ? '↑' : '→'} ${esc(trend)}
            </span>
        </div>
        <div class="defect-chart-wrap" style="height:120px;margin-bottom:12px">
            <canvas id="di-defect-trend-chart"></canvas>
        </div>
        <div style="font-size:10px;color:oklch(0.5 0 0);margin-bottom:8px">
            <span style="color:oklch(0.52 0.16 222)">■</span> SIT &nbsp;
            <span style="color:oklch(0.52 0.16 280)">■</span> UAT &nbsp;
            <span style="color:oklch(0.55 0.18 22)">■</span> Prod
        </div>
        ${perReleaseHtml}
    </div>`;
}
```

- [ ] **Step 6: Wire up the DI trend chart after rendering**

After inserting the trend panel HTML into the DOM, call `_renderDefectChart` to initialize the Chart.js instance:

```javascript
_renderDefectChart(
    'di-defect-trend-chart',
    (state.defectTrend && state.defectTrend.aggregate_weeks) || []
);
```

- [ ] **Step 7: Restructure the funnel section into a two-column row**

Find the `<div id="funnel-wrap">` container and its surrounding section. Wrap both the funnel and the defect trend panel in a two-column grid:

```html
<!-- Two-column: funnel (left) + defect trend (right) -->
<div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:24px">
    <div>
        <!-- existing funnel-wrap div goes here unchanged -->
        <div id="funnel-wrap" class="funnel-wrap"></div>
    </div>
    <div id="defect-trend-panel-wrap">
        <!-- populated by _renderDefectTrendPanel after loadIntelligence completes -->
    </div>
</div>
```

After `loadIntelligence()` finishes and state is set, insert the panel:

```javascript
const trendPanelWrap = document.getElementById('defect-trend-panel-wrap');
if (trendPanelWrap) {
    trendPanelWrap.innerHTML = _renderDefectTrendPanel(state.defectTrend);
    _renderDefectChart(
        'di-defect-trend-chart',
        (state.defectTrend && state.defectTrend.aggregate_weeks) || []
    );
}
```

- [ ] **Step 8: Verify manually**

Open Delivery Intelligence page. Verify:
- Defect KPI banner appears below the KPI tiles showing total open + critical count + trend arrow
- Funnel and Defect Trend panel render side-by-side
- Defect trend panel shows phase-stratified area chart + per-release summary rows
- Per-release rows are collapsed; clicking expands to show aging/carryover/late-breaking detail
- Releases with zero open defects show "✓ No open defects"
- Chart colors match the phase key (SIT = blue, UAT = purple, Prod = red)

- [ ] **Step 9: Run full platform_server test suite to confirm no regressions**

```
python -m pytest tests/platform_server/ -v
```

Expected: all PASSED

- [ ] **Step 10: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(defects): add defect KPI banner and trend panel to Delivery Intelligence page"
```

---

## Self-Review

**Spec coverage check:**

| Spec section | Task |
| --- | --- |
| 3a — `release-defects` endpoint | Task 1 |
| 3b — `release-defect-trend` endpoint | Task 2 |
| 3c — `defect-trend-summary` endpoint | Task 3 |
| 3d — exec_report prompt enrichment | Task 4 |
| 4a — release card defect chip | Task 5 |
| 4b — release detail Defects tab | Task 6 |
| 5a — DI KPI tile | Task 7 (KPI banner) |
| 5b — DI defect trend panel | Task 7 |
| Phase derivation (SIT/UAT/Prod/Unknown) | Tasks 1, 2, 3, 6, 7 |
| Defect aging (`age_days`) | Task 1 |
| Late-breaking threshold (7 days) | Tasks 1, 3, 4 |
| Carryover (`is_multi_release`) | Tasks 1, 3, 6 |
| Exit proximity (N of M criticals) | Tasks 1, 3, 6 |
| Trend direction (`< -1` / `> 1`) | Tasks 2, 3, 4 |
| Chart.js destroy-before-recreate pattern | Task 6 step 5, Task 7 step 6 |
| DM Sans / OKLCH tokens | Tasks 5, 6, 7 |
| No schema changes | Confirmed — no migrations added |

**Type consistency check:**
- `_normalize_phase(env: str | None) -> str` — used consistently in Tasks 1, 2, 3
- `_compute_trend_direction(totals: list[int]) -> tuple[str, int]` — used in Tasks 2, 3
- `_week_ends(n: int = 8) -> list[str]` — used in Tasks 2, 3
- `phase_label` field name — consistent across Task 1 response and Task 6 renderer
- `status_class` — used as open/closed discriminator consistently (`active`/`backlog` = open, `done` = closed)
- `by_phase` dict keys — always `{"Prod", "UAT", "SIT", "Unknown"}`, consistent across all endpoints and chart renderers
- `state.charts[chartKey]` — Task 6 uses `'defect_' + canvasId`, Task 7 uses `'di-defect-trend-chart'` — both unique, no collision

**Placeholder scan:** No TBDs or TODOs. One open action for the implementer: find the actual Jira base URL by checking `_loadRisksTab()` in `app.html` and use the same value in Task 6's `_renderDefectList`. This is noted explicitly in the step.

**`kpi_context` issue resolved:** Spec originally said to inject `defect_trend_direction` into `kpi_context`, but `kpi_context` is actively `pop()`'d in `generate_structural_findings.py` and is dead. Plan uses a separate `_renderDefectKPIBanner()` drawing from `state.pressure` and `state.defectTrend` instead — simpler and no AI dependency.
