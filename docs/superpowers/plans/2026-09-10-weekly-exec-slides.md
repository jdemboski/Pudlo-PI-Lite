# Weekly Executive Slide Generator — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Friday-cadence pipeline that synthesises 9 delivery intelligence data sources via two-pass Opus into a VP-grade executive briefing — PPTX for distribution, HTML for platform embed.

**Architecture:** `assemble_slide_context.py` pulls 9 sources into a compact analyst bundle → one Opus Pass-1 call produces a deck-level brief with cross-slide coherence → one Opus Pass-2 call per slide carves the brief into structured JSON → separate PPTX and HTML renderers materialise the output. Editorial overrides and prior-week continuity are baked in at the JSON layer before rendering.

**Tech Stack:** Python 3.12, `python-pptx>=1.0.2`, `anthropic` SDK (via existing `ai_client.py`), `sqlite3`, standard-library CSV/JSON. No Jinja2.

**Spec:** `docs/superpowers/specs/2026-09-09-weekly-exec-slides-design.md`

## Global Constraints

- Python 3.12+; all imports compatible with existing `requirements.txt` packages
- `python-pptx>=1.0.2` is the ONLY new dependency
- DB path via `shared_lib.get_db_path(str(root))`; connection via `shared_lib.open_db(path)`
- All scripts: `main() -> int`, `--root <Reporting/>` arg, `--dry-run` flag, exit 0/1/2
- Logging: `print(f"[exec_slides] {message}", flush=True)` — no logging module
- No commits to `outputs/`; commit only `exec_slide_overrides.json` (shipped empty)
- AI tasks route through `ai_client.call(task=..., messages=[...], system=...)` — never call `anthropic` SDK directly
- NEAR_TERM_RELEASES = `["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]`
- Slide colours: NAVY `#1F3648`, GREEN `#548135`, ORANGE `#C55A11`, BLUE `#4472C4`
- PPTX font: Calibri; HTML font: DM Sans (via shared_design)
- Slide dimensions: 13.33" × 7.5" (widescreen 16:9)
- Tests live at `Reporting/tests/test_exec_slides_*.py`

---

### Task 1: Project Scaffold + Business-Day Utility

**Files:**
- Create: `Reporting/exec_slides/scripts/_biz_days.py`
- Create: `Reporting/exec_slides/scripts/__init__.py` (empty)
- Create: `Reporting/exec_slides/exec_slide_overrides.json`
- Create: `Reporting/exec_slides/outputs/.gitkeep`
- Modify: `Reporting/requirements.txt`
- Modify: `Reporting/.gitignore` (add exec_slides/outputs/ exclusion)
- Test: `Reporting/tests/test_exec_slides_biz_days.py`

**Interfaces:**
- Produces: `biz_days(as_of: date, n: int) -> list[date]` — returns n most recent Mon–Fri days ending on or before `as_of`, descending order (index 0 = most recent)

- [ ] **Step 1: Write the failing test**

```python
# Reporting/tests/test_exec_slides_biz_days.py
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from datetime import date
from _biz_days import biz_days

def test_five_days_ending_friday():
    fri = date(2026, 9, 11)  # a Friday
    result = biz_days(fri, 5)
    assert result == [
        date(2026, 9, 11),
        date(2026, 9, 10),
        date(2026, 9, 9),
        date(2026, 9, 8),
        date(2026, 9, 5),  # skips weekend
    ]

def test_skips_weekend():
    mon = date(2026, 9, 14)  # Monday
    result = biz_days(mon, 3)
    assert result == [date(2026, 9, 14), date(2026, 9, 11), date(2026, 9, 10)]

def test_as_of_saturday_treated_as_prev_friday():
    sat = date(2026, 9, 12)
    result = biz_days(sat, 1)
    assert result == [date(2026, 9, 11)]

def test_n_zero_returns_empty():
    assert biz_days(date(2026, 9, 11), 0) == []
```

- [ ] **Step 2: Run test to confirm it fails**

```
cd Reporting && python -m pytest tests/test_exec_slides_biz_days.py -v
```
Expected: `ModuleNotFoundError: No module named '_biz_days'`

- [ ] **Step 3: Implement `_biz_days.py`**

```python
# Reporting/exec_slides/scripts/_biz_days.py
from datetime import date, timedelta


def biz_days(as_of: date, n: int) -> list[date]:
    """Return the n most recent Mon-Fri days ending on or before as_of (desc order)."""
    result: list[date] = []
    d = as_of
    while len(result) < n:
        if d.weekday() < 5:
            result.append(d)
        d -= timedelta(days=1)
    return result
```

- [ ] **Step 4: Run tests — all must pass**

```
python -m pytest tests/test_exec_slides_biz_days.py -v
```

- [ ] **Step 5: Create scaffold files**

`Reporting/exec_slides/scripts/__init__.py` — empty file.

`Reporting/exec_slides/exec_slide_overrides.json`:
```json
{"slides": {}}
```

`Reporting/exec_slides/outputs/.gitkeep` — empty file.

Add to `Reporting/requirements.txt` (after the `uvicorn` line):
```
python-pptx>=1.0.2
```
With comment:
```
#   python-pptx  — exec_slides/scripts/ PPTX generation
```

Add to `Reporting/.gitignore` (or create if absent):
```
exec_slides/outputs/
```

- [ ] **Step 6: Commit**

```bash
git add exec_slides/ requirements.txt .gitignore
git commit -m "feat(exec-slides): scaffold + business-day utility"
```

---

### Task 2: Data Assembly (`assemble_slide_context.py`)

**Files:**
- Create: `Reporting/exec_slides/scripts/assemble_slide_context.py`
- Test: `Reporting/tests/test_exec_slides_assembly.py`

**Interfaces:**
- Consumes: `biz_days(as_of, n)` from `_biz_days`; `open_db`, `get_db_path` from `shared_lib`; `normalize_ipp_release`, `load_release_mapping_config` from `release_normalizer`
- Produces: `assemble_bundle(root: Path, as_of: date, releases: list[str]) -> dict` — the full analyst bundle JSON passed to Pass 1

Bundle schema:
```python
{
  "as_of": "YYYY-MM-DD",
  "week_start": "YYYY-MM-DD",
  "week_end": "YYYY-MM-DD",
  "biz_days": ["YYYY-MM-DD", ...],          # 5 days, descending
  "headline_context": {
    "feature_activity": [...],              # cross-release changes
    "qualification": [...],                 # per-release trend dicts
    "release_pressure": [...],              # per-release pressure dicts
    "defects": [...],                       # per-release defect dicts
    "raids_crs": [...],                     # fresh escalated items
    "meeting_minutes": [...],               # non-PMO extracts w/ dates
    "scope_churn": [...],                   # cross-release churn
    "release_restructuring": [...],         # material fix-version shifts
    "prior_week": None | {<slide JSON>},
  },
  "release_contexts": {
    "November 2026": {
      "fix_version": "2026.Nov",
      "feature_activity": [...],
      "qualification": {...},
      "release_pressure": {...},
      "defects": {...},
      "raids_crs": [...],
      "meeting_minutes": [...],
      "scope_churn": {...},
    },
    ...
  }
}
```

- [ ] **Step 1: Write tests for the utility functions**

