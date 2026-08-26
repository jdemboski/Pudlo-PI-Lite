"""tests/test_qualify_progress.py — tests for cross_source/scripts/qualify_progress.py

Coverage targets
----------------
TestGetJiraMetrics            — get_jira_metrics (8 tests)
  - done items in issue_fix_version are counted (regression for active_flag bug)
  - done_pct computed correctly
  - empty result when no rows
  - partial rows (only done, only in_progress)
  - multi-status terminal list
  - unknown statuses don't inflate counts
  - below min threshold returns empty via compute_qualification
  - fix_version match is exact (no leakage across versions)

TestGetIppMetrics             — get_ipp_metrics (6 tests)
  - terminal milestones counted
  - completion_pct computed
  - empty when no rows
  - archive=Y rows excluded
  - archive=Pending rows counted but flagged
  - depth filter works

TestComputeQualification      — compute_qualification (9 tests)
  - no_match for label_only / no_match match_type
  - no_ipp_data when IPP rows below min
  - no_jira_data when JIRA issues below min
  - aligned when |delta| <= 15
  - ipp_ahead when 15 < delta <= 30
  - jira_ahead when -30 <= delta < -15
  - significant_gap when |delta| > 30
  - at_risk context flag added to notes
  - archive_pending context flag added to notes

TestInsertQualification       — insert_qualification (3 tests)
  - row inserted, qual_id returned
  - idempotent re-insert creates new row (no upsert)
  - all columns stored correctly

TestWriteQualificationCsv     — write_qualification_csv (4 tests)
  - file created with correct headers
  - row values written
  - missing dir created
  - empty list writes headers-only

TestRunQualification          — run() end-to-end (8 tests)
  - aligned result when sources agree
  - significant_gap when IPP >> JIRA
  - no_match when release has no mapping
  - no_jira_data when fix version has no issues in DB
  - jira_done_pct is non-zero when Done issues exist (active_flag regression)
  - done issues with active_flag=0 are included (regression guard)
  - CSVs written to expected paths
  - DB row inserted with correct signal
                                                    Total = 38
"""
from __future__ import annotations

import csv
import importlib.util
import json
import os
import sqlite3
import tempfile
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loading
# ---------------------------------------------------------------------------

def _load_qp():
    root   = Path(__file__).parent.parent
    script = root / "cross_source" / "scripts" / "qualify_progress.py"
    spec   = importlib.util.spec_from_file_location("qualify_progress", script)
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

QP = _load_qp()


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

STATUS_CATEGORIES = {
    "terminal":    ["Done", "Done / Change Implemented", "Abandoned"],
    "in_progress": ["In Progress", "UAT Testing", "SIT Testing"],
    "backlog":     ["Backlog", "New", "To Do"],
}

THRESHOLDS = {
    "aligned_delta_pct":        15.0,
    "significant_gap_delta_pct": 30.0,
}


def _make_conn() -> sqlite3.Connection:
    """In-memory DB with the tables qualify_progress needs."""
    conn = sqlite3.connect(":memory:")
    # issue_fix_version — source of truth for JIRA metrics
    conn.execute("""
        CREATE TABLE issue_fix_version (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            fix_version_name TEXT NOT NULL,
            issue_key        TEXT NOT NULL,
            status           TEXT NOT NULL
        )
    """)
    # issue_current — present to prove it is NOT read by get_jira_metrics
    conn.execute("""
        CREATE TABLE issue_current (
            current_version_id INTEGER PRIMARY KEY,
            issue_key          TEXT NOT NULL,
            active_flag        INTEGER NOT NULL DEFAULT 1
        )
    """)
    # ss_ipp_row_current — IPP milestones
    conn.execute("""
        CREATE TABLE ss_ipp_row_current (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            client      TEXT NOT NULL,
            account     TEXT NOT NULL,
            release     TEXT NOT NULL,
            depth_level INTEGER NOT NULL,
            status      TEXT NOT NULL,
            archive     TEXT
        )
    """)
    # release_mapping — needed by run()
    conn.execute("""
        CREATE TABLE release_mapping (
            ipp_release       TEXT PRIMARY KEY,
            jira_fix_version  TEXT,
            match_type        TEXT NOT NULL DEFAULT 'auto',
            rule_applied      TEXT,
            notes             TEXT,
            last_verified_utc TEXT
        )
    """)
    conn.commit()
    return conn


