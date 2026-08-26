"""ss_implicit_risk.py — Implicit Risk Detection for PI Enablement Lite.

Surfaces risks that are NOT explicitly flagged in the IPP but are implied by
the data structure, status patterns, and batch history.  These signals form
the analytical foundation for the pre-call brief.

Risk signals computed
---------------------
1. STATUS_CHILD_DISAGREE
   A milestone's stated status conflicts with the aggregate state of its
   children:
     - COMPLETE_INCOMPLETE_CHILDREN  : parent=Complete, children not all complete
     - NOT_STARTED_ACTIVE_CHILDREN   : parent=Not Started, children have active work
     - IN_PROGRESS_AT_RISK_CHILDREN  : parent=In Progress, children are At Risk

2. STALLED_IN_PROGRESS
   A milestone is In Progress but ALL of its children are Not Started — no
   actual work is moving beneath the surface.

3. PREDECESSOR_BLOCK
   An active item depends on a predecessor that is itself not complete.
   Predecessor IDs are resolved from predecessor_raw (numeric row_id refs only;
   free-text is skipped).

4. FLAT_ACTIVE_RELEASE
   A release with active milestones that showed 0pp momentum in the most
   recent batch comparison (sourced from ss_ipp_release_momentum if available,
   otherwise computed inline).

5. AT_RISK_CLUSTER
   A milestone has >= AT_RISK_CLUSTER_THRESHOLD At Risk children — indicates
   a workstream in distress even if the milestone header is not flagged At Risk.

Outputs
-------
  ss_ipp_implicit_risk_{client}_{account}.csv
      One row per detected risk signal with severity, signal type, and
      a plain-English description suitable for use in a brief.

Usage
-----
    python ss_implicit_risk.py --root <Reporting/Smartsheet>
"""

import argparse
import csv
import os
import sys

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from ss_shared import (  # noqa: E402
    DEPTH_MILESTONE,
    STATUS_AT_RISK,
    STATUS_COMPLETE,
    STATUS_IN_PROGRESS,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_STARTED,
    get_db_path,
    load_ss_config,
    open_db,
    safe_token,
)

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
AT_RISK_CLUSTER_THRESHOLD = 3   # >= N At Risk children → AT_RISK_CLUSTER signal
TERMINAL = {STATUS_COMPLETE, STATUS_NOT_APPLICABLE}

# Severity levels (used for sorting and brief prioritisation)
SEV_HIGH   = "HIGH"
SEV_MEDIUM = "MEDIUM"
SEV_LOW    = "LOW"

_SEV_ORDER = {SEV_HIGH: 0, SEV_MEDIUM: 1, SEV_LOW: 2}


# ---------------------------------------------------------------------------
# Data loaders
# ---------------------------------------------------------------------------

def _load_milestones(conn, client, account):
    """All milestone rows with child aggregates pre-joined."""
    sql = """
        SELECT
            p.row_id,
            p.release,
            p.project_milestone,
            p.activity,
            p.status,
            p.team_responsible,
            p.activity_owner,
            p.flags,
            p.predecessor_raw,
            p.archive,
            COUNT(c.row_id)                                             AS child_count,
            SUM(CASE WHEN c.status = 'Complete'     THEN 1 ELSE 0 END) AS child_complete,
            SUM(CASE WHEN c.status = 'Not Started'  THEN 1 ELSE 0 END) AS child_not_started,
            SUM(CASE WHEN c.status = 'In Progress'  THEN 1 ELSE 0 END) AS child_in_progress,
            SUM(CASE WHEN c.status = 'At Risk'      THEN 1 ELSE 0 END) AS child_at_risk,
            SUM(CASE WHEN c.status = 'Not Applicable' THEN 1 ELSE 0 END) AS child_na
        FROM ss_ipp_row_current p
        LEFT JOIN ss_ipp_row_current c
            ON c.parent_id = p.row_id
           AND c.client = p.client AND c.account = p.account
           AND (c.archive IS NULL OR c.archive != 'Y')
        WHERE p.depth_level = ?
          AND p.client = ? AND p.account = ?
          AND (p.archive IS NULL OR p.archive != 'Y')
        GROUP BY p.row_id
    """
    rows = conn.execute(sql, (DEPTH_MILESTONE, client, account)).fetchall()
    cols = [
        "row_id", "release", "project_milestone", "activity", "status",
        "team_responsible", "activity_owner", "flags", "predecessor_raw", "archive",
        "child_count", "child_complete", "child_not_started",
        "child_in_progress", "child_at_risk", "child_na",
    ]
    return [dict(zip(cols, r)) for r in rows]


