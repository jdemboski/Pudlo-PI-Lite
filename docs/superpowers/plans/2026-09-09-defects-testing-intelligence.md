# Defects Page Redesign + Testing Intelligence Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a shared defect analytics backend module, redesign the Releases → Defects tab with dynamic KPIs / visualization suite / filterable table / AI "so what" panel, and add a new Testing Intelligence section under Intelligence in the sidebar nav.

**Architecture:** `shared/scripts/defect_analytics.py` provides all defect computation; `platform_server.py` gains 4 new endpoints; `platform_server/app.html` gains shared JS render primitives called from both the enhanced Defects tab and the new Testing Intelligence section.

**Tech Stack:** Python 3.x, SQLite via `shared_lib.open_db()`, Flask (platform_server.py), Vanilla JS + hand-rolled inline SVG, OKLCH CSS design tokens

**Spec:** `docs/superpowers/specs/2026-09-09-defects-testing-intelligence-design.md`

## Global Constraints

- All charts: hand-rolled inline SVG only — no Chart.js, D3, Plotly
- Design tokens: `--pi-*` CSS variables throughout; for SVG stroke/fill use `var(--pi-danger)` etc.
- DB access: `shared_lib.open_db()` for all SQLite connections; WAL mode already set by that helper
- Client/account filter: always `ic.client = 'SW' AND ic.account = 'BIOS'`
- Defect filter: always `ifv.route_bucket = 'defect'`
- JIRA link pattern: `https://shw-agile.atlassian.net/browse/{issue_key}` (base from `JIRA/config/jira_pipeline_config.json → jira_api.base_url`)
- Test runner: `python -m pytest tests/ -v` from `Reporting/` directory
- Do NOT modify existing `/api/data/release-defects` or `/api/data/release-defect-trend` endpoints — they feed the Delivery Intelligence defect banner and must remain unchanged
- AI calls: use existing `ai_call()` in platform_server.py; always provide a rule-based fallback when AI is unavailable
- SPA file: `platform_server/app.html` — all frontend changes go here
- After plan mode exits, copy this plan to `docs/superpowers/plans/2026-09-09-defects-testing-intelligence.md`

---

## File Map

| File | Action | Purpose |
|---|---|---|
| `shared/scripts/defect_analytics.py` | CREATE | All defect computation logic |
| `tests/shared/test_defect_analytics.py` | CREATE | Unit tests for above |
| `platform_server.py` | MODIFY | 4 new endpoints + AI context builder |
| `platform_server/app.html` | MODIFY | Shared JS primitives + Defects tab redesign + Testing Intelligence section |

---

## Task 1: `defect_analytics.py` — Core Data Functions

**Files:**
- Create: `shared/scripts/defect_analytics.py`
- Create: `tests/shared/test_defect_analytics.py`

**Interfaces:**
- Produces: `get_release_defects(db, release, include_closed=True) → list[dict]`
- Produces: `get_defect_distributions(defects) → dict`
- Produces: `get_extended_summary(defects) → dict`
- Produces: module-level constants `_CRITICAL_PRIORITIES`, `_OPEN_CLASSES`

- [ ] **Step 1: Write the test fixture and first failing tests**

Create `tests/shared/test_defect_analytics.py`:

```python
import sqlite3
import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2] / "shared" / "scripts"))
import defect_analytics as da


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT, client TEXT, account TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT, status_class TEXT,
            route_bucket TEXT, is_multi_release INTEGER, priority TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE issue_current (
            issue_key TEXT, priority TEXT, status TEXT, summary TEXT,
            assignee TEXT, resolved_at TEXT, extras_json TEXT,
            active_flag INTEGER, client TEXT, account TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, valid_to_utc TEXT,
            active_flag INTEGER, payload_json TEXT, client TEXT, account TEXT
        );
        INSERT INTO release_mapping VALUES ('Nov 2026', '2026.November', 'SW', 'BIOS');
        INSERT INTO issue_fix_version VALUES
            ('BDEV-100','2026.November','Open','active','defect',0,'Critical','SW','BIOS'),
            ('BDEV-101','2026.November','Open','backlog','defect',0,'Medium','SW','BIOS'),
            ('BDEV-102','2026.November','Done','resolved','defect',1,'High','SW','BIOS');
        INSERT INTO issue_current VALUES
            ('BDEV-100','Critical','In Progress','Login broken','Alice',NULL,
             '{"jira_field::Environments":"UAT","jira_field::Component/s":["Auth"]}',1,'SW','BIOS'),
            ('BDEV-101','Medium','Backlog','UI glitch','Bob',NULL,
             '{"jira_field::Environments":"SIT","jira_field::Component/s":["UI"]}',1,'SW','BIOS'),
            ('BDEV-102','High','Done','Crash on save','Alice','2026-09-01T10:00:00Z',
             '{"jira_field::Environments":"Prod","jira_field::Component/s":["Core"]}',1,'SW','BIOS');
        INSERT INTO issue_history VALUES
            ('BDEV-100','2026-08-20T00:00:00Z',NULL,1,'{}','SW','BIOS'),
            ('BDEV-101','2026-08-25T00:00:00Z',NULL,1,'{}','SW','BIOS'),
            ('BDEV-102','2026-08-15T00:00:00Z','2026-09-01T10:00:00Z',0,'{}','SW','BIOS');
    """)
    return conn


def test_get_release_defects_returns_all(db):
    defects = da.get_release_defects(db, "Nov 2026")
    assert len(defects) == 3


def test_get_release_defects_open_only(db):
    defects = da.get_release_defects(db, "Nov 2026", include_closed=False)
    assert len(defects) == 2
    assert all(d["status_class"] in ("active", "backlog") for d in defects)


def test_get_release_defects_phase_normalized(db):
    defects = da.get_release_defects(db, "Nov 2026")
    phases = {d["issue_key"]: d["phase"] for d in defects}
    assert phases["BDEV-100"] == "UAT"
    assert phases["BDEV-101"] == "SIT"
    assert phases["BDEV-102"] == "Prod"


def test_get_release_defects_product_group(db):
    defects = da.get_release_defects(db, "Nov 2026")
    groups = {d["issue_key"]: d["product_group"] for d in defects}
    assert groups["BDEV-100"] == "Auth"
    assert groups["BDEV-101"] == "UI"


def test_get_release_defects_is_new_flag(db):
    defects = da.get_release_defects(db, "Nov 2026")
    # BDEV-100 created 2026-08-20, more than 7 days ago → not new
    bdev100 = next(d for d in defects if d["issue_key"] == "BDEV-100")
    assert bdev100["is_new"] is False


def test_get_release_defects_wrong_release(db):
    defects = da.get_release_defects(db, "Nonexistent Release")
    assert defects == []


def test_get_defect_distributions_keys(db):
    defects = da.get_release_defects(db, "Nov 2026")
    dist = da.get_defect_distributions(defects)
    assert "by_priority" in dist
    assert "by_phase" in dist
    assert "by_product_group" in dist
    assert "by_status_class" in dist


def test_get_defect_distributions_counts(db):
    defects = da.get_release_defects(db, "Nov 2026")
    dist = da.get_defect_distributions(defects)
    priority_labels = [e["label"] for e in dist["by_priority"]]
    assert "Critical" in priority_labels


def test_get_defect_distributions_empty():
    dist = da.get_defect_distributions([])
    assert dist["by_priority"] == []


def test_get_extended_summary_totals(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["total"] == 3
    assert s["open"] == 2
    assert s["critical_open"] == 1


def test_get_extended_summary_by_phase(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["by_phase"]["UAT"] == 1
    assert s["by_phase"]["SIT"] == 1


def test_get_extended_summary_multi_release(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["multi_release"] == 1  # BDEV-102 has is_multi_release=1
```

- [ ] **Step 2: Run tests to confirm they all fail**

```
cd "c:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting"
python -m pytest tests/shared/test_defect_analytics.py -v
```
Expected: `ModuleNotFoundError: No module named 'defect_analytics'`

- [ ] **Step 3: Create `shared/scripts/defect_analytics.py` with core functions**