```python
# Reporting/tests/test_exec_slides_assembly.py
import sys, os, json, sqlite3, tempfile
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared", "scripts"))

from assemble_slide_context import (
    _biz_day_filter,
    _is_material_shift,
    query_feature_activity,
    query_meeting_minutes,
    load_prior_week,
)


def _make_db(sql_stmts: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for s in sql_stmts:
        conn.execute(s)
    conn.commit()
    return conn


def test_biz_day_filter_keeps_workweek():
    days = [date(2026, 9, 11), date(2026, 9, 10), date(2026, 9, 9)]
    assert _biz_day_filter("2026-09-11", days) is True
    assert _biz_day_filter("2026-09-08", days) is False  # outside window


def test_material_shift_month_change():
    assert _is_material_shift("2026.Oct", "2026.Nov") is True


def test_material_shift_same_month():
    assert _is_material_shift("2026.Nov", "2026.NOAMCoil.Nov") is False


def test_material_shift_quarter_change():
    assert _is_material_shift("2026.Q3.Aug", "2026.Q4.Nov") is True


def test_query_feature_activity_returns_changes():
    conn = _make_db([
        """CREATE TABLE ss_ipp_row_change (
            change_id INTEGER PRIMARY KEY, row_id TEXT, client TEXT,
            account TEXT, batch_id INTEGER, changed_at_utc TEXT,
            change_type TEXT, field_name TEXT, old_value TEXT, new_value TEXT
        )""",
        """INSERT INTO ss_ipp_row_change VALUES
            (1,'r1','sw','bios',1,'2026-09-10T10:00:00Z','update',
             'percent_complete','60','100',),
            (2,'r2','sw','bios',1,'2026-09-08T09:00:00Z','update',
             'status','In Progress','Complete')
        """.replace(",)", ")"),
        """CREATE TABLE ss_ipp_row_history (
            row_id TEXT, is_current INTEGER, payload_json TEXT,
            client TEXT, account TEXT
        )""",
        """INSERT INTO ss_ipp_row_history VALUES
            ('r1',1,'{"activity":"Coil label mapping","release":"November 2026",
             "team_responsible":"Data","percent_complete":"100"}','sw','bios'),
            ('r2',1,'{"activity":"Print workflow","release":"November 2026",
             "team_responsible":"OTI","percent_complete":"100"}','sw','bios')
        """,
    ])
    days = [date(2026, 9, 11), date(2026, 9, 10), date(2026, 9, 9),
            date(2026, 9, 8), date(2026, 9, 7)]
    result = query_feature_activity(conn, days, ["November 2026"])
    assert len(result) == 2
    assert result[0]["release"] == "November 2026"


def test_query_meeting_minutes_filters_pmo():
    conn = _make_db([
        """CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, source_ref TEXT, session_title TEXT,
            session_date TEXT, meeting_type TEXT, recurring_cadence TEXT,
            attendees TEXT, attendees_normalized TEXT, takeaways TEXT,
            decisions TEXT, risks TEXT, ai_themes TEXT, raw_text TEXT,
            brief_text TEXT, brief_fingerprint TEXT, brief_generated_at TEXT,
            ingested_at TEXT, extracted_at TEXT
        )""",
        """INSERT INTO meeting_session (id, session_title, session_date, brief_text, meeting_type)
           VALUES
           ('s1','BIOS Leadership','2026-09-09','UAT behind pace','Leadership'),
           ('s2','PMO Operations','2026-09-08','Status update','PMO Operations'),
           ('s3','Finance Review','2026-09-07','ITC cost accounting','Finance')
        """,
    ])
    result = query_meeting_minutes(conn, date(2026, 9, 11))
    titles = [r["session_title"] for r in result]
    assert "BIOS Leadership" in titles
    assert "Finance Review" in titles
    assert "PMO Operations" not in titles


def test_load_prior_week_returns_none_when_missing(tmp_path):
    result = load_prior_week(tmp_path)
    assert result is None


def test_load_prior_week_returns_json_when_present(tmp_path):
    out = tmp_path / "exec_slides" / "outputs"
    out.mkdir(parents=True)
    data = {"slides": [{"slide_title": "BIOS | Program Headlines"}]}
    (out / "prior_week_slide.json").write_text(json.dumps(data))
    result = load_prior_week(tmp_path)
    assert result == data
```

- [ ] **Step 2: Run tests — confirm they fail**

```
python -m pytest tests/test_exec_slides_assembly.py -v
```
Expected: `ModuleNotFoundError: No module named 'assemble_slide_context'`

- [ ] **Step 3: Implement `assemble_slide_context.py`**