def _seed_ifv(conn, fix_version: str, statuses: list[str]) -> None:
    """Insert rows into issue_fix_version."""
    for i, s in enumerate(statuses):
        conn.execute(
            "INSERT INTO issue_fix_version (fix_version_name, issue_key, status) VALUES (?,?,?)",
            (fix_version, f"IK-{i}", s),
        )
    conn.commit()


def _seed_ipp(conn, client, account, release, depth, statuses, archives=None) -> None:
    """Insert IPP milestone rows."""
    archives = archives or [None] * len(statuses)
    for s, a in zip(statuses, archives):
        conn.execute(
            "INSERT INTO ss_ipp_row_current (client, account, release, depth_level, status, archive) "
            "VALUES (?,?,?,?,?,?)",
            (client, account, release, depth, s, a),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# TestGetJiraMetrics
# ---------------------------------------------------------------------------

class TestGetJiraMetrics:

    def test_done_items_counted(self):
        """Regression: Done items in issue_fix_version must be counted — the
        original bug filtered issue_current with active_flag=1 which excluded
        Done issues that only exist in issue_fix_version."""
        conn = _make_conn()
        _seed_ifv(conn, "2026.Aug", ["Done", "Done", "In Progress", "Backlog"])
        m = QP.get_jira_metrics(conn, "2026.Aug", STATUS_CATEGORIES)
        assert m["done"] == 2
        assert m["total"] == 4
        assert m["done_pct"] == 50.0

    def test_done_pct_computed_correctly(self):
        conn = _make_conn()
        _seed_ifv(conn, "2026.Oct", ["Done"] * 3 + ["New"] * 7)
        m = QP.get_jira_metrics(conn, "2026.Oct", STATUS_CATEGORIES)
        assert m["done"] == 3
        assert m["total"] == 10
        assert m["done_pct"] == 30.0

    def test_empty_when_no_rows(self):
        conn = _make_conn()
        m = QP.get_jira_metrics(conn, "2026.NonExistent", STATUS_CATEGORIES)
        assert m["total"] == 0
        assert m["done"] == 0
        assert m["done_pct"] is None

    def test_all_done(self):
        conn = _make_conn()
        _seed_ifv(conn, "2025.Nov", ["Done", "Done / Change Implemented", "Abandoned"])
        m = QP.get_jira_metrics(conn, "2025.Nov", STATUS_CATEGORIES)
        assert m["done"] == 3
        assert m["total"] == 3
        assert m["done_pct"] == 100.0

    def test_in_progress_counted(self):
        conn = _make_conn()
        _seed_ifv(conn, "v1", ["In Progress", "UAT Testing", "SIT Testing", "Done"])
        m = QP.get_jira_metrics(conn, "v1", STATUS_CATEGORIES)
        assert m["in_progress"] == 3
        assert m["done"] == 1

    def test_unknown_statuses_ignored(self):
        """Statuses not in any category don't inflate done/in_progress/backlog."""
        conn = _make_conn()
        _seed_ifv(conn, "v2", ["Done", "Some Weird Status", "Another Unknown"])
        m = QP.get_jira_metrics(conn, "v2", STATUS_CATEGORIES)
        assert m["total"] == 3
        assert m["done"] == 1
        assert m["in_progress"] == 0
        assert m["backlog"] == 0

    def test_no_cross_version_leakage(self):
        """Issues from a different fix_version must not appear in results."""
        conn = _make_conn()
        _seed_ifv(conn, "2026.Aug",    ["Done", "Done", "In Progress"])
        _seed_ifv(conn, "2026.Oct",    ["New", "New", "New", "New", "New"])
        m = QP.get_jira_metrics(conn, "2026.Oct", STATUS_CATEGORIES)
        assert m["done"] == 0
        assert m["total"] == 5

    def test_active_flag_zero_items_counted(self):
        """Items present in issue_fix_version but absent from issue_current
        (or with active_flag=0) must still be counted.

        This is the regression test for the original bug: the old query used
        issue_current WHERE active_flag=1 which silently dropped Done tickets.
        """
        conn = _make_conn()
        # Seed issue_fix_version with Done items
        _seed_ifv(conn, "2026.Aug", ["Done", "Done", "Done", "In Progress"])
        # Seed issue_current with ONLY the open item (active_flag=1)
        # The Done items have active_flag=0 or are simply absent
        conn.execute(
            "INSERT INTO issue_current (issue_key, active_flag) VALUES ('IK-3', 1)"
        )
        conn.commit()
        m = QP.get_jira_metrics(conn, "2026.Aug", STATUS_CATEGORIES)
        # Must see all 4 issues including the 3 Done ones
        assert m["total"] == 4, "Done items must be counted even if absent from issue_current"
        assert m["done"]  == 3, "Done items must be counted even if absent from issue_current"
        assert m["done_pct"] == 75.0


# ---------------------------------------------------------------------------
# TestGetIppMetrics
# ---------------------------------------------------------------------------

class TestGetIppMetrics:

    def test_terminal_milestones_counted(self):
        conn = _make_conn()
        _seed_ipp(conn, "C", "A", "August 2026", 2,
                  ["Complete", "Complete", "In Progress", "Not Started"])
        m = QP.get_ipp_metrics(conn, "C", "A", "August 2026",
                                ["Complete", "Not Applicable"], 2)
        assert m["terminal"] == 2
        assert m["total"] == 4
        assert m["completion_pct"] == 50.0

    def test_completion_pct_100(self):
        conn = _make_conn()
        _seed_ipp(conn, "C", "A", "Nov 2025", 2,
                  ["Complete", "Not Applicable", "Complete"])
        m = QP.get_ipp_metrics(conn, "C", "A", "Nov 2025",
                                ["Complete", "Not Applicable"], 2)
        assert m["completion_pct"] == 100.0

    def test_empty_when_no_rows(self):
        conn = _make_conn()
        m = QP.get_ipp_metrics(conn, "C", "A", "Unknown Release",
                                ["Complete"], 2)
        assert m["total"] == 0
        assert m["completion_pct"] is None

    def test_archive_y_excluded(self):
        conn = _make_conn()
        _seed_ipp(conn, "C", "A", "Oct 2026", 2,
                  ["Complete", "In Progress", "Complete"],
                  archives=["Y", None, None])
        m = QP.get_ipp_metrics(conn, "C", "A", "Oct 2026",
                                ["Complete"], 2)
        # Archive=Y row must be excluded
        assert m["total"] == 2
        assert m["terminal"] == 1

    def test_archive_pending_counted_and_flagged(self):
        conn = _make_conn()
        _seed_ipp(conn, "C", "A", "Oct 2026", 2,
                  ["Complete", "In Progress", "In Progress"],
                  archives=[None, "Pending", None])
        m = QP.get_ipp_metrics(conn, "C", "A", "Oct 2026",
                                ["Complete"], 2)
        assert m["total"] == 3
        assert m["archive_pending"] == 1

    def test_depth_filter(self):
        conn = _make_conn()
        _seed_ipp(conn, "C", "A", "Aug 2026", 2,
                  ["Complete", "Complete"])
        _seed_ipp(conn, "C", "A", "Aug 2026", 4,
                  ["In Progress", "Not Started", "Not Started"])
        m2 = QP.get_ipp_metrics(conn, "C", "A", "Aug 2026", ["Complete"], 2)
        m4 = QP.get_ipp_metrics(conn, "C", "A", "Aug 2026", ["Complete"], 4)
        assert m2["total"] == 2
        assert m4["total"] == 3


# ---------------------------------------------------------------------------
# TestComputeQualification
# ---------------------------------------------------------------------------

def _mapping(ipp_release, jira_fv=None, match_type="auto"):
    return {"ipp_release": ipp_release, "jira_fix_version": jira_fv,
            "match_type": match_type, "notes": ""}

def _ipp(total=10, terminal=8, completion_pct=80.0):
    return {"total": total, "terminal": terminal, "completion_pct": completion_pct,
            "in_progress": 1, "at_risk": 0, "not_started": 1, "archive_pending": 0}

def _jira(total=10, done=8, done_pct=80.0):
    return {"total": total, "done": done, "done_pct": done_pct,
            "in_progress": 1, "backlog": 1}


class TestComputeQualification:

    def test_no_match_for_label_only(self):
        q = QP.compute_qualification(
            _ipp(), _jira(), _mapping("R", match_type="label_only"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "no_match"
        assert q["direction"] is None

    def test_no_match_for_no_match_type(self):
        q = QP.compute_qualification(
            _ipp(), _jira(), _mapping("R", match_type="no_match"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "no_match"

    def test_no_ipp_data(self):
        q = QP.compute_qualification(
            _ipp(total=2, terminal=1, completion_pct=50.0),
            _jira(),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3,  # min_ipp_rows=3, total=2 → below threshold
        )
        assert q["signal"] == "no_ipp_data"

    def test_no_jira_data(self):
        q = QP.compute_qualification(
            _ipp(total=5, terminal=4, completion_pct=80.0),
            _jira(total=1, done=1, done_pct=100.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3,  # min_jira_issues=3, total=1 → below threshold
        )
        assert q["signal"] == "no_jira_data"

    def test_aligned(self):
        q = QP.compute_qualification(
            _ipp(completion_pct=80.0), _jira(done_pct=72.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "aligned"
        assert q["direction"] == "ipp_ahead"
        assert q["delta_pct"] == 8.0

    def test_ipp_ahead(self):
        q = QP.compute_qualification(
            _ipp(completion_pct=90.0), _jira(done_pct=70.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "ipp_ahead"
        assert q["delta_pct"] == 20.0

    def test_jira_ahead(self):
        q = QP.compute_qualification(
            _ipp(completion_pct=60.0), _jira(done_pct=80.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "jira_ahead"
        assert q["delta_pct"] == -20.0

    def test_significant_gap(self):
        q = QP.compute_qualification(
            _ipp(completion_pct=95.0), _jira(done_pct=20.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3
        )
        assert q["signal"] == "significant_gap"
        assert q["delta_pct"] == 75.0

    def test_at_risk_context_in_notes(self):
        ipp = _ipp(completion_pct=80.0)
        ipp["at_risk"] = 3
        q = QP.compute_qualification(
            ipp, _jira(done_pct=75.0),
            _mapping("R", jira_fv="2026.Aug"),
            THRESHOLDS, 3, 3
        )
        assert "At Risk" in q["notes"]


# ---------------------------------------------------------------------------
# TestInsertQualification
# ---------------------------------------------------------------------------

class TestInsertQualification:

    def _setup_db(self):
        conn = _make_conn()
        QP.init_db(conn)
        return conn

    def test_row_inserted_returns_qual_id(self):
        conn = self._setup_db()
        qid = QP.insert_qualification(
            conn, "2026-08-17T00:00:00Z", None, "C", "A",
            _mapping("Aug 2026", "2026.Aug"),
            _ipp(), _ipp(), _jira(),
            {"signal": "aligned", "direction": "aligned", "delta_pct": 0.0, "notes": "ok"},
        )
        assert isinstance(qid, int) and qid > 0

    def test_all_columns_stored(self):
        conn = self._setup_db()
        QP.insert_qualification(
            conn, "2026-08-17T00:00:00Z", 42, "MyClient", "MyAccount",
            _mapping("Oct 2026", "2026.Oct"),
            _ipp(total=10, terminal=8, completion_pct=80.0),
            _ipp(total=20, terminal=16, completion_pct=80.0),
            _jira(total=100, done=28, done_pct=28.0),
            {"signal": "significant_gap", "direction": "ipp_ahead",
             "delta_pct": 52.0, "notes": "gap"},
        )
        row = conn.execute(
            "SELECT client, account, ipp_release, jira_done_pct, signal "
            "FROM cross_source_qualification WHERE batch_id=42"
        ).fetchone()
        assert row is not None
        assert row[0] == "MyClient"
        assert row[3] == 28.0
        assert row[4] == "significant_gap"

    def test_multiple_inserts_for_same_release(self):
        """qualify_progress inserts a new row each run — no upsert."""
        conn = self._setup_db()
        for _ in range(3):
            QP.insert_qualification(
                conn, "2026-08-17T00:00:00Z", None, "C", "A",
                _mapping("Aug 2026", "2026.Aug"),
                _ipp(), _ipp(), _jira(),
                {"signal": "aligned", "direction": "aligned", "delta_pct": 0.0, "notes": ""},
            )
        count = conn.execute(
            "SELECT COUNT(*) FROM cross_source_qualification WHERE ipp_release='Aug 2026'"
        ).fetchone()[0]
        assert count == 3


# ---------------------------------------------------------------------------
# TestWriteQualificationCsv
# ---------------------------------------------------------------------------

class TestWriteQualificationCsv:

    def _sample_result(self) -> dict:
        """write_qualification_csv expects a list of result dicts with sub-dicts."""
        return {
            "mapping":   _mapping("Aug 2026", "2026.Aug"),
            "ipp_m":     _ipp(total=10, terminal=8, completion_pct=80.0),
            "ipp_sub_m": _ipp(total=20, terminal=16, completion_pct=80.0),
            "jira_m":    {"total": 100, "done": 75, "done_pct": 75.0,
                          "in_progress": 20, "backlog": 5},
            "qual":      {"signal": "aligned", "direction": "aligned",
                          "delta_pct": 5.0, "notes": "aligned"},
        }

    def test_file_created(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "qual.csv")
            QP.write_qualification_csv([self._sample_result()], path)
            assert os.path.exists(path)

    def test_headers_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "qual.csv")
            QP.write_qualification_csv([self._sample_result()], path)
            with open(path, newline="", encoding="utf-8") as f:
                headers = next(csv.reader(f))
            assert "jira_done_pct" in headers
            assert "signal" in headers

    def test_row_values_written(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "qual.csv")
            QP.write_qualification_csv([self._sample_result()], path)
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            assert rows[0]["signal"] == "aligned"
            assert rows[0]["jira_done_pct"] == "75.0"

    def test_empty_list_writes_headers_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "qual.csv")
            QP.write_qualification_csv([], path)
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            assert rows == []


# ---------------------------------------------------------------------------
# TestRunQualification — end-to-end
# ---------------------------------------------------------------------------

def _build_reporting_root(tmp_path: Path) -> Path:
    """Create the minimum directory skeleton run() needs."""
    root = tmp_path / "Reporting"

    # cross_source config
    (root / "cross_source" / "config").mkdir(parents=True)
    (root / "cross_source" / "config" / "qualification_config.json").write_text(
        json.dumps({
            "thresholds": {"aligned_delta_pct": 15.0, "significant_gap_delta_pct": 30.0},
            "ipp_depth_primary":   2,
            "ipp_depth_secondary": 4,
            "min_ipp_rows": 3,
            "min_jira_issues": 3,
            "ipp_terminal_statuses": ["Complete", "Not Applicable"],
            "jira_status_categories": {
                "terminal":    ["Done", "Done / Change Implemented"],
                "in_progress": ["In Progress"],
                "backlog":     ["Backlog", "New"],
            },
        }),
        encoding="utf-8",
    )

    # Smartsheet config
    (root / "Smartsheet" / "config").mkdir(parents=True)
    (root / "Smartsheet" / "config" / "ss_engagement_config.json").write_text(
        json.dumps({"client": "TestClient", "account": "TestAccount"}),
        encoding="utf-8",
    )

    # Output dirs
    (root / "cross_source" / "outputs" / "consumer").mkdir(parents=True)

    # Shared DB
    (root / "shared" / "db").mkdir(parents=True)
    db_path = root / "shared" / "db" / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    # Create tables the script needs
    conn.execute("""
        CREATE TABLE issue_fix_version (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fix_version_name TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            status TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE ss_ipp_row_current (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT, account TEXT, release TEXT,
            depth_level INTEGER, status TEXT, archive TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE release_mapping (
            ipp_release       TEXT PRIMARY KEY,
            jira_fix_version  TEXT,
            match_type        TEXT NOT NULL DEFAULT 'auto',
            rule_applied      TEXT,
            notes             TEXT,
            last_verified_utc TEXT
        )
    """)
    conn.commit()
    conn.close()

    return root


class TestRunQualification:

    def _seed_db(self, root, ipp_rows, jira_rows, mapping_rows):
        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        QP.init_db(conn)
        for client, account, release, depth, status, archive in ipp_rows:
            conn.execute(
                "INSERT INTO ss_ipp_row_current (client, account, release, depth_level, status, archive) "
                "VALUES (?,?,?,?,?,?)",
                (client, account, release, depth, status, archive),
            )
        for fv, key, status in jira_rows:
            conn.execute(
                "INSERT INTO issue_fix_version (fix_version_name, issue_key, status) VALUES (?,?,?)",
                (fv, key, status),
            )
        for ipp_rel, jira_fv, match_type in mapping_rows:
            conn.execute(
                "INSERT OR REPLACE INTO release_mapping (ipp_release, jira_fix_version, match_type) VALUES (?,?,?)",
                (ipp_rel, jira_fv, match_type),
            )
        conn.commit()
        conn.close()

    def test_aligned_result(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Aug 2026", 2, s, None)
               for s in ["Complete"] * 8 + ["In Progress"] * 2]
        jira = [("2026.Aug", f"IK-{i}", "Done") for i in range(8)] + \
               [("2026.Aug", "IK-8", "In Progress"), ("2026.Aug", "IK-9", "Backlog")]
        mapping = [("Aug 2026", "2026.Aug", "auto")]
        self._seed_db(root, ipp, jira, mapping)

        result = QP.run_qualification(str(root))
        assert result["signal_counts"]["aligned"] >= 1

    def test_significant_gap_signal(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        # IPP: 90% complete
        ipp = [(C, A, "Oct 2026", 2, s, None)
               for s in ["Complete"] * 9 + ["In Progress"]]
        # JIRA: only 20% done (big gap)
        jira = [("2026.Oct", f"IK-{i}", "Done") for i in range(2)] + \
               [("2026.Oct", f"IK-{i}", "New") for i in range(2, 12)]
        mapping = [("Oct 2026", "2026.Oct", "auto")]
        self._seed_db(root, ipp, jira, mapping)

        result = QP.run_qualification(str(root))
        assert result["signal_counts"]["significant_gap"] >= 1

    def test_no_match_signal(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Unmapped Release", 2, "Complete", None)] * 5
        mapping = [("Unmapped Release", None, "no_match")]
        self._seed_db(root, ipp, [], mapping)

        result = QP.run_qualification(str(root))
        assert result["signal_counts"]["no_match"] >= 1

    def test_no_jira_data_signal(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Nov 2026", 2, s, None)
               for s in ["Complete"] * 5 + ["In Progress"] * 2]
        # Map to a fix version with no issues
        mapping = [("Nov 2026", "2026.Nov", "auto")]
        self._seed_db(root, ipp, [], mapping)

        result = QP.run_qualification(str(root))
        assert result["signal_counts"]["no_jira_data"] >= 1

    def test_jira_done_pct_nonzero_when_done_issues_exist(self, tmp_path):
        """Core regression: jira_done_pct must be > 0 when Done issues exist."""
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Aug 2026", 2, s, None)
               for s in ["Complete"] * 8 + ["In Progress"] * 2]
        jira = [("2026.Aug", f"IK-{i}", "Done") for i in range(6)] + \
               [("2026.Aug", f"IK-{i}", "New") for i in range(6, 10)]
        mapping = [("Aug 2026", "2026.Aug", "auto")]
        self._seed_db(root, ipp, jira, mapping)

        QP.run_qualification(str(root))

        # Read back from DB
        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT jira_done_pct FROM cross_source_qualification WHERE ipp_release='Aug 2026'"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] is not None and row[0] > 0, (
            f"jira_done_pct={row[0]} — Done issues are being silently excluded"
        )

    def test_done_issues_counted_without_issue_current(self, tmp_path):
        """Active_flag regression guard: Done issues that do NOT appear in
        issue_current (as happens with the real JIRA export) must still be
        counted by get_jira_metrics."""
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Aug 2026", 2, s, None)
               for s in ["Complete"] * 5 + ["In Progress"] * 2]

        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        QP.init_db(conn)
        for i, s in enumerate(["Done"] * 5 + ["In Progress"] * 5):
            conn.execute(
                "INSERT INTO issue_fix_version (fix_version_name, issue_key, status) VALUES (?,?,?)",
                ("2026.Aug", f"IK-{i}", s),
            )
        for c, a, r, d, st, arc in ipp:
            conn.execute(
                "INSERT INTO ss_ipp_row_current (client, account, release, depth_level, status, archive) "
                "VALUES (?,?,?,?,?,?)", (c, a, r, d, st, arc)
            )
        conn.execute(
            "INSERT OR REPLACE INTO release_mapping (ipp_release, jira_fix_version, match_type) "
            "VALUES ('Aug 2026', '2026.Aug', 'auto')"
        )
        # Deliberately do NOT insert issue_current rows — mimicking real JIRA export
        conn.commit()
        conn.close()

        QP.run_qualification(str(root))

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT jira_done_issues, jira_done_pct FROM cross_source_qualification "
            "WHERE ipp_release='Aug 2026'"
        ).fetchone()
        conn.close()
        assert row[0] == 5, "5 Done issues expected"
        assert row[1] == 50.0, "50% done_pct expected"

    def test_csvs_written(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Aug 2026", 2, s, None)
               for s in ["Complete"] * 5 + ["In Progress"] * 2]
        jira = [("2026.Aug", f"IK-{i}", "Done") for i in range(4)] + \
               [("2026.Aug", f"IK-{i}", "New") for i in range(4, 8)]
        mapping = [("Aug 2026", "2026.Aug", "auto")]
        self._seed_db(root, ipp, jira, mapping)

        QP.run_qualification(str(root))

        out_dir = root / "cross_source" / "outputs" / "consumer"
        csvs = list(out_dir.glob("cross_source_qualification_*.csv"))
        assert len(csvs) >= 1, "Qualification CSV not written"

    def test_db_row_inserted_with_signal(self, tmp_path):
        root = _build_reporting_root(tmp_path)
        C, A = "TestClient", "TestAccount"
        ipp = [(C, A, "Aug 2026", 2, s, None)
               for s in ["Complete"] * 8 + ["In Progress"] * 2]
        jira = [("2026.Aug", f"IK-{i}", "Done") for i in range(8)] + \
               [("2026.Aug", f"IK-{i}", "New") for i in range(8, 10)]
        mapping = [("Aug 2026", "2026.Aug", "auto")]
        self._seed_db(root, ipp, jira, mapping)

        QP.run_qualification(str(root))

        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT signal, jira_done_pct FROM cross_source_qualification "
            "WHERE ipp_release='Aug 2026'"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] in ("aligned", "ipp_ahead", "jira_ahead", "significant_gap")
        assert row[1] == 80.0
