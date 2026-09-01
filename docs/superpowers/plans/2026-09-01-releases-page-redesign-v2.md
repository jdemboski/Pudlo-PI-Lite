# Releases Page Redesign v2 — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Redesign the releases list page (DI-aesthetic cards with business-value bullets, mini pipeline funnel, risk chip) and the release detail page (Release Summary block, four tabs, Delivery Health compact row, no "Actions" zone).

**Architecture:** All UI changes in `app.html` (CSS + JS). Three new FastAPI endpoints in `platform_server.py`. AI synthesis extended in `generate_structural_findings.py` to produce `business_value_bullets`, `release_summary_bullets`, and `feature_product_map` per release, stored in the existing `release_narratives` structure. Tasks 1–4 are independent and can run in any order. Tasks 5–12 modify `app.html` and must run sequentially.

**Tech Stack:** Python 3.11, FastAPI, SQLite 3, vanilla JS (ES2020), Chart.js (already loaded), OKLCH CSS custom properties.

**Spec:** `docs/superpowers/specs/2026-09-01-releases-page-redesign-v2.md`

## Global Constraints

- All UI changes confined to `Reporting/platform_server/app.html`.
- CSS uses existing design tokens only: `--accent`, `--surface`, `--surface-2`, `--border`, `--text`, `--text-m`, `--red`, `--amber`, `--green`, `--r` (border-radius). Never hard-code colors.
- Existing `.funnel-bar` / `.funnel-seg` / `.fseg-*` classes are reused as-is for pipeline bar visuals.
- Existing `.tab-bar` / `.tab-btn` / `.tab-panel` classes are reused as-is for tab structure.
- All JIRA issue keys must be `<a href="${jiraBase}/${key}" target="_blank" rel="noopener">`.
- `jiraBase` = `state.issueMeta?.jira_base_url || 'https://shw-agile.atlassian.net/browse'`.
- AI-assigned product categories must display an `<span class="ai-badge" title="Product category inferred by AI — not sourced from JIRA">AI</span>` badge.
- Python routes follow the closure pattern: defined inside `create_app(root)`, calling a `_load_*` helper that opens/closes its own `_db_conn(root)` connection.
- DB path: `root / "shared/db/reporting.db"` via `_db_conn(root)` (already defined in both `platform_server.py` and `generate_structural_findings.py`).
- `client = 'SW'`, `account = 'BIOS'` for `issue_fix_version` / `release_mapping` queries.
- `client = 'sw_bios'`, `account = 'bios_ipp'` for `ss_ipp_row_current` queries.

---

## Task 1: Python endpoint — `/api/data/release-features`

**Files:**
- Modify: `Reporting/platform_server.py` — add `_load_release_features` helper near line 480, add route near line 4211 (after `/api/data/release-narratives`)
- Modify: `Reporting/tests/platform_server/test_intelligence_endpoint.py` — add tests

**Interfaces:**
- Produces: `GET /api/data/release-features?release=<ipp_release_name>` → `list[dict]`
- Each dict: `{issue_key: str, summary: str, status: str, status_class: str, priority: str, product_line: str | None}`
- `product_line` is `None` when `"Custom field (Product Line)"` is absent from `extras_json`; callers merge AI-assigned categories from `state.narratives[name].feature_product_map`

- [ ] **Step 1: Write the failing test**

