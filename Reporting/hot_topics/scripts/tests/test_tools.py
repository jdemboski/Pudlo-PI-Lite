import sqlite3
import tempfile
import shutil
import pytest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_tools import (
    scrub_names, get_jira_features, get_raid_items, get_cr_summary,
    get_milestone_signals, get_task_signals, get_meeting_insights,
)


@pytest.fixture
def db_path():
    d = tempfile.mkdtemp()
    db = Path(d) / "test.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE issue_current (
            client TEXT, account TEXT, issue_key TEXT,
            issue_type TEXT, status TEXT, summary TEXT,
            priority TEXT,
            updated_at TEXT, resolved_at TEXT,
            extras_json TEXT DEFAULT '{}',
            active_flag INTEGER DEFAULT 1,
            row_hash TEXT DEFAULT 'x',
            last_seen_batch_id INTEGER DEFAULT 1,
            current_version_id INTEGER,
            PRIMARY KEY(client, account, issue_key)
        );
        CREATE TABLE issue_fix_version (
            ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT, account TEXT, issue_key TEXT,
            issue_type TEXT, fix_version_name TEXT,
            status TEXT, status_class TEXT, priority TEXT,
            fix_version_count INTEGER DEFAULT 1,
            is_multi_release INTEGER DEFAULT 0,
            canonical_release_flag INTEGER DEFAULT 1,
            non_canonical_fix_versions TEXT,
            refreshed_utc TEXT DEFAULT '2026-09-19'
        );
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            parent_id TEXT, activity TEXT, release TEXT,
            team_responsible TEXT, activity_owner TEXT,
            depth TEXT, depth_level INTEGER,
            status TEXT, start_date TEXT, end_date TEXT,
            project_milestone TEXT, percent_complete REAL,
            duration TEXT, workstreams_json TEXT, flags TEXT,
            archive TEXT, tracking_a INTEGER,
            predecessor_raw TEXT, links_raw TEXT,
            jira_issue_keys_json TEXT, update_owner TEXT,
            last_updated_by TEXT, last_updated_date TEXT,
            row_hash TEXT DEFAULT 'x',
            extras_json TEXT,
            first_seen_batch_id INTEGER DEFAULT 1,
            last_seen_batch_id INTEGER DEFAULT 1,
            PRIMARY KEY(row_id, client, account)
        );
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, source_ref TEXT,
            session_title TEXT, session_date TEXT,
            meeting_type TEXT, recurring_cadence TEXT,
            series_key TEXT, attendees_normalized TEXT,
            takeaways TEXT, decisions TEXT, risks TEXT,
            ai_themes TEXT, brief_text TEXT,
            ingested_at TEXT, extracted_at TEXT
        );
        CREATE TABLE meeting_action_item (
            id TEXT PRIMARY KEY, identity_key TEXT,
            owner TEXT, description TEXT, due_date TEXT,
            status TEXT, inferred_priority TEXT,
            confidence REAL, recurrence_count INTEGER,
            first_seen_date TEXT, last_seen_date TEXT,
            linked_jira_key TEXT, linked_ss_row_id TEXT
        );
        CREATE TABLE meeting_action_item_session (
            action_item_id TEXT, session_id TEXT,
            PRIMARY KEY(action_item_id, session_id)
        );

        INSERT INTO issue_current(client,account,issue_key,issue_type,status,summary,priority,updated_at,resolved_at,extras_json,active_flag,row_hash,last_seen_batch_id)
            VALUES ('c','a','BIOS-1','Feature','Done','Feature A','Medium','2026-09-19','2026-09-19','{}',1,'h',1);
        INSERT INTO issue_fix_version(client,account,issue_key,issue_type,fix_version_name,status,status_class,refreshed_utc)
            VALUES ('c','a','BIOS-1','Feature','2026.Q4.Nov','Done','done','2026-09-19');

        INSERT INTO issue_current(client,account,issue_key,issue_type,status,summary,priority,updated_at,resolved_at,extras_json,active_flag,row_hash,last_seen_batch_id)
            VALUES ('c','a','RAID-1','RAID: Risk','Open','Data conversion risk','High','2026-09-18',NULL,'{}',1,'h',1);
        INSERT INTO issue_fix_version(client,account,issue_key,issue_type,fix_version_name,status,status_class,refreshed_utc)
            VALUES ('c','a','RAID-1','RAID: Risk','2026.Nov','Open','active','2026-09-18');

        INSERT INTO issue_current(client,account,issue_key,issue_type,status,summary,priority,updated_at,resolved_at,extras_json,active_flag,row_hash,last_seen_batch_id)
            VALUES ('c','a','CR-1','Change Request','In Review','CR for scope','Medium','2026-09-18',NULL,'{}',1,'h',1);
        INSERT INTO issue_fix_version(client,account,issue_key,issue_type,fix_version_name,status,status_class,refreshed_utc)
            VALUES ('c','a','CR-1','Change Request','2026.Q4.Nov','In Review','active','2026-09-18');

        INSERT INTO ss_ipp_row_current(row_id,client,account,activity,release,depth_level,status,start_date,end_date,project_milestone)
            VALUES ('r1','c','a','SIT Cycle 3','Q4 Nov 2026',4,'In Progress','2026-09-18','2026-09-25','Yes');
        INSERT INTO ss_ipp_row_current(row_id,client,account,activity,release,depth_level,status,start_date,end_date,project_milestone)
            VALUES ('r2','c','a','Task B','Q4 Nov 2026',4,'In Progress','2026-09-18','2026-09-25',NULL);

        INSERT INTO meeting_session(id,session_title,session_date,brief_text,decisions,risks)
            VALUES ('s1','BIOS Program Sync','2026-09-22','Test brief','["Decision A"]','["Risk B"]');
        INSERT INTO meeting_action_item(id,identity_key,owner,description,status)
            VALUES ('ai1','k1','Program Team','Complete cutover plan','open');
        INSERT INTO meeting_action_item_session VALUES ('ai1','s1');
    """)
    conn.close()
    yield db
    shutil.rmtree(d, ignore_errors=True)


def test_scrub_names_full_name():
    assert "[team/role]" in scrub_names("John Smith confirmed the plan")


def test_scrub_names_email():
    assert "[contact]" in scrub_names("contact jsmith@deloitte.com for details")


def test_scrub_names_passthrough():
    assert scrub_names("No names here, only facts.") == "No names here, only facts."


def test_get_jira_features_by_fix_version(db_path):
    rows = get_jira_features(db_path, "2026.Q4.Nov")
    assert len(rows) == 1
    assert rows[0]["issue_key"] == "BIOS-1"


def test_get_jira_features_status_filter(db_path):
    rows = get_jira_features(db_path, "2026.Q4.Nov", status="In Progress")
    assert rows == []


def test_get_raid_items_by_fix_version(db_path):
    rows = get_raid_items(db_path, "2026.Nov")
    assert len(rows) == 1
    assert rows[0]["issue_key"] == "RAID-1"


def test_get_cr_summary_by_fix_version(db_path):
    rows = get_cr_summary(db_path, "2026.Q4.Nov")
    assert len(rows) == 1
    assert rows[0]["issue_key"] == "CR-1"


def test_get_milestone_signals_by_ss_release(db_path):
    rows = get_milestone_signals(db_path, "Q4 Nov 2026")
    assert len(rows) == 1
    assert rows[0]["activity"] == "SIT Cycle 3"


def test_get_task_signals_depth_filter(db_path):
    rows = get_task_signals(db_path, "Q4 Nov 2026")
    assert len(rows) == 2


def test_get_meeting_insights_by_date_range(db_path):
    rows = get_meeting_insights(db_path, {"start": "2026-09-21", "end": "2026-09-27"})
    assert len(rows) == 1
    assert "Test brief" in rows[0]["brief_text"]


def test_get_meeting_insights_empty_window(db_path):
    rows = get_meeting_insights(db_path, {"start": "2026-09-01", "end": "2026-09-07"})
    assert rows == []


def test_tool_results_have_no_raw_emails(db_path):
    import re
    email_re = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
    rows = get_meeting_insights(db_path, {"start": "2026-09-21", "end": "2026-09-27"})
    for row in rows:
        for v in row.values():
            if isinstance(v, str):
                assert not email_re.search(v), f"Email found in tool output: {v}"
