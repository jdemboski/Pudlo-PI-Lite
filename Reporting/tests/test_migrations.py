"""test_migrations.py — Unit tests for the shared_lib DB migration framework.

Covers:
  - _ensure_migrations_table()
  - run_migrations()
  - get_migrations_dir()
  - open_db_with_migrations()
  - log_pipeline_step()

No real reporting.db or live pipeline needed — all tests use tmp_path.
"""

import os
import sqlite3

import pytest
import shared_lib

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _open_scratch_db(tmp_path) -> sqlite3.Connection:
    """Open a fresh in-memory-backed SQLite DB in WAL mode via shared_lib."""
    db_path = str(tmp_path / "test.db")
    return shared_lib.open_db(db_path)


def _write_migration(migrations_dir, filename: str, sql: str) -> None:
    """Write a .sql migration file into migrations_dir."""
    os.makedirs(migrations_dir, exist_ok=True)
    path = os.path.join(migrations_dir, filename)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(sql)


def _applied_versions(conn: sqlite3.Connection) -> set:
    """Return set of version integers already in db_migrations."""
    try:
        return {row[0] for row in conn.execute("SELECT version FROM db_migrations")}
    except sqlite3.OperationalError:
        return set()


# ===========================================================================
# _ensure_migrations_table
# ===========================================================================

