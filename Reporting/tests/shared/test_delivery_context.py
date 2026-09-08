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
