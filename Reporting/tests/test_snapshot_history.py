"""tests/test_snapshot_history.py — tests for cross_source/scripts/snapshot_history.py

Coverage targets
----------------
TestFindCsv               — find_csv (3 tests)
TestLoadQualificationCsv  — load_qualification_csv (3 tests)
TestLoadReadinessCsv      — load_readiness_csv (3 tests)
TestSafeConversions       — _safe_float, _safe_int (5 tests)
TestSnapshotQualification — snapshot_qualification (5 tests)
TestSnapshotReadiness     — snapshot_readiness (5 tests)
TestGetSnapshotDates      — get_snapshot_dates (3 tests)
TestGetHistoryRows        — get_history_rows (3 tests)
TestExportHistoryCsv      — export_history_csv (4 tests)
TestExportTrendCsv        — export_trend_csv (5 tests)
TestRunSnapshot           — run_snapshot (5 tests)
TestMain                  — main() CLI (4 tests)
                                                    Total ≈ 48
"""
from __future__ import annotations

import csv
import importlib.util
import os
import sqlite3
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loading
# ---------------------------------------------------------------------------

def _load_snap():
    root   = Path(__file__).parent.parent
    script = root / "cross_source" / "scripts" / "snapshot_history.py"
    spec   = importlib.util.spec_from_file_location("snapshot_history", script)
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_snap = _load_snap()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    """Create a minimal in-memory-like DB with the history tables applied."""
    db_path = tmp_path / "reporting.db"
    conn    = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    # Apply migration SQL directly so tests don't need shared_lib wiring
    mig_sql = (
        Path(__file__).parent.parent
        / "shared" / "migrations" / "0003_qualification_history.sql"
    )
    conn.executescript(mig_sql.read_text(encoding="utf-8"))
    return db_path, conn


def _qual_csv(tmp_path: Path, rows: list[dict] | None = None) -> Path:
    """Write a minimal qualification CSV into tmp_path."""
    rows = rows or [
        {"ipp_release": "Oct 2026", "signal": "significant_gap",
         "ipp_completion_pct": "72.1", "jira_done_pct": "0.0",
         "delta_pct": "72.1", "ipp_at_risk": "2"},
        {"ipp_release": "Nov 2026", "signal": "aligned",
         "ipp_completion_pct": "50.0", "jira_done_pct": "48.5",
         "delta_pct": "1.5", "ipp_at_risk": "0"},
    ]
    p = tmp_path / "cross_source" / "outputs" / "consumer" / "cross_source_qualification_sw_bios.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return p


def _ready_csv(tmp_path: Path, rows: list[dict] | None = None) -> Path:
    """Write a minimal readiness CSV into tmp_path."""
    rows = rows or [
        {"release": "Oct 2026", "milestone_completion_pct": "70.0",
         "milestone_total": "10", "milestone_at_risk": "2", "overdue_flag_count": "1"},
        {"release": "",  # blank-release summary row — should be skipped
         "milestone_completion_pct": "40.0",
         "milestone_total": "5", "milestone_at_risk": "0", "overdue_flag_count": "0"},
    ]
    p = tmp_path / "Smartsheet" / "outputs" / "consumer" / "ss_ipp_release_readiness_sw_bios.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return p


