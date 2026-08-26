"""signal_drift.py — Release signal change detection for PI Enablement Lite.

Compares the two most recent qualification snapshots in the DB and emits a
``signal_drift_YYYYMMDD.csv`` whenever a release:

  * Changed its qualification signal (e.g. aligned → significant_gap)
  * Dropped ≥ ``--pct-threshold`` points in IPP completion % (same signal)

Drift records are classified by direction and severity:

  drift_type   signal_worsened | signal_improved | signal_changed | pct_regression
  severity     CRITICAL | WARNING | INFO

Signal severity ranking (lower rank = more concerning):
  1  significant_gap          IPP ≫ JIRA — likely missing JIRA tagging
  2  significant_gap_inverse  JIRA ≫ IPP — IPP may not be updated
  3  marginal                 Gap 10–30 % — watch closely
  4  no_jira_data             No JIRA mapping (data quality)
  5  no_match                 No JIRA fix-version match (data quality)
  6  aligned                  Within ±10 % — healthy
  7  qualified                Both high, well-aligned — best

CLI
---
    python signal_drift.py --root <Reporting/>
    python signal_drift.py --root <Reporting/> --dry-run
    python signal_drift.py --root <Reporting/> --pct-threshold 10.0
    python signal_drift.py --root <Reporting/> --date 2026-08-17
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Shared-lib loader
# ---------------------------------------------------------------------------

def _load_shared_lib(reporting_root: str):
    path = os.path.join(reporting_root, "shared", "scripts", "shared_lib.py")
    spec = importlib.util.spec_from_file_location("shared_lib", path)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SCRIPT_DIR         = os.path.dirname(os.path.abspath(__file__))
_CS_ROOT            = os.path.dirname(_SCRIPT_DIR)
_CONSUMER_DIR       = os.path.join(_CS_ROOT, "outputs", "consumer")
_DEFAULT_THRESHOLD  = 5.0     # ipp_completion_pct drop in points

# Severity ranking: lower integer = more concerning
_SIGNAL_RANK: dict[str, int] = {
    "significant_gap":          1,
    "significant_gap_inverse":  2,
    "marginal":                 3,
    "no_jira_data":             4,
    "no_match":                 5,
    "aligned":                  6,
    "qualified":                7,
}
_UNKNOWN_RANK = 4   # treat unknown signals the same as no_jira_data


def signal_rank(signal: Optional[str]) -> int:
    """Return the severity rank for a signal string (lower = worse)."""
    return _SIGNAL_RANK.get((signal or "").strip(), _UNKNOWN_RANK)


# ---------------------------------------------------------------------------
# Mapping-correction helpers (SN-02 phantom drift suppression)
# ---------------------------------------------------------------------------

def get_recent_mapping_corrections(
    conn:         sqlite3.Connection,
    current_date: str,
    prior_date:   str,
) -> set[str]:
    """Return ipp_release names that had their mapping corrected in [prior_date, current_date].

    These releases should have their drift alerts suppressed because the signal
    change was caused by a sentinel fix (old mapping pointed to the wrong fix
    version), not genuine delivery slippage.

    Returns an empty set if the mapping_change_log table doesn't exist yet.
    """
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT ipp_release
            FROM   mapping_change_log
            WHERE  corrected_on BETWEEN ? AND ?
            """,
            (prior_date, current_date),
        ).fetchall()
        return {r[0] for r in rows}
    except sqlite3.OperationalError:
        # Table doesn't exist yet (pre-SN-01 DB) — safe to ignore
        return set()


# ---------------------------------------------------------------------------
# DB queries
# ---------------------------------------------------------------------------

def get_two_latest_dates(conn: sqlite3.Connection) -> Optional[tuple[str, str]]:
    """Return (current_date, prior_date) from qualification_history.

    Returns None if fewer than two distinct run_dates exist.
    """
    rows = conn.execute(
        "SELECT DISTINCT run_date FROM qualification_history ORDER BY run_date DESC LIMIT 2"
    ).fetchall()
    if len(rows) < 2:
        return None
    return rows[0][0], rows[1][0]


