from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
import platform_server as ps


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _make_client(root: Path) -> TestClient:
    return TestClient(ps.create_app(root), raise_server_exceptions=True)


def _seed_minutes_db(root: Path) -> None:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript(
        """
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY,
            source_ref TEXT,
            session_title TEXT,
            session_date TEXT,
            meeting_type TEXT,
            recurring_cadence TEXT,
            series_key TEXT,
            attendees_normalized TEXT,
            takeaways TEXT,
            decisions TEXT,
            risks TEXT,
            ai_themes TEXT,
            brief_text TEXT,
            ingested_at TEXT,
            extracted_at TEXT
        );
        CREATE TABLE meeting_action_item (
            id TEXT PRIMARY KEY,
            identity_key TEXT,
            owner TEXT,
            description TEXT,
            due_date TEXT,
            status TEXT,
            inferred_priority TEXT,
            confidence REAL,
            recurrence_count INTEGER,
            first_seen_date TEXT,
            last_seen_date TEXT,
            linked_jira_key TEXT,
            linked_ss_row_id TEXT
        );
        CREATE TABLE meeting_action_item_session (
            action_item_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            PRIMARY KEY (action_item_id, session_id)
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
        INSERT INTO meeting_session
        (id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
         series_key, attendees_normalized, takeaways, decisions, risks, ai_themes, brief_text,
         ingested_at, extracted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sess-1",
            "src-1",
            "Program Ops Weekly",
            "2026-08-27",
            "Program Operations",
            "weekly",
            "BIOS Program Operations",
            '["Alex","Blair"]',
            '["takeaway"]',
            '["decision"]',
            '["risk"]',
            '["timeline adjustment","deployment timeline pressure"]',
            "Brief text.",
            "2026-08-27T10:00:00",
            "2026-08-27T10:05:00",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_session
        (id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
         series_key, attendees_normalized, takeaways, decisions, risks, ai_themes, brief_text,
         ingested_at, extracted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sess-2",
            "8-11 BIOS Program Management Sync.html",
            "8-11 BIOS Program Management Sync",
            None,
            "Ad Hoc",
            "weekly",
            "BIOS Program Management Sync",
            '["Alex","Blair"]',
            '["Primary takeaway with â formatting"]',
            '[]',
            '[]',
            '["meeting cadence optimization","cross-team coordination"]',
            "Primary brief with â formatting and extra   spacing.",
            "2026-08-11T10:00:00",
            "2026-08-11T10:05:00",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_session
        (id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
         series_key, attendees_normalized, takeaways, decisions, risks, ai_themes, brief_text,
         ingested_at, extracted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sess-3",
            "BIOS_CR_Risk_Discussion_Notes_1.html",
            "BIOS Change Request & Risk Discussion Notes",
            None,
            "Ad Hoc",
            "weekly",
            "BIOS Change Request & Risk Discussion Notes",
            '["Alex","Blair"]',
            '[]',
            '[]',
            '[]',
            '["change request backlog","testing and deployment readiness"]',
            "The team aligned on updating change request BDev 64012 to reflect completed testing. Leadership alignment is already in place for the follow-up items. Deployment dependency review remains open pending final confirmation.",
            "2026-08-28T13:20:02Z",
            "2026-08-26T13:48:19Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_session
        (id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
         series_key, attendees_normalized, takeaways, decisions, risks, ai_themes, brief_text,
         ingested_at, extracted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "sess-4",
            "8-20 BIOS Program Management Sync.html",
            "8-20 BIOS Program Management Sync",
            "2026-08-20",
            "Ad Hoc",
            "weekly",
            "BIOS Program Management Sync",
            '["Alex","Blair"]',
            '["Another takeaway"]',
            '[]',
            '[]',
            '["working group coordination"]',
            "Another brief.",
            "2026-08-20T10:00:00",
            "2026-08-20T10:05:00",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_action_item
        (id, identity_key, owner, description, due_date, status, inferred_priority,
         confidence, recurrence_count, first_seen_date, last_seen_date, linked_jira_key, linked_ss_row_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "act-1",
            "owner|desc",
            "Alex",
            "Close site readiness gap",
            "2026-08-29",
            "open",
            "High",
            0.9,
            2,
            "2026-08-20",
            "2026-08-27",
            "BDEV-1",
            "123",
        ),
    )
    conn.execute(
        """
        INSERT INTO meeting_action_item
        (id, identity_key, owner, description, due_date, status, inferred_priority,
         confidence, recurrence_count, first_seen_date, last_seen_date, linked_jira_key, linked_ss_row_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "act-2",
            "owner2|desc2",
            "Higbee Building\n  speaker (confirm owner)",
            "Long line with â formatting\nand spillover text",
            None,
            "open",
            "Medium",
            0.8,
            3,
            "2026-08-11",
            "2026-08-11",
            "",
            "",
        ),
    )
    conn.execute(
        "INSERT INTO meeting_action_item_session (action_item_id, session_id) VALUES (?, ?)",
        ("act-1", "sess-1"),
    )
    conn.execute(
        "INSERT INTO meeting_action_item_session (action_item_id, session_id) VALUES (?, ?)",
        ("act-2", "sess-2"),
    )
    conn.execute(
        """
        INSERT INTO meeting_pattern
        (id, pattern_type, pattern_label, occurrence_count, affected_sessions, affected_owners, severity, detected_at, summary_text)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "pat-summary",
            "owner_accumulation",
            "Owner load: Higbee Building\n  speaker (confirm owner) (3 open items)",
            3,
            '["sess-2"]',
            '["Higbee Building\\n  speaker (confirm owner)"]',
            "MEDIUM",
            "2026-08-27T12:00:00Z",
            "Higbee Building\n  speaker (confirm owner) has 3 open items with â formatting.",
        ),
    )
    conn.commit()
    conn.close()


class TestPlatformServerMinutes:
    def test_minutes_sessions_returns_linked_sessions(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            resp = client.get("/api/minutes/sessions")
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) == 4
            assert data[0]["id"] == "sess-1"
            assert data[0]["action_count"] == 1
            assert data[0]["series_key"] == "BIOS Program Operations"
            assert data[0]["ai_themes"] == ["Timeline and milestone pressure", "Deployment and cutover readiness"]
            fallback = next(item for item in data if item["id"] == "sess-2")
            assert fallback["session_date"] == "2026-08-11"
            assert fallback["takeaway_preview"] == ["Primary takeaway with — formatting"]
            assert fallback["action_preview"] == ["Higbee Building speaker (confirm owner): Long line with — formatting and spillover text"]
            assert fallback["series_count"] == 2
            assert fallback["ai_themes"] == ["Operating rhythm and communication", "Cross-team coordination and alignment"]
            derived = next(item for item in data if item["id"] == "sess-3")
            assert derived["session_date"] == "2026-08-26"
            assert derived["takeaway_preview"][0] == "The team aligned on updating change request BDev 64012 to reflect completed testing."
            assert derived["ai_themes"] == ["Scope changes and prioritization", "Testing and business readiness"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_actions_returns_joined_session_context(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            resp = client.get("/api/minutes/actions?status=open")
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) == 2
            action = next(item for item in data if item["id"] == "act-2")
            assert action["session_title"] == "8-11 BIOS Program Management Sync"
            assert action["session_date"] == "2026-08-11"
            assert action["owner"] == "Higbee Building speaker (confirm owner)"
            assert action["description"] == "Long line with — formatting\nand spillover text"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_program_ops_actions_uses_session_join_table(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            resp = client.get("/api/program-ops/actions")
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) == 1
            assert data[0]["id"] == "act-1"
            assert data[0]["session_title"] == "Program Ops Weekly"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_patterns_sanitizes_labels_and_resolves_sessions(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            resp = client.get("/api/minutes/patterns")
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) == 1
            assert data[0]["pattern_label"] == "Owner load: Higbee Building speaker (confirm owner) (3 open items)"
            assert data[0]["summary_text"] == "Higbee Building speaker (confirm owner) has 3 open items with — formatting."
            assert data[0]["affected_owners"] == ["Higbee Building speaker (confirm owner)"]
            assert data[0]["affected_session_details"][0]["session_title"] == "8-11 BIOS Program Management Sync"
            assert data[0]["affected_session_details"][0]["session_date"] == "2026-08-11"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_session_detail_derives_takeaways_from_brief_when_missing(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            resp = client.get("/api/minutes/session/sess-3")
            assert resp.status_code == 200
            data = resp.json()
            assert data["session_date"] == "2026-08-26"
            assert data["takeaways_source"] == "derived_brief"
            assert data["series_key"] == "BIOS Change Request & Risk Discussion Notes"
            assert data["series_count"] == 1
            assert data["ai_themes"] == ["Scope changes and prioritization", "Testing and business readiness"]
            assert data["takeaways"][:2] == [
                "The team aligned on updating change request BDev 64012 to reflect completed testing.",
                "Leadership alignment is already in place for the follow-up items.",
            ]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_summary_counts_priority_patterns_and_friendly_top_theme(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            conn = sqlite3.connect(str(root / "shared" / "db" / "reporting.db"))
            conn.execute(
                """
                INSERT INTO meeting_pattern
                (id, pattern_type, pattern_label, occurrence_count, affected_sessions, affected_owners, severity, detected_at, summary_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "pat-1",
                    "recurring_action",
                    "Repeated readiness follow-up",
                    3,
                    '["sess-1","sess-2"]',
                    '[]',
                    "MEDIUM",
                    "2026-08-28T20:00:00Z",
                    "Repeated readiness follow-up.",
                ),
            )
            conn.execute(
                "UPDATE meeting_session SET ai_themes = ? WHERE id = ?",
                ('["timeline pressure"]', "sess-4"),
            )
            conn.commit()
            conn.close()
            client = _make_client(root)
            resp = client.get("/api/minutes/summary")
            assert resp.status_code == 200
            data = resp.json()
            assert data["high_patterns"] == 2
            assert data["top_theme"] == "Timeline and milestone pressure"
            assert data["top_theme_count"] == 2
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_recap_returns_structured_ai_summary(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            mock_payload = SimpleNamespace(
                content="""{
                  "title": "This Week Executive Recap",
                  "overview": "Program operations and sync meetings focused on timeline pressure and action follow-through.",
                  "impact": "The conversations kept delivery risks visible and surfaced the most urgent dependencies.",
                  "pending_items": ["Confirm deployment dependency review.", "Close the site readiness gap."],
                  "conversation_effectiveness": "The sessions were effective at surfacing delivery pressure, though several items still require owner follow-through.",
                  "notable_meetings": ["Program Management Sync aligned follow-up actions.", "Program Ops Weekly concentrated on readiness gaps."]
                }"""
            )
            with patch.object(ps, "ai_call", return_value=mock_payload):
                resp = client.get("/api/minutes/recap?range=all")
            assert resp.status_code == 200
            data = resp.json()
            assert data["range_key"] == "all"
            assert data["session_count"] == 4
            assert data["title"] == "All Available Sessions Executive Recap"
            assert data["pending_items"] == [
                "Confirm deployment dependency review.",
                "Close the site readiness gap.",
            ]
            assert data["recurring_meetings"][0]["series_key"] == "BIOS Program Management Sync"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_minutes_recap_returns_unavailable_when_ai_missing(self):
        root = _make_root()
        try:
            _seed_minutes_db(root)
            client = _make_client(root)
            with patch.object(ps, "ai_call", None):
                resp = client.get("/api/minutes/recap?range=all")
            assert resp.status_code == 503
            assert "ANTHROPIC_API_KEY" in resp.json()["error"]
        finally:
            shutil.rmtree(root, ignore_errors=True)
