"""Tests for _defect_trend_context() added to generate_structural_findings.py."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPORTING = Path(__file__).resolve().parent.parent.parent
_GSF_PATH = _REPORTING / "exec_report" / "scripts" / "generate_structural_findings.py"

# Import the target module by path to avoid package ambiguity
import importlib.util
spec = importlib.util.spec_from_file_location("gsf", str(_GSF_PATH))
gsf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gsf)

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_DDL = """
CREATE TABLE IF NOT EXISTS issue_current (
    client TEXT, account TEXT, issue_key TEXT PRIMARY KEY,
    priority TEXT, status TEXT, route_bucket TEXT,
    active_flag INTEGER DEFAULT 1,
    extras_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS issue_fix_version (
    ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT, account TEXT, issue_key TEXT,
    route_bucket TEXT, status_class TEXT,
    fix_version_name TEXT, is_multi_release INTEGER DEFAULT 0,
    refreshed_utc TEXT DEFAULT '2026-01-01T00:00:00'
);
CREATE TABLE IF NOT EXISTS release_mapping (
    ipp_release TEXT PRIMARY KEY, jira_fix_version TEXT
);
CREATE TABLE IF NOT EXISTS issue_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT, account TEXT, issue_key TEXT,
    valid_from_utc TEXT, valid_to_utc TEXT,
    active_flag INTEGER DEFAULT 1,
    row_hash TEXT DEFAULT '', batch_id INTEGER DEFAULT 1,
    is_current INTEGER DEFAULT 1, payload_json TEXT DEFAULT '{}'
);
"""


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_DDL)
    return conn


def _insert(conn, issue_key, priority="Medium", status_class="active",
            active_flag=1, fix_version="2026.Aug",
            first_seen_utc="2026-07-01T00:00:00"):
    extras = json.dumps({})
    conn.execute(
        "INSERT OR REPLACE INTO issue_current "
        "(client, account, issue_key, priority, route_bucket, active_flag, extras_json) "
        "VALUES (?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, priority, "defect", active_flag, extras),
    )
    conn.execute(
        "INSERT OR REPLACE INTO issue_fix_version "
        "(client, account, issue_key, route_bucket, status_class, fix_version_name) "
        "VALUES (?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "defect", status_class, fix_version),
    )
    conn.execute(
        "INSERT INTO issue_history "
        "(client, account, issue_key, valid_from_utc, active_flag) VALUES (?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, first_seen_utc, active_flag),
    )
    conn.commit()


def _insert_mapping(conn, ipp="August 2026", jira_fv="2026.Aug"):
    conn.execute("INSERT OR REPLACE INTO release_mapping VALUES (?,?)", (ipp, jira_fv))
    conn.commit()


class TestDefectTrendContext:

    def test_returns_empty_dict_for_release_with_no_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert "August 2026" in result
        r = result["August 2026"]
        assert r["bugs_open"] == 0
        assert r["late_breaking_count"] == 0
        assert r["trend_direction"] == "stable"

    def test_bugs_open_counts_active_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        _insert(conn, "BUG-1", active_flag=1, status_class="active")
        _insert(conn, "BUG-2", active_flag=0, status_class="done")
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert result["August 2026"]["bugs_open"] == 1

    def test_late_breaking_count_flags_recent_defects(self):
        conn = _make_conn()
        _insert_mapping(conn)
        today = datetime.now(timezone.utc)
        recent = (today - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
        old = (today - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        _insert(conn, "BUG-NEW", active_flag=1, first_seen_utc=recent)
        _insert(conn, "BUG-OLD", active_flag=1, first_seen_utc=old)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        assert result["August 2026"]["late_breaking_count"] == 1

    def test_oldest_critical_age_computed_for_open_criticals(self):
        conn = _make_conn()
        _insert_mapping(conn)
        old_date = "2026-07-01T00:00:00"
        _insert(conn, "BUG-CRIT", priority="Critical", active_flag=1,
                status_class="active", first_seen_utc=old_date)
        result = gsf._defect_trend_context(conn, ["August 2026"])
        age = result["August 2026"]["oldest_critical_age_days"]
        assert age is not None and age > 0
