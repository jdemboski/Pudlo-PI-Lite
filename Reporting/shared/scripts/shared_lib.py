"""shared_lib.py — Platform-level utilities for the PI Enablement Lite reporting platform.

All source modules (JIRA, Smartsheet, …) import from here for:
  - Shared database path resolution
  - SQLite connection factory
  - Source registry constants

Import pattern for source modules
----------------------------------
Each source module lives at  Reporting/<source>/scripts/.
jira_shared.py inserts Reporting/shared/scripts/ onto sys.path at import time so
that JIRA scripts can reach this module without repeating the path manipulation.
Future source modules should do the same in their own *_shared.py.
"""

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Source registry identifiers
# ---------------------------------------------------------------------------
DATA_SOURCE_JIRA = "jira"
DATA_SOURCE_SMARTSHEET = "smartsheet"

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def get_reporting_root(source_module_root: str) -> str:
    """Return the Reporting/ directory given any source module's root.

    Assumes the layout:
        Reporting/
            <source>/      ← source_module_root
            shared/
    """
    return os.path.dirname(os.path.abspath(source_module_root))


def get_db_path(source_module_root: str) -> str:
    """Return the absolute path to the shared reporting database.

    The database always lives at:
        Reporting/shared/db/reporting.db

    Args:
        source_module_root: root directory of any source module
                            (e.g. Reporting/JIRA/ or Reporting/Smartsheet/)
    """
    reporting_root = get_reporting_root(source_module_root)
    return os.path.join(reporting_root, "shared", "db", "reporting.db")


def ensure_shared_db_dir(source_module_root: str) -> str:
    """Create Reporting/shared/db/ if it does not exist. Returns the db path."""
    db_path = get_db_path(source_module_root)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    return db_path


# ---------------------------------------------------------------------------
# SQLite connection factory
# ---------------------------------------------------------------------------

