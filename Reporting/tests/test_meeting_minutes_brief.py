"""Tests for recurring-action detection in meeting_minutes_brief.py."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_REPORTING_ROOT / "meeting_minutes" / "scripts"))

import shared_lib  # noqa: E402
from _onenote_adapter import SessionRaw  # noqa: E402
from meeting_minutes_brief import _detect_recurring_actions, _detect_recurring_meetings, _detect_theme_frequency, _write_patterns  # noqa: E402
from meeting_minutes_ingest import _parse_session, _upsert_session  # noqa: E402


def _make_test_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    migrations_dir = str(_REPORTING_ROOT / "shared" / "migrations")
    shared_lib.run_migrations(conn, migrations_dir)
    return conn


def _session_raw(source_ref: str, date_text: str) -> SessionRaw:
    return SessionRaw(
        source_ref=source_ref,
        raw_html=(
            f"<html><head><title>Sprint Review {date_text}</title></head>"
            "<body><h2>Action Items</h2>"
            "<ul><li>Jane: Fix deployment (due 2026-09-01)</li></ul>"
            "</body></html>"
        ),
    )


def test_detect_recurring_actions_uses_distinct_sessions():
    conn = _make_test_db()
    try:
        _upsert_session(conn, _parse_session(_session_raw("one.html", "2026-08-15")))
        _upsert_session(conn, _parse_session(_session_raw("two.html", "2026-08-22")))

        patterns = _detect_recurring_actions(
            conn,
            lookback_days=3650,
            recurrence_high=3,
            recurrence_medium=2,
        )

        assert len(patterns) == 1
        assert patterns[0]["occurrence_count"] == 2
        assert "without resolution" in patterns[0]["summary_text"]
    finally:
        conn.close()


def test_detect_recurring_actions_ignores_rerun_of_same_session():
    conn = _make_test_db()
    try:
        session = _parse_session(_session_raw("one.html", "2026-08-15"))
        _upsert_session(conn, session)
        _upsert_session(conn, session)

        patterns = _detect_recurring_actions(
            conn,
            lookback_days=3650,
            recurrence_high=3,
            recurrence_medium=2,
        )

        assert patterns == []
    finally:
        conn.close()


def test_write_patterns_is_idempotent_for_action_item_pattern_rows():
    conn = _make_test_db()
    try:
        pattern = {
            "id": "pattern-1",
            "pattern_type": "recurring_action",
            "pattern_label": "Repeated deployment follow-up",
            "occurrence_count": 3,
            "affected_sessions": '["s1","s2","s3"]',
            "affected_owners": '["Jane Doe"]',
            "severity": "HIGH",
            "detected_at": "2026-08-28T20:00:00Z",
            "summary_text": "Repeated deployment follow-up across sessions.",
        }

        _write_patterns(conn, [pattern])
        _write_patterns(conn, [pattern])
        conn.commit()

        count = conn.execute(
            "SELECT COUNT(*) FROM meeting_action_item_pattern WHERE id = ?",
            (pattern["id"],),
        ).fetchone()[0]
        stored = conn.execute(
            "SELECT occurrences, description FROM meeting_action_item_pattern WHERE id = ?",
            (pattern["id"],),
        ).fetchone()

        assert count == 1
        assert stored == (3, "Repeated deployment follow-up")
    finally:
        conn.close()


def test_detect_theme_frequency_normalizes_near_duplicate_themes():
    conn = _make_test_db()
    try:
        conn.execute(
            """
            INSERT INTO meeting_session
                (id, source_ref, session_title, session_date, meeting_type, recurring_cadence, series_key,
                 attendees, attendees_normalized, takeaways, decisions, risks, ai_themes, raw_text, brief_text,
                 brief_fingerprint, brief_generated_at, ingested_at, extracted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "s1", "a.html", "8/18 BIOS Program Management Sync", "2026-08-18", "Ad Hoc", "weekly", "BIOS Program Management Sync",
                "[]", "[]", "[]", "[]", "[]", '["timeline adjustment","deployment timeline pressure"]', "", None, None, None, "2026-08-18T10:00:00Z", "2026-08-18T10:05:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO meeting_session
                (id, source_ref, session_title, session_date, meeting_type, recurring_cadence, series_key,
                 attendees, attendees_normalized, takeaways, decisions, risks, ai_themes, raw_text, brief_text,
                 brief_fingerprint, brief_generated_at, ingested_at, extracted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "s2", "b.html", "8/20 BIOS Program Management Sync", "2026-08-20", "Ad Hoc", "weekly", "BIOS Program Management Sync",
                "[]", "[]", "[]", "[]", "[]", '["timeline pressure"]', "", None, None, None, "2026-08-20T10:00:00Z", "2026-08-20T10:05:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO meeting_session
                (id, source_ref, session_title, session_date, meeting_type, recurring_cadence, series_key,
                 attendees, attendees_normalized, takeaways, decisions, risks, ai_themes, raw_text, brief_text,
                 brief_fingerprint, brief_generated_at, ingested_at, extracted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "s3", "c.html", "8/22 BIOS Program Management Sync", "2026-08-22", "Ad Hoc", "weekly", "BIOS Program Management Sync",
                "[]", "[]", "[]", "[]", "[]", '["schedule risk"]', "", None, None, None, "2026-08-22T10:00:00Z", "2026-08-22T10:05:00Z",
            ),
        )

        patterns = _detect_theme_frequency(conn, lookback_days=3650, theme_min=2)
        assert len(patterns) == 1
        assert patterns[0]["pattern_label"] == "Recurring theme: Timeline and milestone pressure (3x)"
    finally:
        conn.close()


def test_detect_recurring_meetings_uses_series_key():
    conn = _make_test_db()
    try:
        _upsert_session(conn, _parse_session(_session_raw("one.html", "2026-08-15")))
        _upsert_session(conn, _parse_session(_session_raw("two.html", "2026-08-22")))

        patterns = _detect_recurring_meetings(conn, lookback_days=3650)
        assert len(patterns) == 1
        assert patterns[0]["pattern_type"] == "recurring_meeting"
        assert patterns[0]["pattern_label"] == "Recurring meeting: Sprint Review (2 sessions)"
    finally:
        conn.close()
