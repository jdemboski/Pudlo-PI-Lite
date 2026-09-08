import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

# Add script dir to path so we can import the module
import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "exec_report/scripts"))


def _make_conn():
    """In-memory SQLite DB with the tables we need."""
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE issue_link (
            link_id INTEGER PRIMARY KEY,
            client TEXT, account TEXT, batch_id INTEGER,
            issue_key TEXT, link_direction TEXT, link_type TEXT,
            target_value TEXT, source_column TEXT,
            target_issue_key_hint TEXT, target_issue_id_hint TEXT
        );
        CREATE TABLE issue_current (
            issue_key TEXT, client TEXT, account TEXT,
            summary TEXT, status TEXT, last_seen_batch_id INTEGER
        );
        CREATE TABLE ss_ipp_row_current (
            id INTEGER PRIMARY KEY,
            ipp_release TEXT, row_label TEXT,
            row_type TEXT, planned_finish TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
    """)
    return conn


def _seed_blocker_data(conn):
    """BDEV-001 is blocked by BDEV-999 (open). BDEV-002 is not blocked."""
    conn.execute(
        "INSERT INTO issue_link VALUES (1,'SW','BIOS',1,'BDEV-001','inward','Blocks','BDEV-999','x','BDEV-999',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-999','SW','BIOS','Open blocker','In Progress',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-001','SW','BIOS','Feature A','UAT Testing',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-002','SW','BIOS','Feature B','UAT Testing',1)"
    )
    conn.commit()


def _seed_downstream_data(conn):
    """BDEV-100 blocks BDEV-200 and BDEV-201 (both open). BDEV-300 blocks BDEV-400 (closed)."""
    conn.execute(
        "INSERT INTO issue_link VALUES (2,'SW','BIOS',1,'BDEV-100','outward','Blocks','BDEV-200','x','BDEV-200',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_link VALUES (3,'SW','BIOS',1,'BDEV-100','outward','Blocks','BDEV-201','x','BDEV-201',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_link VALUES (4,'SW','BIOS',1,'BDEV-300','outward','Blocks','BDEV-400','x','BDEV-400',NULL)"
    )
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-200','SW','BIOS','Blocked A','In Progress',1)")
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-201','SW','BIOS','Blocked B','In Progress',1)")
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-400','SW','BIOS','Blocked C','Done',1)")
    conn.commit()


def _seed_milestone_data(conn):
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026','FV-NOV')")
    conn.execute(
        "INSERT INTO ss_ipp_row_current VALUES (1,'November 2026','UAT Entry Gate','milestone','2099-12-31')"
    )
    conn.commit()


# ── _open_blockers_for_issues ──────────────────────────────────────────────

def test_open_blockers_returns_open_blockers():
    from generate_structural_findings import _open_blockers_for_issues
    conn = _make_conn()
    _seed_blocker_data(conn)
    result = _open_blockers_for_issues(conn, ["BDEV-001", "BDEV-002"])
    assert "BDEV-001" in result
    assert result["BDEV-001"][0]["key"] == "BDEV-999"
    assert "BDEV-002" not in result  # no blockers


def test_open_blockers_empty_input():
    from generate_structural_findings import _open_blockers_for_issues
    conn = _make_conn()
    assert _open_blockers_for_issues(conn, []) == {}


def test_open_blockers_excludes_resolved():
    from generate_structural_findings import _open_blockers_for_issues
    conn = _make_conn()
    conn.execute(
        "INSERT INTO issue_link VALUES (5,'SW','BIOS',1,'BDEV-003','inward','Blocks','BDEV-998','x','BDEV-998',NULL)"
    )
    conn.execute("INSERT INTO issue_current VALUES ('BDEV-998','SW','BIOS','Done blocker','Done',1)")
    conn.commit()
    result = _open_blockers_for_issues(conn, ["BDEV-003"])
    assert "BDEV-003" not in result  # blocker is done, not returned


# ── _downstream_blocked_by_issues ─────────────────────────────────────────

def test_downstream_count_open_only():
    from generate_structural_findings import _downstream_blocked_by_issues
    conn = _make_conn()
    _seed_downstream_data(conn)
    result = _downstream_blocked_by_issues(conn, ["BDEV-100", "BDEV-300"])
    assert result["BDEV-100"] == 2   # two open downstream
    assert "BDEV-300" not in result  # only blocked Done item, not counted


def test_downstream_empty_input():
    from generate_structural_findings import _downstream_blocked_by_issues
    conn = _make_conn()
    assert _downstream_blocked_by_issues(conn, []) == {}


# ── _upcoming_milestone_gates ──────────────────────────────────────────────

def test_upcoming_milestone_gates_returns_future_milestones():
    from generate_structural_findings import _upcoming_milestone_gates
    conn = _make_conn()
    _seed_milestone_data(conn)
    result = _upcoming_milestone_gates(conn)
    assert len(result) == 1
    assert result[0]["release"] == "November 2026"
    assert result[0]["milestone_name"] == "UAT Entry Gate"
    assert result[0]["days_until"] > 0


def test_upcoming_milestone_gates_missing_row_type_column():
    """Must not raise if ss_ipp_row_current lacks row_type column."""
    from generate_structural_findings import _upcoming_milestone_gates
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ss_ipp_row_current (id INTEGER, ipp_release TEXT, row_label TEXT, planned_finish TEXT)")
    conn.execute("CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT)")
    result = _upcoming_milestone_gates(conn)
    assert result == []


# ── _delta_signals ─────────────────────────────────────────────────────────

def test_delta_signals_no_previous_file():
    from generate_structural_findings import _delta_signals
    with tempfile.TemporaryDirectory() as d:
        result, verdict = _delta_signals(Path(d))
    assert result == {}
    assert verdict is None


def test_delta_signals_reads_previous_verdict_and_signals():
    from generate_structural_findings import _delta_signals
    prev = {
        "overall_verdict": "AT RISK",
        "kpi_signals": [
            {"label": "Nov UAT Concentration", "value": "35%"},
            {"label": "Open Decisions", "value": "11"},
        ],
    }
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "intelligence_latest.json").write_text(json.dumps(prev))
        result, verdict = _delta_signals(Path(d))
    assert verdict == "AT RISK"
    assert result["Nov UAT Concentration"] == "35%"
    assert result["Open Decisions"] == "11"


def test_delta_signals_bad_json_returns_empty():
    from generate_structural_findings import _delta_signals
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "intelligence_latest.json").write_text("{bad json")
        result, verdict = _delta_signals(Path(d))
    assert result == {}
    assert verdict is None


# ── Task-4: _near_done_features and _critical_open_issues enrichment ───────────

def _make_enriched_conn():
    """In-memory DB with all columns needed for _near_done_features / _critical_open_issues."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT, client TEXT, account TEXT,
            summary TEXT, status TEXT, priority TEXT,
            assignee TEXT, extras_json TEXT,
            updated_at TEXT, last_seen_batch_id INTEGER
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, client TEXT, account TEXT,
            fix_version_name TEXT, issue_type TEXT, status TEXT,
            is_active INTEGER
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
        CREATE TABLE issue_link (
            link_id INTEGER PRIMARY KEY,
            client TEXT, account TEXT, batch_id INTEGER,
            issue_key TEXT, link_direction TEXT, link_type TEXT,
            target_value TEXT, source_column TEXT,
            target_issue_key_hint TEXT, target_issue_id_hint TEXT
        );
    """)
    return conn


def test_near_done_features_includes_blocker_warning():
    """_near_done_features returns blocker_warning and description fields."""
    from generate_structural_findings import _near_done_features
    conn = _make_enriched_conn()
    # Empty DB — must return empty list without error
    result = _near_done_features(conn, ["November 2026"])
    assert isinstance(result, list)
    assert result == []


def test_near_done_features_field_presence_with_data():
    """Each item from _near_done_features must carry blocker_warning and description."""
    from generate_structural_findings import _near_done_features
    conn = _make_enriched_conn()
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'FV-NOV')")
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('BDEV-010','SW','BIOS','FV-NOV','Feature','UAT Testing',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-010','SW','BIOS','Login feature','UAT Testing','High',"
        "'Alice', '{\"description\": \"Allows SSO login\"}', '2026-08-01', 1)"
    )
    # Blocker: BDEV-999 blocks BDEV-010 (inward, open)
    conn.execute(
        "INSERT INTO issue_link VALUES (1,'SW','BIOS',1,'BDEV-010','inward','Blocks','BDEV-999','x','BDEV-999',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-999','SW','BIOS','Infra blocker','In Progress','High',"
        "NULL, NULL, '2026-07-01', 1)"
    )
    conn.commit()

    result = _near_done_features(conn, ["November 2026"])
    assert len(result) == 1
    item = result[0]
    assert "blocker_warning" in item
    assert "description" in item
    assert item["blocker_warning"] is not None
    assert "BDEV-999" in item["blocker_warning"]
    assert item["description"] == "Allows SSO login"


def test_near_done_features_no_blocker_gives_none_warning():
    """Items with no open blocker must have blocker_warning = None."""
    from generate_structural_findings import _near_done_features
    conn = _make_enriched_conn()
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'FV-NOV')")
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('BDEV-020','SW','BIOS','FV-NOV','Feature','SIT Testing',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-020','SW','BIOS','SIT feature','SIT Testing','Medium',"
        "'Bob', NULL, '2026-08-01', 1)"
    )
    conn.commit()

    result = _near_done_features(conn, ["November 2026"])
    assert len(result) == 1
    assert result[0]["blocker_warning"] is None
    assert result[0]["description"] is None


def test_critical_open_issues_includes_blocks_count():
    """_critical_open_issues returns blocks_count and description fields."""
    from generate_structural_findings import _critical_open_issues
    conn = _make_enriched_conn()
    # Empty DB — must return empty list without error
    result = _critical_open_issues(conn, ["November 2026"])
    assert isinstance(result, list)
    assert result == []


def test_critical_open_issues_field_presence_with_data():
    """Each item from _critical_open_issues must carry blocks_count and description."""
    from generate_structural_findings import _critical_open_issues
    conn = _make_enriched_conn()
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'FV-NOV')")
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('BDEV-100','SW','BIOS','FV-NOV','Defect','In Progress',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-100','SW','BIOS','Critical defect','In Progress','Critical',"
        "'Carol', '{\"description\": \"Crash on login\"}', '2026-08-01', 1)"
    )
    # BDEV-100 blocks BDEV-200 (open) and BDEV-201 (open)
    conn.execute(
        "INSERT INTO issue_link VALUES (10,'SW','BIOS',1,'BDEV-100','outward','Blocks','BDEV-200','x','BDEV-200',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_link VALUES (11,'SW','BIOS',1,'BDEV-100','outward','Blocks','BDEV-201','x','BDEV-201',NULL)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-200','SW','BIOS','Downstream A','In Progress','Low',"
        "NULL, NULL, '2026-07-01', 1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-201','SW','BIOS','Downstream B','In Progress','Low',"
        "NULL, NULL, '2026-07-01', 1)"
    )
    conn.commit()

    result = _critical_open_issues(conn, ["November 2026"])
    assert len(result) == 1
    item = result[0]
    assert "blocks_count" in item
    assert "description" in item
    assert item["blocks_count"] == 2
    assert item["description"] == "Crash on login"


def test_critical_open_issues_no_downstream_gives_zero():
    """Items with no downstream blocks must have blocks_count = 0."""
    from generate_structural_findings import _critical_open_issues
    conn = _make_enriched_conn()
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026', 'FV-NOV')")
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('BDEV-110','SW','BIOS','FV-NOV','Bug','Open',1)"
    )
    conn.execute(
        "INSERT INTO issue_current VALUES ('BDEV-110','SW','BIOS','Isolated bug','Open','Highest',"
        "'Dave', NULL, '2026-08-01', 1)"
    )
    conn.commit()

    result = _critical_open_issues(conn, ["November 2026"])
    assert len(result) == 1
    assert result[0]["blocks_count"] == 0
    assert result[0]["description"] is None


# ── Task-5: _validate_synthesis and generate_intelligence_synthesis ────────────

from unittest.mock import MagicMock, patch


VALID_SYNTHESIS = {
    "executive_brief": "The program is at risk.",
    "headline": "November UAT is the gate.",
    "kpi_signals": [
        {"label": "A", "value": "1", "signal": "red", "context": "ctx", "related_finding": None, "delta": None},
        {"label": "B", "value": "2", "signal": "amber", "context": "ctx", "related_finding": None, "delta": None},
        {"label": "C", "value": "3", "signal": "green", "context": "ctx", "related_finding": None, "delta": None},
        {"label": "D", "value": "4", "signal": "red", "context": "ctx", "related_finding": None, "delta": None},
    ],
    "key_things_to_know": [
        {
            "severity": "critical",
            "conclusion": "UAT capacity is a single point of failure.",
            "causal_explanation": "Two releases share one testing team with no separate capacity provisioned.",
            "business_stakes": "Receivables and bank integration cannot complete UAT if the team is unavailable.",
            "resolution": "Redistribute UAT load before the November gate review.",
            "related_finding": "f1",
        },
        {
            "severity": "warning",
            "conclusion": "EMEA resourcing gap is blocking UAT features.",
            "causal_explanation": "The resourcing decision was escalated 47 days ago with no disposition.",
            "business_stakes": "Four EMEA features cannot exit testing until the resource is named.",
            "resolution": "Name an owner at the next CCB session or defer the features.",
            "related_finding": "f2",
        },
        {
            "severity": "info",
            "conclusion": "SIT entry pace for Q4 Nov is slower than November was at the same stage.",
            "causal_explanation": "Q4 Nov features entered SIT three weeks later than the equivalent November cohort.",
            "business_stakes": "Norway SAF-T and EMEA UOM capabilities have less SIT buffer.",
            "resolution": "Confirm whether Q4 Nov SIT capacity has been adjusted before the next steering review.",
            "related_finding": "f3",
        },
    ],
    "why_status": {"November 2026": {"verdict": "AT RISK", "explanation": "November is AT RISK because two releases share a single testing team without dedicated UAT capacity provisioned for each release."}},
    "momentum_by_release": {"November 2026": {"trajectory_verdict": "AT RISK", "one_line_summary": "At risk."}},
    "feature_highlights": [],
    "critical_item_context": [],
}


def test_validate_synthesis_accepts_valid():
    from generate_structural_findings import _validate_synthesis
    assert _validate_synthesis(VALID_SYNTHESIS) == []


def test_validate_synthesis_rejects_missing_key():
    from generate_structural_findings import _validate_synthesis
    bad = {**VALID_SYNTHESIS}
    del bad["executive_brief"]
    errors = _validate_synthesis(bad)
    assert any("executive_brief" in e for e in errors)


def test_validate_synthesis_rejects_wrong_signal_count():
    from generate_structural_findings import _validate_synthesis
    bad = {**VALID_SYNTHESIS, "kpi_signals": VALID_SYNTHESIS["kpi_signals"][:3]}
    errors = _validate_synthesis(bad)
    assert any("4" in e for e in errors)


def test_validate_synthesis_rejects_bad_signal_color():
    from generate_structural_findings import _validate_synthesis
    bad_sigs = [dict(s) for s in VALID_SYNTHESIS["kpi_signals"]]
    bad_sigs[0]["signal"] = "purple"
    bad = {**VALID_SYNTHESIS, "kpi_signals": bad_sigs}
    errors = _validate_synthesis(bad)
    assert any("red/amber/green" in e for e in errors)


def test_validate_synthesis_rejects_ktk_out_of_range():
    from generate_structural_findings import _validate_synthesis
    bad = {**VALID_SYNTHESIS, "key_things_to_know": VALID_SYNTHESIS["key_things_to_know"][:1]}
    errors = _validate_synthesis(bad)
    assert any("3-5" in e for e in errors)


def _make_ai_result(content: str):
    r = MagicMock()
    r.content = content
    return r


def test_synthesis_returns_parsed_on_valid_response():
    from generate_structural_findings import generate_intelligence_synthesis
    with patch("generate_structural_findings.ai_call", return_value=_make_ai_result(json.dumps(VALID_SYNTHESIS))):
        result = generate_intelligence_synthesis(
            delivery_context={}, near_term_releases=[], prev_kpi_by_label={}, previous_verdict=None
        )
    assert result["headline"] == "November UAT is the gate."


def test_synthesis_retries_on_invalid_json_then_succeeds():
    from generate_structural_findings import generate_intelligence_synthesis
    call_count = {"n": 0}
    def fake_ai(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _make_ai_result("{bad json}")
        return _make_ai_result(json.dumps(VALID_SYNTHESIS))
    with patch("generate_structural_findings.ai_call", side_effect=fake_ai):
        result = generate_intelligence_synthesis(
            delivery_context={}, near_term_releases=[], prev_kpi_by_label={}, previous_verdict=None
        )
    assert result is not None
    assert call_count["n"] == 2


def test_synthesis_returns_none_on_two_failures():
    from generate_structural_findings import generate_intelligence_synthesis
    with patch("generate_structural_findings.ai_call", return_value=_make_ai_result("{bad json}")):
        result = generate_intelligence_synthesis(
            delivery_context={}, near_term_releases=[], prev_kpi_by_label={}, previous_verdict=None
        )
    assert result is None


# ── Task-6: main() integration (dry-run smoke) ────────────────────────────────

def _make_full_conn():
    """In-memory SQLite DB with every table generate() queries (all required ones).
    Optional tables (cs_jira_release_pressure, cross_source_qualification_latest)
    are included so try/except guards in the script return empty rather than raising.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, client TEXT, account TEXT,
            fix_version_name TEXT, issue_type TEXT, status TEXT,
            is_active INTEGER
        );
        CREATE TABLE issue_current (
            issue_key TEXT, client TEXT, account TEXT,
            summary TEXT, status TEXT, priority TEXT,
            assignee TEXT, extras_json TEXT,
            updated_at TEXT, last_seen_batch_id INTEGER
        );
        CREATE TABLE ss_ipp_row_current (
            id INTEGER PRIMARY KEY,
            ipp_release TEXT, row_label TEXT,
            row_type TEXT, planned_finish TEXT,
            flags TEXT, activity_owner TEXT,
            release TEXT
        );
        CREATE TABLE issue_link (
            link_id INTEGER PRIMARY KEY,
            client TEXT, account TEXT, batch_id INTEGER,
            issue_key TEXT, link_direction TEXT, link_type TEXT,
            target_value TEXT, source_column TEXT,
            target_issue_key_hint TEXT, target_issue_id_hint TEXT
        );
        CREATE TABLE cs_jira_release_pressure (
            ipp_release TEXT, client TEXT, account TEXT, run_ts TEXT,
            features_total INTEGER, features_done INTEGER,
            features_done_pct REAL, features_late_stage INTEGER,
            bugs_critical_open INTEGER, cr_open INTEGER, raid_escalated INTEGER
        );
        CREATE TABLE cross_source_qualification_latest (
            ipp_release TEXT, client TEXT, account TEXT,
            signal TEXT, ipp_completion_pct REAL,
            jira_done_pct REAL, delta_pct REAL, ipp_at_risk INTEGER
        );
    """)
    return conn

def test_main_dry_run_does_not_raise():
    """main() with --dry-run must exit 0 without touching real files."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        with patch("generate_structural_findings.ai_call",
                   return_value=_make_ai_result(json.dumps(VALID_SYNTHESIS))), \
             patch("generate_structural_findings._db_conn", return_value=_make_full_conn()), \
             patch("generate_structural_findings.Path.write_text"):
            from generate_structural_findings import main
            rc = main(["--root", str(root), "--dry-run"])
    assert rc == 0