```python
# Reporting/exec_slides/scripts/assemble_slide_context.py
"""
Nine-source data assembly for the exec slide generator.
Produces a compact analyst bundle dict consumed by generate_exec_slides.py.
"""
import csv, json, os, sqlite3, sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_SLIDES_DIR = os.path.dirname(_SCRIPTS_DIR)
_ROOT_DIR = os.path.dirname(_EXEC_SLIDES_DIR)
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from shared_lib import open_db, get_db_path
from _biz_days import biz_days
from release_normalizer import normalize_ipp_release, load_release_mapping_config

_SKIP_MEETING_TYPES = {"PMO Operations", "Administrative"}
_OPEN_STATUSES = {"open", "in progress", "in-progress", "active", "not started"}
_CRITICAL_PRIORITIES = {"p1", "p2", "critical", "blocker", "highest"}
_RAID_FRESH_DAYS = 10  # RAIDs unchanged longer than this are background, not signal


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _biz_day_filter(date_str: str, days: list[date]) -> bool:
    """Return True if date_str (YYYY-MM-DD prefix) falls within the biz day list."""
    try:
        d = date.fromisoformat(date_str[:10])
        return d in days
    except (ValueError, TypeError):
        return False


def _is_material_shift(before: str, after: str) -> bool:
    """Return True if a fix-version rename represents a month or quarter change."""
    def _parse(fv: str) -> tuple[str, str]:
        parts = fv.strip().split(".")
        if len(parts) == 2:            # YYYY.Mon
            return parts[1].lower(), ""
        if len(parts) >= 3:            # YYYY.Qn.Mon or YYYY.Mon.Label
            # Find the quarter part (starts with Q) and month (3-letter alpha)
            quarter = next((p for p in parts if p.upper().startswith("Q")), "")
            month = next((p for p in parts if p.isalpha() and not p.upper().startswith("Q")), "")
            return month.lower(), quarter.lower()
        return fv.lower(), ""
    b_month, b_quarter = _parse(before)
    a_month, a_quarter = _parse(after)
    return b_month != a_month or b_quarter != a_quarter


def _resolve_fix_version(ipp_release: str, mapping_cfg: dict) -> Optional[str]:
    result = normalize_ipp_release(ipp_release, mapping_cfg)
    return result.get("jira_fix_version")


# ---------------------------------------------------------------------------
# Source 1: Feature activity (ss_ipp_row_change)
# ---------------------------------------------------------------------------

def query_feature_activity(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return feature-level changes within the biz-day window, enriched with current row metadata."""
    days_set = set(days)
    day_strs = tuple(d.isoformat() for d in days)
    placeholders = ",".join("?" * len(day_strs))

    rows = db.execute(
        f"""
        SELECT c.row_id, c.changed_at_utc, c.field_name, c.old_value, c.new_value,
               h.payload_json
        FROM ss_ipp_row_change c
        LEFT JOIN ss_ipp_row_history h ON c.row_id = h.row_id AND h.is_current = 1
        WHERE c.field_name IN ('status', 'percent_complete', 'flags')
          AND substr(c.changed_at_utc, 1, 10) IN ({placeholders})
        ORDER BY c.changed_at_utc DESC
        """,
        day_strs,
    ).fetchall()

    results = []
    for row in rows:
        payload = {}
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            pass
        release = payload.get("release", "")
        if release not in releases:
            continue
        change = {
            "row_id": row["row_id"],
            "changed_at": row["changed_at_utc"][:10],
            "field": row["field_name"],
            "old_value": row["old_value"],
            "new_value": row["new_value"],
            "activity": payload.get("activity", ""),
            "release": release,
            "team_responsible": payload.get("team_responsible", ""),
            "percent_complete": payload.get("percent_complete", ""),
        }
        # Flag scope decisions: status moved to deferred/cancelled or release changed
        if row["field_name"] == "status" and row["new_value"] and any(
            kw in row["new_value"].lower() for kw in ("defer", "cancel", "depriori", "descope")
        ):
            change["is_scope_decision"] = True
        results.append(change)
    return results


# ---------------------------------------------------------------------------
# Source 2: Release qualification (qualification_history + defect cross-join)
# ---------------------------------------------------------------------------

def query_qualification(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return per-release qualification trend over the biz-day window."""
    day_strs = tuple(d.isoformat() for d in days)
    placeholders = ",".join("?" * len(day_strs))
    rows = db.execute(
        f"""
        SELECT run_date, ipp_release, signal, ipp_completion_pct,
               jira_done_pct, delta_pct, ipp_at_risk
        FROM qualification_history
        WHERE run_date IN ({placeholders})
          AND ipp_release IN ({",".join("?" * len(releases))})
        ORDER BY ipp_release, run_date
        """,
        day_strs + tuple(releases),
    ).fetchall()

    by_release: dict[str, list] = {r: [] for r in releases}
    for row in rows:
        by_release[row["ipp_release"]].append(dict(row))

    results = []
    for release, snapshots in by_release.items():
        if not snapshots:
            continue
        first = snapshots[0]
        last = snapshots[-1]
        ipp_delta = None
        signal_changed = None
        if len(snapshots) >= 2 and first["ipp_completion_pct"] is not None and last["ipp_completion_pct"] is not None:
            ipp_delta = round(last["ipp_completion_pct"] - first["ipp_completion_pct"], 1)
        if len(snapshots) >= 2 and first["signal"] != last["signal"]:
            signal_changed = {"from": first["signal"], "to": last["signal"]}
        results.append({
            "release": release,
            "latest_signal": last["signal"],
            "ipp_completion_pct": last["ipp_completion_pct"],
            "jira_done_pct": last["jira_done_pct"],
            "delta_pct": last["delta_pct"],
            "ipp_at_risk": last["ipp_at_risk"],
            "ipp_week_change": ipp_delta,
            "signal_changed": signal_changed,
            "snapshots": snapshots,
        })
    return results


# ---------------------------------------------------------------------------
# Source 3: Release pressure (cs_jira_release_pressure CSV)
# ---------------------------------------------------------------------------

def query_release_pressure(root: Path, releases: list[str]) -> list[dict]:
    """Read cs_jira_release_pressure CSV and return per-release pressure data."""
    cross_dir = root / "cross_source" / "outputs" / "consumer"
    pattern = "cs_jira_release_pressure_"
    candidates = sorted(
        [f for f in cross_dir.glob(f"{pattern}*.csv") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return []
    results = []
    cross_release_items = []
    with open(candidates[0], encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            release = row.get("ipp_release", "")
            if release not in releases:
                # collect cross-release items (non_canonical_fix_versions)
                if row.get("non_canonical_fix_versions"):
                    cross_release_items.append({
                        "source_release": release,
                        "cross_version": row["non_canonical_fix_versions"],
                        "feature": row.get("summary", ""),
                        "status": row.get("status", ""),
                    })
                continue
            results.append({
                "release": release,
                "open_count": row.get("open_count", ""),
                "blocked_count": row.get("blocked_count", ""),
                "at_risk_count": row.get("at_risk_count", ""),
                "done_count": row.get("done_count", ""),
                "total_count": row.get("total_count", ""),
                "non_canonical_count": row.get("non_canonical_count", ""),
                "cross_release_items": cross_release_items,
            })
    return results


# ---------------------------------------------------------------------------
# Source 4: Defect analytics (DB query with WoW velocity)
# ---------------------------------------------------------------------------

def query_defects(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return per-release defect counts with week-over-week velocity."""
    results = []
    for release in releases:
        try:
            all_rows = db.execute(
                """
                SELECT priority, status, category, created_date, resolved_date, release
                FROM defect
                WHERE release = ?
                """,
                (release,),
            ).fetchall()
        except sqlite3.OperationalError:
            # defect table may not exist; skip gracefully
            continue

        window_start = min(days)
        current_open = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and (r["status"] or "").lower() in _OPEN_STATUSES
        ]
        new_this_week = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and _biz_day_filter(r["created_date"] or "", days)
        ]
        closed_this_week = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and _biz_day_filter(r["resolved_date"] or "", days)
        ]
        # Category breakdown for open criticals
        by_category: dict[str, int] = {}
        for r in current_open:
            cat = (r["category"] or "Uncategorised").strip()
            by_category[cat] = by_category.get(cat, 0) + 1

        results.append({
            "release": release,
            "open_critical_count": len(current_open),
            "new_this_week": len(new_this_week),
            "closed_this_week": len(closed_this_week),
            "net_change": len(new_this_week) - len(closed_this_week),
            "category_breakdown": by_category,
        })
    return results


# ---------------------------------------------------------------------------
# Source 5: Critical RAIDs / CRs (CCB response JSON files, freshness-gated)
# ---------------------------------------------------------------------------

def query_raids_crs(root: Path, days: list[date]) -> list[dict]:
    """Return ESCALATE_TO_CCB items, tagging freshness relative to the biz-day window."""
    responses_dir = root / "JIRA" / "outputs" / "runs"
    if not responses_dir.exists():
        return []
    window_start = min(days)
    fresh_cutoff = window_start - timedelta(days=_RAID_FRESH_DAYS)
    results = []
    for run_dir in sorted(responses_dir.iterdir(), reverse=True)[:3]:
        resp_dir = run_dir / "responses"
        if not resp_dir.exists():
            continue
        for jf in resp_dir.glob("*_record.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if data.get("recommended_posture") != "ESCALATE_TO_CCB":
                continue
            last_activity = data.get("last_activity_date") or data.get("updated_date", "")
            try:
                la_date = date.fromisoformat(last_activity[:10]) if last_activity else None
            except ValueError:
                la_date = None
            is_fresh = la_date is not None and la_date >= fresh_cutoff
            results.append({
                "issue_key": data.get("issue_key", ""),
                "title": data.get("change_intent", data.get("title", "")),
                "blocking_fact": data.get("blocking_fact", ""),
                "recommended_decision": data.get("recommended_decision", ""),
                "cr_owner": data.get("cr_owner", ""),
                "last_activity_date": last_activity[:10] if last_activity else None,
                "is_fresh_this_week": is_fresh,
            })
    # deduplicate by issue_key (keep most recent)
    seen: set[str] = set()
    deduped = []
    for r in results:
        if r["issue_key"] not in seen:
            seen.add(r["issue_key"])
            deduped.append(r)
    return deduped


# ---------------------------------------------------------------------------
# Source 6: Meeting minutes (meeting_session table, last 14 days, non-PMO)
# ---------------------------------------------------------------------------

def query_meeting_minutes(db: sqlite3.Connection, as_of: date) -> list[dict]:
    """Return non-PMO meeting sessions from the last 14 calendar days."""
    cutoff = (as_of - timedelta(days=14)).isoformat()
    try:
        rows = db.execute(
            """
            SELECT id, session_title, session_date, brief_text,
                   meeting_type, takeaways, decisions, risks
            FROM meeting_session
            WHERE session_date >= ?
            ORDER BY session_date DESC
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "session_id": row["id"],
            "session_title": row["session_title"],
            "session_date": row["session_date"],
            "brief_text": row["brief_text"] or "",
            "takeaways": row["takeaways"] or "",
            "decisions": row["decisions"] or "",
            "risks": row["risks"] or "",
        }
        for row in rows
        if (row["meeting_type"] or "") not in _SKIP_MEETING_TYPES
    ]


# ---------------------------------------------------------------------------
# Source 7: Scope churn (cs_jira_fix_version_advisory CSV)
# ---------------------------------------------------------------------------

def query_scope_churn(root: Path, releases: list[str]) -> list[dict]:
    """Return scope churn signals: features slipped between fix versions."""
    consumer_dir = root / "cross_source" / "outputs" / "consumer"
    candidates = sorted(
        [f for f in consumer_dir.glob("cs_jira_fix_version_advisory_*.csv") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return []
    results = []
    with open(candidates[0], encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            canonical = row.get("canonical_release", "")
            if canonical not in releases:
                continue
            results.append({
                "release": canonical,
                "issue_key": row.get("issue_key", ""),
                "summary": row.get("summary", ""),
                "churn_type": row.get("churn_type", row.get("advisory_type", "")),
                "slipped_in": row.get("slipped_in", ""),
                "non_canonical_fix_versions": row.get("non_canonical_fix_versions", ""),
            })
    return results


# ---------------------------------------------------------------------------
# Source 8: Release restructuring (release_drift_warnings.json, material only)
# ---------------------------------------------------------------------------

def query_release_restructuring(root: Path, days: list[date]) -> list[dict]:
    """Return material fix-version shifts detected by the release sentinel."""
    drift_file = root / "exec_report" / "outputs" / "release_drift_warnings.json"
    if not drift_file.exists():
        return []
    try:
        data = json.loads(drift_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    warnings = data if isinstance(data, list) else data.get("warnings", [])
    results = []
    for w in warnings:
        before = w.get("before", "")
        after = w.get("after", "")
        if not _is_material_shift(before, after):
            continue
        detected = w.get("detected_date", w.get("date", ""))
        if not _biz_day_filter(detected, days):
            continue
        results.append({
            "before": before,
            "after": after,
            "affected_features": w.get("affected_features", w.get("count", "")),
            "detected_date": detected[:10] if detected else None,
            "description": w.get("description", ""),
        })
    return results


# ---------------------------------------------------------------------------
# Source 9: Prior week slide JSON
# ---------------------------------------------------------------------------

def load_prior_week(root: Path) -> Optional[dict]:
    """Return last week's slide JSON, or None if not present."""
    p = root / "exec_slides" / "outputs" / "prior_week_slide.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# ---------------------------------------------------------------------------
# Top-level bundle assembler
# ---------------------------------------------------------------------------

def assemble_bundle(root: Path, as_of: date, releases: list[str]) -> dict:
    """Assemble the full 9-source analyst bundle for exec slide synthesis."""
    db_path = get_db_path(str(root))
    db = open_db(db_path)
    db.row_factory = sqlite3.Row

    days = biz_days(as_of, 5)
    week_start = min(days)
    week_end = max(days)

    mapping_cfg = load_release_mapping_config(str(root))

    # Resolve fix versions for each release
    release_fix_versions = {}
    for rel in releases:
        fv = _resolve_fix_version(rel, mapping_cfg)
        if fv:
            release_fix_versions[rel] = fv

    feature_activity_all = query_feature_activity(db, days, releases)
    qualification_all = query_qualification(db, days, releases)
    release_pressure_all = query_release_pressure(root, releases)
    defects_all = query_defects(db, days, releases)
    raids_all = query_raids_crs(root, days)
    meetings_all = query_meeting_minutes(db, as_of)
    scope_churn_all = query_scope_churn(root, releases)
    restructuring = query_release_restructuring(root, days)
    prior_week = load_prior_week(root)

    def _for_release(collection: list, key: str) -> list:
        return [item for item in collection if item.get(key) == ""]

    release_contexts = {}
    for rel in releases:
        qual = next((q for q in qualification_all if q["release"] == rel), None)
        pressure = next((p for p in release_pressure_all if p["release"] == rel), None)
        defects = next((d for d in defects_all if d["release"] == rel), None)
        release_contexts[rel] = {
            "fix_version": release_fix_versions.get(rel),
            "feature_activity": [a for a in feature_activity_all if a.get("release") == rel],
            "qualification": qual,
            "release_pressure": pressure,
            "defects": defects,
            "raids_crs": [r for r in raids_all],   # raids are cross-release; filter by title/key in Pass 1
            "meeting_minutes": meetings_all,         # Pass 1 correlates by content
            "scope_churn": [s for s in scope_churn_all if s.get("release") == rel],
        }

    db.close()
    return {
        "as_of": as_of.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "biz_days": [d.isoformat() for d in days],
        "headline_context": {
            "feature_activity": feature_activity_all,
            "qualification": qualification_all,
            "release_pressure": release_pressure_all,
            "defects": defects_all,
            "raids_crs": raids_all,
            "meeting_minutes": meetings_all,
            "scope_churn": scope_churn_all,
            "release_restructuring": restructuring,
            "prior_week": prior_week,
        },
        "release_contexts": release_contexts,
    }
```

