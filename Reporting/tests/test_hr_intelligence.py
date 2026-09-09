"""test_hr_intelligence.py — Tests for hr_intelligence.py pre-processing layer."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "health_report" / "scripts"))
sys.path.insert(0, str(Path(__file__).parent.parent / "shared" / "scripts"))

from hr_intelligence import build_section_intelligence


# ---------------------------------------------------------------------------
# Shared DB helpers
# ---------------------------------------------------------------------------

_RELEASE_MAPPING_DDL = """
CREATE TABLE IF NOT EXISTS release_mapping (
    ipp_release TEXT,
    jira_fix_version TEXT,
    PRIMARY KEY (ipp_release, jira_fix_version)
);"""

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
    due_date    TEXT,
    extras_json TEXT,
    active_flag INTEGER DEFAULT 1
);"""

_ISSUE_FIX_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS issue_fix_version (
    issue_key        TEXT,
    fix_version_name TEXT,
    issue_type       TEXT,
    status           TEXT,
    PRIMARY KEY (issue_key, fix_version_name)
);"""

_IPP_CURRENT_DDL = """
CREATE TABLE IF NOT EXISTS ss_ipp_row_current (
    row_id           TEXT PRIMARY KEY,
    activity         TEXT,
    release          TEXT,
    team_responsible TEXT,
    depth_level      INTEGER,
    status           TEXT,
    start_date       TEXT,
    end_date         TEXT,
    archive          TEXT,
    percent_complete REAL,
    project_milestone TEXT,
    activity_owner   TEXT
);"""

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
);"""


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for ddl in [_RELEASE_MAPPING_DDL, _ISSUE_CURRENT_DDL, _ISSUE_FIX_VERSION_DDL,
                _IPP_CURRENT_DDL, _SNAPSHOT_DDL]:
        conn.executescript(ddl)
    conn.commit()
    return conn


def _today() -> str:
    return date.today().isoformat()