```python
from __future__ import annotations
import json
import sqlite3
from datetime import date, datetime, timedelta
from collections import Counter

_CRITICAL_PRIORITIES = {"critical", "blocker", "highest"}
_OPEN_CLASSES = {"active", "backlog"}


def _normalize_phase(raw: str | None) -> str:
    if not raw:
        return "Unknown"
    r = raw.upper()
    if "PROD" in r:
        return "Prod"
    if "UAT" in r:
        return "UAT"
    if "SIT" in r:
        return "SIT"
    return "Unknown"


def _extract_product_group(components_raw: str | None) -> str:
    if not components_raw:
        return "Unknown"
    try:
        comps = json.loads(components_raw)
        if isinstance(comps, list) and comps:
            return str(comps[0])
        return str(comps)
    except (json.JSONDecodeError, TypeError):
        return str(components_raw).split(",")[0].strip() or "Unknown"


def _to_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        return None


def get_release_defects(
    db: sqlite3.Connection, release: str, include_closed: bool = True
) -> list[dict]:
    rows = db.execute("""
        SELECT
            ic.issue_key,
            ic.priority,
            ic.status,
            ifv.status_class,
            ic.summary,
            ic.assignee,
            ic.resolved_at,
            ifv.is_multi_release,
            json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
            json_extract(ic.extras_json, '$."jira_field::Component/s"') AS components_raw,
            MIN(ih.valid_from_utc) AS first_seen_utc
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key
            AND ifv.client = ic.client
            AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        LEFT JOIN issue_history ih
            ON ih.issue_key = ic.issue_key
            AND ih.client = ic.client
            AND ih.account = ic.account
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'defect'
          AND ic.client = 'SW' AND ic.account = 'BIOS'
        GROUP BY ic.issue_key
        ORDER BY
            CASE WHEN LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest') THEN 0 ELSE 1 END,
            CASE ifv.status_class WHEN 'active' THEN 0 WHEN 'backlog' THEN 1 ELSE 2 END
    """, (release,)).fetchall()

    today = date.today()
    result = []
    for row in rows:
        d = dict(row)
        d["phase"] = _normalize_phase(d.pop("environment", None))
        d["product_group"] = _extract_product_group(d.pop("components_raw", None))
        d["is_multi_release"] = bool(d.get("is_multi_release"))
        first_seen = _to_date(d.get("first_seen_utc"))
        d["age_days"] = (today - first_seen).days if first_seen else 0
        d["is_new"] = d["age_days"] <= 7 if first_seen else False
        d["is_linked_to_feature"] = False
        d["blocking_feature_keys"] = []
        if not include_closed and d["status_class"] not in _OPEN_CLASSES:
            continue
        result.append(d)
    return result


def get_defect_distributions(defects: list[dict]) -> dict:
    total = len(defects)
    if total == 0:
        return {"by_priority": [], "by_phase": [], "by_product_group": [], "by_status_class": []}

    def to_dist(counter: Counter) -> list[dict]:
        return [
            {"label": label, "count": count, "pct": round(count / total * 100, 1)}
            for label, count in counter.most_common()
        ]

    return {
        "by_priority": to_dist(Counter(d["priority"] or "Unknown" for d in defects)),
        "by_phase": to_dist(Counter(d["phase"] for d in defects)),
        "by_product_group": to_dist(Counter(d["product_group"] for d in defects)),
        "by_status_class": to_dist(Counter(d["status_class"] or "Unknown" for d in defects)),
    }


def get_extended_summary(defects: list[dict]) -> dict:
    open_defects = [d for d in defects if d["status_class"] in _OPEN_CLASSES]
    critical_open = [
        d for d in open_defects
        if (d.get("priority") or "").lower() in _CRITICAL_PRIORITIES
    ]
    by_phase: dict[str, int] = {"UAT": 0, "SIT": 0, "Prod": 0, "Unknown": 0}
    for d in open_defects:
        by_phase[d["phase"]] = by_phase.get(d["phase"], 0) + 1

    new_defects = [d for d in open_defects if d["is_new"]]

    oldest_key: str | None = None
    oldest_age = 0
    for d in critical_open:
        if d["age_days"] > oldest_age:
            oldest_age = d["age_days"]
            oldest_key = d["issue_key"]

    return {
        "total": len(defects),
        "open": len(open_defects),
        "critical_open": len(critical_open),
        "by_phase": by_phase,
        "new_7d": len(new_defects),
        "oldest_critical_key": oldest_key,
        "oldest_critical_age_days": oldest_age,
        "multi_release": sum(1 for d in defects if d["is_multi_release"]),
    }
```

- [ ] **Step 4: Run tests — expect all to pass**

```
python -m pytest tests/shared/test_defect_analytics.py -v
```
Expected: all green. If `BDEV-102.is_multi_release` assertion fails, check the `bool()` cast on the INTEGER column.

- [ ] **Step 5: Commit**

```
git add shared/scripts/defect_analytics.py tests/shared/test_defect_analytics.py
git commit -m "feat(defect-analytics): core module — get_release_defects, distributions, summary"
```

---

## Task 2: `defect_analytics.py` — Timeline, Forecast, Density, Feature Impact

**Files:**
- Modify: `shared/scripts/defect_analytics.py`
- Modify: `tests/shared/test_defect_analytics.py`

**Interfaces:**
- Consumes: `get_release_defects()` output (list of defect dicts with `first_seen_utc`, `resolved_at`, `status_class`, `age_days`)
- Produces: `get_defect_timeline(defects, days=90) → list[dict]`
- Produces: `get_defect_forecast(timeline) → dict`
- Produces: `get_defect_density(db, release) → dict`
- Produces: `get_feature_impact(db, defects) → list[dict]`

- [ ] **Step 1: Add failing tests for the four new functions**

Append to `tests/shared/test_defect_analytics.py`:

```python
def test_get_defect_timeline_returns_days(db):
    defects = da.get_release_defects(db, "Nov 2026")
    timeline = da.get_defect_timeline(defects, days=30)
    assert len(timeline) == 30
    assert all("date" in t and "new_count" in t and "open_total" in t for t in timeline)


def test_get_defect_timeline_open_total_nonnegative(db):
    defects = da.get_release_defects(db, "Nov 2026")
    timeline = da.get_defect_timeline(defects, days=30)
    assert all(t["open_total"] >= 0 for t in timeline)


def test_get_defect_forecast_declining():
    # Simulate a declining burn-down
    timeline = [
        {"date": f"2026-08-{10+i:02d}", "new_count": 0, "closed_count": 1,
         "reopened_count": 0, "open_total": max(0, 30 - i)}
        for i in range(30)
    ]
    forecast = da.get_defect_forecast(timeline)
    assert forecast["slope"] < 0
    assert forecast["projected_close_date"] is not None


def test_get_defect_forecast_flat_returns_none():
    timeline = [
        {"date": f"2026-08-{10+i:02d}", "new_count": 0, "closed_count": 0,
         "reopened_count": 0, "open_total": 20}
        for i in range(30)
    ]
    forecast = da.get_defect_forecast(timeline)
    assert forecast["projected_close_date"] is None


def test_get_defect_density_returns_keys(db):
    density = da.get_defect_density(db, "Nov 2026")
    assert "open_defects" in density
    assert "active_features" in density
    assert "density_ratio" in density
    assert "signal" in density


def test_get_feature_impact_no_table(db):
    # issue_link table doesn't exist in fixture → should return []
    impact = da.get_feature_impact(db, [{"issue_key": "BDEV-100", "status_class": "active"}])
    assert impact == []


def test_get_feature_impact_with_table(db):
    db.executescript("""
        CREATE TABLE issue_link (
            source_key TEXT, target_key TEXT, link_type TEXT, client TEXT, account TEXT
        );
        INSERT INTO issue_current VALUES
            ('FEAT-1','',  'In Progress','Feature Alpha','Alice',NULL,'{}',1,'SW','BIOS');
        INSERT INTO issue_link VALUES ('BDEV-100','FEAT-1','blocks','SW','BIOS');
    """)
    defects = [{"issue_key": "BDEV-100", "status_class": "active"}]
    impact = da.get_feature_impact(db, defects)
    assert len(impact) == 1
    assert impact[0]["feature_key"] == "FEAT-1"
    assert impact[0]["blocking_defect_count"] == 1
```

- [ ] **Step 2: Run to confirm failures**

```
python -m pytest tests/shared/test_defect_analytics.py::test_get_defect_timeline_returns_days -v
```
Expected: `AttributeError: module 'defect_analytics' has no attribute 'get_defect_timeline'`

- [ ] **Step 3: Add the four functions to `defect_analytics.py`**

Append to `shared/scripts/defect_analytics.py`:

```python
def get_defect_timeline(defects: list[dict], days: int = 90) -> list[dict]:
    today = date.today()
    start = today - timedelta(days=days - 1)

    new_by_date: dict[date, int] = {}
    closed_by_date: dict[date, int] = {}

    for d in defects:
        created = _to_date(d.get("first_seen_utc"))
        if created and created >= start:
            new_by_date[created] = new_by_date.get(created, 0) + 1
        resolved = _to_date(d.get("resolved_at"))
        if resolved and resolved >= start:
            closed_by_date[resolved] = closed_by_date.get(resolved, 0) + 1

    # Seed running total with defects opened before window that are still open
    running_open = sum(
        1 for d in defects
        if (_to_date(d.get("first_seen_utc")) or date.min) < start
        and d["status_class"] in _OPEN_CLASSES
    )

    timeline = []
    current = start
    while current <= today:
        new_today = new_by_date.get(current, 0)
        closed_today = closed_by_date.get(current, 0)
        running_open = max(0, running_open + new_today - closed_today)
        timeline.append({
            "date": current.isoformat(),
            "new_count": new_today,
            "closed_count": closed_today,
            "reopened_count": 0,
            "open_total": running_open,
        })
        current += timedelta(days=1)
    return timeline


def get_defect_forecast(timeline: list[dict]) -> dict:
    _empty = {"projected_close_date": None, "projected_zero_days": None,
               "confidence": "low", "slope": 0.0}
    if len(timeline) < 7:
        return _empty

    recent = timeline[-30:]
    n = len(recent)
    xs = list(range(n))
    ys = [p["open_total"] for p in recent]

    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return _empty

    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    intercept = mean_y - slope * mean_x

    if slope >= 0:
        return {**_empty, "slope": round(slope, 3)}

    days_from_end = int(-intercept / slope) - (n - 1)
    if days_from_end <= 0 or days_from_end > 365:
        return {**_empty, "slope": round(slope, 3)}

    projected = date.today() + timedelta(days=days_from_end)

    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    r2 = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0
    confidence = "high" if r2 > 0.8 else "medium" if r2 > 0.5 else "low"

    return {
        "projected_close_date": projected.isoformat(),
        "projected_zero_days": days_from_end,
        "confidence": confidence,
        "slope": round(slope, 3),
    }


def get_defect_density(db: sqlite3.Connection, release: str) -> dict:
    open_count = db.execute("""
        SELECT COUNT(DISTINCT ic.issue_key)
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key AND ifv.client = ic.client AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'defect'
          AND ifv.status_class IN ('active','backlog')
          AND ic.client = 'SW' AND ic.account = 'BIOS'
    """, (release,)).fetchone()[0]

    feature_count = db.execute("""
        SELECT COUNT(DISTINCT ic.issue_key)
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key AND ifv.client = ic.client AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'feature'
          AND ifv.status_class IN ('active','backlog')
          AND ic.client = 'SW' AND ic.account = 'BIOS'
    """, (release,)).fetchone()[0]

    ratio = round(open_count / feature_count, 2) if feature_count > 0 else 0.0
    signal = "high" if ratio > 1.0 else "medium" if ratio >= 0.5 else "low"
    return {"open_defects": open_count, "active_features": feature_count,
            "density_ratio": ratio, "signal": signal}


def get_feature_impact(db: sqlite3.Connection, defects: list[dict]) -> list[dict]:
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "issue_link" not in tables:
        return []

    open_keys = [d["issue_key"] for d in defects if d["status_class"] in _OPEN_CLASSES]
    if not open_keys:
        return []

    ph = ",".join("?" * len(open_keys))
    rows = db.execute(f"""
        SELECT il.target_key AS feature_key,
               COALESCE(ic.summary,'') AS feature_summary,
               COUNT(DISTINCT il.source_key) AS blocking_defect_count,
               MAX(CASE WHEN LOWER(COALESCE(src.priority,'')) IN ('critical','blocker','highest')
                        THEN 'Critical'
                        WHEN LOWER(COALESCE(src.priority,'')) = 'high' THEN 'High'
                        ELSE 'Medium' END) AS highest_priority
        FROM issue_link il
        LEFT JOIN issue_current ic ON ic.issue_key = il.target_key AND ic.client='SW' AND ic.account='BIOS'
        LEFT JOIN issue_current src ON src.issue_key = il.source_key AND src.client='SW' AND src.account='BIOS'
        WHERE il.source_key IN ({ph})
          AND il.link_type IN ('blocks','Blocks','is blocked by','relates to')
        GROUP BY il.target_key
        ORDER BY blocking_defect_count DESC
        LIMIT 10
    """, open_keys).fetchall()

    return [dict(r) for r in rows]
```