def _insert_qual_rows(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Directly insert rows into qualification_history for test setup."""
    conn.executemany(
        "INSERT OR REPLACE INTO qualification_history "
        "(run_date, ipp_release, signal, ipp_completion_pct, jira_done_pct, delta_pct, ipp_at_risk) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


# ===========================================================================
# TestFindCsv
# ===========================================================================

class TestFindCsv:

    def test_returns_matching_file(self, tmp_path):
        p = _qual_csv(tmp_path)
        result = _snap.find_csv(
            str(tmp_path),
            "cross_source/outputs/consumer/cross_source_qualification_*.csv",
        )
        assert result is not None
        assert os.path.basename(result) == p.name

    def test_returns_none_when_no_match(self, tmp_path):
        result = _snap.find_csv(str(tmp_path), "cross_source/outputs/consumer/cross_source_qualification_*.csv")
        assert result is None

    def test_returns_most_recently_modified(self, tmp_path):
        d = tmp_path / "cross_source" / "outputs" / "consumer"
        d.mkdir(parents=True, exist_ok=True)
        older = d / "cross_source_qualification_20260810.csv"
        newer = d / "cross_source_qualification_20260817.csv"
        older.write_text("a")
        import time

        time.sleep(0.01)
        newer.write_text("b")
        result = _snap.find_csv(str(tmp_path), "cross_source/outputs/consumer/cross_source_qualification_*.csv")
        assert os.path.basename(result) == newer.name


# ===========================================================================
# TestLoadQualificationCsv
# ===========================================================================

class TestLoadQualificationCsv:

    def test_returns_list_of_dicts(self, tmp_path):
        p = _qual_csv(tmp_path)
        rows = _snap.load_qualification_csv(str(p))
        assert isinstance(rows, list)
        assert isinstance(rows[0], dict)

    def test_release_field_present(self, tmp_path):
        p = _qual_csv(tmp_path)
        rows = _snap.load_qualification_csv(str(p))
        assert rows[0]["ipp_release"] == "Oct 2026"

    def test_all_rows_loaded(self, tmp_path):
        p = _qual_csv(tmp_path)
        rows = _snap.load_qualification_csv(str(p))
        assert len(rows) == 2


# ===========================================================================
# TestLoadReadinessCsv
# ===========================================================================

class TestLoadReadinessCsv:

    def test_returns_list_of_dicts(self, tmp_path):
        p = _ready_csv(tmp_path)
        rows = _snap.load_readiness_csv(str(p))
        assert isinstance(rows, list)
        assert isinstance(rows[0], dict)

    def test_release_field_present(self, tmp_path):
        p = _ready_csv(tmp_path)
        rows = _snap.load_readiness_csv(str(p))
        assert rows[0]["release"] == "Oct 2026"

    def test_includes_blank_release_row(self, tmp_path):
        """load_readiness_csv loads all rows including blank-release summary; snapshot_readiness skips it."""
        p = _ready_csv(tmp_path)
        rows = _snap.load_readiness_csv(str(p))
        assert len(rows) == 2  # both rows loaded; blank filtered later


# ===========================================================================
# TestSafeConversions
# ===========================================================================

class TestSafeConversions:

    def test_safe_float_numeric_string(self):
        assert _snap._safe_float("72.1") == pytest.approx(72.1)

    def test_safe_float_empty_returns_none(self):
        assert _snap._safe_float("") is None

    def test_safe_float_none_input(self):
        assert _snap._safe_float(None) is None

    def test_safe_int_numeric(self):
        assert _snap._safe_int("5") == 5

    def test_safe_int_empty_returns_none(self):
        assert _snap._safe_int("") is None


# ===========================================================================
# TestSnapshotQualification
# ===========================================================================

class TestSnapshotQualification:

    def test_inserts_rows(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"ipp_release": "Oct 2026", "signal": "significant_gap",
                 "ipp_completion_pct": "72.1", "jira_done_pct": "0.0",
                 "delta_pct": "72.1", "ipp_at_risk": "2"}]
        n = _snap.snapshot_qualification(conn, rows, "2026-08-17")
        assert n == 1
        result = conn.execute("SELECT ipp_release FROM qualification_history").fetchall()
        assert result[0][0] == "Oct 2026"
        conn.close()

    def test_skips_blank_release(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"ipp_release": "", "signal": "no_match",
                 "ipp_completion_pct": "", "jira_done_pct": "",
                 "delta_pct": "", "ipp_at_risk": ""}]
        n = _snap.snapshot_qualification(conn, rows, "2026-08-17")
        assert n == 0
        conn.close()

    def test_upsert_same_date_replaces(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"ipp_release": "Oct 2026", "signal": "significant_gap",
                 "ipp_completion_pct": "70.0", "jira_done_pct": "0.0",
                 "delta_pct": "70.0", "ipp_at_risk": "2"}]
        _snap.snapshot_qualification(conn, rows, "2026-08-17")
        rows[0]["ipp_completion_pct"] = "75.0"   # updated value
        _snap.snapshot_qualification(conn, rows, "2026-08-17")
        pct = conn.execute(
            "SELECT ipp_completion_pct FROM qualification_history WHERE ipp_release='Oct 2026'"
        ).fetchone()[0]
        assert pct == pytest.approx(75.0)
        conn.close()

    def test_dry_run_does_not_write(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"ipp_release": "Oct 2026", "signal": "gap",
                 "ipp_completion_pct": "70", "jira_done_pct": "0",
                 "delta_pct": "70", "ipp_at_risk": "1"}]
        n = _snap.snapshot_qualification(conn, rows, "2026-08-17", dry_run=True)
        assert n == 1
        count = conn.execute("SELECT COUNT(*) FROM qualification_history").fetchone()[0]
        assert count == 0
        conn.close()

    def test_multiple_rows_inserted(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [
            {"ipp_release": "Oct 2026", "signal": "gap",
             "ipp_completion_pct": "72", "jira_done_pct": "0",
             "delta_pct": "72", "ipp_at_risk": "2"},
            {"ipp_release": "Nov 2026", "signal": "aligned",
             "ipp_completion_pct": "50", "jira_done_pct": "48",
             "delta_pct": "2", "ipp_at_risk": "0"},
        ]
        n = _snap.snapshot_qualification(conn, rows, "2026-08-17")
        assert n == 2
        count = conn.execute("SELECT COUNT(*) FROM qualification_history").fetchone()[0]
        assert count == 2
        conn.close()


# ===========================================================================
# TestSnapshotReadiness
# ===========================================================================

class TestSnapshotReadiness:

    def test_inserts_named_release(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"release": "Oct 2026", "milestone_completion_pct": "70.0",
                 "milestone_total": "10", "milestone_at_risk": "2", "overdue_flag_count": "1"}]
        n = _snap.snapshot_readiness(conn, rows, "2026-08-17")
        assert n == 1
        result = conn.execute("SELECT release FROM readiness_history").fetchone()
        assert result[0] == "Oct 2026"
        conn.close()

    def test_skips_blank_release(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"release": "", "milestone_completion_pct": "40.0",
                 "milestone_total": "5", "milestone_at_risk": "0", "overdue_flag_count": "0"}]
        n = _snap.snapshot_readiness(conn, rows, "2026-08-17")
        assert n == 0
        conn.close()

    def test_upsert_replaces_on_same_date(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"release": "Oct 2026", "milestone_completion_pct": "70.0",
                 "milestone_total": "10", "milestone_at_risk": "2", "overdue_flag_count": "1"}]
        _snap.snapshot_readiness(conn, rows, "2026-08-17")
        rows[0]["milestone_completion_pct"] = "80.0"
        _snap.snapshot_readiness(conn, rows, "2026-08-17")
        pct = conn.execute(
            "SELECT milestone_completion_pct FROM readiness_history WHERE release='Oct 2026'"
        ).fetchone()[0]
        assert pct == pytest.approx(80.0)
        conn.close()

    def test_dry_run_does_not_write(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [{"release": "Oct 2026", "milestone_completion_pct": "70",
                 "milestone_total": "10", "milestone_at_risk": "2", "overdue_flag_count": "1"}]
        _snap.snapshot_readiness(conn, rows, "2026-08-17", dry_run=True)
        count = conn.execute("SELECT COUNT(*) FROM readiness_history").fetchone()[0]
        assert count == 0
        conn.close()

    def test_multiple_releases_inserted(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = [
            {"release": "Oct 2026", "milestone_completion_pct": "70",
             "milestone_total": "10", "milestone_at_risk": "2", "overdue_flag_count": "1"},
            {"release": "Nov 2026", "milestone_completion_pct": "50",
             "milestone_total": "8", "milestone_at_risk": "0", "overdue_flag_count": "0"},
        ]
        n = _snap.snapshot_readiness(conn, rows, "2026-08-17")
        assert n == 2
        conn.close()


# ===========================================================================
# TestGetSnapshotDates
# ===========================================================================

class TestGetSnapshotDates:

    def test_returns_dates_newest_first(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-10", "Oct 2026", "gap", 70.0, 0.0, 70.0, 2),
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        dates = _snap.get_snapshot_dates(conn, days=90)
        assert dates == ["2026-08-17", "2026-08-10"]
        conn.close()

    def test_empty_table_returns_empty(self, tmp_path):
        _, conn = _make_db(tmp_path)
        dates = _snap.get_snapshot_dates(conn, days=90)
        assert dates == []
        conn.close()

    def test_respects_days_window(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2024-01-01", "Oct 2026", "gap", 50.0, 0.0, 50.0, 0),  # very old
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),  # recent
        ])
        dates = _snap.get_snapshot_dates(conn, days=30)
        assert "2024-01-01" not in dates
        assert "2026-08-17" in dates
        conn.close()


# ===========================================================================
# TestGetHistoryRows
# ===========================================================================

class TestGetHistoryRows:

    def test_returns_rows_within_window(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
            ("2026-08-10", "Nov 2026", "aligned", 50.0, 48.0, 2.0, 0),
        ])
        rows = _snap.get_history_rows(conn, days=90)
        assert len(rows) == 2
        conn.close()

    def test_empty_table_returns_empty(self, tmp_path):
        _, conn = _make_db(tmp_path)
        rows = _snap.get_history_rows(conn, days=90)
        assert rows == []
        conn.close()

    def test_oldest_first_within_date_newest_date_first(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-10", "Oct 2026", "gap", 70.0, 0.0, 70.0, 2),
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        rows = _snap.get_history_rows(conn, days=90)
        assert rows[0][0] == "2026-08-17"   # newest run_date first
        conn.close()


# ===========================================================================
# TestExportHistoryCsv
# ===========================================================================

class TestExportHistoryCsv:

    def test_creates_csv_file(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_history_csv(conn, consumer_dir, "2026-08-17")
        assert os.path.isfile(path)
        conn.close()

    def test_filename_contains_run_date(self, tmp_path):
        _, conn = _make_db(tmp_path)
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_history_csv(conn, consumer_dir, "2026-08-17")
        assert "20260817" in os.path.basename(path)
        conn.close()

    def test_csv_has_correct_headers(self, tmp_path):
        _, conn = _make_db(tmp_path)
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_history_csv(conn, consumer_dir, "2026-08-17")
        with open(path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            assert "run_date" in reader.fieldnames
            assert "ipp_release" in reader.fieldnames
            assert "signal" in reader.fieldnames
        conn.close()

    def test_data_rows_written(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
            ("2026-08-10", "Nov 2026", "aligned", 50.0, 48.0, 2.0, 0),
        ])
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_history_csv(conn, consumer_dir, "2026-08-17", days=90)
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 2
        conn.close()


# ===========================================================================
# TestExportTrendCsv
# ===========================================================================

class TestExportTrendCsv:

    def test_creates_file(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-10", "Oct 2026", "gap", 70.0, 0.0, 70.0, 2),
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_trend_csv(conn, consumer_dir, "2026-08-17", n_runs=8)
        assert os.path.isfile(path)
        conn.close()

    def test_filename_contains_run_date(self, tmp_path):
        _, conn = _make_db(tmp_path)
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_trend_csv(conn, consumer_dir, "2026-08-17", n_runs=8)
        assert "20260817" in os.path.basename(path)
        conn.close()

    def test_empty_db_produces_header_only(self, tmp_path):
        _, conn = _make_db(tmp_path)
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_trend_csv(conn, consumer_dir, "2026-08-17", n_runs=8)
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        assert len(rows) == 1   # header only
        conn.close()

    def test_change_pts_computed_correctly(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-10", "Oct 2026", "gap", 60.0, 0.0, 60.0, 2),
            ("2026-08-17", "Oct 2026", "gap", 70.0, 0.0, 70.0, 2),
        ])
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_trend_csv(conn, consumer_dir, "2026-08-17", n_runs=8)
        with open(path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            row = next(reader)
        assert row["change_pts"] == "+10.0"
        conn.close()

    def test_one_run_produces_no_change_pts(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert_qual_rows(conn, [
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        consumer_dir = str(tmp_path / "consumer")
        path = _snap.export_trend_csv(conn, consumer_dir, "2026-08-17", n_runs=8)
        with open(path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            row = next(reader)
        assert row["change_pts"] == ""   # only one data point → no delta
        conn.close()


# ===========================================================================
# TestRunSnapshot
# ===========================================================================

class TestRunSnapshot:
    """Integration tests for run_snapshot — uses real shared_lib + temp DB."""

    def _make_root(self, tmp_path: Path) -> Path:
        """Set up a minimal Reporting/ root with qual + readiness CSVs."""
        root = tmp_path / "Reporting"
        # shared_lib needs to be importable
        shlib = root / "shared" / "scripts"
        shlib.mkdir(parents=True, exist_ok=True)
        import shutil
        real_lib = Path(__file__).parent.parent / "shared" / "scripts" / "shared_lib.py"
        shutil.copy(real_lib, shlib / "shared_lib.py")
        # Copy migration files
        mig_src = Path(__file__).parent.parent / "shared" / "migrations"
        mig_dst = root / "shared" / "migrations"
        shutil.copytree(mig_src, mig_dst)
        # Create consumer CSVs
        _qual_csv(root)
        _ready_csv(root)
        return root

    def test_dry_run_returns_row_counts_and_no_files(self, tmp_path):
        root = self._make_root(tmp_path)
        result = _snap.run_snapshot(str(root), "2026-08-17", dry_run=True)
        assert result["dry_run"] is True
        assert result["qual_rows"] > 0
        assert result["readiness_rows"] > 0
        assert result["history_csv"] == ""
        assert result["trend_csv"] == ""

    def test_live_run_creates_csv_files(self, tmp_path):
        root = self._make_root(tmp_path)
        result = _snap.run_snapshot(str(root), "2026-08-17")
        assert os.path.isfile(result["history_csv"])
        assert os.path.isfile(result["trend_csv"])

    def test_live_run_populates_db(self, tmp_path):
        root = self._make_root(tmp_path)
        _snap.run_snapshot(str(root), "2026-08-17")
        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        count = conn.execute("SELECT COUNT(*) FROM qualification_history").fetchone()[0]
        conn.close()
        assert count > 0

    def test_idempotent_second_run_same_date(self, tmp_path):
        root = self._make_root(tmp_path)
        _snap.run_snapshot(str(root), "2026-08-17")
        _snap.run_snapshot(str(root), "2026-08-17")
        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        count = conn.execute("SELECT COUNT(*) FROM qualification_history").fetchone()[0]
        conn.close()
        assert count == 2   # 2 releases, not 4

    def test_qual_csv_not_found_still_succeeds(self, tmp_path):
        root = self._make_root(tmp_path)
        # Remove the qual CSV
        for f in (root / "cross_source" / "outputs" / "consumer").glob("*.csv"):
            f.unlink()
        result = _snap.run_snapshot(str(root), "2026-08-17")
        assert result["qual_csv_found"] is False
        assert result["qual_rows"] == 0


# ===========================================================================
# TestMain
# ===========================================================================

class TestMain:

    def _make_root(self, tmp_path: Path) -> Path:
        return TestRunSnapshot()._make_root(tmp_path)

    def test_missing_root_returns_1(self, tmp_path):
        rc = _snap.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_dry_run_returns_0(self, tmp_path):
        root = self._make_root(tmp_path)
        rc = _snap.main(["--root", str(root), "--dry-run"])
        assert rc == 0

    def test_live_run_returns_0(self, tmp_path):
        root = self._make_root(tmp_path)
        rc = _snap.main(["--root", str(root), "--date", "2026-08-17"])
        assert rc == 0

    def test_custom_days_and_runs_accepted(self, tmp_path):
        root = self._make_root(tmp_path)
        rc = _snap.main(["--root", str(root), "--days", "30", "--runs", "4", "--dry-run"])
        assert rc == 0
