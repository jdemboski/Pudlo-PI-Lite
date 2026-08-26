"""tests/test_meeting_minutes_extract.py — Unit tests for Stage 2 AI extraction.

Coverage
--------
TestCheckAiAvailable        — _check_ai_available env/import logic (2 tests)
TestGetMaxTokens            — _get_max_tokens config read + fallback (2 tests)
TestLoadPendingSessions     — _load_pending_sessions force/default (2 tests)
TestExtractSession          — _extract_session AI mock (3 tests)
TestUpdateSession           — _update_session DB writes (4 tests)
                                                Total = 13
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Bootstrap: shared_lib and meeting_minutes scripts
# ---------------------------------------------------------------------------

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_REPORTING_ROOT / "meeting_minutes" / "scripts"))

import shared_lib  # noqa: E402
from meeting_minutes_extract import (  # noqa: E402
    _check_ai_available,
    _extract_session,
    _get_max_tokens,
    _load_pending_sessions,
    _update_session,
)

# ---------------------------------------------------------------------------
# Helper: in-memory DB with all migrations applied
# ---------------------------------------------------------------------------

def _make_test_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    migrations_dir = str(_REPORTING_ROOT / "shared" / "migrations")
    shared_lib.run_migrations(conn, migrations_dir)
    return conn


# ---------------------------------------------------------------------------
# Helper: seed a session row
# ---------------------------------------------------------------------------

def _seed_session(conn: sqlite3.Connection, session_id: str, extracted_at=None) -> None:
    conn.execute(
        """
        INSERT INTO meeting_session
            (id, source_ref, session_title, session_date, raw_text, attendees,
             ingested_at, extracted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            "test.html",
            "Sprint Review 2026-08-15",
            "2026-08-15",
            "Raw meeting text.",
            json.dumps(["Alice Smith", "Bob Jones"]),
            "2026-08-15T10:00:00Z",
            extracted_at,
        ),
    )
    conn.commit()