def test_main_dry_run_output_has_new_fields(capsys):
    """dry-run output must contain synthesis fields and NOT contain legacy fields."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        with patch("generate_structural_findings.ai_call",
                   return_value=_make_ai_result(json.dumps(VALID_SYNTHESIS))), \
             patch("generate_structural_findings._db_conn", return_value=_make_full_conn()), \
             patch("generate_structural_findings.Path.write_text"):
            from generate_structural_findings import main
            rc = main(["--root", str(root), "--dry-run"])
    assert rc == 0
    captured = capsys.readouterr().out
    # dry-run prints the JSON blob (indented) after a single log line
    lines = captured.split("\n")
    non_log = [l for l in lines if not l.startswith("[generate_structural_findings]")]
    out = json.loads("\n".join(non_log))
    assert "executive_brief" in out
    assert "momentum_by_release" in out
    assert "kpi_signals" in out
    assert "key_things_to_know" in out
    assert "feature_highlights" in out
    assert "critical_item_context" in out
    assert "delivery_insights" not in out
    assert "kpi_context" not in out


def test_main_dry_run_synthesis_failure_degrades_gracefully(capsys):
    """When synthesis fails, main() must still exit 0 with fallback fields."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        with patch("generate_structural_findings.ai_call",
                   return_value=_make_ai_result("{bad json}")), \
             patch("generate_structural_findings._db_conn", return_value=_make_full_conn()), \
             patch("generate_structural_findings.Path.write_text"):
            from generate_structural_findings import main
            rc = main(["--root", str(root), "--dry-run"])
    assert rc == 0
    captured = capsys.readouterr().out
    lines = captured.split("\n")
    non_log = [l for l in lines if not l.startswith("[generate_structural_findings]")]
    written = json.loads("\n".join(non_log))
    assert "momentum_by_release" not in written  # must be absent in fallback path