def _load_all_rows_index(conn, client, account):
    """Index of all rows by row_id → {status, activity, release, depth_level}."""
    rows = conn.execute(
        "SELECT row_id, status, activity, release, depth_level "
        "FROM ss_ipp_row_current WHERE client = ? AND account = ?",
        (client, account),
    ).fetchall()
    return {r[0]: {"status": r[1], "activity": r[2], "release": r[3], "depth_level": r[4]}
            for r in rows}


def _load_momentum(consumer_dir, client, account):
    """Load release momentum CSV if it exists; return {release: delta_pct}."""
    c_tok = safe_token(client)
    a_tok = safe_token(account)
    path = os.path.join(consumer_dir, f"ss_ipp_release_momentum_{c_tok}_{a_tok}.csv")
    if not os.path.exists(path):
        return {}
    result = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                delta = float(row["delta_pct"]) if row.get("delta_pct") else None
            except ValueError:
                delta = None
            result[row["release"]] = {
                "delta_pct":    delta,
                "trend":        row.get("trend", ""),
                "completion_pct": float(row["completion_pct"]) if row.get("completion_pct") else None,
                "milestone_total":   int(row.get("milestone_total", 0) or 0),
                "milestone_terminal":int(row.get("milestone_terminal", 0) or 0),
                "milestone_at_risk": int(row.get("milestone_at_risk", 0) or 0),
            }
    return result


# ---------------------------------------------------------------------------
# Signal detectors
# ---------------------------------------------------------------------------

def detect_status_child_disagree(milestones: list) -> list:
    """Signal 1: parent status conflicts with child aggregate state."""
    findings = []
    for m in milestones:
        if m["child_count"] == 0:
            continue
        status   = m["status"] or ""
        complete = m["child_complete"] or 0
        total    = m["child_count"]
        ns       = m["child_not_started"] or 0
        ip       = m["child_in_progress"] or 0
        ar       = m["child_at_risk"] or 0
        na       = m["child_na"] or 0

        sub_type = None
        severity = None
        description = None

        if status == STATUS_COMPLETE and complete < total:
            non_terminal = total - complete - na
            if non_terminal > 0:
                sub_type = "COMPLETE_INCOMPLETE_CHILDREN"
                severity = SEV_HIGH if ar > 0 else SEV_MEDIUM
                description = (
                    f'Marked Complete but {non_terminal} of {total} child item(s) are not done'
                    + (f', including {ar} At Risk' if ar > 0 else '')
                    + '.'
                )

        elif status == STATUS_NOT_STARTED and (ip + complete) > 0:
            sub_type = "NOT_STARTED_ACTIVE_CHILDREN"
            severity = SEV_MEDIUM
            description = (
                f'Marked Not Started but {ip + complete} child item(s) have active or '
                f'completed work underneath ({ip} In Progress, {complete} Complete).'
            )

        elif status == STATUS_IN_PROGRESS and ar > 0:
            sub_type = "IN_PROGRESS_AT_RISK_CHILDREN"
            severity = SEV_HIGH if ar >= 3 else SEV_MEDIUM
            description = (
                f'Marked In Progress but {ar} of {total} child item(s) are At Risk.'
            )

        if sub_type:
            findings.append(_make_finding(
                signal_type=f"STATUS_CHILD_DISAGREE:{sub_type}",
                severity=severity,
                milestone=m,
                description=description,
                additional={
                    "child_count":      total,
                    "child_complete":   complete,
                    "child_not_started": ns,
                    "child_in_progress": ip,
                    "child_at_risk":    ar,
                },
            ))
    return findings


