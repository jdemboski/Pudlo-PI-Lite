"""ss_owner_risk.py — Owner Workload & Concentration Risk for PI Enablement Lite.

Surfaces two complementary risk views from live IPP data:

  1. Owner Workload — how many active milestones/subtasks each named owner
     holds, broken down by release and status.  Owners with high counts are
     delivery single-points-of-failure.

  2. Concentration Risk — per-release view of which owners carry a
     disproportionate share of active work, plus an aggregate "key person risk"
     score (what % of a release's active milestones would be ownerless if a
     single person were unavailable).

Outputs two consumer CSVs:

  ss_ipp_owner_workload_{client}_{account}.csv
      One row per (activity_owner × release) with counts by status.

  ss_ipp_concentration_risk_{client}_{account}.csv
      One row per (release × activity_owner) ranked by milestone share,
      with a concentration_flag when a single owner holds >= CONC_THRESHOLD %
      of a release's active milestones.

Usage
-----
    python ss_owner_risk.py --root <Reporting/Smartsheet>
    python ss_owner_risk.py --root <Reporting/Smartsheet> --concentration-threshold 30
"""

import argparse
import csv
import os
import sys

# ---------------------------------------------------------------------------
# Path setup — mirror ss_pipeline.py pattern exactly
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from ss_shared import (  # noqa: E402
    ARCHIVE_EXCLUDED,
    DEPTH_MILESTONE,
    DEPTH_SUBTASK,
    STATUS_AT_RISK,
    STATUS_COMPLETE,
    STATUS_NOT_APPLICABLE,
    get_db_path,
    load_ss_config,
    open_db,
    safe_token,
)

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
# An owner holding >= this % of a release's active milestones is flagged.
_DEFAULT_CONC_THRESHOLD = 25  # percent

TERMINAL  = {STATUS_COMPLETE, STATUS_NOT_APPLICABLE}
_UNOWNED  = "(unassigned)"
_WORKLOAD_LABEL = "key_person_risk"


# ---------------------------------------------------------------------------
# DB query
# ---------------------------------------------------------------------------

def _fetch_milestone_rows(conn, client: str, account: str) -> list[tuple]:
    """Fetch active milestone rows needed for both workload and concentration."""
    sql = """
        SELECT
            COALESCE(NULLIF(TRIM(activity_owner), ''), '(unassigned)') AS owner,
            release,
            status,
            flags,
            project_milestone,
            activity
        FROM ss_ipp_row_current
        WHERE client = ? AND account = ?
          AND depth_level = ?
          AND (archive IS NULL OR archive != ?)
        ORDER BY release, owner
    """
    return conn.execute(sql, (client, account, DEPTH_MILESTONE, ARCHIVE_EXCLUDED)).fetchall()


def _fetch_subtask_rows(conn, client: str, account: str) -> list[tuple]:
    """Fetch active subtask rows for owner workload count."""
    sql = """
        SELECT
            COALESCE(NULLIF(TRIM(activity_owner), ''), '(unassigned)') AS owner,
            release,
            status
        FROM ss_ipp_row_current
        WHERE client = ? AND account = ?
          AND depth_level = ?
          AND (archive IS NULL OR archive != ?)
        ORDER BY release, owner
    """
    return conn.execute(sql, (client, account, DEPTH_SUBTASK, ARCHIVE_EXCLUDED)).fetchall()


# ---------------------------------------------------------------------------
# Aggregation helpers
# ---------------------------------------------------------------------------