def _seed_action_item(conn: sqlite3.Connection, item_id: str, session_id: str, description: str) -> None:
    identity_key = f"alice|{' '.join(description.strip().lower().split())}"
    conn.execute(
        """
        INSERT INTO meeting_action_item
            (id, identity_key, owner, description, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        (item_id, identity_key, "Alice", description, "open"),
    )
    conn.execute(
        """
        INSERT INTO meeting_action_item_session (action_item_id, session_id)
        VALUES (?, ?)
        """,
        (item_id, session_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Helper: mock ai_client.call for _extract_session tests
# ---------------------------------------------------------------------------

def _make_ai_call_mock(response_json: str):
    """Return a context-manager mock for ai_client.call inside _extract_session."""
    from ai_client import AIResult
    fake_result = AIResult(
        content=response_json,
        model="claude-haiku-4-5-20251001",
        task="meeting_minutes_extraction",
        call_method="sdk",
    )
    return patch("ai_client.call", return_value=fake_result)


# ---------------------------------------------------------------------------
# Sample valid AI response
# ---------------------------------------------------------------------------

_VALID_AI_RESPONSE = json.dumps({
    "attendees_normalized": ["Alice Smith", "Bob Jones"],
    "meeting_type": "Sprint Review",
    "recurring_cadence": "bi-weekly",
    "ai_themes": ["deployment risk", "timeline pressure"],
    "action_items_enriched": [
        {
            "description_snippet": "Fix deployment",
            "inferred_priority": "High",
            "confidence": 0.9,
        }
    ],
})

_SAMPLE_SESSION = {
    "id": "session-001",
    "raw_text": "Raw meeting text for extraction.",
    "attendees": json.dumps(["Alice Smith"]),
    "session_title": "Sprint Review 2026-08-15",
    "session_date": "2026-08-15",
    "extracted_at": None,
}


# ===========================================================================
# TestCheckAiAvailable
# ===========================================================================

class TestCheckAiAvailable:

    def test_check_ai_available_no_key(self, monkeypatch):
        """When ANTHROPIC_API_KEY is unset, returns False."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        result = _check_ai_available()
        assert result is False

    def test_check_ai_available_with_key(self, monkeypatch):
        """When ANTHROPIC_API_KEY is set and anthropic is importable, returns True."""
        pytest.importorskip("anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        result = _check_ai_available()
        assert result is True


# ===========================================================================
# TestGetMaxTokens
# ===========================================================================

class TestGetMaxTokens:

    def test_get_max_tokens_from_config(self):
        """Reads ai_models.json from the real Reporting/ directory and returns 1024."""
        result = _get_max_tokens(_REPORTING_ROOT)
        assert result == 1024

    def test_get_max_tokens_fallback(self, tmp_path):
        """Non-existent path falls back to the default of 1024."""
        result = _get_max_tokens(tmp_path / "nonexistent_dir")
        assert result == 1024


# ===========================================================================
# TestLoadPendingSessions
# ===========================================================================

class TestLoadPendingSessions:

    def setup_method(self):
        self.conn = _make_test_db()
        _seed_session(self.conn, "session-pending", extracted_at=None)
        _seed_session(self.conn, "session-done", extracted_at="2026-08-01T00:00:00Z")

    def teardown_method(self):
        self.conn.close()

    def test_load_pending_sessions_default(self):
        """force=False returns only the NULL-extracted_at session (1 row)."""
        rows = _load_pending_sessions(self.conn, force=False)
        assert len(rows) == 1
        assert rows[0]["id"] == "session-pending"

    def test_load_pending_sessions_force(self):
        """force=True returns both sessions (2 rows)."""
        rows = _load_pending_sessions(self.conn, force=True)
        assert len(rows) == 2
        ids = {r["id"] for r in rows}
        assert ids == {"session-pending", "session-done"}

    def test_load_pending_sessions_row_keys(self):
        """Each returned dict has the expected keys."""
        required_keys = {"id", "raw_text", "attendees", "session_title", "session_date"}
        rows = _load_pending_sessions(self.conn, force=True)
        for row in rows:
            missing = required_keys - set(row.keys())
            assert not missing, f"Row missing keys: {missing}"


# ===========================================================================
# TestExtractSession
# ===========================================================================

class TestExtractSession:

    def test_extract_session_valid_response(self):
        """ai_client.call returns valid JSON — result dict has all required keys."""
        with _make_ai_call_mock(_VALID_AI_RESPONSE):
            result = _extract_session(_SAMPLE_SESSION)

        required_keys = {
            "attendees_normalized",
            "meeting_type",
            "recurring_cadence",
            "ai_themes",
            "action_items_enriched",
        }
        missing = required_keys - set(result.keys())
        assert not missing, f"Response dict missing keys: {missing}"
        assert result["meeting_type"] == "Sprint Review"
        assert result["recurring_cadence"] == "bi-weekly"
        assert isinstance(result["ai_themes"], list)
        assert len(result["ai_themes"]) == 2

    def test_extract_session_invalid_json(self):
        """ai_client.call returns non-JSON text — json.JSONDecodeError is raised."""
        with _make_ai_call_mock("not json at all"):
            with pytest.raises(json.JSONDecodeError):
                _extract_session(_SAMPLE_SESSION)

    def test_extract_session_strips_markdown_fence(self):
        """Response wrapped in ```json ... ``` fences is parsed without error."""
        fenced_response = f"```json\n{_VALID_AI_RESPONSE}\n```"
        with _make_ai_call_mock(fenced_response):
            result = _extract_session(_SAMPLE_SESSION)
        # Should parse successfully — no JSONDecodeError
        assert "meeting_type" in result
        assert result["meeting_type"] == "Sprint Review"


# ===========================================================================
# TestUpdateSession
# ===========================================================================

class TestUpdateSession:

    _SESSION_ID = "update-session-001"
    _ITEM_ID = "action-item-001"
    # Description is 61 chars; SUBSTR(description, 1, 60) clips at 60.
    # The snippet must equal exactly the first 60 chars of the description.
    _ITEM_DESC = "Fix deployment pipeline in staging environment before release!"
    # First 60 chars: "Fix deployment pipeline in staging environment before releas"
    _ITEM_SNIPPET = _ITEM_DESC[:60]  # "Fix deployment pipeline in staging environment before releas"

    _EXTRACTED = {
        "attendees_normalized": ["Alice Smith", "Bob Jones"],
        "meeting_type": "Sprint Review",
        "recurring_cadence": "bi-weekly",
        "ai_themes": ["deployment risk", "timeline pressure"],
        "action_items_enriched": [
            {
                "description_snippet": "Fix deployment pipeline in staging environment before releas",
                "inferred_priority": "High",
                "confidence": 0.9,
            }
        ],
    }

    def setup_method(self):
        self.conn = _make_test_db()
        _seed_session(self.conn, self._SESSION_ID, extracted_at=None)
        _seed_action_item(self.conn, self._ITEM_ID, self._SESSION_ID, self._ITEM_DESC)

    def teardown_method(self):
        self.conn.close()

    def test_update_session_sets_fields(self):
        """After _update_session, all AI fields are populated in meeting_session."""
        _update_session(self.conn, self._SESSION_ID, self._EXTRACTED)

        row = self.conn.execute(
            """
            SELECT attendees_normalized, meeting_type, recurring_cadence,
                   ai_themes, extracted_at
            FROM meeting_session WHERE id = ?
            """,
            (self._SESSION_ID,),
        ).fetchone()

        assert row is not None
        attendees_normalized, meeting_type, recurring_cadence, ai_themes, extracted_at = row
        assert meeting_type == "Sprint Review"
        assert recurring_cadence == "bi-weekly"
        assert attendees_normalized is not None
        assert ai_themes is not None
        assert extracted_at is not None

    def test_update_session_does_not_touch_brief(self):
        """brief_text and brief_fingerprint remain NULL after extraction update."""
        _update_session(self.conn, self._SESSION_ID, self._EXTRACTED)

        row = self.conn.execute(
            "SELECT brief_text, brief_fingerprint FROM meeting_session WHERE id = ?",
            (self._SESSION_ID,),
        ).fetchone()

        assert row is not None
        brief_text, brief_fingerprint = row
        assert brief_text is None, f"brief_text was modified; got {brief_text!r}"
        assert brief_fingerprint is None, f"brief_fingerprint was modified; got {brief_fingerprint!r}"

    def test_update_session_updates_action_item_priority(self):
        """Action item matched by snippet gets inferred_priority and confidence set."""
        _update_session(self.conn, self._SESSION_ID, self._EXTRACTED)

        row = self.conn.execute(
            "SELECT inferred_priority, confidence FROM meeting_action_item WHERE id = ?",
            (self._ITEM_ID,),
        ).fetchone()

        assert row is not None
        inferred_priority, confidence = row
        assert inferred_priority == "High", f"Expected 'High', got {inferred_priority!r}"
        assert abs(confidence - 0.9) < 0.001, f"Expected confidence 0.9, got {confidence!r}"

    def test_update_session_commits(self):
        """Changes made by _update_session are visible via a fresh cursor."""
        _update_session(self.conn, self._SESSION_ID, self._EXTRACTED)

        # Query via a new cursor to confirm the commit actually persisted
        cursor = self.conn.cursor()
        row = cursor.execute(
            "SELECT extracted_at FROM meeting_session WHERE id = ?",
            (self._SESSION_ID,),
        ).fetchone()
        cursor.close()

        assert row is not None
        assert row[0] is not None, "extracted_at was not committed; still NULL"


# ===========================================================================
# TestBatchExtraction — batch vs sequential routing based on pending count
# ===========================================================================

import sys as _sys  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import meeting_minutes_extract as _mme  # noqa: E402


def _make_pending_sessions(count: int) -> list:
    """Build a list of minimal pending-session dicts (no DB required)."""
    return [
        {
            "id": f"sess-batch-{i:03d}",
            "source_ref": "batch_test.html",
            "session_title": f"Meeting {i}",
            "session_date": "2026-08-01",
            "raw_text": "Raw text for session.",
            "attendees": json.dumps(["Alice"]),
            "extracted_at": None,
        }
        for i in range(count)
    ]


_GOOD_EXTRACTION = json.dumps({
    "attendees_normalized": ["Alice"],
    "meeting_type": "Sprint Review",
    "recurring_cadence": "bi-weekly",
    "ai_themes": ["deployment risk"],
    "action_items_enriched": [],
})


class TestBatchExtraction:
    """Verify batch vs sequential routing in the extraction dispatch.

    We exercise the dispatch block directly via _load_pending_sessions +
    the loop logic, using an in-memory DB and monkeypatching call_batch /
    _extract_session rather than driving main() through its full boot.
    """

    def test_batch_path_used_for_more_than_10(self, monkeypatch):
        """When 11+ sessions are pending and --batch is set, call_batch is used once."""
        conn = _make_test_db()

        # Seed 11 pending sessions into the in-memory DB
        for s in _make_pending_sessions(11):
            conn.execute(
                """INSERT INTO meeting_session
                   (id, source_ref, session_title, session_date, raw_text,
                    attendees, ingested_at, extracted_at)
                   VALUES (?,?,?,?,?,?,?,NULL)""",
                (s["id"], s["source_ref"], s["session_title"], s["session_date"],
                 s["raw_text"], s["attendees"], "2026-08-01T00:00:00Z"),
            )
        conn.commit()

        batch_calls: list = []

        def fake_call_batch(task, requests, run_id=None, **kw):
            batch_calls.append(len(requests))
            return [MagicMock(content=_GOOD_EXTRACTION) for _ in requests]

        tmpdir = Path(tempfile.mkdtemp())
        try:
            monkeypatch.setattr(_mme, "_check_ai_available", lambda: True)
            monkeypatch.setattr(_mme, "_get_max_tokens", lambda root: 1024)
            monkeypatch.setattr(_mme, "shared_lib", MagicMock(
                open_db_with_migrations=lambda db, root: conn,
                get_model=lambda task, fallback="": fallback,
                utc_now=lambda: MagicMock(isoformat=lambda: "2026-08-24T00:00:00Z"),
            ))
            monkeypatch.setattr(_sys, "argv",
                                ["meeting_minutes_extract.py", "--root", str(tmpdir), "--batch"])

            with patch("ai_client.call_batch", fake_call_batch):
                code = _mme.main()

            assert code == 0
            assert len(batch_calls) == 1, "call_batch must be called exactly once"
            assert batch_calls[0] == 11, f"Expected 11 requests in batch, got {batch_calls[0]}"
        finally:
            conn.close()
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_sequential_path_used_for_10_or_fewer(self, monkeypatch):
        """When ≤10 sessions pending, _extract_session is called per session."""
        conn = _make_test_db()

        for s in _make_pending_sessions(3):
            conn.execute(
                """INSERT INTO meeting_session
                   (id, source_ref, session_title, session_date, raw_text,
                    attendees, ingested_at, extracted_at)
                   VALUES (?,?,?,?,?,?,?,NULL)""",
                (s["id"], s["source_ref"], s["session_title"], s["session_date"],
                 s["raw_text"], s["attendees"], "2026-08-01T00:00:00Z"),
            )
        conn.commit()

        extract_calls: list = []

        def fake_extract_session(session):
            extract_calls.append(session["id"])
            return json.loads(_GOOD_EXTRACTION)

        tmpdir = Path(tempfile.mkdtemp())
        try:
            monkeypatch.setattr(_mme, "_check_ai_available", lambda: True)
            monkeypatch.setattr(_mme, "_get_max_tokens", lambda root: 1024)
            monkeypatch.setattr(_mme, "_extract_session", fake_extract_session)
            monkeypatch.setattr(_mme, "shared_lib", MagicMock(
                open_db_with_migrations=lambda db, root: conn,
                get_model=lambda task, fallback="": fallback,
                utc_now=lambda: MagicMock(isoformat=lambda: "2026-08-24T00:00:00Z"),
            ))
            monkeypatch.setattr(_sys, "argv",
                                ["meeting_minutes_extract.py", "--root", str(tmpdir)])

            code = _mme.main()

            assert code == 0
            assert len(extract_calls) == 3, (
                f"Expected 3 sequential calls to _extract_session, got {len(extract_calls)}"
            )
        finally:
            conn.close()
            shutil.rmtree(tmpdir, ignore_errors=True)
