"""Tests for rationalization_engine.py"""
import sqlite3
import pytest
from datetime import date, timedelta
from unittest.mock import patch

# Add exec_slides/scripts to path
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

from rationalization_engine import RationalizedSignal, rationalize, format_for_context


def _make_db():
    """In-memory SQLite with minimal schema for testing."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, issue_type TEXT, status TEXT, priority TEXT,
            summary TEXT, updated_at TEXT, active_flag INTEGER DEFAULT 1,
            route_bucket TEXT, client TEXT DEFAULT 'SW', account TEXT DEFAULT 'BIOS',
            extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT NOT NULL,
            fix_version_name TEXT NOT NULL
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT PRIMARY KEY,
            jira_fix_version TEXT,
            match_type TEXT NOT NULL,
            notes TEXT,
            rule_applied TEXT,
            first_seen_utc TEXT NOT NULL,
            last_verified_utc TEXT NOT NULL
        );
    """)
    return db


def test_resolved_since_meeting_r1():
    """R1: meeting referenced JIRA key that is now Done → RESOLVED_SINCE_MEETING signal."""
    db = _make_db()
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-99001", "Change Request", "Done / Change Implemented", "P2 High",
         "Test CR", "2026-09-17T10:00:00", 1, "change", "SW", "BIOS", "{}"),
    )
    meeting_with_annotation = {
        "session_date": "2026-09-17",
        "session_title": "CCB Intake",
        "brief_text": "BDEV-99001 needs resolution.",
        "decisions": "",
        "risks": "",
        "jira_annotations": (
            "JIRA STATUS AS OF TODAY:\n"
            "  BDEV-99001 (Change Request) — current status: Done / Change Implemented [RESOLVED]"
        ),
    }
    signals = rationalize(db, [meeting_with_annotation], [], ["November 2026"])
    resolved = [s for s in signals if s.signal_type == "RESOLVED_SINCE_MEETING"]
    assert len(resolved) == 1
    assert resolved[0].jira_key == "BDEV-99001"
    assert resolved[0].recommendation == "progress"
    assert "CCB Intake" in resolved[0].sources[0]


def test_still_open_r2():
    """R2: meeting referenced JIRA key still open → STILL_OPEN signal."""
    db = _make_db()
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-99002", "RAID: Risk", "In Progress", "P1 Critical",
         "Printer Risk", "2026-09-17T10:00:00", 1, "raid", "SW", "BIOS", "{}"),
    )
    meeting = {
        "session_date": "2026-09-14",
        "session_title": "Business Readiness Connect",
        "brief_text": "BDEV-99002 label printer readiness flagged.",
        "decisions": "", "risks": "",
        "jira_annotations": (
            "JIRA STATUS AS OF TODAY:\n"
            "  BDEV-99002 (RAID: Risk) — current status: In Progress [STILL OPEN] (last updated 2026-09-17)"
        ),
    }
    signals = rationalize(db, [meeting], [], ["November 2026"])
    open_sigs = [s for s in signals if s.signal_type == "STILL_OPEN"]
    assert len(open_sigs) == 1
    assert open_sigs[0].jira_key == "BDEV-99002"
    assert open_sigs[0].recommendation == "watch"


def test_partial_completion_r3():
    """R3: IPP milestone Complete but release has >10 active JIRA features → PARTIAL_COMPLETION.

    Uses a scoped fix-version count (via issue_fix_version join) rather than the
    old global count.  normalize_ipp_release is mocked so the test does not
    depend on release_mapping.json being present on disk.
    """
    db = _make_db()
    # Insert 15 active Features linked to fix version "2026.Nov"
    for i in range(15):
        db.execute(
            "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"BDEV-F{i:04d}", "Feature", "UAT Testing", "P2 High",
             f"Feature {i}", "2026-09-17", 1, "agile", "SW", "BIOS", "{}"),
        )
        db.execute(
            "INSERT INTO issue_fix_version (issue_key, fix_version_name) VALUES (?, ?)",
            (f"BDEV-F{i:04d}", "2026.Nov"),
        )

    ipp_completions = [
        {"activity": "UAT Execution", "release": "November 2026",
         "milestone": "UAT: Execution & Defect Resolution", "team": "Deployment"}
    ]

    # Mock normalize_ipp_release so the test is not filesystem-dependent
    mock_norm = {"jira_fix_version": "2026.Nov", "match_type": "auto", "notes": "", "rule_applied": "monthly"}
    with patch("rationalization_engine.normalize_ipp_release", return_value=mock_norm):
        signals = rationalize(db, [], ipp_completions, ["November 2026"], mapping_cfg={})

    partial = [s for s in signals if s.signal_type == "PARTIAL_COMPLETION"]
    assert len(partial) == 1
    assert partial[0].release == "November 2026"
    assert partial[0].recommendation == "progress_with_qualifier"
    assert "15" in partial[0].description