def open_db(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with WAL journal mode and a 30-second busy timeout.

    Callers are responsible for closing the connection.  The connection does
    NOT set row_factory so results are plain tuples — consistent with the
    existing JIRA pipeline behaviour.
    """
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


# ---------------------------------------------------------------------------
# DB migration framework
# ---------------------------------------------------------------------------

# Name of the table that tracks applied migrations.
# Chosen to avoid collision with the per-module 'schema_version' tables that
# individual pipeline scripts manage independently.
_MIGRATIONS_TABLE = "db_migrations"

# Pattern that migration filenames must match: NNNN_<description>.sql
_MIGRATION_FILE_RE = re.compile(r"^(\d{4})_.+\.sql$", re.IGNORECASE)


def get_migrations_dir(reporting_root: str) -> str:
    """Return the canonical path to ``shared/migrations/`` inside *reporting_root*."""
    return os.path.normpath(os.path.join(reporting_root, "shared", "migrations"))


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    """Create the ``db_migrations`` tracking table if it does not already exist."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_MIGRATIONS_TABLE} (
            version     INTEGER PRIMARY KEY,
            filename    TEXT    NOT NULL,
            applied_at  TEXT    NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.commit()


def run_migrations(conn: sqlite3.Connection, migrations_dir: str) -> int:
    """Apply all pending SQL migration files from *migrations_dir* in version order.

    Migration files must be named ``NNNN_<description>.sql`` where ``NNNN`` is a
    zero-padded 4-digit integer (e.g. ``0001_shared_baseline.sql``).  Files that
    do not match this pattern are silently skipped.

    Each migration is applied exactly once — already-applied versions (tracked in
    the ``db_migrations`` table) are skipped on subsequent runs.  Applying the same
    migrations directory to an existing database is therefore idempotent.

    Migration SQL is executed via ``sqlite3.Connection.executescript()``, which
    supports multi-statement SQL separated by semicolons and automatically commits
    before execution.  A version row is committed to ``db_migrations`` immediately
    after each successful migration so that a partial run leaves the database in a
    consistent, queryable state.

    Returns:
        int: number of migrations applied in this call (0 if all were already applied).

    Raises:
        sqlite3.DatabaseError: if a migration SQL script is invalid or fails.
        OSError: if a migration file cannot be read.
    """
    if not os.path.isdir(migrations_dir):
        return 0

    _ensure_migrations_table(conn)

    # Collect already-applied version numbers
    applied: set = {
        row[0] for row in conn.execute(f"SELECT version FROM {_MIGRATIONS_TABLE}")
    }

    # Discover and sort migration files
    pending: list = []
    for fname in os.listdir(migrations_dir):
        m = _MIGRATION_FILE_RE.match(fname)
        if m:
            version = int(m.group(1))
            if version not in applied:
                pending.append((version, fname))
    pending.sort()  # ascending by version number

    applied_count = 0
    for version, fname in pending:
        fpath = os.path.join(migrations_dir, fname)
        with open(fpath, encoding="utf-8") as fh:
            sql = fh.read()
        conn.executescript(sql)   # executescript issues an implicit COMMIT first
        conn.execute(
            f"INSERT INTO {_MIGRATIONS_TABLE} (version, filename) VALUES (?, ?)",
            (version, fname),
        )
        conn.commit()
        applied_count += 1

    return applied_count


def open_db_with_migrations(db_path: str, reporting_root: str) -> sqlite3.Connection:
    """Open *db_path* with WAL mode and apply any pending shared migrations.

    Convenience wrapper combining :func:`open_db` with :func:`run_migrations`.
    Use this instead of :func:`open_db` when the caller wants schema migrations
    to run automatically on first open.

    Args:
        db_path: Absolute path to the SQLite database file.
        reporting_root: Absolute path to the ``Reporting/`` directory, used to
            locate ``shared/migrations/``.

    Returns:
        An open :class:`sqlite3.Connection` with WAL mode and migrations applied.
    """
    conn = open_db(db_path)
    mdir = get_migrations_dir(reporting_root)
    n = run_migrations(conn, mdir)
    if n:
        print(f"[db] Applied {n} pending migration(s) from {os.path.relpath(mdir, reporting_root)}")
    return conn


def log_pipeline_step(
    conn: sqlite3.Connection,
    run_ts: str,
    step_id: str,
    step_label: str,
    status: str,
    exit_code=None,
    duration_s: float = 0.0,
    message: str = "",
) -> None:
    """Insert one row into ``pipeline_run_log`` for a completed orchestrator step.

    The ``pipeline_run_log`` table is created by migration 0002.  This function
    does nothing (silently) if the table does not yet exist — callers should run
    :func:`run_migrations` (or :func:`open_db_with_migrations`) before calling this.

    Args:
        conn: Open SQLite connection to reporting.db.
        run_ts: Pipeline run timestamp string, e.g. ``"2026-08-17 14:00:00 UTC"``.
        step_id: Orchestrator step ID.
        step_label: Human-readable step label.
        status: One of ``OK``, ``FAILED``, ``SKIPPED``, ``DRY-RUN``.
        exit_code: Subprocess exit code, or ``None`` for skipped / dry-run steps.
        duration_s: Wall-clock seconds the step ran.
        message: Step message or error detail.
    """
    try:
        conn.execute(
            """
            INSERT INTO pipeline_run_log
                (run_ts, step_id, step_label, status, exit_code, duration_s, message)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (run_ts, step_id, step_label, status, exit_code, duration_s, message or ""),
        )
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Table doesn't exist yet — migration hasn't run; silently skip


# ---------------------------------------------------------------------------
# Shared data-source registry helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Generic text / token utilities  (mirror of jira_shared equivalents so
# Smartsheet scripts don't need to import from the JIRA module)
# ---------------------------------------------------------------------------

def safe_token(value: str) -> str:
    """Lowercase alphanumeric slug — safe for filenames and identifiers."""
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or "unknown"


def write_json(path: str, payload) -> None:
    """Serialize *payload* as pretty-printed JSON to *path*, creating dirs as needed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)


def load_json_config(path: str):
    """Load a JSON (or UTF-8-BOM) file and return the parsed object."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


_STYLE_GUIDE_CACHE: str = ""


def load_ai_style_guide(reporting_root=None) -> str:
    """Return the contents of health_report/authoring/style_guide.md, cached after first load.

    Falls back silently to empty string so callers can always append it without guarding."""
    global _STYLE_GUIDE_CACHE
    if _STYLE_GUIDE_CACHE:
        return _STYLE_GUIDE_CACHE
    candidates = []
    if reporting_root:
        from pathlib import Path
        candidates.append(Path(reporting_root) / "health_report" / "authoring" / "style_guide.md")
    # Derive from this file's location: shared/scripts/ -> Reporting/
    from pathlib import Path
    here = Path(__file__).resolve().parent.parent.parent
    candidates.append(here / "health_report" / "authoring" / "style_guide.md")
    for p in candidates:
        if p.exists():
            try:
                _STYLE_GUIDE_CACHE = p.read_text(encoding="utf-8").strip()
                return _STYLE_GUIDE_CACHE
            except Exception:
                continue
    return ""


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    """Return the current UTC-aware datetime."""
    return datetime.now(timezone.utc)


def utc_stamp(ts: datetime = None) -> str:
    """Return a compact UTC timestamp string: YYYYMMDDTHHMMSSZ."""
    ts = ts or utc_now()
    return ts.strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

def sha256_str(value: str) -> str:
    """Return the hex SHA-256 digest of *value* encoded as UTF-8."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Flexible date / datetime parsers
# ---------------------------------------------------------------------------

_DATE_FORMATS = [
    "%m/%d/%y",             # 05/20/24
    "%m/%d/%Y",             # 05/20/2024
    "%Y-%m-%d",             # 2024-05-20
    "%d/%m/%Y",             # 20/05/2024
    "%B %d, %Y",            # May 20, 2024
    "%Y-%m-%dT%H:%M:%S",    # 2024-05-20T08:00:00 — Smartsheet Start/End Date export
                            # style (unsuffixed ISO datetime, no trailing Z, unlike
                            # last_updated_date). Found 2026-08-18: this format's
                            # absence silently nulled start_date/end_date for ~98%
                            # of live IPP rows since no prior format could ever
                            # match a 'T'-containing string.
]


def parse_date_str(value: str):
    """Parse a date string to ISO 'YYYY-MM-DD', or return None if unparseable."""
    text = (value or "").strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


_DATETIME_FORMATS = [
    "%m/%d/%y %I:%M %p",    # 08/04/26 3:43 PM  (Smartsheet export style)
    "%m/%d/%Y %I:%M %p",    # 08/04/2026 3:43 PM
    "%Y-%m-%dT%H:%M:%SZ",   # 2026-08-04T15:43:00Z
    "%Y-%m-%dT%H:%M:%S",    # 2026-08-04T15:43:00
    "%Y-%m-%d %H:%M:%S",    # 2026-08-04 15:43:00
]


def parse_datetime_str(value: str):
    """Parse a datetime string to ISO 'YYYY-MM-DDTHH:MM:SSZ', or None."""
    text = (value or "").strip()
    if not text:
        return None
    for fmt in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    # Last-resort: try date-only
    result = parse_date_str(text)
    return f"{result}T00:00:00Z" if result else None


# ---------------------------------------------------------------------------
# Shared data-source registry helpers
# ---------------------------------------------------------------------------

def register_data_source(conn: sqlite3.Connection, source_id: str, label: str) -> None:
    """Upsert a row in the data_source registry table.

    The table is created here if it does not exist so that any source module
    can call this without depending on migration order.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS data_source (
            source_id   TEXT PRIMARY KEY,
            label       TEXT NOT NULL,
            registered_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        INSERT INTO data_source (source_id, label, registered_utc)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(source_id) DO UPDATE SET
            label = excluded.label;
        """,
        (source_id, label),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# AI model registry
# ---------------------------------------------------------------------------

_AI_MODELS_CACHE: dict | None = None  # lazy-loaded once


def _load_ai_models() -> dict:
    """Load and cache shared/config/ai_models.json. Returns {} if file absent."""
    global _AI_MODELS_CACHE
    if _AI_MODELS_CACHE is None:
        _cfg_path = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "ai_models.json")
        )
        _AI_MODELS_CACHE = load_json_config(_cfg_path) if os.path.isfile(_cfg_path) else {}
    return _AI_MODELS_CACHE


def get_model(task_name: str, fallback: str = "claude-haiku-4-5-20251001") -> str:
    """Return the Claude model ID for a given task from ai_models.json.

    Task names are defined in the ``tasks`` object of shared/config/ai_models.json.
    Common names: ``extraction``, ``brief_generation``, ``escalation_scoring``,
    ``per_release_insight``.  Falls back to ``fallback`` when the config is
    missing or the task name is not found.
    """
    tasks = _load_ai_models().get("tasks", {})
    return tasks.get(task_name, {}).get("model", fallback)


def get_model_for_raid_verdict(verdict: str) -> str:
    """Return the Claude model ID to use for a RAID brief given its pre-validation verdict.

    Routing is governed by the ``raid_verdict_routing`` table in ai_models.json.
    Unrecognized verdict strings fall through to the ``brief_generation`` task.
    """
    cfg = _load_ai_models()
    routing = cfg.get("raid_verdict_routing", {})
    task_name = routing.get(verdict, "brief_generation")
    return get_model(task_name)