```python
# In tests/platform_server/test_intelligence_endpoint.py

import sqlite3, tempfile, shutil
from pathlib import Path

def _make_root_with_feature_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY,
            summary TEXT,
            priority TEXT,
            active_flag INTEGER DEFAULT 1,
            extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, status TEXT,
            status_class TEXT, fix_version_name TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT
        );
        INSERT INTO issue_current VALUES
            ('BIOS-100','Lot Yield Foundation','P1',1,'{"Custom field (Product Line)":"Manufacturing"}'),
            ('BIOS-101','AP Invoice Automation','P2',1,'{}');
        INSERT INTO issue_fix_version VALUES
            ('BIOS-100','Feature','Done','done','Nov2026','SW','BIOS'),
            ('BIOS-101','Feature','In Progress','in_progress','Nov2026','SW','BIOS');
        INSERT INTO release_mapping VALUES
            ('November 2026','Nov2026','SW','BIOS');
    """)
    conn.close()
    # Minimal hub_cache so create_app doesn't error
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel_dir = root / "exec_report" / "outputs" / "payloads"
    intel_dir.mkdir(parents=True)
    (intel_dir / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_release_features_returns_features_for_release():
    root = _make_root_with_feature_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list)
        assert len(body) == 2
        keys = {r["issue_key"] for r in body}
        assert keys == {"BIOS-100", "BIOS-101"}
        bios100 = next(r for r in body if r["issue_key"] == "BIOS-100")
        assert bios100["product_line"] == "Manufacturing"
        assert body[0]["issue_key"] == "BIOS-100"   # done sorts first
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_release_features_empty_for_unknown_release():
    root = _make_root_with_feature_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=Fake+Release")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_release_features_empty_when_no_db():
    root = Path(tempfile.mkdtemp())
    try:
        pages = root / "exec_report" / "outputs" / "release_pages"
        pages.mkdir(parents=True)
        (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
        intel = root / "exec_report" / "outputs" / "payloads"
        intel.mkdir(parents=True)
        (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=November+2026")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run tests to confirm they fail**

```powershell
cd Reporting
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "release_features" -v
```

Expected: `FAILED` — `404 Not Found` or `AttributeError: module has no attribute '_load_release_features'`

- [ ] **Step 3: Add `_load_release_features` helper to `platform_server.py` (after `_load_pressure_data`)**

```python
def _load_release_features(root: Path, release: str) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT
                ifv.issue_key,
                ic.summary,
                ifv.status,
                ifv.status_class,
                ic.priority,
                json_extract(ic.extras_json, '$."Custom field (Product Line)"') AS product_line
            FROM issue_fix_version ifv
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ifv.issue_type = 'Feature'
              AND rm.ipp_release = ?
              AND ic.active_flag = 1
              AND ifv.client = 'SW'
              AND ifv.account = 'BIOS'
            ORDER BY
              CASE ifv.status_class
                WHEN 'done' THEN 5
                WHEN 'uat' THEN 4
                WHEN 'sit' THEN 3
                WHEN 'in_progress' THEN 2
                ELSE 1
              END DESC,
              ic.priority
        """, [release]).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()
```

- [ ] **Step 4: Add route inside `create_app(root)` (after `/api/data/release-narratives` at line ~4211)**

```python
    # ── /api/data/release-features ───────────────────────────────────────────

    @app.get("/api/data/release-features")
    async def api_data_release_features(release: str):
        return _load_release_features(root, release)
```

- [ ] **Step 5: Run tests — expect PASS**

```powershell
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "release_features" -v
```

- [ ] **Step 6: Commit**

```powershell
git add Reporting/platform_server.py Reporting/tests/platform_server/test_intelligence_endpoint.py
git commit -m "feat(api): add /api/data/release-features endpoint"
```

---

## Task 2: Python endpoint — `/api/data/milestones`

**Files:**
- Modify: `Reporting/platform_server.py` — add `_load_release_milestones` helper + route
- Modify: `Reporting/tests/platform_server/test_intelligence_endpoint.py` — add tests

**Interfaces:**
- Produces: `GET /api/data/milestones?release=<ipp_release_name>` → `list[dict]`
- Each dict: `{row_id, project_milestone, activity, depth_level, status, start_date, end_date, team_responsible, activity_owner, flags, percent_complete, jira_issue_keys_json}`

- [ ] **Step 1: Write the failing test**

```python
def _make_root_with_milestone_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            activity TEXT, release TEXT, team_responsible TEXT,
            activity_owner TEXT, depth_level INTEGER, status TEXT,
            start_date TEXT, end_date TEXT, project_milestone TEXT,
            percent_complete REAL, flags TEXT, archive TEXT,
            jira_issue_keys_json TEXT
        );
        INSERT INTO ss_ipp_row_current VALUES
            ('R1','sw_bios','bios_ipp','SIT 2','November 2026','Dev Team',
             'Alice',2,'At Risk','2026-10-01','2026-10-15','SIT 2',
             40.0,'late',NULL,'[]'),
            ('R2','sw_bios','bios_ipp','UAT','November 2026','QA Team',
             'Bob',2,'Not Started','2026-10-16','2026-11-01','UAT',
             0.0,NULL,NULL,'["BIOS-100"]'),
            ('R3','sw_bios','bios_ipp','Task','November 2026','Dev Team',
             'Alice',3,'In Progress','2026-10-01','2026-10-10','SIT 2',
             50.0,NULL,NULL,'[]');
    """)
    conn.close()
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel = root / "exec_report" / "outputs" / "payloads"
    intel.mkdir(parents=True)
    (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_milestones_returns_depth2_only():
    root = _make_root_with_milestone_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/milestones?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 2                        # depth_level=3 row excluded
        assert all(r["depth_level"] == 2 for r in body)
        assert body[0]["row_id"] == "R1"             # sorted by end_date ascending
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_milestones_empty_for_unknown_release():
    root = _make_root_with_milestone_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/milestones?release=Fake")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run to confirm failure**

```powershell
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "milestones" -v
```

- [ ] **Step 3: Add `_load_release_milestones` to `platform_server.py`**

```python
def _load_release_milestones(root: Path, release: str) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT
                row_id, project_milestone, activity, depth_level,
                status, start_date, end_date,
                team_responsible, activity_owner, flags,
                percent_complete, jira_issue_keys_json
            FROM ss_ipp_row_current
            WHERE depth_level = 2
              AND release = ?
              AND (archive IS NULL OR archive != 'Yes')
              AND client = 'sw_bios'
              AND account = 'bios_ipp'
            ORDER BY end_date ASC
        """, [release]).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()
```

- [ ] **Step 4: Add route inside `create_app(root)`**

```python
    # ── /api/data/milestones ─────────────────────────────────────────────────

    @app.get("/api/data/milestones")
    async def api_data_milestones(release: str):
        return _load_release_milestones(root, release)
```

- [ ] **Step 5: Run tests — expect PASS**

```powershell
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "milestones" -v
```

- [ ] **Step 6: Commit**

```powershell
git add Reporting/platform_server.py Reporting/tests/platform_server/test_intelligence_endpoint.py
git commit -m "feat(api): add /api/data/milestones endpoint"
```

---

## Task 3: Python endpoint — `/api/data/release-raid`

**Files:**
- Modify: `Reporting/platform_server.py` — add `_load_release_raid` helper + route
- Modify: `Reporting/tests/platform_server/test_intelligence_endpoint.py` — add tests

**Interfaces:**
- Produces: `GET /api/data/release-raid?release=<ipp_release_name>` → `{raid: list[dict], crs: list[dict]}`
- RAID dict: `{issue_key, issue_type, summary, status, priority, active_flag, resolved_at, pov_text}`
- CR dict: `{issue_key, issue_type, summary, status, priority, active_flag, resolved_at}`
- Includes items active OR resolved within the last 30 days

- [ ] **Step 1: Write the failing test**

```python
def _make_root_with_raid_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, summary TEXT,
            status TEXT, priority TEXT, route_bucket TEXT,
            active_flag INTEGER DEFAULT 1, resolved_at TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, fix_version_name TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE hygiene_finding (
            issue_key TEXT, client TEXT, account TEXT,
            pov_text TEXT
        );
        INSERT INTO issue_current VALUES
            ('BIOS-200','RAID - Risk','Training scope unclear','Open','P1','raid',1,NULL),
            ('BIOS-201','RAID - Action','Escalate vendor contract','Closed','P2','raid',0,
             date('now','-5 days')),
            ('BIOS-202','Change Request','Add new payroll module','Open','P2','change',1,NULL),
            ('BIOS-203','RAID - Risk','Old closed issue','Closed','P3','raid',0,
             date('now','-60 days'));
        INSERT INTO issue_fix_version VALUES
            ('BIOS-200','RAID - Risk','Nov2026','SW','BIOS'),
            ('BIOS-201','RAID - Action','Nov2026','SW','BIOS'),
            ('BIOS-202','Change Request','Nov2026','SW','BIOS'),
            ('BIOS-203','RAID - Risk','Nov2026','SW','BIOS');
        INSERT INTO release_mapping VALUES
            ('November 2026','Nov2026','SW','BIOS');
        INSERT INTO hygiene_finding VALUES
            ('BIOS-200','SW','BIOS','Training scope gap creates delivery risk for Q4.');
    """)
    conn.close()
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel = root / "exec_report" / "outputs" / "payloads"
    intel.mkdir(parents=True)
    (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_release_raid_returns_active_and_recent_closed():
    root = _make_root_with_raid_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-raid?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert "raid" in body and "crs" in body
        raid_keys = {r["issue_key"] for r in body["raid"]}
        assert "BIOS-200" in raid_keys       # active
        assert "BIOS-201" in raid_keys       # closed within 30 days
        assert "BIOS-203" not in raid_keys   # too old (60 days)
        bios200 = next(r for r in body["raid"] if r["issue_key"] == "BIOS-200")
        assert bios200["pov_text"] == "Training scope gap creates delivery risk for Q4."
        assert len(body["crs"]) == 1
        assert body["crs"][0]["issue_key"] == "BIOS-202"
    finally:
        shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run to confirm failure**

```powershell
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "release_raid" -v
```

- [ ] **Step 3: Add `_load_release_raid` to `platform_server.py`**

```python
def _load_release_raid(root: Path, release: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"raid": [], "crs": []}
    try:
        raid_rows = conn.execute("""
            SELECT
                ic.issue_key, ic.issue_type, ic.summary, ic.status,
                ic.priority, ic.active_flag, ic.resolved_at,
                hf.pov_text
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN hygiene_finding hf
              ON hf.issue_key = ic.issue_key
              AND hf.client = 'SW' AND hf.account = 'BIOS'
            WHERE ic.issue_type LIKE 'RAID - %'
              AND rm.ipp_release = ?
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND (
                ic.active_flag = 1
                OR (ic.active_flag = 0 AND ic.resolved_at >= date('now', '-30 days'))
              )
            ORDER BY ic.active_flag DESC, ic.priority
        """, [release]).fetchall()

        cr_rows = conn.execute("""
            SELECT
                ic.issue_key, ic.issue_type, ic.summary, ic.status,
                ic.priority, ic.active_flag, ic.resolved_at
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ic.route_bucket = 'change'
              AND rm.ipp_release = ?
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND (
                ic.active_flag = 1
                OR (ic.active_flag = 0 AND ic.resolved_at >= date('now', '-30 days'))
              )
            ORDER BY ic.active_flag DESC, ic.priority
        """, [release]).fetchall()

        return {
            "raid": [dict(r) for r in raid_rows],
            "crs": [dict(r) for r in cr_rows],
        }
    except Exception:
        return {"raid": [], "crs": []}
    finally:
        conn.close()
```

- [ ] **Step 4: Add route inside `create_app(root)`**

```python
    # ── /api/data/release-raid ───────────────────────────────────────────────

    @app.get("/api/data/release-raid")
    async def api_data_release_raid(release: str):
        return _load_release_raid(root, release)
```

- [ ] **Step 5: Run tests — expect PASS**

```powershell
python -m pytest tests/platform_server/test_intelligence_endpoint.py -k "release_raid" -v
```

- [ ] **Step 6: Commit**

```powershell
git add Reporting/platform_server.py Reporting/tests/platform_server/test_intelligence_endpoint.py
git commit -m "feat(api): add /api/data/release-raid endpoint"
```

---

## Task 4: AI synthesis — extend `generate_release_narratives`

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py` — add `_generate_business_value_bullets`, `_generate_release_summary_bullets`, `_assign_product_categories` helpers; extend `generate_release_narratives` to call them and merge
- Modify: `Reporting/tests/exec_report/test_generate_release_narratives.py` — add tests

**Interfaces:**
- Extends existing `release_narratives[release]` dict with three new keys:
  - `business_value_bullets: list[str]` — 3–4 bullets, ≤12 words each
  - `release_summary_bullets: list[str]` — 4–6 bullets
  - `feature_product_map: dict[str, str]` — `{issue_key: product_label}` for AI-assigned categories
- Falls back to `[]` / `{}` on any AI failure — never raises

- [ ] **Step 1: Write failing tests**

```python
# In tests/exec_report/test_generate_release_narratives.py
# (add to existing file)

from unittest.mock import MagicMock, patch
import json, sqlite3, tempfile, shutil
from pathlib import Path

# Assume the existing test file already imports generate_structural_findings
# import exec_report.scripts.generate_structural_findings as gsf
# (adjust import path to match existing test file's pattern)


def _make_root_with_features(releases: list[str]) -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY, summary TEXT,
            active_flag INTEGER DEFAULT 1, extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, fix_version_name TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT);
        CREATE TABLE cs_jira_release_pressure (
            ipp_release TEXT, client TEXT, account TEXT,
            features_total INTEGER, features_done INTEGER, features_done_pct REAL,
            features_late_stage INTEGER, bugs_critical_open INTEGER,
            cr_open INTEGER, raid_escalated INTEGER, run_ts TEXT
        );
        CREATE TABLE cross_source_qualification_latest (
            ipp_release TEXT, client TEXT, account TEXT, signal TEXT,
            ipp_completion_pct REAL, jira_done_pct REAL, delta_pct REAL, ipp_at_risk INTEGER
        );
    """)
    for rel in releases:
        slug = rel.replace(" ", "_")
        conn.execute(
            "INSERT INTO issue_current VALUES (?,?,1,?)",
            [f"BIOS-{slug}-1", f"ERP Core Functionality for {rel}", json.dumps({"Custom field (Product Line)": "Finance"})]
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES (?,?,?,?,?)",
            [f"BIOS-{slug}-1", "Feature", f"{slug}_FV", "SW", "BIOS"]
        )
        conn.execute("INSERT INTO release_mapping VALUES (?,?,?,?)", [rel, f"{slug}_FV", "SW", "BIOS"])
    conn.commit()
    conn.close()
    cache = {rel: {"release": rel, "health_label": "On Track", "update": {"at_risk": [], "accomplished": [], "actions": []}} for rel in releases}
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    return root


def test_generate_release_narratives_adds_bvb_key():
    root = _make_root_with_features(["November 2026"])
    try:
        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = '["Streamlines AP invoice processing", "Enables real-time lot yield tracking"]'
        with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
            from exec_report.scripts.generate_structural_findings import generate_release_narratives
            result = generate_release_narratives(root)
        narr = result.get("November 2026", {})
        assert "business_value_bullets" in narr
        assert isinstance(narr["business_value_bullets"], list)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_generate_release_narratives_bvb_empty_on_ai_failure():
    root = _make_root_with_features(["November 2026"])
    try:
        mock_result = MagicMock()
        mock_result.ok = False
        mock_result.content = ""
        with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
            from exec_report.scripts.generate_structural_findings import generate_release_narratives
            result = generate_release_narratives(root)
        narr = result.get("November 2026", {})
        assert narr.get("business_value_bullets") == []
        assert narr.get("release_summary_bullets") == []
        assert narr.get("feature_product_map") == {}
    finally:
        shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run to confirm failure**

```powershell
python -m pytest tests/exec_report/test_generate_release_narratives.py -k "bvb" -v
```

- [ ] **Step 3: Add system prompt constants to `generate_structural_findings.py` (near existing `_HEADLINE_SYSTEM`)**

```python
_BVB_SYSTEM = (
    "You are summarizing the business value of a software release. "
    "Given a list of feature titles, write exactly 3-4 short bullets (each ≤12 words) "
    "describing what business capabilities or outcomes will be delivered. "
    "Focus on business value and user impact, not technical implementation. "
    "Output ONLY a JSON array of strings. No preamble, no explanation."
)

_RSB_SYSTEM = (
    "You are briefing a senior stakeholder on a software release. "
    "Write 4-6 bullet points covering: feature delivery standing, open bug posture, "
    "and RAID/CR status. Frame each bullet around business impact — avoid naming "
    "people or quoting specific dates. "
    "Output ONLY a JSON array of strings. No preamble."
)

_FPM_SYSTEM = (
    "You are categorizing software features by product area. "
    "Given a list of feature summaries and a set of existing product categories, "
    "assign each feature to the most fitting category. If none fits, suggest a new "
    "short category name (≤3 words). "
    "Output ONLY a JSON object mapping feature issue_key to category string. No preamble."
)
```

- [ ] **Step 4: Add three helper functions**

Add after `generate_release_narratives` (around line 677):

```python
def _parse_json_safe(text: str):
    """Extract JSON from text that may be wrapped in fenced code blocks."""
    import re as _re
    text = text.strip()
    m = _re.search(r'```(?:json)?\s*([\s\S]+?)\s*```', text)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        return None


def _generate_business_value_bullets(
    release: str,
    feature_summaries: list[str],
    run_id: str | None = None,
) -> list[str]:
    if not feature_summaries:
        return []
    content = f"Release: {release}\nFeatures:\n" + "\n".join(f"- {s}" for s in feature_summaries[:20])
    messages = [{"role": "user", "content": content}]
    try:
        if ai_call is None:
            return []
        result = ai_call("release_value_bullets", messages, system=_BVB_SYSTEM, run_id=run_id)
        if not getattr(result, "ok", True):
            return []
        parsed = _parse_json_safe(result.content)
        if isinstance(parsed, list):
            return [str(b).strip() for b in parsed if str(b).strip()][:4]
    except Exception:
        pass
    return []


def _generate_release_summary_bullets(
    release: str,
    features: list[dict],
    pressure: dict,
    qual: dict,
    run_id: str | None = None,
) -> list[str]:
    done = sum(1 for f in features if (f.get("status_class") or "") == "done")
    total = len(features)
    p = pressure or {}
    q = qual or {}
    content_parts = [
        f"Release: {release}",
        f"Feature delivery: {done}/{total} features done" + (f", {total-done} in flight" if total > done else ""),
        f"Open critical bugs: {p.get('bugs_critical_open', 0)}",
        f"Open CRs: {p.get('cr_open', 0)}, Escalated RAID: {p.get('raid_escalated', 0)}",
        f"IPP completion: {q.get('ipp_completion_pct', 0):.0f}%, delivery done: {q.get('jira_done_pct', 0):.0f}%",
    ]
    messages = [{"role": "user", "content": "\n".join(content_parts)}]
    try:
        if ai_call is None:
            return []
        result = ai_call("release_summary_bullets", messages, system=_RSB_SYSTEM, run_id=run_id)
        if not getattr(result, "ok", True):
            return []
        parsed = _parse_json_safe(result.content)
        if isinstance(parsed, list):
            return [str(b).strip() for b in parsed if str(b).strip()][:6]
    except Exception:
        pass
    return []


def _assign_product_categories(
    release: str,
    uncategorized: list[dict],
    existing_categories: list[str],
    run_id: str | None = None,
) -> dict[str, str]:
    """Returns {issue_key: category} for features missing product_line."""
    if not uncategorized:
        return {}
    lines = [f"{f['issue_key']}: {f.get('summary','')}" for f in uncategorized[:25]]
    cats_str = ", ".join(existing_categories) if existing_categories else "none yet"
    content = (
        f"Release: {release}\n"
        f"Existing product categories: {cats_str}\n"
        f"Features to categorize:\n" + "\n".join(lines)
    )
    messages = [{"role": "user", "content": content}]
    try:
        if ai_call is None:
            return {}
        result = ai_call("feature_product_map", messages, system=_FPM_SYSTEM, run_id=run_id)
        if not getattr(result, "ok", True):
            return {}
        parsed = _parse_json_safe(result.content)
        if isinstance(parsed, dict):
            return {k: str(v) for k, v in parsed.items() if k and v}
    except Exception:
        pass
    return {}
```

- [ ] **Step 5: Extend `generate_release_narratives` to call new helpers**

Inside the loop in `generate_release_narratives` (after line 640, where `payload_parts` is built), add the feature query and new field generation. Replace the block that sets `narratives[release]` (lines 670–675) with:

```python
        # Query features for this release for value narratives
        features_for_narr: list[dict] = []
        conn_narr = _db_conn(root)
        if conn_narr:
            try:
                frows = conn_narr.execute("""
                    SELECT ifv.issue_key, ic.summary, ifv.status_class,
                           json_extract(ic.extras_json, '$."Custom field (Product Line)"') AS product_line
                    FROM issue_fix_version ifv
                    JOIN issue_current ic ON ic.issue_key = ifv.issue_key
                    JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE ifv.issue_type = 'Feature'
                      AND rm.ipp_release = ?
                      AND ic.active_flag = 1
                      AND ifv.client = 'SW' AND ifv.account = 'BIOS'
                    LIMIT 30
                """, [release]).fetchall()
                features_for_narr = [dict(r) for r in frows]
            except Exception:
                pass
            finally:
                conn_narr.close()

        feature_summaries = [f["summary"] for f in features_for_narr if f.get("summary")]

        bvb = _generate_business_value_bullets(release, feature_summaries, run_id=run_id)

        # Pressure data for summary bullets (reuse _pressure_by_release if conn available)
        conn_p = _db_conn(root)
        pressure_data: dict = {}
        qual_data: dict = {}
        if conn_p:
            try:
                pressure_data = _pressure_by_release(conn_p, [release]).get(release, {})
                qual_data = _qual_signals(conn_p, [release]).get(release, {})
            except Exception:
                pass
            finally:
                conn_p.close()

        rsb = _generate_release_summary_bullets(
            release, features_for_narr, pressure_data, qual_data, run_id=run_id
        )

        uncategorized = [f for f in features_for_narr if not f.get("product_line")]
        existing_cats = list({f["product_line"] for f in features_for_narr if f.get("product_line")})
        fpm = _assign_product_categories(release, uncategorized, existing_cats, run_id=run_id)

        narratives[release] = {
            "headline": headline,
            "at_risk_bullets": at_risk,
            "accomplished_bullets": accomplished,
            "key_ask": key_ask,
            "business_value_bullets": bvb,
            "release_summary_bullets": rsb,
            "feature_product_map": fpm,
        }
```

- [ ] **Step 6: Run all narrative tests**

```powershell
python -m pytest tests/exec_report/test_generate_release_narratives.py -v
```

Expected: all pass (existing tests + new bvb tests).

- [ ] **Step 7: Commit**

```powershell
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/tests/exec_report/test_generate_release_narratives.py
git commit -m "feat(synthesis): extend release_narratives with business_value_bullets, release_summary_bullets, feature_product_map"
```

---

## Task 5: `loadReleases()` update + CSS additions

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: existing `state.funnel` (array from `/api/data/funnel`)
- Produces: `state.funnel` populated for all releases (not just near-term); new CSS classes available for Tasks 6–11

- [ ] **Step 1: Add `/api/data/funnel` (all releases) to `loadReleases()` fetch block**

In `loadReleases()` (line ~3059), inside the `if (!state.qual)` block, add `get('/api/data/funnel')` to the `Promise.all` array and assign `state.relFunnel`:

```javascript
// Find this line in the Promise.all array:
      get('/api/data/decisions'),
// Add after it:
      get('/api/data/funnel'),
// Then in the destructure:
    const [qual, pressure, status, watch, blurbs, yesterday, narratives, escalations, ktk, decisions, relFunnel] = await Promise.all([...]);
// And assign:
    state.relFunnel = relFunnel || [];
```

Note: `state.funnel` is used by DI and is keyed to near-term releases. Use `state.relFunnel` for the releases page to avoid clobbering the DI funnel. Update the releases page to look up from `state.relFunnel`.

- [ ] **Step 2: Add CSS to `app.html` (in the CSS block, near existing `.release-card` rules)**

```css
/* ── Releases page v2 ─────────────────────────────────────────────────── */
.rel-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 16px; }
@media (max-width: 900px) { .rel-grid { grid-template-columns: 1fr; } }