- [ ] **Step 4: Run tests — all must pass**

```
python -m pytest tests/test_exec_slides_assembly.py -v
```

- [ ] **Step 5: Commit**

```bash
git add exec_slides/scripts/assemble_slide_context.py tests/test_exec_slides_assembly.py
git commit -m "feat(exec-slides): 9-source data assembly with temporal signals"
```

---

### Task 3: AI Model Config

**Files:**
- Modify: `Reporting/shared/config/ai_models.json`

**Interfaces:**
- Produces: task keys `exec_slide_synthesis_brief` and `exec_slide_synthesis_json` routable via `ai_client.call(task=..., ...)`

- [ ] **Step 1: Add tasks to `ai_models.json`**

Open `Reporting/shared/config/ai_models.json`. In the `"tasks"` object add:

```json
"exec_slide_synthesis_brief": {
  "model": "claude-opus-4-8",
  "max_tokens": 2500,
  "description": "Pass 1: deck-level analyst brief from 9-source bundle — internal reasoning only, never shown to stakeholders"
},
"exec_slide_synthesis_json": {
  "model": "claude-opus-4-8",
  "max_tokens": 1200,
  "description": "Pass 2: per-slide executive JSON from analyst brief — Progress / Watch / Focus structure for VP-level stakeholders"
}
```

Add both task names to the `"opus_allowlist"` array.

- [ ] **Step 2: Verify JSON is valid**

```
python -c "import json; json.load(open('shared/config/ai_models.json'))"
```
Expected: no output (valid JSON).

- [ ] **Step 3: Commit**

```bash
git add shared/config/ai_models.json
git commit -m "feat(exec-slides): register Opus tasks for slide synthesis"
```

---

### Task 4: PPTX Renderer

**Files:**
- Create: `Reporting/exec_slides/scripts/slide_renderer_pptx.py`
- Test: `Reporting/tests/test_exec_slides_pptx.py`

**Interfaces:**
- Consumes: `list[dict]` of slide JSON dicts (Pass-2 output), `week_start: str`, `week_end: str`
- Produces: `render_pptx(slides: list[dict], week_start: str, week_end: str, out_path: Path) -> None`

- [ ] **Step 1: Write the failing test**

```python
# Reporting/tests/test_exec_slides_pptx.py
import sys, os, tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from slide_renderer_pptx import render_pptx

_SAMPLE_SLIDES = [
    {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "NOAM Coil UAT is at 60% entering week three — behind pace — and resources have been redirected.",
        "progress": [
            {"bold_lead": "UAT Entry Cleared", "body": "The Kankakee site achieved UAT entry, unblocking coil scenario execution for 12 identified test cases."},
            {"bold_lead": "Scope Decision Made", "body": "Leadership phased the STP Approved Supplier feature to Q1 2027 to protect the November 3 go-live date."},
        ],
        "watch_areas": [
            {"bold_lead": "Print Defect Surge", "body": "P1/P2 defects in coil label formatting workflows increased 40% week-over-week, with business stakeholders not yet comfortable declaring readiness."},
        ],
        "focus_areas": [
            {"body": "Through September 17: close the NOAM Coil UAT gap and resolve open defect categories before the bug-resolution phase begins."},
        ],
    }
]


def test_render_creates_pptx(tmp_path):
    out = tmp_path / "test.pptx"
    render_pptx(_SAMPLE_SLIDES, "2026-09-07", "2026-09-11", out)
    assert out.exists()
    assert out.stat().st_size > 10_000


def test_render_correct_slide_count(tmp_path):
    from pptx import Presentation
    out = tmp_path / "test.pptx"
    render_pptx(_SAMPLE_SLIDES, "2026-09-07", "2026-09-11", out)
    prs = Presentation(str(out))
    assert len(prs.slides) == 1


def test_render_two_slides(tmp_path):
    from pptx import Presentation
    slides = _SAMPLE_SLIDES + [dict(_SAMPLE_SLIDES[0], slide_title="BIOS | NOAM Coil")]
    out = tmp_path / "test2.pptx"
    render_pptx(slides, "2026-09-07", "2026-09-11", out)
    prs = Presentation(str(out))
    assert len(prs.slides) == 2
```

- [ ] **Step 2: Run test to confirm failure**

```
python -m pytest tests/test_exec_slides_pptx.py -v
```
Expected: `ModuleNotFoundError: No module named 'slide_renderer_pptx'`

- [ ] **Step 3: Implement `slide_renderer_pptx.py`**

