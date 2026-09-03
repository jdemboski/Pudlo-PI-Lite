"""Tests for defect integration endpoints added to platform_server.py:
    GET /api/data/release-defects
    GET /api/data/release-defect-trend
    GET /api/data/defect-trend-summary
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPORTING = Path(__file__).resolve().parent.parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

from fastapi.testclient import TestClient  # noqa: E402
import platform_server as ps              # noqa: E402

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_DDL = """
CREATE TABLE IF NOT EXISTS issue_current (
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    issue_type TEXT, status TEXT, summary TEXT, assignee TEXT,
    resolved_at TEXT, route_bucket TEXT,
    active_flag INTEGER NOT NULL DEFAULT 1,
    extras_json TEXT NOT NULL DEFAULT '{}',
    row_hash TEXT NOT NULL DEFAULT '', last_seen_batch_id INTEGER NOT NULL DEFAULT 1,
    priority TEXT,
    PRIMARY KEY (client, account, issue_key)
);
CREATE TABLE IF NOT EXISTS issue_fix_version (
    ifv_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    issue_type TEXT, route_bucket TEXT, status TEXT, status_class TEXT,
    priority TEXT, fix_version_name TEXT NOT NULL,
    fix_version_count INTEGER NOT NULL DEFAULT 1,
    is_multi_release INTEGER NOT NULL DEFAULT 0,
    refreshed_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00',
    UNIQUE (client, account, issue_key, fix_version_name)
);
CREATE TABLE IF NOT EXISTS release_mapping (
    ipp_release TEXT PRIMARY KEY, jira_fix_version TEXT,
    match_type TEXT NOT NULL DEFAULT 'auto',
    notes TEXT, rule_applied TEXT,
    first_seen_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00',
    last_verified_utc TEXT NOT NULL DEFAULT '2026-01-01T00:00:00'
);
CREATE TABLE IF NOT EXISTS issue_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    batch_id INTEGER NOT NULL DEFAULT 1,
    valid_from_utc TEXT NOT NULL, valid_to_utc TEXT,
    is_current INTEGER NOT NULL DEFAULT 1,
    active_flag INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}'
);
"""


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _db_path(root: Path) -> Path:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "reporting.db"


def _connect(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(_db_path(root)))


def _seed(root: Path) -> None:
    conn = _connect(root)
    conn.executescript(_DDL)
    conn.commit()
    conn.close()


def _get_client(root: Path) -> TestClient:
    return TestClient(ps.create_app(root), raise_server_exceptions=True)


def _insert_defect(root, *, issue_key, priority="Medium", status="In Progress",
                   status_class="active", summary="A bug", assignee="Dev A",
                   active_flag=1, resolved_at=None, environment=None,
                   is_multi_release=0, fix_version="2026.Aug",
                   first_seen_utc="2026-08-01T00:00:00"):
    """Insert a defect into issue_current + issue_fix_version + issue_history."""
    conn = _connect(root)
    extras = json.dumps({"jira_field::Environments": environment} if environment else {})
    conn.execute(
        "INSERT OR REPLACE INTO issue_current "
        "(client, account, issue_key, issue_type, status, summary, assignee, "
        "resolved_at, route_bucket, active_flag, extras_json, priority) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "Bug", status, summary, assignee,
         resolved_at, "defect", active_flag, extras, priority),
    )
    conn.execute(
        "INSERT OR REPLACE INTO issue_fix_version "
        "(client, account, issue_key, issue_type, route_bucket, status, status_class, "
        "priority, fix_version_name, is_multi_release) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, "Bug", "defect", status, status_class,
         priority, fix_version, is_multi_release),
    )
    conn.execute(
        "INSERT INTO issue_history "
        "(client, account, issue_key, valid_from_utc, active_flag) VALUES (?,?,?,?,?)",
        (_CLIENT, _ACCOUNT, issue_key, first_seen_utc, active_flag),
    )
    conn.commit()
    conn.close()


def _insert_mapping(root, ipp_release="August 2026", jira_fv="2026.Aug"):
    conn = _connect(root)
    conn.execute(
        "INSERT OR REPLACE INTO release_mapping (ipp_release, jira_fix_version) VALUES (?,?)",
        (ipp_release, jira_fv),
    )
    conn.commit()
    conn.close()


# ── _normalize_phase unit tests ───────────────────────────────────────────────

class TestNormalizePhase:

    def test_production_variants_map_to_prod(self):
        assert ps._normalize_phase("Production") == "Prod"
        assert ps._normalize_phase("Prod") == "Prod"
        assert ps._normalize_phase("PROD") == "Prod"

    def test_uat_maps_to_uat(self):
        assert ps._normalize_phase("UAT") == "UAT"
        assert ps._normalize_phase("uat") == "UAT"

    def test_sit_maps_to_sit(self):
        assert ps._normalize_phase("SIT") == "SIT"
        assert ps._normalize_phase("sit") == "SIT"

    def test_unknown_values_map_to_unknown(self):
        assert ps._normalize_phase(None) == "Unknown"
        assert ps._normalize_phase("") == "Unknown"
        assert ps._normalize_phase("Dev") == "Unknown"


class TestReleaseDefectsEndpoint:

    def test_returns_empty_when_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["defects"] == []
            assert body["summary"]["open"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_phase_label_derived_from_environment_field(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="UAT", priority="High")
            _insert_defect(root, issue_key="BUG-2", environment=None, priority="Medium")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            body = resp.json()
            by_key = {d["issue_key"]: d for d in body["defects"]}
            assert by_key["BUG-1"]["phase_label"] == "UAT"
            assert by_key["BUG-2"]["phase_label"] == "Unknown"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_by_phase_counts_open_only(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="SIT", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", environment="UAT", active_flag=1)
            _insert_defect(root, issue_key="BUG-3", environment="UAT", active_flag=0,
                           status_class="done", resolved_at="2026-08-20")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            body = resp.json()
            assert body["summary"]["by_phase"]["SIT"] == 1
            assert body["summary"]["by_phase"]["UAT"] == 1  # BUG-3 resolved, not counted
            assert body["summary"]["open"] == 2
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_critical_counts_and_exit_proximity(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", priority="Critical", active_flag=1,
                           status_class="active")
            _insert_defect(root, issue_key="BUG-2", priority="Critical", active_flag=0,
                           status_class="done", resolved_at="2026-08-20")
            _insert_defect(root, issue_key="BUG-3", priority="High", active_flag=1,
                           status_class="active")

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            s = resp.json()["summary"]
            assert s["criticals_total"] == 2   # BUG-1 + BUG-2
            assert s["critical_open"] == 1     # BUG-1 only (BUG-2 resolved)
            assert s["criticals_resolved"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_late_breaking_flagged_within_7_days(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            today = datetime.now(timezone.utc)
            recent = (today - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
            old = (today - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
            _insert_defect(root, issue_key="BUG-1", first_seen_utc=recent, active_flag=1)
            _insert_defect(root, issue_key="BUG-2", first_seen_utc=old, active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            s = resp.json()["summary"]
            assert s["late_breaking"] == 1
            bugs = {d["issue_key"]: d for d in resp.json()["defects"]}
            assert bugs["BUG-1"]["age_days"] <= 7
            assert bugs["BUG-2"]["age_days"] > 7
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_multi_release_flagged_in_summary(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", is_multi_release=1, active_flag=1)
            _insert_defect(root, issue_key="BUG-2", is_multi_release=0, active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            assert resp.json()["summary"]["multi_release"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_sort_order_prod_then_uat_then_sit_then_priority(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-SIT", environment="SIT", priority="Critical", active_flag=1)
            _insert_defect(root, issue_key="BUG-UAT", environment="UAT", priority="High", active_flag=1)
            _insert_defect(root, issue_key="BUG-PROD", environment="Prod", priority="Medium", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defects", params={"release": "August 2026"})
            keys = [d["issue_key"] for d in resp.json()["defects"] if d["status_class"] != "done"]
            assert keys.index("BUG-PROD") < keys.index("BUG-UAT")
            assert keys.index("BUG-UAT") < keys.index("BUG-SIT")
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ── _compute_trend_direction unit tests ──────────────────────────────────────

class TestComputeTrendDirection:

    def test_improving_when_delta_less_than_neg_1(self):
        # week[-1]=10, week[-3]=14, delta=-4 → improving
        direction, delta = ps._compute_trend_direction([14, 13, 12, 10])
        assert direction == "improving"
        assert delta == -4

    def test_worsening_when_delta_greater_than_1(self):
        # week[-1]=18, week[-3]=14, delta=+4 → worsening
        direction, delta = ps._compute_trend_direction([14, 15, 16, 18])
        assert direction == "worsening"
        assert delta == 4

    def test_stable_when_delta_within_range(self):
        direction, delta = ps._compute_trend_direction([10, 10, 10, 11])
        assert direction == "stable"
        assert delta == 1

    def test_stable_when_fewer_than_3_weeks(self):
        direction, delta = ps._compute_trend_direction([10, 12])
        assert direction == "stable"
        assert delta == 0

    def test_empty_list_returns_stable(self):
        direction, delta = ps._compute_trend_direction([])
        assert direction == "stable"
        assert delta == 0


# ── release-defect-trend endpoint tests ──────────────────────────────────────

class TestReleaseDefectTrendEndpoint:

    def test_returns_empty_weeks_when_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["weeks"] == []
            assert body["trend_direction"] == "stable"
            assert body["trend_delta"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_counts_open_defects_per_week_from_history(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            _insert_defect(root, issue_key="BUG-1", environment="SIT",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", environment="UAT",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            body = resp.json()
            assert len(body["weeks"]) == 8
            # Most recent week should show both bugs as open
            last_week = body["weeks"][-1]
            assert last_week["open_total"] == 2
            assert "by_phase" in last_week
            assert last_week["by_phase"]["SIT"] == 1
            assert last_week["by_phase"]["UAT"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_trend_direction_reflects_improvement(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root)
            today = datetime.now(timezone.utc)
            # Bug opened 7 weeks ago, closed 3 weeks ago — open_total drops over time
            bug1_open = (today - timedelta(weeks=7)).strftime("%Y-%m-%dT00:00:00")
            bug1_close = (today - timedelta(weeks=3)).strftime("%Y-%m-%dT00:00:00")
            conn = _connect(root)
            extras = json.dumps({})
            conn.execute(
                "INSERT OR REPLACE INTO issue_current "
                "(client, account, issue_key, issue_type, status, summary, assignee, "
                "route_bucket, active_flag, extras_json, priority) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", "Bug", "Done", "Old bug", "Dev",
                 "defect", 0, extras, "High"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO issue_fix_version "
                "(client, account, issue_key, route_bucket, status_class, "
                "fix_version_name, is_multi_release) VALUES (?,?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", "defect", "done", "2026.Aug", 0),
            )
            # Two history rows: active until bug1_close, then closed
            conn.execute(
                "INSERT INTO issue_history "
                "(client, account, issue_key, valid_from_utc, valid_to_utc, active_flag) "
                "VALUES (?,?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", bug1_open, bug1_close, 1),
            )
            conn.execute(
                "INSERT INTO issue_history "
                "(client, account, issue_key, valid_from_utc, active_flag) "
                "VALUES (?,?,?,?,?)",
                (_CLIENT, _ACCOUNT, "BUG-OLD", bug1_close, 0),
            )
            conn.commit()
            conn.close()

            client = _get_client(root)
            resp = client.get("/api/data/release-defect-trend", params={"release": "August 2026"})
            body = resp.json()
            # Week 4+ ago should show open, recent weeks show 0 → improving
            assert body["trend_direction"] == "improving"
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ── defect-trend-summary endpoint tests ──────────────────────────────────────

class TestDefectTrendSummaryEndpoint:

    def test_returns_empty_on_no_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["aggregate_weeks"] == []
            assert body["per_release"] == []
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_aggregates_open_counts_across_releases(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root, "August 2026", "2026.Aug")
            _insert_mapping(root, "November 2026", "2026.Nov")
            _insert_defect(root, issue_key="BUG-1", fix_version="2026.Aug",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)
            _insert_defect(root, issue_key="BUG-2", fix_version="2026.Nov",
                           first_seen_utc="2026-07-01T00:00:00", active_flag=1)

            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026,November 2026"})
            body = resp.json()
            assert len(body["aggregate_weeks"]) == 8
            last = body["aggregate_weeks"][-1]
            assert last["open_total"] == 2  # one bug per release
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_per_release_summary_rows_present(self):
        root = _make_root()
        try:
            _seed(root)
            _insert_mapping(root, "August 2026", "2026.Aug")
            _insert_defect(root, issue_key="BUG-1", fix_version="2026.Aug",
                           priority="Critical", active_flag=1,
                           first_seen_utc="2026-07-01T00:00:00")
            _insert_defect(root, issue_key="BUG-2", fix_version="2026.Aug",
                           active_flag=0, status_class="done",
                           resolved_at="2026-08-20",
                           first_seen_utc="2026-07-01T00:00:00")

            client = _get_client(root)
            resp = client.get("/api/data/defect-trend-summary",
                              params={"releases": "August 2026"})
            body = resp.json()
            assert len(body["per_release"]) == 1
            pr = body["per_release"][0]
            assert pr["release"] == "August 2026"
            assert pr["bugs_open"] == 1
            assert pr["bugs_critical_open"] == 1
            assert pr["criticals_total"] == 1
            assert pr["criticals_resolved"] == 0
        finally:
            shutil.rmtree(root, ignore_errors=True)
