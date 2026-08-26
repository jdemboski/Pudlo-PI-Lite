import sqlite3
from pathlib import Path

import shared_lib

_MIGRATIONS = Path(__file__).resolve().parent.parent / "shared" / "migrations"


def _apply(conn):
    shared_lib.run_migrations(conn, _MIGRATIONS)


def test_all_three_tables_created():
    conn = sqlite3.connect(":memory:")
    _apply(conn)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "program_ops_config" in tables
    assert "program_ops_narration" in tables
    assert "program_ops_pinned_topic" in tables
    conn.close()


def test_default_config_row_seeded():
    conn = sqlite3.connect(":memory:")
    _apply(conn)
    row = conn.execute(
        "SELECT meeting_name, cadence, active, scope_releases FROM program_ops_config"
    ).fetchone()
    assert row is not None
    assert row[0] == "Program Operations"
    assert row[1] == "weekly"
    assert row[2] == 1
    assert row[3] == "[]"
    conn.close()


def test_seed_is_idempotent():
    conn = sqlite3.connect(":memory:")
    _apply(conn)
    _apply(conn)  # applying twice must not create a second row
    count = conn.execute("SELECT COUNT(*) FROM program_ops_config").fetchone()[0]
    assert count == 1
    conn.close()
