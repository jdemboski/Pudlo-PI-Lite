"""gap_review.py — Qualification gap confirmation packet generator.

Produces two CSVs from the latest cross-source qualification results:

  1. gap_review_summary_{client}_{account}.csv
       One row per significant-gap / ipp-ahead / jira-ahead release.
       Includes a blank "gap_explanation" column for team annotation.

  2. gap_review_milestones_{client}_{account}.csv
       One row per IPP milestone in each flagged release.
       Shows exactly which milestones are driving the gap.
       Includes blank "team_comment" column for team annotation.

Intended use: share with team leads for release-level gap confirmation.
They annotate the CSVs and return; findings feed into the hygiene backlog.

Usage
-----
    python gap_review.py --root <Reporting/>
        [--signals significant_gap,ipp_ahead,jira_ahead]   # default: significant_gap
        [--output-dir <path>]
        [--ss-client <client>] [--ss-account <account>]
"""

import argparse
import csv
import json
import os
import sqlite3
import sys
from typing import Optional

# ---------------------------------------------------------------------------
# Path injection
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

from shared_lib import get_db_path, open_db  # noqa: E402

# ---------------------------------------------------------------------------
# Query: latest qualification results for flagged releases
# ---------------------------------------------------------------------------

_SQL_FLAGGED_RELEASES = """
SELECT
    ipp_release, jira_fix_version, match_type, signal, direction, delta_pct,
    ipp_total_milestones, ipp_terminal_milestones, ipp_completion_pct,
    ipp_in_progress, ipp_at_risk, ipp_not_started, ipp_archive_pending,
    ipp_total_subtasks, ipp_terminal_subtasks, ipp_subtask_completion_pct,
    jira_total_issues, jira_done_issues, jira_done_pct,
    jira_in_progress_issues, jira_backlog_issues,
    notes
FROM cross_source_qualification_latest
WHERE client = ? AND account = ?
  AND signal IN ({signal_placeholders})
ORDER BY ABS(COALESCE(delta_pct, 0)) DESC, ipp_release
"""

# ---------------------------------------------------------------------------
# Query: milestones for a specific release
# ---------------------------------------------------------------------------