.rel-card-v2 { min-height: 210px; display: flex; flex-direction: column; }
.rel-card-v2 .rel-verdict { display: flex; align-items: center; justify-content: space-between; }
.rel-risk-chip { font-size: 10px; font-weight: 600; color: oklch(1 0 0 / 0.85); }

.rel-value-bullets { list-style: none; padding: 0; margin: 6px 0 8px; }
.rel-value-bullets li { font-size: 12px; color: var(--text-m); padding: 2px 0; line-height: 1.4; }
.rel-value-bullets li::before { content: "·"; margin-right: 6px; color: var(--text-m); }

/* AI-provenance badge — used on cards and in detail tabs */
.ai-badge {
  display: inline-block; font-size: 9px; font-weight: 700;
  background: oklch(from var(--accent) l c h / 0.12);
  color: var(--accent); border-radius: 3px; padding: 1px 4px;
  margin-left: 4px; vertical-align: middle; cursor: default;
  font-family: "DM Mono", monospace;
}

/* Detail page layout */
.rel-detail-wrap { padding: 4px 0 32px; max-width: 1100px; }
.rel-detail-header { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
.rel-back-btn {
  font-size: 12px; font-weight: 600; color: var(--text-m);
  background: none; border: 1px solid var(--border); border-radius: var(--r);
  padding: 4px 10px; cursor: pointer; transition: color 120ms, border-color 120ms;
}
.rel-back-btn:hover { color: var(--text); border-color: var(--text-m); }
.rel-detail-name { font-size: 18px; font-weight: 700; color: var(--text); flex: 1; }
.rel-full-report-link { font-size: 12px; color: var(--accent); text-decoration: none; margin-left: auto; }
.rel-full-report-link:hover { text-decoration: underline; }

/* Release Summary block */
.rel-summary-block {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r); padding: 14px 16px; margin-bottom: 16px;
}
.rel-summary-title { font-size: 10px; font-weight: 800; text-transform: uppercase;
  letter-spacing: .07em; color: var(--text-m); margin-bottom: 8px; }