class TestEnsureMigrationsTable:
    def test_creates_table(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        shared_lib._ensure_migrations_table(conn)
        # Confirm table exists by querying it
        rows = conn.execute("SELECT * FROM db_migrations").fetchall()
        assert rows == []
        conn.close()

    def test_idempotent_when_called_twice(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        shared_lib._ensure_migrations_table(conn)
        shared_lib._ensure_migrations_table(conn)  # must not raise
        conn.close()

    def test_table_schema_has_version_filename_applied_at(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        shared_lib._ensure_migrations_table(conn)
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(db_migrations)")}
        assert "version"    in info
        assert "filename"   in info
        assert "applied_at" in info
        conn.close()


# ===========================================================================
# get_migrations_dir
# ===========================================================================

class TestGetMigrationsDir:
    def test_returns_shared_migrations_subpath(self, tmp_path):
        result = shared_lib.get_migrations_dir(str(tmp_path))
        assert result.endswith(os.path.join("shared", "migrations"))

    def test_path_is_under_reporting_root(self, tmp_path):
        result = shared_lib.get_migrations_dir(str(tmp_path))
        assert result.startswith(str(tmp_path))

    def test_normalised_path(self, tmp_path):
        # Should not contain double separators or '..''
        result = shared_lib.get_migrations_dir(str(tmp_path))
        assert ".." not in result
        assert "//" not in result
        assert "\\\\" not in result


# ===========================================================================
# run_migrations
# ===========================================================================

class TestRunMigrations:
    def test_nonexistent_dir_returns_zero(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "no_such_dir")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 0
        conn.close()

    def test_empty_dir_returns_zero(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        os.makedirs(mdir)
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 0
        conn.close()

    def test_single_migration_applied(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 1
        # Table should now exist
        conn.execute("SELECT * FROM foo")
        conn.close()

    def test_two_migrations_applied_in_order(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        _write_migration(mdir, "0002_add_bar_col.sql",
                         "ALTER TABLE foo ADD COLUMN bar TEXT;")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 2
        # Both applied
        info = [row[1] for row in conn.execute("PRAGMA table_info(foo)")]
        assert "bar" in info
        conn.close()

    def test_higher_version_first_in_dir_still_applied_in_order(self, tmp_path):
        """OS directory listing may not be sorted — framework must sort numerically."""
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        # Write 0002 before 0001
        _write_migration(mdir, "0002_add_bar.sql",
                         "ALTER TABLE foo ADD COLUMN bar TEXT;")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 2
        conn.execute("SELECT bar FROM foo")
        conn.close()

    def test_idempotent_second_run_applies_nothing(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        shared_lib.run_migrations(conn, mdir)
        result2 = shared_lib.run_migrations(conn, mdir)
        assert result2 == 0
        conn.close()

    def test_only_new_migrations_applied_on_second_run(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        shared_lib.run_migrations(conn, mdir)  # applies 0001

        _write_migration(mdir, "0002_add_bar.sql",
                         "ALTER TABLE foo ADD COLUMN bar TEXT;")
        result2 = shared_lib.run_migrations(conn, mdir)  # should apply only 0002
        assert result2 == 1
        conn.close()

    def test_applied_versions_recorded_in_db_migrations(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        _write_migration(mdir, "0002_noop.sql", "SELECT 1;")
        shared_lib.run_migrations(conn, mdir)
        versions = _applied_versions(conn)
        assert versions == {1, 2}
        conn.close()

    def test_filename_recorded_in_db_migrations(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_create_foo.sql",
                         "CREATE TABLE IF NOT EXISTS foo (id INTEGER PRIMARY KEY);")
        shared_lib.run_migrations(conn, mdir)
        row = conn.execute("SELECT filename FROM db_migrations WHERE version=1").fetchone()
        assert row is not None
        assert row[0] == "0001_create_foo.sql"
        conn.close()

    def test_files_not_matching_pattern_skipped(self, tmp_path):
        """README.md, 99_bad.sql, schema.sql etc. must be ignored."""
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        os.makedirs(mdir)
        # These must NOT be applied
        with open(os.path.join(mdir, "README.md"), "w") as f:
            f.write("# Notes")
        with open(os.path.join(mdir, "schema.sql"), "w") as f:
            f.write("SELECT 1;")
        with open(os.path.join(mdir, "99_short.sql"), "w") as f:
            f.write("SELECT 1;")  # only 2 digits → doesn't match \d{4}
        # This one IS valid
        _write_migration(mdir, "0001_noop.sql", "SELECT 1;")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 1  # only 0001 applied
        assert _applied_versions(conn) == {1}
        conn.close()

    def test_multi_statement_migration_applied(self, tmp_path):
        """executescript() supports multi-statement SQL."""
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_multi.sql", """
            CREATE TABLE IF NOT EXISTS alpha (id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS beta  (id INTEGER PRIMARY KEY);
            CREATE INDEX IF NOT EXISTS idx_alpha ON alpha(id);
        """)
        shared_lib.run_migrations(conn, mdir)
        conn.execute("SELECT * FROM alpha")
        conn.execute("SELECT * FROM beta")
        conn.close()

    def test_invalid_sql_raises(self, tmp_path):
        """A migration with invalid SQL must propagate the error."""
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        _write_migration(mdir, "0001_bad.sql", "THIS IS NOT VALID SQL !!!;")
        with pytest.raises(Exception):
            shared_lib.run_migrations(conn, mdir)
        conn.close()

    def test_returns_count_of_applied_migrations(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = str(tmp_path / "migrations")
        for i in range(1, 6):
            _write_migration(mdir, f"{i:04d}_step{i}.sql", "SELECT 1;")
        result = shared_lib.run_migrations(conn, mdir)
        assert result == 5
        conn.close()


# ===========================================================================
# open_db_with_migrations
# ===========================================================================

class TestOpenDbWithMigrations:
    def test_returns_open_connection(self, tmp_path):
        mdir = shared_lib.get_migrations_dir(str(tmp_path))
        os.makedirs(mdir, exist_ok=True)
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db_with_migrations(db_path, str(tmp_path))
        assert isinstance(conn, sqlite3.Connection)
        conn.close()

    def test_applies_migrations_in_migrations_dir(self, tmp_path):
        mdir = shared_lib.get_migrations_dir(str(tmp_path))
        os.makedirs(mdir, exist_ok=True)
        _write_migration(mdir, "0001_create_stuff.sql",
                         "CREATE TABLE IF NOT EXISTS stuff (x TEXT);")
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db_with_migrations(db_path, str(tmp_path))
        conn.execute("SELECT * FROM stuff")
        conn.close()

    def test_wal_mode_enabled(self, tmp_path):
        mdir = shared_lib.get_migrations_dir(str(tmp_path))
        os.makedirs(mdir, exist_ok=True)
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db_with_migrations(db_path, str(tmp_path))
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode == "wal"
        conn.close()

    def test_idempotent_on_second_open(self, tmp_path):
        mdir = shared_lib.get_migrations_dir(str(tmp_path))
        os.makedirs(mdir, exist_ok=True)
        _write_migration(mdir, "0001_noop.sql", "SELECT 1;")
        db_path = str(tmp_path / "test.db")
        conn1 = shared_lib.open_db_with_migrations(db_path, str(tmp_path))
        conn1.close()
        conn2 = shared_lib.open_db_with_migrations(db_path, str(tmp_path))
        # Should not raise and should not re-apply migration
        versions = _applied_versions(conn2)
        assert versions == {1}
        conn2.close()


# ===========================================================================
# log_pipeline_step
# ===========================================================================

class TestLogPipelineStep:
    def _setup(self, tmp_path) -> sqlite3.Connection:
        """Open a DB with migrations (creates pipeline_run_log via 0002)."""
        mdir = shared_lib.get_migrations_dir(str(tmp_path))
        # Write the two real migration files into the temp migrations dir
        real_mdir = os.path.normpath(
            os.path.join(os.path.dirname(__file__), "..", "shared", "migrations")
        )
        os.makedirs(mdir, exist_ok=True)
        for fname in os.listdir(real_mdir):
            if fname.endswith(".sql"):
                src = os.path.join(real_mdir, fname)
                dst = os.path.join(mdir, fname)
                with open(src, encoding="utf-8") as f:
                    content = f.read()
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(content)
        db_path = str(tmp_path / "test.db")
        return shared_lib.open_db_with_migrations(db_path, str(tmp_path))

    def test_inserts_row_into_pipeline_run_log(self, tmp_path):
        conn = self._setup(tmp_path)
        shared_lib.log_pipeline_step(
            conn, "2026-08-17 14:00:00 UTC", "jira", "JIRA Pipeline", "OK",
            exit_code=0, duration_s=4.2, message="",
        )
        row = conn.execute("SELECT * FROM pipeline_run_log").fetchone()
        assert row is not None
        conn.close()

    def test_all_fields_stored_correctly(self, tmp_path):
        conn = self._setup(tmp_path)
        shared_lib.log_pipeline_step(
            conn, "2026-08-17 14:00:00 UTC", "qualify", "Cross-Source Qualification",
            "FAILED", exit_code=1, duration_s=12.5, message="Exit code 1.",
        )
        row = conn.execute(
            "SELECT run_ts, step_id, step_label, status, exit_code, duration_s, message "
            "FROM pipeline_run_log WHERE step_id='qualify'"
        ).fetchone()
        assert row[0] == "2026-08-17 14:00:00 UTC"
        assert row[1] == "qualify"
        assert row[2] == "Cross-Source Qualification"
        assert row[3] == "FAILED"
        assert row[4] == 1
        assert abs(row[5] - 12.5) < 0.01
        assert row[6] == "Exit code 1."
        conn.close()

    def test_null_exit_code_allowed(self, tmp_path):
        conn = self._setup(tmp_path)
        shared_lib.log_pipeline_step(
            conn, "2026-08-17 14:00:00 UTC", "ss_extract", "SS Extract", "SKIPPED",
            exit_code=None,
        )
        row = conn.execute(
            "SELECT exit_code FROM pipeline_run_log WHERE step_id='ss_extract'"
        ).fetchone()
        assert row[0] is None
        conn.close()

    def test_silent_when_table_missing(self, tmp_path):
        """log_pipeline_step must not raise if pipeline_run_log doesn't exist."""
        conn = _open_scratch_db(tmp_path)
        # No migrations run → table does not exist
        shared_lib.log_pipeline_step(
            conn, "2026-08-17 14:00:00 UTC", "step_x", "Step X", "OK"
        )  # Must not raise
        conn.close()

    def test_multiple_rows_per_run(self, tmp_path):
        conn = self._setup(tmp_path)
        for step_id in ("jira", "ss_pipeline", "qualify"):
            shared_lib.log_pipeline_step(
                conn, "2026-08-17 14:00:00 UTC", step_id, step_id.upper(), "OK"
            )
        count = conn.execute("SELECT COUNT(*) FROM pipeline_run_log").fetchone()[0]
        assert count == 3
        conn.close()


# ===========================================================================
# Live migration files smoke test
# ===========================================================================

class TestLiveMigrationFiles:
    """Verify the real migration SQL files in shared/migrations/ apply cleanly."""

    def _real_mdir(self) -> str:
        return os.path.normpath(
            os.path.join(os.path.dirname(__file__), "..", "shared", "migrations")
        )

    def test_migrations_directory_exists(self):
        assert os.path.isdir(self._real_mdir())

    def test_migration_files_present(self):
        mdir = self._real_mdir()
        sql_files = [f for f in os.listdir(mdir) if f.endswith(".sql")]
        assert len(sql_files) >= 2, "Expected at least 0001 and 0002 migration files"

    def test_all_live_migrations_apply_cleanly(self, tmp_path):
        """Apply all real migration files to a fresh DB — must not raise."""
        conn = _open_scratch_db(tmp_path)
        mdir = self._real_mdir()
        n = shared_lib.run_migrations(conn, mdir)
        assert n >= 2  # at least 0001 and 0002
        # data_source table from 0001
        conn.execute("SELECT * FROM data_source")
        # pipeline_run_log table from 0002
        conn.execute("SELECT * FROM pipeline_run_log")
        conn.close()

    def test_live_migrations_idempotent(self, tmp_path):
        conn = _open_scratch_db(tmp_path)
        mdir = self._real_mdir()
        shared_lib.run_migrations(conn, mdir)
        # Second pass must apply 0 additional migrations
        n2 = shared_lib.run_migrations(conn, mdir)
        assert n2 == 0
        conn.close()

    def test_migration_filenames_match_pattern(self):
        import re
        pattern = re.compile(r"^\d{4}_.+\.sql$", re.IGNORECASE)
        mdir = self._real_mdir()
        for fname in os.listdir(mdir):
            if not fname.endswith(".sql"):
                continue
            assert pattern.match(fname), (
                f"Migration file '{fname}' does not match NNNN_<description>.sql pattern"
            )