- [ ] **Step 4: Run all tests**

```
python -m pytest tests/shared/test_defect_analytics.py -v
```
Expected: all green. If `test_get_defect_density_returns_keys` fails with `OperationalError: no such table: issue_fix_version route_bucket='feature'`, it means the test fixture has no feature rows — that's fine, `feature_count` will be 0 and `density_ratio` will be 0.0.

- [ ] **Step 5: Commit**

```
git add shared/scripts/defect_analytics.py tests/shared/test_defect_analytics.py
git commit -m "feat(defect-analytics): timeline, forecast, density, feature-impact functions"
```

---

## Task 3: API Endpoints — `/api/data/release-defects-v2` and `/api/data/defect-timeline`

**Files:**
- Modify: `platform_server.py`

**Interfaces:**
- Consumes: `defect_analytics.get_release_defects`, `get_defect_distributions`, `get_extended_summary`, `get_defect_timeline`, `get_defect_forecast`, `get_defect_density`, `get_feature_impact`
- Produces: `GET /api/data/release-defects-v2?release=<r>` → `{defects, summary, distributions, feature_impact, density}`
- Produces: `GET /api/data/defect-timeline?release=<r>&days=<n>` → `{timeline, forecast}`

- [ ] **Step 1: Add the import at the top of `platform_server.py`**

Find the block of shared-script imports near the top of `platform_server.py` (look for lines that import from `shared_lib`, `delivery_context`, etc.). Add after them:

```python
from defect_analytics import (
    get_release_defects,
    get_defect_distributions,
    get_extended_summary,
    get_defect_timeline,
    get_defect_forecast,
    get_defect_density,
    get_feature_impact,
)
```

Note: `platform_server.py` already manipulates `sys.path` to find `shared/scripts/` — confirm the import path is correct by checking how `delivery_context` or `shared_lib` is imported and follow the same pattern.

- [ ] **Step 2: Add the two new endpoint handler functions**

Find the section of `platform_server.py` around line 4799 where existing defect endpoints (`api_data_release_defects`, `api_data_release_defect_trend`) are defined. Add the following two functions immediately after the existing defect endpoint handlers:

```python
def api_data_release_defects_v2():
    release = request.args.get("release", "")
    if not release:
        return jsonify({"error": "release param required"}), 400
    db = open_db()
    defects = get_release_defects(db, release)
    timeline = get_defect_timeline(defects, days=90)
    return jsonify({
        "defects": defects,
        "summary": get_extended_summary(defects),
        "distributions": get_defect_distributions(defects),
        "feature_impact": get_feature_impact(db, defects),
        "density": get_defect_density(db, release),
        "forecast": get_defect_forecast(timeline),
        "timeline": timeline,   # included so renderDefectAnalyticsGrid can access it directly
    })


def api_data_defect_timeline():
    release = request.args.get("release", "")
    days = int(request.args.get("days", 90))
    if not release:
        return jsonify({"error": "release param required"}), 400
    db = open_db()
    defects = get_release_defects(db, release)
    timeline = get_defect_timeline(defects, days=min(days, 365))
    return jsonify({
        "timeline": timeline,
        "forecast": get_defect_forecast(timeline),
    })
```

- [ ] **Step 3: Register the routes**

Find where the existing defect routes are registered (look for `app.add_url_rule` or `@app.route` patterns for the existing `api_data_release_defects`). Add immediately after them:

```python
app.add_url_rule(
    "/api/data/release-defects-v2",
    "api_data_release_defects_v2",
    api_data_release_defects_v2,
)
app.add_url_rule(
    "/api/data/defect-timeline",
    "api_data_defect_timeline",
    api_data_defect_timeline,
)
```

- [ ] **Step 4: Start server and smoke-test**

```
python platform_server.py
```

In a second terminal:
```
curl "http://localhost:5000/api/data/release-defects-v2?release=November%202026"
```
Expected: JSON with `defects`, `summary`, `distributions`, `feature_impact`, `density`, `forecast` keys. `defects` array should have 46 items for November 2026.

```
curl "http://localhost:5000/api/data/defect-timeline?release=November%202026&days=30"
```
Expected: JSON with `timeline` (30 items) and `forecast`.

- [ ] **Step 5: Commit**

```
git add platform_server.py
git commit -m "feat(api): add release-defects-v2 and defect-timeline endpoints"
```

---

## Task 4: API Endpoint — `/api/testing/overview`

**Files:**
- Modify: `platform_server.py`

**Interfaces:**
- Produces: `GET /api/testing/overview` → `{per_release: [...], cross_release_kpis: {...}, trend_comparison: [...]}`

- [ ] **Step 1: Add the handler function**

Find where Task 3's endpoints were added. Append:

```python
def api_testing_overview():
    """Cross-release defect aggregate for Testing Intelligence overview tab."""
    db = open_db()

    # Load active releases from the same source used by loadReleases()
    # Look for how existing endpoints get the release list — typically from
    # release_mapping table or a config. Use the same query pattern.
    releases_rows = db.execute(
        "SELECT DISTINCT ipp_release FROM release_mapping WHERE client='SW' AND account='BIOS'"
    ).fetchall()
    release_names = [r[0] for r in releases_rows]

    per_release = []
    total_open = 0
    total_critical = 0
    total_new = 0
    worsening_count = 0

    for rel in release_names:
        defects = get_release_defects(db, rel)
        if not defects:
            continue
        summary = get_extended_summary(defects)
        timeline = get_defect_timeline(defects, days=21)
        # trend: compare last week open vs 3 weeks ago
        if len(timeline) >= 21:
            recent = timeline[-1]["open_total"]
            older = timeline[-14]["open_total"]
            if recent > older + 2:
                trend = "worsening"
                worsening_count += 1
            elif recent < older - 2:
                trend = "improving"
            else:
                trend = "stable"
        else:
            trend = "stable"

        # Dominant phase = phase with most open defects
        by_phase = summary["by_phase"]
        dominant_phase = max(by_phase, key=lambda k: by_phase[k]) if by_phase else "Unknown"

        total_open += summary["open"]
        total_critical += summary["critical_open"]
        total_new += summary["new_7d"]

        per_release.append({
            "release": rel,
            "open": summary["open"],
            "critical_open": summary["critical_open"],
            "new_7d": summary["new_7d"],
            "trend": trend,
            "dominant_phase": dominant_phase,
            "oldest_critical_age_days": summary["oldest_critical_age_days"],
        })

    cross_release_kpis = {
        "total_open": total_open,
        "total_critical": total_critical,
        "total_new_7d": total_new,
        "releases_worsening": worsening_count,
        "release_count": len(per_release),
    }

    trend_comparison = [
        {"release": r["release"], "open": r["open"], "trend": r["trend"]}
        for r in per_release
    ]

    return jsonify({
        "per_release": per_release,
        "cross_release_kpis": cross_release_kpis,
        "trend_comparison": trend_comparison,
    })
```

- [ ] **Step 2: Register the route**

```python
app.add_url_rule("/api/testing/overview", "api_testing_overview", api_testing_overview)
```

- [ ] **Step 3: Smoke test**

```
curl "http://localhost:5000/api/testing/overview"
```
Expected: JSON with `per_release` array (one entry per active release), `cross_release_kpis`, `trend_comparison`.

- [ ] **Step 4: Commit**

```
git add platform_server.py
git commit -m "feat(api): add /api/testing/overview cross-release endpoint"
```

---

## Task 5: API Endpoint — `/api/testing/intelligence` (AI)

**Files:**
- Modify: `platform_server.py`

**Interfaces:**
- Consumes: existing `ai_call()` function in platform_server.py; `api_testing_overview()` data
- Produces: `POST /api/testing/intelligence` → `{brief, findings: [...], actions: [...]}`