_SQL_MILESTONES = """
SELECT
    row_id,
    activity,
    project_milestone,
    team_responsible,
    workstreams_json,
    status,
    start_date,
    end_date,
    flags         AS overdue_flag,
    archive,
    activity_owner,
    jira_issue_keys_json
FROM ss_ipp_row_current
WHERE client = ? AND account = ?
  AND release  = ?
  AND depth_level = 2
  AND (archive IS NULL OR archive != 'Y')
ORDER BY project_milestone, team_responsible, activity
"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt(v) -> str:
    """Format a value for CSV — None → empty string."""
    if v is None:
        return ""
    return str(v)


def _pct(v) -> str:
    if v is None:
        return ""
    try:
        return f"{float(v):.1f}"
    except (TypeError, ValueError):
        return str(v)


# ---------------------------------------------------------------------------
# Build summary CSV
# ---------------------------------------------------------------------------

_SUMMARY_COLS = [
    "ipp_release", "jira_fix_version", "signal", "direction", "delta_pct",
    "ipp_completion_pct", "ipp_total_milestones", "ipp_terminal_milestones",
    "ipp_at_risk", "ipp_in_progress",
    "jira_done_pct", "jira_total_issues", "jira_done_issues",
    "jira_in_progress_issues",
    "qualification_notes",
    "gap_explanation",      # blank — for team to fill
    "action_items",         # blank — for team to fill
]


def build_summary_csv(
    conn: sqlite3.Connection,
    client: str,
    account: str,
    signals: list,
    output_path: str,
) -> int:
    """Write gap_review_summary CSV.  Returns row count."""
    ph = ",".join("?" * len(signals))
    sql = _SQL_FLAGGED_RELEASES.format(signal_placeholders=ph)
    rows = conn.execute(sql, [client, account] + signals).fetchall()

    col_names_raw = [
        "ipp_release", "jira_fix_version", "match_type", "signal", "direction",
        "delta_pct", "ipp_total_milestones", "ipp_terminal_milestones",
        "ipp_completion_pct", "ipp_in_progress", "ipp_at_risk", "ipp_not_started",
        "ipp_archive_pending", "ipp_total_subtasks", "ipp_terminal_subtasks",
        "ipp_subtask_completion_pct", "jira_total_issues", "jira_done_issues",
        "jira_done_pct", "jira_in_progress_issues", "jira_backlog_issues", "notes",
    ]

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(_SUMMARY_COLS)
        for row in rows:
            d = dict(zip(col_names_raw, row))
            w.writerow([
                _fmt(d.get("ipp_release")),
                _fmt(d.get("jira_fix_version")),
                _fmt(d.get("signal")),
                _fmt(d.get("direction")),
                _pct(d.get("delta_pct")),
                _pct(d.get("ipp_completion_pct")),
                _fmt(d.get("ipp_total_milestones")),
                _fmt(d.get("ipp_terminal_milestones")),
                _fmt(d.get("ipp_at_risk")),
                _fmt(d.get("ipp_in_progress")),
                _pct(d.get("jira_done_pct")),
                _fmt(d.get("jira_total_issues")),
                _fmt(d.get("jira_done_issues")),
                _fmt(d.get("jira_in_progress_issues")),
                _fmt(d.get("notes")),
                "",   # gap_explanation — blank for team
                "",   # action_items    — blank for team
            ])
    return len(rows)


# ---------------------------------------------------------------------------
# Build milestone detail CSV
# ---------------------------------------------------------------------------

_MILESTONE_TERMINAL_STATUSES = {"Complete", "Not Applicable"}

_MILESTONE_COLS = [
    "ipp_release", "jira_fix_version", "signal", "delta_pct",
    "ipp_completion_pct", "jira_done_pct",
    "row_id", "activity", "project_milestone",
    "team_responsible", "workstream", "status", "is_terminal",
    "start_date", "end_date", "overdue_flag",
    "archive", "activity_owner", "jira_issue_keys",
    "team_comment",   # blank — for team to fill
]


def build_milestone_csv(
    conn: sqlite3.Connection,
    client: str,
    account: str,
    signals: list,
    output_path: str,
) -> int:
    """Write gap_review_milestones CSV.  Returns row count."""
    ph = ",".join("?" * len(signals))
    sql = _SQL_FLAGGED_RELEASES.format(signal_placeholders=ph)
    flagged = conn.execute(sql, [client, account] + signals).fetchall()

    flagged_col_names = [
        "ipp_release", "jira_fix_version", "match_type", "signal", "direction",
        "delta_pct", "ipp_total_milestones", "ipp_terminal_milestones",
        "ipp_completion_pct", "ipp_in_progress", "ipp_at_risk", "ipp_not_started",
        "ipp_archive_pending", "ipp_total_subtasks", "ipp_terminal_subtasks",
        "ipp_subtask_completion_pct", "jira_total_issues", "jira_done_issues",
        "jira_done_pct", "jira_in_progress_issues", "jira_backlog_issues", "notes",
    ]

    total_rows = 0
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(_MILESTONE_COLS)

        for raw in flagged:
            rel_d = dict(zip(flagged_col_names, raw))
            ipp_rel  = rel_d["ipp_release"]
            jira_fv  = rel_d.get("jira_fix_version") or ""
            signal   = rel_d["signal"]
            delta    = _pct(rel_d.get("delta_pct"))
            ipp_pct  = _pct(rel_d.get("ipp_completion_pct"))
            jira_pct = _pct(rel_d.get("jira_done_pct"))

            milestones = conn.execute(
                _SQL_MILESTONES, (client, account, ipp_rel)
            ).fetchall()

            for ms in milestones:
                (row_id, activity, project_ms, team, ws_json,
                 status, start_d, end_d, overdue, archive,
                 owner, jira_keys_json) = ms

                # Expand workstreams
                try:
                    ws_list = json.loads(ws_json) if ws_json else []
                except Exception:
                    ws_list = []
                workstream = "; ".join(ws_list) if ws_list else "(unassigned)"

                # Expand JIRA keys
                try:
                    jira_keys = json.loads(jira_keys_json) if jira_keys_json else []
                except Exception:
                    jira_keys = []
                jira_keys_str = "; ".join(jira_keys) if jira_keys else ""

                is_terminal = "Yes" if status in _MILESTONE_TERMINAL_STATUSES else "No"

                w.writerow([
                    ipp_rel, jira_fv, signal, delta, ipp_pct, jira_pct,
                    _fmt(row_id), _fmt(activity), _fmt(project_ms),
                    _fmt(team), workstream, _fmt(status), is_terminal,
                    _fmt(start_d), _fmt(end_d), _fmt(overdue),
                    _fmt(archive), _fmt(owner), jira_keys_str,
                    "",   # team_comment — blank for team
                ])
                total_rows += 1

    return total_rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_gap_review(
    reporting_root: str,
    ss_client: str = "",
    ss_account: str = "",
    signals: Optional[list] = None,
    output_dir: str = "",
) -> dict:
    """Generate gap review packet.  Returns summary dict."""
    if signals is None:
        signals = ["significant_gap"]

    # Load ss_engagement_config for client/account defaults
    ss_cfg_path = os.path.join(
        reporting_root, "Smartsheet", "config", "ss_engagement_config.json"
    )
    if not ss_client or not ss_account:
        if os.path.isfile(ss_cfg_path):
            with open(ss_cfg_path, encoding="utf-8") as fh:
                ss_cfg = json.load(fh)
            ss_client  = ss_client  or ss_cfg.get("client",  "")
            ss_account = ss_account or ss_cfg.get("account", "")

    ss_module_root = os.path.join(reporting_root, "Smartsheet")
    db_path = get_db_path(ss_module_root)
    conn    = open_db(db_path)

    if not output_dir:
        output_dir = os.path.join(
            reporting_root, "cross_source", "outputs", "consumer"
        )

    safe_c = ss_client.replace(" ", "_").lower()
    safe_a = ss_account.replace(" ", "_").lower()
    summary_path   = os.path.join(
        output_dir, f"gap_review_summary_{safe_c}_{safe_a}.csv"
    )
    milestone_path = os.path.join(
        output_dir, f"gap_review_milestones_{safe_c}_{safe_a}.csv"
    )

    summary_rows   = build_summary_csv(conn, ss_client, ss_account, signals, summary_path)
    milestone_rows = build_milestone_csv(conn, ss_client, ss_account, signals, milestone_path)
    conn.close()

    return {
        "status":        "ok",
        "signals":       signals,
        "summary_rows":  summary_rows,
        "milestone_rows": milestone_rows,
        "outputs": {
            "summary":   summary_path,
            "milestones": milestone_path,
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="Generate gap confirmation packet for team review."
    )
    p.add_argument("--root", required=True,
                   help="Path to Reporting/ directory.")
    p.add_argument("--signals", default="significant_gap",
                   help="Comma-separated qualification signals to include "
                        "(default: significant_gap). "
                        "Options: significant_gap, ipp_ahead, jira_ahead, aligned, no_jira_data")
    p.add_argument("--ss-client",  default="")
    p.add_argument("--ss-account", default="")
    p.add_argument("--output-dir", default="")
    args = p.parse_args(argv)

    root    = os.path.normpath(args.root)
    signals = [s.strip() for s in args.signals.split(",") if s.strip()]

    result = run_gap_review(
        reporting_root=root,
        ss_client=args.ss_client,
        ss_account=args.ss_account,
        signals=signals,
        output_dir=args.output_dir,
    )

    if result["status"] != "ok":
        print(f"[gap_review] ERROR: {result}", file=sys.stderr)
        return 1

    print(f"[gap_review] Signals included: {', '.join(result['signals'])}")
    print(f"[gap_review] Summary  : {result['summary_rows']} release(s)  →  {result['outputs']['summary']}")
    print(f"[gap_review] Milestones: {result['milestone_rows']} row(s)    →  {result['outputs']['milestones']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
