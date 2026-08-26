import sqlite3
from pathlib import Path

import shared_lib
from program_ops_signals import (
    _get_defect_signals,
    _get_raid_cr_signals,
    _lineage_state,
    assemble_release_digest,
)

_MIGRATIONS = Path(__file__).resolve().parent.parent / "shared" / "migrations"

HYGIENE_TERMS = ["hygiene", "alignment gap", "delta_pct", "significant_gap"]


def _make_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    shared_lib.run_migrations(conn, _MIGRATIONS)
    # issue_current and issue_fix_version are created by jira_pipeline at
    # runtime (not via migrations).  The test uses a minimal 8/3-column schema
    # that covers the columns queried by program_ops_signals.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_current (
            issue_key    TEXT PRIMARY KEY,
            type         TEXT,
            status       TEXT,
            priority     TEXT,
            summary      TEXT,
            assignee     TEXT,
            route_bucket TEXT,
            updated_at   TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_fix_version (
            issue_key        TEXT NOT NULL,
            fix_version_name TEXT NOT NULL,
            status           TEXT,
            PRIMARY KEY (issue_key, fix_version_name)
        )
        """
    )
    conn.commit()
    return conn


def _cfg():
    return {
        "hot_topic_window_days": 10,
        "stale_p1_days": 7,
        "stale_defect_days": 14,
        "scope_releases": ["October 2026"],
    }


# ── lineage_state ─────────────────────────────────────────────────────────────

class TestLineageState:
    def test_confirm_if_blocking_at_90(self):
        assert _lineage_state(90.0) == "confirm_if_blocking"

    def test_confirm_if_blocking_above_90(self):
        assert _lineage_state(95.0) == "confirm_if_blocking"

    def test_context_at_70(self):
        assert _lineage_state(70.0) == "context"

    def test_active_risk_at_40(self):
        assert _lineage_state(40.0) == "active_risk"

    def test_active_risk_at_zero(self):
        assert _lineage_state(0.0) == "active_risk"


# ── RAID / CR signals ─────────────────────────────────────────────────────────

class TestRaidCrSignals:
    def test_p1_raid_included(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('RAID-1','RAID','Open','P1',"
            "'Auth dep','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('RAID-1','October 2026','Open')"
        )
        conn.commit()
        signals = _get_raid_cr_signals(conn, "October 2026", 10, 7)
        assert any(s["issue_key"] == "RAID-1" for s in signals)
        conn.close()

    def test_p2_cr_included(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('CR-1','CR','Open','P2',"
            "'Deployment window','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('CR-1','October 2026','Open')"
        )
        conn.commit()
        signals = _get_raid_cr_signals(conn, "October 2026", 10, 7)
        assert any(s["issue_key"] == "CR-1" for s in signals)
        conn.close()

    def test_p3_raid_not_included(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('RAID-2','RAID','Open','P3',"
            "'Low priority','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('RAID-2','October 2026','Open')"
        )
        conn.commit()
        signals = _get_raid_cr_signals(conn, "October 2026", 10, 7)
        assert not any(s["issue_key"] == "RAID-2" for s in signals)
        conn.close()

    def test_escalate_to_ccb_included_regardless_of_priority(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('RAID-3','RAID','Open','P3',"
            "'Escalated','Me','ESCALATE_TO_CCB',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('RAID-3','October 2026','Open')"
        )
        conn.commit()
        signals = _get_raid_cr_signals(conn, "October 2026", 10, 7)
        assert any(s["issue_key"] == "RAID-3" for s in signals)
        conn.close()

    def test_closed_raid_excluded(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('RAID-4','RAID','Done','P1',"
            "'Closed','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('RAID-4','October 2026','Done')"
        )
        conn.commit()
        signals = _get_raid_cr_signals(conn, "October 2026", 10, 7)
        assert not any(s["issue_key"] == "RAID-4" for s in signals)
        conn.close()


# ── Defect signals ────────────────────────────────────────────────────────────

class TestDefectSignals:
    def test_p1_bug_stale_generates_p1_stale_card(self):
        conn = _make_db()
        # updated_at = 30 days ago → stale beyond 7-day threshold
        conn.execute(
            "INSERT INTO issue_current VALUES ('BUG-1','Bug','In Progress','P1',"
            "'Payment timeout','J.Smith','SIT',datetime('now','-30 days'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('BUG-1','October 2026','Open')"
        )
        conn.commit()
        signals = _get_defect_signals(conn, "October 2026", 7, 14)
        types = [s["signal_type"] for s in signals]
        assert "defect_p1_stale" in types
        conn.close()

    def test_owner_concentration_generates_card(self):
        conn = _make_db()
        for i in range(2):
            conn.execute(
                f"INSERT INTO issue_current VALUES ('BUG-{10+i}','Bug','Open','P1',"
                f"'Bug {i}','J.Smith','NORMAL',datetime('now','-{i} days'))"
            )
            conn.execute(
                f"INSERT INTO issue_fix_version VALUES ('BUG-{10+i}','October 2026','Open')"
            )
        conn.commit()
        signals = _get_defect_signals(conn, "October 2026", 7, 14)
        types = [s["signal_type"] for s in signals]
        assert "defect_concentration" in types
        conn.close()

    def test_sit_bug_generates_phase_blocker_card(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('BUG-20','Bug','Open','P1',"
            "'SIT blocker','Me','SIT',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('BUG-20','October 2026','Open')"
        )
        conn.commit()
        signals = _get_defect_signals(conn, "October 2026", 7, 14)
        types = [s["signal_type"] for s in signals]
        assert "defect_phase_blocker" in types
        conn.close()


    def test_trend_rising_generates_card(self):
        conn = _make_db()
        # cs_jira_release_pressure is created at runtime by the cross-source pipeline
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cs_jira_release_pressure "
            "(ipp_release TEXT, bugs_open INTEGER, run_ts TEXT)"
        )
        # prior snapshot: 10 bugs; current: 13 bugs (30% increase > 20% threshold)
        conn.execute("INSERT INTO cs_jira_release_pressure VALUES ('October 2026', 10, '2026-08-14T00:00:00')")
        conn.execute("INSERT INTO cs_jira_release_pressure VALUES ('October 2026', 13, '2026-08-21T00:00:00')")
        conn.commit()
        signals = _get_defect_signals(conn, "October 2026", 7, 14)
        types = [s["signal_type"] for s in signals]
        assert "defect_trend_rising" in types
        conn.close()

    def test_lineage_stale_generates_card_when_release_near_done(self):
        conn = _make_db()
        # cross_source_qualification is created at runtime by qualify_progress.py
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cross_source_qualification "
            "(qual_id INTEGER PRIMARY KEY AUTOINCREMENT, run_ts TEXT, "
            "client TEXT, account TEXT, ipp_release TEXT, jira_fix_version TEXT, "
            "match_type TEXT, jira_done_pct REAL)"
        )
        conn.execute(
            "INSERT INTO cross_source_qualification "
            "(run_ts, client, account, ipp_release, jira_fix_version, match_type, jira_done_pct) "
            "VALUES ('2026-08-21T00:00:00','test','test','October 2026','October 2026','exact', 91.0)"
        )
        conn.execute(
            "INSERT INTO issue_current VALUES ('BUG-30','Bug','Open','P1',"
            "'Stale bug near done','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('BUG-30','October 2026','Open')"
        )
        conn.commit()
        signals = _get_defect_signals(conn, "October 2026", 7, 14)
        types = [s["signal_type"] for s in signals]
        assert "defect_lineage_stale" in types
        conn.close()


# ── Hygiene exclusion ─────────────────────────────────────────────────────────

class TestHygieneExclusion:
    def test_narration_context_excludes_hygiene_terms(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO issue_current VALUES ('RAID-1','RAID','Open','P1',"
            "'Auth dep','Me','NORMAL',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES ('RAID-1','October 2026','Open')"
        )
        conn.commit()
        digest = assemble_release_digest(conn, "October 2026", _cfg(), ss_consumer_dir=None)
        ctx = digest["narration_context"].lower()
        for term in HYGIENE_TERMS:
            assert term not in ctx, f"Hygiene term '{term}' leaked into narration context"
        conn.close()

    def test_empty_release_returns_valid_digest(self):
        conn = _make_db()
        digest = assemble_release_digest(conn, "October 2026", _cfg(), ss_consumer_dir=None)
        assert "release" in digest
        assert "signals" in digest
        assert isinstance(digest["signals"], list)
        assert "narration_context" in digest
        conn.close()
