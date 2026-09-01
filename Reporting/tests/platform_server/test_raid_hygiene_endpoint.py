"""tests/platform_server/test_raid_hygiene_endpoint.py — tests for the RAID
Hygiene Console REST surface added to platform_server.py:

    GET  /api/raid-hygiene/summary
    GET  /api/raid-hygiene/findings
    GET  /api/raid-hygiene/trends
    GET  /api/raid-hygiene/package
    POST /api/raid-hygiene/decision

Coverage targets
----------------
TestSummaryEndpoint   — population/compliance/priority/overdue/stale/missing
                        counts, freshness surfaced (available + unavailable),
                        latest snapshot date, empty-db graceful degrade
TestFindingsEndpoint  — join w/ routing decision + cached POV, filters
TestTrendsEndpoint    — inflow/closures/reopened/newly-overdue/newly-stale/
                        cohort-movement across a multi-day snapshot series,
                        bounded recent series
TestPackageEndpoint   — grouped by queue then assignee, deterministic reason +
                        optional POV, excludes non-actionable routing statuses,
                        never sends anything
TestDecisionEndpoint  — validation (missing fields / invalid status), happy
                        path persistence, exception-reserved fields
TestCompatibility     — existing IPP hygiene endpoints (user-modified
                        platform_server.py surface) keep working unaffected
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

# Ensure Reporting/ is on sys.path so platform_server imports work
_REPORTING = Path(__file__).resolve().parent.parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

from fastapi.testclient import TestClient  # noqa: E402

import platform_server as ps  # noqa: E402

_CLIENT = "SW"
_ACCOUNT = "BIOS"
_MIGRATION_0014 = (_REPORTING / "shared" / "migrations" / "0014_raid_hygiene.sql").read_text(encoding="utf-8")
_MIGRATION_0006 = (_REPORTING / "shared" / "migrations" / "0006_ipp_hygiene.sql").read_text(encoding="utf-8")


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _get_client(root: Path) -> TestClient:
    return TestClient(ps.create_app(root), raise_server_exceptions=True)


def _db_path(root: Path) -> Path:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "reporting.db"


def _connect(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(_db_path(root)))


_FINDING_COLS = [
    "client", "account", "issue_key", "check_type", "theme", "severity", "queue",
    "cohort", "action_priority", "issue_type", "route_bucket", "status", "priority",
    "assignee", "summary", "created_at", "due_date", "age_business_days",
    "staleness_business_days", "last_meaningful_update_date", "overdue_flag",
    "overdue_business_days", "sla_breach", "response_sla_business_days",
    "response_due_date", "clean_compliance_eligible", "description",
    "first_detected_date", "last_seen_date", "pov_text", "pov_fingerprint",
    "pov_generated_at_utc",
]


def _finding(**overrides) -> dict:
    base = dict(
        client=_CLIENT, account=_ACCOUNT,
        issue_key="RAID-1", check_type="owner_action_item", theme="Action Queue",
        severity="HIGH", queue="owner_action", cohort="execution_dependency",
        action_priority="HIGH", issue_type="Risk", route_bucket="raid",
        status="In Progress", priority="P2 High", assignee="Jane Doe",
        summary="A risk that needs work",
        created_at="2026-08-01T00:00:00Z", due_date="2026-09-15",
        age_business_days=45, staleness_business_days=20,
        last_meaningful_update_date="2026-08-01",
        overdue_flag=0, overdue_business_days=None, sla_breach=0,
        response_sla_business_days=5, response_due_date="2026-09-05",
        clean_compliance_eligible=1,
        description="Cohort [execution_dependency] / Action Priority [HIGH] routes this item "
                    "to the owner_action queue.",
        first_detected_date="2026-08-20", last_seen_date="2026-08-31",
        pov_text=None, pov_fingerprint=None, pov_generated_at_utc=None,
    )
    base.update(overrides)
    return base


def _seed_raid_hygiene_schema(root: Path) -> None:
    conn = _connect(root)
    conn.executescript(_MIGRATION_0014)
    conn.commit()
    conn.close()


def _insert_finding(root: Path, **overrides) -> None:
    conn = _connect(root)
    row = _finding(**overrides)
    cols = ", ".join(_FINDING_COLS)
    qs = ", ".join("?" for _ in _FINDING_COLS)
    conn.execute(f"INSERT INTO raid_hygiene_finding ({cols}) VALUES ({qs})",
                 [row[c] for c in _FINDING_COLS])
    conn.commit()
    conn.close()


def _insert_decision(root: Path, issue_key: str, check_type: str, status: str) -> None:
    conn = _connect(root)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS raid_hygiene_routing_decision (
            id INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT NOT NULL, account TEXT NOT NULL,
            issue_key TEXT NOT NULL, check_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            queue TEXT, reviewed_by TEXT, reviewed_at_utc TEXT, notes TEXT,
            exception_reason TEXT, exception_reserved_by TEXT, exception_reserved_at_utc TEXT,
            exception_expires_date TEXT,
            UNIQUE(client, account, issue_key, check_type)
        );
        """
    )
    conn.execute(
        "INSERT INTO raid_hygiene_routing_decision (client, account, issue_key, check_type, status) "
        "VALUES (?, ?, ?, ?, ?)",
        (_CLIENT, _ACCOUNT, issue_key, check_type, status),
    )
    conn.commit()
    conn.close()