.rel-summary-bullets { list-style: none; padding: 0; margin: 0; }
.rel-summary-bullets li { font-size: 13px; color: var(--text); padding: 3px 0; line-height: 1.5; }
.rel-summary-bullets li::before { content: "·"; margin-right: 8px; color: var(--accent); font-weight: 800; }

/* Delivery Health compact row */
.rel-health-row {
  display: flex; gap: 12px; margin-bottom: 16px; flex-wrap: wrap;
}
.rel-health-kpi {
  flex: 1; min-width: 100px; background: var(--surface);
  border: 1px solid var(--border); border-radius: var(--r);
  padding: 10px 14px; display: flex; flex-direction: column; gap: 3px;
}
.rel-health-val { font-size: 20px; font-weight: 800; font-variant-numeric: tabular-nums; color: var(--text); }
.rel-health-lbl { font-size: 9px; font-weight: 700; text-transform: uppercase;
  letter-spacing: .07em; color: var(--text-m); }
.rel-health-val.is-red { color: var(--red); }
.rel-health-val.is-green { color: var(--green); }
.rel-health-val.is-amber { color: var(--amber); }

/* Detail tab panels */
.rel-tab-panel { padding-top: 16px; }
.rel-loading { font-size: 13px; color: var(--text-m); padding: 24px 0; }

/* Features tab */
.rel-features-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 20px; }
@media (max-width: 700px) { .rel-features-grid { grid-template-columns: 1fr; } }
.rel-features-visual-card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r); padding: 14px 16px;
}
.rel-features-visual-title { font-size: 10px; font-weight: 800; text-transform: uppercase;
  letter-spacing: .07em; color: var(--text-m); margin-bottom: 10px; }
.rel-feature-row {
  display: grid; grid-template-columns: 90px 1fr 80px 80px 70px;
  gap: 8px; align-items: center; padding: 6px 0;
  border-bottom: 1px solid var(--border); font-size: 12px;
}
.rel-feature-row:last-child { border-bottom: none; }
.rel-feature-key a { color: var(--accent); text-decoration: none; font-weight: 600; }
.rel-feature-key a:hover { text-decoration: underline; }
.rel-product-label { font-size: 11px; color: var(--text-m); }

/* RAID/CR items */
.rel-raid-item {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r); padding: 12px 14px; margin-bottom: 8px;
}
.rel-raid-header { display: flex; align-items: center; gap: 8px; margin-bottom: 4px; flex-wrap: wrap; }
.rel-raid-key a { font-size: 12px; font-weight: 700; color: var(--accent); text-decoration: none; }
.rel-raid-key a:hover { text-decoration: underline; }
.rel-raid-type { font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: .06em; background: var(--surface-2); color: var(--text-m);
  border-radius: 3px; padding: 1px 5px; }
.rel-raid-pov { font-size: 12px; color: var(--text-m); margin-top: 4px; font-style: italic; }
.rel-raid-summary { font-size: 13px; color: var(--text); }