def test_raid_corroborated_r4():
    """R4: RAID key appears in meeting text within last 14 days → RAID_CORROBORATED."""
    db = _make_db()
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-64531", "RAID: Issue", "In Progress", "P1 Critical",
         "Label Printer Readiness", "2026-09-17", 1, "raid", "SW", "BIOS", "{}"),
    )
    meeting = {
        "session_date": "2026-09-17",
        "session_title": "Business Readiness Connect",
        "brief_text": "Kankakee printer issue BDEV-64531 still unresolved.",
        "decisions": "", "risks": "",
        "jira_annotations": "",
    }
    signals = rationalize(db, [meeting], [], ["November 2026"])
    corroborated = [s for s in signals if s.signal_type == "RAID_CORROBORATED"]
    assert len(corroborated) >= 1
    match = next(s for s in corroborated if s.jira_key == "BDEV-64531")
    assert match.meeting_date == "2026-09-17"
    assert match.recommendation == "watch"


def test_no_duplicates_across_signals():
    """R1 claim on BDEV-99003 must suppress R4 even when the row is R4-eligible.

    The DB row satisfies every R4 filter (route_bucket='raid', priority='P1 Critical',
    status='In Progress' i.e. not Done).  The meeting brief_text mentions the key so R4
    would normally pick it up.  But jira_annotations carries [RESOLVED], so R1 claims
    the key first.  Without the ``if key in r1_r2_keys`` guard in _r4_signals the key
    would appear twice; the guard makes it appear exactly once.
    """
    db = _make_db()
    db.execute(
        "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("BDEV-99003", "RAID: Risk", "In Progress", "P1 Critical",
         "Active RAID risk", "2026-09-17", 1, "raid", "SW", "BIOS", "{}"),
    )
    meeting = {
        "session_date": "2026-09-17",
        "session_title": "CCB Intake",
        # brief_text mentions the key → R4 regex would match
        "brief_text": "BDEV-99003 was discussed but already resolved.",
        "decisions": "", "risks": "",
        # jira_annotations carries [RESOLVED] → R1 claims the key
        "jira_annotations": (
            "JIRA STATUS AS OF TODAY:\n"
            "  BDEV-99003 (RAID: Risk) — current status: In Progress [RESOLVED]"
        ),
    }
    signals = rationalize(db, [meeting], [], ["November 2026"])
    matched = [s for s in signals if s.jira_key == "BDEV-99003"]
    # R1 wins; R4 must not add a second signal for the same key
    assert len(matched) == 1, f"Expected 1 signal for BDEV-99003, got {len(matched)}"
    assert matched[0].signal_type == "RESOLVED_SINCE_MEETING"


def test_format_for_context_empty():
    result = format_for_context([])
    assert result == ""


def test_format_for_context_progress():
    sig = RationalizedSignal(
        signal_type="RESOLVED_SINCE_MEETING",
        jira_key="BDEV-99001",
        release=None,
        meeting_date="2026-09-17",
        meeting_title="CCB Intake",
        description="BDEV-99001 confirmed resolved.",
        recommendation="progress",
        sources=["Meeting: 2026-09-17 CCB Intake"],
    )
    result = format_for_context([sig])
    assert "[→ PROGRESS]" in result
    assert "BDEV-99001" in result
    assert "RATIONALIZED CROSS-SOURCE SIGNALS" in result
