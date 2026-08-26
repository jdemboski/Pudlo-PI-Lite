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
from meeting_minutes_brief import _detect_recurring_actions  # noqa: E402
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
