# Reporting/tests/test_exec_slides_assembly.py
import sys, os, json, sqlite3, tempfile, shutil
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared", "scripts"))

from assemble_slide_context import (
    _biz_day_filter,
    _is_material_shift,
    query_feature_activity,
    query_meeting_minutes,
    load_prior_week,
)


def _make_db(sql_stmts: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for s in sql_stmts:
        conn.execute(s)
    conn.commit()
    return conn


def test_biz_day_filter_keeps_workweek():
    days = [date(2026, 9, 11), date(2026, 9, 10), date(2026, 9, 9)]
    assert _biz_day_filter("2026-09-11", days) is True
    assert _biz_day_filter("2026-09-08", days) is False  # outside window


def test_material_shift_month_change():
    assert _is_material_shift("2026.Oct", "2026.Nov") is True


def test_material_shift_same_month():
    assert _is_material_shift("2026.Nov", "2026.NOAMCoil.Nov") is False


def test_material_shift_quarter_change():
    assert _is_material_shift("2026.Q3.Aug", "2026.Q4.Nov") is True


def test_query_feature_activity_returns_changes():
    conn = _make_db([
        """CREATE TABLE ss_ipp_row_change (
            change_id INTEGER PRIMARY KEY, row_id TEXT, client TEXT,
            account TEXT, batch_id INTEGER, changed_at_utc TEXT,
            change_type TEXT, field_name TEXT, old_value TEXT, new_value TEXT
        )""",
        """INSERT INTO ss_ipp_row_change VALUES
            (1,'r1','sw','bios',1,'2026-09-10T10:00:00Z','update',
             'percent_complete','60','100'),
            (2,'r2','sw','bios',1,'2026-09-08T09:00:00Z','update',
             'status','In Progress','Complete')
        """,
        """CREATE TABLE ss_ipp_row_history (
            row_id TEXT, is_current INTEGER, payload_json TEXT,
            client TEXT, account TEXT
        )""",
        """INSERT INTO ss_ipp_row_history VALUES
            ('r1',1,'{"activity":"Coil label mapping","release":"November 2026",
             "team_responsible":"Data","percent_complete":"100"}','sw','bios'),
            ('r2',1,'{"activity":"Print workflow","release":"November 2026",
             "team_responsible":"OTI","percent_complete":"100"}','sw','bios')
        """,
    ])
    days = [date(2026, 9, 11), date(2026, 9, 10), date(2026, 9, 9),
            date(2026, 9, 8), date(2026, 9, 7)]
    result = query_feature_activity(conn, days, ["November 2026"])
    assert len(result) == 2
    assert result[0]["release"] == "November 2026"


def test_query_meeting_minutes_filters_pmo():
    conn = _make_db([
        """CREATE TABLE meeting_session (
            id TEXT PRIMARY KEY, source_ref TEXT, session_title TEXT,
            session_date TEXT, meeting_type TEXT, recurring_cadence TEXT,
            attendees TEXT, attendees_normalized TEXT, takeaways TEXT,
            decisions TEXT, risks TEXT, ai_themes TEXT, raw_text TEXT,
            brief_text TEXT, brief_fingerprint TEXT, brief_generated_at TEXT,
            ingested_at TEXT, extracted_at TEXT
        )""",
        """INSERT INTO meeting_session (id, session_title, session_date, brief_text, meeting_type)
           VALUES
           ('s1','BIOS Leadership','2026-09-09','UAT behind pace','Leadership'),
           ('s2','PMO Operations','2026-09-08','Status update','PMO Operations'),
           ('s3','Finance Review','2026-09-07','ITC cost accounting','Finance')
        """,
    ])
    result = query_meeting_minutes(conn, date(2026, 9, 11))
    titles = [r["session_title"] for r in result]
    assert "BIOS Leadership" in titles
    assert "Finance Review" in titles
    assert "PMO Operations" not in titles


def test_load_prior_week_returns_none_when_missing():
    tmp = Path(tempfile.mkdtemp())
    try:
        result = load_prior_week(tmp)
        assert result is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_load_prior_week_returns_json_when_present():
    tmp = Path(tempfile.mkdtemp())
    try:
        out = tmp / "exec_slides" / "outputs"
        out.mkdir(parents=True)
        data = {"slides": [{"slide_title": "BIOS | Program Headlines"}]}
        (out / "prior_week_slide.json").write_text(json.dumps(data))
        result = load_prior_week(tmp)
        assert result == data
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