```python
# Reporting/exec_slides/scripts/slide_renderer_pptx.py
"""PPTX renderer for exec slide generator. Uses python-pptx."""
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt

# ── Slide colours ──────────────────────────────────────────────────────────
NAVY   = RGBColor(0x1F, 0x36, 0x48)
GREEN  = RGBColor(0x54, 0x81, 0x35)
ORANGE = RGBColor(0xC5, 0x5A, 0x11)
BLUE   = RGBColor(0x44, 0x72, 0xC4)
WHITE  = RGBColor(0xFF, 0xFF, 0xFF)
DARK   = RGBColor(0x26, 0x26, 0x26)

# ── Layout constants (inches) ──────────────────────────────────────────────
W           = Inches(13.33)
H           = Inches(7.5)
HEADER_H    = Inches(1.25)
BODY_TOP    = Inches(1.35)
BODY_H      = Inches(4.75)
FOCUS_TOP   = Inches(6.1)
FOCUS_H     = Inches(1.0)
FOOTER_TOP  = Inches(7.1)
FOOTER_H    = Inches(0.4)
COL_W       = Inches(6.0)
R_COL_LEFT  = Inches(6.6)
R_COL_W     = Inches(6.73)
PAD         = Inches(0.25)
CHIP_H      = Inches(0.32)


def _fill(shape, colour: RGBColor) -> None:
    shape.fill.solid()
    shape.fill.fore_color.rgb = colour


def _rect(slide, left, top, width, height, colour: RGBColor):
    shape = slide.shapes.add_shape(1, left, top, width, height)  # MSO_SHAPE_TYPE.RECTANGLE
    _fill(shape, colour)
    shape.line.fill.background()
    return shape


def _txbox(slide, left, top, width, height):
    return slide.shapes.add_textbox(left, top, width, height)


def _para(tf, text: str, font_size: int, bold: bool = False,
          colour: RGBColor = DARK, align=PP_ALIGN.LEFT) -> None:
    p = tf.add_paragraph()
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = Pt(font_size)
    run.font.bold = bold
    run.font.name = "Calibri"
    run.font.color.rgb = colour


def _bullet_para(tf, bold_lead: str, body: str, lead_colour: RGBColor) -> None:
    """Add a bullet paragraph with coloured bold lead-in + normal body text."""
    p = tf.add_paragraph()
    p.alignment = PP_ALIGN.LEFT
    p.space_before = Pt(4)
    # bullet character
    r_bullet = p.add_run()
    r_bullet.text = "• "
    r_bullet.font.size = Pt(10)
    r_bullet.font.name = "Calibri"
    r_bullet.font.color.rgb = lead_colour
    if bold_lead:
        r_lead = p.add_run()
        r_lead.text = bold_lead + ": "
        r_lead.font.size = Pt(10)
        r_lead.font.bold = True
        r_lead.font.name = "Calibri"
        r_lead.font.color.rgb = lead_colour
    r_body = p.add_run()
    r_body.text = body
    r_body.font.size = Pt(10)
    r_body.font.name = "Calibri"
    r_body.font.color.rgb = DARK


def _add_slide(
    prs: Presentation,
    slide_data: dict,
    slide_num: int,
    total_slides: int,
    week_start: str,
    week_end: str,
) -> None:
    layout = prs.slide_layouts[6]   # blank
    sl = prs.slides.add_slide(layout)

    # ── Header bar ────────────────────────────────────────────────────────
    _rect(sl, 0, 0, W, HEADER_H, NAVY)
    tb = _txbox(sl, PAD, Inches(0.1), W - PAD * 2, Inches(0.55))
    tf = tb.text_frame
    tf.word_wrap = True
    _para(tf, slide_data.get("slide_title", ""), 24, bold=True, colour=WHITE)

    tb2 = _txbox(sl, PAD, Inches(0.65), W - PAD * 2, Inches(0.55))
    tf2 = tb2.text_frame
    tf2.word_wrap = True
    _para(tf2, slide_data.get("subheader", ""), 11, colour=WHITE)

    # ── Progress column ───────────────────────────────────────────────────
    _rect(sl, PAD, BODY_TOP, COL_W - PAD, CHIP_H, GREEN)
    chip_tb = _txbox(sl, PAD * 2, BODY_TOP + Inches(0.04), COL_W, Inches(0.25))
    _para(chip_tb.text_frame, "PROGRESS", 11, bold=True, colour=WHITE)

    prog_tb = _txbox(sl, PAD, BODY_TOP + CHIP_H + Inches(0.05),
                     COL_W - PAD, BODY_H - CHIP_H - Inches(0.15))
    prog_tf = prog_tb.text_frame
    prog_tf.word_wrap = True
    prog_tf.text = ""
    for bullet in slide_data.get("progress", []):
        _bullet_para(prog_tf, bullet.get("bold_lead", ""), bullet.get("body", ""), GREEN)

    # ── Watch Areas column ────────────────────────────────────────────────
    _rect(sl, R_COL_LEFT, BODY_TOP, R_COL_W - PAD, CHIP_H, ORANGE)
    wchip_tb = _txbox(sl, R_COL_LEFT + PAD, BODY_TOP + Inches(0.04), R_COL_W, Inches(0.25))
    _para(wchip_tb.text_frame, "KEY WATCH AREAS", 11, bold=True, colour=WHITE)

    watch_tb = _txbox(sl, R_COL_LEFT, BODY_TOP + CHIP_H + Inches(0.05),
                      R_COL_W - PAD, BODY_H - CHIP_H - Inches(0.15))
    watch_tf = watch_tb.text_frame
    watch_tf.word_wrap = True
    watch_tf.text = ""
    for bullet in slide_data.get("watch_areas", []):
        _bullet_para(watch_tf, bullet.get("bold_lead", ""), bullet.get("body", ""), ORANGE)

    # ── Focus Areas band ──────────────────────────────────────────────────
    _rect(sl, 0, FOCUS_TOP, W, FOCUS_H, BLUE)
    focus_label = _txbox(sl, PAD, FOCUS_TOP + Inches(0.04), Inches(1.4), Inches(0.9))
    _para(focus_label.text_frame, "FOCUS\nAREAS", 10, bold=True, colour=WHITE)

    focus_body = _txbox(sl, Inches(1.7), FOCUS_TOP + Inches(0.04), W - Inches(2.0), Inches(0.9))
    focus_tf = focus_body.text_frame
    focus_tf.word_wrap = True
    focus_tf.text = ""
    for bullet in slide_data.get("focus_areas", []):
        p = focus_tf.add_paragraph()
        p.space_before = Pt(2)
        r = p.add_run()
        r.text = "• " + bullet.get("body", "")
        r.font.size = Pt(10)
        r.font.name = "Calibri"
        r.font.color.rgb = WHITE

    # ── Footer ────────────────────────────────────────────────────────────
    _rect(sl, 0, FOOTER_TOP, W, FOOTER_H, NAVY)
    footer_text = f"Week of {week_start} – {week_end}  |  {slide_num} of {total_slides}"
    footer_tb = _txbox(sl, PAD, FOOTER_TOP + Inches(0.06), W - PAD * 2, Inches(0.28))
    _para(footer_tb.text_frame, footer_text, 8, colour=WHITE, align=PP_ALIGN.RIGHT)


def render_pptx(
    slides: list[dict],
    week_start: str,
    week_end: str,
    out_path: Path,
) -> None:
    """Render list of slide JSON dicts to a PPTX file at out_path."""
    prs = Presentation()
    prs.slide_width = W
    prs.slide_height = H
    total = len(slides)
    for i, slide_data in enumerate(slides, start=1):
        _add_slide(prs, slide_data, i, total, week_start, week_end)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
```

- [ ] **Step 4: Run tests — all must pass**

```
python -m pytest tests/test_exec_slides_pptx.py -v
```

- [ ] **Step 5: Commit**

```bash
git add exec_slides/scripts/slide_renderer_pptx.py tests/test_exec_slides_pptx.py
git commit -m "feat(exec-slides): PPTX renderer with corporate colour scheme"
```

---

### Task 5: HTML Renderer

**Files:**
- Create: `Reporting/exec_slides/scripts/slide_renderer_html.py`
- Test: `Reporting/tests/test_exec_slides_html.py`

**Interfaces:**
- Consumes: same `list[dict]` slide JSON, `week_start: str`, `week_end: str`
- Produces: `render_html(slides, week_start, week_end, out_path: Path) -> None`

- [ ] **Step 1: Write the failing test**

```python
# Reporting/tests/test_exec_slides_html.py
import sys, os
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from slide_renderer_html import render_html

_SAMPLE = [
    {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "UAT is behind pace and resources redirected.",
        "progress": [{"bold_lead": "UAT Entry Cleared", "body": "Kankakee site achieved UAT entry."}],
        "watch_areas": [{"bold_lead": "Print Defect Surge", "body": "Up 40% week-over-week."}],
        "focus_areas": [{"body": "Close UAT gap through September 17."}],
    }
]


def test_render_creates_html(tmp_path):
    out = tmp_path / "test.html"
    render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
    assert out.exists()


def test_render_contains_slide_title(tmp_path):
    out = tmp_path / "test.html"
    render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
    content = out.read_text(encoding="utf-8")
    assert "BIOS | Program Headlines" in content


def test_render_contains_all_sections(tmp_path):
    out = tmp_path / "test.html"
    render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
    content = out.read_text(encoding="utf-8")
    assert "PROGRESS" in content
    assert "KEY WATCH AREAS" in content
    assert "FOCUS AREAS" in content
    assert "UAT Entry Cleared" in content
    assert "Print Defect Surge" in content
    assert "Week of 2026-09-07" in content


def test_render_two_slides(tmp_path):
    slides = _SAMPLE + [dict(_SAMPLE[0], slide_title="BIOS | NOAM Coil")]
    out = tmp_path / "test2.html"
    render_html(slides, "2026-09-07", "2026-09-11", out)
    content = out.read_text(encoding="utf-8")
    assert content.count("slide-container") == 2
```

- [ ] **Step 2: Run test to confirm failure**

```
python -m pytest tests/test_exec_slides_html.py -v
```

- [ ] **Step 3: Implement `slide_renderer_html.py`**

