"""tests/test_ss_hygiene.py — tests for Smartsheet/scripts/ss_hygiene.py (OPS-1)

Coverage targets
----------------
TestCheckMissingOwner       — check_missing_owner (4 tests)
TestCheckMissingDates       — check_missing_dates (4 tests)
TestCheckBlankStatus        — check_blank_status (3 tests)
TestCheckStaleUpdate        — check_stale_update (5 tests)
TestCheckOrphanedRow        — check_orphaned_row (3 tests)
TestCheckDuplicateActivity  — check_duplicate_activity (4 tests)
TestCheckOverdueUnflagged   — check_overdue_unflagged (5 tests)
TestCheckPendingArchive     — check_pending_archive (2 tests)
TestMake                    — _make theme/severity tagging (2 tests)
TestBuildThemeSummary       — build_theme_summary (4 tests)
TestUpsertAndPrune          — upsert_findings / prune_resolved / load_open_findings (6 tests)
TestRun                     — run() end-to-end against a temp DB (6 tests)
TestMain                    — main() CLI exit codes (3 tests)
                                                    Total ≈ 51
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loading
# ---------------------------------------------------------------------------

def _load_hygiene():
    root   = Path(__file__).parent.parent
    script = root / "Smartsheet" / "scripts" / "ss_hygiene.py"
    spec   = importlib.util.spec_from_file_location("ss_hygiene", script)
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_hyg = _load_hygiene()
_REPO_ROOT = Path(__file__).parent.parent


# ---------------------------------------------------------------------------
# Row builders
# ---------------------------------------------------------------------------

def _row(**overrides) -> dict:
    base = {
        "row_id": "100", "parent_id": None, "activity": "Do the thing",
        "release": "Oct 2026", "team_responsible": "PMO",
        "activity_owner": "Jane Doe", "depth_level": 2, "status": "In Progress",
        "start_date": "2026-08-01", "end_date": "2026-09-01",
        "project_milestone": "Milestone A", "flags": None, "archive": None,
        "last_updated_date": "2026-08-15T10:00:00Z",
    }
    base.update(overrides)
    return base


# ===========================================================================
# TestCheckMissingOwner
# ===========================================================================

class TestCheckMissingOwner:

    def test_flags_blank_owner_active_milestone(self):
        rows = [_row(activity_owner="")]
        findings = _hyg.check_missing_owner(rows)
        assert len(findings) == 1
        assert findings[0]["check_type"] == "missing_owner"
        assert findings[0]["theme"] == "Ownership Gaps"
        assert findings[0]["severity"] == "MEDIUM"

    def test_flags_none_owner(self):
        rows = [_row(activity_owner=None)]
        assert len(_hyg.check_missing_owner(rows)) == 1

    def test_ignores_owned_row(self):
        rows = [_row(activity_owner="Jane Doe")]
        assert _hyg.check_missing_owner(rows) == []

    def test_ignores_terminal_status(self):
        rows = [_row(activity_owner="", status="Complete")]
        assert _hyg.check_missing_owner(rows) == []

    def test_ignores_non_active_depth(self):
        rows = [_row(activity_owner="", depth_level=1)]  # Release-level
        assert _hyg.check_missing_owner(rows) == []


# ===========================================================================
# TestCheckMissingDates
# ===========================================================================

class TestCheckMissingDates:

    def test_flags_blank_start_date(self):
        rows = [_row(start_date="")]
        findings = _hyg.check_missing_dates(rows)
        assert len(findings) == 1
        assert "start date" in findings[0]["description"]

    def test_flags_blank_end_date(self):
        rows = [_row(end_date=None)]
        findings = _hyg.check_missing_dates(rows)
        assert len(findings) == 1
        assert "end date" in findings[0]["description"]

    def test_flags_both_blank(self):
        rows = [_row(start_date="", end_date="")]
        findings = _hyg.check_missing_dates(rows)
        assert len(findings) == 1
        assert "start date and end date" in findings[0]["description"]

    def test_ignores_complete_dates(self):
        rows = [_row()]
        assert _hyg.check_missing_dates(rows) == []

    def test_ignores_terminal_status(self):
        rows = [_row(start_date="", status="Not Applicable")]
        assert _hyg.check_missing_dates(rows) == []


# ===========================================================================
# TestCheckBlankStatus
# ===========================================================================

class TestCheckBlankStatus:

    def test_flags_blank_status(self):
        rows = [_row(status="")]
        findings = _hyg.check_blank_status(rows)
        assert len(findings) == 1
        assert findings[0]["theme"] == "Schedule Data Gaps"

    def test_flags_none_status(self):
        rows = [_row(status=None)]
        assert len(_hyg.check_blank_status(rows)) == 1

    def test_ignores_set_status(self):
        rows = [_row(status="At Risk")]
        assert _hyg.check_blank_status(rows) == []


# ===========================================================================
# TestCheckStaleUpdate
# ===========================================================================

class TestCheckStaleUpdate:

    def test_flags_old_update(self):
        now = datetime(2026, 8, 18, tzinfo=timezone.utc)
        rows = [_row(last_updated_date="2026-07-01T00:00:00Z")]
        findings = _hyg.check_stale_update(rows, 14, now)
        assert len(findings) == 1
        assert findings[0]["theme"] == "Stale Updates"

    def test_ignores_recent_update(self):
        now = datetime(2026, 8, 18, tzinfo=timezone.utc)
        rows = [_row(last_updated_date="2026-08-16T00:00:00Z")]
        assert _hyg.check_stale_update(rows, 14, now) == []

    def test_flags_null_last_updated(self):
        now = datetime(2026, 8, 18, tzinfo=timezone.utc)
        rows = [_row(last_updated_date=None)]
        findings = _hyg.check_stale_update(rows, 14, now)
        assert len(findings) == 1
        assert "No last-updated timestamp" in findings[0]["description"]

    def test_ignores_terminal_status(self):
        now = datetime(2026, 8, 18, tzinfo=timezone.utc)
        rows = [_row(last_updated_date=None, status="Complete")]
        assert _hyg.check_stale_update(rows, 14, now) == []

    def test_respects_custom_threshold(self):
        now = datetime(2026, 8, 18, tzinfo=timezone.utc)
        rows = [_row(last_updated_date="2026-08-10T00:00:00Z")]  # 8 days old
        assert _hyg.check_stale_update(rows, 14, now) == []
        assert len(_hyg.check_stale_update(rows, 5, now)) == 1


# ===========================================================================
# TestCheckOrphanedRow
# ===========================================================================

class TestCheckOrphanedRow:

    def test_flags_missing_parent(self):
        rows = [_row(row_id="1", parent_id="999")]
        findings = _hyg.check_orphaned_row(rows)
        assert len(findings) == 1
        assert findings[0]["theme"] == "Structural Issues"
        assert findings[0]["severity"] == "HIGH"

    def test_ignores_valid_parent(self):
        rows = [
            _row(row_id="1", parent_id="2"),
            _row(row_id="2", parent_id=None),
        ]
        assert _hyg.check_orphaned_row(rows) == []

    def test_ignores_root_rows(self):
        rows = [_row(row_id="1", parent_id=None)]
        assert _hyg.check_orphaned_row(rows) == []

    def test_does_not_flag_pending_archive_row_as_orphan(self):
        # A row already queued for archival is exempt from every check except
        # pending_archive itself, including this one.
        rows = [_row(row_id="1", parent_id="999", archive="Pending")]
        assert _hyg.check_orphaned_row(rows) == []

    def test_pending_archive_row_still_counts_as_a_valid_parent(self):
        # rows must be the FULL set (Pending included) so a Pending parent
        # doesn't manufacture a false orphan out of its still-live child.
        rows = [
            _row(row_id="1", parent_id="2"),
            _row(row_id="2", parent_id=None, archive="Pending"),
        ]
        assert _hyg.check_orphaned_row(rows) == []


# ===========================================================================
# TestCheckDuplicateActivity
# ===========================================================================

class TestCheckDuplicateActivity:

    def test_flags_duplicate_pair(self):
        rows = [
            _row(row_id="1", parent_id="10", activity="Same Thing"),
            _row(row_id="2", parent_id="10", activity="Same Thing"),
        ]
        findings = _hyg.check_duplicate_activity(rows)
        assert len(findings) == 2
        assert all(f["check_type"] == "duplicate_activity" for f in findings)
        assert all(f["severity"] == "HIGH" for f in findings)

    def test_ignores_unique_activities(self):
        rows = [
            _row(row_id="1", parent_id="10", activity="Thing A"),
            _row(row_id="2", parent_id="10", activity="Thing B"),
        ]
        assert _hyg.check_duplicate_activity(rows) == []

    def test_ignores_same_activity_different_parent(self):
        rows = [
            _row(row_id="1", parent_id="10", activity="Same Thing"),
            _row(row_id="2", parent_id="20", activity="Same Thing"),
        ]
        assert _hyg.check_duplicate_activity(rows) == []

    def test_ignores_blank_activity(self):
        rows = [
            _row(row_id="1", parent_id="10", activity=""),
            _row(row_id="2", parent_id="10", activity=""),
        ]
        assert _hyg.check_duplicate_activity(rows) == []

    def test_ignores_root_rows_sharing_a_name(self):
        # parent_id=None is normal recurring per-release structure, not a duplicate.
        rows = [
            _row(row_id="1", parent_id=None, activity="Master Data Conversion"),
            _row(row_id="2", parent_id=None, activity="Master Data Conversion"),
        ]
        assert _hyg.check_duplicate_activity(rows) == []

    def test_ignores_same_name_different_team(self):
        # Two different teams legitimately running a same-named milestone in
        # parallel under one shared Release parent is not a duplicate.
        rows = [
            _row(row_id="1", parent_id="10", activity="Go-Live Change Enablement",
                 team_responsible="C&T: Communications"),
            _row(row_id="2", parent_id="10", activity="Go-Live Change Enablement",
                 team_responsible="C&T: ECE"),
        ]
        assert _hyg.check_duplicate_activity(rows) == []

    def test_flags_same_name_same_team(self):
        rows = [
            _row(row_id="1", parent_id="10", activity="Go-Live Change Enablement", team_responsible="C&T: ECE"),
            _row(row_id="2", parent_id="10", activity="Go-Live Change Enablement", team_responsible="C&T: ECE"),
        ]
        assert len(_hyg.check_duplicate_activity(rows)) == 2


# ===========================================================================
# TestCheckOverdueUnflagged
# ===========================================================================

class TestCheckOverdueUnflagged:

    def test_flags_overdue_no_flag(self):
        rows = [_row(end_date="2026-08-01", flags=None)]
        findings = _hyg.check_overdue_unflagged(rows, "2026-08-18")
        assert len(findings) == 1
        assert findings[0]["severity"] == "HIGH"

    def test_ignores_when_flagged(self):
        rows = [_row(end_date="2026-08-01", flags=">4 weeks late")]
        assert _hyg.check_overdue_unflagged(rows, "2026-08-18") == []

    def test_ignores_future_end_date(self):
        rows = [_row(end_date="2026-09-01", flags=None)]
        assert _hyg.check_overdue_unflagged(rows, "2026-08-18") == []

    def test_ignores_terminal_status(self):
        rows = [_row(end_date="2026-08-01", flags=None, status="Complete")]
        assert _hyg.check_overdue_unflagged(rows, "2026-08-18") == []

    def test_ignores_blank_end_date(self):
        rows = [_row(end_date=None, flags=None)]
        assert _hyg.check_overdue_unflagged(rows, "2026-08-18") == []


# ===========================================================================
# TestCheckPendingArchive
# ===========================================================================

class TestCheckPendingArchive:

    def test_flags_pending_archive(self):
        rows = [_row(archive="Pending")]
        findings = _hyg.check_pending_archive(rows)
        assert len(findings) == 1
        assert findings[0]["theme"] == "Pending Archive Cleanup"

    def test_ignores_live_row(self):
        rows = [_row(archive=None)]
        assert _hyg.check_pending_archive(rows) == []


# ===========================================================================
# TestComputeInscopeReleases
# ===========================================================================

class TestComputeInscopeReleases:
    # Reference date for all tests in this class.
    _TODAY = "2026-08-19"

    def test_started_release_is_in_scope(self):
        # start_date <= today → already underway → in scope.
        rows = [_row(release="August 2026", start_date="2026-08-01", status="In Progress")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "August 2026" in result

    def test_near_term_start_with_active_work_is_in_scope(self):
        # 2026-10-01 is 43 days from 2026-08-19, within 90 days; active work begun.
        rows = [_row(release="October 2026", start_date="2026-10-01", status="In Progress")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "October 2026" in result

    def test_near_term_start_all_not_started_is_out_of_scope(self):
        # Near-term date but zero active work = pure setup, not yet in flight.
        # Prevents a single planning row (date just crossed today) from pulling
        # a 400-row all-Not-Started future release fully into scope.
        rows = [_row(release="Q1 Feb 2027", start_date="2026-08-17", status="Not Started")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "Q1 Feb 2027" not in result

    def test_far_future_start_is_out_of_scope(self):
        # 2027-02-01 is ~165 days out, beyond the 90-day window, no active work.
        rows = [_row(release="Q1 Feb 2027", start_date="2027-02-01", status="Not Started")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "Q1 Feb 2027" not in result

    def test_far_future_start_with_active_work_is_out_of_scope(self):
        # Active work alone does not override the date window for dated releases.
        rows = [_row(release="Q2 May 2027", start_date="2027-05-01", status="In Progress")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "Q2 May 2027" not in result

    def test_undated_active_release_is_in_scope(self):
        # No start_date at all but active work → include so missing_dates fires.
        rows = [_row(release="Some Release", start_date=None, status="In Progress")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "Some Release" in result

    def test_fully_not_started_no_dates_is_out_of_scope(self):
        # No dates, no active work → out of scope.
        rows = [_row(release="Q1 Feb 2027", start_date=None, status="Not Started")]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "Q1 Feb 2027" not in result

    def test_near_term_days_threshold_respected(self):
        # 2026-10-01 is 43 days from 2026-08-19; active work makes it date-eligible.
        rows = [_row(release="October 2026", start_date="2026-10-01", status="In Progress")]
        assert "October 2026" not in _hyg.compute_inscope_releases(rows, self._TODAY, 30)
        assert "October 2026" in _hyg.compute_inscope_releases(rows, self._TODAY, 90)

    def test_ignores_non_active_depths(self):
        # depth_level=1 (Release row) doesn't factor into scoping.
        rows = [_row(release="August 2026", start_date="2026-08-01",
                     status="In Progress", depth_level=1)]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "August 2026" not in result

    def test_empty_rows_returns_empty_set(self):
        assert _hyg.compute_inscope_releases([], self._TODAY, 90) == set()

    def test_multiple_releases_independent(self):
        rows = [
            _row(row_id="1", release="October 2026", start_date="2026-10-01", status="In Progress"),
            _row(row_id="2", release="Q1 Feb 2027", start_date="2027-02-01", status="Not Started"),
        ]
        result = _hyg.compute_inscope_releases(rows, self._TODAY, 90)
        assert "October 2026" in result
        assert "Q1 Feb 2027" not in result


# ===========================================================================
# TestMake
# ===========================================================================

class TestMake:

    def test_tags_theme_and_severity(self):
        f = _hyg._make(_row(), "missing_owner", "desc")
        assert f["theme"] == "Ownership Gaps"
        assert f["severity"] == "MEDIUM"
        assert f["description"] == "desc"

    def test_carries_row_fields(self):
        f = _hyg._make(_row(row_id="42", release="Nov 2026"), "stale_update", "desc")
        assert f["row_id"] == "42"
        assert f["release"] == "Nov 2026"


# ===========================================================================
# TestBuildThemeSummary
# ===========================================================================

class TestBuildThemeSummary:

    def _finding(self, **overrides):
        base = {
            "theme": "Ownership Gaps", "severity": "MEDIUM",
            "activity_owner": "Jane Doe", "first_detected_date": "2026-08-01",
        }
        base.update(overrides)
        return base

    def test_groups_by_theme(self):
        findings = [self._finding(), self._finding(theme="Stale Updates", severity="LOW")]
        summary = _hyg.build_theme_summary(findings, datetime(2026, 8, 18, tzinfo=timezone.utc))
        themes = {s["theme"] for s in summary}
        assert themes == {"Ownership Gaps", "Stale Updates"}

    def test_counts_severity_mix(self):
        findings = [self._finding(severity="HIGH"), self._finding(severity="HIGH"), self._finding(severity="LOW")]
        summary = _hyg.build_theme_summary(findings, datetime(2026, 8, 18, tzinfo=timezone.utc))
        row = summary[0]
        assert row["count"] == 3
        assert row["high_count"] == 2
        assert row["low_count"] == 1

    def test_counts_distinct_owners(self):
        findings = [self._finding(activity_owner="A"), self._finding(activity_owner="A"), self._finding(activity_owner="B")]
        summary = _hyg.build_theme_summary(findings, datetime(2026, 8, 18, tzinfo=timezone.utc))
        assert summary[0]["owners_affected"] == 2

    def test_oldest_days_open(self):
        findings = [self._finding(first_detected_date="2026-08-01")]
        summary = _hyg.build_theme_summary(findings, datetime(2026, 8, 18, tzinfo=timezone.utc))
        assert summary[0]["oldest_days_open"] == 17


# ===========================================================================
# TestUpsertAndPrune — requires a real SQLite DB with migration 0006 applied
# ===========================================================================

def _make_hygiene_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    mig = _REPO_ROOT / "shared" / "migrations" / "0006_ipp_hygiene.sql"
    conn.executescript(mig.read_text(encoding="utf-8"))
    conn.close()
    return db_path


class TestUpsertAndPrune:

    def _finding(self, **overrides):
        base = {
            "row_id": "1", "check_type": "missing_owner", "theme": "Ownership Gaps",
            "severity": "MEDIUM", "release": "Oct 2026", "project_milestone": "M1",
            "activity": "Act", "activity_owner": "", "team_responsible": "PMO",
            "description": "desc",
        }
        base.update(overrides)
        return base

    def test_upsert_inserts_row(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-18")
        rows = _hyg.load_open_findings(conn, "sw_bios", "bios_ipp")
        assert len(rows) == 1
        assert rows[0]["first_detected_date"] == "2026-08-18"
        conn.close()

    def test_upsert_preserves_first_detected_date(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-18")
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-19")
        rows = _hyg.load_open_findings(conn, "sw_bios", "bios_ipp")
        assert len(rows) == 1
        assert rows[0]["first_detected_date"] == "2026-08-18"
        assert rows[0]["last_seen_date"] == "2026-08-19"
        conn.close()

    def test_upsert_is_idempotent(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-18")
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-18")
        assert len(_hyg.load_open_findings(conn, "sw_bios", "bios_ipp")) == 1
        conn.close()

    def test_prune_removes_resolved_finding(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp",
                              [self._finding(row_id="1"), self._finding(row_id="2")], "2026-08-18")
        # Day 2: only row_id=1 still reproduces
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding(row_id="1")], "2026-08-19")
        pruned = _hyg.prune_resolved(conn, "sw_bios", "bios_ipp", {("1", "missing_owner")})
        assert pruned == 1
        remaining = _hyg.load_open_findings(conn, "sw_bios", "bios_ipp")
        assert len(remaining) == 1
        assert remaining[0]["row_id"] == "1"
        conn.close()

    def test_prune_removes_resolved_finding_on_a_same_day_rerun(self, tmp_path):
        # Regression: if the script runs twice on the same calendar day (a
        # manual rerun, a same-day logic fix), a resolved finding's
        # last_seen_date was already stamped with today's date by BOTH runs
        # — date comparison (< or !=) can never tell "reproduced in the
        # latest run" from "reproduced in an earlier run today". Confirms
        # prune_resolved is membership-based (current_keys) instead, which
        # is unaffected by how many times per day the script runs.
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp",
                              [self._finding(row_id="1"), self._finding(row_id="2")], "2026-08-18")
        # Same-day rerun: only row_id=1 still reproduces
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding(row_id="1")], "2026-08-18")
        pruned = _hyg.prune_resolved(conn, "sw_bios", "bios_ipp", {("1", "missing_owner")})
        assert pruned == 1
        remaining = _hyg.load_open_findings(conn, "sw_bios", "bios_ipp")
        assert len(remaining) == 1
        assert remaining[0]["row_id"] == "1"
        conn.close()

    def test_prune_keeps_current_findings(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [self._finding()], "2026-08-18")
        pruned = _hyg.prune_resolved(conn, "sw_bios", "bios_ipp", {("1", "missing_owner")})
        assert pruned == 0
        conn.close()

    def test_different_check_types_are_distinct_rows(self, tmp_path):
        db_path = _make_hygiene_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _hyg.upsert_findings(conn, "sw_bios", "bios_ipp", [
            self._finding(check_type="missing_owner"),
            self._finding(check_type="missing_dates"),
        ], "2026-08-18")
        assert len(_hyg.load_open_findings(conn, "sw_bios", "bios_ipp")) == 2
        conn.close()


# ===========================================================================
# TestRun — end-to-end against a temp Reporting/ tree
# ===========================================================================

_SS_IPP_ROW_DDL = """
CREATE TABLE ss_ipp_row_current (
    row_id TEXT NOT NULL, client TEXT NOT NULL, account TEXT NOT NULL,
    parent_id TEXT, activity TEXT, release TEXT, team_responsible TEXT,
    activity_owner TEXT, depth TEXT, depth_level INTEGER, status TEXT,
    start_date TEXT, end_date TEXT, project_milestone TEXT,
    percent_complete REAL, duration TEXT, workstreams_json TEXT,
    flags TEXT, archive TEXT, tracking_a INTEGER, predecessor_raw TEXT,
    links_raw TEXT, jira_issue_keys_json TEXT, update_owner TEXT,
    last_updated_by TEXT, last_updated_date TEXT, row_hash TEXT NOT NULL,
    extras_json TEXT, first_seen_batch_id INTEGER, last_seen_batch_id INTEGER,
    PRIMARY KEY (row_id, client, account)
);
"""


def _make_reporting_tree(tmp_path: Path) -> Path:
    """Build a temp Reporting/Smartsheet root with config + a live migrations
    copy, wired so ss_hygiene.py's --root points at Reporting/Smartsheet."""
    reporting_root = tmp_path / "Reporting"
    ss_root = reporting_root / "Smartsheet"
    (ss_root / "config").mkdir(parents=True)
    (ss_root / "outputs" / "consumer").mkdir(parents=True)
    (reporting_root / "shared" / "db").mkdir(parents=True)

    shutil.copytree(_REPO_ROOT / "shared" / "migrations", reporting_root / "shared" / "migrations")

    import json
    (ss_root / "config" / "ss_engagement_config.json").write_text(
        json.dumps({"client": "sw_bios", "account": "bios_ipp"}), encoding="utf-8"
    )
    return ss_root