def detect_stalled_in_progress(milestones: list) -> list:
    """Signal 2: In Progress milestone with ALL children Not Started."""
    findings = []
    for m in milestones:
        if m["status"] != STATUS_IN_PROGRESS:
            continue
        total = m["child_count"] or 0
        ns    = m["child_not_started"] or 0
        if total > 0 and ns == total:
            findings.append(_make_finding(
                signal_type="STALLED_IN_PROGRESS",
                severity=SEV_HIGH,
                milestone=m,
                description=(
                    f'Marked In Progress but all {total} child item(s) are Not Started — '
                    f'no work is visibly moving beneath this milestone.'
                ),
                additional={"child_count": total, "child_not_started": ns},
            ))
    return findings


def detect_predecessor_blocks(milestones: list, row_index: dict) -> list:
    """Signal 3: active item whose predecessor is also not complete."""
    findings = []
    for m in milestones:
        if m["status"] in TERMINAL:
            continue
        pred_raw = (m["predecessor_raw"] or "").strip()
        if not pred_raw or not pred_raw.isdigit():
            continue
        upstream = row_index.get(pred_raw)
        if upstream and upstream["status"] not in TERMINAL:
            findings.append(_make_finding(
                signal_type="PREDECESSOR_BLOCK",
                severity=SEV_MEDIUM,
                milestone=m,
                description=(
                    f'Depends on "{upstream["activity"]}" '
                    f'(row {pred_raw}) which is currently [{upstream["status"]}] — '
                    f'may be blocked from starting or completing.'
                ),
                additional={
                    "predecessor_row_id":     pred_raw,
                    "predecessor_activity":   upstream["activity"],
                    "predecessor_status":     upstream["status"],
                    "predecessor_release":    upstream["release"],
                },
            ))
    return findings


def detect_flat_active_releases(momentum: dict) -> list:
    """Signal 4: active release with 0pp movement and incomplete milestones."""
    findings = []
    for release, m in momentum.items():
        delta     = m["delta_pct"]
        trend     = m["trend"]
        total     = m["milestone_total"]
        terminal  = m["milestone_terminal"]
        active    = total - terminal
        completion = m["completion_pct"] or 0

        if active == 0:
            continue  # no active milestones — nothing to flag
        if delta is None:
            continue  # first batch — no prior data yet
        if trend not in ("flat", "decelerating", "stalling"):
            continue

        severity = SEV_HIGH if trend in ("decelerating", "stalling") else SEV_MEDIUM
        findings.append({
            "signal_type":        "FLAT_ACTIVE_RELEASE",
            "severity":           severity,
            "release":            release,
            "project_milestone":  "",
            "activity":           "",
            "team_responsible":   "",
            "activity_owner":     "",
            "description": (
                f'Release is {completion:.0f}% complete with {active} active milestone(s) '
                f'but showed {delta:+.1f}pp movement since the last pull '
                f'(trend: {trend}).'
            ),
            "child_count":           total,
            "child_complete":        terminal,
            "child_not_started":     "",
            "child_in_progress":     "",
            "child_at_risk":         m["milestone_at_risk"],
            "predecessor_row_id":    "",
            "predecessor_activity":  "",
            "predecessor_status":    "",
        })
    return findings


def detect_at_risk_clusters(milestones: list) -> list:
    """Signal 5: milestone with >= threshold At Risk children but not self At Risk."""
    findings = []
    for m in milestones:
        ar = m["child_at_risk"] or 0
        if ar < AT_RISK_CLUSTER_THRESHOLD:
            continue
        if m["status"] == STATUS_AT_RISK:
            continue  # already explicitly flagged
        if m["status"] in TERMINAL:
            continue
        findings.append(_make_finding(
            signal_type="AT_RISK_CLUSTER",
            severity=SEV_HIGH if ar >= 5 else SEV_MEDIUM,
            milestone=m,
            description=(
                f'{ar} of {m["child_count"]} child item(s) are At Risk beneath this '
                f'milestone, but the milestone itself is marked [{m["status"]}]. '
                f'Consider escalating milestone status.'
            ),
            additional={"child_count": m["child_count"], "child_at_risk": ar},
        ))
    return findings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_finding(signal_type, severity, milestone, description, additional=None):
    d = additional or {}
    return {
        "signal_type":          signal_type,
        "severity":             severity,
        "release":              milestone.get("release", ""),
        "project_milestone":    milestone.get("project_milestone", ""),
        "activity":             milestone.get("activity", ""),
        "team_responsible":     milestone.get("team_responsible", ""),
        "activity_owner":       milestone.get("activity_owner", ""),
        "milestone_status":     milestone.get("status", ""),
        "description":          description,
        "child_count":          d.get("child_count", ""),
        "child_complete":       d.get("child_complete", ""),
        "child_not_started":    d.get("child_not_started", ""),
        "child_in_progress":    d.get("child_in_progress", ""),
        "child_at_risk":        d.get("child_at_risk", ""),
        "predecessor_row_id":   d.get("predecessor_row_id", ""),
        "predecessor_activity": d.get("predecessor_activity", ""),
        "predecessor_status":   d.get("predecessor_status", ""),
    }


