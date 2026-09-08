import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'shared', 'scripts'))

from delivery_context import _derive_active_stage


def test_derive_active_stage_uat_dominant():
    dist = {"backlog": 5, "in_progress": 3, "sit": 2, "uat": 20, "done": 10}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_sit_when_no_uat():
    dist = {"backlog": 5, "in_progress": 3, "sit": 15, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "sit"


def test_derive_active_stage_in_progress():
    dist = {"backlog": 3, "in_progress": 12, "sit": 0, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "in_progress"


def test_derive_active_stage_planning():
    dist = {"backlog": 20, "in_progress": 2, "sit": 0, "uat": 0, "done": 5}
    assert _derive_active_stage(dist) == "planning"


def test_derive_active_stage_closing():
    dist = {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 50}
    assert _derive_active_stage(dist) == "closing"


def test_derive_active_stage_empty():
    assert _derive_active_stage({}) == "closing"


def test_derive_active_stage_uat_threshold_exactly_10pct():
    # 10 UAT out of 100 remaining = exactly 10% → should be "uat"
    dist = {"backlog": 40, "in_progress": 40, "sit": 10, "uat": 10, "done": 0}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_uat_below_threshold():
    # 5 UAT out of 100 remaining = 5% → not uat, check sit
    dist = {"backlog": 40, "in_progress": 40, "sit": 15, "uat": 5, "done": 0}
    assert _derive_active_stage(dist) == "sit"


import sqlite3
import json


def _make_db(features: list[dict]) -> sqlite3.Connection:
    """Create in-memory DB with minimal schema for workstream feature tests."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY,
            summary TEXT,
            status TEXT,
            issue_type TEXT,
            assignee TEXT,
            active_flag INTEGER DEFAULT 1,
            extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT,
            fix_version_name TEXT,
            status TEXT,
            issue_type TEXT,
            route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1,
            client TEXT,
            account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT,
            jira_fix_version TEXT
        );
        CREATE TABLE issue_link (
            issue_key TEXT,
            link_type TEXT,
            link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY,
            issue_type TEXT,
            action_priority TEXT,
            description TEXT,
            summary TEXT
        );
        CREATE TABLE qualification_history (
            run_date TEXT,
            ipp_release TEXT,
            jira_done_pct REAL,
            ipp_completion_pct REAL
        );
        CREATE TABLE ss_ipp_row_current (
            row_type TEXT,
            row_label TEXT,
            planned_finish TEXT,
            ipp_release TEXT,
            status TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    for f in features:
        conn.execute(
            "INSERT INTO issue_current VALUES (?,?,?,?,?,1,?)",
            (f["key"], f["summary"], f["status"], "Feature",
             f.get("assignee", "Alice"), json.dumps({"components": f.get("components", [])}))
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
            (f["key"], "Nov26", f["status"], "Feature", "feature")
        )
    conn.commit()
    return conn


from delivery_context import _workstream_features


def test_workstream_features_groups_by_component():
    conn = _make_db([
        {"key": "BDEV-1", "summary": "Batch close", "status": "UAT Testing", "components": ["PMX"]},
        {"key": "BDEV-2", "summary": "Bank integration", "status": "SIT Testing", "components": ["ITC"]},
    ])
    result = _workstream_features(conn, "November 2026")
    assert "PMX" in result
    assert "ITC" in result
    assert any(f["key"] == "BDEV-1" for f in result["PMX"]["features_by_stage"]["uat"])
    assert any(f["key"] == "BDEV-2" for f in result["ITC"]["features_by_stage"]["sit"])


def test_workstream_features_no_component_goes_to_unclassified():
    conn = _make_db([
        {"key": "BDEV-3", "summary": "Orphan feature", "status": "In Progress", "components": []},
    ])
    result = _workstream_features(conn, "November 2026")
    assert "Unclassified" in result
    assert any(f["key"] == "BDEV-3" for f in result["Unclassified"]["features_by_stage"]["in_progress"])


def test_workstream_features_done_features_in_done_bucket():
    conn = _make_db([
        {"key": "BDEV-4", "summary": "Done feature", "status": "Done", "components": ["PMX"]},
    ])
    result = _workstream_features(conn, "November 2026")
    assert any(f["key"] == "BDEV-4" for f in result["PMX"]["features_by_stage"]["done"])


def test_workstream_features_empty_release():
    conn = _make_db([])
    result = _workstream_features(conn, "November 2026")
    assert result == {}


def test_workstream_features_multiple_components_uses_first():
    conn = _make_db([
        {"key": "BDEV-5", "summary": "Multi-ws", "status": "UAT Testing",
         "components": ["PMX", "ITC"]},
    ])
    result = _workstream_features(conn, "November 2026")
    # Feature appears under first component only
    keys_in_pmx = [f["key"] for f in result.get("PMX", {}).get("features_by_stage", {}).get("uat", [])]
    keys_in_itc = [f["key"] for f in result.get("ITC", {}).get("features_by_stage", {}).get("uat", [])]
    assert "BDEV-5" in keys_in_pmx
    assert "BDEV-5" not in keys_in_itc


from delivery_context import _blocking_consequences


def _add_raid_and_link(conn, raid_key, priority, blocks_key, blocks_status="UAT Testing"):
    conn.execute(
        "INSERT OR IGNORE INTO raid_hygiene_finding VALUES (?,?,?,?,?)",
        (raid_key, "Risk", priority, f"Situation for {raid_key}", f"Summary of {raid_key}")
    )
    conn.execute(
        "INSERT INTO issue_link VALUES (?,?,?,?)",
        (raid_key, "Blocks", "outward", blocks_key)
    )
    conn.execute(
        "INSERT OR IGNORE INTO issue_current VALUES (?,?,?,?,?,1,?)",
        (blocks_key, f"Feature blocked by {raid_key}", blocks_status,
         "Feature", "Alice", "{}")
    )
    conn.execute(
        "INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
        (blocks_key, "Nov26", blocks_status, "Feature", "feature")
    )
    conn.commit()


def _base_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT,
            issue_type TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_link (
            issue_key TEXT, link_type TEXT, link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, action_priority TEXT,
            description TEXT, summary TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    conn.commit()
    return conn


def test_blocking_consequences_returns_critical_raid():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R1", "Critical", "BDEV-F1")
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["raid_key"] == "BDEV-R1"
    assert result[0]["action_priority"] == "Critical"
    assert len(result[0]["blocks_features"]) == 1
    assert result[0]["blocks_features"][0]["key"] == "BDEV-F1"


def test_blocking_consequences_excludes_medium_priority():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R2", "Medium", "BDEV-F2")
    result = _blocking_consequences(conn, "November 2026")
    assert result == []


def test_blocking_consequences_excludes_done_features():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R3", "Critical", "BDEV-F3", blocks_status="Done")
    result = _blocking_consequences(conn, "November 2026")
    assert result == []


def test_blocking_consequences_includes_high_priority():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R4", "High", "BDEV-F4")
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["action_priority"] == "High"


def test_blocking_consequences_groups_multiple_blocked_features():
    conn = _base_conn()
    _add_raid_and_link(conn, "BDEV-R5", "Critical", "BDEV-F5a")
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-F5b','Feature B','UAT Testing','Feature','Bob',1,'{}')")
    conn.execute("INSERT INTO issue_fix_version VALUES ('BDEV-F5b','Nov26','UAT Testing','Feature','feature',1,'SW','BIOS')")
    conn.execute("INSERT INTO issue_link VALUES ('BDEV-R5','Blocks','outward','BDEV-F5b')")
    conn.commit()
    result = _blocking_consequences(conn, "November 2026")
    assert len(result) == 1
    assert len(result[0]["blocks_features"]) == 2


def test_blocking_consequences_empty_db():
    conn = _base_conn()
    result = _blocking_consequences(conn, "November 2026")
    assert result == []


from delivery_context import (
    _release_velocity, _defect_signals,
    _milestone_gates_for_release, _open_crs_for_release,
)


def _velocity_conn(rows: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT, jira_done_pct REAL, ipp_completion_pct REAL)")
    for row in rows:
        conn.execute("INSERT INTO qualification_history VALUES (?,?,?,?)", row)
    conn.commit()
    return conn


def test_release_velocity_computes_14d_delta():
    from datetime import date, timedelta
    today = date.today().isoformat()
    two_weeks_ago = (date.today() - timedelta(days=14)).isoformat()
    conn = _velocity_conn([
        (today, "November 2026", 60.0, 55.0),
        (two_weeks_ago, "November 2026", 50.0, 45.0),
    ])
    v = _release_velocity(conn, "November 2026")
    assert abs(v["completion_delta_14d"] - 10.0) < 0.01
    assert v["trajectory"] == "accelerating"


def test_release_velocity_stalling_on_small_delta():
    from datetime import date, timedelta
    today = date.today().isoformat()
    two_weeks_ago = (date.today() - timedelta(days=14)).isoformat()
    conn = _velocity_conn([
        (today, "November 2026", 50.5, 50.0),
        (two_weeks_ago, "November 2026", 50.0, 49.5),
    ])
    v = _release_velocity(conn, "November 2026")
    assert v["trajectory"] == "flat"


def test_release_velocity_no_history():
    conn = _velocity_conn([])
    v = _release_velocity(conn, "November 2026")
    assert v["completion_delta_14d"] is None
    assert v["trajectory"] == "unknown"


def _gate_conn(gates: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE ss_ipp_row_current (row_type TEXT, row_label TEXT, planned_finish TEXT, ipp_release TEXT, status TEXT)")
    for g in gates:
        conn.execute("INSERT INTO ss_ipp_row_current VALUES (?,?,?,?,?)", g)
    conn.commit()
    return conn


def test_milestone_gates_returns_upcoming_only():
    from datetime import date, timedelta
    future = (date.today() + timedelta(days=9)).isoformat()
    past = (date.today() - timedelta(days=5)).isoformat()
    conn = _gate_conn([
        ("milestone", "UAT Exit", future, "November 2026", "Not Started"),
        ("milestone", "Kickoff", past, "November 2026", "Complete"),
    ])
    result = _milestone_gates_for_release(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["name"] == "UAT Exit"
    assert result[0]["days_until"] >= 8


def test_milestone_gates_empty():
    conn = _gate_conn([])
    assert _milestone_gates_for_release(conn, "November 2026") == []


def _cr_conn(crs: list[tuple]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT,
            issue_type TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, client TEXT, account TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    for cr in crs:
        conn.execute("INSERT INTO issue_current VALUES (?,?,?,?,?,1,'{}')", cr[:5])
        conn.execute("INSERT INTO issue_fix_version VALUES (?,?,?,?,?,1,'SW','BIOS')",
                     (cr[0], "Nov26", cr[2], "Change Request", "cr"))
        conn.execute("INSERT INTO issue_history VALUES (?,?,'SW','BIOS')",
                     (cr[0], cr[5]))
    conn.commit()
    return conn


def test_open_crs_returns_open_only():
    conn = _cr_conn([
        ("BDEV-CR1", "Open CR", "Open", "Change Request", "Alice", "2026-01-01T00:00:00"),
        ("BDEV-CR2", "Done CR", "Done", "Change Request", "Bob", "2026-01-01T00:00:00"),
    ])
    result = _open_crs_for_release(conn, "November 2026")
    assert len(result) == 1
    assert result[0]["key"] == "BDEV-CR1"
    assert result[0]["age_days"] > 0


def test_open_crs_empty():
    conn = _cr_conn([])
    assert _open_crs_for_release(conn, "November 2026") == []


from delivery_context import build_delivery_context


def _full_conn() -> sqlite3.Connection:
    """Minimal DB with one feature in UAT for November 2026."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, summary TEXT, status TEXT, issue_type TEXT,
            assignee TEXT, active_flag INTEGER DEFAULT 1, extras_json TEXT,
            priority TEXT, client TEXT, account TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT, issue_type TEXT,
            route_bucket TEXT, canonical_release_flag INTEGER DEFAULT 1,
            client TEXT, account TEXT, status_class TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT);
        CREATE TABLE issue_link (
            issue_key TEXT, link_type TEXT, link_direction TEXT,
            target_issue_key_hint TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, action_priority TEXT,
            description TEXT, summary TEXT
        );
        CREATE TABLE qualification_history (
            run_date TEXT, ipp_release TEXT, jira_done_pct REAL,
            ipp_completion_pct REAL
        );
        CREATE TABLE ss_ipp_row_current (
            row_type TEXT, row_label TEXT, planned_finish TEXT,
            ipp_release TEXT, status TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, valid_to_utc TEXT,
            active_flag INTEGER DEFAULT 1, client TEXT, account TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'Nov26')")
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-1','Batch close','UAT Testing','Feature','Alice',1,'{\"components\":[\"PMX\"]}',NULL,'SW','BIOS')"
    )
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('BDEV-1','Nov26','UAT Testing','Feature','feature',1,'SW','BIOS','active')"
    )
    conn.commit()
    return conn


def test_build_delivery_context_returns_all_releases():
    conn = _full_conn()
    releases = ["November 2026", "Q4 Nov 2026"]
    result = build_delivery_context(conn, releases, releases)
    assert set(result.keys()) == {"November 2026", "Q4 Nov 2026"}


def test_build_delivery_context_has_required_keys():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    r = result["November 2026"]
    for key in ("stage_distribution", "active_stage", "velocity",
                "workstreams", "defect_signals", "milestone_gates", "open_crs"):
        assert key in r, f"Missing key: {key}"


def test_build_delivery_context_active_stage_derived():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    # BDEV-1 is in UAT Testing → stage should be uat
    assert result["November 2026"]["active_stage"] == "uat"


def test_build_delivery_context_workstreams_populated():
    conn = _full_conn()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    ws = result["November 2026"]["workstreams"]
    assert "PMX" in ws
    assert any(f["key"] == "BDEV-1" for f in ws["PMX"]["features_by_stage"]["uat"])


def test_build_delivery_context_graceful_on_missing_tables():
    """Must not raise even if optional tables are absent."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT)")
    conn.commit()
    result = build_delivery_context(conn, ["November 2026"], ["November 2026"])
    assert "November 2026" in result