def test_generate_output_has_no_kpi_context():
    """generate() must not include kpi_context in its return value."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        with patch("generate_structural_findings.ai_call",
                   return_value=_make_ai_result(json.dumps(VALID_SYNTHESIS))), \
             patch("generate_structural_findings._db_conn", return_value=_make_full_conn()):
            from generate_structural_findings import generate
            result = generate(root)
    assert "kpi_context" not in result
    assert "delivery_insights" not in result
    assert "kpi_signals" in result


def test_main_removes_stale_kpi_context_from_existing():
    """main() must pop kpi_context and delivery_insights from an existing file that has them."""
    # Simulate an intelligence_latest.json written by old pipeline code
    stale_existing = {
        "kpi_context": {"some": "old data"},
        "delivery_insights": {"delivery_momentum": "old momentum text"},
        "headline": "Old headline",
        "overall_verdict": "WATCH",
    }
    # generate() returns a minimal valid result dict that does NOT contain those keys
    minimal_result = {
        "generated_by": "generate_structural_findings.py (deterministic)",
        "generated_at": "2026-09-01",
        "auto_finding_count": 0,
        "manual_finding_count": 0,
        "headline": "New headline",
        "overall_verdict": "ON TRACK",
        "overall_color": "green",
        "verdict_scope": None,
        "key_things_to_know": [],
        "key_findings": [],
        "recommended_actions": [],
        "release_narratives": {},
        "kpi_signals": [],
        "feature_highlights": [],
        "critical_item_context": [],
    }

    written_data = {}

    def fake_write_text(content, encoding=None):
        written_data.update(json.loads(content))

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        # Write the stale existing file into the expected location
        out_dir = root / "exec_report" / "outputs" / "payloads"
        out_dir.mkdir(parents=True)
        existing_path = out_dir / "intelligence_latest.json"
        existing_path.write_text(json.dumps(stale_existing), encoding="utf-8")

        with patch("generate_structural_findings.generate", return_value=minimal_result), \
             patch("generate_structural_findings._find_root", return_value=root):
            from generate_structural_findings import main
            import unittest.mock
            # Capture what gets written by intercepting write_text on the actual path
            with unittest.mock.patch.object(
                type(existing_path), "write_text",
                side_effect=fake_write_text,
            ):
                rc = main(["--root", str(root)])

    assert rc == 0
    assert "kpi_context" not in written_data, "kpi_context must be removed from merged output"
    assert "delivery_insights" not in written_data, "delivery_insights must be removed from merged output"


# ── _synthesis_item_content tests ─────────────────────────────────────────────

from generate_structural_findings import _synthesis_item_content


def _make_item_content_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_fix_version (
            issue_key TEXT, client TEXT, account TEXT,
            fix_version_name TEXT, issue_type TEXT,
            status TEXT, status_class TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER, priority TEXT
        );
        CREATE TABLE issue_current (
            issue_key TEXT, client TEXT, account TEXT,
            summary TEXT, status TEXT, assignee TEXT,
            priority TEXT, extras_json TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, client TEXT, account TEXT,
            valid_from_utc TEXT, valid_to_utc TEXT, active_flag INTEGER
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026','FV-NOV')")
    # CR item
    conn.execute("INSERT INTO issue_fix_version VALUES ('CR-1','SW','BIOS','FV-NOV','Change Request','In Progress','active','cr',1,'High')")
    conn.execute("INSERT INTO issue_current VALUES ('CR-1','SW','BIOS','EMEA UOM scope change','In Progress','Alice',NULL,NULL)")
    conn.execute("INSERT INTO issue_history VALUES ('CR-1','SW','BIOS','2026-01-01T00:00:00',NULL,1)")
    # Defect P1
    conn.execute("INSERT INTO issue_fix_version VALUES ('DEF-1','SW','BIOS','FV-NOV','Bug','In Progress','active','defect',1,'Critical')")
    conn.execute("INSERT INTO issue_current VALUES ('DEF-1','SW','BIOS','Bank integration failure','In Progress','Bob','Critical',NULL)")
    conn.execute("INSERT INTO issue_history VALUES ('DEF-1','SW','BIOS','2026-06-01T00:00:00',NULL,1)")
    conn.commit()
    return conn


def test_synthesis_item_content_returns_expected_structure():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": [
        {"issue_key": "BDEV-100", "summary": "EMEA resourcing gap", "owner": "Carol",
         "status": "Open", "situation": "Resource not allocated", "brief_situation": ""}
    ]}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    assert "escalated_raids" in result
    assert "open_crs" in result
    assert "critical_defects" in result
    conn.close()


def test_synthesis_item_content_escalated_raids_from_payload():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": [
        {"issue_key": "BDEV-100", "summary": "EMEA resourcing gap", "owner": "Carol",
         "status": "Open", "situation": "Resource not allocated", "brief_situation": "Brief A"},
        {"issue_key": "BDEV-101", "summary": "OSD cloud migration", "owner": "",
         "status": "Open", "situation": "No plan exists", "brief_situation": ""},
    ]}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    raids = result["escalated_raids"]
    assert len(raids) == 2
    assert raids[0]["issue_key"] == "BDEV-100"
    assert "summary" in raids[0]
    assert "situation" in raids[0]
    conn.close()


def test_synthesis_item_content_crs_per_release():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    crs = result["open_crs"].get("November 2026", [])
    assert len(crs) == 1
    assert crs[0]["issue_key"] == "CR-1"
    assert "summary" in crs[0]
    assert "age_days" in crs[0]
    conn.close()


def test_synthesis_item_content_defects_per_release():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    defects = result["critical_defects"].get("November 2026", [])
    assert len(defects) == 1
    assert defects[0]["issue_key"] == "DEF-1"
    assert "summary" in defects[0]
    assert "age_days" in defects[0]
    conn.close()


def test_synthesis_item_content_caps_at_limits():
    conn = _make_item_content_conn()
    # Add 6 more CRs to exceed the 3-per-release cap
    for i in range(2, 8):
        conn.execute(f"INSERT INTO issue_fix_version VALUES ('CR-{i}','SW','BIOS','FV-NOV','Change Request','In Progress','active','cr',1,'High')")
        conn.execute(f"INSERT INTO issue_current VALUES ('CR-{i}','SW','BIOS','CR summary {i}','In Progress','Owner',NULL,NULL)")
        conn.execute(f"INSERT INTO issue_history VALUES ('CR-{i}','SW','BIOS','2026-01-01T00:00:00',NULL,1)")
    conn.commit()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    assert len(result["open_crs"].get("November 2026", [])) <= 3
    conn.close()


# ── Task-2: new KTK schema validation tests ───────────────────────────────────

from generate_structural_findings import _validate_synthesis


def test_validate_synthesis_rejects_old_ktk_schema():
    """Old schema with 'text' field must fail; new schema with 4 fields must pass."""
    old_style = {
        "executive_brief": "Some brief.",
        "headline": "Headline.",
        "kpi_signals": [
            {"label": "L", "value": "V", "signal": "red", "context": "C"},
            {"label": "L", "value": "V", "signal": "amber", "context": "C"},
            {"label": "L", "value": "V", "signal": "green", "context": "C"},
            {"label": "L", "value": "V", "signal": "red", "context": "C"},
        ],
        "key_things_to_know": [
            {"severity": "critical", "text": "old format", "related_finding": "f1"},
            {"severity": "warning", "text": "old format", "related_finding": "f2"},
            {"severity": "info",    "text": "old format", "related_finding": "f3"},
        ],
        "why_status": {"November 2026": {"verdict": "AT RISK", "explanation": "Root cause here explains the status in detail that is at least thirty words long indeed yes it is very long."}},
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "Finance", "business_outcome": "Outcome."}],
        "critical_item_context": [
            {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "Nov UAT exit",
             "root_cause": "No owner.", "consequence": "Gate blocked.", "blocked_work": "3 features", "blocks_count": 3},
            {"key": "BDEV-2", "type": "Defect", "gate_at_risk": "Nov UAT exit",
             "root_cause": "P1 bug.", "consequence": "UAT blocked.", "blocked_work": "2 features", "blocks_count": 2},
            {"key": "BDEV-3", "type": "CR", "gate_at_risk": "Nov go-live",
             "root_cause": "Scope gap.", "consequence": "Go-live risk.", "blocked_work": "1 feature", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(old_style)
    # old KTK format missing conclusion/causal_explanation/business_stakes/resolution
    assert any("conclusion" in e or "causal_explanation" in e for e in errors), errors


def test_validate_synthesis_accepts_new_ktk_schema():
    valid = {
        "executive_brief": "Paragraph one.\n\nParagraph two.",
        "headline": "Sharp headline today.",
        "kpi_signals": [
            {"label": "L", "value": "95%", "signal": "red", "context": "C"},
            {"label": "L", "value": "36 overdue", "signal": "amber", "context": "C"},
            {"label": "L", "value": "47 days", "signal": "red", "context": "C"},
            {"label": "L", "value": "319 days", "signal": "amber", "context": "C"},
        ],
        "key_things_to_know": [
            {
                "severity": "critical",
                "conclusion": "UAT capacity is a single point of failure for both releases.",
                "causal_explanation": "A program planning decision committed two releases to overlapping test windows without provisioning separate testing capacity.",
                "business_stakes": "Canadian receivables and bank integration cannot complete UAT if the shared testing team is unavailable for one week.",
                "resolution": "Redistribute UAT load before the November gate review or accept sequencing risk across both releases.",
                "related_finding": "auto-conc-2026.Nov",
            },
            {
                "severity": "warning",
                "conclusion": "EMEA e-invoicing resourcing gap is now blocking UAT features.",
                "causal_explanation": "The resourcing decision was escalated 47 days ago with no disposition.",
                "business_stakes": "Four EMEA features in UAT cannot exit testing until the resource is named.",
                "resolution": "Name an owner at the next CCB session or defer the features from the November scope.",
                "related_finding": "auto-unowned-escalations",
            },
            {
                "severity": "info",
                "conclusion": "SIT entry pace for Q4 Nov is slower than November was at the same stage.",
                "causal_explanation": "Q4 Nov features entered SIT three weeks later than the equivalent November cohort, with no compensating schedule adjustment.",
                "business_stakes": "Norway SAF-T and EMEA UOM capabilities have less SIT buffer than November had before UAT.",
                "resolution": "Confirm whether Q4 Nov SIT capacity has been adjusted to compensate before the next steering review.",
                "related_finding": None,
            },
        ],
        "why_status": {
            "November 2026": {
                "verdict": "AT RISK",
                "explanation": "November is AT RISK because the program committed two simultaneous releases to a single testing team without provisioning dedicated UAT capacity for each. Canadian receivables, bank integration, and Coil lot-code capabilities are all in UAT and share the same throughput constraint. Redistributing testing ownership or deferring Q4 Nov features from the shared queue is the decision that changes this verdict.",
            }
        },
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "Finance", "business_outcome": "Enables receivables processing.", "count": 4, "uat_count": 4, "sit_count": 0, "release": "November 2026", "status_note": "4 of 4 in UAT"}],
        "critical_item_context": [
            {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "November UAT exit",
             "root_cause": "No resource named.", "consequence": "Four features blocked.",
             "blocked_work": "EMEA UAT queue", "blocks_count": 4},
            {"key": "BDEV-2", "type": "Defect", "gate_at_risk": "November UAT exit",
             "root_cause": "P1 integration defect.", "consequence": "Bank integration blocked.",
             "blocked_work": "Bank integration feature", "blocks_count": 1},
            {"key": "BDEV-3", "type": "CR", "gate_at_risk": "November go-live",
             "root_cause": "Scope addition.", "consequence": "Go-live risk.",
             "blocked_work": "Coil lot-code feature", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(valid)
    assert errors == [], errors


def test_ktk_fallback_pads_to_minimum_three():
    from generate_structural_findings import _ktk_fallback
    # With 1 finding, should still return 3 items
    findings = [{"severity": "WARNING", "title": "One finding", "body": "Body", "action": "Act", "id": "f1"}]
    result = _ktk_fallback(findings)
    assert len(result) == 3
    assert result[0]["conclusion"] == "One finding"
    assert result[1]["conclusion"] == "No additional findings at this time."
    assert result[2]["conclusion"] == "No additional findings at this time."

def test_ktk_fallback_empty_findings_returns_three_placeholders():
    from generate_structural_findings import _ktk_fallback
    result = _ktk_fallback([])
    assert len(result) == 3
    assert all(r["conclusion"] == "No additional findings at this time." for r in result)


def test_validate_synthesis_requires_why_status_for_each_near_term_release():
    from generate_structural_findings import NEAR_TERM_RELEASES
    # Build a valid payload but omit why_status entirely
    data = {
        "executive_brief": "Brief.\n\nResolution.",
        "headline": "Headline.",
        "kpi_signals": [{"label": "L", "value": "V", "signal": "red", "context": "C"}] * 4,
        "key_things_to_know": [
            {
                "severity": "critical", "related_finding": "f1",
                "conclusion": "Short conclusion here today.",
                "causal_explanation": "Root cause explanation.",
                "business_stakes": "Business capability affected.",
                "resolution": "What resolves this by when.",
            }
        ] * 3,
        "why_status": {},  # missing all releases
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "F", "business_outcome": "O."}],
        "critical_item_context": [
            {"key": "B-1", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
            {"key": "B-2", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
            {"key": "B-3", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(data)
    assert any("why_status" in e for e in errors), errors


def test_generate_intelligence_synthesis_accepts_delivery_context():
    """Synthesis function must accept delivery_context dict as first positional arg."""
    from generate_structural_findings import generate_intelligence_synthesis

    delivery_context = {
        "November 2026": {
            "stage_distribution": {"uat": 10, "sit": 0, "in_progress": 0, "backlog": 0, "done": 40},
            "active_stage": "uat",
            "velocity": {"completion_delta_14d": 3.0, "trajectory": "flat"},
            "workstreams": {
                "PMX": {
                    "features_by_stage": {
                        "uat": [{"key": "BDEV-1", "summary": "Batch close", "assignee": "Alice", "status": "UAT Testing"}],
                        "sit": [], "in_progress": [], "backlog": [], "done": []
                    },
                    "blocking_consequences": []
                }
            },
            "defect_signals": {"open_p1_p2": 5, "trend_direction": "stable", "late_breaking_count": 2, "oldest_critical_days": 10},
            "milestone_gates": [{"name": "UAT Exit", "planned_date": "2026-09-17", "days_until": 9, "status": "Not Started"}],
            "open_crs": [],
        }
    }

    calls = []
    def fake_ai_call(task, messages, system=None, thinking=None, max_tokens=None):
        calls.append({"task": task, "system": system})
        return _make_ai_result(json.dumps({
            "executive_brief": "Test brief paragraph one.\n\nTest brief paragraph two.",
            "headline": "Test headline.",
            "kpi_signals": [
                {"label": "A", "value": "1", "signal": "green", "context": "c", "related_finding": None, "delta": None},
                {"label": "B", "value": "2", "signal": "amber", "context": "c", "related_finding": None, "delta": None},
                {"label": "C", "value": "3", "signal": "red", "context": "c", "related_finding": None, "delta": None},
                {"label": "D", "value": "4", "signal": "green", "context": "c", "related_finding": None, "delta": None},
            ],
            "key_things_to_know": [
                {"severity": "critical", "conclusion": "Test conclusion with exactly enough words here.",
                 "causal_explanation": "Test causal explanation sentence.", "business_stakes": "Test stakes.",
                 "resolution": "Test resolution.", "related_finding": None},
                {"severity": "warning", "conclusion": "Second finding with enough words for validation.",
                 "causal_explanation": "Second causal explanation sentence.", "business_stakes": "Second stakes.",
                 "resolution": "Second resolution.", "related_finding": None},
                {"severity": "info", "conclusion": "Third finding with enough words for validation here.",
                 "causal_explanation": "Third causal explanation sentence.", "business_stakes": "Third stakes.",
                 "resolution": "Third resolution.", "related_finding": None},
            ],
            "why_status": {"November 2026": {"verdict": "AT RISK", "explanation": "November is AT RISK because UAT throughput has stalled with nine days remaining to the exit gate and batch manufacturing features remain untested."}},
            "momentum_by_release": {"November 2026": {"trajectory_verdict": "AT RISK", "one_line_summary": "Test summary."}},
            "feature_highlights": [
                {"domain": "PMX", "count": 3, "uat_count": 3, "sit_count": 0,
                 "business_outcome": "Test outcome.", "release": "November 2026", "status_note": "3 of 3 in UAT"}
            ],
            "critical_item_context": [
                {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "UAT Exit",
                 "root_cause": "Test root cause.", "consequence": "Test consequence.",
                 "blocked_work": "Test blocked work.", "blocks_count": 1}
            ],
        }))

    with patch("generate_structural_findings.ai_call", side_effect=fake_ai_call):
        result = generate_intelligence_synthesis(
            delivery_context=delivery_context,
            near_term_releases=["November 2026"],
            prev_kpi_by_label={},
            previous_verdict=None,
        )
    assert result is not None
    assert "executive_brief" in result
    assert len(calls) >= 1