- [ ] **Step 1: Add the AI context builder and handler**

Find how `_build_intel_context()` is structured (around platform_server.py line 4817) and follow the same caching + fallback pattern. Add:

```python
_testing_intel_cache: dict = {}


def _build_testing_intel_context(db) -> str:
    """Build a plain-text context string for the AI testing intelligence prompt."""
    releases_rows = db.execute(
        "SELECT DISTINCT ipp_release FROM release_mapping WHERE client='SW' AND account='BIOS'"
    ).fetchall()
    release_names = [r[0] for r in releases_rows]

    lines = ["=== DEFECT INTELLIGENCE CONTEXT ===\n"]
    for rel in release_names:
        defects = get_release_defects(db, rel, include_closed=False)
        if not defects:
            continue
        summary = get_extended_summary(defects)
        impact = get_feature_impact(db, defects)
        dist = get_defect_distributions(defects)
        density = get_defect_density(db, rel)

        lines.append(f"\nRELEASE: {rel}")
        lines.append(f"  Open: {summary['open']} | Critical: {summary['critical_open']} | New (7d): {summary['new_7d']}")
        lines.append(f"  By phase: UAT={summary['by_phase']['UAT']} SIT={summary['by_phase']['SIT']} Prod={summary['by_phase']['Prod']}")
        lines.append(f"  Defect density: {density['density_ratio']} defects/feature ({density['signal']} risk)")

        top_groups = dist["by_product_group"][:3]
        if top_groups:
            lines.append("  Top product groups: " + ", ".join(f"{g['label']}({g['count']})" for g in top_groups))

        if impact:
            lines.append(f"  Features blocked by defects ({len(impact)}):")
            for fi in impact[:5]:
                lines.append(f"    {fi['feature_key']}: {fi['feature_summary'][:60]} — {fi['blocking_defect_count']} blocking defects [{fi['highest_priority']}]")

        if summary["oldest_critical_key"]:
            lines.append(f"  Oldest critical: {summary['oldest_critical_key']} ({summary['oldest_critical_age_days']}d open)")

    return "\n".join(lines)


def _testing_intel_fallback(db) -> dict:
    """Rule-based testing intelligence when AI is unavailable."""
    releases_rows = db.execute(
        "SELECT DISTINCT ipp_release FROM release_mapping WHERE client='SW' AND account='BIOS'"
    ).fetchall()
    findings = []
    for r in releases_rows:
        rel = r[0]
        defects = get_release_defects(db, rel, include_closed=False)
        if not defects:
            continue
        summary = get_extended_summary(defects)
        impact = get_feature_impact(db, defects)
        if summary["critical_open"] > 0:
            findings.append({
                "id": f"crit-{rel}",
                "title": f"{rel}: {summary['critical_open']} critical defect(s) open",
                "evidence": f"Oldest critical open {summary['oldest_critical_age_days']}d",
                "severity": "critical",
            })
        if impact:
            findings.append({
                "id": f"impact-{rel}",
                "title": f"{rel}: {len(impact)} feature(s) blocked by open defects",
                "evidence": ", ".join(fi["feature_key"] for fi in impact[:3]),
                "severity": "warning",
            })
    return {
        "brief": "Testing intelligence summary not available — AI offline. Rule-based signals shown.",
        "findings": findings,
        "actions": [],
        "is_fallback": True,
    }


def api_testing_intelligence():
    import hashlib, json as _json
    db = open_db()
    context = _build_testing_intel_context(db)
    cache_key = hashlib.md5(context.encode()).hexdigest()

    if cache_key in _testing_intel_cache:
        return jsonify(_testing_intel_cache[cache_key])

    system_prompt = """You are a software testing intelligence analyst. Given defect data across multiple releases, produce a JSON response with this exact shape:
{
  "brief": "<2-3 sentence executive summary of the overall testing health>",
  "findings": [
    {"id": "<slug>", "title": "<finding title>", "evidence": "<supporting data>", "severity": "critical|warning|info"}
  ],
  "actions": [
    {"title": "<action>", "priority": "high|medium|low", "owner": "<role>", "deadline": "<timeframe>"}
  ]
}
Focus on: features blocked by defects, phase concentrations (UAT/SIT/Prod), product groups with high defect density, and critical defects at risk of missing release. Return ONLY the JSON object."""

    result = None
    try:
        raw = ai_call(system_prompt, context)
        # Strip markdown fences if present
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = "\n".join(cleaned.split("\n")[1:])
            cleaned = cleaned.rsplit("```", 1)[0]
        parsed = _json.loads(cleaned)
        if isinstance(parsed, dict) and "brief" in parsed:
            result = parsed
    except Exception:
        pass

    if result is None:
        result = _testing_intel_fallback(db)

    _testing_intel_cache[cache_key] = result
    return jsonify(result)
```

- [ ] **Step 2: Register the route**

```python
app.add_url_rule(
    "/api/testing/intelligence",
    "api_testing_intelligence",
    api_testing_intelligence,
    methods=["GET", "POST"],
)
```

- [ ] **Step 3: Smoke test**

```
curl -X POST "http://localhost:5000/api/testing/intelligence"
```
Expected: JSON with `brief`, `findings`, `actions` keys. If AI unavailable: `is_fallback: true`.

- [ ] **Step 4: Commit**

```
git add platform_server.py
git commit -m "feat(api): add /api/testing/intelligence AI endpoint with rule-based fallback"
```

---

## Task 6: SPA — Shared JS Render Primitives

**Files:**
- Modify: `platform_server/app.html`

**Interfaces:**
- Produces (all as globally scoped JS functions):
  - `renderDefectKPIBar(summary) → HTMLString`
  - `renderSoWhatPanel(insights, isFallback) → HTMLString`
  - `renderDefectChart(type, data, opts) → HTMLString` (stub, implemented in Task 8)
  - `renderDefectTable(defects, opts) → HTMLString` (stub, implemented in Task 9)
  - `renderDefectAnalyticsGrid(data) → HTMLString` (stub, implemented in Task 8)
  - `renderReleaseHealthStrip(perRelease) → HTMLString` (stub, implemented in Task 10)

- [ ] **Step 1: Find the insertion point in app.html**

Open `platform_server/app.html`. Search for the `<script>` block that contains `loadIntelligence` (near line 2861). Find a good location BEFORE `loadIntelligence` to insert the shared render functions — look for a comment like `// === DATA LOADERS ===` or the first `async function load`. Insert the shared block just before that section.

- [ ] **Step 2: Insert the shared render function block**

Add the following block at the identified insertion point. These are the implementations for `renderDefectKPIBar` and `renderSoWhatPanel`; the others are stubs that Tasks 8–10 will fill in:

```javascript
// ─── SHARED DEFECT RENDER PRIMITIVES ────────────────────────────────────────

function _defectSignalColor(val, redThreshold, amberThreshold) {
  if (val >= redThreshold) return 'var(--pi-danger)';
  if (val >= amberThreshold) return 'var(--pi-warning)';
  return 'var(--pi-success)';
}

function renderDefectKPIBar(summary) {
  const cards = [
    { label: 'TOTAL OPEN', val: summary.open ?? '—',
      color: _defectSignalColor(summary.open ?? 0, 30, 15) },
    { label: 'CRITICAL / BLOCKER', val: summary.critical_open ?? '—',
      color: _defectSignalColor(summary.critical_open ?? 0, 3, 1) },
    { label: 'IN UAT', val: (summary.by_phase ?? {}).UAT ?? '—',
      color: 'var(--pi-text)' },
    { label: 'IN SIT', val: (summary.by_phase ?? {}).SIT ?? '—',
      color: 'var(--pi-text)' },
    { label: 'NEW (7d)', val: summary.new_7d ?? '—',
      color: _defectSignalColor(summary.new_7d ?? 0, 10, 5) },
    { label: 'AVG AGE CRITICAL', val: summary.oldest_critical_age_days
        ? summary.oldest_critical_age_days + 'd' : '—',
      color: _defectSignalColor(summary.oldest_critical_age_days ?? 0, 14, 7) },
  ];
  return cards.map(c => `
    <div class="pi-kpi">
      <span class="pi-kpi-val" style="color:${c.color}">${c.val}</span>
      <span class="pi-kpi-label">${c.label}</span>
    </div>`).join('');
}

function renderSoWhatPanel(insights, isFallback = false) {
  if (!insights) return '';
  const badge = isFallback
    ? `<span class="pi-badge pi-badge-warning" style="margin-left:8px">Rule-based</span>`
    : `<span class="pi-badge pi-badge-accent" style="margin-left:8px">AI</span>`;
  const findingsHtml = (insights.findings ?? []).slice(0, 5).map(f => {
    const sevColor = f.severity === 'critical' ? 'var(--pi-danger)'
      : f.severity === 'warning' ? 'var(--pi-warning)' : 'var(--pi-text-muted)';
    return `<li style="margin-bottom:6px">
      <span style="color:${sevColor};font-weight:600">${f.title}</span>
      ${f.evidence ? `<span style="color:var(--pi-text-muted);font-size:0.8em"> — ${f.evidence}</span>` : ''}
    </li>`;
  }).join('');
  return `
    <div class="pi-card" id="defect-sowhat-panel" style="margin-bottom:16px">
      <div class="pi-card-title" style="cursor:pointer;user-select:none"
           onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none'">
        KEY THINGS TO KNOW — DEFECTS ${badge}
        <span style="margin-left:auto;font-size:0.9em;opacity:0.5">▾</span>
      </div>
      <div id="defect-sowhat-body">
        <p style="margin:0 0 10px;color:var(--pi-text)">${insights.brief ?? ''}</p>
        ${findingsHtml ? `<ul style="margin:0;padding-left:18px">${findingsHtml}</ul>` : ''}
      </div>
    </div>`;
}

// Stubs — implemented in Tasks 8–10
function renderDefectChart(type, data, opts = {}) {
  return `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">${type} chart loading…</div>`;
}
function renderDefectAnalyticsGrid(data) { return ''; }
function renderDefectTable(defects, opts = {}) { return ''; }
function renderReleaseHealthStrip(perRelease) { return ''; }

