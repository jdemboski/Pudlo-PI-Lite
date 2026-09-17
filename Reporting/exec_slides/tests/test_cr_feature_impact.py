"""Tests for query_cr_feature_impact in assemble_slide_context."""
import sqlite3, sys, os
from datetime import date, timedelta
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

from assemble_slide_context import query_cr_feature_impact


def _make_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, issue_type TEXT, status TEXT, priority TEXT,
            summary TEXT, updated_at TEXT, active_flag INTEGER DEFAULT 1,
            route_bucket TEXT, client TEXT DEFAULT 'SW', account TEXT DEFAULT 'BIOS',
            extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, issue_type TEXT,
            status TEXT, client TEXT DEFAULT 'SW', account TEXT DEFAULT 'BIOS'
        );
    """)
    return db


def test_returns_feature_counts_for_implemented_cr():
    db = _make_db()
    today = date.today().isoformat()
    db.execute("INSERT INTO release_mapping VALUES (?,?)", ("November 2026", "2026.Nov"))
    # CR implemented this week
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-CR001", "Change Request", "Done / Change Implemented", "P2 High",
         "Move Redwood Screens to Q4", today, 1, "change", "SW", "BIOS", '{}'),
    )
    db.execute("INSERT INTO issue_fix_version VALUES (?,?,?,?,?,?)",
               ("BDEV-CR001", "2026.Nov", "Change Request", "Done / Change Implemented", "SW", "BIOS"))
    # 3 Features linked to this CR via fix version
    for i in range(3):
        key = f"BDEV-F{i:04d}"
        status = "UAT Testing" if i < 2 else "Done"
        db.execute(
            "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, "Feature", status, "P2 High", f"Redwood Feature {i}", today, 1, "agile", "SW", "BIOS", '{}'),
        )
        db.execute("INSERT INTO issue_fix_version VALUES (?,?,?,?,?,?)",
                   (key, "2026.Nov", "Feature", status, "SW", "BIOS"))

    days = [date.today() - timedelta(days=i) for i in range(5)]
    mapping_cfg = {}

    import unittest.mock as mock
    with mock.patch("assemble_slide_context.normalize_ipp_release",
                    return_value={"jira_fix_version": "2026.Nov"}):
        result = query_cr_feature_impact(db, days, ["November 2026"], mapping_cfg)

    assert len(result) >= 1
    cr = next((r for r in result if r["cr_key"] == "BDEV-CR001"), None)
    assert cr is not None
    assert cr["feature_count"] == 3
    assert cr["in_flight_count"] == 2  # 2 not Done


def test_excludes_crs_not_updated_this_week():
    db = _make_db()
    old_date = (date.today() - timedelta(days=30)).isoformat()
    db.execute("INSERT INTO release_mapping VALUES (?,?)", ("November 2026", "2026.Nov"))
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-OLD", "Change Request", "Done / Change Implemented", "P2 High",
         "Old CR", old_date, 1, "change", "SW", "BIOS", '{}'),
    )
    db.execute("INSERT INTO issue_fix_version VALUES (?,?,?,?,?,?)",
               ("BDEV-OLD", "2026.Nov", "Change Request", "Done / Change Implemented", "SW", "BIOS"))
    days = [date.today() - timedelta(days=i) for i in range(5)]

    import unittest.mock as mock
    with mock.patch("assemble_slide_context.normalize_ipp_release",
                    return_value={"jira_fix_version": "2026.Nov"}):
        result = query_cr_feature_impact(db, days, ["November 2026"], {})

    assert not any(r["cr_key"] == "BDEV-OLD" for r in result)