def _agg_workload(milestone_rows: list, subtask_rows: list) -> list[dict]:
    """Build owner × release workload summary."""
    # Keyed by (owner, release)
    agg: dict = {}

    def _key_init():
        return {
            "milestone_total": 0,
            "milestone_active": 0,
            "milestone_complete": 0,
            "milestone_at_risk": 0,
            "milestone_overdue": 0,
            "subtask_total": 0,
            "subtask_active": 0,
            "subtask_complete": 0,
        }

    for owner, release, status, flags, milestone, activity in milestone_rows:
        k = (owner, release or "")
        if k not in agg:
            agg[k] = _key_init()
        d = agg[k]
        d["milestone_total"] += 1
        if status in TERMINAL:
            d["milestone_complete"] += 1
        else:
            d["milestone_active"] += 1
        if status == STATUS_AT_RISK:
            d["milestone_at_risk"] += 1
        if flags:
            d["milestone_overdue"] += 1

    for owner, release, status in subtask_rows:
        k = (owner, release or "")
        if k not in agg:
            agg[k] = _key_init()
        d = agg[k]
        d["subtask_total"] += 1
        if status in TERMINAL:
            d["subtask_complete"] += 1
        else:
            d["subtask_active"] += 1

    rows = []
    for (owner, release), d in sorted(agg.items(), key=lambda x: (x[0][1], -x[0][0].startswith("("), x[0][0])):
        active_ms = d["milestone_active"]
        rows.append({
            "activity_owner":       owner,
            "release":              release,
            "milestone_total":      d["milestone_total"],
            "milestone_active":     active_ms,
            "milestone_complete":   d["milestone_complete"],
            "milestone_at_risk":    d["milestone_at_risk"],
            "milestone_overdue":    d["milestone_overdue"],
            "subtask_total":        d["subtask_total"],
            "subtask_active":       d["subtask_active"],
            "subtask_complete":     d["subtask_complete"],
            "active_item_total":    active_ms + d["subtask_active"],
        })
    return rows


def _agg_concentration(milestone_rows: list, threshold_pct: int) -> list[dict]:
    """Build concentration-risk rows per (release × owner)."""
    # First pass: count active milestones per (release, owner) and per release
    by_release_owner: dict = {}  # (release, owner) → {active, at_risk, overdue}
    release_active_totals: dict = {}  # release → total active milestones

    for owner, release, status, flags, milestone, activity in milestone_rows:
        rel = release or ""
        is_active = status not in TERMINAL
        k = (rel, owner)
        if k not in by_release_owner:
            by_release_owner[k] = {"active": 0, "at_risk": 0, "overdue": 0, "milestones": []}
        if is_active:
            by_release_owner[k]["active"] += 1
            release_active_totals[rel] = release_active_totals.get(rel, 0) + 1
        if status == STATUS_AT_RISK:
            by_release_owner[k]["at_risk"] += 1
        if flags:
            by_release_owner[k]["overdue"] += 1
        if milestone and milestone not in by_release_owner[k]["milestones"]:
            by_release_owner[k]["milestones"].append(milestone)

    rows = []
    for (release, owner), d in sorted(by_release_owner.items()):
        active_ms     = d["active"]
        release_total = release_active_totals.get(release, 0)
        share_pct     = round(active_ms / release_total * 100, 1) if release_total else None
        flag          = (
            share_pct is not None
            and share_pct >= threshold_pct
            and owner != _UNOWNED
            and active_ms > 0
        )
        rows.append({
            "release":                  release,
            "activity_owner":           owner,
            "active_milestones_owned":  active_ms,
            "release_active_total":     release_total,
            "share_of_release_pct":     share_pct,
            "at_risk_milestones":       d["at_risk"],
            "overdue_milestones":       d["overdue"],
            "concentration_flag":       "YES" if flag else "",
            "concentration_threshold_pct": threshold_pct,
        })

    # Sort: flagged first, then by release + descending share
    rows.sort(key=lambda r: (
        r["release"],
        0 if r["concentration_flag"] == "YES" else 1,
        -(r["share_of_release_pct"] or 0),
    ))
    return rows


# ---------------------------------------------------------------------------
# CSV writer
# ---------------------------------------------------------------------------

def _write_csv(path: str, rows: list, fieldnames: list) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ---------------------------------------------------------------------------
# Summary helpers
# ---------------------------------------------------------------------------

