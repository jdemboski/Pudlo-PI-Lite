"""tests/test_raid_hygiene_pov.py — tests for JIRA/scripts/raid_hygiene_pov.py

Coverage targets
----------------
TestFingerprint          — deterministic, changes when evidence changes
TestLoadFindingsNeedingPov — Action Queue only, routing-status gating,
                             fingerprint-cache skip, --force override
TestSavePov               — persists pov_text/pov_fingerprint/pov_generated_at_utc
TestBuildPrompt           — evidence-grounded, labeled why/next/caveat sections
TestRun                   — dry-run (no writes, no AI call), --max, generation +
                            persistence, per-item failure isolation, never
                            touches raid_hygiene_routing_decision or Jira tables
TestMain                  — CLI exit codes
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loading — conftest.py already puts shared/scripts and JIRA/scripts on
# sys.path, so both modules under test are directly importable by name.
# ---------------------------------------------------------------------------

import raid_hygiene as _rh  # noqa: E402
import raid_hygiene_pov as _rhp  # noqa: E402

_REPO_ROOT = Path(__file__).parent.parent

_CLIENT = "SW"
_ACCOUNT = "BIOS"


# ---------------------------------------------------------------------------
# Shared fixtures / builders
# ---------------------------------------------------------------------------

def _finding(**overrides) -> dict:
    base = dict(
        client=_CLIENT, account=_ACCOUNT,
        issue_key="RAID-1", check_type="owner_action_item", theme=_rh.THEME_ACTION_QUEUE,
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
                    "to the owner_action queue (age: 45 bd, staleness: 20 bd, overdue: False).",
        first_detected_date="2026-08-20", last_seen_date="2026-08-31",
        pov_text=None, pov_fingerprint=None, pov_generated_at_utc=None,
    )
    base.update(overrides)
    return base


def _make_reporting_tree(tmp_path: Path) -> Path:
    """Build a temp Reporting/JIRA root with config + a live migrations copy,
    wired so raid_hygiene_pov.py's --root points at Reporting/JIRA (mirrors
    test_raid_hygiene.py's TestRun fixture)."""
    reporting_root = tmp_path / "Reporting"
    jira_root = reporting_root / "JIRA"
    (jira_root / "config" / "profiles").mkdir(parents=True)
    (reporting_root / "shared" / "db").mkdir(parents=True)

    shutil.copytree(_REPO_ROOT / "shared" / "migrations", reporting_root / "shared" / "migrations")

    config = {
        "client": _CLIENT, "account": _ACCOUNT,
        "business_calendar": {"weekend_days": [5, 6], "holidays": []},
        "closed_statuses": ["Approved", "Done"],
    }
    (jira_root / "config" / "profiles" / "raid_hygiene_config_sw_bios.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    return jira_root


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


def _seed_findings(jira_root: Path, findings: list) -> Path:
    db_path = jira_root.parent / "shared" / "db" / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript((_REPO_ROOT / "shared" / "migrations" / "0014_raid_hygiene.sql").read_text(encoding="utf-8"))
    for f in findings:
        row = _finding(**f)
        cols = ", ".join(_FINDING_COLS)
        qs = ", ".join("?" for _ in _FINDING_COLS)
        conn.execute(f"INSERT INTO raid_hygiene_finding ({cols}) VALUES ({qs})",
                     [row[c] for c in _FINDING_COLS])
    conn.commit()
    conn.close()
    return db_path


def _seed_decision(db_path: Path, issue_key: str, check_type: str, status: str) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO raid_hygiene_routing_decision (client, account, issue_key, check_type, status) "
        "VALUES (?, ?, ?, ?, ?)",
        (_CLIENT, _ACCOUNT, issue_key, check_type, status),
    )
    conn.commit()
    conn.close()


class _Args:
    def __init__(self, root, config=None, client=None, account=None, max=50,  # noqa: A002
                 force=False, dry_run=False, call_fn=None):
        self.root = str(root)
        self.config = config
        self.client = client
        self.account = account
        self.max = max
        self.force = force
        self.dry_run = dry_run
        self._call_fn = call_fn


# ===========================================================================
# TestFingerprint
# ===========================================================================

class TestFingerprint:

    def test_deterministic_for_same_evidence(self):
        f = _finding()
        assert _rhp.fingerprint(f) == _rhp.fingerprint(dict(f))

    def test_changes_when_action_priority_changes(self):
        f1 = _finding(action_priority="HIGH")
        f2 = _finding(action_priority="CRITICAL")
        assert _rhp.fingerprint(f1) != _rhp.fingerprint(f2)

    def test_changes_when_staleness_changes(self):
        f1 = _finding(staleness_business_days=20)
        f2 = _finding(staleness_business_days=21)
        assert _rhp.fingerprint(f1) != _rhp.fingerprint(f2)

    def test_changes_when_description_changes(self):
        f1 = _finding(description="A")
        f2 = _finding(description="B")
        assert _rhp.fingerprint(f1) != _rhp.fingerprint(f2)

    def test_ignores_pov_fields(self):
        """The fingerprint must be over deterministic evidence only — never
        over the cached POV itself (or every fingerprint check would be
        self-invalidating)."""
        f1 = _finding(pov_text=None, pov_fingerprint=None)
        f2 = _finding(pov_text="some cached text", pov_fingerprint="deadbeef")
        assert _rhp.fingerprint(f1) == _rhp.fingerprint(f2)