// ─── END SHARED DEFECT RENDER PRIMITIVES ────────────────────────────────────
```

- [ ] **Step 3: Add CSS for the defect view toggle pills**

Find the `<style>` block in `app.html`. Add near other button/tab styles:

```css
.defect-view-toggle { display:flex; gap:6px; margin-bottom:16px; }
.defect-view-btn {
  padding: 5px 16px;
  border-radius: var(--pi-r-pill, 999px);
  border: 1px solid var(--pi-border);
  background: var(--pi-surface);
  color: var(--pi-text);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.15s;
}
.defect-view-btn.active {
  background: var(--pi-accent);
  color: #fff;
  border-color: var(--pi-accent);
}
.defect-filter-bar {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
  align-items: center;
}
.defect-filter-bar select,
.defect-filter-bar input {
  border: 1px solid var(--pi-border);
  border-radius: var(--pi-r-sm);
  padding: 4px 8px;
  font-size: 0.8rem;
  background: var(--pi-surface);
  color: var(--pi-text);
}
```

- [ ] **Step 4: Verify no JS errors**

Start the server, open the SPA in a browser, open DevTools console. Navigate to any Releases page. Expected: no console errors from the new block.

- [ ] **Step 5: Commit**

```
git add platform_server/app.html
git commit -m "feat(spa): add shared defect render primitives and CSS"
```

---

## Task 7: Releases Defects Tab — Dynamic KPI Swap + So What Panel

**Files:**
- Modify: `platform_server/app.html` (around `_loadDefectsTab` at line 5573; KPI row near where tabs are defined)

**Interfaces:**
- Consumes: `renderDefectKPIBar(summary)`, `renderSoWhatPanel(insights, isFallback)`
- Consumes: `/api/data/release-defects-v2?release=<r>`, `/api/testing/intelligence` (POST, filtered to release)
- Produces: KPI bar swaps when Defects tab active; So What panel appears above toggle

- [ ] **Step 1: Locate `_loadDefectsTab` and the KPI row**

In `app.html`, search for `_loadDefectsTab` (near line 5573) and the element that renders the release-level KPI bar (search for `pi-kpi` near where releases are rendered, or `rel-kpis` / `release-kpis`). Note both element IDs — you'll need them.

- [ ] **Step 2: Modify `_loadDefectsTab` to fetch v2 data and render the So What panel**

Find the `_loadDefectsTab` function body. Replace or extend its data-fetching logic so it:
1. Calls `/api/data/release-defects-v2?release=<currentRelease>`
2. Calls `/api/testing/intelligence` (POST) scoped to the current release for the "so what" panel
3. Renders the So What panel into the `#rel-tab-defects` div before the existing burn-down content

The modified function should look like:

```javascript
async function _loadDefectsTab(release) {
  const panel = document.getElementById('rel-tab-defects');
  if (!panel) return;

  // Fetch v2 defect data and AI insights in parallel
  const [v2, intel] = await Promise.all([
    fetch(`/api/data/release-defects-v2?release=${encodeURIComponent(release)}`).then(r => r.json()).catch(() => null),
    fetch('/api/testing/intelligence', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({releases: [release]})}).then(r => r.json()).catch(() => null),
  ]);

  // Swap KPI bar to defect-specific metrics
  _swapDefectKPIs(v2?.summary ?? null, release);

  // Render So What panel + view toggle + chart/table area
  panel.innerHTML = `
    ${renderSoWhatPanel(intel, intel?.is_fallback ?? false)}
    <div class="defect-view-toggle">
      <button class="defect-view-btn active" id="dvbtn-analytics" onclick="_setDefectView('analytics','${release.replace(/'/g,"\\'")}')">Analytics</button>
      <button class="defect-view-btn" id="dvbtn-table" onclick="_setDefectView('table','${release.replace(/'/g,"\\'")}')">Table</button>
    </div>
    <div id="defect-view-analytics">${renderDefectAnalyticsGrid(v2)}</div>
    <div id="defect-view-table" style="display:none">${renderDefectTable(v2?.defects ?? [], {jiraBase:'https://shw-agile.atlassian.net/browse/'})}</div>
  `;
}

function _setDefectView(view, release) {
  document.getElementById('defect-view-analytics').style.display = view === 'analytics' ? '' : 'none';
  document.getElementById('defect-view-table').style.display = view === 'table' ? '' : 'none';
  document.getElementById('dvbtn-analytics').classList.toggle('active', view === 'analytics');
  document.getElementById('dvbtn-table').classList.toggle('active', view === 'table');
}
```

- [ ] **Step 3: Add `_swapDefectKPIs` and the restore function**

Add these two functions near `_loadDefectsTab`:

```javascript
let _originalKPIHTML = null;

function _swapDefectKPIs(summary, release) {
  // Find the KPI row element — search for the element with class "pi-kpi-row" or similar
  // near the release detail section. Adjust the selector to match what's in the actual HTML.
  const kpiRow = document.querySelector('#rel-detail .pi-kpi-row, #rel-detail .pi-header-kpis, #release-kpis');
  if (!kpiRow) return;
  if (_originalKPIHTML === null) _originalKPIHTML = kpiRow.innerHTML;
  if (summary) {
    kpiRow.innerHTML = renderDefectKPIBar(summary);
  }
}

function _restoreReleaseKPIs() {
  const kpiRow = document.querySelector('#rel-detail .pi-kpi-row, #rel-detail .pi-header-kpis, #release-kpis');
  if (kpiRow && _originalKPIHTML !== null) {
    kpiRow.innerHTML = _originalKPIHTML;
    _originalKPIHTML = null;
  }
}
```

- [ ] **Step 4: Wire `_restoreReleaseKPIs` to other tab clicks**

Find the tab-switching logic for the release detail tabs (look for `onclick` handlers on the Delivery Artifact Trends / Release Features / Risks & CRs / Milestones tab buttons near line 5267). Add a call to `_restoreReleaseKPIs()` at the start of those tab handlers so switching away from the Defects tab restores the original KPIs.

- [ ] **Step 5: Manual test**

1. Open the SPA → navigate to a release → click Defects tab
2. Confirm KPI bar shows 6 defect cards (Total Open, Critical/Blocker, In UAT, In SIT, New 7d, Avg Age Critical)
3. Confirm "Key Things to Know — Defects" panel appears above the toggle
4. Click Analytics tab → KPIs restore to original 4 cards (IPP%, JIRA Done%, Overdue Milestones, Completion Trend)

- [ ] **Step 6: Commit**

```
git add platform_server/app.html
git commit -m "feat(spa): dynamic defect KPI swap + So What panel in Releases Defects tab"
```

---

## Task 8: Analytics View — 7 Chart Types

**Files:**
- Modify: `platform_server/app.html`

**Interfaces:**
- Implements: `renderDefectChart(type, data, opts)` for types: `burndown`, `priority_bar`, `phase_donut`, `product_bar`, `timeline_dual`, `reopened_area`, `density_card`
- Implements: `renderDefectAnalyticsGrid(v2Data)`

- [ ] **Step 1: Replace the `renderDefectChart` stub with the full implementation**

Find the stub added in Task 6 and replace with:

```javascript
function renderDefectChart(type, data, opts = {}) {
  const W = opts.width || 320, H = opts.height || 180;

  if (type === 'density_card') {
    const sig = data.signal === 'high' ? 'var(--pi-danger)' : data.signal === 'medium' ? 'var(--pi-warning)' : 'var(--pi-success)';
    return `<div style="text-align:center;padding:24px 16px">
      <div style="font-size:2rem;font-weight:800;color:${sig}">${data.density_ratio ?? '—'}</div>
      <div style="font-size:0.75rem;color:var(--pi-text-muted);text-transform:uppercase;letter-spacing:.06em">Defects per Active Feature</div>
      <div style="margin-top:8px;font-size:0.8rem;color:var(--pi-text-muted)">${data.open_defects ?? 0} open defects · ${data.active_features ?? 0} active features</div>
    </div>`;
  }

  if (type === 'priority_bar') {
    // Horizontal stacked bar by priority
    const priorities = ['Critical','Blocker','Highest','High','Medium','Low'];
    const items = (data.by_priority || []).slice(0, 6);
    const total = items.reduce((s, i) => s + i.count, 0) || 1;
    const colors = {'Critical':'var(--pi-danger)','Blocker':'var(--pi-danger)',
      'Highest':'var(--pi-danger)','High':'var(--pi-warning)',
      'Medium':'var(--pi-accent)','Low':'var(--pi-text-muted)'};
    const bars = items.map(item => {
      const w = Math.round(item.pct);
      const col = colors[item.label] || 'var(--pi-text-muted)';
      return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
        <div style="width:90px;font-size:0.75rem;color:var(--pi-text-muted);text-align:right">${item.label}</div>
        <div style="flex:1;background:var(--pi-surface-2);border-radius:3px;height:14px;overflow:hidden">
          <div style="width:${w}%;background:${col};height:100%;border-radius:3px;transition:width .3s"></div>
        </div>
        <div style="width:30px;font-size:0.75rem;color:var(--pi-text-muted)">${item.count}</div>
      </div>`;
    }).join('');
    return `<div style="padding:8px 0">${bars}</div>`;
  }

  if (type === 'phase_donut') {
    const items = data.by_phase || [];
    const total = items.reduce((s, i) => s + i.count, 0) || 1;
    const phaseColors = {'UAT':'var(--pi-accent)','SIT':'var(--pi-warning)','Prod':'var(--pi-danger)','Unknown':'var(--pi-text-muted)'};
    const cx = W / 2, cy = H / 2, r = Math.min(cx, cy) - 20, innerR = r * 0.55;
    let paths = '', angle = -Math.PI / 2;
    const legend = items.map(item => {
      const sweep = (item.count / total) * 2 * Math.PI;
      const x1 = cx + r * Math.cos(angle), y1 = cy + r * Math.sin(angle);
      angle += sweep;
      const x2 = cx + r * Math.cos(angle), y2 = cy + r * Math.sin(angle);
      const ix1 = cx + innerR * Math.cos(angle - sweep), iy1 = cy + innerR * Math.sin(angle - sweep);
      const ix2 = cx + innerR * Math.cos(angle), iy2 = cy + innerR * Math.sin(angle);
      const large = sweep > Math.PI ? 1 : 0;
      const col = phaseColors[item.label] || 'var(--pi-text-muted)';
      paths += `<path d="M${x1},${y1} A${r},${r} 0 ${large},1 ${x2},${y2} L${ix2},${iy2} A${innerR},${innerR} 0 ${large},0 ${ix1},${iy1} Z" fill="${col}" opacity="0.85"/>`;
      return `<div style="display:flex;align-items:center;gap:4px;font-size:0.72rem">
        <div style="width:8px;height:8px;border-radius:50%;background:${col}"></div>
        <span style="color:var(--pi-text-muted)">${item.label} (${item.count})</span>
      </div>`;
    }).join('');
    return `<div style="display:flex;align-items:center;gap:16px;padding:8px">
      <svg width="${W*0.6}" height="${H}" viewBox="0 0 ${W*0.6} ${H}">${paths}
        <text x="${cx*0.6}" y="${cy}" text-anchor="middle" dominant-baseline="middle"
          style="font-size:1.1rem;font-weight:700;fill:var(--pi-text)">${total}</text>
        <text x="${cx*0.6}" y="${cy+16}" text-anchor="middle"
          style="font-size:0.6rem;fill:var(--pi-text-muted)">TOTAL</text>
      </svg>
      <div style="display:flex;flex-direction:column;gap:6px">${legend}</div>
    </div>`;
  }

  if (type === 'product_bar') {
    const items = (data.by_product_group || []).slice(0, 8);
    const maxCount = Math.max(...items.map(i => i.count), 1);
    const bars = items.map(item => {
      const w = Math.round((item.count / maxCount) * 100);
      return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:5px">
        <div style="width:100px;font-size:0.72rem;color:var(--pi-text-muted);text-align:right;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${item.label}</div>
        <div style="flex:1;background:var(--pi-surface-2);border-radius:3px;height:12px;overflow:hidden">
          <div style="width:${w}%;background:var(--pi-accent);height:100%;border-radius:3px"></div>
        </div>
        <div style="width:24px;font-size:0.72rem;color:var(--pi-text-muted)">${item.count}</div>
      </div>`;
    }).join('');
    return `<div style="padding:6px 0">${bars}</div>`;
  }

  if (type === 'timeline_dual' || type === 'reopened_area') {
    // Shared SVG line chart for timeline data
    const series = data || [];
    if (!series.length) return `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">No data</div>`;
    const pad = {t:12,r:8,b:28,l:36};
    const cw = W - pad.l - pad.r, ch = H - pad.t - pad.b;
    const key1 = type === 'timeline_dual' ? 'new_count' : 'reopened_count';
    const key2 = 'closed_count';
    const vals1 = series.map(p => p[key1] || 0);
    const vals2 = series.map(p => p[key2] || 0);
    const maxY = Math.max(...vals1, ...vals2, 1);
    const step = cw / (series.length - 1 || 1);

    function toSVGPath(vals) {
      return vals.map((v, i) => `${i === 0 ? 'M' : 'L'}${pad.l + i * step},${pad.t + ch - (v / maxY) * ch}`).join(' ');
    }

    const labels = [series[0]?.date?.slice(5), series[Math.floor(series.length/2)]?.date?.slice(5), series[series.length-1]?.date?.slice(5)];
    const labelX = [pad.l, pad.l + cw/2, pad.l + cw];

    const gridLines = [0, 0.5, 1].map(f =>
      `<line x1="${pad.l}" y1="${pad.t + ch - f * ch}" x2="${pad.l+cw}" y2="${pad.t + ch - f * ch}" stroke="var(--pi-border)" stroke-width="1"/>`
    ).join('');

    const areaPath = type === 'reopened_area'
      ? `<path d="${toSVGPath(vals1)} L${pad.l + (series.length-1)*step},${pad.t+ch} L${pad.l},${pad.t+ch} Z" fill="var(--pi-warning)" opacity="0.15"/>`
      : '';

    return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">
      ${gridLines}
      ${areaPath}
      <path d="${toSVGPath(vals1)}" fill="none" stroke="var(--pi-accent)" stroke-width="2"/>
      ${type === 'timeline_dual' ? `<path d="${toSVGPath(vals2)}" fill="none" stroke="var(--pi-success)" stroke-width="2" stroke-dasharray="4,2"/>` : ''}
      ${labelX.map((x,i) => `<text x="${x}" y="${H-4}" text-anchor="middle" style="font-size:0.6rem;fill:var(--pi-text-muted)">${labels[i]||''}</text>`).join('')}
      ${type === 'timeline_dual' ? `<text x="${pad.l+4}" y="${pad.t+10}" style="font-size:0.6rem;fill:var(--pi-accent)">● New</text><text x="${pad.l+40}" y="${pad.t+10}" style="font-size:0.6rem;fill:var(--pi-success)">– Closed</text>` : ''}
    </svg>`;
  }

  if (type === 'burndown') {
    const series = (data.weeks || data.timeline || []);
    const forecast = data.forecast;
    if (!series.length) return `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">No trend data</div>`;
    const pad = {t:12,r:8,b:28,l:36};
    const cw = W - pad.l - pad.r, ch = H - pad.t - pad.b;
    const vals = series.map(p => p.open_total ?? p.open ?? 0);
    const maxY = Math.max(...vals, 1);
    const step = cw / (series.length - 1 || 1);
    const linePath = vals.map((v, i) => `${i===0?'M':'L'}${pad.l+i*step},${pad.t+ch-(v/maxY)*ch}`).join(' ');
    const dots = vals.map((v, i) => `<circle cx="${pad.l+i*step}" cy="${pad.t+ch-(v/maxY)*ch}" r="3" fill="var(--pi-danger)"/>`).join('');

    let forecastPath = '';
    if (forecast?.projected_zero_days && forecast.slope < 0) {
      const lastX = pad.l + (series.length - 1) * step;
      const extendSteps = Math.min(forecast.projected_zero_days, series.length);
      const projX = lastX + extendSteps * step;
      forecastPath = `<line x1="${lastX}" y1="${pad.t+ch-(vals[vals.length-1]/maxY)*ch}" x2="${projX}" y2="${pad.t+ch}" stroke="var(--pi-success)" stroke-width="1.5" stroke-dasharray="5,3" opacity="0.6"/>`;
    }

    return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">
      <line x1="${pad.l}" y1="${pad.t}" x2="${pad.l}" y2="${pad.t+ch}" stroke="var(--pi-border)" stroke-width="1"/>
      <line x1="${pad.l}" y1="${pad.t+ch}" x2="${pad.l+cw}" y2="${pad.t+ch}" stroke="var(--pi-border)" stroke-width="1"/>
      <path d="${linePath}" fill="none" stroke="var(--pi-danger)" stroke-width="2"/>
      ${forecastPath}
      ${dots}
      ${forecast?.projected_close_date ? `<text x="${W-4}" y="${pad.t+10}" text-anchor="end" style="font-size:0.6rem;fill:var(--pi-success)">Proj. close: ${forecast.projected_close_date}</text>` : ''}
    </svg>`;
  }

  if (type === 'cross_release_bar') {
    const items = data || [];
    const maxVal = Math.max(...items.map(i => i.open), 1);
    const trendColor = t => t === 'worsening' ? 'var(--pi-danger)' : t === 'improving' ? 'var(--pi-success)' : 'var(--pi-warning)';
    const bars = items.map(item => {
      const w = Math.round((item.open / maxVal) * 100);
      return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
        <div style="width:110px;font-size:0.72rem;color:var(--pi-text-muted);text-align:right;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${item.release}</div>
        <div style="flex:1;background:var(--pi-surface-2);border-radius:3px;height:14px;overflow:hidden">
          <div style="width:${w}%;background:${trendColor(item.trend)};height:100%;border-radius:3px"></div>
        </div>
        <div style="width:24px;font-size:0.72rem;color:var(--pi-text-muted)">${item.open}</div>
      </div>`;
    }).join('');
    return `<div style="padding:6px 0">${bars}</div>`;
  }

  return `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">Unknown chart type: ${type}</div>`;
}
```

- [ ] **Step 2: Replace the `renderDefectAnalyticsGrid` stub**

```javascript
function renderDefectAnalyticsGrid(v2) {
  if (!v2) return '<div style="padding:24px;color:var(--pi-text-muted)">Loading…</div>';
  const dist = v2.distributions || {};
  const timeline = v2.timeline || [];
  const forecast = v2.forecast || {};

  function card(title, content) {
    return `<div class="pi-card" style="min-width:280px">
      <div class="pi-card-title">${title}</div>
      ${content}
    </div>`;
  }

  return `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px">
    ${card('DEFECT BURN-DOWN', renderDefectChart('burndown', {timeline: timeline.slice(-8), forecast}))}
    ${card('PRIORITY DISTRIBUTION', renderDefectChart('priority_bar', dist))}
    ${card('PHASE BREAKDOWN', renderDefectChart('phase_donut', dist))}
    ${card('DEFECT BY PRODUCT GROUP', renderDefectChart('product_bar', dist))}
    ${card('NEW vs CLOSED PER DAY (30d)', renderDefectChart('timeline_dual', timeline.slice(-30)))}
    ${card('REOPENED DEFECTS', renderDefectChart('reopened_area', timeline.slice(-30)))}
    ${card('DEFECT DENSITY', renderDefectChart('density_card', v2.density || {}))}
  </div>`;
}
```

- [ ] **Step 3: Manual test**

Navigate to Releases → any release → Defects tab → Analytics view.
Expected: 7 chart cards render in a responsive grid. Burn-down shows a line with dots. Priority shows horizontal bars. Phase shows a donut. Product group shows bars. Timeline shows dual line. Density shows ratio metric card.

- [ ] **Step 4: Commit**

```
git add platform_server/app.html
git commit -m "feat(spa): implement 7-chart defect analytics grid"
```

---

## Task 9: Table View — Filterable Table + JIRA Links

**Files:**
- Modify: `platform_server/app.html`

**Interfaces:**
- Implements: `renderDefectTable(defects, opts)` with column filters and JIRA links

- [ ] **Step 1: Replace the `renderDefectTable` stub**

```javascript
function renderDefectTable(defects, opts = {}) {
  if (!defects || !defects.length) {
    return `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">No defects found.</div>`;
  }
  const jiraBase = opts.jiraBase || 'https://shw-agile.atlassian.net/browse/';
  const showRelease = opts.showRelease || false;

  // Build unique filter values
  const priorities = [...new Set(defects.map(d => d.priority || 'Unknown'))].sort();
  const phases = [...new Set(defects.map(d => d.phase || 'Unknown'))].sort();
  const statuses = [...new Set(defects.map(d => d.status_class || 'Unknown'))].sort();

  const uid = 'dft_' + Math.random().toString(36).slice(2, 7);

  const filterBar = `
    <div class="defect-filter-bar">
      <select id="${uid}_pri" onchange="${uid}_applyFilters()">
        <option value="">All Priorities</option>
        ${priorities.map(p => `<option>${p}</option>`).join('')}
      </select>
      <select id="${uid}_phase" onchange="${uid}_applyFilters()">
        <option value="">All Phases</option>
        ${phases.map(p => `<option>${p}</option>`).join('')}
      </select>
      <select id="${uid}_status" onchange="${uid}_applyFilters()">
        <option value="">All Statuses</option>
        ${statuses.map(s => `<option>${s}</option>`).join('')}
      </select>
      <input id="${uid}_search" type="text" placeholder="Search key, summary, assignee…"
             oninput="${uid}_applyFilters()" style="min-width:200px">
      <span id="${uid}_count" style="color:var(--pi-text-muted);font-size:0.8rem;margin-left:auto"></span>
    </div>`;

  const priColor = p => {
    const pl = (p||'').toLowerCase();
    if (['critical','blocker','highest'].includes(pl)) return 'var(--pi-danger)';
    if (pl === 'high') return 'var(--pi-warning)';
    return 'var(--pi-text-muted)';
  };

  const rows = defects.map((d, idx) => {
    const isNew = d.is_new ? `<span class="pi-badge pi-badge-warning" style="margin-left:4px;font-size:0.6rem">new</span>` : '';
    const relCol = showRelease ? `<td style="white-space:nowrap;font-size:0.78rem">${d.release || ''}</td>` : '';
    return `<tr class="${uid}_row" data-priority="${(d.priority||'').toLowerCase()}"
         data-phase="${(d.phase||'').toLowerCase()}" data-status="${(d.status_class||'').toLowerCase()}"
         data-text="${(d.issue_key+' '+d.summary+' '+(d.assignee||'')).toLowerCase()}"
         style="border-bottom:1px solid var(--pi-border)">
      ${relCol}
      <td style="white-space:nowrap;padding:6px 8px">
        <a href="${jiraBase}${d.issue_key}" target="_blank"
           style="color:var(--pi-accent);font-weight:600;font-size:0.82rem">${d.issue_key}</a>${isNew}
      </td>
      <td style="padding:6px 8px;font-size:0.78rem;color:${priColor(d.priority)}">${d.priority || '—'}</td>
      <td style="padding:6px 8px;font-size:0.78rem">${d.phase || '—'}</td>
      <td style="padding:6px 8px;font-size:0.78rem;color:var(--pi-text-muted)">${d.status_class || '—'}</td>
      <td style="padding:6px 8px;font-size:0.78rem;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
          title="${(d.summary||'').replace(/"/g,'&quot;')}">${(d.summary||'').slice(0,80)}</td>
      <td style="padding:6px 8px;font-size:0.78rem;color:var(--pi-text-muted)">${d.assignee || '—'}</td>
      <td style="padding:6px 8px;font-size:0.78rem;text-align:right">${d.age_days ?? '—'}d</td>
    </tr>`;
  }).join('');

  const relHeader = showRelease ? `<th style="padding:6px 8px">Release</th>` : '';

  return `${filterBar}
    <div style="overflow-x:auto;border:1px solid var(--pi-border);border-radius:var(--pi-r-md)">
      <table style="width:100%;border-collapse:collapse;font-family:inherit">
        <thead>
          <tr style="background:var(--pi-chrome-bg);color:var(--pi-chrome-text)">
            ${relHeader}
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Key</th>
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Priority</th>
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Phase</th>
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Status</th>
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Summary</th>
            <th style="padding:6px 8px;text-align:left;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Assignee</th>
            <th style="padding:6px 8px;text-align:right;font-size:0.72rem;text-transform:uppercase;letter-spacing:.05em">Age</th>
          </tr>
        </thead>
        <tbody id="${uid}_tbody">${rows}</tbody>
      </table>
    </div>
    <script>
    function ${uid}_applyFilters() {
      const pri = document.getElementById('${uid}_pri').value.toLowerCase();
      const phase = document.getElementById('${uid}_phase').value.toLowerCase();
      const status = document.getElementById('${uid}_status').value.toLowerCase();
      const search = document.getElementById('${uid}_search').value.toLowerCase();
      let visible = 0;
      document.querySelectorAll('.${uid}_row').forEach(row => {
        const show = (!pri || row.dataset.priority === pri)
          && (!phase || row.dataset.phase === phase)
          && (!status || row.dataset.status === status)
          && (!search || row.dataset.text.includes(search));
        row.style.display = show ? '' : 'none';
        if (show) visible++;
      });
      const countEl = document.getElementById('${uid}_count');
      if (countEl) countEl.textContent = visible + ' of ${defects.length} defects';
    }
    ${uid}_applyFilters();
    <\/script>`;
}
```

- [ ] **Step 2: Manual test**

Navigate to Releases → any release → Defects tab → click "Table" pill.
Expected: filterable table with JIRA key links (clicking opens `https://shw-agile.atlassian.net/browse/BDEV-XXXXX`), "new" badges on recent defects, dropdowns filter rows, text search works.