def _print_workload_summary(rows: list) -> None:
    """Print top owners by active milestone count (cross-release)."""
    owner_totals: dict = {}
    for r in rows:
        o = r["activity_owner"]
        if o == _UNOWNED:
            continue
        owner_totals[o] = owner_totals.get(o, 0) + r["milestone_active"]
    top = sorted(owner_totals.items(), key=lambda x: -x[1])[:10]
    print("[ss_owner_risk] Top owners by active milestones (all releases):")
    for owner, cnt in top:
        print(f"  {cnt:>4}  {owner}")


def _print_concentration_summary(rows: list) -> None:
    flagged = [r for r in rows if r["concentration_flag"] == "YES"]
    print(f"[ss_owner_risk] Concentration flags: {len(flagged)} (owner × release pairs above threshold)")
    for r in flagged:
        print(
            f"  ⚠  {r['activity_owner']:<30} | {r['release']:<25} | "
            f"{r['share_of_release_pct']}% of active milestones ({r['active_milestones_owned']} of {r['release_active_total']})"
        )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root      = os.path.abspath(args.root)
    cfg       = load_ss_config(root)
    client    = cfg.get("client",  "unknown_client")
    account   = cfg.get("account", "unknown_account")
    c_tok     = safe_token(client)
    a_tok     = safe_token(account)
    threshold = getattr(args, "concentration_threshold", _DEFAULT_CONC_THRESHOLD)

    db_path = get_db_path(root)
    conn    = open_db(db_path)

    print(f"[ss_owner_risk] root={root}")
    print(f"[ss_owner_risk] client={client!r}  account={account!r}")
    print(f"[ss_owner_risk] concentration_threshold={threshold}%")

    ms_rows = _fetch_milestone_rows(conn, client, account)
    st_rows = _fetch_subtask_rows(conn, client, account)

    print(f"[ss_owner_risk] {len(ms_rows)} milestone rows, {len(st_rows)} subtask rows loaded")

    consumer_dir = os.path.join(root, "outputs", "consumer")

    # --- Workload ---
    wl_rows = _agg_workload(ms_rows, st_rows)
    wl_cols = [
        "activity_owner", "release",
        "milestone_total", "milestone_active", "milestone_complete",
        "milestone_at_risk", "milestone_overdue",
        "subtask_total", "subtask_active", "subtask_complete",
        "active_item_total",
    ]
    wl_path  = os.path.join(consumer_dir, f"ss_ipp_owner_workload_{c_tok}_{a_tok}.csv")
    wl_count = _write_csv(wl_path, wl_rows, wl_cols)
    print(f"[ss_owner_risk] owner_workload: {wl_count} rows → {os.path.basename(wl_path)}")
    _print_workload_summary(wl_rows)

    # --- Concentration risk ---
    cr_rows = _agg_concentration(ms_rows, threshold)
    cr_cols = [
        "release", "activity_owner",
        "active_milestones_owned", "release_active_total", "share_of_release_pct",
        "at_risk_milestones", "overdue_milestones",
        "concentration_flag", "concentration_threshold_pct",
    ]
    cr_path  = os.path.join(consumer_dir, f"ss_ipp_concentration_risk_{c_tok}_{a_tok}.csv")
    cr_count = _write_csv(cr_path, cr_rows, cr_cols)
    print(f"[ss_owner_risk] concentration_risk: {cr_count} rows → {os.path.basename(cr_path)}")
    _print_concentration_summary(cr_rows)

    conn.close()

    return {
        "owner_workload":      {"path": wl_path, "row_count": wl_count},
        "concentration_risk":  {"path": cr_path, "row_count": cr_count},
        "concentration_flags": sum(1 for r in cr_rows if r["concentration_flag"] == "YES"),
        "status": "success",
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compute owner workload and concentration risk from live IPP data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module (default: parent of scripts/).",
    )
    p.add_argument(
        "--concentration-threshold",
        type=int,
        default=_DEFAULT_CONC_THRESHOLD,
        dest="concentration_threshold",
        help=f"Pct share at which an owner is flagged for concentration risk (default: {_DEFAULT_CONC_THRESHOLD}).",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[ss_owner_risk] Done.  Status: {result['status']}")
    except Exception as exc:
        print(f"\n[ss_owner_risk] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