```python
# Reporting/exec_slides/scripts/slide_renderer_html.py
"""HTML renderer for exec slides. f-string only; imports shared_design for tokens."""
import os, sys
from pathlib import Path

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.normpath(os.path.join(_SCRIPTS_DIR, "..", ".."))
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

try:
    from shared_design import GOOGLE_FONTS_LINK, CSS_BASE, CSS_COMPONENTS
except ImportError:
    GOOGLE_FONTS_LINK = ""
    CSS_BASE = ""
    CSS_COMPONENTS = ""

_SLIDE_CSS = """
:root {
  --slide-navy: #1F3648;
  --slide-green: #548135;
  --slide-orange: #C55A11;
  --slide-blue: #4472C4;
  --slide-white: #FFFFFF;
  --slide-dark: #262626;
}
body { margin: 0; padding: 24px; background: #f0f2f5; font-family: "DM Sans", sans-serif; }
.slide-wrapper { margin-bottom: 40px; }
.slide-container {
  width: 1280px; height: 720px; position: relative;
  background: #fff; box-shadow: 0 4px 24px rgba(0,0,0,0.18);
  overflow: hidden; display: flex; flex-direction: column;
}
.slide-header {
  background: var(--slide-navy); color: var(--slide-white);
  padding: 14px 24px 10px; flex-shrink: 0; min-height: 88px;
}
.slide-title { font-size: 22px; font-weight: 700; margin: 0 0 6px; letter-spacing: -0.3px; }
.slide-subheader { font-size: 12px; font-weight: 400; margin: 0; line-height: 1.45; opacity: 0.92; }
.slide-body { display: flex; flex: 1; min-height: 0; }
.progress-col { flex: 1; border-right: 1px solid #e0e4e9; display: flex; flex-direction: column; }
.watch-col { flex: 1; display: flex; flex-direction: column; }
.section-chip {
  padding: 6px 14px; font-size: 11px; font-weight: 700;
  color: var(--slide-white); letter-spacing: 0.6px; flex-shrink: 0;
}
.progress-chip { background: var(--slide-green); }
.watch-chip { background: var(--slide-orange); }
.section-content { padding: 10px 14px; flex: 1; overflow: hidden; }
.bullet { display: flex; gap: 6px; margin-bottom: 8px; font-size: 10.5px; line-height: 1.45; color: var(--slide-dark); }
.bullet-dot { flex-shrink: 0; margin-top: 1px; }
.bold-lead { font-weight: 700; }
.bold-lead.green { color: var(--slide-green); }
.bold-lead.orange { color: var(--slide-orange); }
.focus-band {
  background: var(--slide-blue); color: var(--slide-white);
  padding: 8px 14px; flex-shrink: 0; min-height: 64px;
  display: flex; align-items: flex-start; gap: 16px;
}
.focus-label { font-size: 10px; font-weight: 700; letter-spacing: 0.5px; white-space: nowrap; padding-top: 2px; min-width: 60px; }
.focus-bullets { flex: 1; }
.focus-bullet { font-size: 10.5px; line-height: 1.4; margin-bottom: 4px; }
.slide-footer {
  background: var(--slide-navy); color: rgba(255,255,255,0.7);
  padding: 4px 14px; font-size: 8.5px; display: flex;
  justify-content: space-between; flex-shrink: 0;
}
@media print {
  body { padding: 0; background: none; }
  .slide-wrapper { margin: 0; page-break-after: always; }
  .slide-container { box-shadow: none; width: 100%; height: 100vh; }
}
"""


def _bullet_html(bold_lead: str, body: str, lead_class: str) -> str:
    lead = f'<span class="bold-lead {lead_class}">{bold_lead}: </span>' if bold_lead else ""
    return (
        f'<div class="bullet">'
        f'<span class="bullet-dot">•</span>'
        f'<span>{lead}{body}</span>'
        f'</div>'
    )


def _slide_html(slide_data: dict, slide_num: int, total: int, week_start: str, week_end: str) -> str:
    title = slide_data.get("slide_title", "")
    subheader = slide_data.get("subheader", "")
    progress_bullets = "".join(
        _bullet_html(b.get("bold_lead", ""), b.get("body", ""), "green")
        for b in slide_data.get("progress", [])
    )
    watch_bullets = "".join(
        _bullet_html(b.get("bold_lead", ""), b.get("body", ""), "orange")
        for b in slide_data.get("watch_areas", [])
    )
    focus_bullets = "".join(
        f'<div class="focus-bullet">• {b.get("body", "")}</div>'
        for b in slide_data.get("focus_areas", [])
    )
    return f"""
<div class="slide-wrapper">
  <div class="slide-container">
    <div class="slide-header">
      <p class="slide-title">{title}</p>
      <p class="slide-subheader">{subheader}</p>
    </div>
    <div class="slide-body">
      <div class="progress-col">
        <div class="section-chip progress-chip">PROGRESS</div>
        <div class="section-content">{progress_bullets}</div>
      </div>
      <div class="watch-col">
        <div class="section-chip watch-chip">KEY WATCH AREAS</div>
        <div class="section-content">{watch_bullets}</div>
      </div>
    </div>
    <div class="focus-band">
      <div class="focus-label">FOCUS<br>AREAS</div>
      <div class="focus-bullets">{focus_bullets}</div>
    </div>
    <div class="slide-footer">
      <span>Week of {week_start} – {week_end}</span>
      <span>{slide_num} of {total}</span>
    </div>
  </div>
</div>"""


def render_html(
    slides: list[dict],
    week_start: str,
    week_end: str,
    out_path: Path,
) -> None:
    """Render slide JSON list to a self-contained HTML file."""
    total = len(slides)
    slides_html = "\n".join(
        _slide_html(s, i + 1, total, week_start, week_end)
        for i, s in enumerate(slides)
    )
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=1320">
<title>BIOS Executive Update – Week of {week_start}</title>
{GOOGLE_FONTS_LINK}
<style>
{CSS_BASE}
{CSS_COMPONENTS}
{_SLIDE_CSS}
</style>
</head>
<body>
{slides_html}
</body>
</html>"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")
```

- [ ] **Step 4: Run tests — all must pass**

```
python -m pytest tests/test_exec_slides_html.py -v
```

- [ ] **Step 5: Commit**

```bash
git add exec_slides/scripts/slide_renderer_html.py tests/test_exec_slides_html.py
git commit -m "feat(exec-slides): HTML renderer with slide-fidelity CSS layout"
```

---

### Task 6: Entry Point, Prompts, Overrides, and Orchestrator Wiring

**Files:**
- Create: `Reporting/exec_slides/scripts/generate_exec_slides.py`
- Modify: `Reporting/orchestrator/config/orchestrator_config.json`
- Test: `Reporting/tests/test_exec_slides_generate.py`

**Interfaces:**
- Consumes: all of Tasks 1–5; `ai_client.call`; `assemble_bundle`; both renderers
- Produces: `outputs/bios_exec_update_YYYY-MM-DD.pptx`, `.html`, `prior_week_slide.json`

- [ ] **Step 1: Write tests for the gate/guard/override logic**

```python
# Reporting/tests/test_exec_slides_generate.py
import sys, os, json, sqlite3, tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared", "scripts"))

from generate_exec_slides import (
    _is_friday,
    _pipeline_is_ready,
    _apply_overrides,
    _save_prior_week,
)


def test_is_friday_true():
    assert _is_friday(date(2026, 9, 11)) is True   # a Friday


def test_is_friday_false():
    assert _is_friday(date(2026, 9, 10)) is False   # Thursday


def test_pipeline_is_ready_false_when_stale(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT)"
    )
    conn.execute("INSERT INTO qualification_history VALUES ('2026-09-08', 'November 2026')")
    conn.commit()
    assert _pipeline_is_ready(conn, date(2026, 9, 11)) is False


def test_pipeline_is_ready_true_when_current(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT)"
    )
    conn.execute("INSERT INTO qualification_history VALUES ('2026-09-11', 'November 2026')")
    conn.commit()
    assert _pipeline_is_ready(conn, date(2026, 9, 11)) is True


def test_apply_overrides_replaces_subheader():
    slides = [{"slide_title": "BIOS | Program Headlines", "subheader": "Original"}]
    overrides = {"slides": {"BIOS | Program Headlines": {"subheader": "Overridden"}}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["subheader"] == "Overridden"


def test_apply_overrides_replaces_bullet_by_index():
    slides = [{
        "slide_title": "BIOS | Program Headlines",
        "progress": [{"bold_lead": "Old Lead", "body": "Old body"}],
        "watch_areas": [],
        "focus_areas": [],
    }]
    overrides = {"slides": {"BIOS | Program Headlines": {
        "progress": {"0": {"bold_lead": "New Lead", "body": "New body"}}
    }}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["progress"][0]["bold_lead"] == "New Lead"


def test_apply_overrides_no_match_unchanged():
    slides = [{"slide_title": "BIOS | Program Headlines", "subheader": "Original"}]
    overrides = {"slides": {}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["subheader"] == "Original"


def test_save_prior_week_writes_json(tmp_path):
    slides = [{"slide_title": "BIOS | Program Headlines"}]
    _save_prior_week(tmp_path, slides)
    out = tmp_path / "exec_slides" / "outputs" / "prior_week_slide.json"
    assert out.exists()
    data = json.loads(out.read_text())
    assert data["slides"][0]["slide_title"] == "BIOS | Program Headlines"
```

- [ ] **Step 2: Run test to confirm failure**

```
python -m pytest tests/test_exec_slides_generate.py -v
```

- [ ] **Step 3: Implement `generate_exec_slides.py`**