_SNAPSHOT_COLS = [
    "client", "account", "issue_key", "snapshot_date", "issue_type", "status", "priority",
    "assignee", "is_closed", "cohort", "queue", "action_priority", "severity",
    "created_at", "due_date", "age_business_days", "staleness_business_days",
    "last_meaningful_update_date", "overdue_flag", "overdue_business_days", "sla_breach",
    "response_sla_business_days", "response_due_date", "insufficient_history",
    "is_duplicate", "is_duplicate_physical_row", "clean_compliance_eligible",
]


def _snapshot(**overrides) -> dict:
    base = dict(
        client=_CLIENT, account=_ACCOUNT, issue_key="RAID-1", snapshot_date="2026-08-25",
        issue_type="Risk", status="In Progress", priority="P2 High", assignee="Jane Doe",
        is_closed=0, cohort="execution_dependency", queue="owner_action", action_priority="HIGH",
        severity="HIGH", created_at="2026-08-01T00:00:00Z", due_date="2026-09-15",
        age_business_days=20, staleness_business_days=5,
        last_meaningful_update_date="2026-08-20",
        overdue_flag=0, overdue_business_days=None, sla_breach=0,
        response_sla_business_days=5, response_due_date="2026-09-05",
        insufficient_history=0, is_duplicate=0, is_duplicate_physical_row=0,
        clean_compliance_eligible=1,
    )
    base.update(overrides)
    return base


def _insert_snapshot(root: Path, **overrides) -> None:
    conn = _connect(root)
    row = _snapshot(**overrides)
    cols = ", ".join(_SNAPSHOT_COLS)
    qs = ", ".join("?" for _ in _SNAPSHOT_COLS)
    conn.execute(
        f"INSERT OR REPLACE INTO raid_hygiene_item_snapshot ({cols}) VALUES ({qs})",
        [row[c] for c in _SNAPSHOT_COLS],
    )
    conn.commit()
    conn.close()


# ===========================================================================
# TestSummaryEndpoint
# ===========================================================================