def load_signals_for_date(conn: sqlite3.Connection, run_date: str) -> dict[str, dict]:
    """Return a mapping of ipp_release → signal snapshot for *run_date*."""
    rows = conn.execute(
        """
        SELECT ipp_release, signal, ipp_completion_pct, jira_done_pct,
               delta_pct, ipp_at_risk
        FROM   qualification_history
        WHERE  run_date = ?
        """,
        (run_date,),
    ).fetchall()
    return {
        r[0]: {
            "signal":             r[1],
            "ipp_completion_pct": r[2],
            "jira_done_pct":      r[3],
            "delta_pct":          r[4],
            "ipp_at_risk":        r[5],
        }
        for r in rows
    }


# ---------------------------------------------------------------------------
# Drift classification
# ---------------------------------------------------------------------------

def _severity(drift_type: str, prior_signal: str, current_signal: str,
               pct_drop: Optional[float]) -> str:
    """Assign CRITICAL / WARNING / INFO severity."""
    if drift_type == "signal_worsened":
        curr_rank = signal_rank(current_signal)
        if curr_rank <= 2:          # landed on significant_gap or significant_gap_inverse
            return "CRITICAL"
        return "WARNING"

    if drift_type == "signal_changed":
        prior_rank = signal_rank(prior_signal)
        curr_rank  = signal_rank(current_signal)
        if curr_rank <= 2 or prior_rank <= 2:
            return "CRITICAL"
        return "WARNING"

    if drift_type == "pct_regression":
        return "CRITICAL" if (pct_drop or 0) >= 10.0 else "WARNING"

    # signal_improved
    return "INFO"