```python
# Reporting/exec_slides/scripts/generate_exec_slides.py
"""
Weekly executive slide generator.
Runs every Friday (self-gates on other days unless --force).
Produces PPTX + HTML from 9-source delivery intelligence via 2-pass Opus synthesis.

Usage:
  python generate_exec_slides.py [--root <Reporting/>] [--as-of YYYY-MM-DD] [--force] [--dry-run]
"""
import argparse, json, os, sqlite3, sys
from datetime import date
from pathlib import Path

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_SLIDES_DIR = os.path.dirname(_SCRIPTS_DIR)
_ROOT_DIR = os.path.dirname(_EXEC_SLIDES_DIR)
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from shared_lib import open_db, get_db_path
from ai_client import call as ai_call, AIUnavailableError
from assemble_slide_context import assemble_bundle
from slide_renderer_pptx import render_pptx
from slide_renderer_html import render_html

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]

# ── Release display names (IPP release → slide title suffix) ──────────────
_RELEASE_SLIDE_NAMES = {
    "November 2026": "NOAM Coil",
    "Q4 Nov 2026": "Nov Q4",
    "Q3 Aug 2026": "Aug Q3",
    "August 2026": "August 2026",
}

# ── Pass 1 system prompt ───────────────────────────────────────────────────
_PASS1_SYSTEM = """You are a senior program delivery analyst preparing an internal briefing note for an executive communications writer. This note will NEVER be shown to stakeholders — it is internal reasoning material only.

You have been given a structured data bundle covering the 5 business days ending on the as_of date for the BIOS ERP program. Synthesise this into a coherent analytical narrative.

TEMPORAL RECONCILIATION — MEETING SIGNALS:
For each meeting signal, classify it against the 5-business-day data window using the meeting date provided:
- SUPERSEDED: concern flagged in meeting AND data shows resolution AFTER the meeting date → omit from Watch Areas; evaluate for Progress if notable
- CORROBORATED: concern flagged in meeting AND data still confirms it active → strong dual-source signal
- UNVERIFIED: concern in meeting AND no data movement either way → note as stakeholder-reported only
- MEETING-AHEAD-OF-DATA: meeting reports completion but data not yet updated → probable Progress signal, frame carefully ("confirmed via leadership alignment, data entry pending")
- FORWARD-LOOKING: meeting flagged a future risk not yet in data → Focus Areas candidate only
Do NOT write these classification labels in your output. Use them to govern how you frame each claim.

RAID AND DEFECT FRESHNESS:
- A RAID open and unchanged for >10 business days is background context, not a this-week watch area. Only surface if: newly escalated or status-changed this week; this week's data directly implicates it; or a meeting referenced it this week.
- Defect counts are only a watch area if materially increased week-over-week. Stable-but-elevated counts are context, not signal.

DATA-VS-DATA CONFLICTS:
Where IPP shows a feature complete but open P1/P2 defects exist against it in JIRA, reason through whether completion is premature. State the narrative conclusion — do not surface raw numbers or discrepancy language.

PRIOR WEEK OPEN LOOPS:
If prior week slide JSON is provided, address each Watch Area and Focus Area item: resolved (may become this week's Progress), progressed (update narrative), still open (carry forward with current context).

SCOPE DECISIONS:
Deliberate scope decisions — deferrals, cuts, phased delivery to protect a go-live date — are program progress. Frame as active steering, not setbacks.

CROSS-RELEASE INTERDEPENDENCIES (Headlines layer only):
Identify items creating downstream risk across releases (e.g., October issue pulling scope into November).

CAUSAL CHAINS:
Identify where visible (e.g., "defect surge correlates with this week's UAT site visit — suggests test execution uncovered latent issues rather than new development failures").

ABSENCE SIGNALS:
Note risks in meeting minutes with no corresponding RAID, and features with active defects but no escalation. These inform framing but are NOT stated on the slide.

THIN DATA:
If the bundle is sparse, say so explicitly and flag which sections may need fewer bullets.

CONFIDENCE TAGGING:
Tag each material claim: [DATA] for quantified signals, [MEETING] for stakeholder-reported sentiment, [INFERRED] for reasonable conclusions not directly stated.

STRUCTURE — write exactly these sections:
## Headlines Layer
(Program-wide narrative — delivery momentum, cross-release signals, major program changes)

## [Release Name] Layer
(Per-release deep-dive — feature-level specifics, defect category breakdowns by affected workflow, workstream attribution)
...one section per active release...

Length: 800–1400 words. Internal reasoning only."""

# ── Pass 2 system prompt ───────────────────────────────────────────────────
_PASS2_SYSTEM = """You are an executive communications writer translating an analyst brief into slide content for VP-level program leadership and senior program stakeholders. They have strategic visibility but do not track delivery details day-to-day.

LANGUAGE RULES:
- No JIRA ticket IDs, field names, fix version identifiers, or system terminology
- Translate to business language ("the November release scope" not "the 2026.Nov fix version delta")
- [MEETING]-tagged claims must be framed as "stakeholder-reported" or "confirmed via leadership alignment"
- [DATA]-tagged claims may be stated with specificity
- [INFERRED] claims must be framed as conclusions, not facts

OUTPUT: Return ONLY valid JSON — no preamble, no markdown fences, no explanation. Exactly this structure:
{"slide_title": "...", "subheader": "...", "progress": [{"bold_lead": "...", "body": "..."}], "watch_areas": [{"bold_lead": "...", "body": "..."}], "focus_areas": [{"body": "..."}]}

SUBHEADER (required): One sentence, ≤180 characters, containing:
[quantified or characterised status] + [trajectory or trend] + [organizational response or stakes]
Example: "NOAM Coil UAT is at 60% entering week three — behind pace — and cross-program resources have been redirected to close the gap before the Oct 30 blackout."

PROGRESS (2–5 bullets — data-driven, no padding):
- bold_lead: ≤6 words, Title Case
- body: 1–2 sentences
- NEVER write "X completed" without explaining what X does, who benefits, what it enables/unblocks/delivers
- Do NOT pad to reach 5 bullets — 2 strong specific bullets beat 5 with filler
- At least one must be feature-level (specific capability or functionality, not just release-level)
- Scope decisions this week are valid Progress bullets — frame as active program steering
- Bias: delivery momentum and business outcomes

WATCH AREAS (2–4 bullets — freshness gated):
- bold_lead: ≤6 words, Title Case
- body: 1–2 sentences
- NEVER reference anything marked complete in Progress
- Name the specific functionality affected, not just the category ("print label formatting defects affecting Kankakee coil labeling" not "printer defects")
- Only surface RAIDs that moved this week or are directly implicated by this week's data
- Only surface defects if week-over-week count materially increased
- No re-summarizing of Progress content

FOCUS AREAS (2–3 bullets, body only — no bold_lead):
- Forward-looking only, time-bound where possible ("through [date]", "by [milestone]")
- State HOW the action is being delivered, not just what it is
- No hygiene items (no "schedule meetings", no "update trackers")"""


# ── Pure helper functions (tested directly) ────────────────────────────────

def _is_friday(d: date) -> bool:
    return d.weekday() == 4


def _pipeline_is_ready(db: sqlite3.Connection, as_of: date) -> bool:
    """Return True if qualification_history has a row for today."""
    try:
        row = db.execute(
            "SELECT MAX(run_date) as latest FROM qualification_history"
        ).fetchone()
        return row and row[0] == as_of.isoformat()
    except sqlite3.OperationalError:
        return False


def _apply_overrides(slides: list[dict], overrides: dict) -> list[dict]:
    """Merge editorial overrides into slide JSON list. Mutates a copy."""
    import copy
    result = copy.deepcopy(slides)
    slide_overrides = overrides.get("slides", {})
    for slide in result:
        title = slide.get("slide_title", "")
        if title not in slide_overrides:
            continue
        ov = slide_overrides[title]
        if "subheader" in ov:
            slide["subheader"] = ov["subheader"]
        for section in ("progress", "watch_areas", "focus_areas"):
            if section in ov:
                for idx_str, bullet_ov in ov[section].items():
                    idx = int(idx_str)
                    if idx < len(slide.get(section, [])):
                        slide[section][idx].update(bullet_ov)
    return result


def _save_prior_week(root: Path, slides: list[dict]) -> None:
    out = root / "exec_slides" / "outputs" / "prior_week_slide.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"slides": slides}, indent=2), encoding="utf-8")


def _load_overrides(root: Path) -> dict:
    p = root / "exec_slides" / "exec_slide_overrides.json"
    if not p.exists():
        return {"slides": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"slides": {}}


def _call_pass2(brief: str, slide_title: str, layer_hint: str,
                week_start: str, week_end: str, is_deep_dive: bool) -> dict:
    """Call Opus Pass 2 for one slide. Retries once on JSON parse failure."""
    elaboration = (
        " Go deeper than the Headlines slide: name specific capabilities and features, "
        "break down defect categories by affected workflow, attribute by workstream."
        if is_deep_dive else ""
    )
    user_msg = (
        f"Using the analyst brief below, generate the slide JSON for: {slide_title}\n"
        f"Draw primarily from the '{layer_hint}' section of the brief.{elaboration}\n"
        f"Week: {week_start} to {week_end}\n\n"
        f"ANALYST BRIEF:\n{brief}"
    )
    for attempt in range(2):
        result = ai_call(
            task="exec_slide_synthesis_json",
            messages=[{"role": "user", "content": user_msg}],
            system=_PASS2_SYSTEM,
        )
        raw = result.content.strip()
        # Strip accidental markdown fences
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        try:
            data = json.loads(raw)
            data.setdefault("slide_title", slide_title)
            return data
        except json.JSONDecodeError:
            if attempt == 0:
                print(f"[exec_slides] JSON parse failed on Pass 2 for {slide_title}, retrying...")
                continue
            raise RuntimeError(f"Pass 2 returned invalid JSON for {slide_title} after retry")


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Generate weekly executive slides")
    parser.add_argument("--root", default=None, help="Path to Reporting/ directory")
    parser.add_argument("--as-of", default=None, help="Run date YYYY-MM-DD (default: today)")
    parser.add_argument("--force", action="store_true", help="Skip Friday gate and stale-data guard")
    parser.add_argument("--dry-run", action="store_true", help="Assemble bundle but skip AI and render")
    args = parser.parse_args()

    # Resolve root
    if args.root:
        root = Path(args.root).resolve()
    else:
        root = Path(_ROOT_DIR).resolve()

    # Resolve run date
    as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()

    # ── Friday gate ───────────────────────────────────────────────────────
    if not _is_friday(as_of) and not args.force:
        print(f"[exec_slides] Not Friday ({as_of.strftime('%A')}). Skipping. Use --force to override.")
        return 0

    # ── Pipeline readiness guard ──────────────────────────────────────────
    db_path = get_db_path(str(root))
    db = open_db(db_path)
    db.row_factory = sqlite3.Row
    if not _pipeline_is_ready(db, as_of) and not args.force:
        try:
            latest = db.execute("SELECT MAX(run_date) as d FROM qualification_history").fetchone()["d"]
        except Exception:
            latest = "unknown"
        print(f"[exec_slides] Pipeline data is stale (last run: {latest}). Run the full pipeline first or use --force.")
        db.close()
        return 1
    db.close()

    print(f"[exec_slides] Assembling bundle for week ending {as_of.isoformat()}...")
    try:
        bundle = assemble_bundle(root, as_of, NEAR_TERM_RELEASES)
    except Exception as exc:
        print(f"[exec_slides] Bundle assembly failed: {exc}")
        return 1

    week_start = bundle["week_start"]
    week_end = bundle["week_end"]

    if args.dry_run:
        print(f"[exec_slides] Dry run — bundle assembled ({len(bundle['release_contexts'])} releases). Skipping AI and render.")
        return 0

    # ── Pass 1: deck-level analyst brief ─────────────────────────────────
    print("[exec_slides] Running Pass 1 (deck-level analyst brief)...")
    try:
        pass1_result = ai_call(
            task="exec_slide_synthesis_brief",
            messages=[{"role": "user", "content": json.dumps(bundle, indent=2, default=str)}],
            system=_PASS1_SYSTEM,
        )
        brief = pass1_result.content
        print(f"[exec_slides] Pass 1 complete ({pass1_result.output_tokens} output tokens)")
    except AIUnavailableError as exc:
        print(f"[exec_slides] AI unavailable for Pass 1: {exc}")
        return 1

    # ── Pass 2: per-slide JSON ─────────────────────────────────────────────
    slides_json: list[dict] = []

    # Headlines slide
    print("[exec_slides] Generating: BIOS | Program Headlines")
    try:
        headlines = _call_pass2(
            brief, "BIOS | Program Headlines", "Headlines Layer",
            week_start, week_end, is_deep_dive=False,
        )
        slides_json.append(headlines)
    except (AIUnavailableError, RuntimeError) as exc:
        print(f"[exec_slides] Failed generating Headlines slide: {exc}")
        return 1

    # Deep-dive slides per active release (nearest go-live first)
    for rel in NEAR_TERM_RELEASES:
        display_name = _RELEASE_SLIDE_NAMES.get(rel, rel)
        slide_title = f"BIOS | {display_name}"
        layer_hint = f"{rel} Layer"
        print(f"[exec_slides] Generating: {slide_title}")
        try:
            deep = _call_pass2(
                brief, slide_title, layer_hint,
                week_start, week_end, is_deep_dive=True,
            )
            slides_json.append(deep)
        except (AIUnavailableError, RuntimeError) as exc:
            print(f"[exec_slides] Failed generating {slide_title}: {exc}")
            return 1

    # ── Apply editorial overrides ─────────────────────────────────────────
    overrides = _load_overrides(root)
    slides_json = _apply_overrides(slides_json, overrides)

    # ── Persist prior-week context ─────────────────────────────────────────
    _save_prior_week(root, slides_json)

    # ── Render PPTX ───────────────────────────────────────────────────────
    out_dir = root / "exec_slides" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    date_tag = as_of.isoformat()
    pptx_path = out_dir / f"bios_exec_update_{date_tag}.pptx"
    html_path = out_dir / f"bios_exec_update_{date_tag}.html"

    print(f"[exec_slides] Rendering PPTX → {pptx_path.name}")
    render_pptx(slides_json, week_start, week_end, pptx_path)

    print(f"[exec_slides] Rendering HTML → {html_path.name}")
    render_html(slides_json, week_start, week_end, html_path)

    print(f"[exec_slides] Done. {len(slides_json)} slides written.")
    print(f"  PPTX: {pptx_path}")
    print(f"  HTML: {html_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests — all must pass**

```
python -m pytest tests/test_exec_slides_generate.py -v
```

- [ ] **Step 5: Wire orchestrator**

Open `Reporting/orchestrator/config/orchestrator_config.json`. Add the following step object to the `"steps"` array (insert before the `platform_hub` step):

```json
{
  "id": "exec_slides",
  "label": "Weekly Executive Slides",
  "script": "exec_slides/scripts/generate_exec_slides.py",
  "enabled": true,
  "order": 28,
  "depends_on": ["signal_drift", "meeting_minutes_brief", "cs_jira_enrichment", "sentinel"],
  "description": "Generates PPTX + HTML executive update from delivery intelligence (self-gates to Fridays unless --force)"
}
```

Verify JSON is valid:
```
python -c "import json; json.load(open('orchestrator/config/orchestrator_config.json'))"
```

- [ ] **Step 6: Run full test suite to check for regressions**

```
python -m pytest tests/ -v --tb=short -q
```
Expected: all previously passing tests still pass; new tests pass.

- [ ] **Step 7: Commit**

```bash
git add exec_slides/scripts/generate_exec_slides.py \
        tests/test_exec_slides_generate.py \
        orchestrator/config/orchestrator_config.json
