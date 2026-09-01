"""snapshot_history.py — Daily qualification trend snapshots for PI Enablement Lite.

Reads the current cross-source qualification and IPP readiness consumer CSVs,
then upserts today's figures into the qualification_history and readiness_history
tables in reporting.db.  Running twice on the same day replaces rather than
duplicates (upsert on PRIMARY KEY (run_date, release)).

Also exports two consumer CSV files for downstream use:

  cross_source/outputs/consumer/qualification_history_YYYYMMDD.csv
      Long-format: one row per (run_date, release).  Default window: last 90 days.

  cross_source/outputs/consumer/qualification_trend_YYYYMMDD.csv
      Wide pivot: one row per release, one column per run date (ipp_completion_pct),
      plus a ``change_pts`` column (latest − earliest in the window).
      Default: last 8 run dates.

CLI
---
    python snapshot_history.py --root <Reporting/>
    python snapshot_history.py --root <Reporting/> --dry-run
    python snapshot_history.py --root <Reporting/> --days 60 --runs 6
"""

from __future__ import annotations

import argparse
import csv
import glob
import importlib.util
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Shared-lib loader — same importlib pattern used across this project
# ---------------------------------------------------------------------------

def _load_shared_lib(reporting_root: str):
    """Load shared_lib.py without requiring it to be on sys.path."""
    path = os.path.join(reporting_root, "shared", "scripts", "shared_lib.py")
    spec = importlib.util.spec_from_file_location("shared_lib", path)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SCRIPT_DIR    = os.path.dirname(os.path.abspath(__file__))
_CS_ROOT       = os.path.dirname(_SCRIPT_DIR)      # cross_source/
_CONSUMER_DIR  = os.path.join(_CS_ROOT, "outputs", "consumer")

_QUAL_GLOB     = "cross_source/outputs/consumer/cross_source_qualification_*.csv"
_READY_GLOB    = "Smartsheet/outputs/consumer/ss_ipp_release_readiness_*.csv"

_DEFAULT_DAYS  = 90    # history CSV window (days)
_DEFAULT_RUNS  = 8     # trend CSV columns (distinct run dates)


# ---------------------------------------------------------------------------
# CSV discovery
# ---------------------------------------------------------------------------

def find_csv(reporting_root: str, pattern: str) -> Optional[str]:
    """Return the most-recently-modified file matching *pattern* under *reporting_root*."""
    full    = os.path.normpath(os.path.join(reporting_root, pattern))
    matches = glob.glob(full)
    return max(matches, key=os.path.getmtime) if matches else None


# ---------------------------------------------------------------------------
# CSV loaders
# ---------------------------------------------------------------------------

def load_qualification_csv(path: str) -> list[dict]:
    """Return rows from a cross_source_qualification CSV as plain dicts."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def load_readiness_csv(path: str) -> list[dict]:
    """Return rows from an ss_ipp_release_readiness CSV as plain dicts."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


# ---------------------------------------------------------------------------
# Type coercions
# ---------------------------------------------------------------------------

