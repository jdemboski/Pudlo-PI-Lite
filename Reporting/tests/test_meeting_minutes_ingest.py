"""tests/test_meeting_minutes_ingest.py — Unit tests for the meeting minutes ingest pipeline.

Coverage
--------
TestFetchSessions           — _onenote_adapter.fetch_sessions file discovery (4 tests)
TestOneNoteParser           — _OneNoteParser HTML parsing (6 tests)
TestExtractDateFromTitle    — _extract_date_from_title helper (3 tests)
TestInferMeetingType        — _infer_meeting_type helper (3 tests)
TestInferCadence            — _infer_cadence helper (2 tests)
TestParseSession            — _parse_session dict construction (4 tests)
TestUpsertSession           — _upsert_session DB writes via in-memory SQLite (4 tests)
                                                    Total = 26
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: shared_lib and meeting_minutes scripts
# ---------------------------------------------------------------------------

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_REPORTING_ROOT / "meeting_minutes" / "scripts"))

import shared_lib  # noqa: E402
from _onenote_adapter import SessionRaw, fetch_sessions  # noqa: E402
from meeting_minutes_ingest import (  # noqa: E402
    _action_item_identity_key,
    _derive_series_key,
    _extract_date_from_title,
    _infer_cadence,
    _infer_meeting_type,
    _OneNoteParser,
    _parse_session,
    _upsert_session,
)

# ---------------------------------------------------------------------------
# Helper: in-memory DB with migrations applied
# ---------------------------------------------------------------------------

def _make_test_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    migrations_dir = str(_REPORTING_ROOT / "shared" / "migrations")
    shared_lib.run_migrations(conn, migrations_dir)
    return conn


# ---------------------------------------------------------------------------
# Helper: minimal config dict for fetch_sessions
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG = {"inputs": {"file_pattern": "*.html"}}


# ===========================================================================
# TestFetchSessions — file discovery
# ===========================================================================

class TestFetchSessions:

    def test_fetch_sessions_empty_dir(self, tmp_path):
        """Empty directory → empty list returned (exit-2 path)."""
        result = fetch_sessions(tmp_path, _DEFAULT_CONFIG)
        assert result == []

    def test_fetch_sessions_finds_html(self, tmp_path):
        """Directory with two .html files → two SessionRaw objects."""
        (tmp_path / "meeting_a.html").write_text("<html>Alpha</html>", encoding="utf-8")
        (tmp_path / "meeting_b.html").write_text("<html>Beta</html>", encoding="utf-8")

        result = fetch_sessions(tmp_path, _DEFAULT_CONFIG)

        assert len(result) == 2
        refs = {sr.source_ref for sr in result}
        assert refs == {"meeting_a.html", "meeting_b.html"}
        for sr in result:
            assert sr.raw_html  # non-empty content

    def test_fetch_sessions_ignores_non_html(self, tmp_path):
        """Directory with one .txt and one .html → only the .html is returned."""
        (tmp_path / "notes.txt").write_text("plain text", encoding="utf-8")
        (tmp_path / "session.html").write_text("<html>Content</html>", encoding="utf-8")

        result = fetch_sessions(tmp_path, _DEFAULT_CONFIG)

        assert len(result) == 1
        assert result[0].source_ref == "session.html"

    def test_fetch_sessions_sorted(self, tmp_path):
        """Files are returned in alphabetical order."""
        (tmp_path / "b.html").write_text("<html>B</html>", encoding="utf-8")
        (tmp_path / "a.html").write_text("<html>A</html>", encoding="utf-8")

        result = fetch_sessions(tmp_path, _DEFAULT_CONFIG)

        assert [sr.source_ref for sr in result] == ["a.html", "b.html"]


# ===========================================================================
# TestOneNoteParser — HTML parsing
# ===========================================================================

class TestOneNoteParser:

    def _parse(self, html: str) -> dict:
        p = _OneNoteParser()
        p.feed(html)
        return p.result()

    def test_parser_extracts_title(self):
        """`<title>` tag content becomes session_title."""
        html = "<html><head><title>Sprint Review August 2026</title></head><body></body></html>"
        result = self._parse(html)
        assert result["session_title"] == "Sprint Review August 2026"

    def test_parser_extracts_h2_sections(self):
        """Items under <h2>Key Takeaways</h2> are collected into takeaways."""
        html = (
            "<html><body>"
            "<h2>Key Takeaways</h2><ul><li>Item 1</li></ul>"
            "</body></html>"
        )
        result = self._parse(html)
        assert result["takeaways"] == ["Item 1"]

    def test_parser_extracts_action_items_bullets(self):
        """Bullet-list action item 'Owner: desc (due date)' is parsed correctly."""
        html = (
            "<html><body>"
            "<h2>Action Items</h2>"
            "<ul><li>Jane: Fix deployment (due 2026-09-01)</li></ul>"
            "</body></html>"
        )
        result = self._parse(html)
        assert len(result["action_items"]) == 1
        ai = result["action_items"][0]
        assert ai["owner"] == "Jane"
        assert "Fix deployment" in ai["description"]
        assert ai["due_date"] == "2026-09-01"

    def test_parser_extracts_action_items_table(self):
        """Table-based action items under <h2>Action Items</h2> are parsed correctly."""
        html = (
            "<html><body>"
            "<h2>Action Items</h2>"
            "<table>"
            "<tr><th>Owner</th><th>Action</th><th>Due</th></tr>"
            "<tr><td>Bob</td><td>Update doc</td><td>2026-08-30</td></tr>"
            "</table>"
            "</body></html>"
        )
        result = self._parse(html)
        assert len(result["action_items"]) == 1
        ai = result["action_items"][0]
        assert ai["owner"] == "Bob"
        assert ai["description"] == "Update doc"
        assert ai["due_date"] == "2026-08-30"

    def test_parser_extracts_action_items_table_under_paragraph_heading(self):
        """OneNote-style paragraph headings still scope the action-item table."""
        html = (
            "<html><body>"
            "<p><span style='font-weight:bold'>Action Items</span></p>"
            "<table>"
            "<tr><th>Owner</th><th>Action</th><th>Due</th></tr>"
            "<tr><td>Bob</td><td>Update doc</td><td>2026-08-30</td></tr>"
            "</table>"
            "</body></html>"
        )
        result = self._parse(html)
        assert len(result["action_items"]) == 1
        ai = result["action_items"][0]
        assert ai["owner"] == "Bob"
        assert ai["description"] == "Update doc"
        assert ai["due_date"] == "2026-08-30"

    def test_parser_collects_raw_text(self):
        """raw_text is non-empty and contains text from multiple sections."""
        html = (
            "<html><body>"
            "<h2>Key Takeaways</h2><ul><li>Takeaway one</li></ul>"
            "<h2>Decisions</h2><ul><li>Decision alpha</li></ul>"
            "</body></html>"
        )
        result = self._parse(html)
        assert result["raw_text"]
        assert "Takeaway one" in result["raw_text"]
        assert "Decision alpha" in result["raw_text"]

    def test_parser_attendees_from_heading(self):
        """Items under <h2>Attendees</h2> are captured in the attendees list."""
        html = (
            "<html><body>"
            "<h2>Attendees</h2>"
            "<ul><li>Alice Smith</li><li>Bob Jones</li></ul>"
            "</body></html>"
        )
        result = self._parse(html)
        assert len(result["attendees"]) == 2
        assert "Alice Smith" in result["attendees"]
        assert "Bob Jones" in result["attendees"]

    def test_parser_extracts_onenote_paragraph_sections(self):
        """OneNote paragraph headings and paragraph bullets are parsed into structured sections."""
        html = (
            "<html><body>"
            "<p style='font-family:\"Calibri Light\";font-size:20.0pt'>8/11 BIOS Program Management Sync</p>"
            "<p style='font-family:Calibri;font-size:10.0pt'>Tuesday, August 11, 2026</p>"
            "<p><span style='font-weight:bold'>Key Takeaways</span></p>"
            "<p>• First takeaway</p>"
            "<p>&nbsp;• Second takeaway <br /> • Third takeaway</p>"
            "<p><span style='font-weight:bold'>Action Items</span></p>"
            "<table>"
            "<tr><td>#</td><td>Action Item</td><td>Owner</td><td>Target Date</td></tr>"
            "<tr><td>1</td><td>Share the update</td><td>Jane Doe</td><td>2026-08-15</td></tr>"
            "</table>"
            "</body></html>"
        )
        result = self._parse(html)
        assert result["session_title"] == "8/11 BIOS Program Management Sync"
        assert result["session_date"] == "2026-08-11"
        assert result["takeaways"] == ["First takeaway", "Second takeaway", "Third takeaway"]
        assert result["action_items"] == [
            {"owner": "Jane Doe", "description": "Share the update", "due_date": "2026-08-15"}
        ]

    def test_parser_ignores_bold_takeaway_subheaders(self):
        """Bold subsection labels inside Key Takeaways should not be emitted as takeaways."""
        html = (
            "<html><body>"
            "<p><span style='font-weight:bold'>Key Takeaways</span></p>"
            "<p><span style='font-weight:bold'>Team update</span></p>"
            "<p>• Alexandra joined as the new PMO lead.</p>"
            "<p><span style='font-weight:bold'>Release scope and timeline (Q4/November)</span></p>"
            "<p>• November scope decreased to 120 features.</p>"
            "</body></html>"
        )
        result = self._parse(html)
        assert result["takeaways"] == [
            "Alexandra joined as the new PMO lead.",
            "November scope decreased to 120 features.",
        ]

    def test_parser_maps_immediate_next_steps_to_action_items(self):
        """Immediate Next Steps paragraphs should be treated as action items."""
        html = (
            "<html><body>"
            "<p style='font-weight:bold'>Immediate Next Steps</p>"
            "<ol><li>Complete cutover</li><li>Publish UAT schedule</li></ol>"
            "</body></html>"
        )
        result = self._parse(html)
        assert [item["description"] for item in result["action_items"]] == [
            "Complete cutover",
            "Publish UAT schedule",
        ]

    def test_parser_does_not_fragment_wrapped_onenote_bullets(self):
        """Source line wrapping inside a paragraph should not split a single bullet into many takeaways."""
        html = (
            "<html><body>"
            "<p><span style='font-weight:bold'>Key Takeaways</span></p>"
            "<p>• Calendar/meeting\n"
            "overload was raised as a real operational risk — the current pace\n"
            "of ad hoc meetings is unsustainable.</p>"
            "</body></html>"
        )
        result = self._parse(html)
        assert result["takeaways"] == [
            "Calendar/meeting overload was raised as a real operational risk — the current pace of ad hoc meetings is unsustainable."
        ]


# ===========================================================================
# TestExtractDateFromTitle — helper
# ===========================================================================

class TestExtractDateFromTitle:

    def test_extract_date_from_title_iso(self):
        """ISO date in title is returned as-is."""
        result = _extract_date_from_title("Sprint Review 2026-08-15")
        assert result == "2026-08-15"

    def test_extract_date_from_title_longform(self):
        """Long-form date like 'August 15, 2026' is normalized to ISO."""
        result = _extract_date_from_title("Meeting August 15, 2026")
        assert result == "2026-08-15"

    def test_extract_date_from_title_short_month_day(self):
        """Short title dates like '8/18' infer the current UTC year."""
        result = _extract_date_from_title("8/18 BIOS Solution Leads Meeting")
        assert result == "2026-08-18"

    def test_extract_date_from_title_short_month_day_dash(self):
        """Dash-separated short title dates like '8-10' also infer the current UTC year."""
        result = _extract_date_from_title("8-10 BIOS Program Management Sync - Working Group")
        assert result == "2026-08-10"

    def test_extract_date_from_title_none(self):
        """Title with no recognizable date returns None."""
        result = _extract_date_from_title("No date here")
        assert result is None


# ===========================================================================
# TestInferMeetingType — helper
# ===========================================================================

class TestInferMeetingType:

    def test_infer_meeting_type_sprint_review(self):
        result = _infer_meeting_type("Sprint Review August 2026")
        assert result == "Sprint Review"

    def test_infer_meeting_type_pi_planning(self):
        result = _infer_meeting_type("PI Planning Kickoff")
        assert result == "PI Planning"

    def test_infer_meeting_type_adhoc(self):
        result = _infer_meeting_type("Random meeting")
        assert result == "Ad Hoc"


# ===========================================================================
# TestInferCadence — helper
# ===========================================================================

class TestInferCadence:

    def test_infer_cadence_weekly(self):
        result = _infer_cadence("Weekly Stakeholder Sync")
        assert result == "weekly"

    def test_infer_cadence_adhoc(self):
        result = _infer_cadence("Sprint Review August 2026")
        assert result == "ad-hoc"


# ===========================================================================
# TestParseSession — session dict construction
# ===========================================================================

class TestParseSession:

    _SAMPLE_HTML = (
        "<html><head><title>Sprint Review 2026-08-15</title></head>"
        "<body>"
        "<h2>Action Items</h2>"
        "<ul><li>Alice: Deploy fix (due 2026-08-20)</li></ul>"
        "</body></html>"
    )

    def _make_sr(self, html: str = None) -> SessionRaw:
        return SessionRaw(source_ref="test.html", raw_html=html or self._SAMPLE_HTML)

    def test_parse_session_ids(self):
        """session id = sha256(raw_html); action item id = sha256(normalized owner+desc)."""
        sr = self._make_sr()
        session = _parse_session(sr)

        expected_session_id = hashlib.sha256(sr.raw_html.encode("utf-8")).hexdigest()
        assert session["id"] == expected_session_id

        ai = session["action_items"][0]
        expected_ai_id = hashlib.sha256(
            _action_item_identity_key(ai["owner"], ai["description"]).encode("utf-8")
        ).hexdigest()
        assert ai["id"] == expected_ai_id

    def test_parse_session_extracted_at_none(self):
        """`extracted_at` must be None at ingest time (Stage 2 fills it)."""
        sr = self._make_sr()
        session = _parse_session(sr)
        assert session["extracted_at"] is None

    def test_parse_session_action_item_fields(self):
        """Action items have all required keys."""
        required_keys = {
            "id", "session_id", "owner", "description", "due_date",
            "status", "inferred_priority", "confidence", "recurrence_count",
            "first_seen_date", "last_seen_date", "linked_jira_key", "linked_ss_row_id",
        }
        sr = self._make_sr()
        session = _parse_session(sr)
        assert session["action_items"], "Expected at least one action item in sample HTML"
        for ai in session["action_items"]:
            missing = required_keys - set(ai.keys())
            assert not missing, f"Action item missing keys: {missing}"

    def test_parse_session_status_open(self):
        """All parsed action items start with status == 'open'."""
        sr = self._make_sr()
        session = _parse_session(sr)
        assert session["action_items"], "Expected at least one action item"
        for ai in session["action_items"]:
            assert ai["status"] == "open"

    def test_parse_session_recovers_onenote_title_and_takeaways(self):
        """Parse session should recover title/takeaways from common OneNote export markup."""
        sr = self._make_sr(
            "<html><body>"
            "<p style='font-family:\"Calibri Light\";font-size:20.0pt'>8/11 BIOS Program Management Sync</p>"
            "<p><span style='font-weight:bold'>Key Takeaways</span></p>"
            "<p>• Calendar overload is creating execution risk.</p>"
            "<p><span style='font-weight:bold'>Action Items</span></p>"
            "<table>"
            "<tr><td>#</td><td>Action Item</td><td>Owner</td><td>Target Date</td></tr>"
            "<tr><td>1</td><td>Share updated cadence</td><td>Jane Doe</td><td>2026-08-15</td></tr>"
            "</table>"
            "</body></html>"
        )
        session = _parse_session(sr)
        assert session["session_title"] == "8/11 BIOS Program Management Sync"
        assert json.loads(session["takeaways"]) == ["Calendar overload is creating execution risk."]
        assert session["action_items"][0]["description"] == "Share updated cadence"

    def test_parse_session_uses_filename_title_for_short_date_when_html_title_missing(self):
        """Filename fallback should still drive session date extraction."""
        sr = SessionRaw(
            source_ref="8-10 BIOS Program Management Sync - Working Group.html",
            raw_html="<html><body><h2>Action Items</h2><ul><li>Alex: Follow up</li></ul></body></html>",
        )

        session = _parse_session(sr)

        assert session["session_title"] == "8-10 BIOS Program Management Sync - Working Group"
        assert session["session_date"] == "2026-08-10"


# ===========================================================================
# TestUpsertSession — DB writes with in-memory SQLite
# ===========================================================================

def _make_session_raw(html: str = None) -> SessionRaw:
    default_html = (
        "<html><head><title>Sprint Review 2026-08-15</title></head>"
        "<body>"
        "<h2>Action Items</h2>"
        "<ul><li>Jane: Fix deployment (due 2026-09-01)</li></ul>"
        "</body></html>"
    )
    return SessionRaw(source_ref="test.html", raw_html=html or default_html)


class TestProgramOpsMeetingType:

    def test_full_title_inferred(self):
        assert _infer_meeting_type("Weekly Program Operations Update") == "Program Operations"

    def test_short_title_inferred(self):
        assert _infer_meeting_type("Prog Ops Weekly") == "Program Operations"

    def test_case_insensitive(self):
        assert _infer_meeting_type("PROGRAM OPS 2026-08-25") == "Program Operations"


class TestUpsertSession:

    def test_upsert_new_session(self):
        """Upserting a new session inserts a row and returns True."""
        conn = _make_test_db()
        sr = _make_session_raw()
        session = _parse_session(sr)

        result = _upsert_session(conn, session)

        assert result is True
        row = conn.execute(
            "SELECT id FROM meeting_session WHERE id = ?", (session["id"],)
        ).fetchone()
        assert row is not None
        assert row[0] == session["id"]
        conn.close()

    def test_upsert_idempotent(self):
        """Upserting the same session twice: second call returns False, still 1 row."""
        conn = _make_test_db()
        sr = _make_session_raw()
        session = _parse_session(sr)

        first = _upsert_session(conn, session)
        second = _upsert_session(conn, session)

        assert first is True
        assert second is False
        count = conn.execute(
            "SELECT COUNT(*) FROM meeting_session WHERE id = ?", (session["id"],)
        ).fetchone()[0]
        assert count == 1
        conn.close()

    def test_upsert_extracted_at_preserved(self):
        """extracted_at set manually is not overwritten on re-upsert."""
        conn = _make_test_db()
        sr = _make_session_raw()
        session = _parse_session(sr)

        _upsert_session(conn, session)

        # Manually stamp extracted_at
        conn.execute(
            "UPDATE meeting_session SET extracted_at = '2026-08-01' WHERE id = ?",
            (session["id"],),
        )
        conn.commit()

        # Re-upsert (session dict still has extracted_at = None)
        _upsert_session(conn, session)

        row = conn.execute(
            "SELECT extracted_at FROM meeting_session WHERE id = ?", (session["id"],)
        ).fetchone()
        assert row[0] == "2026-08-01", (
            f"extracted_at was overwritten; got {row[0]!r}"
        )
        conn.close()

    def test_upsert_action_item_rerun_is_idempotent(self):
        """Re-upserting the same session must not inflate recurrence_count."""
        conn = _make_test_db()
        sr = _make_session_raw()
        session = _parse_session(sr)

        _upsert_session(conn, session)

        # Verify initial state
        ai = session["action_items"][0]
        row_before = conn.execute(
            "SELECT recurrence_count, first_seen_date, last_seen_date "
            "FROM meeting_action_item WHERE id = ?",
            (ai["id"],),
        ).fetchone()
        assert row_before[0] == 1

        # Re-upsert the same session
        _upsert_session(conn, session)

        row_after = conn.execute(
            "SELECT recurrence_count, first_seen_date, last_seen_date "
            "FROM meeting_action_item WHERE id = ?",
            (ai["id"],),
        ).fetchone()
        assert row_after[0] == 1, f"recurrence_count expected 1, got {row_after[0]}"
        assert row_after[1] == row_before[1], "first_seen_date must not change on re-upsert"
        assert row_after[2] == row_before[2]
        junction_count = conn.execute(
            "SELECT COUNT(*) FROM meeting_action_item_session WHERE action_item_id = ?",
            (ai["id"],),
        ).fetchone()[0]
        assert junction_count == 1
        conn.close()

    def test_upsert_action_item_recurrence_across_sessions(self):
        """The same owner+description across two sessions should roll up to one item with recurrence 2."""
        conn = _make_test_db()
        session_one = _parse_session(_make_session_raw())
        session_two = _parse_session(
            SessionRaw(
                source_ref="test-2.html",
                raw_html=(
                    "<html><head><title>Sprint Review 2026-08-22</title></head>"
                    "<body><h2>Action Items</h2>"
                    "<ul><li>Jane: Fix deployment (due 2026-09-01)</li></ul>"
                    "</body></html>"
                ),
            )
        )

        _upsert_session(conn, session_one)
        _upsert_session(conn, session_two)

        action_item_id = session_one["action_items"][0]["id"]
        row = conn.execute(
            """
            SELECT recurrence_count, first_seen_date, last_seen_date, identity_key
            FROM meeting_action_item
            WHERE id = ?
            """,
            (action_item_id,),
        ).fetchone()
        assert row == (
            2,
            "2026-08-15",
            "2026-08-22",
            _action_item_identity_key("Jane", "Fix deployment"),
        )
        junction_count = conn.execute(
            "SELECT COUNT(*) FROM meeting_action_item_session WHERE action_item_id = ?",
            (action_item_id,),
        ).fetchone()[0]
        assert junction_count == 2
        item_count = conn.execute("SELECT COUNT(*) FROM meeting_action_item").fetchone()[0]
        assert item_count == 1
        conn.close()


# ===========================================================================
# TestDeriveSeriesKey — series_key derivation for recurring cadence grouping
# ===========================================================================

class TestDeriveSeriesKey:

    def test_series_key_strips_week_number(self):
        assert _derive_series_key("Weekly Delivery Sync - Week 12") == "Weekly Delivery Sync"

    def test_series_key_strips_date(self):
        assert _derive_series_key("Sprint Review 2026-08-20") == "Sprint Review"

    def test_series_key_preserves_standalone_title(self):
        assert _derive_series_key("PI Planning") == "PI Planning"

    def test_series_key_strips_day_number(self):
        assert _derive_series_key("PI Planning Day 3") == "PI Planning"

    def test_series_key_strips_leading_date_prefix(self):
        assert _derive_series_key("8/18 BIOS Program Management Sync") == "BIOS Program Management Sync"

    def test_series_key_normalizes_program_ops_variants(self):
        assert _derive_series_key("8/17 BIOS Program Ops | Week Kick-off") == "BIOS Program Operations"