git commit -m "feat(exec-slides): entry point with 2-pass Opus synthesis, overrides, orchestrator wiring"
```

---

## Self-Review

**Spec coverage check:**

| Spec requirement | Task |
|---|---|
| 9 data sources assembled | Task 2 |
| `_biz_days` utility | Task 1 |
| Materiality threshold for fix-version shifts | Task 2 (`_is_material_shift`) |
| RAID freshness gate (>10 biz days) | Task 2 (`query_raids_crs`) |
| Meeting minutes temporal reconciliation | Task 6 (Pass 1 prompt) |
| Data-vs-data conflict reasoning | Task 6 (Pass 1 prompt) |
| Prior week continuity | Tasks 2 (`load_prior_week`) + 6 (`_save_prior_week`) |
| Scope decisions as valid Progress | Task 6 (Pass 1 + Pass 2 prompts) |
| Cross-release interdependency (Headlines) | Task 6 (Pass 1 prompt) |
| Anti-hygiene / "so what" mandatory | Task 6 (Pass 2 prompt) |
| Thin data / no padding | Task 6 (Pass 2 prompt) |
| Freshness-gated Watch Areas | Task 6 (Pass 2 prompt) |
| Deck-level Pass 1, per-slide Pass 2 | Task 6 |
| PPTX: correct colours, Calibri, 13.33"×7.5" | Task 4 |
| HTML: shared_design, DM Sans, f-strings | Task 5 |
| Editorial overrides sidecar | Tasks 1 + 6 |
| Friday self-gate | Task 6 (`_is_friday`) |
| Pipeline readiness guard | Task 6 (`_pipeline_is_ready`) |
| Prior-week JSON persisted | Task 6 (`_save_prior_week`) |
| Slide date stamp ("Week of…") | Tasks 4 + 5 |
| Orchestrator step (before platform_hub) | Task 6 Step 5 |
| `python-pptx>=1.0.2` in requirements.txt | Task 1 |
| AI tasks in ai_models.json + opus_allowlist | Task 3 |
| NEAR_TERM_RELEASES as canonical list | Task 6 |
| Pass 2 JSON retry on parse failure | Task 6 (`_call_pass2`) |
| outputs/ gitignored | Task 1 |

**Placeholder scan:** None found — all steps contain actual code.

**Type consistency:** `render_pptx` and `render_html` both accept `list[dict]`, `str`, `str`, `Path` — consistent across Tasks 4, 5, and 6. `assemble_bundle` returns `dict` consumed in Task 6. `biz_days` returns `list[date]` consumed in Task 2.