def _safe_float(val) -> Optional[float]:
    """Parse a float or return None for blank/non-numeric values."""
    s = str(val or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_int(val) -> Optional[int]:
    """Parse an int or return None for blank/non-numeric values."""
    f = _safe_float(val)
    return int(f) if f is not None else None


# ---------------------------------------------------------------------------
# DB snapshot writers
# ---------------------------------------------------------------------------

def snapshot_qualification(
    conn: sqlite3.Connection,
    rows: list[dict],
    run_date: str,
    dry_run: bool = False,
) -> int:
    """Upsert qualification rows into qualification_history.

    Returns the number of rows written (or would-be-written in dry-run).
    """
    records = []
    for r in rows:
        release = (r.get("ipp_release") or "").strip()
        if not release:
            continue
        records.append((
            run_date,
            release,
            (r.get("signal") or "").strip() or None,
            _safe_float(r.get("ipp_completion_pct")),
            _safe_float(r.get("jira_done_pct")),
            _safe_float(r.get("delta_pct")),
            _safe_int(r.get("ipp_at_risk")),
        ))

    if dry_run or not records:
        return len(records)

    conn.executemany(
        """
        INSERT INTO qualification_history
            (run_date, ipp_release, signal, ipp_completion_pct,
             jira_done_pct, delta_pct, ipp_at_risk)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, ipp_release) DO UPDATE SET
            signal             = excluded.signal,
            ipp_completion_pct = excluded.ipp_completion_pct,
            jira_done_pct      = excluded.jira_done_pct,
            delta_pct          = excluded.delta_pct,
            ipp_at_risk        = excluded.ipp_at_risk
        """,
        records,
    )
    conn.commit()
    return len(records)


def snapshot_readiness(
    conn: sqlite3.Connection,
    rows: list[dict],
    run_date: str,
    dry_run: bool = False,
) -> int:
    """Upsert readiness rows into readiness_history.

    Returns the number of rows written (or would-be-written in dry-run).
    """
    records = []
    for r in rows:
        release = (r.get("release") or "").strip()
        if not release:
            continue  # skip the blank-release summary row
        records.append((
            run_date,
            release,
            _safe_float(r.get("milestone_completion_pct")),
            _safe_int(r.get("milestone_total")),
            _safe_int(r.get("milestone_at_risk")),
            _safe_int(r.get("overdue_flag_count")),
        ))

    if dry_run or not records:
        return len(records)

    conn.executemany(
        """
        INSERT INTO readiness_history
            (run_date, release, milestone_completion_pct,
             milestone_total, milestone_at_risk, overdue_flag_count)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, release) DO UPDATE SET
            milestone_completion_pct = excluded.milestone_completion_pct,
            milestone_total          = excluded.milestone_total,
            milestone_at_risk        = excluded.milestone_at_risk,
            overdue_flag_count       = excluded.overdue_flag_count
        """,
        records,
    )
    conn.commit()
    return len(records)


# ---------------------------------------------------------------------------
# History query helpers
# ---------------------------------------------------------------------------

def get_snapshot_dates(conn: sqlite3.Connection, days: int = _DEFAULT_DAYS) -> list[str]:
    """Return distinct run_dates present in qualification_history within *days*, newest first."""
    cutoff = f"date('now', '-{days} days')"
    rows = conn.execute(
        f"SELECT DISTINCT run_date FROM qualification_history "
        f"WHERE run_date >= {cutoff} ORDER BY run_date DESC"
    ).fetchall()
    return [r[0] for r in rows]


def get_history_rows(conn: sqlite3.Connection, days: int) -> list[tuple]:
    """Return all qualification_history rows within the *days* window, newest first."""
    cutoff = f"date('now', '-{days} days')"
    return conn.execute(
        f"""
        SELECT run_date, ipp_release, signal,
               ipp_completion_pct, jira_done_pct, delta_pct, ipp_at_risk
        FROM   qualification_history
        WHERE  run_date >= {cutoff}
        ORDER  BY run_date DESC, ipp_release
        """
    ).fetchall()


# ---------------------------------------------------------------------------
# Consumer CSV exporters
# ---------------------------------------------------------------------------

def export_history_csv(
    conn: sqlite3.Connection,
    consumer_dir: str,
    run_date: str,
    days: int = _DEFAULT_DAYS,
) -> str:
    """Write a long-format history CSV; returns the output path."""
    os.makedirs(consumer_dir, exist_ok=True)
    path = os.path.join(consumer_dir, f"qualification_history_{run_date.replace('-','')}.csv")

    rows = get_history_rows(conn, days)
    headers = [
        "run_date", "ipp_release", "signal",
        "ipp_completion_pct", "jira_done_pct", "delta_pct", "ipp_at_risk",
    ]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for r in rows:
            # Format floats to 1dp for readability
            row = list(r)
            for i in (3, 4, 5):   # ipp_completion_pct, jira_done_pct, delta_pct
                row[i] = f"{row[i]:.1f}" if row[i] is not None else ""
            w.writerow(row)
    return path


def export_trend_csv(
    conn: sqlite3.Connection,
    consumer_dir: str,
    run_date: str,
    n_runs: int = _DEFAULT_RUNS,
) -> str:
    """Write a wide-pivot trend CSV; returns the output path.

    Columns:
        ipp_release, signal_latest, <date1>, <date2>, …, <dateN>, change_pts
    where each date column contains ipp_completion_pct and change_pts =
    latest run − earliest run within the window (positive = improving).
    """
    os.makedirs(consumer_dir, exist_ok=True)
    path = os.path.join(consumer_dir, f"qualification_trend_{run_date.replace('-','')}.csv")

    # Get the last n_runs distinct dates
    all_dates = get_snapshot_dates(conn, days=365)   # wide window for n_runs selection
    date_cols = list(reversed(all_dates[:n_runs]))   # chronological order (oldest → newest)

    if not date_cols:
        # No history yet — write an empty file with headers only
        with open(path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(["ipp_release", "signal_latest", "change_pts"])
        return path

    # Pivot: release → date → ipp_completion_pct
    pivot: dict[str, dict] = {}
    signal_latest: dict[str, str] = {}

    rows = conn.execute(
        f"""
        SELECT run_date, ipp_release, signal, ipp_completion_pct
        FROM   qualification_history
        WHERE  run_date IN ({','.join('?'*len(date_cols))})
        """,
        date_cols,
    ).fetchall()

    for run_d, release, signal, pct in rows:
        if release not in pivot:
            pivot[release] = {}
        pivot[release][run_d] = pct
        # Track the signal from the latest available date for this release
        if release not in signal_latest or run_d > max(
            d for d in pivot[release] if d <= date_cols[-1]
        ):
            signal_latest[release] = signal or ""

    headers = ["ipp_release", "signal_latest"] + date_cols + ["change_pts"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for release in sorted(pivot.keys()):
            d_vals = pivot[release]
            pct_row = [
                (f"{d_vals[d]:.1f}" if d_vals.get(d) is not None else "")
                for d in date_cols
            ]
            # change_pts = latest - earliest (skipping blanks)
            non_null = [d_vals[d] for d in date_cols if d_vals.get(d) is not None]
            change_pts = ""
            if len(non_null) >= 2:
                change_pts = f"{non_null[-1] - non_null[0]:+.1f}"

            w.writerow([release, signal_latest.get(release, "")] + pct_row + [change_pts])

    return path


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def run_snapshot(
    reporting_root: str,
    run_date: str,
    days: int = _DEFAULT_DAYS,
    n_runs: int = _DEFAULT_RUNS,
    dry_run: bool = False,
) -> dict:
    """Load, snapshot, and export.  Returns a summary dict.

    Args:
        reporting_root: Path to Reporting/ directory.
        run_date:       YYYY-MM-DD date string for this snapshot.
        days:           History window in days for the long-format export.
        n_runs:         Number of distinct run dates in the wide-pivot export.
        dry_run:        If True, loads and counts rows but writes nothing.

    Returns:
        dict with keys: run_date, qual_rows, readiness_rows, qual_csv_found,
        readiness_csv_found, history_csv, trend_csv, dry_run.
    """
    shared = _load_shared_lib(reporting_root)

    # compute DB path directly — shared_lib.get_db_path() expects a source module
    # root (one level below Reporting/), so we resolve the path ourselves here.
    db_path  = os.path.join(reporting_root, "shared", "db", "reporting.db")
    migs_dir = shared.get_migrations_dir(reporting_root)

    # Find consumer CSVs
    qual_path  = find_csv(reporting_root, _QUAL_GLOB)
    ready_path = find_csv(reporting_root, _READY_GLOB)

    qual_rows   = load_qualification_csv(qual_path)  if qual_path  else []
    ready_rows  = load_readiness_csv(ready_path)     if ready_path else []

    history_csv = ""
    trend_csv   = ""

    if not dry_run:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        conn = shared.open_db(db_path)
        shared.run_migrations(conn, migs_dir)
    else:
        conn = None

    try:
        qual_written  = snapshot_qualification(conn, qual_rows,  run_date, dry_run)
        ready_written = snapshot_readiness(conn,     ready_rows, run_date, dry_run)

        if not dry_run:
            consumer_dir = os.path.join(reporting_root, "cross_source", "outputs", "consumer")
            history_csv = export_history_csv(conn, consumer_dir, run_date, days)
            trend_csv   = export_trend_csv(conn,   consumer_dir, run_date, n_runs)
    finally:
        if conn:
            conn.close()

    return {
        "run_date":             run_date,
        "qual_rows":            qual_written,
        "readiness_rows":       ready_written,
        "qual_csv_found":       qual_path is not None,
        "readiness_csv_found":  ready_path is not None,
        "history_csv":          history_csv,
        "trend_csv":            trend_csv,
        "dry_run":              dry_run,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — daily qualification trend snapshot.",
        epilog=__doc__,
    )
    p.add_argument("--root",     required=True,            help="Path to Reporting/ root.")
    p.add_argument("--date",     default="",               help="Override run date (YYYY-MM-DD). Defaults to today UTC.")
    p.add_argument("--days",     type=int, default=_DEFAULT_DAYS,  help=f"History window in days (default {_DEFAULT_DAYS}).")
    p.add_argument("--runs",     type=int, default=_DEFAULT_RUNS,  help=f"Trend pivot columns / run dates (default {_DEFAULT_RUNS}).")
    p.add_argument("--dry-run",  action="store_true",      help="Show what would be written without touching the DB or CSVs.")
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[snapshot_history] ERROR: root not found: {root}", file=sys.stderr)
        return 1

    run_date = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    tag = "  [DRY RUN]" if args.dry_run else ""
    print(f"[snapshot_history] Snapshotting qualification history for {run_date}{tag}")

    result = run_snapshot(
        reporting_root = root,
        run_date       = run_date,
        days           = args.days,
        n_runs         = args.runs,
        dry_run        = args.dry_run,
    )

    print(f"  Qualification CSV : {'found' if result['qual_csv_found']     else 'NOT FOUND — skipped'}")
    print(f"  Readiness CSV     : {'found' if result['readiness_csv_found'] else 'NOT FOUND — skipped'}")
    print(f"  Qualification rows: {result['qual_rows']}")
    print(f"  Readiness rows    : {result['readiness_rows']}")

    if not args.dry_run:
        print(f"  History CSV       : {os.path.relpath(result['history_csv'],  root)}")
        print(f"  Trend CSV         : {os.path.relpath(result['trend_csv'],    root)}")

        # Warn when the trend window is sparse so operators know gaps are present.
        # Expected cadence is daily; warn if fewer than half the requested n_runs
        # columns exist in the last (n_runs * 2) days.
        try:
            db_path = os.path.join(root, "shared", "db", "reporting.db")
            if os.path.exists(db_path):
                conn_check = sqlite3.connect(db_path)
                try:
                    window_days = args.runs * 2
                    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    from datetime import timedelta
                    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")
                    recent_dates = conn_check.execute(
                        "SELECT COUNT(DISTINCT run_date) FROM qualification_history WHERE run_date >= ?",
                        (cutoff,),
                    ).fetchone()[0]
                finally:
                    conn_check.close()
                expected_min = args.runs // 2
                if recent_dates < expected_min:
                    print(
                        f"  WARNING: Only {recent_dates} run date(s) in the last {window_days} days "
                        f"(expected at least {expected_min} for a {args.runs}-column trend window). "
                        "Pipeline may have missed several days — trend CSV will have sparse columns. "
                        "Use --date to backfill a missed day by running with staged qualification CSVs.",
                        flush=True,
                    )
        except Exception as _warn_err:
            print(f"  [snapshot_history] Could not check trend window density: {_warn_err}", flush=True)
    else:
        print("  [dry-run] No DB writes or CSVs produced.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
