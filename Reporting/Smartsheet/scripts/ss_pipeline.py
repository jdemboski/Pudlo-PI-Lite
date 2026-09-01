"""ss_pipeline.py — IPP ingestion engine for PI Enablement Lite.

Reads a CSV extract produced by ss_api_extract.py, canonicalises every row
into a CanonicalIPPRow, persists current + historical state into the shared
SQLite database, tracks field-level changes between runs, and writes a set of
consumer CSVs for downstream reporting.

Usage
-----
    python ss_pipeline.py --root <Reporting/Smartsheet> --mode ingest
    python ss_pipeline.py --root <Reporting/Smartsheet> --mode validate-config

Modes
-----
    ingest          Read latest extract → validate → persist → write outputs
    validate-config Check config structure without touching the DB or extract
"""

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

# Sentinel import — optional; sentinel diff is best-effort
try:
    _SENTINEL_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
    if _SENTINEL_SCRIPTS not in sys.path:
        sys.path.insert(0, _SENTINEL_SCRIPTS)
    from ss_schema_sentinel import (
        load_impact_registry as _load_impact_registry,
    )
    from ss_schema_sentinel import (
        run_sentinel as _run_sentinel,
    )
    _HAS_SENTINEL = True
except ImportError:
    _HAS_SENTINEL = False

from release_normalizer import (  # noqa: E402
    load_release_mapping_config,
    sync_release_mapping,
)
from ss_shared import (  # noqa: E402
    ARCHIVE_EXCLUDED,
    DATA_SOURCE_SMARTSHEET,
    DEPTH_CLUSTER,
    DEPTH_MILESTONE,
    DEPTH_SUBTASK,
    STATUS_AT_RISK,
    STATUS_COMPLETE,
    STATUS_NOT_APPLICABLE,
    TERMINAL_STATUSES,
    CanonicalIPPRow,
    build_canonical_row,
    get_db_path,
    load_ss_config,
    open_db,
    register_data_source,
    safe_token,
    utc_now,
    write_json,
)

# ---------------------------------------------------------------------------
# DB schema — IPP tables (additive; never touches JIRA tables)
# ---------------------------------------------------------------------------

_SS_SCHEMA_VERSION = "ss_1.0.0"