def _seed_row(conn, **overrides):
    base = dict(
        row_id="1", client="sw_bios", account="bios_ipp", parent_id=None,
        activity="Act", release="Oct 2026", team_responsible="PMO",
        activity_owner="Jane Doe", depth="2: Milestone", depth_level=2, status="In Progress",
        start_date="2026-08-01", end_date="2026-09-01", project_milestone="M1",
        percent_complete=50.0, duration="30d", workstreams_json="[]",
        flags=None, archive=None, tracking_a=0, predecessor_raw=None,
        links_raw=None, jira_issue_keys_json="[]", update_owner=None,
        last_updated_by=None, last_updated_date="2026-08-15T00:00:00Z",
        row_hash="abc", extras_json="{}", first_seen_batch_id=1, last_seen_batch_id=1,
    )
    base.update(overrides)
    cols = ", ".join(base.keys())
    qs = ", ".join("?" for _ in base)
    conn.execute(f"INSERT INTO ss_ipp_row_current ({cols}) VALUES ({qs})", list(base.values()))


class _Args:
    def __init__(self, root, stale_days=14, dry_run=False, near_term_days=90):
        self.root = str(root)
        self.stale_days = stale_days
        self.dry_run = dry_run
        self.near_term_days = near_term_days


class TestRun:

    def test_writes_consumer_csvs(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", activity_owner="")  # missing_owner
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["status"] == "success"
        assert os.path.exists(result["findings_path"])
        assert os.path.exists(result["theme_path"])

    def test_detects_missing_owner_finding(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", activity_owner="")
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["finding_count"] == 1
        assert result["by_check_type"] == {"missing_owner": 1}

    def test_pending_archive_row_is_exempt_from_other_checks(self, tmp_path):
        # A row already queued for archival, that ALSO has a blank owner and
        # blank dates, should only surface pending_archive — not also
        # missing_owner and missing_dates. Confirms the false-positive we
        # found on real data (135 findings piled onto Pending rows) is fixed.
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", archive="Pending", activity_owner="", start_date=None, end_date=None)
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["finding_count"] == 1
        assert result["by_check_type"] == {"pending_archive": 1}

    def test_high_count_reflected_in_result(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", archive="Pending")  # pending_archive => LOW only
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["high_count"] == 0
        assert result["low_count"] == 1

    def test_dry_run_writes_nothing(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", activity_owner="")
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root, dry_run=True))
        assert result["status"] == "dry-run"
        consumer_dir = ss_root / "outputs" / "consumer"
        assert not any(consumer_dir.glob("ss_ipp_hygiene_*"))

    def test_second_run_is_idempotent(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", activity_owner="")
        conn.commit()
        conn.close()

        _hyg.run(_Args(ss_root))
        result = _hyg.run(_Args(ss_root))
        assert result["finding_count"] == 1

    def test_clean_row_produces_no_findings(self, tmp_path):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1")  # fully populated, in-progress, recent update
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["finding_count"] == 0

    def test_future_placeholder_release_exempt_from_noise_checks(self, tmp_path):
        # A release with no start_date data and all Not-Started rows is out of
        # scope — no date signal and no active work means it hasn't been staffed.
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", release="Q1 Feb 2027", status="Not Started",
                  activity_owner="", start_date=None, end_date=None,
                  last_updated_date=None)
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["finding_count"] == 0

    def test_future_release_still_gets_structural_checks(self, tmp_path):
        # orphaned_row stays in scope for a far-future release — structural
        # issues are caught early regardless of planning horizon.
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", release="Q1 Feb 2027", status="Not Started",
                  parent_id="999", start_date="2027-02-01")
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["by_check_type"] == {"orphaned_row": 1}

    def test_release_with_started_rows_and_active_work_is_in_scope(self, tmp_path):
        # start_date <= today AND active status → in scope for planning checks.
        # Both signals are required: started dates alone (with all Not Started
        # status) indicate setup phase, not active delivery.
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", release="August 2026", status="In Progress",
                  activity_owner="", start_date="2026-08-01")
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))
        assert result["by_check_type"] == {"missing_owner": 1}

    def test_far_future_release_exempt_even_with_active_status(self, tmp_path):
        # A release whose start_date is beyond near_term_days is out of scope
        # for planning checks even if some rows are already In Progress —
        # dates are the scoping authority, not status.
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", release="Q2 May 2027", status="In Progress",
                  activity_owner="", start_date="2027-05-01", end_date="2027-06-01",
                  last_updated_date=None)
        conn.commit()
        conn.close()

        result = _hyg.run(_Args(ss_root))  # default near_term_days=90
        assert result["finding_count"] == 0


# ===========================================================================
# TestMain — CLI exit codes
# ===========================================================================

class TestMain:

    def test_exit_2_on_high_severity(self, tmp_path, monkeypatch):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1", parent_id="999")  # live row, bad parent => orphaned_row => HIGH
        conn.commit()
        conn.close()

        monkeypatch.setattr("sys.argv", ["ss_hygiene.py", "--root", str(ss_root)])
        assert _hyg.main() == 2

    def test_exit_0_on_clean_data(self, tmp_path, monkeypatch):
        ss_root = _make_reporting_tree(tmp_path)
        db_path = ss_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_SS_IPP_ROW_DDL)
        _seed_row(conn, row_id="1")
        conn.commit()
        conn.close()

        monkeypatch.setattr("sys.argv", ["ss_hygiene.py", "--root", str(ss_root)])
        assert _hyg.main() == 0

    def test_exit_1_on_missing_config(self, tmp_path, monkeypatch):
        empty_root = tmp_path / "Smartsheet"
        empty_root.mkdir()
        monkeypatch.setattr("sys.argv", ["ss_hygiene.py", "--root", str(empty_root)])
        assert _hyg.main() == 1
