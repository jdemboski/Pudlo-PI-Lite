"""qualify_progress.py — Cross-source qualification engine.

Compares IPP milestone completion (from Smartsheet) against JIRA fix-version
completion for every release that has a deterministic mapping, and assigns a
qualification signal to each release.

Usage
-----
    python qualify_progress.py --root <path-to-Reporting/>
        [--ss-client <client>] [--ss-account <account>]
        [--output-dir <path>]

The --root argument must point to the Reporting/ directory (parent of JIRA/,
Smartsheet/, shared/, and cross_source/).  All other arguments are optional —
client/account are read from ss_engagement_config.json when omitted.
"""

import argparse
import csv
import json
import os
import sqlite3
import sys
from typing import Optional

# ---------------------------------------------------------------------------
# Path injection — pull in shared_lib from Reporting/shared/scripts/
# ---------------------------------------------------------------------------
_CS_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS_DIR = os.path.normpath(
    os.path.join(_CS_SCRIPTS_DIR, "..", "..", "shared", "scripts")
)
_SS_SCRIPTS_DIR = os.path.normpath(
    os.path.join(_CS_SCRIPTS_DIR, "..", "..", "Smartsheet", "scripts")
)
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)
if _SS_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SS_SCRIPTS_DIR)

from shared_lib import get_db_path, open_db, utc_now  # noqa: E402

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_QP_SCHEMA_VERSION = "qp_1.0.0"

_SQL_CREATE_CROSS_SOURCE_QUALIFICATION = """
CREATE TABLE IF NOT EXISTS cross_source_qualification (
    qual_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts               TEXT    NOT NULL,
    batch_id             INTEGER,
    client               TEXT    NOT NULL,
    account              TEXT    NOT NULL,
    ipp_release          TEXT    NOT NULL,
    jira_fix_version     TEXT,
    match_type           TEXT    NOT NULL,

    -- IPP milestone (depth 2) metrics
    ipp_total_milestones        INTEGER,
    ipp_terminal_milestones     INTEGER,
    ipp_completion_pct          REAL,
    ipp_in_progress             INTEGER,
    ipp_at_risk                 INTEGER,
    ipp_not_started             INTEGER,
    ipp_archive_pending         INTEGER,

    -- IPP sub-task (depth 4) metrics
    ipp_total_subtasks          INTEGER,
    ipp_terminal_subtasks       INTEGER,
    ipp_subtask_completion_pct  REAL,

    -- JIRA metrics
    jira_total_issues           INTEGER,
    jira_done_issues            INTEGER,
    jira_done_pct               REAL,
    jira_in_progress_issues     INTEGER,
    jira_backlog_issues         INTEGER,

    -- Qualification result
    delta_pct    REAL,
    direction    TEXT,
    signal       TEXT    NOT NULL,
    notes        TEXT
);
"""

_SQL_CREATE_QP_LATEST_VIEW = """
CREATE VIEW IF NOT EXISTS cross_source_qualification_latest AS
SELECT q.*
FROM cross_source_qualification q
INNER JOIN (
    SELECT client, account, ipp_release, MAX(qual_id) AS max_id
    FROM cross_source_qualification
    GROUP BY client, account, ipp_release
) latest ON q.qual_id = latest.max_id;
"""

_SQL_CREATE_QP_IDX_CLIENT = """
CREATE INDEX IF NOT EXISTS idx_csq_client_account
ON cross_source_qualification (client, account, ipp_release);
"""