/* Milestones */
.rel-milestone-strip { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
.rel-milestone-chip { font-size: 11px; font-weight: 600; border-radius: 4px; padding: 3px 8px; }
.rel-milestone-chip.mc-complete { background: oklch(from var(--green) l c h / 0.12); color: var(--green); }
.rel-milestone-chip.mc-at-risk  { background: oklch(from var(--red) l c h / 0.12);   color: var(--red); }
.rel-milestone-chip.mc-in-progress { background: oklch(from var(--accent) l c h / 0.12); color: var(--accent); }
.rel-milestone-chip.mc-not-started { background: var(--surface-2); color: var(--text-m); }
.rel-milestone-row {
  display: grid; grid-template-columns: 140px 1fr 100px 90px 90px 70px;
  gap: 8px; align-items: start; padding: 8px 0;
  border-bottom: 1px solid var(--border); font-size: 12px;
}
.rel-milestone-row:last-child { border-bottom: none; }
.rel-milestone-row.is-overdue { border-left: 3px solid var(--red); padding-left: 8px; }
.rel-milestone-flag { font-size: 10px; font-weight: 700; background: oklch(from var(--amber) l c h / 0.15);
  color: var(--amber); border-radius: 3px; padding: 1px 5px; }
```

- [ ] **Step 3: Verify server starts without errors**

```powershell
cd Reporting
python platform_server.py --root . &
Start-Sleep -Seconds 3
Invoke-WebRequest http://localhost:8000/api/data/releases | Select-Object StatusCode
Stop-Process -Name python -ErrorAction SilentlyContinue
```

Expected: StatusCode 200.

- [ ] **Step 4: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): add funnel fetch to loadReleases and release page v2 CSS"
```

---

## Task 6: `_renderReleaseCard()` rewrite + `_renderMiniFunnel()` helper

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `state.relFunnel` (array), `state.narratives[name].business_value_bullets`, `state.pressure` (via pressureMap), `state.watch`
- Produces: updated `_renderReleaseCard(r, pressureMap, watchMap)` returning HTML string; new `_renderMiniFunnel(f)` helper

- [ ] **Step 1: Add `_renderMiniFunnel` helper (before `_renderReleaseCard`)**

```javascript
function _renderMiniFunnel(f) {
  const total = f.total || 1;
  const STAGES = [
    {key:'backlog',    label:'Backlog'},
    {key:'in_progress',label:'In Progress'},
    {key:'sit',        label:'SIT'},
    {key:'uat',        label:'UAT'},
    {key:'done',       label:'Done'},
  ];
  let bottleneckKey = null, bottleneckShare = 0;
  for (const s of ['in_progress','sit','uat']) {
    const share = total ? (f[s]||0) / total : 0;
    if (share > bottleneckShare) { bottleneckShare = share; bottleneckKey = s; }
  }
  const isBottleneck = bottleneckShare >= 0.35;

  const segs = STAGES.map(s => {
    const n = f[s.key] || 0;
    const pct = total ? (n / total * 100).toFixed(1) : 0;
    if (pct <= 0) return '';
    const warn = isBottleneck && s.key === bottleneckKey;
    return `<div class="funnel-seg fseg-${s.key}${warn?' fseg-bottleneck':''}" style="width:${pct}%" title="${s.label}: ${n}"></div>`;
  }).join('');

  const legend = STAGES.filter(s => (f[s.key]||0) > 0).map(s =>
    `<span class="funnel-legend-item"><span class="funnel-dot fseg-${s.key}"></span>${s.label} <b>${f[s.key]||0}</b></span>`
  ).join('');

  const bnTag = isBottleneck
    ? `<span style="font-size:10px;color:var(--amber);margin-left:8px">⚠ ${STAGES.find(s=>s.key===bottleneckKey).label} bottleneck</span>`
    : '';

  return `<div style="margin:8px 0 2px">
    <div class="funnel-bar">${segs}</div>
    <div class="funnel-legend" style="margin-top:5px">${legend}${bnTag}</div>
  </div>`;
}
```

- [ ] **Step 2: Replace `_renderReleaseCard` with the new version**

Locate the existing function at line ~3829 and replace it entirely:

```javascript
function _renderReleaseCard(r, pressureMap, watchMap) {
  const name = r.ipp_release;
  const apiRel = (state.releaseHrefs||[]).find(x => x.release === name) || {};
  const narrative = state.narratives?.[name] || {};
  const pressure = pressureMap?.[name] || {};
  const watch = watchMap?.[name] || {};
  const funnel = (state.relFunnel||[]).find(f => f.release === name) || {};

  const sig = r.signal || 'no_match';
  const health = apiRel.health ||
    (sig==='significant_gap'?'red': (sig==='aligned'||sig==='ipp_ahead')?'green':'amber');
  const healthLabel = {red:'At Risk',amber:'Caution',green:'On Track',grey:'No Data'}[health]||'Caution';

  const raidN = pressure.raid_open || 0;
  const crN   = pressure.cr_open   || 0;
  const riskParts = [raidN && `${raidN} RAID`, crN && `${crN} CRs`].filter(Boolean);
  const riskChip = riskParts.length
    ? `<span class="rel-risk-chip">${riskParts.join(' · ')}</span>` : '';

  const bullets = narrative.business_value_bullets || [];
  const bulletsHtml = bullets.length
    ? `<ul class="rel-value-bullets">${bullets.map(b=>`<li>${esc(b)}</li>`).join('')}</ul>`
    : '';

  const funnelHtml = (funnel.total||0) > 0 ? _renderMiniFunnel(funnel) : '';

  const pct   = r.ipp_completion_pct || 0;
  const delta = watch.trend_pts || '';
  const deltaHtml = delta
    ? `<span style="font-size:11px;margin-left:6px;color:${delta.startsWith('+')?'var(--green)':'var(--red)'}">${delta}pp</span>` : '';

  const HEALTH_BG = {
    red:   'background:oklch(from var(--red) l c h / 0.85)',
    amber: 'background:oklch(from var(--amber) l c h / 0.85)',
    green: 'background:oklch(from var(--green) l c h / 0.85)',
    grey:  'background:var(--text-m)',
  };
  const HEALTH_BAR = {red:'var(--red)',amber:'var(--amber)',green:'var(--green)',grey:'var(--border)'};
  const bgStyle = HEALTH_BG[health] || HEALTH_BG.amber;
  const barColor = HEALTH_BAR[health] || HEALTH_BAR.amber;

  return `
    <div class="release-card rel-card-v2" onclick="openRelease('${esc(name)}')">
      <div class="rel-verdict" style="${bgStyle};padding:8px 16px 10px;margin:-16px -16px 12px;border-radius:8px 8px 0 0">
        <span style="font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.07em;color:#fff">${healthLabel}</span>
        ${riskChip}
      </div>
      <div style="font-size:15px;font-weight:700;color:var(--text);margin-bottom:2px">${esc(name)}</div>
      ${bulletsHtml}
      ${funnelHtml}
      <div style="margin-top:8px">
        <div class="rel-two-seg-track">
          <div class="rel-two-seg-done" style="width:${pct}%;background:${barColor}"></div>
        </div>
        <div style="font-size:11px;color:var(--text-m);margin-top:4px">
          ${pct}% complete${deltaHtml}
        </div>
      </div>
    </div>`;
}
```

- [ ] **Step 3: Update `_buildReleaseSectionsHtml` (or wherever cards are rendered into a grid) to use `.rel-grid` wrapper**

Find where release cards are wrapped and change the container class from whatever it currently is to `rel-grid`:

```javascript
// Find the section that wraps multiple _renderReleaseCard() calls:
// Change: `<div class="releases-list">` (or similar)
// To:
`<div class="rel-grid">`
```

- [ ] **Step 4: Verify in browser — open the Releases tab, cards should appear in 2-column grid with bullets and funnel bar**

```powershell
python platform_server.py --root .
# Open http://localhost:8000 in browser, navigate to Releases tab
```

Check: 2-column grid, larger cards, value bullets (or empty state if pipeline not run), mini funnel bar visible, risk chip in verdict strip.

- [ ] **Step 5: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): release card v2 — 2-col grid, value bullets, mini funnel, risk chip"
```

---

## Task 7: `showReleaseDetail()` — header, Release Summary, Delivery Health, tab scaffold

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `state.narratives[name]`, `state.releaseHrefs`, `state.qual`, `state.watch`, `state.pressure`
- Produces: `showReleaseDetail(name)` function; `_relDetailTab(tabId, btn)` tab-switcher; `showReleaseList()` back function; tab panels `#rel-tab-trends`, `#rel-tab-features`, `#rel-tab-risks`, `#rel-tab-milestones` rendered as empty/loading placeholders ready for Tasks 8–11