_OUTPUT_COLS = [
    "severity", "signal_type",
    "release", "project_milestone", "activity",
    "team_responsible", "activity_owner", "milestone_status",
    "description",
    "child_count", "child_complete", "child_not_started",
    "child_in_progress", "child_at_risk",
    "predecessor_row_id", "predecessor_activity", "predecessor_status",
]


def _write_csv(path, rows, fieldnames):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root    = os.path.abspath(args.root)
    cfg     = load_ss_config(root)
    client  = cfg.get("client",  "unknown_client")
    account = cfg.get("account", "unknown_account")
    c_tok   = safe_token(client)
    a_tok   = safe_token(account)

    db_path = get_db_path(root)
    conn    = open_db(db_path)

    print(f"[ss_implicit_risk] root={root}")
    print(f"[ss_implicit_risk] client={client!r}  account={account!r}")

    milestones = _load_milestones(conn, client, account)
    row_index  = _load_all_rows_index(conn, client, account)
    consumer_dir = os.path.join(root, "outputs", "consumer")
    momentum   = _load_momentum(consumer_dir, client, account)

    print(f"[ss_implicit_risk] {len(milestones)} milestones loaded, {len(momentum)} releases in momentum data")

    # Run all detectors
    findings = []
    findings += detect_status_child_disagree(milestones)
    findings += detect_stalled_in_progress(milestones)
    findings += detect_predecessor_blocks(milestones, row_index)
    findings += detect_flat_active_releases(momentum)
    findings += detect_at_risk_clusters(milestones)

    # Deduplicate by (signal_type, release, activity)
    seen = set()
    unique = []
    for f in findings:
        key = (f["signal_type"], f["release"], f["activity"])
        if key not in seen:
            seen.add(key)
            unique.append(f)

    # Sort: severity first, then release, then signal type
    unique.sort(key=lambda f: (
        _SEV_ORDER.get(f["severity"], 9),
        f["release"],
        f["signal_type"],
    ))

    # Print summary
    high   = [f for f in unique if f["severity"] == SEV_HIGH]
    medium = [f for f in unique if f["severity"] == SEV_MEDIUM]
    low    = [f for f in unique if f["severity"] == SEV_LOW]
    print(f"[ss_implicit_risk] Findings: {len(high)} HIGH, {len(medium)} MEDIUM, {len(low)} LOW")

    by_type: dict = {}
    for f in unique:
        st = f["signal_type"]
        by_type[st] = by_type.get(st, 0) + 1
    for sig_type, count in sorted(by_type.items()):
        print(f"  {count:>3}  {sig_type}")

    # Write output
    out_path = os.path.join(consumer_dir, f"ss_ipp_implicit_risk_{c_tok}_{a_tok}.csv")
    count = _write_csv(out_path, unique, _OUTPUT_COLS)
    print(f"[ss_implicit_risk] {count} findings → {os.path.basename(out_path)}")

    conn.close()

    return {
        "finding_count":  count,
        "high_count":     len(high),
        "medium_count":   len(medium),
        "low_count":      len(low),
        "by_signal_type": by_type,
        "output_path":    out_path,
        "status":         "success",
    }


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Detect implicit risks in IPP data from status patterns and hierarchy.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module.",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[ss_implicit_risk] Done.  Status: {result['status']}")
    except Exception as exc:
        print(f"\n[ss_implicit_risk] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