def classify_drift(
    release: str,
    prior: dict,
    current: dict,
    current_date: str,
    prior_date: str,
    pct_threshold: float = _DEFAULT_THRESHOLD,
) -> Optional[dict]:
    """Return a drift record dict if a noteworthy change occurred, else None."""
    prior_sig   = (prior.get("signal")   or "").strip()
    current_sig = (current.get("signal") or "").strip()
    prior_pct   = prior.get("ipp_completion_pct")
    current_pct = current.get("ipp_completion_pct")

    drift_type  = None
    pct_drop    = None

    if prior_sig != current_sig:
        prior_rank   = signal_rank(prior_sig)
        current_rank = signal_rank(current_sig)
        if current_rank < prior_rank:
            drift_type = "signal_worsened"
        elif current_rank > prior_rank:
            drift_type = "signal_improved"
        else:
            # Same rank, different signal (e.g. significant_gap ↔ significant_gap_inverse)
            drift_type = "signal_changed"
    elif prior_pct is not None and current_pct is not None:
        drop = prior_pct - current_pct
        if drop >= pct_threshold:
            drift_type = "pct_regression"
            pct_drop   = drop

    if drift_type is None:
        return None

    sev = _severity(drift_type, prior_sig, current_sig, pct_drop)

    return {
        "run_date":          current_date,
        "prior_date":        prior_date,
        "ipp_release":       release,
        "prior_signal":      prior_sig   or "—",
        "current_signal":    current_sig or "—",
        "prior_ipp_pct":     f"{prior_pct:.1f}"   if prior_pct   is not None else "",
        "current_ipp_pct":   f"{current_pct:.1f}" if current_pct is not None else "",
        "pct_change":        (
            f"{current_pct - prior_pct:+.1f}"
            if prior_pct is not None and current_pct is not None
            else ""
        ),
        "drift_type":        drift_type,
        "severity":          sev,
        "prior_at_risk":     str(prior.get("ipp_at_risk")   or ""),
        "current_at_risk":   str(current.get("ipp_at_risk") or ""),
    }


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def detect_drift(
    conn: sqlite3.Connection,
    current_date: str,
    prior_date: str,
    pct_threshold: float = _DEFAULT_THRESHOLD,
    suppressed_releases: Optional[set] = None,
) -> list[dict]:
    """Return a list of drift records between *prior_date* and *current_date*.

    Releases present in current but not prior are skipped (new release, not a drift).
    Releases present in prior but missing from current are flagged as signal_changed
    with current_signal = 'disappeared'.

    Args:
        suppressed_releases: set of ipp_release names whose drift alerts should be
            suppressed (they had mapping corrections in this window, so apparent
            signal changes are phantom drift, not genuine delivery slippage).
            Pass None to compute from mapping_change_log automatically.
    """
    if suppressed_releases is None:
        suppressed_releases = get_recent_mapping_corrections(conn, current_date, prior_date)

    prior_snap   = load_signals_for_date(conn, prior_date)
    current_snap = load_signals_for_date(conn, current_date)

    drifts: list[dict] = []

    # Check releases in prior snapshot
    for release, prior_data in prior_snap.items():
        # Suppress phantom drift for mapping-corrected releases (SN-02)
        if release in suppressed_releases:
            continue

        current_data = current_snap.get(release)
        if current_data is None:
            # Release disappeared from current snapshot
            drifts.append({
                "run_date":        current_date,
                "prior_date":      prior_date,
                "ipp_release":     release,
                "prior_signal":    prior_data.get("signal") or "—",
                "current_signal":  "disappeared",
                "prior_ipp_pct":   f"{prior_data['ipp_completion_pct']:.1f}"
                                   if prior_data.get("ipp_completion_pct") is not None else "",
                "current_ipp_pct": "",
                "pct_change":      "",
                "drift_type":      "signal_changed",
                "severity":        "WARNING",
                "prior_at_risk":   str(prior_data.get("ipp_at_risk") or ""),
                "current_at_risk": "",
            })
            continue

        record = classify_drift(
            release, prior_data, current_data, current_date, prior_date, pct_threshold
        )
        if record:
            drifts.append(record)

    # Sort: CRITICAL first, then WARNING, then INFO; within severity by release name
    _sev_order = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    drifts.sort(key=lambda d: (_sev_order.get(d["severity"], 9), d["ipp_release"]))
    return drifts


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

_DRIFT_HEADERS = [
    "run_date", "prior_date", "ipp_release",
    "prior_signal", "current_signal",
    "prior_ipp_pct", "current_ipp_pct", "pct_change",
    "drift_type", "severity",
    "prior_at_risk", "current_at_risk",
]


