"""release_context.py — shared per-release context helpers for the Releases surfaces.

Centralizes two pieces of logic that `release_hub.py`, `release_report.py`, and
`release_dashboard.py` all need but previously either duplicated or skipped:

  1. Named Feature/Bug/RAID/CR item lookup by JIRA fix version, from the
     reporting DB (`shared/db/reporting.db` or `JIRA/db/jira_reporting.db`).
     Originally implemented only inside release_hub.py's AI-narrative path
     (`_get_db_context`) and thrown away when `--narrative` was off. This
     module makes it independently reusable so named items can render on the
     page without requiring the AI narrative flag.

  2. `release_drift_warnings.json` loading (written by `release_sentinel.py`).
     Originally read only by release_hub.py; this module lets release_report.py
     and release_dashboard.py surface the same warnings instead of staying
     silent about mapping drift.

Consumer-only — never writes to the DB or any JSON file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Reporting DB discovery + named-item lookup
# ---------------------------------------------------------------------------

def find_db(root: Path) -> Path | None:
    """Return the first existing reporting DB under *root*, or None."""
    candidates = [
        root / "shared" / "db" / "reporting.db",
        root / "JIRA" / "db" / "jira_reporting.db",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def get_db_context(db_path: Path | None, fix_version: str, limit: int = 18) -> dict[str, list[dict]]:
    """Query issue_fix_version + issue_current for actual JIRA item summaries.

    Returns a dict with keys: features, bugs_open, bugs_done, raid_open, crs_open.
    Each value is a list of dicts: {issue_key, summary, status, priority}.
    Falls back to empty lists if the DB or fix_version is unavailable, or on
    any query error (never raises).
    """
    empty: dict[str, list[dict]] = dict(features=[], bugs_open=[], bugs_done=[], raid_open=[], crs_open=[])
    if not db_path or not fix_version:
        return empty
    try:
        import sqlite3
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row

        def _q(sql: str, params: tuple = ()) -> list[dict]:
            return [
                dict(issue_key=r["issue_key"], summary=r["summary"] or "",
                     status=r["status"], priority=r["priority"], assignee=r["assignee"] or "")
                for r in con.execute(sql, params).fetchall()
            ]

        base = """
            SELECT DISTINCT ifv.issue_key, COALESCE(ic.summary, '') AS summary,
                   ifv.status, ifv.priority, ic.assignee
            FROM issue_fix_version ifv
            LEFT JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            WHERE ifv.fix_version_name = ?
              AND COALESCE(ifv.canonical_release_flag, 1) = 1"""

        features = _q(base + " AND ifv.issue_type = 'Feature' ORDER BY ifv.issue_key LIMIT ?",
                      (fix_version, limit))

        bugs_open = _q(base + """
            AND ifv.issue_type = 'Bug'
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled')
            ORDER BY CASE ifv.priority WHEN 'P1 Critical' THEN 1 WHEN 'P2 High' THEN 2 ELSE 3 END, ifv.issue_key
            LIMIT 8""", (fix_version,))

        bugs_done = _q(base + """
            AND ifv.issue_type = 'Bug'
            AND ifv.status IN ('Done','Closed','Resolved')
            ORDER BY ifv.issue_key LIMIT 5""", (fix_version,))

        raid_open = _q(base + """
            AND ifv.issue_type LIKE 'RAID%'
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled')
            ORDER BY CASE ifv.priority WHEN 'P1 Critical' THEN 1 WHEN 'P2 High' THEN 2 ELSE 3 END, ifv.issue_key
            LIMIT 8""", (fix_version,))

        crs_open = _q(base + """
            AND ifv.issue_type IN ('Change Request','CR')
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled','Rejected','Implemented')
            ORDER BY ifv.issue_key LIMIT 6""", (fix_version,))

        con.close()
        return dict(features=features, bugs_open=bugs_open, bugs_done=bugs_done,
                    raid_open=raid_open, crs_open=crs_open)
    except Exception as e:
        print(f"  [warn] release_context DB lookup failed for {fix_version}: {e}", file=sys.stderr)
        return empty


# ---------------------------------------------------------------------------
# Sentinel drift warnings (written by release_sentinel.py)
# ---------------------------------------------------------------------------

def load_sentinel_warnings(pages_dir: Path) -> list[dict[str, Any]]:
    """Load release_drift_warnings.json. Returns [] if absent/unreadable."""
    candidates = [
        pages_dir / "release_drift_warnings.json",
        pages_dir.parent.parent / "outputs" / "release_pages" / "release_drift_warnings.json",
    ]
    for p in candidates:
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data.get("warnings", [])
            except Exception:
                pass
    return []


def sentinel_for_release(warnings: list[dict], ipp_release: str) -> list[dict]:
    """Return unresolved critical/warning sentinel warnings for one release."""
    return [
        w for w in warnings
        if w.get("ipp_release") == ipp_release
        and w.get("severity") in ("critical", "warning")
        and not w.get("acknowledged", False)
    ]


def sentinel_by_release(warnings: list[dict]) -> dict[str, list[dict]]:
    """Group unresolved critical/warning sentinel warnings by ipp_release."""
    grouped: dict[str, list[dict]] = {}
    for w in warnings:
        if w.get("severity") not in ("critical", "warning") or w.get("acknowledged", False):
            continue
        rel = w.get("ipp_release")
        if not rel:
            continue
        grouped.setdefault(rel, []).append(w)
    return grouped
