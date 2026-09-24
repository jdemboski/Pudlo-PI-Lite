import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_synthesize import _parse_draft, _build_tool_definitions, _dispatch_tool

VALID_DRAFT = json.dumps({
    "issue_date": "2026-09-24",
    "items": [
        {"section": "Program Operations", "title": "T1",
         "body": "Body text confirmed on September 18, 2026.",
         "status": "on_track", "august_prefix": None}
    ],
    "excluded": []
})


# ── _parse_draft ──────────────────────────────────────────────────────────────

def test_parse_draft_fenced_json():
    result = _parse_draft(f"Preamble.\n```json\n{VALID_DRAFT}\n```\nTrailing.")
    assert result["issue_date"] == "2026-09-24"
    assert len(result["items"]) == 1


def test_parse_draft_bare_json():
    result = _parse_draft(VALID_DRAFT)
    assert result["items"][0]["title"] == "T1"


def test_parse_draft_raises_on_no_json():
    import pytest
    with pytest.raises(ValueError, match="No parseable JSON"):
        _parse_draft("Just plain prose with no JSON.")


def test_parse_draft_raises_on_missing_items_key():
    import pytest
    bad = json.dumps({"issue_date": "2026-09-24", "excluded": []})
    with pytest.raises(ValueError, match="missing 'items'"):
        _parse_draft(f"```json\n{bad}\n```")


# ── Tool definitions ──────────────────────────────────────────────────────────

def test_build_tool_definitions_returns_six_tools():
    tools = _build_tool_definitions()
    assert len(tools) == 6
    names = {t["name"] for t in tools}
    assert names == {
        "get_jira_features", "get_raid_items", "get_cr_summary",
        "get_milestone_signals", "get_task_signals", "get_meeting_insights",
    }


def test_build_tool_definitions_have_required_keys():
    for tool in _build_tool_definitions():
        assert "name" in tool
        assert "description" in tool
        assert "input_schema" in tool


# ── _dispatch_tool ────────────────────────────────────────────────────────────

