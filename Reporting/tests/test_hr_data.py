"""test_hr_data.py — Unit tests for Reporting/health_report/scripts/hr_data.py

Covers:
  - _derive_rag: all status/date branches
  - _rollup_rag: empty, single, mixed, all-C
  - _compute_delta: new/completed/slipped/rag_changes
  - gather_section_data: filters, flags, RAIDs, meeting notes
  - save_milestone_snapshot + get_prior_milestone_snapshot: round-trip
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Import path bootstrap
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).parent.parent / "health_report" / "scripts"))
from hr_data import (
    _compute_delta,
    _derive_rag,
    _filter_issues_by_component,
    _filter_relevant_milestones,
    _get_milestones,
    _get_planned,
    _rollup_rag,
    _team_scope_clause,
    filter_raid,
    gather_anchor_section_data,
    gather_section_data,
    pull_delivery,
    resolve_windows,
    get_prior_milestone_snapshot,
    save_milestone_snapshot,
)

# resolve_windows now returns 6-tuple with milestone_start as 5th element

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SNAPSHOT_DDL = """
CREATE TABLE IF NOT EXISTS health_report_milestone_snapshot (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id        TEXT NOT NULL,
  section_id      TEXT NOT NULL,
  milestone_label TEXT NOT NULL,
  planned_start   TEXT,
  planned_end     TEXT,
  actual_end      TEXT,
  rag_flag        TEXT,
  ipp_status      TEXT,
  UNIQUE(cycle_id, section_id, milestone_label)
);
"""

_IPP_CURRENT_DDL = """
CREATE TABLE IF NOT EXISTS ss_ipp_row_current (
  row_id              TEXT PRIMARY KEY,
  client              TEXT,
  account             TEXT,
  activity            TEXT,
  release             TEXT,
  team_responsible    TEXT,
  depth_level         INTEGER,
  status              TEXT,
  start_date          TEXT,
  end_date            TEXT,
  project_milestone   TEXT,
  percent_complete    REAL,
  archive             TEXT,
  activity_owner      TEXT
);
"""

_IPP_CHANGE_DDL = """
CREATE TABLE IF NOT EXISTS ss_ipp_row_change (
  change_id       INTEGER PRIMARY KEY,
  row_id          TEXT,
  client          TEXT,
  account         TEXT,
  batch_id        INTEGER,
  changed_at_utc  TEXT,
  change_type     TEXT,
  field_name      TEXT,
  old_value       TEXT,
  new_value       TEXT
);
"""

_ISSUE_CURRENT_DDL = """
CREATE TABLE IF NOT EXISTS issue_current (
  issue_key   TEXT PRIMARY KEY,
  issue_type  TEXT,
  summary     TEXT,
  priority    TEXT,
  status      TEXT,
  assignee    TEXT,
  updated_at  TEXT,
  resolved_at TEXT,
  due_date    TEXT
);
"""

_ISSUE_FIX_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS issue_fix_version (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key        TEXT,
  fix_version_name TEXT
);
"""


def _make_db() -> sqlite3.Connection:
    """Return an in-memory SQLite connection with all required tables."""
    conn = sqlite3.connect(":memory:")
    for ddl in [
        _SNAPSHOT_DDL,
        _IPP_CURRENT_DDL,
        _IPP_CHANGE_DDL,
        _ISSUE_CURRENT_DDL,
        _ISSUE_FIX_VERSION_DDL,
    ]:
        conn.execute(ddl)
    conn.commit()
    return conn