def export_drift_csv(drifts: list[dict], consumer_dir: str, run_date: str) -> str:
    """Write ``signal_drift_YYYYMMDD.csv``; returns the output path."""
    os.makedirs(consumer_dir, exist_ok=True)
    stamp = run_date.replace("-", "")
    path  = os.path.join(consumer_dir, f"signal_drift_{stamp}.csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=_DRIFT_HEADERS)
        w.writeheader()
        w.writerows(drifts)
    return path


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def run_drift(
    reporting_root: str,
    run_date:       str,
    pct_threshold:  float = _DEFAULT_THRESHOLD,
    dry_run:        bool  = False,
) -> dict:
    """Detect signal drift and optionally write the CSV.

    Returns:
        dict with keys: run_date, prior_date, drifts_found, critical, warning,
        info, drift_csv, dry_run, skipped (True when < 2 snapshots exist).
    """
    shared  = _load_shared_lib(reporting_root)
    db_path = os.path.join(reporting_root, "shared", "db", "reporting.db")

    if not os.path.isfile(db_path):
        return {
            "run_date": run_date, "prior_date": None,
            "drifts_found": 0, "critical": 0, "warning": 0, "info": 0,
            "drift_csv": "", "dry_run": dry_run, "skipped": True,
            "skip_reason": "reporting.db not found — run snapshot_history first",
        }

    conn = shared.open_db(db_path)
    try:
        dates = get_two_latest_dates(conn)
        if dates is None:
            return {
                "run_date": run_date, "prior_date": None,
                "drifts_found": 0, "critical": 0, "warning": 0, "info": 0,
                "drift_csv": "", "dry_run": dry_run, "skipped": True,
                "skip_reason": "fewer than 2 snapshots in DB — nothing to compare yet",
            }

        current_date, prior_date = dates
        suppressed = get_recent_mapping_corrections(conn, current_date, prior_date)
        drifts = detect_drift(conn, current_date, prior_date, pct_threshold, suppressed)

        drift_csv = ""
        if not dry_run:
            consumer_dir = os.path.join(reporting_root, "cross_source", "outputs", "consumer")
            drift_csv = export_drift_csv(drifts, consumer_dir, run_date)

    finally:
        conn.close()

    counts = {sev: sum(1 for d in drifts if d["severity"] == sev)
              for sev in ("CRITICAL", "WARNING", "INFO")}

    return {
        "run_date":     current_date,
        "prior_date":   prior_date,
        "drifts_found": len(drifts),
        "critical":     counts["CRITICAL"],
        "warning":      counts["WARNING"],
        "info":         counts["INFO"],
        "drift_csv":    drift_csv,
        "dry_run":      dry_run,
        "skipped":      False,
        "drifts":       drifts,
        "suppressed_releases": sorted(suppressed),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — release signal drift detector.",
        epilog=__doc__,
    )
    p.add_argument("--root",          required=True,         help="Path to Reporting/ root.")
    p.add_argument("--date",          default="",            help="Override run date (YYYY-MM-DD). Defaults to today UTC.")
    p.add_argument("--pct-threshold", type=float,
                   default=_DEFAULT_THRESHOLD,
                   help=f"IPP %% drop threshold to flag as pct_regression (default {_DEFAULT_THRESHOLD}).")
    p.add_argument("--dry-run",       action="store_true",   help="Detect drifts but do not write CSV.")
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[signal_drift] ERROR: root not found: {root}", file=sys.stderr)
        return 1

    run_date = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tag      = "  [DRY RUN]" if args.dry_run else ""
    print(f"[signal_drift] Detecting qualification signal drift as of {run_date}{tag}")

    result = run_drift(root, run_date, args.pct_threshold, args.dry_run)

    if result.get("skipped"):
        print(f"  Skipped: {result['skip_reason']}")
        return 0

    print(f"  Comparing  : {result['prior_date']}  →  {result['run_date']}")
    print(f"  Drifts found: {result['drifts_found']}"
          f"  (CRITICAL={result['critical']}  WARNING={result['warning']}  INFO={result['info']})")
    if result.get("suppressed_releases"):
        print(f"  Suppressed  : {', '.join(result['suppressed_releases'])}"
              " (mapping corrected by sentinel this window — phantom drift filtered)")

    drifts = result.get("drifts", [])
    if drifts:
        print()
        for d in drifts:
            sev_tag = f"[{d['severity']}]"
            pct     = f"  {d['prior_ipp_pct']} → {d['current_ipp_pct']} ({d['pct_change']} pts)" \
                      if d["pct_change"] else ""
            print(f"  {sev_tag:<12} {d['ipp_release']:<26} "
                  f"{d['prior_signal']} → {d['current_signal']}{pct}")
    else:
        print("  No significant signal changes detected.")

    if not args.dry_run and result["drift_csv"]:
        print(f"\n  Drift CSV   : {os.path.relpath(result['drift_csv'], root)}")

    # Exit 2 if any CRITICAL drifts — useful for CI gating
    if result["critical"] > 0:
        print(f"\n  ⚠  {result['critical']} CRITICAL drift(s) — review before sharing dashboards.",
              file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
