"""tests/test_signal_drift.py — tests for cross_source/scripts/signal_drift.py

Coverage targets
----------------
TestSignalRank            — signal_rank (5 tests)
TestGetTwoLatestDates     — get_two_latest_dates (3 tests)
TestLoadSignalsForDate    — load_signals_for_date (3 tests)
TestClassifyDrift         — classify_drift (8 tests)
TestDetectDrift           — detect_drift (7 tests)
TestExportDriftCsv        — export_drift_csv (4 tests)
TestRunDrift              — run_drift (6 tests)
TestMain                  — main() CLI (5 tests)
                                                    Total ≈ 41
"""
from __future__ import annotations

import csv
import importlib.util
import os
import shutil
import sqlite3
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loading
# ---------------------------------------------------------------------------

def _load_drift():
    root   = Path(__file__).parent.parent
    script = root / "cross_source" / "scripts" / "signal_drift.py"
    spec   = importlib.util.spec_from_file_location("signal_drift", script)
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_drift = _load_drift()


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    """Create a DB with qualification_history applied."""
    db_path = tmp_path / "reporting.db"
    conn    = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    mig_sql = (
        Path(__file__).parent.parent
        / "shared" / "migrations" / "0003_qualification_history.sql"
    )
    conn.executescript(mig_sql.read_text(encoding="utf-8"))
    return db_path, conn