- [ ] **Step 1: Confirm `showReleaseList()` exists at line ~4981 — do not replace it**

```powershell
Select-String -Pattern "function showReleaseList" Reporting/platform_server/app.html
```

Expected output: `app.html:4981:function showReleaseList() {`. This function already exists from the v1 implementation with full tab/filter/scope logic. No changes needed — `showReleaseDetail`'s back button already calls it correctly.

- [ ] **Step 3: Add `_relDetailTab` tab-switcher**

```javascript
function _relDetailTab(tabId, btn) {
  document.querySelectorAll('.rel-detail-wrap .tab-btn').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.rel-tab-panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  const panel = document.getElementById('rel-tab-' + tabId);
  if (panel) panel.classList.add('active');
}
```

- [ ] **Step 4: Add `showReleaseDetail(name)`**

```javascript
function showReleaseDetail(name) {
  const narrative = state.narratives?.[name] || {};
  const apiRel    = (state.releaseHrefs||[]).find(x => x.release === name) || {};
  const qual      = (state.qual||[]).find(q => q.ipp_release === name) || {};
  const watch     = (state.watch||{})[name] || {};
  const pressure  = {};
  for (const p of (state.pressure||[])) if (p.ipp_release === name) Object.assign(pressure, p);

  const health      = apiRel.health || 'amber';
  const healthLabel = {red:'At Risk',amber:'Caution',green:'On Track',grey:'No Data'}[health]||'Caution';
  const HEALTH_BG   = {red:'var(--red)',amber:'var(--amber)',green:'var(--green)',grey:'var(--text-m)'};
  const completionPct   = Math.round(qual.ipp_completion_pct || 0);
  const jiraDonePct     = Math.round(qual.jira_done_pct || 0);
  const overdueCount    = qual.ipp_at_risk || 0;
  const trendPts        = watch.trend_pts || '—';
  const trendColor      = trendPts.startsWith('+') ? 'is-green' : trendPts.startsWith('-') ? 'is-red' : '';

  const summaryBullets  = narrative.release_summary_bullets || [];
  const summaryHtml     = summaryBullets.length
    ? `<ul class="rel-summary-bullets">${summaryBullets.map(b=>`<li>${esc(b)}</li>`).join('')}</ul>`
    : `<p style="font-size:13px;color:var(--text-m);margin:0">Summary not yet generated — run the synthesis pipeline.</p>`;

  const href = apiRel.href;

  document.getElementById('releases-content').innerHTML = `
    <div class="rel-detail-wrap">
      <div class="rel-detail-header">
        <button class="rel-back-btn" onclick="showReleaseList()">← Releases</button>
        <span class="health-badge" style="background:${HEALTH_BG[health]};color:#fff;font-size:10px;font-weight:800;padding:3px 8px;border-radius:4px;text-transform:uppercase">${healthLabel}</span>
        <span class="rel-detail-name">${esc(name)}</span>
        ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener" class="rel-full-report-link">Open full report ↗</a>` : ''}
      </div>

      <div class="rel-summary-block">
        <div class="rel-summary-title">Key things to know</div>
        ${summaryHtml}
      </div>

      <div class="rel-health-row">
        <div class="rel-health-kpi">
          <span class="rel-health-val">${completionPct}%</span>
          <span class="rel-health-lbl">IPP Complete</span>
        </div>
        <div class="rel-health-kpi">
          <span class="rel-health-val">${jiraDonePct}%</span>
          <span class="rel-health-lbl">JIRA Done</span>
        </div>
        <div class="rel-health-kpi">
          <span class="rel-health-val ${overdueCount > 0 ? 'is-red' : ''}">${overdueCount}</span>
          <span class="rel-health-lbl">Overdue Milestones</span>
        </div>
        <div class="rel-health-kpi">
          <span class="rel-health-val ${trendColor}">${trendPts}${trendPts !== '—' ? 'pp' : ''}</span>
          <span class="rel-health-lbl">Completion Trend</span>
        </div>
      </div>

      <div class="tab-bar">
        <button class="tab-btn active" onclick="_relDetailTab('trends',this)">Delivery Artifact Trends</button>
        <button class="tab-btn" onclick="_relDetailTab('features',this)">Release Features</button>
        <button class="tab-btn" onclick="_relDetailTab('risks',this)">Risks &amp; CRs</button>
        <button class="tab-btn" onclick="_relDetailTab('milestones',this)">Milestones</button>
      </div>

      <div id="rel-tab-trends" class="tab-panel active rel-tab-panel">
        <div class="rel-loading">Loading trends…</div>
      </div>
      <div id="rel-tab-features" class="tab-panel rel-tab-panel">
        <div class="rel-loading">Loading features…</div>
      </div>
      <div id="rel-tab-risks" class="tab-panel rel-tab-panel">
        <div class="rel-loading">Loading risks &amp; CRs…</div>
      </div>
      <div id="rel-tab-milestones" class="tab-panel rel-tab-panel">
        <div class="rel-loading">Loading milestones…</div>
      </div>
    </div>`;

  // Store release name for tab loaders
  document.getElementById('releases-content').dataset.release = name;

  // Kick off tab content in parallel (Tasks 8–11 fill these)
  _loadTrendsTab(name);
  _loadFeaturesTab(name);
  _loadRisksTab(name);
  _loadMilestonesTab(name);
}
```

Add stub implementations so the page doesn't error before Tasks 8–11:

```javascript
function _loadTrendsTab(name) { /* Task 8 */ }
function _loadFeaturesTab(name) { /* Task 9 */ }
function _loadRisksTab(name) { /* Task 10 */ }
function _loadMilestonesTab(name) { /* Task 11 */ }
```

- [ ] **Step 5: Verify in browser — click a release card, detail panel opens with header, summary, health row, four tabs**

```powershell
python platform_server.py --root .
```

Check: ← Releases button works, four tabs visible, all tab panels show "Loading…" placeholder.

- [ ] **Step 6: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): release detail page scaffold — header, summary, health row, tab structure"
```

---

## Task 8: Delivery Artifact Trends tab

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `state.relFunnel` (for this release), `state.watch[name]` (trend_pts history — note: currently a single value; use it to construct a 1-point sparkline; if a `/api/data/release-watch-history` endpoint exists in future this becomes a full chart)
- Produces: `_loadTrendsTab(name)` populates `#rel-tab-trends`

- [ ] **Step 1: Replace the `_loadTrendsTab` stub**

```javascript
function _loadTrendsTab(name) {
  const panel = document.getElementById('rel-tab-trends');
  if (!panel) return;

  const funnel = (state.relFunnel||[]).find(f => f.release === name) || {};
  const watch  = (state.watch||{})[name] || {};
  const qual   = (state.qual||[]).find(q => q.ipp_release === name) || {};

  const funnelHtml = (funnel.total||0) > 0
    ? `<div class="rel-features-visual-card">
        <div class="rel-features-visual-title">Feature Pipeline</div>
        <div class="funnel-wrap" style="padding:0">${_renderFullFunnelRow(funnel, name)}</div>
       </div>`
    : '';

  const ippPct    = Math.round(qual.ipp_completion_pct || 0);
  const jiraPct   = Math.round(qual.jira_done_pct || 0);
  const trendPts  = watch.trend_pts || null;
  const trendHtml = trendPts
    ? `<div class="rel-features-visual-card">
        <div class="rel-features-visual-title">Completion Trend</div>
        <div style="font-size:13px;color:var(--text-m);padding:8px 0">
          IPP: <b style="color:var(--text)">${ippPct}%</b> &nbsp;·&nbsp;
          JIRA Done: <b style="color:var(--text)">${jiraPct}%</b> &nbsp;·&nbsp;
          Since last run: <b style="color:${trendPts.startsWith('+')?'var(--green)':'var(--red)'}">${trendPts}pp</b>
        </div>
       </div>`
    : '';

  panel.innerHTML = `
    <div class="rel-features-grid">
      ${funnelHtml}
      ${trendHtml}
    </div>
    <p style="font-size:11px;color:var(--text-m);margin-top:8px">
      Full trend charts available when release watch history snapshots are populated.
    </p>`;
}

function _renderFullFunnelRow(f, releaseName) {
  // Reuses the same rendering logic as buildPipelineFunnel but for a single release
  const total = f.total || 1;
  const STAGES = [
    {key:'backlog',    label:'Backlog'},
    {key:'in_progress',label:'In Progress'},
    {key:'sit',        label:'SIT'},
    {key:'uat',        label:'UAT'},
    {key:'done',       label:'Done'},
  ];
  let bottleneckKey = null, bottleneckShare = 0;
  for (const s of ['in_progress','sit','uat']) {
    const share = f.total ? (f[s]||0) / f.total : 0;
    if (share > bottleneckShare) { bottleneckShare = share; bottleneckKey = s; }
  }
  const isBottleneck = bottleneckShare >= 0.35;
  const segs = STAGES.map(s => {
    const n = f[s.key]||0; if (!n) return '';
    const pct = f.total ? (n/f.total*100) : 0;
    const warn = isBottleneck && s.key === bottleneckKey;
    return `<div class="funnel-seg fseg-${s.key}${warn?' fseg-bottleneck':''}" style="width:${pct}%" title="${s.label}: ${n}"></div>`;
  }).join('');
  const legend = STAGES.filter(s=>(f[s.key]||0)>0).map(s =>
    `<span class="funnel-legend-item"><span class="funnel-dot fseg-${s.key}"></span>${s.label} <b>${f[s.key]||0}</b></span>`
  ).join('');
  const bnTag = isBottleneck
    ? `<span class="funnel-bottleneck-tag">⚠ ${STAGES.find(s=>s.key===bottleneckKey).label} holds ${Math.round(bottleneckShare*100)}% of this release</span>`
    : '';
  return `<div class="funnel-release">
    <div class="funnel-name-row">${bnTag}</div>
    <div class="funnel-bar">${segs}</div>
    <div class="funnel-legend">${legend}</div>
  </div>`;
}
```

