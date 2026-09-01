"""tests/test_raid_hygiene.py — tests for JIRA/scripts/raid_hygiene.py

Coverage targets
----------------
TestConfig                       — default_config_path / load_config
TestHelpers                       — _blank / _normalize_set
TestLoaders                       — load_issues / load_issue_changes
TestLoadCanonicalFields            — created_at/description from issue_history,
                                      duplicate physical row detection
TestComputeDataFreshness           — ingest_batch-based freshness signal,
                                      explicit "unavailable" limitation
TestExtrasAndAliases              — parse_extras / get_aliased_field
TestComputeMeaningfulUpdate        — insufficient history vs meaningful vs non-meaningful,
                                      normalize_name applied to both sides before intersecting
TestClassifyCohort                 — status_cohorts mapping, unmapped fallback
TestComputeActionPriority          — every Critical/High/Medium/Routine trigger
TestGetResponseSlaDays             — SLA sourced from Action Priority, never Jira priority
TestClassifyQueue                  — decision_review -> decision_required, pmo gating on
                                      Medium-only field gaps, sla-breach escalation
TestIsClosedStatus                 — Approved/Done closed, others not, resolved_at ignored
TestFindDuplicates                 — grouping, blank-summary exclusion, singletons
TestProcessIssues                  — end-to-end per-issue scenarios (cohort, action
                                      priority, overdue, clean-compliance, snapshots of
                                      closed issues, duplicate physical rows, ...)
TestUpsertAndPrune                 — upsert/prune/load_open_findings against sqlite
TestUpsertSnapshots                — idempotent same-day upsert, closed-issue rows
TestBuildQueueSummary              — grouping/severity mix/assignees
TestRun                            — run() end-to-end against a temp Reporting/ tree
TestMain                           — main() CLI exit codes
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import date
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loading — conftest.py already puts shared/scripts and JIRA/scripts on
# sys.path, so both modules under test are directly importable by name.
# ---------------------------------------------------------------------------

import business_calendar as _bcal  # noqa: E402
import raid_hygiene as _rh  # noqa: E402

_REPO_ROOT = Path(__file__).parent.parent


# ---------------------------------------------------------------------------
# Shared fixtures / builders
# ---------------------------------------------------------------------------

_ISSUE_CURRENT_DDL = """
CREATE TABLE issue_current (
    client TEXT NOT NULL, account TEXT NOT NULL, issue_key TEXT NOT NULL,
    issue_id TEXT, issue_type TEXT, status TEXT, summary TEXT, project_key TEXT,
    priority TEXT, assignee TEXT, reporter TEXT, updated_at TEXT, due_date TEXT,
    resolved_at TEXT, route_bucket TEXT, active_flag INTEGER NOT NULL,
    row_hash TEXT NOT NULL, extras_json TEXT NOT NULL,
    last_seen_batch_id INTEGER NOT NULL, current_version_id INTEGER,
    PRIMARY KEY(client, account, issue_key)
);
CREATE TABLE issue_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT NOT NULL,
    account TEXT NOT NULL, issue_key TEXT NOT NULL, batch_id INTEGER NOT NULL,
    valid_from_utc TEXT NOT NULL, valid_to_utc TEXT, is_current INTEGER NOT NULL,
    active_flag INTEGER NOT NULL, row_hash TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE TABLE issue_change (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT NOT NULL,
    account TEXT NOT NULL, issue_key TEXT NOT NULL, batch_id INTEGER NOT NULL,
    changed_at_utc TEXT NOT NULL, change_type TEXT NOT NULL,
    changed_fields_json TEXT NOT NULL, from_hash TEXT, to_hash TEXT
);
CREATE TABLE ingest_batch (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT, run_ts_utc TEXT NOT NULL,
    client TEXT NOT NULL, account TEXT NOT NULL
);
"""


def _config(**overrides) -> dict:
    base = {
        "client": "sw_bios",
        "account": "raid_test",
        "business_calendar": {"weekend_days": [5, 6], "holidays": []},
        "closed_statuses": ["Approved", "Done"],
        "status_cohorts": {
            "new_intake":            ["New", "Open"],
            "decision_review":       ["Review"],
            "execution_dependency":  ["In Progress", "Assessment", "Escalated"],
            "monitor_mitigate":      ["Monitoring", "Mitigation"],
        },
        "aged_new_intake_age_business_days": 90,
        "queue_rules": {
            "decision_review_queue": "decision_required",
            "owner_action_queue": "owner_action",
            "pmo_remediation_queue": "pmo_remediation",
            "pmo_remediable_fields": ["assignee", "due_date", "description", "product_line"],
            "escalate_to_pmo_on_sla_breach": True,
        },
        "meaningful_update_fields": [
            "status", "priority", "assignee", "due_date", "resolved_at",
            "summary", "description", "extras",
        ],
        "required_fields": {
            "all": ["issue_key", "issue_type", "status", "summary"],
            "by_queue": {
                "owner_action": ["mitigation_plan"],
                "pmo_remediation": ["escalation_path"],
            },
        },
        "custom_field_aliases": {
            "mitigation_plan": "Custom field (Mitigation Plan)",
            "escalation_path": "Custom field (Escalation Path)",
            "product_line": "Custom field (Product Line)",
        },
        "action_priority": {
            "critical": {"age_over_business_days": 365, "decision_review_age_over_business_days": 180},
            "high": {"age_over_business_days": 90, "staleness_over_business_days": 30},
            "medium": {"staleness_over_business_days": 14,
                       "missing_fields": ["assignee", "due_date", "description", "product_line"]},
            "response_sla_business_days": {"CRITICAL": 2, "HIGH": 5, "MEDIUM": 10, "ROUTINE": 15},
        },
        "data_freshness": {"max_source_age_business_days": 1},
        "duplicate_scope_fields": ["route_bucket", "issue_type", "summary"],
        "outputs": {
            "findings_csv_basename": "raid_hygiene_findings",
            "queue_summary_csv_basename": "raid_hygiene_queue_summary",
        },
    }
    base.update(overrides)
    return base


def _issue(**overrides) -> dict:
    base = {
        "issue_key": "RAID-1", "issue_type": "Risk", "status": "In Progress",
        "summary": "A risk that needs work", "priority": "P2 High",
        "assignee": "Jane Doe", "updated_at": "2026-08-28T00:00:00Z",
        "due_date": "2026-09-15", "resolved_at": None, "route_bucket": "raid",
        "extras_json": json.dumps({
            "Custom field (Mitigation Plan)": "Do the thing",
            "Custom field (Product Line)": "Widgets",
        }),
    }
    base.update(overrides)
    return base


def _canon(**overrides) -> dict:
    base = {"created_at": "2026-08-24T00:00:00Z", "description": "Detailed description text"}
    base.update(overrides)
    return base


def _change(changed_at_utc, change_type="UPDATE", fields=("status",)):
    return (changed_at_utc, change_type, frozenset(fields))


_AS_OF = date(2026, 8, 31)  # Monday
_CAL = _bcal.BusinessCalendar(weekend_days=frozenset({5, 6}))


def _bd_before(n: int) -> str:
    """ISO datetime string for the date *n* business days before _AS_OF."""
    return f"{_CAL.add_business_days(_AS_OF, -n).isoformat()}T00:00:00Z"


# ===========================================================================
# TestConfig
# ===========================================================================

class TestConfig:

    def test_default_config_path_shape(self):
        p = _rh.default_config_path("/some/root")
        assert p.endswith(os.path.join("config", "profiles", "raid_hygiene_config_sw_bios.json"))

    def test_load_config_missing_file_raises(self, tmp_path):
        with pytest.raises(RuntimeError):
            _rh.load_config(str(tmp_path / "does_not_exist.json"))

    def test_load_config_reads_real_profile(self):
        real_config_path = (
            _REPO_ROOT / "JIRA" / "config" / "profiles" / "raid_hygiene_config_sw_bios.json"
        )
        cfg = _rh.load_config(str(real_config_path))
        assert cfg["closed_statuses"] == ["Approved", "Done"]
        assert "status_cohorts" in cfg
        assert "queue_rules" in cfg
        assert "action_priority" in cfg
        assert "data_freshness" in cfg
        assert "custom_field_aliases" in cfg
        assert cfg["custom_field_aliases"]["product_line"]

    def test_real_profile_action_priority_defaults_match_spec(self):
        real_config_path = (
            _REPO_ROOT / "JIRA" / "config" / "profiles" / "raid_hygiene_config_sw_bios.json"
        )
        cfg = _rh.load_config(str(real_config_path))
        ap = cfg["action_priority"]
        assert ap["critical"]["age_over_business_days"] == 365
        assert ap["critical"]["decision_review_age_over_business_days"] == 180
        assert ap["high"]["age_over_business_days"] == 90
        assert ap["high"]["staleness_over_business_days"] == 30
        assert ap["medium"]["staleness_over_business_days"] == 14
        assert ap["response_sla_business_days"] == {
            "CRITICAL": 2, "HIGH": 5, "MEDIUM": 10, "ROUTINE": 15,
        }


# ===========================================================================
# TestHelpers
# ===========================================================================

class TestHelpers:

    def test_blank_none(self):
        assert _rh._blank(None) is True

    def test_blank_empty_string(self):
        assert _rh._blank("") is True

    def test_blank_whitespace(self):
        assert _rh._blank("   ") is True

    def test_blank_value_present(self):
        assert _rh._blank("x") is False

    def test_normalize_set(self):
        assert _rh._normalize_set(["Approved", "Done"]) == frozenset({"approved", "done"})

    def test_normalize_set_empty(self):
        assert _rh._normalize_set(None) == frozenset()

    def test_normalize_set_collapses_underscores_and_case(self):
        # normalize_name replaces underscores with spaces and lowercases —
        # required so config field names and ingested field labels compare
        # equal regardless of casing/underscore drift.
        assert _rh._normalize_set(["Due_Date"]) == _rh._normalize_set(["due date"])


# ===========================================================================
# TestLoaders
# ===========================================================================

class TestLoaders:

    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(_ISSUE_CURRENT_DDL)
        return conn

    def test_load_issues_filters_by_route_bucket(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_current (client, account, issue_key, issue_type, status, "
            "summary, priority, assignee, updated_at, due_date, resolved_at, route_bucket, "
            "active_flag, row_hash, extras_json, last_seen_batch_id) VALUES "
            "('c','a','RAID-1','Risk','New','S','P2','Jane','2026-08-01',NULL,NULL,'raid',1,'h','{}',1)"
        )
        conn.execute(
            "INSERT INTO issue_current (client, account, issue_key, issue_type, status, "
            "summary, priority, assignee, updated_at, due_date, resolved_at, route_bucket, "
            "active_flag, row_hash, extras_json, last_seen_batch_id) VALUES "
            "('c','a','CHG-1','Change','New','S','P2','Jane','2026-08-01',NULL,NULL,'change',1,'h','{}',1)"
        )
        conn.commit()
        rows = _rh.load_issues(conn, "c", "a")
        assert len(rows) == 1
        assert rows[0]["issue_key"] == "RAID-1"
        conn.close()

    def test_load_issues_scoped_by_client_account(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_current (client, account, issue_key, route_bucket, "
            "active_flag, row_hash, extras_json, last_seen_batch_id) VALUES "
            "('other','acct','RAID-9','raid',1,'h','{}',1)"
        )
        conn.commit()
        assert _rh.load_issues(conn, "c", "a") == []
        conn.close()

    def test_load_issue_changes_groups_by_issue_key(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_change (client, account, issue_key, batch_id, changed_at_utc, "
            "change_type, changed_fields_json) VALUES "
            "('c','a','RAID-1',1,'2026-08-20T00:00:00Z','UPDATE','[\"status\"]')"
        )
        conn.execute(
            "INSERT INTO issue_change (client, account, issue_key, batch_id, changed_at_utc, "
            "change_type, changed_fields_json) VALUES "
            "('c','a','RAID-1',1,'2026-08-25T00:00:00Z','UPDATE','[\"extras\"]')"
        )
        conn.commit()
        out = _rh.load_issue_changes(conn, "c", "a")
        assert len(out["RAID-1"]) == 2
        assert out["RAID-1"][0][2] == frozenset({"status"})
        conn.close()

    def test_load_issue_changes_malformed_json_becomes_empty_set(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_change (client, account, issue_key, batch_id, changed_at_utc, "
            "change_type, changed_fields_json) VALUES "
            "('c','a','RAID-1',1,'2026-08-20T00:00:00Z','UPDATE','not-json')"
        )
        conn.commit()
        out = _rh.load_issue_changes(conn, "c", "a")
        assert out["RAID-1"][0][2] == frozenset()
        conn.close()


# ===========================================================================
# TestLoadCanonicalFields
# ===========================================================================

class TestLoadCanonicalFields:

    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(_ISSUE_CURRENT_DDL)
        return conn

    def _insert_history(self, conn, issue_key, valid_from_utc, is_current=1, payload=None):
        conn.execute(
            "INSERT INTO issue_history (client, account, issue_key, batch_id, valid_from_utc, "
            "is_current, active_flag, row_hash, payload_json) VALUES "
            "('c','a',?,1,?,?,1,'h',?)",
            (issue_key, valid_from_utc, is_current, json.dumps(payload or {})),
        )

    def test_loads_created_at_and_description_from_current_history_row(self):
        conn = self._conn()
        self._insert_history(conn, "RAID-1", "2026-08-24T00:00:00Z",
                              payload={"created_at": "2026-08-01T00:00:00Z", "description": "Desc text"})
        conn.commit()
        by_key, dup_keys = _rh.load_canonical_fields(conn, "c", "a")
        assert by_key["RAID-1"] == {"created_at": "2026-08-01T00:00:00Z", "description": "Desc text"}
        assert dup_keys == frozenset()
        conn.close()

    def test_ignores_non_current_history_rows(self):
        conn = self._conn()
        self._insert_history(conn, "RAID-1", "2026-08-01T00:00:00Z", is_current=0,
                              payload={"created_at": "stale", "description": "stale desc"})
        conn.commit()
        by_key, _ = _rh.load_canonical_fields(conn, "c", "a")
        assert by_key == {}
        conn.close()

    def test_no_history_rows_returns_empty(self):
        conn = self._conn()
        conn.commit()
        by_key, dup_keys = _rh.load_canonical_fields(conn, "c", "a")
        assert by_key == {}
        assert dup_keys == frozenset()
        conn.close()

    def test_malformed_payload_json_becomes_empty_fields(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_history (client, account, issue_key, batch_id, valid_from_utc, "
            "is_current, active_flag, row_hash, payload_json) VALUES "
            "('c','a','RAID-1',1,'2026-08-24T00:00:00Z',1,1,'h','not-json')"
        )
        conn.commit()
        by_key, _ = _rh.load_canonical_fields(conn, "c", "a")
        assert by_key["RAID-1"] == {"created_at": None, "description": None}
        conn.close()

    def test_duplicate_current_rows_flagged_and_resolved_deterministically(self):
        conn = self._conn()
        # Two is_current=1 rows for the same issue_key — a data-integrity bug.
        self._insert_history(conn, "RAID-1", "2026-08-01T00:00:00Z",
                              payload={"created_at": "2026-08-01T00:00:00Z", "description": "Older duplicate"})
        self._insert_history(conn, "RAID-1", "2026-08-20T00:00:00Z",
                              payload={"created_at": "2026-08-20T00:00:00Z", "description": "Newer duplicate"})
        conn.commit()
        by_key, dup_keys = _rh.load_canonical_fields(conn, "c", "a")
        assert dup_keys == frozenset({"RAID-1"})
        # Deterministic: the highest version_id (inserted last, ordered ASC) wins.
        assert by_key["RAID-1"]["description"] == "Newer duplicate"
        conn.close()

    def test_non_dict_payload_becomes_empty_fields(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO issue_history (client, account, issue_key, batch_id, valid_from_utc, "
            "is_current, active_flag, row_hash, payload_json) VALUES "
            "('c','a','RAID-1',1,'2026-08-24T00:00:00Z',1,1,'h','[1,2,3]')"
        )
        conn.commit()
        by_key, _ = _rh.load_canonical_fields(conn, "c", "a")
        assert by_key["RAID-1"] == {"created_at": None, "description": None}
        conn.close()


# ===========================================================================
# TestComputeDataFreshness
# ===========================================================================

class TestComputeDataFreshness:

    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(_ISSUE_CURRENT_DDL)
        return conn

    def test_missing_table_returns_unavailable_with_limitation(self):
        conn = sqlite3.connect(":memory:")  # no ingest_batch table at all
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["status"] == "unavailable"
        assert result["limitation"]
        conn.close()

    def test_no_rows_for_client_account_returns_unavailable(self):
        conn = self._conn()
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('2026-08-30T00:00:00Z','other','acct')")
        conn.commit()
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["status"] == "unavailable"
        assert "no ingest_batch rows" in result["limitation"].lower()
        conn.close()

    def test_unparseable_timestamp_returns_unavailable(self):
        conn = self._conn()
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('not-a-date','c','a')")
        conn.commit()
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["status"] == "unavailable"
        assert result["limitation"]
        conn.close()

    def test_within_max_business_days_is_current(self):
        conn = self._conn()
        # As-of is Monday 2026-08-31; Friday 2026-08-28 is 1 business day prior.
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('2026-08-28T00:00:00Z','c','a')")
        conn.commit()
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["status"] == "current"
        assert result["age_business_days"] == 1
        assert result["limitation"] is None
        conn.close()

    def test_beyond_max_business_days_is_exception(self):
        conn = self._conn()
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('2026-08-24T00:00:00Z','c','a')")
        conn.commit()
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["status"] == "data_freshness_exception"
        assert result["age_business_days"] > 1
        conn.close()

    def test_uses_max_run_ts_across_multiple_batches(self):
        conn = self._conn()
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('2026-08-01T00:00:00Z','c','a')")
        conn.execute("INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES ('2026-08-30T00:00:00Z','c','a')")
        conn.commit()
        result = _rh.compute_data_freshness(conn, "c", "a", _CAL, _AS_OF, 1)
        assert result["last_ingest_at_utc"] == "2026-08-30T00:00:00Z"
        conn.close()


# ===========================================================================
# TestExtrasAndAliases
# ===========================================================================

class TestExtrasAndAliases:

    def test_parse_extras_valid_json(self):
        assert _rh.parse_extras('{"a": "b"}') == {"a": "b"}

    def test_parse_extras_none_returns_empty(self):
        assert _rh.parse_extras(None) == {}

    def test_parse_extras_malformed_returns_empty(self):
        assert _rh.parse_extras("not-json") == {}

    def test_parse_extras_non_dict_returns_empty(self):
        assert _rh.parse_extras("[1,2,3]") == {}

    def test_get_aliased_field_exact_header_match(self):
        extras = {"Custom field (Mitigation Plan)": "Plan text"}
        aliases = {"mitigation_plan": "Custom field (Mitigation Plan)"}
        assert _rh.get_aliased_field(extras, "mitigation_plan", aliases) == "Plan text"

    def test_get_aliased_field_normalized_fallback(self):
        extras = {"custom field (mitigation plan)": "Plan text"}
        aliases = {"mitigation_plan": "Custom field (Mitigation Plan)"}
        assert _rh.get_aliased_field(extras, "mitigation_plan", aliases) == "Plan text"

    def test_get_aliased_field_missing_returns_blank(self):
        assert _rh.get_aliased_field({}, "mitigation_plan", {"mitigation_plan": "X"}) == ""


# ===========================================================================
# TestComputeMeaningfulUpdate
# ===========================================================================

class TestComputeMeaningfulUpdate:

    _fields = _rh._normalize_set(["status", "priority", "extras", "due_date"])

    def test_no_update_rows_is_insufficient_history(self):
        insufficient, last_at = _rh.compute_meaningful_update([], self._fields)
        assert insufficient is True
        assert last_at is None

    def test_only_create_rows_is_insufficient_history(self):
        changes = [_change("2026-08-20T00:00:00Z", "CREATE", ("status",))]
        insufficient, last_at = _rh.compute_meaningful_update(changes, self._fields)
        assert insufficient is True

    def test_update_row_touching_meaningful_field(self):
        changes = [_change("2026-08-20T00:00:00Z", "UPDATE", ("status",))]
        insufficient, last_at = _rh.compute_meaningful_update(changes, self._fields)
        assert insufficient is False
        assert last_at == "2026-08-20T00:00:00Z"

    def test_update_row_touching_non_meaningful_field_only(self):
        changes = [_change("2026-08-20T00:00:00Z", "UPDATE", ("some_other_field",))]
        insufficient, last_at = _rh.compute_meaningful_update(changes, self._fields)
        assert insufficient is False
        assert last_at is None

    def test_takes_the_latest_meaningful_change(self):
        changes = [
            _change("2026-08-10T00:00:00Z", "UPDATE", ("status",)),
            _change("2026-08-25T00:00:00Z", "UPDATE", ("priority",)),
        ]
        insufficient, last_at = _rh.compute_meaningful_update(changes, self._fields)
        assert last_at == "2026-08-25T00:00:00Z"

    def test_normalize_name_applied_to_changed_field_before_intersection(self):
        # changed_fields_json carries "Due_Date" (mixed case + underscore);
        # config's meaningful_update_fields carries "due date" (already
        # normalized). Both must be normalize_name'd before intersecting.
        changes = [_change("2026-08-20T00:00:00Z", "UPDATE", ("Due_Date",))]
        fields = _rh._normalize_set(["due date"])
        insufficient, last_at = _rh.compute_meaningful_update(changes, fields)
        assert insufficient is False
        assert last_at == "2026-08-20T00:00:00Z"

    def test_normalize_name_mismatch_still_excludes_non_meaningful(self):
        changes = [_change("2026-08-20T00:00:00Z", "UPDATE", ("Some Other Field",))]
        fields = _rh._normalize_set(["due_date"])
        insufficient, last_at = _rh.compute_meaningful_update(changes, fields)
        assert insufficient is False
        assert last_at is None


# ===========================================================================
# TestClassifyCohort
# ===========================================================================

class TestClassifyCohort:

    _cfg = _config()

    def test_new_intake(self):
        assert _rh.classify_cohort("New", self._cfg) == _rh.COHORT_NEW_INTAKE

    def test_decision_review(self):
        assert _rh.classify_cohort("Review", self._cfg) == _rh.COHORT_DECISION_REVIEW

    def test_execution_dependency(self):
        assert _rh.classify_cohort("In Progress", self._cfg) == _rh.COHORT_EXECUTION_DEPENDENCY

    def test_monitor_mitigate(self):
        assert _rh.classify_cohort("Monitoring", self._cfg) == _rh.COHORT_MONITOR_MITIGATE

    def test_unmapped_status_is_unmapped_cohort(self):
        assert _rh.classify_cohort("Some Weird Status", self._cfg) == _rh.COHORT_UNMAPPED

    def test_case_insensitive(self):
        assert _rh.classify_cohort("new", self._cfg) == _rh.COHORT_NEW_INTAKE

    def test_aged_new_intake_is_not_produced_directly(self):
        # aged_new_intake is derived in process_issues() from age, never
        # returned directly by classify_cohort() (which is status-only).
        assert _rh.classify_cohort("New", self._cfg) != _rh.COHORT_AGED_NEW_INTAKE


# ===========================================================================
# TestComputeActionPriority
# ===========================================================================

class TestComputeActionPriority:

    _ap_cfg = _config()["action_priority"]

    def test_critical_when_age_over_365(self):
        result = _rh.compute_action_priority(400, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_CRITICAL

    def test_not_critical_at_exactly_365(self):
        result = _rh.compute_action_priority(365, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result != _rh.ACTION_PRIORITY_CRITICAL

    def test_critical_when_decision_review_age_over_180(self):
        result = _rh.compute_action_priority(200, 1, False, _rh.COHORT_DECISION_REVIEW, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_CRITICAL

    def test_not_critical_for_non_decision_review_age_200(self):
        # 200 > 180 but this isn't decision_review and isn't > 365 either.
        result = _rh.compute_action_priority(200, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result != _rh.ACTION_PRIORITY_CRITICAL

    def test_critical_when_decision_review_overdue(self):
        result = _rh.compute_action_priority(10, 1, True, _rh.COHORT_DECISION_REVIEW, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_CRITICAL

    def test_high_when_overdue_non_decision_review(self):
        result = _rh.compute_action_priority(10, 1, True, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_HIGH

    def test_high_when_age_over_90(self):
        result = _rh.compute_action_priority(120, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_HIGH

    def test_high_when_staleness_over_30(self):
        result = _rh.compute_action_priority(10, 40, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_HIGH

    def test_medium_when_staleness_over_14(self):
        result = _rh.compute_action_priority(10, 20, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_MEDIUM

    def test_medium_when_missing_action_field(self):
        result = _rh.compute_action_priority(10, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY,
                                              ["assignee"], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_MEDIUM

    def test_routine_when_nothing_triggers(self):
        result = _rh.compute_action_priority(10, 1, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_ROUTINE

    def test_none_age_and_staleness_does_not_crash_and_is_not_critical_or_high(self):
        result = _rh.compute_action_priority(None, None, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_ROUTINE

    def test_none_age_staleness_with_missing_field_is_medium(self):
        result = _rh.compute_action_priority(None, None, False, _rh.COHORT_EXECUTION_DEPENDENCY,
                                              ["due_date"], self._ap_cfg)
        assert result == _rh.ACTION_PRIORITY_MEDIUM

    def test_configurable_thresholds_override_defaults(self):
        cfg = {
            "critical": {"age_over_business_days": 10, "decision_review_age_over_business_days": 5},
            "high": {"age_over_business_days": 3, "staleness_over_business_days": 3},
            "medium": {"staleness_over_business_days": 1, "missing_fields": ["assignee"]},
        }
        assert _rh.compute_action_priority(11, 0, False, _rh.COHORT_EXECUTION_DEPENDENCY, [], cfg) \
            == _rh.ACTION_PRIORITY_CRITICAL


# ===========================================================================
# TestGetResponseSlaDays
# ===========================================================================

class TestGetResponseSlaDays:

    _cfg = {"response_sla_business_days": {"CRITICAL": 2, "HIGH": 5, "MEDIUM": 10, "ROUTINE": 15}}

    def test_critical_sla(self):
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_CRITICAL, self._cfg) == 2

    def test_high_sla(self):
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_HIGH, self._cfg) == 5

    def test_medium_sla(self):
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_MEDIUM, self._cfg) == 10

    def test_routine_sla(self):
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_ROUTINE, self._cfg) == 15

    def test_missing_config_uses_builtin_defaults(self):
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_CRITICAL, {}) == 2
        assert _rh.get_response_sla_days(_rh.ACTION_PRIORITY_ROUTINE, {}) == 15

    def test_never_reads_jira_priority(self):
        # get_response_sla_days has no priority parameter at all — Jira
        # priority cannot influence this by construction/signature.
        import inspect
        params = list(inspect.signature(_rh.get_response_sla_days).parameters)
        assert "priority" not in params
        assert "jira_priority" not in params


# ===========================================================================
# TestClassifyQueue
# ===========================================================================

class TestClassifyQueue:

    _cfg = _config()

    def test_decision_review_cohort_always_routes_to_decision_required(self):
        result = _rh.classify_queue(_rh.COHORT_DECISION_REVIEW, [], _rh.ACTION_PRIORITY_ROUTINE, False, self._cfg)
        assert result == _rh.QUEUE_DECISION_REQUIRED

    def test_decision_review_ignores_missing_fields(self):
        result = _rh.classify_queue(
            _rh.COHORT_DECISION_REVIEW, ["assignee", "due_date"], _rh.ACTION_PRIORITY_MEDIUM, False, self._cfg,
        )
        assert result == _rh.QUEUE_DECISION_REQUIRED

    def test_medium_with_only_pmo_remediable_fields_routes_to_pmo(self):
        result = _rh.classify_queue(
            _rh.COHORT_EXECUTION_DEPENDENCY, ["assignee", "due_date"], _rh.ACTION_PRIORITY_MEDIUM, False, self._cfg,
        )
        assert result == _rh.QUEUE_PMO_REMEDIATION

    def test_high_priority_with_missing_fields_still_routes_to_owner_action(self):
        # High/Critical means more than a data fix is needed, even if fields
        # also happen to be missing — stays owner_action (unless escalated).
        result = _rh.classify_queue(
            _rh.COHORT_EXECUTION_DEPENDENCY, ["assignee", "due_date"], _rh.ACTION_PRIORITY_HIGH, False, self._cfg,
        )
        assert result == _rh.QUEUE_OWNER_ACTION

    def test_no_missing_fields_routes_to_owner_action(self):
        result = _rh.classify_queue(
            _rh.COHORT_EXECUTION_DEPENDENCY, [], _rh.ACTION_PRIORITY_ROUTINE, False, self._cfg,
        )
        assert result == _rh.QUEUE_OWNER_ACTION

    def test_sla_breach_escalates_owner_action_to_pmo_remediation(self):
        result = _rh.classify_queue(
            _rh.COHORT_EXECUTION_DEPENDENCY, [], _rh.ACTION_PRIORITY_HIGH, True, self._cfg,
        )
        assert result == _rh.QUEUE_PMO_REMEDIATION

    def test_escalation_disabled_via_config(self):
        cfg = _config(queue_rules={
            **self._cfg["queue_rules"], "escalate_to_pmo_on_sla_breach": False,
        })
        result = _rh.classify_queue(
            _rh.COHORT_EXECUTION_DEPENDENCY, [], _rh.ACTION_PRIORITY_HIGH, True, cfg,
        )
        assert result == _rh.QUEUE_OWNER_ACTION

    def test_unmapped_cohort_behaves_like_execution_dependency_for_queueing(self):
        result = _rh.classify_queue(_rh.COHORT_UNMAPPED, [], _rh.ACTION_PRIORITY_ROUTINE, False, self._cfg)
        assert result == _rh.QUEUE_OWNER_ACTION


# ===========================================================================
# TestIsClosedStatus
# ===========================================================================

class TestIsClosedStatus:

    _cfg = _config()

    def test_approved_is_closed(self):
        assert _rh.is_closed_status("Approved", self._cfg) is True

    def test_done_is_closed(self):
        assert _rh.is_closed_status("Done", self._cfg) is True

    def test_case_insensitive(self):
        assert _rh.is_closed_status("done", self._cfg) is True

    def test_other_status_not_closed(self):
        assert _rh.is_closed_status("Escalated", self._cfg) is False


# ===========================================================================
# TestFindDuplicates
# ===========================================================================

class TestFindDuplicates:

    _scope = ["route_bucket", "issue_type", "summary"]

    def test_two_matching_issues_are_duplicates_of_each_other(self):
        issues = [
            _issue(issue_key="RAID-1", summary="Same thing"),
            _issue(issue_key="RAID-2", summary="Same thing"),
        ]
        dupes = _rh.find_duplicates(issues, self._scope)
        assert dupes["RAID-1"] == ["RAID-2"]
        assert dupes["RAID-2"] == ["RAID-1"]

    def test_singleton_is_not_flagged(self):
        issues = [_issue(issue_key="RAID-1", summary="Unique")]
        assert _rh.find_duplicates(issues, self._scope) == {}

    def test_blank_summary_excluded_from_grouping(self):
        issues = [
            _issue(issue_key="RAID-1", summary=""),
            _issue(issue_key="RAID-2", summary=""),
        ]
        assert _rh.find_duplicates(issues, self._scope) == {}

    def test_different_issue_type_not_duplicate(self):
        issues = [
            _issue(issue_key="RAID-1", issue_type="Risk", summary="Same thing"),
            _issue(issue_key="RAID-2", issue_type="Issue", summary="Same thing"),
        ]
        assert _rh.find_duplicates(issues, self._scope) == {}


# ===========================================================================
# TestProcessIssues
# ===========================================================================

class TestProcessIssues:

    def _run(self, issues, changes=None, canon=None, dup_phys=None, cfg=None):
        canon = canon if canon is not None else {i["issue_key"]: _canon() for i in issues}
        return _rh.process_issues(
            issues, changes or {}, canon, dup_phys or frozenset(), cfg or _config(), _CAL, _AS_OF,
        )

    def _clean_changes(self, issue_key):
        return {issue_key: [_change("2026-08-28T00:00:00Z", "UPDATE", ("status",))]}

    def test_clean_issue_produces_single_owner_action_finding(self):
        issues = [_issue(issue_key="RAID-1", status="In Progress")]
        findings, snapshots = self._run(issues, self._clean_changes("RAID-1"))
        assert len(findings) == 1
        assert findings[0]["check_type"] == "owner_action_item"
        assert findings[0]["theme"] == _rh.THEME_ACTION_QUEUE
        assert findings[0]["cohort"] == _rh.COHORT_EXECUTION_DEPENDENCY
        assert findings[0]["action_priority"] == _rh.ACTION_PRIORITY_ROUTINE
        assert findings[0]["clean_compliance_eligible"] == 1
        assert len(snapshots) == 1
        assert snapshots[0]["is_closed"] == 0

    def test_closed_status_issue_produces_snapshot_but_no_findings(self):
        # Requirement: snapshot ALL in-scope issues, including closed, so
        # daily comparisons can derive closures — but findings stay
        # active-issue-only.
        issues = [_issue(issue_key="RAID-1", status="Approved", summary="")]
        findings, snapshots = self._run(issues)
        assert findings == []
        assert len(snapshots) == 1
        assert snapshots[0]["is_closed"] == 1
        assert snapshots[0]["queue"] == ""
        assert snapshots[0]["action_priority"] == ""

    def test_closed_status_ignores_resolved_at(self):
        # An "Escalated" issue with resolved_at populated is still active.
        issues = [_issue(issue_key="RAID-1", status="Escalated", resolved_at="2026-08-01T00:00:00Z")]
        findings, snapshots = self._run(issues, self._clean_changes("RAID-1"))
        assert snapshots[0]["is_closed"] == 0
        assert any(f["check_type"] == "owner_action_item" for f in findings)

    def test_duplicate_pair_flagged_on_both_and_excluded_from_clean_compliance(self):
        issues = [
            _issue(issue_key="RAID-1", status="New", summary="Dup summary"),
            _issue(issue_key="RAID-2", status="New", summary="Dup summary"),
        ]
        changes = {**self._clean_changes("RAID-1"), **self._clean_changes("RAID-2")}
        findings, _ = self._run(issues, changes)
        dup_findings = [f for f in findings if f["check_type"] == "duplicate_issue"]
        assert len(dup_findings) == 2
        assert all(f["severity"] == _rh.SEV_HIGH for f in dup_findings)
        assert all(f["clean_compliance_eligible"] == 0 for f in dup_findings)

    def test_duplicate_physical_row_flagged_and_excluded_from_clean_compliance(self):
        issues = [_issue(issue_key="RAID-1")]
        findings, snapshots = self._run(
            issues, self._clean_changes("RAID-1"), dup_phys=frozenset({"RAID-1"}),
        )
        matches = [f for f in findings if f["check_type"] == "duplicate_physical_row"]
        assert len(matches) == 1
        assert matches[0]["clean_compliance_eligible"] == 0
        assert snapshots[0]["is_duplicate_physical_row"] == 1
        assert snapshots[0]["clean_compliance_eligible"] == 0

    def test_missing_created_at_flagged_and_excluded_from_clean_compliance(self):
        issues = [_issue(issue_key="RAID-1")]
        canon = {"RAID-1": _canon(created_at=None)}
        findings, snapshots = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        matches = [f for f in findings if f["check_type"] == "unparseable_date_created_at"]
        assert len(matches) == 1
        assert matches[0]["clean_compliance_eligible"] == 0
        assert snapshots[0]["age_business_days"] is None
        assert snapshots[0]["clean_compliance_eligible"] == 0

    def test_unparseable_created_at_flagged(self):
        issues = [_issue(issue_key="RAID-1")]
        canon = {"RAID-1": _canon(created_at="not-a-date")}
        findings, snaps = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        matches = [f for f in findings if f["check_type"] == "unparseable_date_created_at"]
        assert len(matches) == 1
        assert snaps[0]["age_business_days"] is None

    def test_age_computed_only_from_created_at_no_fallback(self):
        # updated_at is a plausible-looking fallback source but must NOT be
        # used — created_at missing means age stays None regardless.
        issues = [_issue(issue_key="RAID-1", updated_at="2026-08-01T00:00:00Z")]
        canon = {"RAID-1": _canon(created_at=None)}
        _, snaps = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        assert snaps[0]["age_business_days"] is None

    def test_unparseable_due_date_flagged(self):
        issues = [_issue(issue_key="RAID-1", due_date="not-a-date")]
        findings, _ = self._run(issues, self._clean_changes("RAID-1"))
        matches = [f for f in findings if f["check_type"] == "unparseable_date_due_date"]
        assert len(matches) == 1
        assert matches[0]["theme"] == _rh.THEME_DATA_HYGIENE

    def test_blank_due_date_not_flagged_as_unparseable_and_not_overdue(self):
        issues = [_issue(issue_key="RAID-1", due_date=None)]
        findings, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert not any(f["check_type"].startswith("unparseable_date_due") for f in findings)
        assert snaps[0]["overdue_flag"] == 0
        assert snaps[0]["overdue_business_days"] is None

    def test_overdue_due_date_sets_overdue_flag_and_business_days(self):
        overdue_due = _CAL.add_business_days(_AS_OF, -10).isoformat()
        issues = [_issue(issue_key="RAID-1", due_date=overdue_due)]
        findings, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["overdue_flag"] == 1
        assert snaps[0]["overdue_business_days"] == 10
        action_finding = [f for f in findings if f["theme"] == _rh.THEME_ACTION_QUEUE][0]
        assert action_finding["overdue_flag"] == 1
        assert action_finding["action_priority"] == _rh.ACTION_PRIORITY_HIGH

    def test_future_due_date_is_not_overdue(self):
        future_due = _CAL.add_business_days(_AS_OF, 10).isoformat()
        issues = [_issue(issue_key="RAID-1", due_date=future_due)]
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["overdue_flag"] == 0
        assert snaps[0]["overdue_business_days"] < 0

    def test_closed_issue_is_never_overdue(self):
        overdue_due = _CAL.add_business_days(_AS_OF, -10).isoformat()
        issues = [_issue(issue_key="RAID-1", status="Done", due_date=overdue_due)]
        _, snaps = self._run(issues)
        assert snaps[0]["overdue_flag"] == 0

    def test_insufficient_history_flagged_when_no_update_changes(self):
        issues = [_issue(issue_key="RAID-1")]
        findings, snaps = self._run(issues, changes={})
        matches = [f for f in findings if f["check_type"] == "insufficient_history"]
        assert len(matches) == 1
        assert matches[0]["severity"] == _rh.SEV_ROUTINE
        assert snaps[0]["insufficient_history"] == 1
        assert snaps[0]["staleness_business_days"] is None

    def test_never_meaningfully_updated_uses_created_at_as_staleness_baseline(self):
        # An UPDATE row exists but touches no meaningful field -> baseline
        # for staleness is created_at itself, not first-seen/updated_at.
        issues = [_issue(issue_key="RAID-1")]
        changes = {"RAID-1": [_change("2026-08-28T00:00:00Z", "UPDATE", ("some_other_field",))]}
        canon = {"RAID-1": _canon(created_at=_bd_before(20))}
        _, snaps = self._run(issues, changes, canon=canon)
        assert snaps[0]["staleness_business_days"] == 20

    def test_missing_core_required_field_is_high_severity(self):
        issues = [_issue(issue_key="RAID-1", summary="")]
        findings, _ = self._run(issues, self._clean_changes("RAID-1"))
        matches = [f for f in findings if f["check_type"] == "missing_required_fields"]
        assert len(matches) == 1
        assert matches[0]["severity"] == _rh.SEV_HIGH
        assert "summary" in matches[0]["description"]

    def test_missing_queue_alias_field_is_medium_severity(self):
        issues = [_issue(
            issue_key="RAID-1", status="In Progress",
            extras_json=json.dumps({"Custom field (Product Line)": "Widgets"}),  # mitigation_plan alias blank
        )]
        findings, _ = self._run(issues, self._clean_changes("RAID-1"))
        matches = [f for f in findings if f["check_type"] == "missing_required_fields"]
        assert len(matches) == 1
        assert matches[0]["severity"] == _rh.SEV_MEDIUM

    def test_findings_sorted_by_severity_first(self):
        issues = [
            _issue(issue_key="RAID-1", status="In Progress"),  # ROUTINE
            _issue(issue_key="RAID-2", summary=""),             # HIGH (missing_required_fields)
        ]
        changes = {**self._clean_changes("RAID-1"), **self._clean_changes("RAID-2")}
        findings, _ = self._run(issues, changes)
        severities = [f["severity"] for f in findings]
        assert severities == sorted(severities, key=lambda s: _rh._SEV_ORDER.get(s, 9))

    # -- Cohort / action-priority / queue interplay -------------------------

    def test_aged_new_intake_cohort_derived_from_new_intake_plus_age(self):
        issues = [_issue(issue_key="RAID-1", status="New")]
        canon = {"RAID-1": _canon(created_at=_bd_before(120))}
        _, snaps = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        assert snaps[0]["cohort"] == _rh.COHORT_AGED_NEW_INTAKE

    def test_new_intake_under_age_threshold_stays_new_intake(self):
        issues = [_issue(issue_key="RAID-1", status="New")]
        canon = {"RAID-1": _canon(created_at=_bd_before(5))}
        _, snaps = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        assert snaps[0]["cohort"] == _rh.COHORT_NEW_INTAKE

    def test_decision_review_status_routes_to_decision_required_queue(self):
        issues = [_issue(issue_key="RAID-1", status="Review")]
        findings, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["cohort"] == _rh.COHORT_DECISION_REVIEW
        assert snaps[0]["queue"] == _rh.QUEUE_DECISION_REQUIRED
        assert findings[0]["check_type"] == "decision_required_item"

    def test_decision_review_age_over_180_is_critical(self):
        issues = [_issue(issue_key="RAID-1", status="Review")]
        canon = {"RAID-1": _canon(created_at=_bd_before(200))}
        _, snaps = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_CRITICAL

    def test_decision_review_overdue_is_critical(self):
        overdue_due = _CAL.add_business_days(_AS_OF, -5).isoformat()
        issues = [_issue(issue_key="RAID-1", status="Review", due_date=overdue_due)]
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_CRITICAL

    def test_missing_only_pmo_remediable_fields_routes_to_pmo_remediation(self):
        issues = [_issue(
            issue_key="RAID-1", status="In Progress", assignee=None,
            extras_json=json.dumps({"Custom field (Mitigation Plan)": "Plan"}),  # product_line missing too
        )]
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_MEDIUM
        assert snaps[0]["queue"] == _rh.QUEUE_PMO_REMEDIATION

    def test_overdue_execution_item_stays_owner_action_not_pmo(self):
        # Overdue drives High, which is NOT gated into pmo_remediation even
        # if fields also happen to be missing — and since the overdue
        # duration (2 bd) is still within the High response SLA (5 bd), the
        # SLA hasn't actually been breached yet, so no escalation either.
        overdue_due = _CAL.add_business_days(_AS_OF, -2).isoformat()
        issues = [_issue(
            issue_key="RAID-1", status="In Progress", due_date=overdue_due, assignee=None,
        )]
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_HIGH
        assert snaps[0]["queue"] == _rh.QUEUE_OWNER_ACTION
        assert snaps[0]["sla_breach"] == 0

    def test_overdue_beyond_response_sla_window_escalates_to_pmo(self):
        # Once the overdue duration itself exceeds the High response SLA (5
        # business days), the owner has missed their response window and the
        # item escalates to pmo_remediation.
        overdue_due = _CAL.add_business_days(_AS_OF, -10).isoformat()
        issues = [_issue(issue_key="RAID-1", status="In Progress", due_date=overdue_due)]
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_HIGH
        assert snaps[0]["sla_breach"] == 1
        assert snaps[0]["queue"] == _rh.QUEUE_PMO_REMEDIATION


    def test_response_sla_and_due_date_reflect_action_priority(self):
        overdue_due = _CAL.add_business_days(_AS_OF, -10).isoformat()
        issues = [_issue(issue_key="RAID-1", status="Review", due_date=overdue_due)]  # decision_review + overdue -> Critical
        _, snaps = self._run(issues, self._clean_changes("RAID-1"))
        assert snaps[0]["action_priority"] == _rh.ACTION_PRIORITY_CRITICAL
        assert snaps[0]["response_sla_business_days"] == 2
        expected_due = _CAL.add_business_days(_AS_OF, 2).isoformat()
        assert snaps[0]["response_due_date"] == expected_due

    def test_description_mentions_action_priority_and_cohort_not_jira_priority_as_driver(self):
        issues = [_issue(issue_key="RAID-1", status="In Progress", priority="P1 Critical")]
        findings, _ = self._run(issues, self._clean_changes("RAID-1"))
        action_finding = [f for f in findings if f["theme"] == _rh.THEME_ACTION_QUEUE][0]
        assert "Action Priority" in action_finding["description"]
        assert "Cohort" in action_finding["description"]
        assert "context only" in action_finding["description"]

    def test_created_at_and_due_date_carried_onto_finding_rows(self):
        issues = [_issue(issue_key="RAID-1", due_date="2026-09-15")]
        canon = {"RAID-1": _canon(created_at="2026-08-01T00:00:00Z")}
        findings, _ = self._run(issues, self._clean_changes("RAID-1"), canon=canon)
        action_finding = [f for f in findings if f["theme"] == _rh.THEME_ACTION_QUEUE][0]
        assert action_finding["created_at"] == "2026-08-01T00:00:00Z"
        assert action_finding["due_date"] == "2026-09-15"


# ===========================================================================
# TestUpsertAndPrune
# ===========================================================================

def _make_findings_db(tmp_path) -> Path:
    db_path = tmp_path / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript((_REPO_ROOT / "shared" / "migrations" / "0014_raid_hygiene.sql").read_text(encoding="utf-8"))
    conn.close()
    return db_path


class TestUpsertAndPrune:

    def _finding(self, **overrides):
        base = dict(
            issue_key="RAID-1", check_type="owner_action_item", theme="Action Queue",
            severity="ROUTINE", queue="owner_action", cohort="execution_dependency",
            action_priority="ROUTINE", issue_type="Risk", route_bucket="raid",
            status="In Progress", priority="P2", assignee="Jane", summary="S",
            created_at="2026-08-01T00:00:00Z", due_date="2026-09-15",
            age_business_days=1, staleness_business_days=1,
            last_meaningful_update_date="2026-08-28",
            overdue_flag=0, overdue_business_days=None, sla_breach=False,
            response_sla_business_days=15, response_due_date="2026-09-22",
            clean_compliance_eligible=True,
            description="desc",
        )
        base.update(overrides)
        return base

    def test_upsert_inserts_row(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-18")
        rows = _rh.load_open_findings(conn, "c", "a")
        assert len(rows) == 1
        assert rows[0]["first_detected_date"] == "2026-08-18"
        assert rows[0]["cohort"] == "execution_dependency"
        assert rows[0]["action_priority"] == "ROUTINE"
        conn.close()

    def test_upsert_preserves_first_detected_date(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-18")
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-19")
        rows = _rh.load_open_findings(conn, "c", "a")
        assert rows[0]["first_detected_date"] == "2026-08-18"
        assert rows[0]["last_seen_date"] == "2026-08-19"
        conn.close()

    def test_upsert_is_idempotent(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-18")
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-18")
        assert len(_rh.load_open_findings(conn, "c", "a")) == 1
        conn.close()

    def test_prune_removes_finding_no_longer_reproducing(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [
            self._finding(issue_key="RAID-1"), self._finding(issue_key="RAID-2"),
        ], "2026-08-18")
        pruned = _rh.prune_resolved(conn, "c", "a", {("RAID-1", "owner_action_item")})
        assert pruned == 1
        remaining = _rh.load_open_findings(conn, "c", "a")
        assert len(remaining) == 1
        assert remaining[0]["issue_key"] == "RAID-1"
        conn.close()

    def test_prune_on_same_day_rerun_is_membership_based(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [
            self._finding(issue_key="RAID-1"), self._finding(issue_key="RAID-2"),
        ], "2026-08-18")
        _rh.upsert_findings(conn, "c", "a", [self._finding(issue_key="RAID-1")], "2026-08-18")
        pruned = _rh.prune_resolved(conn, "c", "a", {("RAID-1", "owner_action_item")})
        assert pruned == 1
        conn.close()

    def test_prune_keeps_current_findings(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_findings(conn, "c", "a", [self._finding()], "2026-08-18")
        pruned = _rh.prune_resolved(conn, "c", "a", {("RAID-1", "owner_action_item")})
        assert pruned == 0
        conn.close()


# ===========================================================================
# TestUpsertSnapshots
# ===========================================================================

class TestUpsertSnapshots:

    def _snapshot(self, **overrides):
        base = dict(
            issue_key="RAID-1", issue_type="Risk", status="In Progress", priority="P2",
            assignee="Jane", is_closed=0, cohort="execution_dependency", queue="owner_action",
            action_priority="ROUTINE", severity="ROUTINE",
            created_at="2026-08-01T00:00:00Z", due_date="2026-09-15",
            age_business_days=1, staleness_business_days=1,
            last_meaningful_update_date="2026-08-28",
            overdue_flag=0, overdue_business_days=None, sla_breach=0,
            response_sla_business_days=15, response_due_date="2026-09-22",
            insufficient_history=0, is_duplicate=0, is_duplicate_physical_row=0,
            clean_compliance_eligible=1,
        )
        base.update(overrides)
        return base

    def test_insert_creates_row(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_snapshots(conn, "c", "a", [self._snapshot()], "2026-08-18")
        rows = conn.execute("SELECT COUNT(*) FROM raid_hygiene_item_snapshot").fetchone()
        assert rows[0] == 1
        conn.close()

    def test_same_day_rerun_replaces_not_duplicates(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_snapshots(conn, "c", "a", [self._snapshot(action_priority="ROUTINE")], "2026-08-18")
        _rh.upsert_snapshots(conn, "c", "a", [self._snapshot(action_priority="HIGH")], "2026-08-18")
        rows = conn.execute(
            "SELECT action_priority FROM raid_hygiene_item_snapshot WHERE snapshot_date = '2026-08-18'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "HIGH"
        conn.close()

    def test_different_dates_produce_distinct_rows(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_snapshots(conn, "c", "a", [self._snapshot()], "2026-08-18")
        _rh.upsert_snapshots(conn, "c", "a", [self._snapshot()], "2026-08-19")
        rows = conn.execute("SELECT COUNT(*) FROM raid_hygiene_item_snapshot").fetchone()
        assert rows[0] == 2
        conn.close()

    def test_closed_issue_snapshot_row_persists(self, tmp_path):
        db_path = _make_findings_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _rh.upsert_snapshots(conn, "c", "a", [
            self._snapshot(issue_key="RAID-2", is_closed=1, queue="", action_priority="", severity=""),
        ], "2026-08-18")
        row = conn.execute(
            "SELECT is_closed FROM raid_hygiene_item_snapshot WHERE issue_key='RAID-2'"
        ).fetchone()
        assert row[0] == 1
        conn.close()

    def test_duplicate_issue_keys_in_input_do_not_crash_and_resolve_deterministically(self):
        # Guards against nondeterministic overwrite if the same issue_key
        # appears twice in one run's snapshot list: sorted-by-issue_key
        # write order means the final row deterministically reflects the
        # dict later in the (sorted, stable) input rather than SQL fetch order.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            db_path = _make_findings_db(Path(tmp))
            conn = sqlite3.connect(str(db_path))
            _rh.upsert_snapshots(conn, "c", "a", [
                self._snapshot(issue_key="RAID-1", action_priority="ROUTINE"),
                self._snapshot(issue_key="RAID-1", action_priority="CRITICAL"),
            ], "2026-08-18")
            rows = conn.execute(
                "SELECT COUNT(*) FROM raid_hygiene_item_snapshot WHERE issue_key='RAID-1'"
            ).fetchone()
            assert rows[0] == 1
            conn.close()


# ===========================================================================
# TestBuildQueueSummary
# ===========================================================================

class TestBuildQueueSummary:

    def test_groups_by_queue_and_counts_severity(self):
        findings = [
            {"queue": "owner_action", "severity": "CRITICAL", "assignee": "Jane", "staleness_business_days": 10},
            {"queue": "owner_action", "severity": "ROUTINE", "assignee": "Jane", "staleness_business_days": 1},
            {"queue": "decision_required", "severity": "HIGH", "assignee": "Bob", "staleness_business_days": 5},
        ]
        summary = _rh.build_queue_summary(findings)
        by_queue = {s["queue"]: s for s in summary}
        assert by_queue["owner_action"]["count"] == 2
        assert by_queue["owner_action"]["critical_count"] == 1
        assert by_queue["owner_action"]["oldest_staleness_business_days"] == 10
        assert by_queue["decision_required"]["high_count"] == 1

    def test_unique_assignees_counted(self):
        findings = [
            {"queue": "owner_action", "severity": "ROUTINE", "assignee": "Jane", "staleness_business_days": 1},
            {"queue": "owner_action", "severity": "ROUTINE", "assignee": "Jane", "staleness_business_days": 1},
        ]
        summary = _rh.build_queue_summary(findings)
        assert summary[0]["assignees_affected"] == 1

    def test_sorted_with_critical_first(self):
        findings = [
            {"queue": "a", "severity": "ROUTINE", "assignee": "", "staleness_business_days": None},
            {"queue": "b", "severity": "CRITICAL", "assignee": "", "staleness_business_days": None},
        ]
        summary = _rh.build_queue_summary(findings)
        assert summary[0]["queue"] == "b"


# ===========================================================================
# TestRun / TestMain — end-to-end against a temp Reporting/ tree
# ===========================================================================

def _make_reporting_tree(tmp_path: Path) -> Path:
    """Build a temp Reporting/JIRA root with config + a live migrations copy,
    wired so raid_hygiene.py's --root points at Reporting/JIRA."""
    reporting_root = tmp_path / "Reporting"
    jira_root = reporting_root / "JIRA"
    (jira_root / "config" / "profiles").mkdir(parents=True)
    (jira_root / "outputs" / "consumer").mkdir(parents=True)
    (reporting_root / "shared" / "db").mkdir(parents=True)

    shutil.copytree(_REPO_ROOT / "shared" / "migrations", reporting_root / "shared" / "migrations")

    (jira_root / "config" / "profiles" / "raid_hygiene_config_sw_bios.json").write_text(
        json.dumps(_config()), encoding="utf-8"
    )
    return jira_root