def _make_empty_db(tmp_dir):
    import sqlite3
    db = Path(tmp_dir) / "test.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE issue_current(client TEXT,account TEXT,issue_key TEXT PRIMARY KEY,
            issue_type TEXT,status TEXT,summary TEXT,priority TEXT,
            updated_at TEXT,resolved_at TEXT,extras_json TEXT DEFAULT '{}',
            active_flag INTEGER DEFAULT 1,row_hash TEXT DEFAULT 'x',
            last_seen_batch_id INTEGER DEFAULT 1,current_version_id INTEGER);
        CREATE TABLE issue_fix_version(ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT,account TEXT,issue_key TEXT,issue_type TEXT,
            fix_version_name TEXT,status TEXT,status_class TEXT,priority TEXT,
            fix_version_count INTEGER DEFAULT 1,is_multi_release INTEGER DEFAULT 0,
            canonical_release_flag INTEGER DEFAULT 1,non_canonical_fix_versions TEXT,
            refreshed_utc TEXT DEFAULT '2026-09-24');
        CREATE TABLE ss_ipp_row_current(row_id TEXT,client TEXT,account TEXT,
            activity TEXT,release TEXT,depth_level INTEGER,status TEXT,
            start_date TEXT,end_date TEXT,project_milestone TEXT,
            team_responsible TEXT,flags TEXT,workstreams_json TEXT,
            percent_complete REAL,row_hash TEXT DEFAULT 'x',
            first_seen_batch_id INTEGER DEFAULT 1,last_seen_batch_id INTEGER DEFAULT 1,
            PRIMARY KEY(row_id,client,account));
        CREATE TABLE meeting_session(id TEXT PRIMARY KEY,session_title TEXT,
            session_date TEXT,brief_text TEXT,decisions TEXT,risks TEXT,
            attendees_normalized TEXT,takeaways TEXT,ai_themes TEXT,
            ingested_at TEXT,extracted_at TEXT,source_ref TEXT,
            meeting_type TEXT,recurring_cadence TEXT,series_key TEXT);
        CREATE TABLE meeting_action_item(id TEXT PRIMARY KEY,identity_key TEXT,
            owner TEXT,description TEXT,due_date TEXT,status TEXT,
            inferred_priority TEXT,confidence REAL,recurrence_count INTEGER,
            first_seen_date TEXT,last_seen_date TEXT,
            linked_jira_key TEXT,linked_ss_row_id TEXT);
        CREATE TABLE meeting_action_item_session(
            action_item_id TEXT,session_id TEXT,
            PRIMARY KEY(action_item_id,session_id));
    """)
    conn.close()
    return db


def test_dispatch_tool_unknown_name():
    import tempfile
    d = tempfile.mkdtemp()
    db = _make_empty_db(d)
    result = _dispatch_tool("nonexistent_tool", {}, db)
    assert "error" in result


def test_dispatch_tool_get_jira_features_returns_list():
    import tempfile
    d = tempfile.mkdtemp()
    db = _make_empty_db(d)
    result = _dispatch_tool("get_jira_features", {"release": "2026.Q4.Nov"}, db)
    assert isinstance(result, list)


def test_dispatch_tool_get_meeting_insights_returns_list():
    import tempfile
    d = tempfile.mkdtemp()
    db = _make_empty_db(d)
    result = _dispatch_tool(
        "get_meeting_insights",
        {"date_range": {"start": "2026-09-21", "end": "2026-09-27"}},
        db
    )
    assert isinstance(result, list)


# ── Agentic loop (mocked Anthropic client) ────────────────────────────────────

def _text_response(text):
    block = MagicMock(); block.type = "text"; block.text = text
    resp = MagicMock(); resp.stop_reason = "end_turn"; resp.content = [block]
    return resp


def _tool_response(name, tid, inputs):
    block = MagicMock()
    block.type = "tool_use"; block.name = name; block.id = tid; block.input = inputs
    resp = MagicMock(); resp.stop_reason = "tool_use"; resp.content = [block]
    return resp


def test_loop_terminates_on_end_turn():
    import tempfile
    from hot_topics_synthesize import run_agentic_loop
    d = tempfile.mkdtemp()
    db = _make_empty_db(d)
    ctx = {"generated_at": "2026-09-24T00:00:00Z",
           "week_window": {"start": "2026-09-21", "end": "2026-09-27"},
           "active_releases": [], "meeting_sessions_this_week": [],
           "prior_issue_available": False}
    with patch("hot_topics_synthesize.anthropic.Anthropic") as MockClient:
        MockClient.return_value.messages.create.return_value = \
            _text_response(f"```json\n{VALID_DRAFT}\n```")
        result = run_agentic_loop(ctx, db_path=db, api_key="test-key",
                                  config={"max_tool_calls": 5, "opus_model": "claude-opus-4-8"})
    assert result["items"][0]["title"] == "T1"


def test_loop_fallback_fires_at_max_tool_calls():
    import tempfile
    from hot_topics_synthesize import run_agentic_loop
    d = tempfile.mkdtemp()
    db = _make_empty_db(d)
    ctx = {"generated_at": "2026-09-24T00:00:00Z",
           "week_window": {"start": "2026-09-21", "end": "2026-09-27"},
           "active_releases": [], "meeting_sessions_this_week": [],
           "prior_issue_available": False}
    tool_resp = _tool_response("get_jira_features", "t1", {"release": "2026.Q4.Nov"})
    end_resp = _text_response(f"```json\n{VALID_DRAFT}\n```")
    with patch("hot_topics_synthesize.anthropic.Anthropic") as MockClient:
        MockClient.return_value.messages.create.side_effect = \
            [tool_resp, tool_resp, tool_resp, end_resp]
        result = run_agentic_loop(ctx, db_path=db, api_key="test-key",
                                  config={"max_tool_calls": 3, "opus_model": "claude-opus-4-8"})
    assert result["items"][0]["title"] == "T1"
    assert MockClient.return_value.messages.create.call_count == 4