- [ ] **Step 2: Verify in browser — click a release, Delivery Artifact Trends tab shows funnel + trend KPIs**

```powershell
python platform_server.py --root .
```

- [ ] **Step 3: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): Delivery Artifact Trends tab — funnel + trend KPIs"
```

---

## Task 9: Release Features tab

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `GET /api/data/release-features?release=X` (Task 1), `state.narratives[name].feature_product_map` (Task 4), `state.issueMeta?.jira_base_url`
- Produces: `_loadFeaturesTab(name)` populates `#rel-tab-features`

- [ ] **Step 1: Replace the `_loadFeaturesTab` stub**

```javascript
async function _loadFeaturesTab(name) {
  const panel = document.getElementById('rel-tab-features');
  if (!panel) return;

  // Ensure issueMeta is loaded for JIRA base URL
  if (!state.issueMeta) {
    try { state.issueMeta = await get('/api/data/issue-meta'); } catch(e) { state.issueMeta = {}; }
  }
  const jiraBase = state.issueMeta?.jira_base_url || 'https://shw-agile.atlassian.net/browse';

  let features = [];
  try { features = await get(`/api/data/release-features?release=${encodeURIComponent(name)}`); }
  catch(e) {}

  if (!features.length) {
    panel.innerHTML = `<p class="rel-loading">No features found for this release.</p>`;
    return;
  }

  // Merge AI-assigned product categories
  const fpm = state.narratives?.[name]?.feature_product_map || {};
  const featuresWithProduct = features.map(f => ({
    ...f,
    product_label: f.product_line || fpm[f.issue_key] || null,
    product_ai: !f.product_line && !!fpm[f.issue_key],
  }));

  // Build "by product" breakdown
  const byProduct = {};
  for (const f of featuresWithProduct) {
    const cat = f.product_label || '(Uncategorized)';
    const entry = byProduct[cat] || (byProduct[cat] = {total:0, done:0, uat:0, sit:0, in_progress:0, backlog:0, ai: f.product_ai && !f.product_line});
    entry.total++;
    const sc = f.status_class || 'backlog';
    if (entry[sc] !== undefined) entry[sc]++;
  }

  const productRows = Object.entries(byProduct)
    .sort((a,b) => b[1].total - a[1].total)
    .map(([cat, d]) => {
      const aiTag = d.ai ? `<span class="ai-badge" title="Product category inferred by AI — not sourced from JIRA">AI</span>` : '';
      const stages = ['done','uat','sit','in_progress','backlog'].map(s =>
        d[s] ? `<span style="font-size:11px;color:var(--text-m)">${{done:'Done',uat:'UAT',sit:'SIT',in_progress:'In Progress',backlog:'Backlog'}[s]}: <b style="color:var(--text)">${d[s]}</b></span>` : ''
      ).filter(Boolean).join(' · ');
      return `<div style="padding:6px 0;border-bottom:1px solid var(--border);font-size:13px">
        <b>${esc(cat)}</b>${aiTag} — ${d.total} features &nbsp; ${stages}
      </div>`;
    }).join('');

  // Feature list
  const featureList = featuresWithProduct.map(f => {
    const statusColors = {done:'var(--green)',uat:'var(--green)',sit:'var(--accent)',in_progress:'var(--accent)',backlog:'var(--text-m)'};
    const sc = f.status_class || 'backlog';
    const aiTag = f.product_ai
      ? `<span class="ai-badge" title="Product category inferred by AI — not sourced from JIRA">AI</span>` : '';
    return `<div class="rel-feature-row">
      <span class="rel-feature-key"><a href="${jiraBase}/${esc(f.issue_key)}" target="_blank" rel="noopener">${esc(f.issue_key)}</a></span>
      <span style="font-size:12px;color:var(--text)">${esc(f.summary||'')}</span>
      <span style="font-size:11px;color:${statusColors[sc]||'var(--text-m)'}">${esc(f.status||'')}</span>
      <span class="rel-product-label">${f.product_label ? esc(f.product_label) : '<span style="color:var(--text-m);font-style:italic">—</span>'}${aiTag}</span>
      <span style="font-size:11px;color:var(--text-m)">${esc(f.priority||'')}</span>
    </div>`;
  }).join('');

  const featureHeader = `<div class="rel-feature-row" style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--text-m);border-bottom:2px solid var(--border)">
    <span>Issue</span><span>Summary</span><span>Status</span><span>Product</span><span>Priority</span>
  </div>`;

  panel.innerHTML = `
    <div class="rel-features-grid">
      <div class="rel-features-visual-card">
        <div class="rel-features-visual-title">Business Value by Product</div>
        ${productRows || '<p style="font-size:12px;color:var(--text-m)">No product data available.</p>'}
      </div>
      <div class="rel-features-visual-card">
        <div class="rel-features-visual-title">Feature Summary</div>
        <div style="font-size:13px;color:var(--text-m)">
          ${features.length} total features ·
          ${featuresWithProduct.filter(f=>f.status_class==='done').length} done ·
          ${featuresWithProduct.filter(f=>['uat','sit'].includes(f.status_class)).length} late-stage ·
          ${featuresWithProduct.filter(f=>['in_progress','backlog'].includes(f.status_class||'backlog')).length} early-stage
        </div>
      </div>
    </div>
    <div style="margin-top:16px">
      <div style="font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.07em;color:var(--text-m);margin-bottom:8px">All Features</div>
      ${featureHeader}
      ${featureList}
    </div>`;
}
```

- [ ] **Step 2: Verify in browser — Release Features tab shows product breakdown and feature list; AI badge appears on AI-categorized items**

- [ ] **Step 3: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): Release Features tab — product breakdown, feature list, AI badge"
```

---

## Task 10: Risks & CRs tab

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `GET /api/data/release-raid?release=X` (Task 3), `state.issueMeta?.jira_base_url`
- Produces: `_loadRisksTab(name)` populates `#rel-tab-risks`

- [ ] **Step 1: Replace the `_loadRisksTab` stub**