# ===========================================================================
# TestLoadFindingsNeedingPov
# ===========================================================================

class TestLoadFindingsNeedingPov:

    def test_selects_action_queue_theme_only(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [
            _finding(issue_key="RAID-1", check_type="owner_action_item", theme=_rh.THEME_ACTION_QUEUE),
            _finding(issue_key="RAID-1", check_type="missing_required_fields", theme=_rh.THEME_DATA_HYGIENE),
        ])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert len(pending) == 1
        assert pending[0]["check_type"] == "owner_action_item"

    def test_defaults_to_pending_when_no_decision_recorded(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1")])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert len(pending) == 1
        assert pending[0]["routing_status"] == "pending"

    @pytest.mark.parametrize("status", ["pending", "acknowledged"])
    def test_actionable_statuses_are_included(self, tmp_path, status):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1", check_type="owner_action_item")])
        _seed_decision(db_path, "RAID-1", "owner_action_item", status)
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert len(pending) == 1

    @pytest.mark.parametrize("status", ["exception_reserved", "routed", "resolved"])
    def test_inactionable_statuses_are_excluded(self, tmp_path, status):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1", check_type="owner_action_item")])
        _seed_decision(db_path, "RAID-1", "owner_action_item", status)
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert pending == []

    def test_skips_when_fingerprint_still_matches(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        f = _finding(issue_key="RAID-1")
        fp = _rhp.fingerprint(f)
        f["pov_text"] = "cached POV"
        f["pov_fingerprint"] = fp
        db_path = _seed_findings(jira_root, [f])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert pending == []

    def test_regenerates_when_fingerprint_stale(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        f = _finding(issue_key="RAID-1", pov_text="stale POV", pov_fingerprint="0000000000000000")
        db_path = _seed_findings(jira_root, [f])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert len(pending) == 1

    def test_force_regenerates_even_when_fingerprint_matches(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        f = _finding(issue_key="RAID-1")
        fp = _rhp.fingerprint(f)
        f["pov_text"] = "cached POV"
        f["pov_fingerprint"] = fp
        db_path = _seed_findings(jira_root, [f])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=True)
        conn.close()
        assert len(pending) == 1

    def test_orders_by_action_priority_then_first_detected(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [
            _finding(issue_key="RAID-1", check_type="owner_action_item", action_priority="ROUTINE"),
            _finding(issue_key="RAID-2", check_type="owner_action_item", action_priority="CRITICAL"),
        ])
        conn = sqlite3.connect(str(db_path))
        pending = _rhp.load_findings_needing_pov(conn, _CLIENT, _ACCOUNT, force=False)
        conn.close()
        assert [p["issue_key"] for p in pending] == ["RAID-2", "RAID-1"]


# ===========================================================================
# TestSavePov
# ===========================================================================

class TestSavePov:

    def test_persists_pov_columns(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1")])
        conn = sqlite3.connect(str(db_path))
        _rhp.save_pov(conn, _CLIENT, _ACCOUNT, "RAID-1", "owner_action_item", "Why this matters: ...", "abc123")
        row = conn.execute(
            "SELECT pov_text, pov_fingerprint, pov_generated_at_utc FROM raid_hygiene_finding "
            "WHERE client = ? AND account = ? AND issue_key = ? AND check_type = ?",
            (_CLIENT, _ACCOUNT, "RAID-1", "owner_action_item"),
        ).fetchone()
        conn.close()
        assert row[0] == "Why this matters: ..."
        assert row[1] == "abc123"
        assert row[2] is not None and row[2].endswith("Z")


# ===========================================================================
# TestBuildPrompt
# ===========================================================================

class TestBuildPrompt:

    def test_prompt_contains_evidence_and_labeled_sections(self):
        f = _finding(issue_key="RAID-42", queue="pmo_remediation", cohort="decision_review",
                     action_priority="CRITICAL", assignee="John Smith")
        prompt = _rhp.build_prompt(f)
        assert "RAID-42" in prompt
        assert "pmo_remediation" in prompt
        assert "decision_review" in prompt
        assert "CRITICAL" in prompt
        assert "John Smith" in prompt
        assert "Why this matters" in prompt
        assert "Next action" in prompt
        assert "Caveat" in prompt

    def test_prompt_handles_unassigned(self):
        f = _finding(assignee="")
        prompt = _rhp.build_prompt(f)
        assert "(unassigned)" in prompt


# ===========================================================================
# TestRun
# ===========================================================================

class TestRun:

    def test_dry_run_writes_nothing_and_never_calls_ai(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1")])

        calls = []

        def _call_fn(prompt):
            calls.append(prompt)
            return "should not be called"

        args = _Args(jira_root, dry_run=True, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result["status"] == "dry-run"
        assert result["pending"] == 1
        assert result["generated"] == 0
        assert calls == []

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT pov_text FROM raid_hygiene_finding WHERE issue_key = 'RAID-1'"
        ).fetchone()
        conn.close()
        assert row[0] is None

    def test_generates_and_persists_pov(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1", check_type="owner_action_item")])

        def _call_fn(prompt):
            return "Why this matters: draft. Next action: confirm. Caveat: unverified."

        args = _Args(jira_root, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result["status"] == "success"
        assert result["generated"] == 1
        assert result.get("failed", 0) == 0

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT pov_text, pov_fingerprint, pov_generated_at_utc FROM raid_hygiene_finding "
            "WHERE issue_key = 'RAID-1'"
        ).fetchone()
        conn.close()
        assert row[0] == "Why this matters: draft. Next action: confirm. Caveat: unverified."
        assert row[1] is not None
        assert row[2] is not None

    def test_honors_max_per_run(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        _seed_findings(jira_root, [
            _finding(issue_key="RAID-1", check_type="owner_action_item"),
            _finding(issue_key="RAID-2", check_type="owner_action_item"),
            _finding(issue_key="RAID-3", check_type="owner_action_item"),
        ])

        def _call_fn(prompt):
            return "text"

        args = _Args(jira_root, max=2, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result["pending"] == 2
        assert result["generated"] == 2

    def test_per_item_failure_is_isolated(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [
            _finding(issue_key="RAID-1", check_type="owner_action_item"),
            _finding(issue_key="RAID-2", check_type="owner_action_item"),
        ])

        def _call_fn(prompt):
            if "RAID-1" in prompt:
                raise RuntimeError("simulated AI failure")
            return "ok text"

        args = _Args(jira_root, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result["status"] == "success"
        assert result["generated"] == 1
        assert result["failed"] == 1

        conn = sqlite3.connect(str(db_path))
        rows = {r[0]: r[1] for r in conn.execute(
            "SELECT issue_key, pov_text FROM raid_hygiene_finding"
        ).fetchall()}
        conn.close()
        assert rows["RAID-1"] is None
        assert rows["RAID-2"] == "ok text"

    def test_ai_unavailable_leaves_pov_text_none_but_still_marks_generated(self, tmp_path):
        """Mirrors ss_hygiene_pov.py's contract: an AIUnavailableError-style
        call_fn that returns None still records the fingerprint (so the run
        doesn't retry every single time), leaving the finding's pov_text as
        None ("draft_pending")."""
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1", check_type="owner_action_item")])

        def _call_fn(prompt):
            return None

        args = _Args(jira_root, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result["generated"] == 1
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT pov_text, pov_fingerprint FROM raid_hygiene_finding WHERE issue_key = 'RAID-1'"
        ).fetchone()
        conn.close()
        assert row[0] is None
        assert row[1] is not None

    def test_no_pending_findings_is_a_success_noop(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        _seed_findings(jira_root, [])
        args = _Args(jira_root)
        result = _rhp.run(args)
        assert result == {"pending": 0, "generated": 0, "status": "success"}

    def test_never_writes_to_routing_decision_table(self, tmp_path):
        """raid_hygiene_pov.py must never touch the human routing-decision
        layer or Jira — it only ever caches a draft POV on the finding."""
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [_finding(issue_key="RAID-1", check_type="owner_action_item")])

        def _call_fn(prompt):
            return "text"

        args = _Args(jira_root, call_fn=_call_fn)
        _rhp.run(args)

        conn = sqlite3.connect(str(db_path))
        count = conn.execute("SELECT COUNT(*) FROM raid_hygiene_routing_decision").fetchone()[0]
        conn.close()
        assert count == 0

    def test_excludes_data_hygiene_findings_from_generation(self, tmp_path):
        jira_root = _make_reporting_tree(tmp_path)
        db_path = _seed_findings(jira_root, [
            _finding(issue_key="RAID-1", check_type="missing_required_fields", theme=_rh.THEME_DATA_HYGIENE),
        ])

        calls = []

        def _call_fn(prompt):
            calls.append(prompt)
            return "text"

        args = _Args(jira_root, call_fn=_call_fn)
        result = _rhp.run(args)

        assert result == {"pending": 0, "generated": 0, "status": "success"}
        assert calls == []


# ===========================================================================
# TestMain
# ===========================================================================

class TestMain:

    def test_main_returns_zero_on_success(self, tmp_path, monkeypatch, capsys):
        jira_root = _make_reporting_tree(tmp_path)
        _seed_findings(jira_root, [])
        monkeypatch.setattr("sys.argv", ["raid_hygiene_pov.py", "--root", str(jira_root), "--dry-run"])
        rc = _rhp.main()
        assert rc == 0

    def test_main_returns_one_on_failure(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.argv", ["raid_hygiene_pov.py", "--root", str(tmp_path / "does_not_exist")])
        rc = _rhp.main()
        assert rc == 1