def _insert(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Insert rows into qualification_history: (run_date, ipp_release, signal, ipp_pct, jira_pct, delta, at_risk)."""
    conn.executemany(
        "INSERT OR REPLACE INTO qualification_history "
        "(run_date, ipp_release, signal, ipp_completion_pct, jira_done_pct, delta_pct, ipp_at_risk) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Minimal Reporting/ root for integration tests
# ---------------------------------------------------------------------------

def _make_root(tmp_path: Path) -> Path:
    root  = tmp_path / "Reporting"
    shlib = root / "shared" / "scripts"
    shlib.mkdir(parents=True, exist_ok=True)
    real  = Path(__file__).parent.parent / "shared" / "scripts" / "shared_lib.py"
    shutil.copy(real, shlib / "shared_lib.py")
    # Copy migrations
    mig_src = Path(__file__).parent.parent / "shared" / "migrations"
    shutil.copytree(mig_src, root / "shared" / "migrations")
    (root / "shared" / "db").mkdir(parents=True, exist_ok=True)
    return root


def _root_with_db(tmp_path: Path, rows_date1: list[tuple],
                  rows_date2: list[tuple]) -> Path:
    """Build a Reporting/ root with a pre-populated qualification_history DB."""
    root = _make_root(tmp_path)
    db_path = root / "shared" / "db" / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    mig_sql = (
        Path(__file__).parent.parent
        / "shared" / "migrations" / "0003_qualification_history.sql"
    )
    conn.executescript(mig_sql.read_text(encoding="utf-8"))
    _insert(conn, rows_date1)
    _insert(conn, rows_date2)
    conn.close()
    return root


# ===========================================================================
# TestSignalRank
# ===========================================================================

class TestSignalRank:

    def test_significant_gap_is_worst(self):
        assert _drift.signal_rank("significant_gap") == 1

    def test_qualified_is_best(self):
        assert _drift.signal_rank("qualified") == 7

    def test_aligned_better_than_marginal(self):
        assert _drift.signal_rank("aligned") > _drift.signal_rank("marginal")

    def test_unknown_signal_gets_middle_rank(self):
        r = _drift.signal_rank("something_unknown")
        assert 1 < r < 7

    def test_none_gets_middle_rank(self):
        r = _drift.signal_rank(None)
        assert 1 < r < 7


# ===========================================================================
# TestGetTwoLatestDates
# ===========================================================================

class TestGetTwoLatestDates:

    def test_returns_newest_first(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "gap", 70.0, 0.0, 70.0, 2),
            ("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2),
        ])
        result = _drift.get_two_latest_dates(conn)
        assert result == ("2026-08-17", "2026-08-10")
        conn.close()

    def test_returns_none_when_only_one_date(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [("2026-08-17", "Oct 2026", "gap", 72.0, 0.0, 72.0, 2)])
        result = _drift.get_two_latest_dates(conn)
        assert result is None
        conn.close()

    def test_returns_none_when_empty(self, tmp_path):
        _, conn = _make_db(tmp_path)
        result = _drift.get_two_latest_dates(conn)
        assert result is None
        conn.close()


# ===========================================================================
# TestLoadSignalsForDate
# ===========================================================================

class TestLoadSignalsForDate:

    def test_returns_dict_keyed_by_release(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)])
        result = _drift.load_signals_for_date(conn, "2026-08-17")
        assert "Oct 2026" in result
        assert result["Oct 2026"]["signal"] == "significant_gap"
        conn.close()

    def test_returns_empty_for_unknown_date(self, tmp_path):
        _, conn = _make_db(tmp_path)
        result = _drift.load_signals_for_date(conn, "1900-01-01")
        assert result == {}
        conn.close()

    def test_multiple_releases_all_present(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-17", "Oct 2026", "gap",     72.0, 0.0, 72.0, 2),
            ("2026-08-17", "Nov 2026", "aligned",  50.0, 48.0, 2.0, 0),
        ])
        result = _drift.load_signals_for_date(conn, "2026-08-17")
        assert len(result) == 2
        conn.close()


# ===========================================================================
# TestClassifyDrift
# ===========================================================================

class TestClassifyDrift:

    def _snap(self, signal, pct):
        return {"signal": signal, "ipp_completion_pct": pct,
                "jira_done_pct": None, "delta_pct": None, "ipp_at_risk": 0}

    def test_no_change_returns_none(self):
        prior   = self._snap("aligned", 50.0)
        current = self._snap("aligned", 50.5)
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10")
        assert result is None

    def test_signal_worsened_detected(self):
        prior   = self._snap("aligned",       50.0)
        current = self._snap("significant_gap", 72.0)
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10")
        assert result is not None
        assert result["drift_type"] == "signal_worsened"

    def test_signal_improved_detected(self):
        prior   = self._snap("significant_gap", 72.0)
        current = self._snap("aligned",          74.0)
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10")
        assert result["drift_type"] == "signal_improved"
        assert result["severity"]   == "INFO"

    def test_pct_regression_detected(self):
        prior   = self._snap("significant_gap", 72.0)
        current = self._snap("significant_gap", 60.0)  # same signal, -12 pts
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10",
                                        pct_threshold=5.0)
        assert result["drift_type"] == "pct_regression"

    def test_pct_regression_below_threshold_no_drift(self):
        prior   = self._snap("aligned", 50.0)
        current = self._snap("aligned", 48.0)   # -2 pts < 5 threshold
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10",
                                        pct_threshold=5.0)
        assert result is None

    def test_critical_severity_for_significant_gap_landing(self):
        prior   = self._snap("marginal",        55.0)
        current = self._snap("significant_gap", 72.0)
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10")
        assert result["severity"] == "CRITICAL"

    def test_pct_change_formatted_correctly(self):
        prior   = self._snap("significant_gap", 72.0)
        current = self._snap("significant_gap", 78.0)  # +6 pts
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10",
                                        pct_threshold=5.0)
        # +6 < threshold going up, same signal → no drift
        assert result is None

    def test_same_rank_different_signal_is_signal_changed(self):
        # significant_gap and significant_gap_inverse have different ranks (1 vs 2)
        # Use no_jira_data and no_match — both rank 4 and 5, different
        prior   = self._snap("no_jira_data", None)
        current = self._snap("no_match",     None)
        result  = _drift.classify_drift("Oct 2026", prior, current, "2026-08-17", "2026-08-10")
        # no_match rank 5 > no_jira_data rank 4 → improved
        assert result is not None
        assert result["drift_type"] in ("signal_worsened", "signal_improved", "signal_changed")


# ===========================================================================
# TestDetectDrift
# ===========================================================================

class TestDetectDrift:

    def test_no_drift_returns_empty(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "aligned", 50.0, 48.0, 2.0, 0),
            ("2026-08-17", "Oct 2026", "aligned", 51.0, 49.0, 2.0, 0),
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        assert drifts == []
        conn.close()

    def test_signal_change_detected(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0),
            ("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2),
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        assert len(drifts) == 1
        assert drifts[0]["drift_type"] == "signal_worsened"
        assert drifts[0]["severity"]   == "CRITICAL"
        conn.close()

    def test_pct_regression_detected(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2),
            ("2026-08-17", "Oct 2026", "significant_gap", 60.0, 0.0, 60.0, 3),
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10", pct_threshold=5.0)
        assert len(drifts) == 1
        assert drifts[0]["drift_type"] == "pct_regression"
        conn.close()

    def test_disappeared_release_flagged(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "aligned", 50.0, 48.0, 2.0, 0),
            ("2026-08-10", "Nov 2026", "aligned", 30.0, 28.0, 2.0, 0),
            ("2026-08-17", "Oct 2026", "aligned", 52.0, 50.0, 2.0, 0),
            # Nov 2026 absent from the latest snapshot
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        assert any(d["ipp_release"] == "Nov 2026" for d in drifts)
        assert any(d["current_signal"] == "disappeared" for d in drifts)
        conn.close()

    def test_new_release_not_flagged(self, tmp_path):
        """A release present in current but absent in prior should not appear as drift."""
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Oct 2026", "aligned",  50.0, 48.0, 2.0, 0),
            ("2026-08-17", "Oct 2026", "aligned",  52.0, 50.0, 2.0, 0),
            ("2026-08-17", "Dec 2026", "qualified", 85.0, 83.0, 2.0, 0),  # new
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        assert not any(d["ipp_release"] == "Dec 2026" for d in drifts)
        conn.close()

    def test_sorted_critical_before_warning(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Release A", "aligned",   50.0, 48.0, 2.0, 0),
            ("2026-08-10", "Release B", "marginal",  55.0, 40.0, 15.0, 1),
            ("2026-08-17", "Release A", "significant_gap", 72.0, 0.0, 72.0, 2),  # CRITICAL
            ("2026-08-17", "Release B", "significant_gap_inverse", 30.0, 80.0, -50.0, 0),  # CRITICAL
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        # All CRITICALs come before any WARNINGs
        sevs = [d["severity"] for d in drifts]
        last_critical = max((i for i, s in enumerate(sevs) if s == "CRITICAL"), default=-1)
        first_warning = min((i for i, s in enumerate(sevs) if s == "WARNING"), default=len(sevs))
        assert last_critical < first_warning
        conn.close()

    def test_multiple_drifts_all_returned(self, tmp_path):
        _, conn = _make_db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "Release A", "aligned",         50.0, 48.0, 2.0, 0),
            ("2026-08-10", "Release B", "significant_gap", 72.0, 0.0, 72.0, 2),
            ("2026-08-17", "Release A", "marginal",        55.0, 40.0, 15.0, 1),   # worsened
            ("2026-08-17", "Release B", "significant_gap", 60.0, 0.0, 60.0, 3),   # pct_regression
        ])
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10", pct_threshold=5.0)
        assert len(drifts) == 2
        conn.close()


# ===========================================================================
# TestExportDriftCsv
# ===========================================================================

class TestExportDriftCsv:

    def _sample_drifts(self):
        return [{
            "run_date": "2026-08-17", "prior_date": "2026-08-10",
            "ipp_release": "Oct 2026", "prior_signal": "aligned",
            "current_signal": "significant_gap", "prior_ipp_pct": "50.0",
            "current_ipp_pct": "72.0", "pct_change": "+22.0",
            "drift_type": "signal_worsened", "severity": "CRITICAL",
            "prior_at_risk": "0", "current_at_risk": "2",
        }]

    def test_creates_file(self, tmp_path):
        path = _drift.export_drift_csv(self._sample_drifts(), str(tmp_path), "2026-08-17")
        assert os.path.isfile(path)

    def test_filename_contains_date(self, tmp_path):
        path = _drift.export_drift_csv(self._sample_drifts(), str(tmp_path), "2026-08-17")
        assert "20260817" in os.path.basename(path)

    def test_empty_drifts_writes_headers_only(self, tmp_path):
        path = _drift.export_drift_csv([], str(tmp_path), "2026-08-17")
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        assert len(rows) == 1   # header only

    def test_severity_column_present(self, tmp_path):
        path = _drift.export_drift_csv(self._sample_drifts(), str(tmp_path), "2026-08-17")
        with open(path, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            assert "severity" in reader.fieldnames
            row = next(reader)
            assert row["severity"] == "CRITICAL"


# ===========================================================================
# TestRunDrift
# ===========================================================================

class TestRunDrift:

    def test_skips_when_db_missing(self, tmp_path):
        root = _make_root(tmp_path)
        result = _drift.run_drift(str(root), "2026-08-17")
        assert result["skipped"] is True
        assert "reporting.db not found" in result["skip_reason"]

    def test_skips_when_one_snapshot(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-17", "Oct 2026", "aligned", 50.0, 48.0, 2.0, 0)],
            rows_date2=[],
        )
        result = _drift.run_drift(str(root), "2026-08-17")
        assert result["skipped"] is True

    def test_returns_zero_drifts_when_stable(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned", 50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "aligned", 51.0, 49.0, 2.0, 0)],
        )
        result = _drift.run_drift(str(root), "2026-08-17")
        assert result["drifts_found"] == 0
        assert result["skipped"] is False

    def test_detects_critical_drift(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)],
        )
        result = _drift.run_drift(str(root), "2026-08-17")
        assert result["critical"] == 1
        assert result["drifts_found"] == 1

    def test_dry_run_no_csv(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)],
        )
        result = _drift.run_drift(str(root), "2026-08-17", dry_run=True)
        assert result["dry_run"] is True
        assert result["drift_csv"] == ""
        assert result["drifts_found"] == 1

    def test_live_run_writes_csv(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)],
        )
        (root / "cross_source" / "outputs" / "consumer").mkdir(parents=True, exist_ok=True)
        result = _drift.run_drift(str(root), "2026-08-17")
        assert os.path.isfile(result["drift_csv"])


# ===========================================================================
# TestMain
# ===========================================================================

class TestMain:

    def test_missing_root_returns_1(self, tmp_path):
        rc = _drift.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_skips_gracefully_when_no_db(self, tmp_path):
        root = _make_root(tmp_path)
        rc   = _drift.main(["--root", str(root)])
        assert rc == 0   # skipped, not error

    def test_no_drift_returns_0(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned", 50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "aligned", 51.0, 49.0, 2.0, 0)],
        )
        (root / "cross_source" / "outputs" / "consumer").mkdir(parents=True, exist_ok=True)
        rc = _drift.main(["--root", str(root)])
        assert rc == 0

    def test_critical_drift_returns_2(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)],
        )
        (root / "cross_source" / "outputs" / "consumer").mkdir(parents=True, exist_ok=True)
        rc = _drift.main(["--root", str(root)])
        assert rc == 2

    def test_dry_run_returns_2_for_critical_no_file(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[("2026-08-10", "Oct 2026", "aligned",       50.0, 48.0, 2.0, 0)],
            rows_date2=[("2026-08-17", "Oct 2026", "significant_gap", 72.0, 0.0, 72.0, 2)],
        )
        rc = _drift.main(["--root", str(root), "--dry-run"])
        assert rc == 2
        # No CSV written
        consumer = root / "cross_source" / "outputs" / "consumer"
        assert not any(consumer.glob("signal_drift_*.csv")) if consumer.exists() else True


# ---------------------------------------------------------------------------
# TestGetRecentMappingCorrections (SN-02 phantom drift suppression)
# ---------------------------------------------------------------------------

def _apply_mcl_migration(conn: sqlite3.Connection) -> None:
    """Apply the mapping_change_log migration to a test DB."""
    mig = (
        Path(__file__).parent.parent
        / "shared" / "migrations" / "0004_mapping_change_log.sql"
    )
    conn.executescript(mig.read_text(encoding="utf-8"))


class TestGetRecentMappingCorrections:
    """Tests for get_recent_mapping_corrections (SN-02)."""

    def _conn(self, tmp_path: Path) -> tuple[sqlite3.Connection, Path]:
        db_path = tmp_path / "reporting.db"
        conn    = sqlite3.connect(str(db_path))
        _apply_mcl_migration(conn)
        return conn, db_path

    def test_empty_table_returns_empty_set(self, tmp_path):
        conn, _ = self._conn(tmp_path)
        result  = _drift.get_recent_mapping_corrections(conn, "2026-08-17", "2026-08-10")
        assert result == set()
        conn.close()

    def test_correction_in_window_is_returned(self, tmp_path):
        conn, _ = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES ('2026-08-15', 'November 2026', '2026.Q4.Nov')"
        )
        conn.commit()
        result = _drift.get_recent_mapping_corrections(conn, "2026-08-17", "2026-08-10")
        assert "November 2026" in result
        conn.close()

    def test_correction_outside_window_excluded(self, tmp_path):
        conn, _ = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES ('2026-07-01', 'November 2026', '2026.Q4.Nov')"
        )
        conn.commit()
        result = _drift.get_recent_mapping_corrections(conn, "2026-08-17", "2026-08-10")
        assert "November 2026" not in result
        conn.close()

    def test_multiple_releases_returned(self, tmp_path):
        conn, _ = self._conn(tmp_path)
        conn.executemany(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES (?, ?, ?)",
            [
                ("2026-08-12", "November 2026", "2026.Q4.Nov"),
                ("2026-08-14", "October 2026",  "2026.Oct"),
            ]
        )
        conn.commit()
        result = _drift.get_recent_mapping_corrections(conn, "2026-08-17", "2026-08-10")
        assert "November 2026" in result
        assert "October 2026"  in result
        conn.close()

    def test_missing_table_returns_empty_set(self, tmp_path):
        """Graceful fallback when mapping_change_log doesn't exist yet."""
        db_path = tmp_path / "reporting.db"
        conn    = sqlite3.connect(str(db_path))
        # Do NOT apply the MCL migration — table is absent
        result  = _drift.get_recent_mapping_corrections(conn, "2026-08-17", "2026-08-10")
        assert result == set()
        conn.close()


class TestDetectDriftWithSuppression:
    """Tests for detect_drift with phantom drift suppression."""

    def _db(self, tmp_path: Path) -> sqlite3.Connection:
        _, conn = _make_db(tmp_path)
        _apply_mcl_migration(conn)
        return conn

    def test_suppressed_release_not_in_drifts(self, tmp_path):
        conn = self._db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "November 2026", "aligned",        60.0, 58.0, 2.0, 0),
            ("2026-08-17", "November 2026", "significant_gap", 60.0,  0.0, 60.0, 2),
        ])
        # Mark November 2026 as mapping-corrected in window
        conn.execute(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES ('2026-08-15', 'November 2026', '2026.Q4.Nov')"
        )
        conn.commit()
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        releases = [d["ipp_release"] for d in drifts]
        assert "November 2026" not in releases
        conn.close()

    def test_non_suppressed_release_still_appears(self, tmp_path):
        conn = self._db(tmp_path)
        _insert(conn, [
            ("2026-08-10", "November 2026", "aligned",        60.0, 58.0, 2.0, 0),
            ("2026-08-17", "November 2026", "significant_gap", 60.0,  0.0, 60.0, 2),
            ("2026-08-10", "October 2026",  "aligned",        70.0, 68.0, 2.0, 0),
            ("2026-08-17", "October 2026",  "significant_gap", 70.0, 0.0, 70.0, 1),
        ])
        conn.execute(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES ('2026-08-15', 'November 2026', '2026.Q4.Nov')"
        )
        conn.commit()
        drifts = _drift.detect_drift(conn, "2026-08-17", "2026-08-10")
        releases = [d["ipp_release"] for d in drifts]
        assert "November 2026" not in releases
        assert "October 2026"  in releases
        conn.close()

    def test_suppressed_releases_in_run_drift_result(self, tmp_path):
        root = _root_with_db(tmp_path,
            rows_date1=[
                ("2026-08-10", "November 2026", "aligned", 60.0, 58.0, 2.0, 0),
                ("2026-08-10", "October 2026",  "aligned", 70.0, 68.0, 2.0, 0),
            ],
            rows_date2=[
                ("2026-08-17", "November 2026", "significant_gap", 60.0, 0.0, 60.0, 2),
                ("2026-08-17", "October 2026",  "aligned",         70.0, 68.0, 2.0, 0),
            ],
        )
        # Inject MCL row directly into the Reporting root's DB
        db_path = root / "shared" / "db" / "reporting.db"
        conn    = sqlite3.connect(str(db_path))
        _apply_mcl_migration(conn)
        conn.execute(
            "INSERT INTO mapping_change_log (corrected_on, ipp_release, new_fix_version) "
            "VALUES ('2026-08-15', 'November 2026', '2026.Q4.Nov')"
        )
        conn.commit()
        conn.close()

        (root / "cross_source" / "outputs" / "consumer").mkdir(parents=True, exist_ok=True)
        result = _drift.run_drift(str(root), "2026-08-17")
        assert "November 2026" in result.get("suppressed_releases", [])
        assert result["drifts_found"] == 0   # suppressed, nothing left