- [ ] **Step 3: Commit**

```
git add platform_server/app.html
git commit -m "feat(spa): filterable defect table with JIRA links"
```

---

## Task 10: Testing Intelligence — Nav Item + Overview Tab

**Files:**
- Modify: `platform_server/app.html` (nav at line 1435; content area where Intelligence section is)

**Interfaces:**
- Consumes: `renderDefectKPIBar`, `renderReleaseHealthStrip`, `renderSoWhatPanel`
- Consumes: `/api/testing/overview`, `/api/testing/intelligence`

- [ ] **Step 1: Add the nav item**

Find line 1437 in `app.html` (the `</button>` that closes the Delivery Intelligence nav item). Insert immediately after:

```html
<button class="nav-item" data-route="testing-intel" onclick="nav('testing-intel')">
  <span class="nav-icon">⬡</span> Testing Intelligence
</button>
```

- [ ] **Step 2: Add the section content div**

Find where the Delivery Intelligence section div is defined (the `<div>` element associated with the `intelligence` route — near line 1551 and the `loadIntelligence` function). Add a parallel section div for `testing-intel`:

```html
<div id="section-testing-intel" class="section" style="display:none">
  <div class="section-header">
    <h2 class="section-title">Testing Intelligence</h2>
  </div>

  <!-- Tab bar -->
  <div class="tab-bar" style="margin-bottom:16px">
    <button class="tab-btn active" id="ti-tab-btn-overview" onclick="_tiSetTab('overview')">Overview</button>
    <button class="tab-btn" id="ti-tab-btn-analytics" onclick="_tiSetTab('analytics')">Analytics</button>
    <button class="tab-btn" id="ti-tab-btn-table" onclick="_tiSetTab('table')">Defect Table</button>
  </div>

  <div id="ti-tab-overview"></div>
  <div id="ti-tab-analytics" style="display:none"></div>
  <div id="ti-tab-table" style="display:none"></div>
</div>
```

- [ ] **Step 3: Register the route in the `nav()` function**

Find the `nav()` function (or equivalent section-switching logic) in `app.html`. Add `testing-intel` as a handled route that calls `loadTestingIntel()`:

```javascript
// Inside nav() or the route handler — add alongside existing routes like 'intelligence'
case 'testing-intel':
  showSection('section-testing-intel');
  loadTestingIntel();
  break;
```

- [ ] **Step 4: Add `renderReleaseHealthStrip`**

Replace the stub from Task 6:

```javascript
function renderReleaseHealthStrip(perRelease) {
  if (!perRelease || !perRelease.length) return '<div style="color:var(--pi-text-muted);padding:16px">No release data.</div>';
  const trendIcon = t => t === 'worsening' ? '↑' : t === 'improving' ? '↓' : '→';
  const trendColor = t => t === 'worsening' ? 'var(--pi-danger)' : t === 'improving' ? 'var(--pi-success)' : 'var(--pi-warning)';
  return `<div style="display:flex;flex-wrap:wrap;gap:12px;margin-top:8px">` +
    perRelease.map(r => `
      <div class="pi-card" style="min-width:180px;max-width:220px;cursor:pointer;flex:1"
           onclick="nav('releases');setTimeout(()=>_jumpToRelease&&_jumpToRelease('${r.release.replace(/'/g,"\\'")}'),400)"
           title="Click to open ${r.release} Defects tab">
        <div style="font-size:0.75rem;font-weight:700;color:var(--pi-text);margin-bottom:6px">${r.release}</div>
        <div style="display:flex;align-items:center;gap:8px">
          <span style="font-size:1.4rem;font-weight:800;color:${trendColor(r.trend)}">${r.open}</span>
          <span style="font-size:1.1rem;color:${trendColor(r.trend)}">${trendIcon(r.trend)}</span>
        </div>
        <div style="font-size:0.68rem;color:var(--pi-text-muted);margin-top:4px">
          ${r.critical_open > 0 ? `<span style="color:var(--pi-danger)">${r.critical_open} critical</span> · ` : ''}
          Dominant: ${r.dominant_phase}
        </div>
      </div>`).join('') +
  `</div>`;
}
```

- [ ] **Step 5: Add `loadTestingIntel` and `_tiSetTab`**

```javascript
let _tiLoaded = false;
let _tiData = null;

async function loadTestingIntel() {
  if (_tiLoaded) return;  // already loaded this session

  const [overview, intel] = await Promise.all([
    fetch('/api/testing/overview').then(r => r.json()).catch(() => null),
    fetch('/api/testing/intelligence', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'}).then(r => r.json()).catch(() => null),
  ]);
  _tiData = {overview, intel};
  _tiLoaded = true;

  // Overview tab
  const kpis = overview?.cross_release_kpis || {};
  const kpiSummary = {
    open: kpis.total_open,
    critical_open: kpis.total_critical,
    new_7d: kpis.total_new_7d,
    by_phase: {},
    oldest_critical_age_days: 0,
  };
  document.getElementById('ti-tab-overview').innerHTML = `
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:20px">
      ${renderDefectKPIBar(kpiSummary)}
      <div class="pi-kpi">
        <span class="pi-kpi-val" style="color:${kpis.releases_worsening > 0 ? 'var(--pi-danger)' : 'var(--pi-success)'}">${kpis.releases_worsening ?? '—'}</span>
        <span class="pi-kpi-label">RELEASES WORSENING</span>
      </div>
    </div>
    ${renderSoWhatPanel(intel, intel?.is_fallback ?? false)}
    <div class="pi-card">
      <div class="pi-card-title">RELEASE HEALTH</div>
      ${renderReleaseHealthStrip(overview?.per_release || [])}
    </div>`;
}

function _tiSetTab(tab) {
  ['overview','analytics','table'].forEach(t => {
    document.getElementById('ti-tab-' + t).style.display = t === tab ? '' : 'none';
    document.getElementById('ti-tab-btn-' + t).classList.toggle('active', t === tab);
  });

  if (tab === 'analytics' && _tiData) _tiRenderAnalytics();
  if (tab === 'table' && _tiData) _tiRenderTable();
}
```

- [ ] **Step 6: Manual test**

Click "Testing Intelligence" in the sidebar.
Expected: section loads with cross-release KPI bar + AI brief card + release health strip with one card per active release. Release cards are clickable.

- [ ] **Step 7: Commit**

```
git add platform_server/app.html
git commit -m "feat(spa): Testing Intelligence section — nav + overview tab"
```

---

## Task 11: Testing Intelligence — Analytics Tab + Defect Table Tab

**Files:**
- Modify: `platform_server/app.html`

**Interfaces:**
- Consumes: `renderDefectAnalyticsGrid`, `renderDefectTable`, `renderDefectChart` (type: `cross_release_bar`)
- Consumes: `/api/data/release-defects-v2?release=<r>` per release selector

- [ ] **Step 1: Add `_tiRenderAnalytics`**

```javascript
async function _tiRenderAnalytics() {
  const container = document.getElementById('ti-tab-analytics');
  const perRelease = _tiData?.overview?.per_release || [];
  const trendComparison = _tiData?.overview?.trend_comparison || [];

  // Release selector pills
  const releases = perRelease.map(r => r.release);
  const selectorHtml = `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:16px" id="ti-rel-selector">
    <button class="defect-view-btn active" onclick="_tiSelectRelease('__all__', this)">All Releases</button>
    ${releases.map(r => `<button class="defect-view-btn" onclick="_tiSelectRelease('${r.replace(/'/g,"\\'")}', this)">${r}</button>`).join('')}
  </div>`;

  // Cross-release comparison chart
  const crossChart = `<div class="pi-card" style="margin-bottom:16px">
    <div class="pi-card-title">CROSS-RELEASE DEFECT COMPARISON</div>
    ${renderDefectChart('cross_release_bar', trendComparison)}
  </div>`;

  container.innerHTML = selectorHtml + crossChart + `<div id="ti-analytics-detail">
    <div style="padding:24px;color:var(--pi-text-muted);text-align:center">Select a release above to view detailed analytics</div>
  </div>`;
}

async function _tiSelectRelease(release, btn) {
  document.querySelectorAll('#ti-rel-selector .defect-view-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');

  const detail = document.getElementById('ti-analytics-detail');
  if (release === '__all__') {
    detail.innerHTML = `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">Select a specific release for detailed analytics</div>`;
    return;
  }

  detail.innerHTML = `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">Loading…</div>`;
  const v2 = await fetch(`/api/data/release-defects-v2?release=${encodeURIComponent(release)}`).then(r => r.json()).catch(() => null);
  detail.innerHTML = renderDefectAnalyticsGrid(v2);
}
```

- [ ] **Step 2: Add `_tiRenderTable`**

```javascript
async function _tiRenderTable() {
  const container = document.getElementById('ti-tab-table');
  container.innerHTML = `<div style="padding:24px;color:var(--pi-text-muted);text-align:center">Loading all defects…</div>`;

  const perRelease = _tiData?.overview?.per_release || [];
  const allDefects = [];

  await Promise.all(perRelease.map(async r => {
    const v2 = await fetch(`/api/data/release-defects-v2?release=${encodeURIComponent(r.release)}`).then(res => res.json()).catch(() => null);
    if (v2?.defects) {
      v2.defects.forEach(d => { d.release = r.release; allDefects.push(d); });
    }
  }));

  container.innerHTML = renderDefectTable(allDefects, {
    jiraBase: 'https://shw-agile.atlassian.net/browse/',
    showRelease: true,
  });
}
```

- [ ] **Step 3: Manual test — full end-to-end**

1. Click Testing Intelligence → Overview tab: KPI bar, AI brief, release health strip ✓
2. Click Analytics tab: cross-release comparison chart renders; click a release pill → 7-chart grid appears for that release ✓
3. Click Defect Table tab: table loads with Release column as first column; filters work; JIRA links open correctly ✓
4. Go back to Releases → any release → Defects tab → Analytics → Table → toggle works ✓
5. Confirm no console errors in any of the above flows ✓

- [ ] **Step 4: Run full test suite**

```
python -m pytest tests/ -v
```
Expected: all existing tests still pass + new `test_defect_analytics.py` tests pass.

- [ ] **Step 5: Copy plan to docs**

```
cp "C:\Users\bpudlo\.claude\plans\we-need-to-furhter-glistening-gosling.md" "docs/superpowers/plans/2026-09-09-defects-testing-intelligence.md"
```

- [ ] **Step 6: Final commit**

```
git add platform_server/app.html docs/superpowers/plans/2026-09-09-defects-testing-intelligence.md
git commit -m "feat(spa): Testing Intelligence analytics + defect table tabs — feature complete"
```

---

## Verification Checklist

- [ ] `python -m pytest tests/shared/test_defect_analytics.py -v` — all green
- [ ] `python -m pytest tests/ -v` — no regressions
- [ ] `/api/data/release-defects` (old endpoint) still returns data — not broken
- [ ] `/api/data/release-defects-v2?release=November%202026` returns 46 defects with `distributions`, `density`, `feature_impact`, `forecast`
- [ ] `/api/data/defect-timeline?release=November%202026&days=30` returns 30-entry timeline
- [ ] `/api/testing/overview` returns `per_release`, `cross_release_kpis`, `trend_comparison`
- [ ] `/api/testing/intelligence` (POST) returns `brief`, `findings`, `actions` (or `is_fallback: true`)
- [ ] Releases → November 2026 → Defects tab: 6-card KPI bar, So What panel, Analytics/Table toggle
- [ ] Defects → Analytics: all 7 chart types render with real data
- [ ] Defects → Table: JIRA key links open `https://shw-agile.atlassian.net/browse/BDEV-XXXXX`; filters narrow rows
- [ ] Switching to a non-Defects tab restores the original 4-card KPI bar
- [ ] Sidebar → Testing Intelligence: loads without error
- [ ] Testing Intelligence → Overview: cross-release KPIs + health strip
- [ ] Testing Intelligence → Analytics: cross-release bar + per-release drill-down
- [ ] Testing Intelligence → Defect Table: Release column present, filters work