```javascript
async function _loadRisksTab(name) {
  const panel = document.getElementById('rel-tab-risks');
  if (!panel) return;

  if (!state.issueMeta) {
    try { state.issueMeta = await get('/api/data/issue-meta'); } catch(e) { state.issueMeta = {}; }
  }
  const jiraBase = state.issueMeta?.jira_base_url || 'https://shw-agile.atlassian.net/browse';

  let data = {raid:[], crs:[]};
  try { data = await get(`/api/data/release-raid?release=${encodeURIComponent(name)}`); }
  catch(e) {}

  const PRIORITY_COLOR = {'P0':'var(--red)','P1':'var(--red)','P2':'var(--amber)','P3':'var(--text-m)','P4':'var(--text-m)'};

  function renderItems(items) {
    if (!items.length) return `<p style="font-size:13px;color:var(--text-m);padding:12px 0">No items found.</p>`;
    return items.map(it => {
      const closedBadge = it.active_flag === 0
        ? `<span style="font-size:10px;background:var(--surface-2);color:var(--text-m);border-radius:3px;padding:1px 5px">Closed</span>` : '';
      const prioColor = PRIORITY_COLOR[it.priority] || 'var(--text-m)';
      return `<div class="rel-raid-item">
        <div class="rel-raid-header">
          <span class="rel-raid-key"><a href="${jiraBase}/${esc(it.issue_key)}" target="_blank" rel="noopener">${esc(it.issue_key)}</a></span>
          <span class="rel-raid-type">${esc(it.issue_type||'')}</span>
          <span style="font-size:11px;color:${prioColor};font-weight:700">${esc(it.priority||'')}</span>
          <span style="font-size:11px;color:var(--text-m)">${esc(it.status||'')}</span>
          ${closedBadge}
        </div>
        <div class="rel-raid-summary">${esc(it.summary||'')}</div>
        ${it.pov_text ? `<div class="rel-raid-pov">${esc(it.pov_text)}</div>` : ''}
      </div>`;
    }).join('');
  }

  const sectionHeader = (title, count) =>
    `<div style="font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.07em;color:var(--text-m);margin:${count?'0':'0'} 0 10px;padding-bottom:6px;border-bottom:2px solid var(--border)">${title} <span style="font-weight:400">(${count})</span></div>`;

  panel.innerHTML = `
    <div style="margin-bottom:24px">
      ${sectionHeader('RAID Items', data.raid.length)}
      ${renderItems(data.raid)}
    </div>
    <div>
      ${sectionHeader('Change Requests', data.crs.length)}
      ${renderItems(data.crs)}
    </div>`;
}
```

- [ ] **Step 2: Verify in browser — Risks & CRs tab shows RAID items and CRs; JIRA keys are clickable links**

- [ ] **Step 3: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): Risks & CRs tab — RAID items and CRs with clickable JIRA links"
```

---

## Task 11: Milestones tab

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `GET /api/data/milestones?release=X` (Task 2)
- Produces: `_loadMilestonesTab(name)` populates `#rel-tab-milestones`

- [ ] **Step 1: Replace the `_loadMilestonesTab` stub**

```javascript
async function _loadMilestonesTab(name) {
  const panel = document.getElementById('rel-tab-milestones');
  if (!panel) return;

  let milestones = [];
  try { milestones = await get(`/api/data/milestones?release=${encodeURIComponent(name)}`); }
  catch(e) {}

  if (!milestones.length) {
    panel.innerHTML = `<p class="rel-loading">No milestone rows found for this release.</p>`;
    return;
  }

  // Status breakdown
  const counts = {Complete:0,'At Risk':0,'In Progress':0,'Not Started':0, Other:0};
  for (const m of milestones) {
    const s = m.status || 'Other';
    if (s in counts) counts[s]++; else counts.Other++;
  }
  const stripChips = [
    counts.Complete     && `<span class="rel-milestone-chip mc-complete">Complete: ${counts.Complete}</span>`,
    counts['At Risk']   && `<span class="rel-milestone-chip mc-at-risk">At Risk: ${counts['At Risk']}</span>`,
    counts['In Progress']&&`<span class="rel-milestone-chip mc-in-progress">In Progress: ${counts['In Progress']}</span>`,
    counts['Not Started']&&`<span class="rel-milestone-chip mc-not-started">Not Started: ${counts['Not Started']}</span>`,
    counts.Other        && `<span class="rel-milestone-chip mc-not-started">Other: ${counts.Other}</span>`,
  ].filter(Boolean).join('');

  const today = new Date().toISOString().slice(0,10);

  const rows = milestones.map(m => {
    const isOverdue = m.end_date && m.end_date < today && m.status !== 'Complete';
    const flagHtml  = m.flags ? `<span class="rel-milestone-flag">${esc(m.flags)}</span>` : '';
    const STATUS_COLOR = {'Complete':'var(--green)','At Risk':'var(--red)','In Progress':'var(--accent)','Not Started':'var(--text-m)'};
    const statusColor = STATUS_COLOR[m.status] || 'var(--text-m)';
    return `<div class="rel-milestone-row${isOverdue?' is-overdue':''}">
      <span style="font-size:12px;font-weight:700;color:var(--text)">${esc(m.project_milestone||'')}</span>
      <span style="font-size:12px;color:var(--text)">${esc(m.activity||'')}</span>
      <span style="font-size:11px;color:${statusColor};font-weight:600">${esc(m.status||'')}</span>
      <span style="font-size:11px;color:var(--text-m)">${esc(m.end_date||'—')}</span>
      <span style="font-size:11px;color:var(--text-m)">${esc(m.team_responsible||'—')}</span>
      <span>${flagHtml}</span>
    </div>`;
  }).join('');

  const header = `<div class="rel-milestone-row" style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--text-m);border-bottom:2px solid var(--border)">
    <span>Milestone</span><span>Activity</span><span>Status</span><span>End Date</span><span>Team</span><span>Flags</span>
  </div>`;

  panel.innerHTML = `
    <div class="rel-milestone-strip">${stripChips}</div>
    <div>${header}${rows}</div>`;
}
```

- [ ] **Step 2: Verify in browser — Milestones tab shows status chip row and milestone list; overdue rows have red left border**

- [ ] **Step 3: Commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): Milestones tab — status breakdown chips and milestone list"
```

---

## Task 12: Wire `openRelease()` and sidebar navigation

**Files:**
- Modify: `Reporting/platform_server/app.html`

**Interfaces:**
- Consumes: `showReleaseDetail(name)` (Task 7), `showReleaseList()` (Task 7)
- Produces: `openRelease(name)` simplified; sidebar `navToRelease(name)` updated; no dead clicks

- [ ] **Step 1: Simplify `openRelease`**

Find the existing `openRelease` function (search: `function openRelease`). Replace with:

```javascript
function openRelease(name) {
  // Ensure release data is loaded, then open detail panel
  if (!state.qual) {
    loadReleases().then(() => showReleaseDetail(name));
  } else {
    showReleaseDetail(name);
  }
}
```

The old iframe logic (`openReport`) is preserved elsewhere in the file but no longer called from here.

- [ ] **Step 2: Update `navToRelease` (sidebar sub-items) to call `openRelease`**

Find `navToRelease` or wherever the sidebar release links call. They should call `nav('releases')` first to ensure data is loaded, then `openRelease(name)`. Replace with:

```javascript
function navToRelease(name) {
  nav('releases');
  // showReleaseDetail is called inside loadReleases -> showReleaseList, but we want detail
  // Use a short defer to let loadReleases finish before opening detail
  setTimeout(() => openRelease(name), state.qual ? 0 : 600);
}
```

- [ ] **Step 3: Run the full test suite to catch any regressions**

```powershell
python -m pytest tests/ -v --tb=short
```

Expected: all tests pass.

- [ ] **Step 4: End-to-end browser check**

```powershell
python platform_server.py --root .
```

Verify:
1. Releases list renders in 2-column card grid
2. Cards show value bullets (or placeholder if synthesis not run), mini funnel bar, risk chip
3. Clicking any card opens detail panel (no dead clicks)
4. "← Releases" returns to list instantly (no re-fetch)
5. All four tabs switch without error
6. JIRA keys in Risks & CRs and Features tabs are clickable links
7. Milestones tab shows IPP rows (or empty state if no data)
8. AI badge appears on AI-categorized products in Features tab

- [ ] **Step 5: Final commit**

```powershell
git add Reporting/platform_server/app.html
git commit -m "feat(ui): wire openRelease and navToRelease to new detail panel — no dead clicks"
```

---

## Post-implementation: run synthesis pipeline

After all tasks are merged, run the synthesis pipeline to generate the new narrative fields:

```powershell
cd Reporting
.\run_pipeline.ps1 -Run structural_findings
```

This populates `business_value_bullets`, `release_summary_bullets`, and `feature_product_map` in `intelligence_latest.json` → served via `/api/data/release-narratives`. Cards and detail pages will then show AI-generated content instead of placeholders.