def init_db(conn: sqlite3.Connection) -> None:
    """Create cross_source_qualification table + view if they don't exist."""
    conn.execute(_SQL_CREATE_CROSS_SOURCE_QUALIFICATION)
    conn.execute(_SQL_CREATE_QP_IDX_CLIENT)
    # Create view (may already exist — swallow the error)
    try:
        conn.execute(_SQL_CREATE_QP_LATEST_VIEW)
    except sqlite3.OperationalError:
        pass  # view exists
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version "
        "(version TEXT PRIMARY KEY, applied_utc TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_version (version, applied_utc) "
        "VALUES (?, datetime('now'));",
        (_QP_SCHEMA_VERSION,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Config loaders
# ---------------------------------------------------------------------------

def load_qualification_config(reporting_root: str) -> dict:
    """Load cross_source/config/qualification_config.json."""
    path = os.path.join(
        reporting_root, "cross_source", "config", "qualification_config.json"
    )
    if not os.path.exists(path):
        raise RuntimeError(f"qualification_config.json not found at: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_ss_engagement_config(reporting_root: str) -> dict:
    """Load Smartsheet/config/ss_engagement_config.json for client/account defaults."""
    path = os.path.join(
        reporting_root, "Smartsheet", "config", "ss_engagement_config.json"
    )
    if not os.path.exists(path):
        raise RuntimeError(f"ss_engagement_config.json not found at: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Release mapping helpers
# ---------------------------------------------------------------------------

def get_mapped_releases(conn: sqlite3.Connection) -> list:
    """Return all rows from release_mapping table.

    Each row is a dict with keys: ipp_release, jira_fix_version, match_type, notes.
    All match_types are returned; the caller decides which to skip.
    """
    rows = conn.execute(
        "SELECT ipp_release, jira_fix_version, match_type, notes "
        "FROM release_mapping "
        "ORDER BY ipp_release"
    ).fetchall()
    return [
        {
            "ipp_release":      r[0],
            "jira_fix_version": r[1],
            "match_type":       r[2],
            "notes":            r[3] or "",
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# IPP metrics
# ---------------------------------------------------------------------------

_SQL_IPP_METRICS = """
SELECT
    COUNT(*)                                                        AS total,
    SUM(CASE WHEN status IN ({terminal_placeholders}) THEN 1 ELSE 0 END) AS terminal,
    SUM(CASE WHEN status = 'In Progress' THEN 1 ELSE 0 END)         AS in_progress,
    SUM(CASE WHEN status = 'At Risk'     THEN 1 ELSE 0 END)         AS at_risk,
    SUM(CASE WHEN status = 'Not Started' THEN 1 ELSE 0 END)         AS not_started,
    SUM(CASE WHEN archive = 'Pending'    THEN 1 ELSE 0 END)         AS archive_pending
FROM ss_ipp_row_current
WHERE client    = ?
  AND account   = ?
  AND release   = ?
  AND depth_level = ?
  AND (archive IS NULL OR archive != 'Y')
"""


def get_ipp_metrics(
    conn: sqlite3.Connection,
    client: str,
    account: str,
    ipp_release: str,
    terminal_statuses: list,
    depth_level: int,
) -> dict:
    """Query IPP milestone or sub-task metrics for a given release.

    Returns a dict with keys: total, terminal, in_progress, at_risk,
    not_started, archive_pending, completion_pct.
    """
    placeholders = ",".join("?" * len(terminal_statuses))
    sql = _SQL_IPP_METRICS.format(terminal_placeholders=placeholders)
    # IN-clause placeholders appear first in the SELECT; WHERE params follow
    params = list(terminal_statuses) + [client, account, ipp_release, depth_level]
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return _empty_ipp_metrics()

    total, terminal, in_progress, at_risk, not_started, archive_pending = row
    total        = total        or 0
    terminal     = terminal     or 0
    in_progress  = in_progress  or 0
    at_risk      = at_risk      or 0
    not_started  = not_started  or 0
    archive_pending = archive_pending or 0

    completion_pct = round(terminal / total * 100, 1) if total > 0 else None

    return {
        "total":          total,
        "terminal":       terminal,
        "in_progress":    in_progress,
        "at_risk":        at_risk,
        "not_started":    not_started,
        "archive_pending": archive_pending,
        "completion_pct": completion_pct,
    }


def _empty_ipp_metrics() -> dict:
    return {
        "total": 0, "terminal": 0, "in_progress": 0, "at_risk": 0,
        "not_started": 0, "archive_pending": 0, "completion_pct": None,
    }


# ---------------------------------------------------------------------------
# JIRA metrics
# ---------------------------------------------------------------------------
#
# Source: issue_fix_version table (populated by cs_jira_enrichment from
# issue_history).  This is the authoritative per-fix-version issue breakdown
# and includes Done/Closed items correctly.
#
# Previous approach used issue_current with active_flag=1, which excluded Done
# issues (the JIRA export only carries active/open tickets, so Done issues
# always have active_flag=0 → jira_done_pct was permanently 0.0 for all
# releases).  Fixed 2026-08-17.
#

_SQL_JIRA_METRICS = """
SELECT
    COUNT(*)                                                   AS total,
    SUM(CASE WHEN ifv.status IN ({terminal_ph}) THEN 1 ELSE 0 END) AS done,
    SUM(CASE WHEN ifv.status IN ({inprog_ph})   THEN 1 ELSE 0 END) AS in_progress,
    SUM(CASE WHEN ifv.status IN ({backlog_ph})  THEN 1 ELSE 0 END) AS backlog
FROM issue_fix_version ifv
WHERE ifv.fix_version_name = ?
"""


def get_jira_metrics(
    conn: sqlite3.Connection,
    jira_fix_version: str,
    status_categories: dict,
) -> dict:
    """Query JIRA issue counts for a fix version, handling multi-value fix_versions.

    Returns a dict with keys: total, done, in_progress, backlog, done_pct.
    """
    terminal = status_categories.get("terminal", [])
    in_prog  = status_categories.get("in_progress", [])
    backlog  = status_categories.get("backlog", [])

    t_ph  = ",".join("?" * len(terminal)) if terminal else "'__never__'"
    ip_ph = ",".join("?" * len(in_prog))  if in_prog  else "'__never__'"
    bl_ph = ",".join("?" * len(backlog))  if backlog  else "'__never__'"

    sql    = _SQL_JIRA_METRICS.format(
        terminal_ph=t_ph, inprog_ph=ip_ph, backlog_ph=bl_ph
    )
    params = list(terminal) + list(in_prog) + list(backlog) + [jira_fix_version]
    row    = conn.execute(sql, params).fetchone()

    if row is None:
        return _empty_jira_metrics()

    total, done, in_progress, bl_cnt = row
    total       = total       or 0
    done        = done        or 0
    in_progress = in_progress or 0
    bl_cnt      = bl_cnt      or 0
    done_pct    = round(done / total * 100, 1) if total > 0 else None

    return {
        "total":       total,
        "done":        done,
        "in_progress": in_progress,
        "backlog":     bl_cnt,
        "done_pct":    done_pct,
    }


def _empty_jira_metrics() -> dict:
    return {"total": 0, "done": 0, "in_progress": 0, "backlog": 0, "done_pct": None}


# ---------------------------------------------------------------------------
# Qualification logic
# ---------------------------------------------------------------------------

def compute_qualification(
    ipp_m: dict,
    jira_m: dict,
    mapping_row: dict,
    thresholds: dict,
    min_ipp_rows: int,
    min_jira_issues: int,
) -> dict:
    """Assign a qualification signal for one IPP release.

    Signal priority (highest precedence first):
      1. no_match      — release has no JIRA fix version mapping
      2. no_ipp_data   — no IPP milestone rows for this release
      3. no_jira_data  — no JIRA issues for the mapped fix version
      4. significant_gap — |delta| > significant_gap_delta_pct
      5. ipp_ahead     — 15% < delta <= 30%
      6. jira_ahead    — -30% <= delta < -15%
      7. aligned       — |delta| <= 15%

    Returns dict with keys: signal, direction, delta_pct, notes.
    """
    aligned_thresh = thresholds.get("aligned_delta_pct",        15.0)
    sig_gap_thresh = thresholds.get("significant_gap_delta_pct", 30.0)

    match_type = mapping_row.get("match_type", "no_match")
    jira_fv    = mapping_row.get("jira_fix_version")

    # 1. No mapping
    if match_type in ("no_match", "label_only", "unrecognized") or not jira_fv:
        return {
            "signal":    "no_match",
            "direction": None,
            "delta_pct": None,
            "notes":     (
                f"Release '{mapping_row['ipp_release']}' has no JIRA fix version mapping "
                f"(match_type={match_type!r}).  {mapping_row.get('notes','')}"
            ).strip(),
        }

    # 2. No IPP data
    if ipp_m["total"] < max(min_ipp_rows, 1):
        return {
            "signal":    "no_ipp_data",
            "direction": None,
            "delta_pct": None,
            "notes":     (
                f"Only {ipp_m['total']} IPP milestone row(s) found for release "
                f"'{mapping_row['ipp_release']}' (min_ipp_rows={min_ipp_rows}). "
                "Cannot qualify."
            ),
        }

    # 3. No JIRA data
    if jira_m["total"] < max(min_jira_issues, 1):
        return {
            "signal":    "no_jira_data",
            "direction": None,
            "delta_pct": None,
            "notes":     (
                f"Only {jira_m['total']} active JIRA issue(s) found for fix version "
                f"'{jira_fv}' (min_jira_issues={min_jira_issues}). "
                "Cannot qualify — ensure fix versions are tagged in JIRA."
            ),
        }

    # 4 – 7. Compute delta and assign signal
    ipp_pct  = ipp_m["completion_pct"]  if ipp_m["completion_pct"]  is not None else 0.0
    jira_pct = jira_m["done_pct"]       if jira_m["done_pct"]       is not None else 0.0
    delta    = round(ipp_pct - jira_pct, 1)

    if delta > 0:
        direction = "ipp_ahead"
    elif delta < 0:
        direction = "jira_ahead"
    else:
        direction = "aligned"

    abs_delta = abs(delta)

    if abs_delta > sig_gap_thresh:
        signal = "significant_gap"
        notes  = (
            f"Delta {delta:+.1f}% exceeds ±{sig_gap_thresh:.0f}% significant-gap threshold. "
            f"IPP milestone completion: {ipp_pct:.1f}%  |  "
            f"JIRA fix-version done: {jira_pct:.1f}%. "
            f"Direction: {direction}."
        )
    elif abs_delta > aligned_thresh:
        signal = direction  # ipp_ahead or jira_ahead
        notes  = (
            f"Delta {delta:+.1f}% exceeds ±{aligned_thresh:.0f}% alignment threshold. "
            f"IPP: {ipp_pct:.1f}%  |  JIRA: {jira_pct:.1f}%."
        )
    else:
        signal = "aligned"
        notes  = (
            f"Sources are broadly aligned (delta {delta:+.1f}%). "
            f"IPP: {ipp_pct:.1f}%  |  JIRA: {jira_pct:.1f}%."
        )

    # Enrich notes with context flags
    extras = []
    if ipp_m.get("at_risk", 0) > 0:
        extras.append(f"{ipp_m['at_risk']} IPP milestone(s) At Risk")
    if ipp_m.get("archive_pending", 0) > 0:
        extras.append(
            f"{ipp_m['archive_pending']} IPP row(s) Archive=Pending (live but flagged)"
        )
    if extras:
        notes += "  Context: " + "; ".join(extras) + "."

    return {
        "signal":    signal,
        "direction": direction,
        "delta_pct": delta,
        "notes":     notes,
    }


# ---------------------------------------------------------------------------
# DB persistence
# ---------------------------------------------------------------------------

def insert_qualification(
    conn: sqlite3.Connection,
    run_ts: str,
    batch_id: Optional[int],
    client: str,
    account: str,
    mapping_row: dict,
    ipp_m: dict,
    ipp_sub_m: dict,
    jira_m: dict,
    qual: dict,
) -> int:
    """Insert one qualification result row.  Returns qual_id."""
    cur = conn.execute(
        """
        INSERT INTO cross_source_qualification (
            run_ts, batch_id, client, account,
            ipp_release, jira_fix_version, match_type,
            ipp_total_milestones, ipp_terminal_milestones, ipp_completion_pct,
            ipp_in_progress, ipp_at_risk, ipp_not_started, ipp_archive_pending,
            ipp_total_subtasks, ipp_terminal_subtasks, ipp_subtask_completion_pct,
            jira_total_issues, jira_done_issues, jira_done_pct,
            jira_in_progress_issues, jira_backlog_issues,
            delta_pct, direction, signal, notes
        ) VALUES (
            ?,?,?,?,
            ?,?,?,
            ?,?,?,
            ?,?,?,?,
            ?,?,?,
            ?,?,?,
            ?,?,
            ?,?,?,?
        )
        """,
        (
            run_ts, batch_id, client, account,
            mapping_row["ipp_release"],
            mapping_row.get("jira_fix_version"),
            mapping_row.get("match_type", "no_match"),
            ipp_m["total"],    ipp_m["terminal"],    ipp_m["completion_pct"],
            ipp_m["in_progress"], ipp_m["at_risk"], ipp_m["not_started"],
            ipp_m["archive_pending"],
            ipp_sub_m["total"], ipp_sub_m["terminal"], ipp_sub_m["completion_pct"],
            jira_m["total"],   jira_m["done"],       jira_m["done_pct"],
            jira_m["in_progress"], jira_m["backlog"],
            qual["delta_pct"], qual["direction"], qual["signal"], qual["notes"],
        ),
    )
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------------------
# Consumer CSV writers
# ---------------------------------------------------------------------------

_QUAL_CSV_HEADERS = [
    "ipp_release", "jira_fix_version", "match_type",
    "signal", "direction", "delta_pct",
    "ipp_total_milestones", "ipp_terminal_milestones", "ipp_completion_pct",
    "ipp_in_progress", "ipp_at_risk", "ipp_not_started", "ipp_archive_pending",
    "ipp_total_subtasks", "ipp_terminal_subtasks", "ipp_subtask_completion_pct",
    "jira_total_issues", "jira_done_issues", "jira_done_pct",
    "jira_in_progress_issues", "jira_backlog_issues",
    "notes",
]

_RM_CSV_HEADERS = [
    "ipp_release", "jira_fix_version", "match_type", "rule_applied", "notes",
    "last_verified_utc",
]


def _safe_flt(v) -> str:
    if v is None:
        return ""
    return f"{v:.1f}"


def write_qualification_csv(results: list, output_path: str) -> int:
    """Write the main qualification consumer CSV.  Returns row count."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(_QUAL_CSV_HEADERS)
        for r in results:
            ipp_m     = r["ipp_m"]
            ipp_sub_m = r["ipp_sub_m"]
            jira_m    = r["jira_m"]
            qual      = r["qual"]
            mapping   = r["mapping"]
            w.writerow([
                mapping["ipp_release"],
                mapping.get("jira_fix_version", ""),
                mapping.get("match_type", ""),
                qual["signal"],
                qual.get("direction", ""),
                _safe_flt(qual.get("delta_pct")),
                ipp_m["total"],    ipp_m["terminal"],
                _safe_flt(ipp_m.get("completion_pct")),
                ipp_m["in_progress"], ipp_m["at_risk"], ipp_m["not_started"],
                ipp_m["archive_pending"],
                ipp_sub_m["total"],    ipp_sub_m["terminal"],
                _safe_flt(ipp_sub_m.get("completion_pct")),
                jira_m["total"], jira_m["done"],
                _safe_flt(jira_m.get("done_pct")),
                jira_m["in_progress"], jira_m["backlog"],
                qual.get("notes", ""),
            ])
    return len(results)


def write_release_mapping_csv(
    conn: sqlite3.Connection, output_path: str
) -> int:
    """Write a human-readable release mapping report CSV."""
    rows = conn.execute(
        "SELECT ipp_release, jira_fix_version, match_type, rule_applied, notes, "
        "last_verified_utc "
        "FROM release_mapping "
        "ORDER BY match_type, ipp_release"
    ).fetchall()
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(_RM_CSV_HEADERS)
        for row in rows:
            w.writerow([r or "" for r in row])
    return len(rows)


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def run_qualification(
    reporting_root: str,
    ss_client: str = "",
    ss_account: str = "",
    output_dir: str = "",
    batch_id: Optional[int] = None,
) -> dict:
    """Run the full cross-source qualification pass.

    1. Opens reporting.db (shared SQLite).
    2. Ensures cross_source_qualification table exists.
    3. Iterates over all release_mapping entries.
    4. For each auto-mapped entry: queries IPP + JIRA metrics, computes signal.
    5. For no_match/label_only: records the no_match signal without metrics.
    6. Persists all results to DB and writes consumer CSVs.

    Returns a summary dict.
    """
    # Resolve paths
    #   reporting_root = e.g. C:/.../PI_Enablement_Lite/Reporting
    qual_cfg  = load_qualification_config(reporting_root)
    ss_cfg    = load_ss_engagement_config(reporting_root)

    if not ss_client:
        ss_client  = ss_cfg.get("client", "")
    if not ss_account:
        ss_account = ss_cfg.get("account", "")

    thresholds            = qual_cfg.get("thresholds", {})
    status_categories     = qual_cfg.get("jira_status_categories", {})
    ipp_terminal_statuses = qual_cfg.get("ipp_terminal_statuses", ["Complete", "Not Applicable"])
    ipp_depth_primary     = qual_cfg.get("ipp_depth_primary",   2)
    ipp_depth_secondary   = qual_cfg.get("ipp_depth_secondary", 4)
    min_ipp_rows          = qual_cfg.get("min_ipp_rows",   3)
    min_jira_issues       = qual_cfg.get("min_jira_issues", 3)

    # DB path is shared; derive from Smartsheet module root (Reporting/Smartsheet)
    ss_module_root = os.path.join(reporting_root, "Smartsheet")
    db_path = get_db_path(ss_module_root)
    conn    = open_db(db_path)

    init_db(conn)

    run_ts = utc_now().isoformat()
    mappings = get_mapped_releases(conn)

    if not mappings:
        conn.close()
        return {
            "status":     "warning",
            "message":    "No entries in release_mapping table. Run ss_pipeline.py first.",
            "qualified":  0,
            "run_ts":     run_ts,
        }

    results = []
    signal_counts: dict = {}

    for mapping in mappings:
        ipp_release = mapping["ipp_release"]
        jira_fv     = mapping.get("jira_fix_version")
        # Get IPP metrics for milestone depth (uses IPP terminal statuses)
        ipp_m = get_ipp_metrics(
            conn, ss_client, ss_account, ipp_release,
            ipp_terminal_statuses, ipp_depth_primary,
        )
        # Get IPP metrics for sub-task depth
        ipp_sub_m = get_ipp_metrics(
            conn, ss_client, ss_account, ipp_release,
            ipp_terminal_statuses, ipp_depth_secondary,
        )
        # Get JIRA metrics (only if we have a fix version to look up)
        if jira_fv:
            jira_m = get_jira_metrics(conn, jira_fv, status_categories)
        else:
            jira_m = _empty_jira_metrics()

        qual = compute_qualification(
            ipp_m, jira_m, mapping, thresholds, min_ipp_rows, min_jira_issues,
        )

        # Persist to DB
        insert_qualification(
            conn, run_ts, batch_id, ss_client, ss_account,
            mapping, ipp_m, ipp_sub_m, jira_m, qual,
        )

        results.append({
            "mapping":   mapping,
            "ipp_m":     ipp_m,
            "ipp_sub_m": ipp_sub_m,
            "jira_m":    jira_m,
            "qual":      qual,
        })

        sig = qual["signal"]
        signal_counts[sig] = signal_counts.get(sig, 0) + 1

    # Write consumer CSVs
    if not output_dir:
        output_dir = os.path.join(
            reporting_root, "cross_source", "outputs", "consumer"
        )

    safe_client  = ss_client.replace(" ", "_").lower()
    safe_account = ss_account.replace(" ", "_").lower()

    qual_csv = os.path.join(
        output_dir, f"cross_source_qualification_{safe_client}_{safe_account}.csv"
    )
    rm_csv = os.path.join(
        output_dir, f"release_mapping_report_{safe_client}_{safe_account}.csv"
    )

    qual_rows = write_qualification_csv(results, qual_csv)
    rm_rows   = write_release_mapping_csv(conn, rm_csv)

    conn.close()

    return {
        "status":         "ok",
        "run_ts":         run_ts,
        "db_path":        db_path,
        "total_releases": len(results),
        "signal_counts":  signal_counts,
        "outputs": {
            "qualification_csv": qual_csv,
            "release_mapping_csv": rm_csv,
            "qual_rows":   qual_rows,
            "rm_rows":     rm_rows,
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Cross-source qualification engine — compares IPP milestone completion "
            "against JIRA fix-version completion for each mapped release."
        )
    )
    p.add_argument(
        "--root",
        required=True,
        help="Path to the Reporting/ directory (parent of JIRA/, Smartsheet/, shared/, cross_source/).",
    )
    p.add_argument(
        "--ss-client",
        default="",
        help="Smartsheet client name (overrides ss_engagement_config.json).",
    )
    p.add_argument(
        "--ss-account",
        default="",
        help="Smartsheet account name (overrides ss_engagement_config.json).",
    )
    p.add_argument(
        "--output-dir",
        default="",
        help="Directory for consumer CSVs (default: cross_source/outputs/consumer/).",
    )
    p.add_argument(
        "--batch-id",
        type=int,
        default=None,
        help="Optional batch ID to tag this qualification run.",
    )
    return p


def main(argv=None) -> int:
    parser = _build_parser()
    args   = parser.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[ERROR] --root directory not found: {root}", file=sys.stderr)
        return 1

    print(f"[qualify_progress] root={root}")
    print(f"[qualify_progress] ss_client={args.ss_client!r}  ss_account={args.ss_account!r}")

    result = run_qualification(
        reporting_root=root,
        ss_client=args.ss_client,
        ss_account=args.ss_account,
        output_dir=args.output_dir,
        batch_id=args.batch_id,
    )

    status = result.get("status", "unknown")
    if status != "ok":
        print(f"[qualify_progress] WARNING: {result.get('message','')}", file=sys.stderr)
        return 1

    print(f"\n[qualify_progress] run_ts     = {result['run_ts']}")
    print(f"[qualify_progress] db_path    = {result['db_path']}")
    print(f"[qualify_progress] releases   = {result['total_releases']}")
    print()

    sig_counts = result.get("signal_counts", {})
    for sig in ("aligned", "ipp_ahead", "jira_ahead", "significant_gap",
                "no_jira_data", "no_ipp_data", "no_match"):
        cnt = sig_counts.get(sig, 0)
        if cnt:
            print(f"  {sig:<22} {cnt}")

    outputs = result.get("outputs", {})
    print("\n[qualify_progress] CSVs written:")
    print(f"  qualification  : {outputs.get('qualification_csv','')}")
    print(f"  release_mapping: {outputs.get('release_mapping_csv','')}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
