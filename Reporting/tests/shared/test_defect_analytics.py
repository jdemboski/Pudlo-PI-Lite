import sqlite3
import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2] / "shared" / "scripts"))
import defect_analytics as da


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT, client TEXT, account TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, fix_version_name TEXT, status TEXT, status_class TEXT,
            route_bucket TEXT, is_multi_release INTEGER, priority TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE issue_current (
            issue_key TEXT, priority TEXT, status TEXT, summary TEXT,
            assignee TEXT, resolved_at TEXT, extras_json TEXT,
            active_flag INTEGER, client TEXT, account TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, valid_from_utc TEXT, valid_to_utc TEXT,
            active_flag INTEGER, payload_json TEXT, client TEXT, account TEXT
        );
        INSERT INTO release_mapping VALUES ('Nov 2026', '2026.November', 'SW', 'BIOS');
        INSERT INTO issue_fix_version VALUES
            ('BDEV-100','2026.November','Open','active','defect',0,'Critical','SW','BIOS'),
            ('BDEV-101','2026.November','Open','backlog','defect',0,'Medium','SW','BIOS'),
            ('BDEV-102','2026.November','Done','resolved','defect',1,'High','SW','BIOS');
        INSERT INTO issue_current VALUES
            ('BDEV-100','Critical','In Progress','Login broken','Alice',NULL,
             '{"jira_field::Environments":"UAT","jira_field::Component/s":["Auth"]}',1,'SW','BIOS'),
            ('BDEV-101','Medium','Backlog','UI glitch','Bob',NULL,
             '{"jira_field::Environments":"SIT","jira_field::Component/s":["UI"]}',1,'SW','BIOS'),
            ('BDEV-102','High','Done','Crash on save','Alice','2026-09-01T10:00:00Z',
             '{"jira_field::Environments":"Prod","jira_field::Component/s":["Core"]}',1,'SW','BIOS');
        INSERT INTO issue_history VALUES
            ('BDEV-100','2026-08-20T00:00:00Z',NULL,1,'{}','SW','BIOS'),
            ('BDEV-101','2026-08-25T00:00:00Z',NULL,1,'{}','SW','BIOS'),
            ('BDEV-102','2026-08-15T00:00:00Z','2026-09-01T10:00:00Z',0,'{}','SW','BIOS');
    """)
    return conn


def test_get_release_defects_returns_all(db):
    defects = da.get_release_defects(db, "Nov 2026")
    assert len(defects) == 3


def test_get_release_defects_open_only(db):
    defects = da.get_release_defects(db, "Nov 2026", include_closed=False)
    assert len(defects) == 2
    assert all(d["status_class"] in ("active", "backlog") for d in defects)


def test_get_release_defects_phase_normalized(db):
    defects = da.get_release_defects(db, "Nov 2026")
    phases = {d["issue_key"]: d["phase"] for d in defects}
    assert phases["BDEV-100"] == "UAT"
    assert phases["BDEV-101"] == "SIT"
    assert phases["BDEV-102"] == "Prod"


def test_get_release_defects_product_group(db):
    defects = da.get_release_defects(db, "Nov 2026")
    groups = {d["issue_key"]: d["product_group"] for d in defects}
    assert groups["BDEV-100"] == "Auth"
    assert groups["BDEV-101"] == "UI"


def test_get_release_defects_is_new_flag(db):
    defects = da.get_release_defects(db, "Nov 2026")
    # BDEV-100 created 2026-08-20, more than 7 days ago → not new
    bdev100 = next(d for d in defects if d["issue_key"] == "BDEV-100")
    assert bdev100["is_new"] is False


def test_get_release_defects_wrong_release(db):
    defects = da.get_release_defects(db, "Nonexistent Release")
    assert defects == []


def test_get_defect_distributions_keys(db):
    defects = da.get_release_defects(db, "Nov 2026")
    dist = da.get_defect_distributions(defects)
    assert "by_priority" in dist
    assert "by_phase" in dist
    assert "by_product_group" in dist
    assert "by_status_class" in dist


def test_get_defect_distributions_counts(db):
    defects = da.get_release_defects(db, "Nov 2026")
    dist = da.get_defect_distributions(defects)
    priority_labels = [e["label"] for e in dist["by_priority"]]
    assert "Critical" in priority_labels


def test_get_defect_distributions_empty():
    dist = da.get_defect_distributions([])
    assert dist["by_priority"] == []


def test_get_extended_summary_totals(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["total"] == 3
    assert s["open"] == 2
    assert s["critical_open"] == 1


def test_get_extended_summary_by_phase(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["by_phase"]["UAT"] == 1
    assert s["by_phase"]["SIT"] == 1


def test_get_extended_summary_multi_release(db):
    defects = da.get_release_defects(db, "Nov 2026")
    s = da.get_extended_summary(defects)
    assert s["multi_release"] == 1  # BDEV-102 has is_multi_release=1


def test_get_defect_timeline_returns_days(db):
    defects = da.get_release_defects(db, "Nov 2026")
    timeline = da.get_defect_timeline(defects, days=30)
    assert len(timeline) == 30
    assert all("date" in t and "new_count" in t and "open_total" in t for t in timeline)


def test_get_defect_timeline_open_total_nonnegative(db):
    defects = da.get_release_defects(db, "Nov 2026")
    timeline = da.get_defect_timeline(defects, days=30)
    assert all(t["open_total"] >= 0 for t in timeline)


def test_get_defect_forecast_declining():
    # Simulate a declining burn-down
    timeline = [
        {"date": f"2026-08-{10+i:02d}", "new_count": 0, "closed_count": 1,
         "reopened_count": 0, "open_total": max(0, 30 - i)}
        for i in range(30)
    ]
    forecast = da.get_defect_forecast(timeline)
    assert forecast["slope"] < 0
    assert forecast["projected_close_date"] is not None


def test_get_defect_forecast_flat_returns_none():
    timeline = [
        {"date": f"2026-08-{10+i:02d}", "new_count": 0, "closed_count": 0,
         "reopened_count": 0, "open_total": 20}
        for i in range(30)
    ]
    forecast = da.get_defect_forecast(timeline)
    assert forecast["projected_close_date"] is None


def test_get_defect_density_returns_keys(db):
    density = da.get_defect_density(db, "Nov 2026")
    assert "open_defects" in density
    assert "active_features" in density
    assert "density_ratio" in density
    assert "signal" in density


def test_get_feature_impact_no_table(db):
    # issue_link table doesn't exist in fixture → should return []
    impact = da.get_feature_impact(db, [{"issue_key": "BDEV-100", "status_class": "active"}])
    assert impact == []


def test_get_feature_impact_with_table(db):
    db.executescript("""
        CREATE TABLE issue_link (
            source_key TEXT, target_key TEXT, link_type TEXT, client TEXT, account TEXT
        );
        INSERT INTO issue_current VALUES
            ('FEAT-1','',  'In Progress','Feature Alpha','Alice',NULL,'{}',1,'SW','BIOS');
        INSERT INTO issue_link VALUES ('BDEV-100','FEAT-1','blocks','SW','BIOS');
    """)
    defects = [{"issue_key": "BDEV-100", "status_class": "active"}]
    impact = da.get_feature_impact(db, defects)
    assert len(impact) == 1
    assert impact[0]["feature_key"] == "FEAT-1"
    assert impact[0]["blocking_defect_count"] == 1