def _days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def _days_ahead(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


# ---------------------------------------------------------------------------
# Tests — release section
# ---------------------------------------------------------------------------

class TestBuildSectionIntelligenceRelease:
    def _make_release_db(self) -> sqlite3.Connection:
        conn = _make_db()
        conn.execute("INSERT INTO release_mapping VALUES (?, ?)", ["November 2026", "2026.Q4.Nov"])
        # 3 features: 1 done, 1 in progress, 1 backlog
        features = [
            ("F-1", "Feature", "Automated reconciliation", "High", "Done",        "2026.Q4.Nov", json.dumps({"components": ["Reporting"]})),
            ("F-2", "Feature", "Multi-site deployment",    "High", "In Progress",  "2026.Q4.Nov", json.dumps({"components": ["Deployment"]})),
            ("F-3", "Feature", "Training portal",          "High", "To Do",        "2026.Q4.Nov", json.dumps({"components": ["C&T: Training"]})),
        ]
        for key, itype, summary, prio, status, fv, extras in features:
            conn.execute(
                "INSERT INTO issue_current (issue_key, issue_type, summary, priority, status, resolved_at, extras_json, active_flag) VALUES (?,?,?,?,?,?,?,1)",
                [key, itype, summary, prio, status, _days_ago(3) if status == "Done" else "", extras],
            )
            conn.execute(
                "INSERT INTO issue_fix_version (issue_key, fix_version_name, issue_type, status) VALUES (?,?,?,?)",
                [key, fv, itype, status],
            )
        # IPP milestone due in 7 days
        conn.execute(
            "INSERT INTO ss_ipp_row_current (row_id, activity, release, depth_level, status, end_date) VALUES (?,?,?,?,?,?)",
            ["M1", "UAT Sign-off", "November 2026", 2, "Not Started", _days_ahead(7)],
        )
        conn.commit()
        return conn

    def _base_section(self) -> dict:
        return {
            "id": "november_2026",
            "label": "November 2026",
            "section_type": "release",
            "ipp_release_filter": ["November 2026"],
            "ipp_team_filter": [],
            "jira_fix_versions": ["2026.Q4.Nov"],
        }

    def _base_section_data(self) -> dict:
        return {
            "milestones": [
                {"label": "UAT Sign-off", "planned_end": _days_ahead(7), "planned_start": _days_ago(5), "ipp_status": "Not Started", "rag_flag": "NS", "row_id": "M1"},
            ],
            "prior_delta": {
                "completed_milestones": [],
                "slipped_milestones": [],
                "new_milestones": [],
                "rag_changes": [],
            },
        }

    def _base_windows(self) -> dict:
        return {
            "lookback_start": _days_ago(14),
            "lookback_end": _today(),
            "milestone_start": _days_ago(30),
            "milestone_end": _days_ahead(30),
            "report_date": _today(),
        }

    def test_returns_dict_with_required_keys(self):
        conn = self._make_release_db()
        result = build_section_intelligence(
            conn, self._base_section(), self._base_section_data(),
            self._base_windows(), ["November 2026"],
        )
        assert "delivery" in result
        assert "defects" in result
        assert "gates" in result
        assert "business_value" in result
        assert "cycle_changes" in result

    def test_delivery_features_done_count(self):
        conn = self._make_release_db()
        result = build_section_intelligence(
            conn, self._base_section(), self._base_section_data(),
            self._base_windows(), ["November 2026"],
        )
        assert result["delivery"]["features_done"] == 1
        assert result["delivery"]["features_total"] == 3

    def test_business_value_delivered_contains_feature_summaries(self):
        conn = self._make_release_db()
        result = build_section_intelligence(
            conn, self._base_section(), self._base_section_data(),
            self._base_windows(), ["November 2026"],
        )
        delivered = result["business_value"]["delivered"]
        assert any("Automated reconciliation" in s for s in delivered)

    def test_gates_upcoming_14d_contains_milestone(self):
        conn = self._make_release_db()
        result = build_section_intelligence(
            conn, self._base_section(), self._base_section_data(),
            self._base_windows(), ["November 2026"],
        )
        upcoming = result["gates"]["upcoming_14d"]
        assert any(g["label"] == "UAT Sign-off" for g in upcoming)

    def test_never_raises_on_empty_db(self):
        conn = _make_db()
        result = build_section_intelligence(
            conn, self._base_section(), {"milestones": [], "prior_delta": {}},
            self._base_windows(), [],
        )
        assert isinstance(result, dict)
        assert result["delivery"]["features_done"] == 0


# ---------------------------------------------------------------------------
# Tests — workstream section
# ---------------------------------------------------------------------------

class TestBuildSectionIntelligenceWorkstream:
    def _make_workstream_db(self) -> sqlite3.Connection:
        conn = _make_db()
        features = [
            ("F-W1", "Feature", "Comms readiness plan",  "High", "Done",       json.dumps({"components": ["C&T: Communications"]})),
            ("F-W2", "Feature", "ECE training materials", "High", "In Progress", json.dumps({"components": ["C&T: ECE"]})),
        ]
        for key, itype, summary, prio, status, extras in features:
            conn.execute(
                "INSERT INTO issue_current (issue_key, issue_type, summary, priority, status, resolved_at, extras_json, active_flag) VALUES (?,?,?,?,?,?,?,1)",
                [key, itype, summary, prio, status, _days_ago(2) if status == "Done" else "", extras],
            )
        conn.commit()
        return conn

    def _ws_section(self) -> dict:
        return {
            "id": "ws_ct",
            "label": "C&T",
            "section_type": "workstream",
            "ipp_release_filter": [],
            "ipp_team_filter": ["C&T"],
            "jira_fix_versions": [],
        }

    def _ws_windows(self) -> dict:
        return {
            "lookback_start": _days_ago(14),
            "lookback_end": _today(),
            "milestone_start": _days_ago(30),
            "milestone_end": _days_ahead(30),
            "report_date": _today(),
        }

    def test_workstream_delivered_captures_subteam_features(self):
        conn = self._make_workstream_db()
        result = build_section_intelligence(
            conn, self._ws_section(), {"milestones": [], "prior_delta": {}},
            self._ws_windows(), [],
        )
        delivered = result["business_value"]["delivered"]
        assert any("Comms readiness plan" in s for s in delivered)

    def test_workstream_no_velocity_trajectory(self):
        conn = self._make_workstream_db()
        result = build_section_intelligence(
            conn, self._ws_section(), {"milestones": [], "prior_delta": {}},
            self._ws_windows(), [],
        )
        # Velocity is release-level only
        assert result["delivery"].get("velocity_trajectory") is None