class TestSummaryEndpoint:

    def test_summary_returns_zeros_on_empty_db(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/summary")
            assert resp.status_code == 200
            body = resp.json()
            assert body["active_population"] == 0
            assert body["action_priority_counts"] == {
                "CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "ROUTINE": 0,
            }
            assert body["overdue_count"] == 0
            assert body["latest_snapshot_date"] is None
            assert body["data_freshness"]["status"] == "unavailable"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_counts_action_priority_overdue_stale_and_missing_data(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item",
                             theme="Action Queue", action_priority="CRITICAL",
                             overdue_flag=1, staleness_business_days=30)
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item",
                             theme="Action Queue", action_priority="MEDIUM",
                             overdue_flag=0, staleness_business_days=5)
            _insert_finding(root, issue_key="RAID-2", check_type="missing_required_fields",
                             theme="Data Hygiene", action_priority="MEDIUM",
                             description="Missing required field(s): assignee.")
            _insert_snapshot(root, issue_key="RAID-1", is_closed=0, clean_compliance_eligible=1)
            _insert_snapshot(root, issue_key="RAID-2", is_closed=0, clean_compliance_eligible=0)

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/summary")
            assert resp.status_code == 200
            body = resp.json()

            assert body["action_priority_counts"]["CRITICAL"] == 1
            assert body["action_priority_counts"]["MEDIUM"] == 1
            assert body["overdue_count"] == 1
            assert body["stale_count"] == 1  # RAID-1 staleness 30 > 14
            assert body["missing_data_count"] == 1  # RAID-2 flagged missing_required_fields
            assert body["latest_snapshot_date"] == "2026-08-25"
            # snapshot-derived population: 2 active issues, 1 clean-eligible
            assert body["active_population"] == 2
            assert body["clean_eligible_count"] == 1
            # RAID-1 is eligible AND has no Data Hygiene finding -> compliant
            assert body["clean_compliant_count"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_summary_freshness_available_from_ingest_batch(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            cfg_dir = root / "JIRA" / "config" / "profiles"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "raid_hygiene_config_sw_bios.json").write_text(
                json.dumps({
                    "client": _CLIENT, "account": _ACCOUNT,
                    "business_calendar": {"weekend_days": [5, 6], "holidays": []},
                    "data_freshness": {"max_source_age_business_days": 1},
                }),
                encoding="utf-8",
            )
            conn = _connect(root)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ingest_batch (batch_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "run_ts_utc TEXT NOT NULL, client TEXT NOT NULL, account TEXT NOT NULL)"
            )
            from datetime import datetime, timezone
            today = datetime.now(timezone.utc).date().isoformat()
            conn.execute(
                "INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES (?, ?, ?)",
                (today, _CLIENT, _ACCOUNT),
            )
            conn.commit()
            conn.close()

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/summary")
            body = resp.json()
            assert body["data_freshness"]["status"] in ("current", "data_freshness_exception")
            assert body["data_freshness"]["last_ingest_at_utc"] == today
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# TestFindingsEndpoint
# ===========================================================================

class TestFindingsEndpoint:

    def test_findings_joins_routing_status_and_pov(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item",
                             pov_text="Why this matters: draft.", pov_fingerprint="abc123")
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/findings")
            assert resp.status_code == 200
            body = resp.json()
            assert len(body) == 1
            assert body[0]["issue_key"] == "RAID-1"
            assert body[0]["routing_status"] == "pending"  # no decision recorded yet
            assert body[0]["pov_text"] == "Why this matters: draft."
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_findings_filters_by_queue_assignee_cohort_action_priority(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item",
                            queue="owner_action", assignee="Jane Doe", cohort="execution_dependency",
                            action_priority="HIGH")
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item",
                            queue="pmo_remediation", assignee="PMO Team", cohort="new_intake",
                            action_priority="ROUTINE")
            client = _get_client(root)

            resp = client.get("/api/raid-hygiene/findings", params={"queue": "pmo_remediation"})
            assert [r["issue_key"] for r in resp.json()] == ["RAID-2"]

            resp = client.get("/api/raid-hygiene/findings", params={"assignee": "Jane Doe"})
            assert [r["issue_key"] for r in resp.json()] == ["RAID-1"]

            resp = client.get("/api/raid-hygiene/findings", params={"action_priority": "ROUTINE"})
            assert [r["issue_key"] for r in resp.json()] == ["RAID-2"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_findings_filters_by_routing_status(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item")
            _insert_decision(root, "RAID-2", "owner_action_item", "resolved")

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/findings", params={"status": "resolved"})
            assert [r["issue_key"] for r in resp.json()] == ["RAID-2"]

            resp = client.get("/api/raid-hygiene/findings", params={"status": "pending"})
            assert [r["issue_key"] for r in resp.json()] == ["RAID-1"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_findings_empty_db_returns_empty_list(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/findings")
            assert resp.status_code == 200
            assert resp.json() == []
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# TestTrendsEndpoint
# ===========================================================================

class TestTrendsEndpoint:

    def test_trends_derives_daily_transitions(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)

            # Day 1: RAID-1 active (not overdue, not stale), RAID-2 active
            _insert_snapshot(root, issue_key="RAID-1", snapshot_date="2026-08-24",
                              is_closed=0, cohort="new_intake", overdue_flag=0, staleness_business_days=5)
            _insert_snapshot(root, issue_key="RAID-2", snapshot_date="2026-08-24",
                              is_closed=0, cohort="execution_dependency", overdue_flag=0,
                              staleness_business_days=10)

            # Day 2: RAID-1 becomes overdue + newly stale + cohort moves; RAID-2 closes;
            # RAID-3 is new inflow.
            _insert_snapshot(root, issue_key="RAID-1", snapshot_date="2026-08-25",
                              is_closed=0, cohort="execution_dependency", overdue_flag=1,
                              staleness_business_days=15)
            _insert_snapshot(root, issue_key="RAID-2", snapshot_date="2026-08-25",
                              is_closed=1, cohort="execution_dependency", overdue_flag=0,
                              staleness_business_days=10)
            _insert_snapshot(root, issue_key="RAID-3", snapshot_date="2026-08-25",
                              is_closed=0, cohort="new_intake", overdue_flag=0, staleness_business_days=0)

            # Day 3: RAID-2 reopens.
            _insert_snapshot(root, issue_key="RAID-1", snapshot_date="2026-08-26",
                              is_closed=0, cohort="execution_dependency", overdue_flag=1,
                              staleness_business_days=16)
            _insert_snapshot(root, issue_key="RAID-2", snapshot_date="2026-08-26",
                              is_closed=0, cohort="execution_dependency", overdue_flag=0,
                              staleness_business_days=11)
            _insert_snapshot(root, issue_key="RAID-3", snapshot_date="2026-08-26",
                              is_closed=0, cohort="new_intake", overdue_flag=0, staleness_business_days=1)

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/trends")
            assert resp.status_code == 200
            body = resp.json()
            assert body["as_of"] == "2026-08-26"
            days = {d["date"]: d for d in body["days"]}

            day2 = days["2026-08-25"]
            assert day2["inflow"] == 1        # RAID-3
            assert day2["closures"] == 1       # RAID-2
            assert day2["reopened"] == 0
            assert day2["newly_overdue"] == 1  # RAID-1
            assert day2["newly_stale"] == 1    # RAID-1 (5 -> 15, > 14)
            assert day2["cohort_movement"] == 1  # RAID-1 new_intake -> execution_dependency
            assert day2["active_count"] == 2   # RAID-1, RAID-3 (RAID-2 closed)
            assert day2["net_backlog_change"] == 0  # 2 active day1 -> 2 active day2

            day3 = days["2026-08-26"]
            assert day3["reopened"] == 1  # RAID-2
            assert day3["active_count"] == 3
            assert day3["net_backlog_change"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_trends_bounded_to_days_param(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            dates = ["2026-08-2" + str(i) for i in range(0, 8)]  # 8 days
            for d in dates:
                _insert_snapshot(root, issue_key="RAID-1", snapshot_date=d, is_closed=0)
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/trends", params={"days": 3})
            body = resp.json()
            assert len(body["days"]) <= 3
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_trends_empty_db_returns_empty_series(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/trends")
            assert resp.status_code == 200
            assert resp.json() == {"as_of": None, "days": []}
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# TestPackageEndpoint
# ===========================================================================

class TestPackageEndpoint:

    def test_package_groups_by_queue_then_assignee_with_reason_and_pov(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item",
                            queue="owner_action", assignee="Jane Doe",
                            description="deterministic reason A",
                            pov_text="Why this matters: draft insight.")
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item",
                            queue="owner_action", assignee="John Smith",
                            description="deterministic reason B")
            _insert_finding(root, issue_key="RAID-3", check_type="owner_action_item",
                            queue="pmo_remediation", assignee="PMO Team",
                            description="deterministic reason C")

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/package")
            assert resp.status_code == 200
            body = resp.json()
            assert body["item_count"] == 3
            assert body["queue_count"] == 2

            by_queue = {g["queue"]: g for g in body["groups"]}
            owner_action = by_queue["owner_action"]
            assert owner_action["assignee_count"] == 2
            assignees = {a["assignee"]: a for a in owner_action["assignees"]}
            assert assignees["Jane Doe"]["items"][0]["reason"] == "deterministic reason A"
            assert assignees["Jane Doe"]["items"][0]["pov_text"] == "Why this matters: draft insight."
            assert assignees["John Smith"]["items"][0]["pov_text"] is None

            assert "RAID Hygiene Package" in body["package_text"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_package_excludes_non_actionable_routing_statuses(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item")
            _insert_finding(root, issue_key="RAID-3", check_type="owner_action_item")
            _insert_decision(root, "RAID-2", "owner_action_item", "exception_reserved")
            _insert_decision(root, "RAID-3", "owner_action_item", "resolved")

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/package")
            body = resp.json()
            all_issue_keys = [
                item["issue_key"]
                for g in body["groups"] for a in g["assignees"] for item in a["items"]
            ]
            assert all_issue_keys == ["RAID-1"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_package_filters_by_queue(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item", queue="owner_action")
            _insert_finding(root, issue_key="RAID-2", check_type="owner_action_item", queue="pmo_remediation")

            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/package", params={"queue": "pmo_remediation"})
            body = resp.json()
            assert body["item_count"] == 1
            assert body["groups"][0]["queue"] == "pmo_remediation"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_package_response_has_no_send_side_effect_fields(self):
        """The package endpoint must only ever assemble copy-ready text —
        there is no 'sent'/'sent_at' field anywhere in its response, and it
        must not require or accept any send-target parameter."""
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            client = _get_client(root)
            resp = client.get("/api/raid-hygiene/package")
            body = resp.json()
            assert "sent" not in body
            assert "sent_at" not in body
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# TestDecisionEndpoint
# ===========================================================================

class TestDecisionEndpoint:

    def test_decision_missing_fields_returns_400(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.post("/api/raid-hygiene/decision", json={"issue_key": "RAID-1"})
            assert resp.status_code == 400
            assert resp.json()["ok"] is False
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_decision_invalid_status_returns_400(self):
        root = _make_root()
        try:
            client = _get_client(root)
            resp = client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item", "status": "bogus_status",
            })
            assert resp.status_code == 400
            body = resp.json()
            assert body["ok"] is False
            assert "Invalid status" in body["error"]
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_decision_happy_path_persists_and_is_reflected_in_findings(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            client = _get_client(root)

            resp = client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item",
                "status": "acknowledged", "reviewed_by": "Alex PM", "notes": "Looks right.",
            })
            assert resp.status_code == 200
            assert resp.json()["ok"] is True

            resp = client.get("/api/raid-hygiene/findings")
            body = resp.json()
            assert body[0]["routing_status"] == "acknowledged"
            assert body[0]["reviewed_by"] == "Alex PM"
            assert body[0]["notes"] == "Looks right."
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_decision_persists_exception_reserved_fields(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            client = _get_client(root)

            resp = client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item",
                "status": "exception_reserved",
                "exception_reason": "Known issue, vendor fix due next sprint.",
                "exception_reserved_by": "Alex PM",
                "exception_expires_date": "2026-09-30",
            })
            assert resp.status_code == 200
            assert resp.json()["ok"] is True

            resp = client.get("/api/raid-hygiene/findings")
            body = resp.json()
            assert body[0]["routing_status"] == "exception_reserved"
            assert body[0]["exception_reason"] == "Known issue, vendor fix due next sprint."
            assert body[0]["exception_reserved_by"] == "Alex PM"
            assert body[0]["exception_reserved_at_utc"] is not None
            assert body[0]["exception_expires_date"] == "2026-09-30"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_decision_upsert_updates_existing_row_not_duplicate(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")
            client = _get_client(root)

            client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item", "status": "acknowledged",
            })
            client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item", "status": "routed",
            })

            conn = _connect(root)
            count = conn.execute("SELECT COUNT(*) FROM raid_hygiene_routing_decision").fetchone()[0]
            status = conn.execute("SELECT status FROM raid_hygiene_routing_decision").fetchone()[0]
            conn.close()
            assert count == 1
            assert status == "routed"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_decision_never_writes_to_finding_table(self):
        """Decisions are a separate human-review layer — persisting one must
        never mutate the deterministic raid_hygiene_finding row itself."""
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item",
                             description="original deterministic reason")
            client = _get_client(root)
            client.post("/api/raid-hygiene/decision", json={
                "issue_key": "RAID-1", "check_type": "owner_action_item", "status": "routed",
            })
            conn = _connect(root)
            description = conn.execute(
                "SELECT description FROM raid_hygiene_finding WHERE issue_key = 'RAID-1'"
            ).fetchone()[0]
            conn.close()
            assert description == "original deterministic reason"
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# TestCompatibility — existing (user-modified) IPP hygiene surface unaffected
# ===========================================================================

class TestCompatibility:

    def test_existing_ipp_hygiene_summary_endpoint_still_works(self):
        """Adding the RAID Hygiene Console must not disturb the existing OPS-1
        IPP Hygiene Console endpoints in the same platform_server.py file."""
        root = _make_root()
        try:
            conn = _connect(root)
            conn.executescript(_MIGRATION_0006)
            conn.execute(
                """
                INSERT INTO ipp_hygiene_finding
                    (client, account, row_id, check_type, theme, severity, description,
                     first_detected_date, last_seen_date)
                VALUES ('sw_bios', 'bios_ipp', 'row-1', 'missing_owner', 'Ownership', 'HIGH',
                        'Missing owner', '2026-08-01', '2026-08-31')
                """
            )
            conn.commit()
            conn.close()

            client = _get_client(root)
            resp = client.get("/api/hygiene/summary")
            assert resp.status_code == 200
            assert resp.json()["total_open"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_ipp_and_raid_hygiene_endpoints_coexist_in_same_app(self):
        root = _make_root()
        try:
            _seed_raid_hygiene_schema(root)
            _insert_finding(root, issue_key="RAID-1", check_type="owner_action_item")

            conn = _connect(root)
            conn.executescript(_MIGRATION_0006)
            conn.commit()
            conn.close()

            client = _get_client(root)
            resp_ipp = client.get("/api/hygiene/summary")
            resp_raid = client.get("/api/raid-hygiene/summary")
            assert resp_ipp.status_code == 200
            assert resp_raid.status_code == 200
            assert resp_raid.json()["active_population"] == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_platform_server_module_still_imports_and_creates_app(self):
        """Sanity check that the surgical additions kept the module importable
        and create_app() constructible without error — guards against the
        edit silently breaking existing user modifications elsewhere in the
        (much larger) platform_server.py file."""
        root = _make_root()
        try:
            app = ps.create_app(root)
            assert app is not None
        finally:
            shutil.rmtree(root, ignore_errors=True)