def _today_plus(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _today_minus(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


# ===========================================================================
# _derive_rag
# ===========================================================================

class TestDeriveRag:
    def test_complete(self):
        assert _derive_rag("Complete", None) == "C"

    def test_not_applicable(self):
        assert _derive_rag("Not Applicable", None) == "C"

    def test_at_risk(self):
        assert _derive_rag("At Risk", None) == "Y"

    def test_in_progress_no_end_date(self):
        assert _derive_rag("In Progress", None) == "G"

    def test_in_progress_future_end_date(self):
        assert _derive_rag("In Progress", _today_plus(10)) == "G"

    def test_in_progress_slip_2_days(self):
        # 2 days ago: slip ≤ 3 → Y
        assert _derive_rag("In Progress", _today_minus(2)) == "Y"

    def test_in_progress_slip_5_days(self):
        # 5 days ago: slip > 3 → R
        assert _derive_rag("In Progress", _today_minus(5)) == "R"

    def test_not_started_future_end(self):
        assert _derive_rag("Not Started", _today_plus(7)) == "NS"

    def test_not_started_past_end(self):
        assert _derive_rag("Not Started", _today_minus(1)) == "R"

    def test_not_started_no_end(self):
        assert _derive_rag("Not Started", None) == "NS"

    def test_unknown_status(self):
        assert _derive_rag("Some Random Status", None) == "NS"

    def test_in_progress_exactly_3_days_slip(self):
        # Exactly 3 days ago: slip_days == 3, which is NOT > 3, so Y
        assert _derive_rag("In Progress", _today_minus(3)) == "Y"

    def test_in_progress_exactly_4_days_slip(self):
        # 4 days ago: slip_days == 4 > 3 → R
        assert _derive_rag("In Progress", _today_minus(4)) == "R"

    def test_invalid_date_string(self):
        # Bad date string is silently ignored; In Progress with no parsed date → G
        assert _derive_rag("In Progress", "not-a-date") == "G"


# ===========================================================================
# _rollup_rag
# ===========================================================================

class TestRollupRag:
    def _ms(self, rag: str) -> dict:
        return {"label": "x", "rag_flag": rag, "ipp_status": ""}

    def test_empty_returns_ns(self):
        assert _rollup_rag([]) == "NS"

    def test_single_milestone(self):
        assert _rollup_rag([self._ms("G")]) == "G"

    def test_mixed_r_wins(self):
        milestones = [self._ms("G"), self._ms("Y"), self._ms("R")]
        assert _rollup_rag(milestones) == "R"

    def test_mixed_y_wins_over_g(self):
        milestones = [self._ms("G"), self._ms("Y")]
        assert _rollup_rag(milestones) == "Y"

    def test_all_c(self):
        milestones = [self._ms("C"), self._ms("C"), self._ms("C")]
        assert _rollup_rag(milestones) == "C"

    def test_ns_beats_c(self):
        milestones = [self._ms("C"), self._ms("NS")]
        assert _rollup_rag(milestones) == "NS"

    def test_r_beats_y_g_ns_c(self):
        milestones = [self._ms(r) for r in ["C", "NS", "G", "Y", "R"]]
        assert _rollup_rag(milestones) == "R"


# ===========================================================================
# _compute_delta
# ===========================================================================

class TestComputeDelta:
    def _ms(self, label: str, rag: str, status: str = "In Progress") -> dict:
        return {"label": label, "rag_flag": rag, "ipp_status": status}

    def test_new_milestone(self):
        current = [self._ms("Alpha", "G")]
        prior = {}
        delta = _compute_delta(current, prior)
        assert "Alpha" in delta["new_milestones"]
        assert delta["completed_milestones"] == []
        assert delta["slipped_milestones"] == []
        assert delta["rag_changes"] == []

    def test_completed(self):
        current = [self._ms("Alpha", "C", "Complete")]
        prior = {"Alpha": {"rag_flag": "Y", "ipp_status": "At Risk"}}
        delta = _compute_delta(current, prior)
        assert "Alpha" in delta["completed_milestones"]
        assert len(delta["rag_changes"]) == 1
        assert delta["rag_changes"][0] == {"label": "Alpha", "from": "Y", "to": "C"}

    def test_slipped_g_to_r(self):
        current = [self._ms("Beta", "R")]
        prior = {"Beta": {"rag_flag": "G", "ipp_status": "In Progress"}}
        delta = _compute_delta(current, prior)
        assert "Beta" in delta["slipped_milestones"]
        assert delta["completed_milestones"] == []
        assert len(delta["rag_changes"]) == 1

    def test_rag_change_tracked(self):
        current = [self._ms("Gamma", "Y")]
        prior = {"Gamma": {"rag_flag": "G", "ipp_status": "In Progress"}}
        delta = _compute_delta(current, prior)
        assert {"label": "Gamma", "from": "G", "to": "Y"} in delta["rag_changes"]
        # Y is worse than G → slipped
        assert "Gamma" in delta["slipped_milestones"]

    def test_no_change(self):
        current = [self._ms("Delta", "G")]
        prior = {"Delta": {"rag_flag": "G", "ipp_status": "In Progress"}}
        delta = _compute_delta(current, prior)
        assert delta["completed_milestones"] == []
        assert delta["slipped_milestones"] == []
        assert delta["new_milestones"] == []
        assert delta["rag_changes"] == []

    def test_improvement_not_slipped(self):
        # R → Y is an improvement; not in slipped_milestones
        current = [self._ms("Epsilon", "Y")]
        prior = {"Epsilon": {"rag_flag": "R", "ipp_status": "In Progress"}}
        delta = _compute_delta(current, prior)
        assert "Epsilon" not in delta["slipped_milestones"]
        assert "Epsilon" not in delta["completed_milestones"]
        assert len(delta["rag_changes"]) == 1


# ===========================================================================
# gather_section_data
# ===========================================================================

class TestGatherSectionData:
    """Integration-style tests using in-memory SQLite."""

    WINDOW_START = "2026-08-11"
    WINDOW_END = "2026-08-25"

    def _base_section(self, **kwargs) -> dict:
        base = {
            "id": "test_section",
            "label": "Test Section",
            "ipp_release_filter": [],
            "ipp_team_filter": [],
            "jira_fix_versions": [],
            "min_priority": "High",
            "max_raids": 5,
        }
        base.update(kwargs)
        return base

    def _insert_ipp_row(self, conn, row_id, release, team, status, end_date=None, depth=2):
        conn.execute(
            "INSERT OR REPLACE INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, end_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [row_id, f"Activity {row_id}", release, team, depth, status, end_date],
        )
        conn.commit()

    # --- Milestone filtering ---

    def test_release_filter(self):
        conn = _make_db()
        self._insert_ipp_row(conn, "r1", "2026.Oct", "TeamA", "In Progress")
        self._insert_ipp_row(conn, "r2", "2026.Nov", "TeamA", "In Progress")
        section = self._base_section(ipp_release_filter=["2026.Oct"])
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        labels = [m["label"] for m in result["milestones"]]
        assert "Activity r1" in labels
        assert "Activity r2" not in labels

    def test_team_filter(self):
        conn = _make_db()
        self._insert_ipp_row(conn, "t1", "2026.Oct", "TeamA", "In Progress")
        self._insert_ipp_row(conn, "t2", "2026.Oct", "TeamB", "In Progress")
        section = self._base_section(ipp_team_filter=["TeamA"])
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        labels = [m["label"] for m in result["milestones"]]
        assert "Activity t1" in labels
        assert "Activity t2" not in labels

    def test_no_filters_returns_empty_milestones_and_flag(self):
        conn = _make_db()
        self._insert_ipp_row(conn, "x1", "2026.Oct", "TeamA", "In Progress")
        section = self._base_section()  # both filters empty
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert result["milestones"] == []
        assert "ipp_detail_insufficient" in result["data_flags"]

    def test_archived_rows_excluded(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, archive) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["arch1", "Archived Activity", "2026.Oct", "TeamA", 2, "In Progress", "Y"],
        )
        conn.commit()
        section = self._base_section(ipp_release_filter=["2026.Oct"])
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        labels = [m["label"] for m in result["milestones"]]
        assert "Archived Activity" not in labels

    # --- track_rag ---

    def test_track_rag_computed_from_milestones(self):
        conn = _make_db()
        future = _today_plus(10)
        past = _today_minus(10)
        # One In Progress future (G), one Not Started past (R)
        self._insert_ipp_row(conn, "m1", "2026.Oct", "TeamA", "In Progress", future)
        self._insert_ipp_row(conn, "m2", "2026.Oct", "TeamA", "Not Started", past)
        section = self._base_section(ipp_release_filter=["2026.Oct"])
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        # Worst of G and R is R
        assert result["track_rag"] == "R"

    def test_anchor_mode_excludes_historical_closed_milestones(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, end_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["old-complete", "Old complete", "2026.Nov", "TeamA", 2, "Complete", "2025-11-04"],
        )
        conn.execute(
            "INSERT INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, end_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["open-upcoming", "Upcoming open", "2026.Nov", "TeamA", 2, "In Progress", "2026-09-01"],
        )
        conn.commit()
        section = self._base_section(
            id="november_2026",
            label="November 2026",
            ipp_release_filter=["2026.Nov"],
            jira_fix_versions=["2026.Nov"],
        )
        manifest = {
            "anchor": "November 2026",
            "resolved": {
                "delivery": {
                    "features": {"fix_version_in": ["2026.Nov"]},
                    "bugs": {"fix_version_in": ["2026.Nov"]},
                }
            },
        }
        windows = {
            "report_date": "2026-08-25",
            "lookback_start": "2026-08-11",
            "lookback_end": "2026-08-25",
            "milestone_end": "2026-09-10",
        }
        result = gather_anchor_section_data(conn, section, windows, manifest, {})
        labels = [m["label"] for m in result["milestones"]]
        assert "Upcoming open" in labels
        assert "Old complete" not in labels

    # --- RAIDs ---

    def test_raids_returned_with_jira_scope(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current (issue_key, issue_type, summary, priority, status, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ["RAID-1", "RAID Item", "Critical blocker", "High", "Open", "2026-08-20"],
        )
        conn.execute(
            "INSERT INTO issue_fix_version (issue_key, fix_version_name) VALUES (?, ?)",
            ["RAID-1", "2026.Oct"],
        )
        conn.commit()
        section = self._base_section(jira_fix_versions=["2026.Oct"])
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert len(result["raids"]) == 1
        assert result["raids"][0]["issue_key"] == "RAID-1"

    def test_no_raids_when_no_jira_scope(self):
        conn = _make_db()
        section = self._base_section()  # jira_fix_versions empty
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert result["raids"] == []
        assert "no_jira_scope" in result["data_flags"]

    def test_raids_filtered_by_priority(self):
        conn = _make_db()
        for key, priority in [("RAID-H", "High"), ("RAID-L", "Low"), ("RAID-C", "Critical")]:
            conn.execute(
                "INSERT INTO issue_current (issue_key, issue_type, summary, priority, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [key, "RAID Item", f"Summary {key}", priority, "Open", "2026-08-20"],
            )
            conn.execute(
                "INSERT INTO issue_fix_version (issue_key, fix_version_name) VALUES (?, ?)",
                [key, "2026.Oct"],
            )
        conn.commit()
        section = self._base_section(jira_fix_versions=["2026.Oct"], min_priority="High")
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        returned_keys = {r["issue_key"] for r in result["raids"]}
        assert "RAID-H" in returned_keys
        assert "RAID-C" in returned_keys
        assert "RAID-L" not in returned_keys

    # --- Meeting notes flag ---

    def test_no_meeting_notes_flag_when_table_missing(self):
        conn = _make_db()
        section = self._base_section()
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert "no_meeting_notes_in_window" in result["data_flags"]

    def test_no_meeting_notes_flag_when_table_exists_but_no_rows_in_window(self):
        conn = _make_db()
        conn.execute(
            "CREATE TABLE meeting_session "
            "(id INTEGER PRIMARY KEY, session_title TEXT, meeting_type TEXT, "
            " session_date TEXT, brief_text TEXT)"
        )
        conn.commit()
        section = self._base_section()
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert "no_meeting_notes_in_window" in result["data_flags"]

    def test_meeting_notes_included_when_in_window(self):
        conn = _make_db()
        conn.execute(
            "CREATE TABLE meeting_session "
            "(id INTEGER PRIMARY KEY, session_title TEXT, meeting_type TEXT, "
            " session_date TEXT, brief_text TEXT)"
        )
        conn.execute(
            "INSERT INTO meeting_session (session_title, meeting_type, session_date, brief_text) "
            "VALUES (?, ?, ?, ?)",
            ["Sprint Review", "Standup", "2026-08-20", "Good progress."],
        )
        conn.commit()
        section = self._base_section()
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        assert "no_meeting_notes_in_window" not in result["data_flags"]
        assert result["meeting_context"]
        assert result["meeting_context"][0]["label"] == "Sprint Review"

    # --- Result structure ---

    def test_result_keys_present(self):
        conn = _make_db()
        section = self._base_section()
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        for key in ("section_id", "section_label", "milestones", "track_rag",
                    "raids", "accomplished", "planned", "meeting_context", "prior_delta", "data_flags"):
            assert key in result, f"Missing key: {key}"

    def test_prior_delta_keys_present(self):
        conn = _make_db()
        section = self._base_section()
        result = gather_section_data(conn, section, self.WINDOW_START, self.WINDOW_END)
        for key in ("completed_milestones", "slipped_milestones",
                    "new_milestones", "rag_changes"):
            assert key in result["prior_delta"], f"Missing delta key: {key}"


# ===========================================================================
# save_milestone_snapshot + get_prior_milestone_snapshot round-trip
# ===========================================================================

class TestSnapshotRoundTrip:
    SECTION_ID = "bios_sw"

    def _milestones(self, labels_rags: list) -> list:
        return [
            {
                "label": label,
                "rag_flag": rag,
                "ipp_status": "In Progress",
                "planned_start": "2026-08-01",
                "planned_end": "2026-08-31",
                "actual_end": None,
            }
            for label, rag in labels_rags
        ]

    def test_round_trip(self):
        conn = _make_db()

        # Save prior cycle snapshot
        milestones_prior = self._milestones([("Milestone Alpha", "G"), ("Milestone Beta", "Y")])
        save_milestone_snapshot(conn, "2026-08-11", self.SECTION_ID, milestones_prior)

        # Save current cycle snapshot
        milestones_current = self._milestones([("Milestone Alpha", "R"), ("Milestone Gamma", "G")])
        save_milestone_snapshot(conn, "2026-08-25", self.SECTION_ID, milestones_current)

        # get_prior_milestone_snapshot for "2026-08-25" → should return "2026-08-11" data
        prior = get_prior_milestone_snapshot(conn, self.SECTION_ID, "2026-08-25")

        assert "Milestone Alpha" in prior
        assert prior["Milestone Alpha"]["rag_flag"] == "G"
        assert "Milestone Beta" in prior
        assert prior["Milestone Beta"]["rag_flag"] == "Y"
        # Current cycle not included
        assert "Milestone Gamma" not in prior

    def test_no_prior_cycle_returns_empty(self):
        conn = _make_db()
        milestones = self._milestones([("Alpha", "G")])
        save_milestone_snapshot(conn, "2026-08-25", self.SECTION_ID, milestones)
        prior = get_prior_milestone_snapshot(conn, self.SECTION_ID, "2026-08-25")
        assert prior == {}

    def test_missing_table_returns_empty(self):
        conn = sqlite3.connect(":memory:")  # no DDL run
        prior = get_prior_milestone_snapshot(conn, self.SECTION_ID, "2026-08-25")
        assert prior == {}

    def test_save_is_idempotent(self):
        conn = _make_db()
        milestones = self._milestones([("Alpha", "G")])
        save_milestone_snapshot(conn, "2026-08-11", self.SECTION_ID, milestones)
        # Save again with same cycle_id → should not raise, should upsert
        save_milestone_snapshot(conn, "2026-08-11", self.SECTION_ID, milestones)
        prior = get_prior_milestone_snapshot(conn, self.SECTION_ID, "2026-08-25")
        assert len(prior) == 1

    def test_multiple_sections_isolated(self):
        conn = _make_db()
        save_milestone_snapshot(conn, "2026-08-11", "section_a",
                                self._milestones([("M1", "G")]))
        save_milestone_snapshot(conn, "2026-08-11", "section_b",
                                self._milestones([("M2", "R")]))

        prior_a = get_prior_milestone_snapshot(conn, "section_a", "2026-08-25")
        prior_b = get_prior_milestone_snapshot(conn, "section_b", "2026-08-25")

        assert "M1" in prior_a and "M2" not in prior_a
        assert "M2" in prior_b and "M1" not in prior_b

    def test_two_prior_cycles_returns_only_most_recent(self):
        """get_prior_milestone_snapshot must return data from the most recent
        prior cycle only, not a mix of data from two different prior cycles."""
        conn = _make_db()

        # Oldest cycle: 2026-08-01 — has "Milestone Old"
        save_milestone_snapshot(conn, "2026-08-01", self.SECTION_ID,
                                self._milestones([("Milestone Old", "G")]))

        # More recent prior cycle: 2026-08-11 — has "Milestone Recent"
        save_milestone_snapshot(conn, "2026-08-11", self.SECTION_ID,
                                self._milestones([("Milestone Recent", "Y")]))

        # Current cycle
        prior = get_prior_milestone_snapshot(conn, self.SECTION_ID, "2026-08-25")

        # Only 2026-08-11 data should be returned
        assert "Milestone Recent" in prior
        assert prior["Milestone Recent"]["rag_flag"] == "Y"
        # 2026-08-01 data must NOT bleed through
        assert "Milestone Old" not in prior


# ===========================================================================
# _get_planned — depth_level and archive filters
# ===========================================================================

class TestGetPlanned:
    """Unit tests for the fixed _get_planned IPP filters."""

    WINDOW_END = "2026-08-25"

    def _section(self, release="2026.Oct", team=None):
        s = {
            "ipp_release_filter": [release],
            "ipp_team_filter": [team] if team else [],
            "jira_fix_versions": [],
        }
        return s

    def _insert_ipp(self, conn, row_id, depth, status, end_date, archive=None, release="2026.Oct"):
        conn.execute(
            "INSERT OR REPLACE INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, end_date, archive) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [row_id, f"Activity {row_id}", release, "TeamA", depth, status, end_date, archive],
        )
        conn.commit()

    def test_depth_level_1_rows_excluded(self):
        """Rows with depth_level=1 must not appear in planned activities."""
        conn = _make_db()
        # Use a fixed date within the default 14-day lookahead from WINDOW_END
        # (avoid _today_plus which drifts outside the fixed WINDOW_END window over time)
        future = "2026-09-01"
        # depth_level=1 row (header/parent) — should be excluded
        self._insert_ipp(conn, "d1", depth=1, status="In Progress", end_date=future)
        # depth_level=2 row — should be included
        self._insert_ipp(conn, "d2", depth=2, status="In Progress", end_date=future)

        section = self._section()
        results = _get_planned(conn, section, self.WINDOW_END)
        labels = [r["label"] for r in results]

        assert "Activity d2" in labels
        assert "Activity d1" not in labels

    def test_archived_rows_excluded_from_planned(self):
        """Rows with archive='Y' or archive='Pending' must not appear in planned."""
        conn = _make_db()
        # Use a fixed date within the default 14-day lookahead from WINDOW_END
        # (avoid _today_plus which drifts outside the fixed WINDOW_END window over time)
        future = "2026-09-01"
        self._insert_ipp(conn, "a1", depth=2, status="In Progress", end_date=future, archive="Y")
        self._insert_ipp(conn, "a2", depth=2, status="In Progress", end_date=future, archive="Pending")
        self._insert_ipp(conn, "a3", depth=2, status="In Progress", end_date=future, archive=None)

        section = self._section()
        results = _get_planned(conn, section, self.WINDOW_END)
        labels = [r["label"] for r in results]

        assert "Activity a3" in labels
        assert "Activity a1" not in labels
        assert "Activity a2" not in labels

    def test_dedupes_jira_items_across_multiple_fix_versions(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current (issue_key, issue_type, summary, priority, status, assignee, due_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["BDEV-100", "Story", "Same issue twice", "High", "Open", "owner", "2026-08-28"],
        )
        conn.execute(
            "INSERT INTO issue_fix_version (issue_key, fix_version_name) VALUES (?, ?)",
            ["BDEV-100", "2026.Nov"],
        )
        conn.execute(
            "INSERT INTO issue_fix_version (issue_key, fix_version_name) VALUES (?, ?)",
            ["BDEV-100", "2026.Q4.Nov"],
        )
        conn.commit()
        section = {"jira_fix_versions": ["2026.Nov", "2026.Q4.Nov"]}
        results = _get_planned(conn, section, window_end="2026-08-25", lookahead_end="2026-09-08")
        assert len(results) == 1


class TestResolveWindows:
    def test_business_day_window_skips_us_holiday_and_weekend(self):
        lookback_start, lookback_end, lookahead_start, lookahead_end, milestone_start, milestone_end = resolve_windows(
            "2026-07-06",
            {
                "windows": {
                    "lookback": {"unit": "business_days", "value": 1},
                    "lookahead": {"unit": "business_days", "value": 1},
                    "milestone_lookback": {"unit": "business_days", "value": 5},
                    "milestone_horizon": {"unit": "business_days", "value": 5},
                }
            },
        )

        assert lookback_start == "2026-07-02"
        assert lookback_end == "2026-07-06"
        assert lookahead_start == "2026-07-06"
        assert lookahead_end == "2026-07-07"
        assert milestone_start == "2026-06-26"
        assert milestone_end == "2026-07-13"


class TestFilterRaid:
    def test_filters_scope_priority_freshness_and_caps(self):
        windows = {"report_date": "2026-08-26"}
        manifest = {
            "anchor": "Payments",
            "resolved": {
                "delivery": {
                    "features": {"business_unit_in": ["Payments"]},
                    "bugs": {"business_unit_in": ["Payments"]},
                }
            },
        }
        records = [
            {
                "issue_key": "RAID-1",
                "issue_type": "Risk",
                "priority": "Critical",
                "status": "Open",
                "updated_at": "2026-08-25",
                "due_date": "2026-08-27",
                "fix_versions": [],
                "business_unit": "Payments",
                "components": [],
            },
            {
                "issue_key": "RAID-2",
                "issue_type": "Dependency",
                "priority": "High",
                "status": "Escalated",
                "updated_at": "2026-08-24",
                "due_date": "2026-08-28",
                "fix_versions": [],
                "business_unit": "Payments",
                "components": [],
            },
            {
                "issue_key": "RAID-3",
                "issue_type": "Issue",
                "priority": "Medium",
                "status": "Open",
                "updated_at": "2026-08-24",
                "due_date": "2026-08-28",
                "fix_versions": [],
                "business_unit": "Payments",
                "components": [],
            },
            {
                "issue_key": "RAID-4",
                "issue_type": "Risk",
                "priority": "Critical",
                "status": "Resolved",
                "updated_at": "2026-08-24",
                "due_date": "2026-08-26",
                "fix_versions": [],
                "business_unit": "Payments",
                "components": [],
            },
            {
                "issue_key": "RAID-5",
                "issue_type": "Risk",
                "priority": "Critical",
                "status": "Open",
                "updated_at": "2026-06-01",
                "due_date": "2026-08-26",
                "fix_versions": [],
                "business_unit": "Payments",
                "components": [],
            },
        ]

        result = filter_raid(records, {"max_items": 2}, manifest, windows)

        assert [item["issue_key"] for item in result] == ["RAID-1", "RAID-2"]


class TestPullDelivery:
    def test_counts_delivered_and_flags_carryover_and_slipped(self):
        manifest = {
            "anchor": "November 2026",
            "resolved": {
                "delivery": {
                    "features": {"fix_version_in": ["2026.Nov"]},
                    "bugs": {"fix_version_in": ["2026.Nov"]},
                }
            },
        }
        windows = {
            "report_date": "2026-08-26",
            "lookback_start": "2026-08-12",
            "lookback_end": "2026-08-26",
        }
        issues = [
            {
                "issue_key": "BIOS-1",
                "issue_type": "Feature",
                "status": "Done",
                "resolved_at": "2026-08-20",
                "due_date": "2026-08-19",
                "fix_versions": ["2026.Nov"],
                "business_unit": "",
                "components": [],
            },
            {
                "issue_key": "BIOS-2",
                "issue_type": "Bug",
                "status": "Resolved",
                "resolved_at": "2026-08-18",
                "due_date": "2026-08-18",
                "fix_versions": ["2026.Nov"],
                "business_unit": "",
                "components": [],
            },
            {
                "issue_key": "BIOS-3",
                "issue_type": "Story",
                "status": "In Progress",
                "resolved_at": "",
                "due_date": "2026-08-10",
                "fix_versions": ["2026.Nov"],
                "business_unit": "",
                "components": [],
            },
            {
                "issue_key": "BIOS-4",
                "issue_type": "Bug",
                "status": "Done",
                "resolved_at": "2026-08-01",
                "due_date": "2026-08-01",
                "fix_versions": ["2026.Nov"],
                "business_unit": "",
                "components": [],
            },
        ]

        result = pull_delivery(issues, {}, windows, manifest)

        assert result["delivered_feature_count"] == 1
        assert result["delivered_bug_count"] == 1
        assert result["count_open_carryover"] == 1
        assert result["open_feature_count"] == 1
        assert result["open_bug_count"] == 0
        assert result["carryover_items"][0]["issue_key"] == "BIOS-3"
        assert result["slipped_items"][0]["issue_key"] == "BIOS-3"

    def test_dedupes_duplicate_issue_rows_in_carryover_counts(self):
        manifest = {
            "anchor": "November 2026",
            "resolved": {
                "delivery": {
                    "features": {"fix_version_in": ["2026.Nov"]},
                    "bugs": {"fix_version_in": ["2026.Nov"]},
                }
            },
        }
        windows = {
            "report_date": "2026-08-26",
            "lookback_start": "2026-08-12",
            "lookback_end": "2026-08-26",
        }
        issue = {
            "issue_key": "BIOS-3",
            "issue_type": "Story",
            "status": "In Progress",
            "resolved_at": "",
            "due_date": "2026-08-10",
            "fix_versions": ["2026.Nov"],
            "business_unit": "",
            "components": [],
        }
        result = pull_delivery([issue, dict(issue)], {}, windows, manifest)
        assert result["count_open_carryover"] == 1
        assert result["open_feature_count"] == 1
        assert result["open_bug_count"] == 0
        assert len(result["carryover_items"]) == 1


class TestResolveWindowsSixTuple:
    def test_returns_six_values(self):
        cfg = {
            "windows": {
                "lookback": {"unit": "business_days", "value": 10},
                "lookahead": {"unit": "business_days", "value": 10},
                "milestone_lookback": {"unit": "business_days", "value": 30},
                "milestone_horizon": {"unit": "business_days", "value": 30},
            }
        }
        result = resolve_windows("2026-09-09", cfg)
        assert len(result) == 6

    def test_milestone_start_before_report_date(self):
        cfg = {
            "windows": {
                "lookback": {"unit": "business_days", "value": 10},
                "lookahead": {"unit": "business_days", "value": 10},
                "milestone_lookback": {"unit": "business_days", "value": 30},
                "milestone_horizon": {"unit": "business_days", "value": 30},
            }
        }
        result = resolve_windows("2026-09-09", cfg)
        # result[4] = milestone_start, result[0] = lookback_start
        # milestone_start should be earlier than lookback_start
        assert result[4] < "2026-09-09"
        assert result[4] < result[0]

    def test_milestone_start_defaults_to_30bd_lookback(self):
        cfg = {}  # uses defaults
        result = resolve_windows("2026-01-05", cfg)
        # With 30 bd lookback from 2026-01-05 (Mon), milestone_start should be ~42 calendar days earlier
        from datetime import date
        milestone_start = date.fromisoformat(result[4])
        report = date.fromisoformat("2026-01-05")
        assert (report - milestone_start).days >= 40  # 30 business days ≈ 42+ calendar days

    def test_milestone_start_respects_config_value(self):
        cfg = {
            "windows": {
                "milestone_lookback": {"unit": "calendar_days", "value": 10},
                "milestone_horizon": {"unit": "calendar_days", "value": 10},
            }
        }
        result = resolve_windows("2026-09-09", cfg)
        assert result[4] == "2026-08-30"  # 10 calendar days before 2026-09-09


# ===========================================================================
# _get_milestones window bounds
# ===========================================================================

class TestGetMilestonesWindowBounds:
    """Tests require _get_milestones to be importable."""

    def _make_db_with_milestones(self) -> sqlite3.Connection:
        conn = _make_db()
        rows = [
            # (row_id, activity, release, team, depth, status, start_date, end_date, archive)
            ("M1", "Past milestone",  "Nov 2026", None, 2, "Not Started", "2025-01-01", "2025-06-01", None),
            ("M2", "In window early", "Nov 2026", None, 2, "In Progress", "2026-08-01", "2026-08-15", None),
            ("M3", "In window late",  "Nov 2026", None, 2, "Not Started", "2026-09-01", "2026-10-15", None),
            ("M4", "Future far",      "Nov 2026", None, 2, "Not Started", "2026-12-01", "2027-03-01", None),
            ("M5", "NULL end terminal","Nov 2026",None, 2, "Complete",    "2025-01-01", None,         None),
            ("M6", "NULL end active", "Nov 2026", None, 2, "In Progress", "2026-09-01", None,         None),
            ("M7", "Archived",        "Nov 2026", None, 2, "Not Started", "2026-08-01", "2026-10-01", "Y"),
        ]
        conn.executemany(
            "INSERT INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, start_date, end_date, archive) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        return conn

    def test_excludes_milestones_before_start(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "Past milestone" not in labels

    def test_excludes_milestones_after_end(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "Future far" not in labels

    def test_includes_milestones_in_window(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "In window early" in labels
        assert "In window late" in labels

    def test_null_end_terminal_excluded(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "NULL end terminal" not in labels

    def test_null_end_active_included(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "NULL end active" in labels

    def test_archived_excluded(self):
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section, milestone_start="2026-08-01", milestone_end="2026-10-31")
        labels = [r["label"] for r in results]
        assert "Archived" not in labels

    def test_no_bounds_returns_all_non_archived(self):
        """When milestone_start/end are None, behaviour matches original (end_date IS NULL OR end_date <= milestone_end)."""
        conn = self._make_db_with_milestones()
        section = {"ipp_release_filter": ["Nov 2026"], "ipp_team_filter": []}
        results = _get_milestones(conn, section)  # no window args
        labels = [r["label"] for r in results]
        assert "Archived" not in labels
        # All non-archived rows returned when no bounds
        assert len(results) >= 5


# ===========================================================================
# _team_scope_clause
# ===========================================================================

class TestTeamScopeClause:
    def test_empty_filter_returns_empty(self):
        clause, params = _team_scope_clause([])
        assert clause == ""
        assert params == []

    def test_single_team_exact_and_prefix(self):
        clause, params = _team_scope_clause(["C&T"])
        assert "team_responsible = ?" in clause
        assert "team_responsible LIKE ?" in clause
        assert "C&T" in params
        assert "C&T:%" in params

    def test_multiple_teams_or_joined(self):
        clause, params = _team_scope_clause(["C&T", "Data"])
        # Both teams present
        assert params.count("C&T") == 1
        assert params.count("C&T:%") == 1
        assert params.count("Data") == 1
        assert params.count("Data:%") == 1

    def test_clause_wrapped_in_parens(self):
        clause, _ = _team_scope_clause(["C&T"])
        assert clause.startswith("(")
        assert clause.endswith(")")


class TestTeamScopeClauseIntegration:
    """Verify prefix matching works against real in-memory DB."""

    def _make_db_with_teams(self) -> sqlite3.Connection:
        conn = _make_db()
        rows = [
            ("T1", "Parent team task",    "Nov 2026", "C&T",               2, "In Progress", None, "2026-10-01", None),
            ("T2", "Sub-team comm task",  "Nov 2026", "C&T: Communications",2, "Not Started", None, "2026-10-15", None),
            ("T3", "Sub-team ECE task",   "Nov 2026", "C&T: ECE",           2, "In Progress", None, "2026-10-10", None),
            ("T4", "Unrelated Data task", "Nov 2026", "Data",               2, "Not Started", None, "2026-10-20", None),
        ]
        conn.executemany(
            "INSERT INTO ss_ipp_row_current "
            "(row_id, activity, release, team_responsible, depth_level, status, start_date, end_date, archive) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        return conn

    def test_prefix_matches_parent_and_subtypes(self):
        conn = self._make_db_with_teams()
        section = {"ipp_release_filter": [], "ipp_team_filter": ["C&T"]}
        results = _get_milestones(conn, section)
        labels = [r["label"] for r in results]
        assert "Parent team task" in labels
        assert "Sub-team comm task" in labels
        assert "Sub-team ECE task" in labels
        assert "Unrelated Data task" not in labels

    def test_exact_subteam_filter_excludes_others(self):
        conn = self._make_db_with_teams()
        section = {"ipp_release_filter": [], "ipp_team_filter": ["C&T: Communications"]}
        results = _get_milestones(conn, section)
        labels = [r["label"] for r in results]
        assert "Sub-team comm task" in labels
        assert "Parent team task" not in labels
        assert "Sub-team ECE task" not in labels


# ===========================================================================
# _filter_relevant_milestones — chronological sort
# ===========================================================================

class TestChronologicalMilestoneSort:
    def _make_milestone(self, label, planned_end, rag_flag, planned_start=None, row_id=None, ipp_status="In Progress"):
        return {
            "row_id": row_id or label,
            "label": label,
            "planned_start": planned_start,
            "planned_end": planned_end,
            "ipp_status": ipp_status,
            "rag_flag": rag_flag,
        }

    def test_sorted_by_planned_end_ascending(self):
        milestones = [
            self._make_milestone("C", "2026-10-15", "G"),
            self._make_milestone("A", "2026-08-01", "R"),
            self._make_milestone("B", "2026-09-01", "Y"),
        ]
        result = _filter_relevant_milestones(milestones, set())
        assert [m["label"] for m in result] == ["A", "B", "C"]

    def test_rag_does_not_override_date_order(self):
        # Red milestone with later date should come AFTER green milestone with earlier date
        milestones = [
            self._make_milestone("Early-Green", "2026-08-01", "G"),
            self._make_milestone("Late-Red",    "2026-10-01", "R"),
        ]
        result = _filter_relevant_milestones(milestones, set())
        assert result[0]["label"] == "Early-Green"
        assert result[1]["label"] == "Late-Red"

    def test_null_end_dates_sorted_last(self):
        milestones = [
            self._make_milestone("No-end",   None,         "G"),
            self._make_milestone("Has-end",  "2026-08-01", "R"),
        ]
        result = _filter_relevant_milestones(milestones, set())
        assert result[0]["label"] == "Has-end"
        assert result[1]["label"] == "No-end"

    def test_terminal_milestone_excluded_if_not_recent(self):
        milestones = [
            self._make_milestone("Done-old", "2026-07-01", "C", ipp_status="Complete", row_id="OLD"),
            self._make_milestone("Active",   "2026-09-01", "G"),
        ]
        result = _filter_relevant_milestones(milestones, set())  # OLD not in recent set
        labels = [m["label"] for m in result]
        assert "Done-old" not in labels
        assert "Active" in labels

    def test_terminal_milestone_included_if_recent(self):
        milestones = [
            self._make_milestone("Done-recent", "2026-07-01", "C", ipp_status="Complete", row_id="REC"),
            self._make_milestone("Active",      "2026-09-01", "G"),
        ]
        result = _filter_relevant_milestones(milestones, {"REC"})
        labels = [m["label"] for m in result]
        assert "Done-recent" in labels

    def test_terminal_recent_in_chronological_slot(self):
        # Done-recent (Jul) should sort before Active (Sep)
        milestones = [
            self._make_milestone("Active",      "2026-09-01", "G"),
            self._make_milestone("Done-recent", "2026-07-01", "C", ipp_status="Complete", row_id="REC"),
        ]
        result = _filter_relevant_milestones(milestones, {"REC"})
        assert result[0]["label"] == "Done-recent"
        assert result[1]["label"] == "Active"


# ===========================================================================
# _filter_issues_by_component
# ===========================================================================

class TestFilterIssuesByComponent:
    def _make_issue(self, key: str, components: list) -> dict:
        return {
            "issue_key": key,
            "issue_type": "Feature",
            "summary": f"Feature {key}",
            "priority": "High",
            "status": "In Progress",
            "assignee": "",
            "updated_at": "",
            "resolved_at": "",
            "due_date": "",
            "fix_versions": [],
            "business_unit": "",
            "components": components,
        }

    def test_exact_match(self):
        issues = [self._make_issue("F1", ["C&T: Communications"]), self._make_issue("F2", ["Data"])]
        result = _filter_issues_by_component(issues, ["C&T: Communications"])
        assert len(result) == 1
        assert result[0]["issue_key"] == "F1"

    def test_prefix_match(self):
        issues = [
            self._make_issue("F1", ["C&T: Communications"]),
            self._make_issue("F2", ["C&T: ECE"]),
            self._make_issue("F3", ["Data"]),
        ]
        result = _filter_issues_by_component(issues, ["C&T"])
        keys = [i["issue_key"] for i in result]
        assert "F1" in keys
        assert "F2" in keys
        assert "F3" not in keys

    def test_empty_filter_returns_all(self):
        issues = [self._make_issue("F1", ["C&T"]), self._make_issue("F2", ["Data"])]
        result = _filter_issues_by_component(issues, [])
        assert len(result) == 2

    def test_issue_with_no_components_excluded(self):
        issues = [self._make_issue("F1", [])]
        result = _filter_issues_by_component(issues, ["C&T"])
        assert len(result) == 0


# ===========================================================================
# gather_section_data — delivery_summary on all section types
# ===========================================================================

class TestGatherSectionDataDelivery:
    """pull_delivery called on all section types."""

    def _make_full_db(self) -> sqlite3.Connection:
        conn = _make_db()
        # Recreate issue_current with extras_json column
        conn.execute("DROP TABLE IF EXISTS issue_current")
        conn.execute("""
            CREATE TABLE issue_current (
              issue_key   TEXT PRIMARY KEY,
              issue_type  TEXT,
              summary     TEXT,
              priority    TEXT,
              status      TEXT,
              assignee    TEXT,
              updated_at  TEXT,
              resolved_at TEXT,
              due_date    TEXT,
              extras_json TEXT
            )
        """)
        import json
        # A feature resolved today for C&T: Communications
        conn.execute(
            "INSERT INTO issue_current VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("F-1", "Feature", "Comms feature", "High", "Done", "",
             "", date.today().isoformat(), "", json.dumps({"components": ["C&T: Communications"]})),
        )
        conn.commit()
        return conn

    def test_workstream_section_has_delivery_summary(self):
        conn = self._make_full_db()
        section = {
            "id": "ws_ct_comm",
            "label": "C&T: Communications",
            "section_type": "workstream",
            "ipp_release_filter": [],
            "ipp_team_filter": ["C&T"],
            "jira_fix_versions": [],
            "jira_components": [],
        }
        data = gather_section_data(conn, section, _today_minus(14), date.today().isoformat())
        assert "delivery_summary" in data
        assert data["delivery_summary"] is not None
