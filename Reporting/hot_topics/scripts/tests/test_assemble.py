import json
import sqlite3
import shutil
import tempfile
import pytest
from pathlib import Path
from datetime import date
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_assemble import build_bootstrap, load_config


def _make_db(root: Path):
    db = root / "shared" / "db" / "reporting.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            release TEXT, status TEXT, depth_level INTEGER,
            activity TEXT, project_milestone TEXT,
            start_date TEXT, end_date TEXT,
            row_hash TEXT DEFAULT 'x',
            first_seen_batch_id INTEGER DEFAULT 1,
            last_seen_batch_id INTEGER DEFAULT 1,
            PRIMARY KEY(row_id, client, account)
        );
        CREATE TABLE issue_fix_version (
            ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT, account TEXT, issue_key TEXT,
            fix_version_name TEXT, status TEXT,
            issue_type TEXT, status_class TEXT,
            refreshed_utc TEXT DEFAULT '2026-09-19',
            fix_version_count INTEGER DEFAULT 1,
            is_multi_release INTEGER DEFAULT 0,
            canonical_release_flag INTEGER DEFAULT 1,
            priority TEXT
        );
        CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, session_title TEXT,
            session_date TEXT, brief_text TEXT,
            decisions TEXT, risks TEXT,
            attendees_normalized TEXT, takeaways TEXT,
            ai_themes TEXT, ingested_at TEXT, extracted_at TEXT,
            source_ref TEXT, meeting_type TEXT,
            recurring_cadence TEXT, series_key TEXT
        );
        INSERT INTO ss_ipp_row_current(row_id,client,account,release,status,depth_level,activity)
            VALUES ('r1','c','a','Q4 Nov 2026','In Progress',4,'Task A');
        INSERT INTO ss_ipp_row_current(row_id,client,account,release,status,depth_level,activity)
            VALUES ('r2','c','a','November 2026','At Risk',4,'Task B');
        INSERT INTO issue_fix_version(client,account,issue_key,fix_version_name,status,issue_type,status_class)
            VALUES ('c','a','BIOS-1','2026.Q4.Nov','Done','Feature','done');
        INSERT INTO meeting_session(id,session_title,session_date,brief_text,decisions,risks)
            VALUES ('s1','Weekly Sync','2026-09-22','Brief text','[]','[]');
    """)
    conn.close()


def _make_config(root: Path):
    (root / "hot_topics" / "config").mkdir(parents=True)
    (root / "hot_topics" / "outputs").mkdir(parents=True)
    cfg = {
        "max_tool_calls": 20, "week_window_days": 7,
        "item_count_min": 7, "item_count_max": 12,
        "opus_model": "claude-opus-4-8",
        "outputs_dir": "hot_topics/outputs",
        "db_path": "shared/db/reporting.db",
        "release_section_map": {
            "November 2026": "NOAM Coil",
            "Q4 Nov 2026": "November Q4",
            "Q1 Feb 2027": "Program Pulse"
        },
        "jira_fix_version_map": {
            "November 2026": "2026.Nov",
            "Q4 Nov 2026": "2026.Q4.Nov",
            "Q1 Feb 2027": "2027.Q1.Feb"
        }
    }
    (root / "hot_topics" / "config" / "hot_topics_config.json").write_text(json.dumps(cfg))


@pytest.fixture
def root():
    d = tempfile.mkdtemp()
    r = Path(d)
    _make_config(r)
    _make_db(r)
    yield r
    shutil.rmtree(d, ignore_errors=True)


def test_build_bootstrap_active_releases(root):
    ctx = build_bootstrap(root)
    names = [r["name"] for r in ctx["active_releases"]]
    assert "Q4 Nov 2026" in names
    assert "November 2026" in names


def test_build_bootstrap_includes_jira_fix_version(root):
    ctx = build_bootstrap(root)
    nov_q4 = next(r for r in ctx["active_releases"] if r["name"] == "Q4 Nov 2026")
    assert nov_q4["jira_fix_version"] == "2026.Q4.Nov"
    assert nov_q4["section"] == "November Q4"


def test_build_bootstrap_meeting_sessions_in_window(root):
    ctx = build_bootstrap(root, week_start=date(2026, 9, 21), week_end=date(2026, 9, 27))
    assert len(ctx["meeting_sessions_this_week"]) == 1
    assert ctx["meeting_sessions_this_week"][0]["title"] == "Weekly Sync"


def test_build_bootstrap_no_sessions_empty_list(root):
    ctx = build_bootstrap(root, week_start=date(2026, 9, 1), week_end=date(2026, 9, 7))
    assert ctx["meeting_sessions_this_week"] == []


def test_build_bootstrap_no_prior_issue(root):
    ctx = build_bootstrap(root)
    assert ctx["prior_issue_available"] is False
    assert "prior_issue" not in ctx


def test_build_bootstrap_prior_issue_loaded(root):
    prior = root / "hot_topics" / "outputs" / "hot_topics_2026-09-18.html"
    prior.write_text("<html>Prior issue content with old items.</html>")
    ctx = build_bootstrap(root)
    assert ctx["prior_issue_available"] is True
    assert ctx["prior_issue"]["date"] == "2026-09-18"
    assert len(ctx["prior_issue"]["items_plain_text"]) > 0


def test_build_bootstrap_signal_counts_present(root):
    ctx = build_bootstrap(root)
    for release in ctx["active_releases"]:
        assert "signal_counts" in release


def test_build_bootstrap_schema_complete(root):
    ctx = build_bootstrap(root)
    assert "generated_at" in ctx
    assert "week_window" in ctx
    assert "active_releases" in ctx
    assert "meeting_sessions_this_week" in ctx


def test_build_bootstrap_excludes_unmapped_releases(root):
    # 'BIOS Initiative' is not in release_section_map — should be excluded
    ctx = build_bootstrap(root)
    names = [r["name"] for r in ctx["active_releases"]]
    assert "BIOS Initiative" not in names