def init_db(db_path: str) -> sqlite3.Connection:
    """Open the shared DB and create IPP tables if they don't exist.

    This function is intentionally additive: it issues only
    CREATE TABLE IF NOT EXISTS statements so existing JIRA tables and data
    are never touched.
    """
    conn = open_db(db_path)

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_ingest_batch (
            batch_id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_ts_utc            TEXT    NOT NULL,
            run_type              TEXT    NOT NULL,
            client                TEXT    NOT NULL,
            account               TEXT    NOT NULL,
            source_file_path      TEXT    NOT NULL,
            file_hash             TEXT    NOT NULL,
            raw_row_count         INTEGER NOT NULL,
            live_row_count        INTEGER NOT NULL,
            excluded_archive_count INTEGER NOT NULL,
            inserted_count        INTEGER NOT NULL DEFAULT 0,
            updated_count         INTEGER NOT NULL DEFAULT 0,
            unchanged_count       INTEGER NOT NULL DEFAULT 0,
            status                TEXT    NOT NULL
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_ipp_row_current (
            row_id                TEXT    NOT NULL,
            client                TEXT    NOT NULL,
            account               TEXT    NOT NULL,
            parent_id             TEXT,
            activity              TEXT,
            release               TEXT,
            team_responsible      TEXT,
            activity_owner        TEXT,
            depth                 TEXT,
            depth_level           INTEGER,
            status                TEXT,
            start_date            TEXT,
            end_date              TEXT,
            project_milestone     TEXT,
            percent_complete      REAL,
            duration              TEXT,
            workstreams_json      TEXT,
            flags                 TEXT,
            archive               TEXT,
            tracking_a            INTEGER,
            predecessor_raw       TEXT,
            links_raw             TEXT,
            jira_issue_keys_json  TEXT,
            update_owner          TEXT,
            last_updated_by       TEXT,
            last_updated_date     TEXT,
            row_hash              TEXT    NOT NULL,
            extras_json           TEXT,
            first_seen_batch_id   INTEGER NOT NULL,
            last_seen_batch_id    INTEGER NOT NULL,
            PRIMARY KEY (row_id, client, account),
            FOREIGN KEY (first_seen_batch_id) REFERENCES ss_ingest_batch(batch_id),
            FOREIGN KEY (last_seen_batch_id)  REFERENCES ss_ingest_batch(batch_id)
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_ipp_row_history (
            history_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            row_id          TEXT    NOT NULL,
            client          TEXT    NOT NULL,
            account         TEXT    NOT NULL,
            batch_id        INTEGER NOT NULL,
            snapshot_ts_utc TEXT    NOT NULL,
            row_hash        TEXT    NOT NULL,
            is_current      INTEGER NOT NULL DEFAULT 0,
            payload_json    TEXT    NOT NULL,
            FOREIGN KEY (batch_id) REFERENCES ss_ingest_batch(batch_id)
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_ipp_row_change (
            change_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            row_id          TEXT    NOT NULL,
            client          TEXT    NOT NULL,
            account         TEXT    NOT NULL,
            batch_id        INTEGER NOT NULL,
            changed_at_utc  TEXT    NOT NULL,
            change_type     TEXT    NOT NULL,
            field_name      TEXT    NOT NULL,
            old_value       TEXT,
            new_value       TEXT,
            FOREIGN KEY (batch_id) REFERENCES ss_ingest_batch(batch_id)
        );
        """
    )

    # Indexes for common query patterns
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_current_release "
        "ON ss_ipp_row_current (client, account, release);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_current_depth "
        "ON ss_ipp_row_current (client, account, depth_level);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_current_status "
        "ON ss_ipp_row_current (client, account, status);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_current_milestone "
        "ON ss_ipp_row_current (client, account, project_milestone);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_history_row "
        "ON ss_ipp_row_history (row_id, client, account);"
    )

    conn.commit()

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_extract_fingerprint (
            fingerprint_id          INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id                INTEGER NOT NULL,
            client                  TEXT    NOT NULL,
            account                 TEXT    NOT NULL,
            column_names_json       TEXT    NOT NULL,
            column_signatures_json  TEXT    NOT NULL,
            release_set_json        TEXT    NOT NULL,
            release_counts_json     TEXT    NOT NULL DEFAULT '{}',
            row_count               INTEGER NOT NULL,
            live_row_count          INTEGER NOT NULL,
            purge_count             INTEGER NOT NULL DEFAULT 0,
            depth_distribution_json TEXT,
            orphan_pct              REAL    NOT NULL DEFAULT 0.0,
            created_at              TEXT    NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_change_ledger (
            ledger_id             INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id              INTEGER NOT NULL,
            client                TEXT    NOT NULL,
            account               TEXT    NOT NULL,
            detected_at           TEXT    NOT NULL,
            change_type           TEXT    NOT NULL,
            impact_class          TEXT    NOT NULL,
            confidence_score      REAL,
            old_value             TEXT,
            new_value             TEXT,
            details_json          TEXT    NOT NULL DEFAULT '{}',
            plain_language_text   TEXT    NOT NULL DEFAULT '',
            affected_reports_json TEXT    NOT NULL DEFAULT '[]',
            status                TEXT    NOT NULL DEFAULT 'pending_ack',
            acknowledged_by       TEXT,
            acknowledged_at       TEXT,
            resolution_notes      TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ss_schema_mapping_override (
            override_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            client            TEXT    NOT NULL,
            account           TEXT    NOT NULL,
            internal_field    TEXT    NOT NULL,
            sheet_column      TEXT    NOT NULL,
            original_column   TEXT    NOT NULL,
            ledger_id         INTEGER,
            confidence_score  REAL    NOT NULL,
            applied_at        TEXT    NOT NULL,
            applied_batch_id  INTEGER NOT NULL,
            is_active         INTEGER NOT NULL DEFAULT 1,
            UNIQUE (client, account, internal_field)
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_change_ledger_batch "
        "ON ss_change_ledger (client, account, batch_id);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ss_change_ledger_status "
        "ON ss_change_ledger (client, account, status);"
    )

    # Register this source and record schema version
    register_data_source(conn, DATA_SOURCE_SMARTSHEET, "Smartsheet IPP")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version "
        "(version TEXT PRIMARY KEY, applied_utc TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_version (version, applied_utc) "
        "VALUES (?, datetime('now'));",
        (_SS_SCHEMA_VERSION,),
    )
    conn.commit()

    return conn


# ---------------------------------------------------------------------------
# CSV reading
# ---------------------------------------------------------------------------

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_extract_csv(extract_path: str) -> tuple:
    """Read the extract CSV.

    Returns:
        (headers, rows) where rows is a list of {header: value} dicts.
    """
    if not os.path.exists(extract_path):
        raise RuntimeError(f"Extract file not found: {extract_path}")
    with open(extract_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        headers = reader.fieldnames or []
        rows = list(reader)
    return headers, rows


def resolve_latest_extract(extracts_dir: str) -> str:
    """Return the path to the most-recently written CSV in extracts_dir."""
    files = [
        os.path.join(extracts_dir, f)
        for f in os.listdir(extracts_dir)
        if f.lower().endswith(".csv") and not f.startswith(".")
    ]
    if not files:
        raise RuntimeError(f"No extract CSV files found in: {extracts_dir}")
    return max(files, key=os.path.getmtime)


# ---------------------------------------------------------------------------
# Row canonicalisation
# ---------------------------------------------------------------------------

_SS_META_COLS = {"_ss_row_id", "_ss_parent_id", "_ss_modified_at", "_ss_created_at"}


def build_extras_columns(headers: list, col_map: dict) -> list:
    """Return headers that are not covered by col_map and not SS metadata cols."""
    mapped_titles = set(col_map.values())
    return [h for h in headers if h not in mapped_titles and h not in _SS_META_COLS]


def canonicalise_rows(
    csv_rows: list,
    col_map: dict,
    extras_columns: list,
) -> list:
    """Convert a list of raw CSV row dicts to CanonicalIPPRow objects.

    Rows where archive == ARCHIVE_EXCLUDED are silently skipped (belt-and-
    suspenders guard; extract should have already removed them).
    """
    canonical: list = []
    archive_col = col_map.get("archive", "Archive")
    skipped_archive = 0

    for raw in csv_rows:
        archive_val = (raw.get(archive_col) or "").strip()
        if archive_val == ARCHIVE_EXCLUDED:
            skipped_archive += 1
            continue

        row_id    = (raw.get("_ss_row_id") or "").strip()
        parent_id = (raw.get("_ss_parent_id") or "").strip() or None

        if not row_id:
            continue  # malformed row — no ID

        # Build cells dict from all non-metadata CSV columns
        cells = {k: v for k, v in raw.items() if k not in _SS_META_COLS}

        row = build_canonical_row(row_id, parent_id, cells, col_map, extras_columns)
        canonical.append(row)

    if skipped_archive:
        print(f"  Canonicalise: {skipped_archive} rows skipped (Archive=Y guard).")

    return canonical


# ---------------------------------------------------------------------------
# DB persistence helpers
# ---------------------------------------------------------------------------

def _row_to_db_dict(row: CanonicalIPPRow, client: str, account: str) -> dict:
    """Convert a CanonicalIPPRow to the dict used for DB upserts."""
    return {
        "row_id":               row.row_id,
        "client":               client,
        "account":              account,
        "parent_id":            row.parent_id,
        "activity":             row.activity,
        "release":              row.release,
        "team_responsible":     row.team_responsible,
        "activity_owner":       row.activity_owner,
        "depth":                row.depth,
        "depth_level":          row.depth_level,
        "status":               row.status,
        "start_date":           row.start_date,
        "end_date":             row.end_date,
        "project_milestone":    row.project_milestone,
        "percent_complete":     row.percent_complete,
        "duration":             row.duration,
        "workstreams_json":     json.dumps(list(row.workstreams)),
        "flags":                row.flags,
        "archive":              row.archive,
        "tracking_a":           1 if row.tracking_a else 0,
        "predecessor_raw":      row.predecessor_raw,
        "links_raw":            row.links_raw,
        "jira_issue_keys_json": json.dumps(list(row.jira_issue_keys)),
        "update_owner":         row.update_owner,
        "last_updated_by":      row.last_updated_by,
        "last_updated_date":    row.last_updated_date,
        "row_hash":             row.row_hash,
        "extras_json":          row.extras_json,
    }


# Fields we track for change events (excludes hashes and audit metadata)
_TRACKED_FIELDS = [
    "activity", "release", "team_responsible", "activity_owner",
    "depth", "depth_level", "status",
    "start_date", "end_date", "project_milestone",
    "percent_complete", "duration", "workstreams_json",
    "flags", "archive", "tracking_a",
    "predecessor_raw", "links_raw", "jira_issue_keys_json",
    "update_owner", "last_updated_by", "last_updated_date",
]


def _detect_changes(old_row: tuple, new_d: dict, col_names: list) -> list:
    """Return a list of (field_name, old_value, new_value) for changed fields."""
    old_d = dict(zip(col_names, old_row))
    changes = []
    for field in _TRACKED_FIELDS:
        old_v = str(old_d.get(field) or "")
        new_v = str(new_d.get(field) or "")
        if old_v != new_v:
            changes.append((field, old_v, new_v))
    return changes


_CURRENT_COLS = [
    "row_id", "client", "account", "parent_id",
    "activity", "release", "team_responsible", "activity_owner",
    "depth", "depth_level", "status",
    "start_date", "end_date", "project_milestone",
    "percent_complete", "duration", "workstreams_json",
    "flags", "archive", "tracking_a",
    "predecessor_raw", "links_raw", "jira_issue_keys_json",
    "update_owner", "last_updated_by", "last_updated_date",
    "row_hash", "extras_json",
    "first_seen_batch_id", "last_seen_batch_id",
]


def upsert_rows(
    conn: sqlite3.Connection,
    canonical_rows: list,
    batch_id: int,
    client: str,
    account: str,
    run_ts: datetime,
    show_stopper_fields: list = None,
) -> dict:
    """Persist a list of CanonicalIPPRow objects into the shared DB.

    For each row:
      - NEW:       INSERT into ss_ipp_row_current + ss_ipp_row_history
      - CHANGED:   UPDATE ss_ipp_row_current + INSERT history snapshot + change events
      - UNCHANGED: Update last_seen_batch_id only

    If show_stopper_fields is provided, blank values for those fields are
    back-filled from the most recent history snapshot (carry-forward for
    SHOW_STOPPER column removals).  Applied at the DB dict level so the
    frozen CanonicalIPPRow dataclass is never mutated.

    Returns a stats dict with counts of each outcome.
    """
    run_ts_iso = run_ts.isoformat()
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "errors": 0}

    for row in canonical_rows:
        try:
            d = _row_to_db_dict(row, client, account)

            # Carry-forward: fill blank SHOW_STOPPER fields from last-known history
            if show_stopper_fields:
                history_snap = conn.execute(
                    "SELECT payload_json FROM ss_ipp_row_history "
                    "WHERE row_id = ? AND client = ? AND account = ? AND is_current = 1",
                    (row.row_id, client, account),
                ).fetchone()
                if history_snap:
                    try:
                        prev_payload = json.loads(history_snap[0])
                        carried = False
                        for field in show_stopper_fields:
                            if not d.get(field) and field in prev_payload:
                                d[field] = prev_payload[field]
                                carried = True
                        if carried:
                            # Tag extras_json so downstream knows data is incomplete
                            try:
                                extras = json.loads(d.get("extras_json") or "{}")
                            except Exception:
                                extras = {}
                            extras["_data_incomplete"] = True
                            d["extras_json"] = json.dumps(extras, ensure_ascii=False)
                    except Exception:
                        pass

            # Check existing
            existing = conn.execute(
                "SELECT " + ", ".join(_CURRENT_COLS) + " "
                "FROM ss_ipp_row_current "
                "WHERE row_id = ? AND client = ? AND account = ?",
                (row.row_id, client, account),
            ).fetchone()

            if existing is None:
                # ---- NEW ROW ----
                conn.execute(
                    "INSERT INTO ss_ipp_row_current ("
                    + ", ".join(_CURRENT_COLS) + ") VALUES ("
                    + ", ".join(["?"] * len(_CURRENT_COLS)) + ")",
                    [d.get(c) for c in _CURRENT_COLS[:-2]] + [batch_id, batch_id],
                )
                conn.execute(
                    "INSERT INTO ss_ipp_row_history "
                    "(row_id, client, account, batch_id, snapshot_ts_utc, row_hash, is_current, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    (
                        row.row_id, client, account, batch_id,
                        run_ts_iso, row.row_hash,
                        json.dumps(d),
                    ),
                )
                stats["inserted"] += 1

            else:
                existing_hash = existing[_CURRENT_COLS.index("row_hash")]

                if existing_hash == row.row_hash:
                    # ---- UNCHANGED — bump last_seen ----
                    conn.execute(
                        "UPDATE ss_ipp_row_current "
                        "SET last_seen_batch_id = ? "
                        "WHERE row_id = ? AND client = ? AND account = ?",
                        (batch_id, row.row_id, client, account),
                    )
                    stats["unchanged"] += 1

                else:
                    # ---- CHANGED ----
                    changes = _detect_changes(existing, d, _CURRENT_COLS)

                    # Update current
                    set_cols = [c for c in _CURRENT_COLS
                                if c not in ("row_id", "client", "account", "first_seen_batch_id")]
                    conn.execute(
                        "UPDATE ss_ipp_row_current SET "
                        + ", ".join(f"{c} = ?" for c in set_cols)
                        + " WHERE row_id = ? AND client = ? AND account = ?",
                        [d.get(c) if c != "last_seen_batch_id" else batch_id
                         for c in set_cols]
                        + [row.row_id, client, account],
                    )

                    # Mark old history rows as not current
                    conn.execute(
                        "UPDATE ss_ipp_row_history SET is_current = 0 "
                        "WHERE row_id = ? AND client = ? AND account = ?",
                        (row.row_id, client, account),
                    )

                    # Insert new history snapshot
                    conn.execute(
                        "INSERT INTO ss_ipp_row_history "
                        "(row_id, client, account, batch_id, snapshot_ts_utc, row_hash, is_current, payload_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                        (
                            row.row_id, client, account, batch_id,
                            run_ts_iso, row.row_hash,
                            json.dumps(d),
                        ),
                    )

                    # Insert per-field change events
                    for field_name, old_v, new_v in changes:
                        conn.execute(
                            "INSERT INTO ss_ipp_row_change "
                            "(row_id, client, account, batch_id, changed_at_utc, "
                            " change_type, field_name, old_value, new_value) "
                            "VALUES (?, ?, ?, ?, ?, 'UPDATE', ?, ?, ?)",
                            (row.row_id, client, account, batch_id, run_ts_iso,
                             field_name, old_v, new_v),
                        )

                    stats["updated"] += 1

        except Exception as exc:
            stats["errors"] += 1
            print(f"  [warn] Row {row.row_id} failed: {exc}")
            continue

    conn.commit()
    return stats


# ---------------------------------------------------------------------------
# Ghost-row purge
# ---------------------------------------------------------------------------

def purge_absent_rows(
    conn: sqlite3.Connection,
    batch_id: int,
    client: str,
    account: str,
    run_ts_iso: str,
    run_type: str = "full",
) -> int:
    """Remove rows from ss_ipp_row_current that were not seen in this batch.

    After upsert_rows completes, every row present in the Smartsheet extract
    has its last_seen_batch_id updated to batch_id.  Any row with an older
    last_seen_batch_id was absent from the extract — it no longer exists in
    Smartsheet (deleted or its row ID changed).  These ghost rows are hard-
    deleted here so they cannot surface in consumer outputs.

    The audit trail is preserved: history snapshots are marked is_current=0
    and a DELETE change event is recorded for each purged row.

    Only safe for full extracts: an incremental run sees a partial row set,
    so absent rows are NOT ghosts.  Guard here prevents data loss if
    incremental mode is ever fully implemented.

    Returns the number of rows purged.
    """
    if run_type != "full":
        print(
            f"  [ss_pipeline] Skipping ghost-row purge — run_type='{run_type}' "
            "(purge is only safe for full extracts)",
            flush=True,
        )
        return 0

    ghost_rows = conn.execute(
        "SELECT row_id FROM ss_ipp_row_current "
        "WHERE client = ? AND account = ? AND last_seen_batch_id != ?",
        (client, account, batch_id),
    ).fetchall()

    if not ghost_rows:
        return 0

    # Mark their history snapshots as no longer current
    conn.execute(
        "UPDATE ss_ipp_row_history SET is_current = 0 "
        "WHERE client = ? AND account = ? "
        "  AND row_id IN ("
        "    SELECT row_id FROM ss_ipp_row_current "
        "    WHERE client = ? AND account = ? AND last_seen_batch_id != ?"
        "  )",
        (client, account, client, account, batch_id),
    )

    # Record a DELETED change event for each ghost row
    for (row_id,) in ghost_rows:
        conn.execute(
            "INSERT INTO ss_ipp_row_change "
            "(row_id, client, account, batch_id, changed_at_utc, "
            " change_type, field_name, old_value, new_value) "
            "VALUES (?, ?, ?, ?, ?, 'DELETE', 'row', 'present', 'absent')",
            (row_id, client, account, batch_id, run_ts_iso),
        )

    # Hard-delete from current
    conn.execute(
        "DELETE FROM ss_ipp_row_current "
        "WHERE client = ? AND account = ? AND last_seen_batch_id != ?",
        (client, account, batch_id),
    )
    conn.commit()

    return len(ghost_rows)


# ---------------------------------------------------------------------------
# Schema sentinel helpers
# ---------------------------------------------------------------------------

def load_mapping_overrides(conn: sqlite3.Connection, client: str, account: str) -> dict:
    """Return active DB-driven column mapping overrides as {internal_field: sheet_column}."""
    rows = conn.execute(
        "SELECT internal_field, sheet_column FROM ss_schema_mapping_override "
        "WHERE client = ? AND account = ? AND is_active = 1",
        (client, account),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def merge_col_map(json_col_map: dict, overrides: dict) -> dict:
    """Merge DB overrides into the JSON config col_map; overrides win."""
    merged = dict(json_col_map)
    merged.update(overrides)
    return merged


def persist_fingerprint(
    conn: sqlite3.Connection,
    batch_id: int,
    client: str,
    account: str,
    fp: dict,
    run_ts_iso: str,
) -> int:
    """Insert a fingerprint record and return its fingerprint_id."""
    conn.execute(
        "INSERT INTO ss_extract_fingerprint "
        "(batch_id, client, account, column_names_json, column_signatures_json, "
        " release_set_json, release_counts_json, row_count, live_row_count, "
        " purge_count, depth_distribution_json, orphan_pct, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            batch_id, client, account,
            json.dumps(fp.get("column_names", [])),
            json.dumps(fp.get("column_signatures", {})),
            json.dumps(fp.get("release_set", [])),
            json.dumps(fp.get("release_counts", {})),
            fp.get("row_count", 0),
            fp.get("live_row_count", 0),
            fp.get("purge_count", 0),
            json.dumps(fp.get("depth_distribution", {})),
            fp.get("orphan_pct", 0.0),
            run_ts_iso,
        ),
    )
    conn.commit()
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def write_ledger_entries(
    conn: sqlite3.Connection,
    batch_id: int,
    client: str,
    account: str,
    changes: list,
    run_ts_iso: str,
) -> None:
    """Persist change events to ss_change_ledger."""
    for c in changes:
        conn.execute(
            "INSERT INTO ss_change_ledger "
            "(batch_id, client, account, detected_at, change_type, impact_class, "
            " confidence_score, old_value, new_value, details_json, "
            " plain_language_text, affected_reports_json, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id, client, account, run_ts_iso,
                c["change_type"], c["impact_class"],
                c.get("confidence_score"),
                c.get("old_value"), c.get("new_value"),
                json.dumps(c.get("details", {})),
                c.get("plain_language_text", ""),
                json.dumps(c.get("affected_reports", [])),
                c.get("status", "pending_ack"),
            ),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Consumer CSV outputs
# ---------------------------------------------------------------------------

def _write_csv(path: str, rows: list, fieldnames: list) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def build_consumer_outputs(
    root: str,
    client: str,
    account: str,
    conn: sqlite3.Connection,
) -> dict:
    """Generate all IPP consumer CSVs from the current DB state.

    Returns a dict mapping output name → (path, row_count).
    """
    consumer_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(consumer_dir, exist_ok=True)
    c_tok = safe_token(client)
    a_tok = safe_token(account)
    outputs: dict = {}

    base_filter = "client = ? AND account = ? AND (archive IS NULL OR archive = 'Pending')"
    params      = (client, account)

    # -----------------------------------------------------------------------
    # 1. Release readiness — one row per release
    # -----------------------------------------------------------------------
    _terminal_list = ",".join(f"'{s}'" for s in sorted(TERMINAL_STATUSES))

    rr_sql = f"""
        SELECT
            release,
            SUM(CASE WHEN depth_level = {DEPTH_MILESTONE} THEN 1 ELSE 0 END) AS milestone_total,
            SUM(CASE WHEN depth_level = {DEPTH_MILESTONE} AND status = '{STATUS_COMPLETE}' THEN 1 ELSE 0 END) AS milestone_complete,
            SUM(CASE WHEN depth_level = {DEPTH_MILESTONE} AND status = '{STATUS_AT_RISK}' THEN 1 ELSE 0 END) AS milestone_at_risk,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   THEN 1 ELSE 0 END) AS subtask_total,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   AND status = '{STATUS_COMPLETE}' THEN 1 ELSE 0 END) AS subtask_complete,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   AND status = '{STATUS_AT_RISK}'  THEN 1 ELSE 0 END) AS subtask_at_risk,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   AND status = 'Not Started'       THEN 1 ELSE 0 END) AS subtask_not_started,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   AND status = 'In Progress'       THEN 1 ELSE 0 END) AS subtask_in_progress,
            SUM(CASE WHEN depth_level = {DEPTH_MILESTONE} AND status NOT IN ({_terminal_list})
                     AND flags IS NOT NULL AND flags != '' THEN 1 ELSE 0 END) AS overdue_flag_count,
            SUM(CASE WHEN depth_level = {DEPTH_SUBTASK}   AND status NOT IN ({_terminal_list})
                     AND flags IS NOT NULL AND flags != '' THEN 1 ELSE 0 END) AS subtask_overdue_flag_count,
            SUM(CASE WHEN depth_level = {DEPTH_MILESTONE} AND status IN ({_terminal_list})
                     AND flags IS NOT NULL AND flags != '' THEN 1 ELSE 0 END) AS stale_flag_count
        FROM ss_ipp_row_current
        WHERE {base_filter}
        GROUP BY release
        ORDER BY release
    """
    # NB: overdue_flag_count is scoped to milestones only (depth_level =
    # DEPTH_MILESTONE), excluding terminal statuses (Complete/Not Applicable),
    # so it means "milestones that are both still open AND late." Previously
    # it summed any non-empty `flags` regardless of status or depth level —
    # which is wrong twice over: (1) it mixed in subtasks, producing an
    # impossible "119 of 111 milestones overdue," and (2) Smartsheet's
    # `flags` column is a stale delay-note that isn't cleared when a row is
    # marked Complete/Not Applicable, so a finished milestone could still
    # read as "overdue." Confirmed live: October 2026 had 10 flagged
    # milestones but only 3 were actually still open — the other 7 were
    # Complete/Not Applicable rows carrying a leftover flag from before they
    # closed out. stale_flag_count exposes that leftover-flag count
    # separately so it isn't just silently dropped.
    # subtask_overdue_flag_count is exposed separately so surfaces that
    # display the milestone count can still mention subtasks via tooltip.
    rr_rows_raw = conn.execute(rr_sql, params).fetchall()
    rr_cols = [
        "release",
        "milestone_total", "milestone_complete", "milestone_at_risk",
        "subtask_total", "subtask_complete", "subtask_at_risk",
        "subtask_not_started", "subtask_in_progress",
        "overdue_flag_count", "subtask_overdue_flag_count", "stale_flag_count",
        "milestone_completion_pct", "subtask_completion_pct",
    ]
    rr_rows = []
    for r in rr_rows_raw:
        d = dict(zip(rr_cols[:12], r))
        m_tot  = d["milestone_total"] or 0
        s_tot  = d["subtask_total"] or 0
        d["milestone_completion_pct"] = (
            round(d["milestone_complete"] / m_tot * 100, 1) if m_tot else None
        )
        d["subtask_completion_pct"] = (
            round(d["subtask_complete"] / s_tot * 100, 1) if s_tot else None
        )
        rr_rows.append(d)
    path = os.path.join(consumer_dir, f"ss_ipp_release_readiness_{c_tok}_{a_tok}.csv")
    outputs["release_readiness"] = (path, _write_csv(path, rr_rows, rr_cols))

    # -----------------------------------------------------------------------
    # 2. Milestone status — one row per (release, project_milestone, team) + rollup
    # -----------------------------------------------------------------------
    ms_sql = f"""
        SELECT
            release,
            project_milestone,
            team_responsible,
            activity                AS milestone_activity,
            status                  AS milestone_status,
            start_date,
            end_date,
            flags                   AS milestone_flags,
            archive,
            SUM(CASE WHEN depth_level IN ({DEPTH_CLUSTER},{DEPTH_SUBTASK}) THEN 1 ELSE 0 END) AS child_total,
            SUM(CASE WHEN depth_level IN ({DEPTH_CLUSTER},{DEPTH_SUBTASK}) AND status = '{STATUS_COMPLETE}' THEN 1 ELSE 0 END) AS child_complete,
            SUM(CASE WHEN depth_level IN ({DEPTH_CLUSTER},{DEPTH_SUBTASK}) AND status = '{STATUS_AT_RISK}'  THEN 1 ELSE 0 END) AS child_at_risk,
            SUM(CASE WHEN depth_level IN ({DEPTH_CLUSTER},{DEPTH_SUBTASK}) AND status = 'Not Started'       THEN 1 ELSE 0 END) AS child_not_started,
            SUM(CASE WHEN depth_level IN ({DEPTH_CLUSTER},{DEPTH_SUBTASK}) AND flags IS NOT NULL AND flags != '' THEN 1 ELSE 0 END) AS child_overdue_count
        FROM ss_ipp_row_current
        WHERE {base_filter}
          AND depth_level >= {DEPTH_MILESTONE}
        GROUP BY release, project_milestone, team_responsible
        ORDER BY release, project_milestone, team_responsible
    """
    ms_cols = [
        "release", "project_milestone", "team_responsible",
        "milestone_activity", "milestone_status",
        "start_date", "end_date", "milestone_flags", "archive",
        "child_total", "child_complete", "child_at_risk",
        "child_not_started", "child_overdue_count",
        "child_completion_pct",
    ]
    ms_rows_raw = conn.execute(ms_sql, params).fetchall()
    ms_rows = []
    for r in ms_rows_raw:
        d = dict(zip(ms_cols[:-1], r))
        c_tot = d["child_total"] or 0
        d["child_completion_pct"] = (
            round(d["child_complete"] / c_tot * 100, 1) if c_tot else None
        )
        ms_rows.append(d)
    path = os.path.join(consumer_dir, f"ss_ipp_milestone_status_{c_tok}_{a_tok}.csv")
    outputs["milestone_status"] = (path, _write_csv(path, ms_rows, ms_cols))

    # -----------------------------------------------------------------------
    # 3. At-risk / overdue — active rows flagged or At Risk status
    # -----------------------------------------------------------------------
    ar_sql = f"""
        SELECT
            row_id, release, project_milestone, team_responsible, activity_owner,
            activity, depth, depth_level, status, start_date, end_date,
            flags, archive, jira_issue_keys_json
        FROM ss_ipp_row_current
        WHERE {base_filter}
          AND status NOT IN ('{STATUS_COMPLETE}', '{STATUS_NOT_APPLICABLE}')
          AND (status = '{STATUS_AT_RISK}' OR (flags IS NOT NULL AND flags != ''))
        ORDER BY release, project_milestone, team_responsible
    """
    ar_cols = [
        "row_id", "release", "project_milestone", "team_responsible", "activity_owner",
        "activity", "depth", "depth_level", "status", "start_date", "end_date",
        "flags", "archive", "jira_issue_keys_json",
    ]
    ar_rows = [dict(zip(ar_cols, r)) for r in conn.execute(ar_sql, params).fetchall()]
    path = os.path.join(consumer_dir, f"ss_ipp_at_risk_overdue_{c_tok}_{a_tok}.csv")
    outputs["at_risk_overdue"] = (path, _write_csv(path, ar_rows, ar_cols))

    # -----------------------------------------------------------------------
    # 4. Accountability gaps — active non-terminal rows with no activity owner
    # -----------------------------------------------------------------------
    ag_sql = f"""
        SELECT
            row_id, release, project_milestone, team_responsible,
            activity, depth, depth_level, status, start_date, end_date, archive
        FROM ss_ipp_row_current
        WHERE {base_filter}
          AND (activity_owner IS NULL OR activity_owner = '')
          AND depth_level IN ({DEPTH_MILESTONE}, {DEPTH_SUBTASK})
          AND status NOT IN ('{STATUS_COMPLETE}', '{STATUS_NOT_APPLICABLE}')
        ORDER BY release, project_milestone, team_responsible
    """
    ag_cols = [
        "row_id", "release", "project_milestone", "team_responsible",
        "activity", "depth", "depth_level", "status", "start_date", "end_date", "archive",
    ]
    ag_rows = [dict(zip(ag_cols, r)) for r in conn.execute(ag_sql, params).fetchall()]
    path = os.path.join(consumer_dir, f"ss_ipp_accountability_gaps_{c_tok}_{a_tok}.csv")
    outputs["accountability_gaps"] = (path, _write_csv(path, ag_rows, ag_cols))

    # -----------------------------------------------------------------------
    # 5. Workstream progress — one row per (workstream × release)
    #    Milestones assigned to multiple workstreams appear in each workstream.
    #    Rows with no workstream appear under "(unassigned)".
    # -----------------------------------------------------------------------
    ws_src_sql = f"""
        SELECT release, workstreams_json, status, flags, archive
        FROM ss_ipp_row_current
        WHERE {base_filter}
          AND depth_level = {DEPTH_MILESTONE}
        ORDER BY release
    """
    ws_src_rows = conn.execute(ws_src_sql, params).fetchall()

    # Aggregate: keyed by (workstream, release)
    _WS_TERMINAL = {STATUS_COMPLETE, STATUS_NOT_APPLICABLE}
    _WS_UNASSIGNED = "(unassigned)"
    ws_agg: dict = {}  # (ws, release) → {"total":0,"terminal":0,"at_risk":0,...}

    def _ws_key_init():
        return {
            "total": 0, "terminal": 0, "in_progress": 0,
            "at_risk": 0, "not_started": 0, "overdue": 0, "archive_pending": 0,
        }

    for rel, wj, status, flags, archive in ws_src_rows:
        try:
            ws_list = json.loads(wj) if wj else []
        except Exception:
            ws_list = []
        if not ws_list:
            ws_list = [_WS_UNASSIGNED]
        for ws in ws_list:
            key = (ws, rel or "")
            if key not in ws_agg:
                ws_agg[key] = _ws_key_init()
            d = ws_agg[key]
            d["total"] += 1
            if status in _WS_TERMINAL:
                d["terminal"] += 1
            elif status == STATUS_AT_RISK:
                d["at_risk"] += 1
            elif status == "In Progress":
                d["in_progress"] += 1
            elif status == "Not Started":
                d["not_started"] += 1
            if flags:
                d["overdue"] += 1
            if archive == "Pending":
                d["archive_pending"] += 1

    wp_cols = [
        "workstream", "release",
        "total_milestones", "terminal_milestones", "completion_pct",
        "in_progress", "at_risk", "not_started",
        "overdue_milestones", "archive_pending_milestones",
    ]
    wp_rows = []
    for (ws, rel), agg in sorted(ws_agg.items()):
        pct = round(agg["terminal"] / agg["total"] * 100, 1) if agg["total"] else None
        wp_rows.append({
            "workstream":                ws,
            "release":                   rel,
            "total_milestones":          agg["total"],
            "terminal_milestones":       agg["terminal"],
            "completion_pct":            pct,
            "in_progress":               agg["in_progress"],
            "at_risk":                   agg["at_risk"],
            "not_started":               agg["not_started"],
            "overdue_milestones":        agg["overdue"],
            "archive_pending_milestones": agg["archive_pending"],
        })
    path = os.path.join(consumer_dir, f"ss_ipp_workstream_progress_{c_tok}_{a_tok}.csv")
    outputs["workstream_progress"] = (path, _write_csv(path, wp_rows, wp_cols))

    # -----------------------------------------------------------------------
    # 6. Team progress — one row per (team_responsible × release)
    # -----------------------------------------------------------------------
    tp_sql = f"""
        SELECT
            COALESCE(NULLIF(team_responsible,''), '(unassigned)') AS team,
            release,
            COUNT(*)                                              AS total_milestones,
            SUM(CASE WHEN status IN ('{STATUS_COMPLETE}','{STATUS_NOT_APPLICABLE}')
                     THEN 1 ELSE 0 END)                          AS terminal_milestones,
            SUM(CASE WHEN status = 'In Progress' THEN 1 ELSE 0 END) AS in_progress,
            SUM(CASE WHEN status = '{STATUS_AT_RISK}' THEN 1 ELSE 0 END) AS at_risk,
            SUM(CASE WHEN status = 'Not Started' THEN 1 ELSE 0 END) AS not_started,
            SUM(CASE WHEN flags IS NOT NULL AND flags != ''
                     THEN 1 ELSE 0 END)                          AS overdue_milestones,
            SUM(CASE WHEN archive = 'Pending' THEN 1 ELSE 0 END) AS archive_pending_milestones
        FROM ss_ipp_row_current
        WHERE {base_filter}
          AND depth_level = {DEPTH_MILESTONE}
        GROUP BY team, release
        ORDER BY team, release
    """
    tp_cols = [
        "team_responsible", "release",
        "total_milestones", "terminal_milestones", "completion_pct",
        "in_progress", "at_risk", "not_started",
        "overdue_milestones", "archive_pending_milestones",
    ]
    tp_rows_raw = conn.execute(tp_sql, params).fetchall()
    tp_rows = []
    for row in tp_rows_raw:
        d = dict(zip(tp_cols[:4] + tp_cols[5:], row))   # skip completion_pct (index 4)
        tot = d.get("total_milestones", 0) or 0
        trm = d.get("terminal_milestones", 0) or 0
        d["completion_pct"] = round(trm / tot * 100, 1) if tot else None
        tp_rows.append({col: d.get(col) for col in tp_cols})
    path = os.path.join(consumer_dir, f"ss_ipp_team_progress_{c_tok}_{a_tok}.csv")
    outputs["team_progress"] = (path, _write_csv(path, tp_rows, tp_cols))

    return outputs


# ---------------------------------------------------------------------------
# Artifact manifest
# ---------------------------------------------------------------------------

def write_artifact_manifest(
    root: str,
    client: str,
    account: str,
    outputs: dict,
    batch_id: int,
    run_ts: datetime,
    stats: dict,
    pending_ack: bool = False,
) -> str:
    """Write latest_ss_artifacts_{client}_{account}.json to outputs/consumer/."""
    consumer_dir = os.path.join(root, "outputs", "consumer")
    c_tok = safe_token(client)
    a_tok = safe_token(account)
    manifest_path = os.path.join(
        consumer_dir, f"latest_ss_artifacts_{c_tok}_{a_tok}.json"
    )
    payload = {
        "run_ts_utc":  run_ts.isoformat(),
        "batch_id":    batch_id,
        "client":      client,
        "account":     account,
        "stats":       stats,
        "pending_ack": pending_ack,
        "artifacts":   {
            name: {"path": path, "row_count": count}
            for name, (path, count) in outputs.items()
        },
    }
    write_json(manifest_path, payload)
    return manifest_path


# ---------------------------------------------------------------------------
# Directory setup
# ---------------------------------------------------------------------------

def ensure_dirs(root: str) -> None:
    for sub in ("Extracts", "Extracts_Archive", "outputs/consumer", "outputs/insight"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------

def validate_config(cfg: dict) -> dict:
    """Return {errors: [...], warnings: [...]} for the engagement config."""
    errors, warnings = [], []

    required_top = ["source", "client", "account", "api", "sheet", "column_mappings"]
    for key in required_top:
        if key not in cfg:
            errors.append(f"Missing required config key: '{key}'")

    api = cfg.get("api", {})
    if not api.get("token_env_var"):
        errors.append("api.token_env_var is required.")

    sheet = cfg.get("sheet", {})
    if not sheet.get("sheet_id_env_var") and not sheet.get("sheet_id"):
        errors.append("sheet must have sheet_id_env_var or sheet_id.")

    col_map = cfg.get("column_mappings", {})
    required_cols = ["activity", "release", "depth", "status", "archive"]
    for col in required_cols:
        if col not in col_map:
            warnings.append(f"column_mappings missing recommended field: '{col}'")

    return {"errors": errors, "warnings": warnings}


# ---------------------------------------------------------------------------
# Main pipeline orchestration
# ---------------------------------------------------------------------------

def run_pipeline(args) -> dict:
    """Full pipeline: read extract → canonicalise → persist → outputs → manifest."""
    root = os.path.abspath(args.root)
    ensure_dirs(root)

    cfg = load_ss_config(root)
    client  = cfg.get("client",  "unknown_client")
    account = cfg.get("account", "unknown_account")

    # --- validate-config mode ---
    if args.mode == "validate-config":
        result = validate_config(cfg)
        print(json.dumps(result, indent=2))
        if result["errors"]:
            raise RuntimeError(f"{len(result['errors'])} config error(s) found.")
        return result

    col_map       = cfg.get("column_mappings", {})
    outputs_cfg   = cfg.get("outputs", {})
    extracts_dir  = os.path.join(root, outputs_cfg.get("extracts_dir", "Extracts"))

    # --- resolve extract file ---
    if hasattr(args, "extract") and args.extract:
        extract_path = os.path.abspath(args.extract)
    else:
        extract_path = resolve_latest_extract(extracts_dir)

    print(f"[ss_pipeline] Extract: {extract_path}")

    # --- read CSV ---
    headers, csv_rows = read_extract_csv(extract_path)
    file_hash = sha256_file(extract_path)
    raw_count = len(csv_rows)
    print(f"  CSV: {raw_count} rows, {len(headers)} columns")

    # --- canonicalise ---
    extras_columns = build_extras_columns(headers, col_map)
    canonical_rows = canonicalise_rows(csv_rows, col_map, extras_columns)
    live_count = len(canonical_rows)
    excluded_count = raw_count - live_count
    print(f"  Canonical: {live_count} rows ({excluded_count} archive-excluded)")

    # --- DB ---
    db_path = get_db_path(root)
    print(f"  DB: {db_path}")
    conn = init_db(db_path)

    # --- register batch ---
    run_ts = utc_now()
    conn.execute(
        "INSERT INTO ss_ingest_batch "
        "(run_ts_utc, run_type, client, account, source_file_path, file_hash, "
        " raw_row_count, live_row_count, excluded_archive_count, "
        " inserted_count, updated_count, unchanged_count, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 'running')",
        (
            run_ts.isoformat(),
            getattr(args, "run_type", "full"),
            client, account,
            extract_path, file_hash,
            raw_count, live_count, excluded_count,
        ),
    )
    conn.commit()
    batch_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    print(f"  Batch ID: {batch_id}")

    # --- load DB mapping overrides + sentinel diff ---
    db_overrides = load_mapping_overrides(conn, client, account)
    if db_overrides:
        col_map = merge_col_map(col_map, db_overrides)
        print(f"  Mapping overrides applied: {list(db_overrides)}")

    sentinel_changes: list = []
    show_stopper_fields: list = []
    curr_fp: dict = {}
    prev_fp: dict = {}
    prev_fp_row = None
    thresholds: dict = {}
    impact_registry: dict = {}
    prev_date: str = ""
    if _HAS_SENTINEL:
        fp_path = extract_path.replace(".csv", "_fingerprint.json")
        if os.path.exists(fp_path):
            with open(fp_path, encoding="utf-8") as _fh:
                curr_fp = json.load(_fh)
        else:
            # Fingerprint missing (pre-feature extract) — skip sentinel this run
            curr_fp = {}

        prev_fp_row = conn.execute(
            "SELECT column_names_json, column_signatures_json, release_set_json, "
            "release_counts_json, row_count, live_row_count, purge_count, "
            "depth_distribution_json, orphan_pct "
            "FROM ss_extract_fingerprint "
            "WHERE client = ? AND account = ? "
            "ORDER BY fingerprint_id DESC LIMIT 1",
            (client, account),
        ).fetchone()

        if prev_fp_row and curr_fp:
            prev_fp = {
                "column_names":       json.loads(prev_fp_row[0]),
                "column_signatures":  json.loads(prev_fp_row[1]),
                "release_set":        json.loads(prev_fp_row[2]),
                "release_counts":     json.loads(prev_fp_row[3]),
                "row_count":          prev_fp_row[4],
                "live_row_count":     prev_fp_row[5],
                "purge_count":        prev_fp_row[6],
                "depth_distribution": json.loads(prev_fp_row[7] or "{}"),
                "orphan_pct":         prev_fp_row[8] or 0.0,
            }
            prev_batch_row = conn.execute(
                "SELECT run_ts_utc FROM ss_ingest_batch "
                "WHERE batch_id = (SELECT MAX(batch_id) FROM ss_extract_fingerprint "
                "WHERE client = ? AND account = ?)",
                (client, account),
            ).fetchone()
            if prev_batch_row:
                try:
                    prev_date = datetime.fromisoformat(
                        prev_batch_row[0].replace("Z", "+00:00")
                    ).strftime("%b %d, %Y")
                except Exception:
                    prev_date = prev_batch_row[0][:10]

            config_dir = os.path.join(root, "config")
            impact_registry = _load_impact_registry(config_dir)
            thresholds = {
                "ack_purge":   cfg.get("sentinel_ack_purge_pct",          0.15),
                "mass_purge":  cfg.get("sentinel_show_stopper_purge_pct", 0.30),
                "orphan_jump": 0.20,
            }
            sentinel_changes = _run_sentinel(
                prev_fp=prev_fp,
                curr_fp=curr_fp,
                col_map=col_map,
                purge_count=0,  # backfilled after purge_absent_rows
                thresholds=thresholds,
                impact_registry=impact_registry,
                prev_batch_date=prev_date,
            )
            show_stopper_fields = []
            for _c in sentinel_changes:
                if _c["impact_class"] == "SHOW_STOPPER" and _c["change_type"] == "column_removed":
                    _sheet_col = _c["old_value"]
                    _internal = next(
                        (f for f, col in col_map.items() if col == _sheet_col),
                        None,
                    )
                    if _internal is not None:
                        show_stopper_fields.append(_internal)
            # Apply AUTO_HEAL renames to col_map + write mapping overrides
            now_iso = run_ts.isoformat()
            for c in sentinel_changes:
                if c["change_type"] == "column_renamed" and c["impact_class"] == "AUTO_HEAL":
                    for field, sheet_col in list(col_map.items()):
                        if sheet_col == c["old_value"]:
                            col_map[field] = c["new_value"]
                            conn.execute(
                                "INSERT OR REPLACE INTO ss_schema_mapping_override "
                                "(client, account, internal_field, sheet_column, "
                                " original_column, confidence_score, applied_at, "
                                " applied_batch_id, is_active) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                                (
                                    client, account, field,
                                    c["new_value"], c["old_value"],
                                    c.get("confidence_score", 0.0),
                                    now_iso, batch_id,
                                ),
                            )
            conn.commit()
            if sentinel_changes:
                auto = sum(1 for c in sentinel_changes if c["impact_class"] == "AUTO_HEAL")
                ack  = sum(1 for c in sentinel_changes if c["impact_class"] == "ACKNOWLEDGE")
                stop = sum(1 for c in sentinel_changes if c["impact_class"] == "SHOW_STOPPER")
                print(f"  Sentinel: {auto} auto-healed, {ack} pending ack, {stop} show-stoppers")

    # --- upsert rows ---
    stats = upsert_rows(
        conn, canonical_rows, batch_id, client, account, run_ts,
        show_stopper_fields=show_stopper_fields,
    )
    print(
        f"  Rows: {stats['inserted']} inserted, "
        f"{stats['updated']} updated, "
        f"{stats['unchanged']} unchanged, "
        f"{stats['errors']} errors"
    )

    # --- purge ghost rows (absent from this extract) ---
    purged_count = purge_absent_rows(
        conn, batch_id, client, account, run_ts.isoformat(),
        run_type=getattr(args, "run_type", "full"),
    )
    stats["purged"] = purged_count
    if purged_count:
        print(f"  Purged: {purged_count} rows no longer present in Smartsheet")

    # --- persist fingerprint + write ledger entries ---
    all_ledger_entries: list = []
    if _HAS_SENTINEL and curr_fp:
        curr_fp["purge_count"] = purged_count
        persist_fingerprint(conn, batch_id, client, account, curr_fp, run_ts.isoformat())

        # Re-run structural diff now that purge_count is known
        if prev_fp_row and prev_fp:
            struct_only = _run_sentinel(
                prev_fp=prev_fp,
                curr_fp=curr_fp,
                col_map=col_map,
                purge_count=purged_count,
                thresholds=thresholds,
                impact_registry=impact_registry,
                prev_batch_date=prev_date,
            )
            # Structural event types that require actual purge_count
            _STRUCT_TYPES = {"release_shifted", "mass_purge", "hierarchy_change"}
            # Column events from first pass + structural events from second pass
            all_ledger_entries = [
                c for c in sentinel_changes
                if c["change_type"] not in _STRUCT_TYPES
            ] + [
                c for c in struct_only
                if c["change_type"] in _STRUCT_TYPES
            ]
        else:
            all_ledger_entries = list(sentinel_changes)

        if all_ledger_entries:
            write_ledger_entries(
                conn, batch_id, client, account,
                all_ledger_entries, run_ts.isoformat(),
            )

    # --- tag manifest if any pending_ack events ---
    has_pending = any(
        c.get("status") == "pending_ack" for c in all_ledger_entries
    )

    # --- update batch record ---
    conn.execute(
        "UPDATE ss_ingest_batch "
        "SET inserted_count = ?, updated_count = ?, unchanged_count = ?, status = ? "
        "WHERE batch_id = ?",
        (stats["inserted"], stats["updated"], stats["unchanged"],
         "success" if stats["errors"] == 0 else "partial",
         batch_id),
    )
    conn.commit()

    # --- consumer outputs ---
    print("  Building consumer outputs …")
    outputs = build_consumer_outputs(root, client, account, conn)
    for name, (path, count) in outputs.items():
        print(f"    {name}: {count} rows -> {os.path.basename(path)}")

    # --- release mapping sync ---
    print("  Syncing release mapping …")
    reporting_root = os.path.dirname(root)  # Reporting/Smartsheet/ → Reporting/
    try:
        mapping_cfg = load_release_mapping_config(reporting_root)
        ipp_releases = [
            row[0] for row in conn.execute(
                "SELECT DISTINCT release FROM ss_ipp_row_current "
                "WHERE client = ? AND account = ?",
                (client, account),
            ).fetchall()
            if row[0]
        ]
        rm_summary = sync_release_mapping(conn, ipp_releases, mapping_cfg, batch_id)
        print(
            f"    {rm_summary['total']} releases: "
            f"{rm_summary.get('auto', 0)} auto, "
            f"{rm_summary.get('no_match', 0)} no_match, "
            f"{rm_summary.get('label_only', 0)} label_only, "
            f"{rm_summary.get('unrecognized', 0)} unrecognized"
        )
        if rm_summary["new_hygiene_findings"]:
            print(f"    ⚠  New unrecognized releases: {rm_summary['new_hygiene_findings']}")
    except Exception as rm_exc:
        rm_summary = {"error": str(rm_exc)}
        print(f"    [warn] Release mapping sync failed: {rm_exc}")

    conn.close()

    # --- artifact manifest ---
    manifest_path = write_artifact_manifest(
        root, client, account, outputs, batch_id, run_ts, stats,
        pending_ack=has_pending,
    )
    print(f"  Manifest: {manifest_path}")

    return {
        "batch_id":        batch_id,
        "client":          client,
        "account":         account,
        "raw_count":       raw_count,
        "live_count":      live_count,
        "stats":           stats,
        "release_mapping": rm_summary,
        "outputs":         {k: v[0] for k, v in outputs.items()},
        "manifest":        manifest_path,
        "status":          "success" if stats["errors"] == 0 else "partial",
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Ingest a Smartsheet IPP extract into the shared reporting database.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module (default: parent of scripts/).",
    )
    p.add_argument(
        "--mode",
        choices=["ingest", "validate-config"],
        default="ingest",
        help="Pipeline mode.",
    )
    p.add_argument(
        "--extract",
        default="",
        help="Path to a specific extract CSV.  Defaults to the latest in Extracts/.",
    )
    p.add_argument(
        "--run-type",
        choices=["full", "incremental"],
        default="full",
    )
    p.add_argument(
        "--client",
        default="",
        help="Override client key from config.",
    )
    p.add_argument(
        "--account",
        default="",
        help="Override account key from config.",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run_pipeline(args)
        print(f"\n[ss_pipeline] Done.  Status: {result.get('status')}")
    except Exception as exc:
        print(f"\n[ss_pipeline] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
