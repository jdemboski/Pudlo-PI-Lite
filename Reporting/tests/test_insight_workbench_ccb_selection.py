import sqlite3
import sys
from pathlib import Path

_REPORTING = Path(__file__).resolve().parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

_JIRA_SCRIPTS = _REPORTING / "JIRA" / "scripts"
if str(_JIRA_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_JIRA_SCRIPTS))

import insight_workbench as iw  # noqa: E402


def test_is_ccb_cr_candidate_includes_ready_for_ccb_regardless_of_priority() -> None:
    assert iw.is_ccb_cr_candidate("P3 Medium", "Ready for CCB") is True
    assert iw.is_ccb_cr_candidate("P2 High", "Workstream Review") is True
    assert iw.is_ccb_cr_candidate("P3 Medium", "Workstream Review") is False


def test_should_force_include_ccb_cr_for_ready_status() -> None:
    assert iw.should_force_include_ccb_cr({"priority": "P3 Medium", "status": "Ready for CCB"}) is True
    assert iw.should_force_include_ccb_cr({"priority": "P2 High", "status": "Approved"}) is False


def test_fetch_cr_review_context_rows_includes_ready_for_ccb_p3() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE issue_current (
            client TEXT,
            account TEXT,
            issue_key TEXT,
            issue_id TEXT,
            issue_type TEXT,
            status TEXT,
            summary TEXT,
            project_key TEXT,
            priority TEXT,
            assignee TEXT,
            reporter TEXT,
            updated_at TEXT,
            resolved_at TEXT,
            due_date TEXT,
            route_bucket TEXT,
            extras_json TEXT,
            active_flag INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE issue_history (
            client TEXT,
            account TEXT,
            issue_key TEXT,
            is_current INTEGER,
            payload_json TEXT
        )
        """
    )
    rows = [
        (
            "SW", "BIOS", "BDEV-65401", "1", "Change Request", "Ready for CCB",
            "NOAM Coil Go-Live Date Change", "BDEV", "P3 Medium", "Owner", "Reporter",
            "2026-08-28T08:50:53.362-0400", "", "2026-08-28", "change", "{}", 1,
        ),
        (
            "SW", "BIOS", "BDEV-65000", "2", "Change Request", "Workstream Review",
            "P3 non-ready", "BDEV", "P3 Medium", "Owner", "Reporter",
            "2026-08-28T08:50:53.362-0400", "", "2026-08-28", "change", "{}", 1,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO issue_current (
            client, account, issue_key, issue_id, issue_type, status, summary, project_key,
            priority, assignee, reporter, updated_at, resolved_at, due_date, route_bucket,
            extras_json, active_flag
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )

    fetched = iw.fetch_cr_review_context_rows(conn, "SW", "BIOS", 0)
    keys = {row[0] for row in fetched}

    assert "BDEV-65401" in keys
    assert "BDEV-65000" not in keys
