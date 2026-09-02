from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
from platform_server import create_app


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _make_client(root: Path) -> TestClient:
    return TestClient(create_app(root), raise_server_exceptions=True)


def _seed_minutes_db(root: Path) -> None:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript(
        """
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY,
            source_ref TEXT NOT NULL,
            session_title TEXT,
            session_date TEXT,
            meeting_type TEXT,
            recurring_cadence TEXT,
            attendees_normalized TEXT,
            takeaways TEXT,
            decisions TEXT,
            risks TEXT,
            ai_themes TEXT,
            raw_text TEXT,
            brief_text TEXT,
            ingested_at TEXT,
            extracted_at TEXT
        );
        CREATE TABLE meeting_action_item (
            id TEXT PRIMARY KEY,
            identity_key TEXT NOT NULL,
            owner TEXT,
            description TEXT NOT NULL,
            due_date TEXT,
            status TEXT DEFAULT 'open',
            inferred_priority TEXT,
            confidence REAL,
            recurrence_count INTEGER DEFAULT 1,
            first_seen_date TEXT,
            last_seen_date TEXT,
            linked_jira_key TEXT,
            linked_ss_row_id TEXT
        );
        CREATE TABLE meeting_action_item_session (
            action_item_id TEXT NOT NULL,
            session_id TEXT NOT NULL
        );
        CREATE TABLE meeting_pattern (
            id TEXT PRIMARY KEY,
            pattern_type TEXT,
            pattern_label TEXT,
            occurrence_count INTEGER,
            affected_sessions TEXT,
            affected_owners TEXT,
            severity TEXT,
            detected_at TEXT,
            summary_text TEXT
        );
        """
    )
    conn.execute(
        """
        INSERT INTO meeting_session (
            id, source_ref, session_title, session_date, meeting_type,
            attendees_normalized, takeaways, decisions, risks, ai_themes,
            raw_text, brief_text, ingested_at, extracted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sess-1",
            "note-1",
            "Program Ops Weekly",
            "2026-08-25",
            "Program Operations",
            json.dumps(["Alex", "Sam"]),
            json.dumps(["Takeaway"]),
            json.dumps([]),
            json.dumps([]),
            json.dumps(["timeline pressure"]),
            "raw",
            "Brief summary for the session.",
            "2026-08-26T20:00:00Z",
            "2026-08-26T20:01:00Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_action_item (
            id, identity_key, owner, description, due_date, status,
            inferred_priority, confidence, recurrence_count,
            first_seen_date, last_seen_date, linked_jira_key, linked_ss_row_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "ai-1",
            "identity-1",
            "Alex",
            "Confirm deployment owner",
            "2026-08-29",
            "open",
            "High",
            0.91,
            2,
            "2026-08-18",
            "2026-08-25",
            "SW-123",
            None,
        ),
    )
    conn.execute(
        "INSERT INTO meeting_action_item_session (action_item_id, session_id) VALUES (?, ?)",
        ("ai-1", "sess-1"),
    )
    conn.execute(
        """
        INSERT INTO meeting_pattern (
            id, pattern_type, pattern_label, occurrence_count,
            affected_sessions, affected_owners, severity, detected_at, summary_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "pattern-1",
            "theme_frequency",
            "timeline pressure",
            3,
            json.dumps(["sess-1"]),
            json.dumps(["Alex"]),
            "HIGH",
            "2026-08-26T20:02:00Z",
            "Recurring schedule pressure",
        ),
    )
    conn.commit()
    conn.close()


class TestMeetingMinutesRoutes:
    def test_minutes_routes_support_session_junction_schema(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)

            summary = client.get("/api/minutes/summary")
            assert summary.status_code == 200
            assert summary.json()["session_count"] == 1

            sessions = client.get("/api/minutes/sessions")
            assert sessions.status_code == 200
            sessions_data = sessions.json()
            assert len(sessions_data) == 1
            assert sessions_data[0]["id"] == "sess-1"
            assert sessions_data[0]["action_count"] == 1
            assert sessions_data[0]["ai_themes"] == ["timeline pressure"]

            detail = client.get("/api/minutes/session/sess-1")
            assert detail.status_code == 200
            detail_data = detail.json()
            assert detail_data["id"] == "sess-1"
            assert len(detail_data["action_items"]) == 1
            assert detail_data["action_items"][0]["id"] == "ai-1"

            actions = client.get("/api/minutes/actions?status=open")
            assert actions.status_code == 200
            actions_data = actions.json()
            assert len(actions_data) == 1
            assert actions_data[0]["id"] == "ai-1"

            po_actions = client.get("/api/program-ops/actions?status=open")
            assert po_actions.status_code == 200
            po_actions_data = po_actions.json()
            assert len(po_actions_data) == 1
            assert po_actions_data[0]["id"] == "ai-1"
        finally:
            shutil.rmtree(root, ignore_errors=True)