def _seed_issue(conn, **overrides):
    base = _issue()
    base.update({"client": "sw_bios", "account": "raid_test", "active_flag": 1,
                 "row_hash": "h", "last_seen_batch_id": 1})
    base.update(overrides)
    cols = ", ".join(base.keys())
    qs = ", ".join("?" for _ in base)
    conn.execute(f"INSERT INTO issue_current ({cols}) VALUES ({qs})", list(base.values()))


def _seed_history(conn, issue_key, valid_from_utc, created_at=None, description=None, **overrides):
    payload = {"created_at": created_at, "description": description}
    base = dict(client="sw_bios", account="raid_test", issue_key=issue_key, batch_id=1,
                valid_from_utc=valid_from_utc, valid_to_utc=None, is_current=1,
                active_flag=1, row_hash="h", payload_json=json.dumps(payload))
    base.update(overrides)
    cols = ", ".join(base.keys())
    qs = ", ".join("?" for _ in base)
    conn.execute(f"INSERT INTO issue_history ({cols}) VALUES ({qs})", list(base.values()))


def _seed_change(conn, issue_key, changed_at_utc, change_type="UPDATE", fields=("status",)):
    conn.execute(
        "INSERT INTO issue_change (client, account, issue_key, batch_id, changed_at_utc, "
        "change_type, changed_fields_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("sw_bios", "raid_test", issue_key, 1, changed_at_utc, change_type, json.dumps(list(fields))),
    )


def _seed_ingest_batch(conn, run_ts_utc, client="sw_bios", account="raid_test"):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ingest_batch (batch_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "run_ts_utc TEXT NOT NULL, client TEXT NOT NULL, account TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO ingest_batch (run_ts_utc, client, account) VALUES (?, ?, ?)",
        (run_ts_utc, client, account),
    )


class _Args:
    def __init__(self, root, config=None, client=None, account=None, as_of="2026-08-31", dry_run=False):
        self.root = str(root)
        self.config = config
        self.client = client
        self.account = account
        self.as_of = as_of
        self.dry_run = dry_run


class TestRun:

    def _seed_db(self, jira_root, seed_fn):
        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_ISSUE_CURRENT_DDL.replace(
            "CREATE TABLE ingest_batch", "CREATE TABLE IF NOT EXISTS __unused_ingest_batch"
        ))  # avoid clashing with _seed_ingest_batch's own CREATE TABLE IF NOT EXISTS
        seed_fn(conn)
        conn.commit()
        conn.close()

    def test_writes_consumer_csvs(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["status"] == "success"
        assert os.path.exists(result["findings_path"])
        assert os.path.exists(result["queue_path"])
        assert "data_freshness" in result

    def test_finding_count_reflects_detected_issues(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["finding_count"] == 1
        assert result["by_check_type"] == {"owner_action_item": 1}

    def test_closed_issue_produces_no_findings_but_writes_snapshot(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="Done")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["finding_count"] == 0

        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT is_closed FROM raid_hygiene_item_snapshot WHERE issue_key = 'RAID-1'"
        ).fetchone()
        assert row[0] == 1
        conn.close()

    def test_dry_run_writes_no_db_rows_or_csvs(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root, dry_run=True))
        assert result["status"] == "dry-run"
        consumer_dir = jira_root / "outputs" / "consumer"
        assert not any(consumer_dir.glob("raid_hygiene_*"))

    def test_second_run_same_as_of_is_idempotent(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        _rh.run(_Args(jira_root))
        result = _rh.run(_Args(jira_root))
        assert result["finding_count"] == 1

        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        snap_count = conn.execute(
            "SELECT COUNT(*) FROM raid_hygiene_item_snapshot WHERE snapshot_date = '2026-08-31'"
        ).fetchone()[0]
        assert snap_count == 1
        conn.close()

    def test_prune_removes_finding_once_issue_no_longer_reproduces(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress", summary="")  # missing_required_fields too
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        _rh.run(_Args(jira_root))

        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE issue_current SET status = 'Done' WHERE issue_key = 'RAID-1'")
        conn.commit()
        conn.close()

        result = _rh.run(_Args(jira_root, as_of="2026-09-01"))
        assert result["finding_count"] == 0
        assert result["pruned"] > 0

    def test_critical_finding_reported_when_age_over_365(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z",
                           created_at=_bd_before(400), description="D")
            _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["critical_count"] >= 1

    def test_data_freshness_unavailable_when_no_ingest_batch(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["data_freshness"]["status"] == "unavailable"
        assert result["data_freshness"]["limitation"]

    def test_data_freshness_current_when_ingest_batch_recent(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_ingest_batch(conn, "2026-08-28T00:00:00Z")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["data_freshness"]["status"] == "current"

    def test_data_freshness_exception_when_ingest_batch_stale(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)

        def seed(conn):
            _seed_issue(conn, issue_key="RAID-1", status="In Progress")
            _seed_history(conn, "RAID-1", "2026-08-24T00:00:00Z", created_at="2026-08-01T00:00:00Z", description="D")
            _seed_ingest_batch(conn, "2026-08-10T00:00:00Z")

        self._seed_db(jira_root, seed)
        result = _rh.run(_Args(jira_root))
        assert result["data_freshness"]["status"] == "data_freshness_exception"


class TestMain:

    def test_exit_2_on_critical_finding(self, tmp_path, monkeypatch):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_ISSUE_CURRENT_DDL.replace(
            "CREATE TABLE ingest_batch", "CREATE TABLE IF NOT EXISTS __unused_ingest_batch"
        ))
        _seed_issue(conn, issue_key="RAID-1", status="In Progress")
        _seed_history(conn, "RAID-1", "2026-08-01T00:00:00Z", created_at=_bd_before(400), description="D")
        _seed_change(conn, "RAID-1", "2026-08-28T00:00:00Z")
        conn.commit()
        conn.close()

        monkeypatch.setattr(
            "sys.argv",
            ["raid_hygiene.py", "--root", str(jira_root), "--as-of", "2026-08-31"],
        )
        assert _rh.main() == 2

    def test_exit_0_on_clean_data(self, tmp_path, monkeypatch):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = jira_root.parent / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_ISSUE_CURRENT_DDL.replace(
            "CREATE TABLE ingest_batch", "CREATE TABLE IF NOT EXISTS __unused_ingest_batch"
        ))
        _seed_issue(conn, issue_key="RAID-1", status="In Progress")
        _seed_history(conn, "RAID-1", "2026-08-30T00:00:00Z", created_at="2026-08-24T00:00:00Z", description="D")
        _seed_change(conn, "RAID-1", "2026-08-30T00:00:00Z")
        conn.commit()
        conn.close()

        monkeypatch.setattr(
            "sys.argv",
            ["raid_hygiene.py", "--root", str(jira_root), "--as-of", "2026-08-31"],
        )
        assert _rh.main() == 0

    def test_exit_1_on_missing_config(self, tmp_path, monkeypatch):
        reporting_root = tmp_path / "Reporting"
        jira_root = reporting_root / "JIRA"
        jira_root.mkdir(parents=True)

        monkeypatch.setattr("sys.argv", ["raid_hygiene.py", "--root", str(jira_root)])
        assert _rh.main() == 1
