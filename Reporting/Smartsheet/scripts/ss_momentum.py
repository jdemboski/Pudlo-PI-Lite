"""ss_momentum.py — Release Momentum Tracking for PI Enablement Lite.

Computes week-over-week velocity (rate of change in completion %) for every
active release by comparing the current batch against the most-recent prior
batch.  Outputs two consumer CSVs:

  ss_ipp_release_momentum_{client}_{account}.csv
      One row per release with current completion, prior completion, delta,
      velocity direction, and a trend label.

  ss_ipp_milestone_velocity_{client}_{account}.csv
      One row per (release × project_milestone) with the same deltas at
      milestone granularity.

Usage
-----
    python ss_momentum.py --root <Reporting/Smartsheet>
    python ss_momentum.py --root <Reporting/Smartsheet> --lookback 14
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
# Velocity classification thresholds
# ---------------------------------------------------------------------------
# Delta is percentage-point change in milestone completion % between batches.
_ACCEL_THRESHOLD   =  5.0   # >= 5 pp gain → Accelerating
_FLAT_THRESHOLD    =  1.0   # < 1 pp change (either direction) → Flat
_DECEL_THRESHOLD   = -1.0   # between -1 and -5 pp → Decelerating
_STALL_THRESHOLD   = -5.0   # >= 5 pp loss → Stalling (data correction?)

TERMINAL = {STATUS_COMPLETE, STATUS_NOT_APPLICABLE}


def _trend_label(delta: float | None) -> str:
    """Classify a completion-% delta into a human-readable trend."""
    if delta is None:
        return "no_prior_data"
    if delta >= _ACCEL_THRESHOLD:
        return "accelerating"
    if delta >= _FLAT_THRESHOLD:
        return "progressing"
    if delta >= _DECEL_THRESHOLD:
        return "flat"
    if delta >= _STALL_THRESHOLD:
        return "decelerating"
    return "stalling"


def _trend_emoji(label: str) -> str:
    return {
        "accelerating":  "🟢",
        "progressing":   "🔵",
        "flat":          "🟡",
        "decelerating":  "🟠",
        "stalling":      "🔴",
        "no_prior_data": "⚪",
    }.get(label, "⚪")


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _get_batch_ids(conn, client: str, account: str) -> list[int]:
    """Return all batch IDs in ascending order."""
    rows = conn.execute(
        "SELECT batch_id FROM ss_ingest_batch "
        "WHERE client = ? AND account = ? AND status IN ('success','partial') "
        "ORDER BY batch_id ASC",
        (client, account),
    ).fetchall()
    return [r[0] for r in rows]


def _completion_by_release(conn, client: str, account: str, batch_id: int) -> dict:
    """Return {release: (milestone_total, milestone_terminal, completion_pct)} for a batch.

    Reads from ss_ipp_row_history to get the snapshot at the given batch.
    Falls back to ss_ipp_row_current when only one batch exists.
    """
    # Use history snapshots: is_current=1 in that batch, or the most recent
    # snapshot at/before that batch.
    sql = """
        SELECT
            json_extract(h.payload_json, '$.release')          AS release,
            json_extract(h.payload_json, '$.depth_level')      AS depth_level,
            json_extract(h.payload_json, '$.status')           AS status,
            json_extract(h.payload_json, '$.archive')          AS archive
        FROM ss_ipp_row_history h
        WHERE h.client = ? AND h.account = ?
          AND h.batch_id = ?
          AND h.is_current = 1
    """
    rows = conn.execute(sql, (client, account, batch_id)).fetchall()

    # If no history rows for that batch (e.g. first-ever batch stored only in
    # ss_ipp_row_current), fall back to current table.
    if not rows:
        sql_cur = """
            SELECT release, depth_level, status, archive
            FROM ss_ipp_row_current
            WHERE client = ? AND account = ?
        """
        rows = conn.execute(sql_cur, (client, account)).fetchall()

    agg: dict = {}  # release → {total, terminal}
    for release, depth_level, status, archive in rows:
        if not release:
            continue
        if archive == ARCHIVE_EXCLUDED:
            continue
        try:
            dl = int(depth_level) if depth_level is not None else None
        except (ValueError, TypeError):
            continue
        if dl != DEPTH_MILESTONE:
            continue
        if release not in agg:
            agg[release] = {"total": 0, "terminal": 0, "at_risk": 0}
        agg[release]["total"] += 1
        if status in TERMINAL:
            agg[release]["terminal"] += 1
        if status == STATUS_AT_RISK:
            agg[release]["at_risk"] += 1

    result = {}
    for rel, d in agg.items():
        tot = d["total"]
        term = d["terminal"]
        pct = round(term / tot * 100, 2) if tot else None
        result[rel] = {
            "milestone_total":    tot,
            "milestone_terminal": term,
            "milestone_at_risk":  d["at_risk"],
            "completion_pct":     pct,
        }
    return result


def _completion_by_milestone(conn, client: str, account: str, batch_id: int) -> dict:
    """Return {(release, milestone): completion_pct} for a batch."""
    sql = """
        SELECT
            json_extract(h.payload_json, '$.release')           AS release,
            json_extract(h.payload_json, '$.project_milestone') AS milestone,
            json_extract(h.payload_json, '$.depth_level')       AS depth_level,
            json_extract(h.payload_json, '$.status')            AS status,
            json_extract(h.payload_json, '$.archive')           AS archive
        FROM ss_ipp_row_history h
        WHERE h.client = ? AND h.account = ?
          AND h.batch_id = ?
          AND h.is_current = 1
    """
    rows = conn.execute(sql, (client, account, batch_id)).fetchall()

    if not rows:
        sql_cur = """
            SELECT release, project_milestone, depth_level, status, archive
            FROM ss_ipp_row_current
            WHERE client = ? AND account = ?
        """
        rows = conn.execute(sql_cur, (client, account)).fetchall()

    agg: dict = {}
    for release, milestone, depth_level, status, archive in rows:
        if not release or not milestone:
            continue
        if archive == ARCHIVE_EXCLUDED:
            continue
        try:
            dl = int(depth_level) if depth_level is not None else None
        except (ValueError, TypeError):
            continue
        if dl not in (DEPTH_MILESTONE, DEPTH_SUBTASK):
            continue
        key = (release, milestone)
        if key not in agg:
            agg[key] = {"total": 0, "terminal": 0, "at_risk": 0}
        agg[key]["total"] += 1
        if status in TERMINAL:
            agg[key]["terminal"] += 1
        if status == STATUS_AT_RISK:
            agg[key]["at_risk"] += 1

    result = {}
    for (rel, ms), d in agg.items():
        tot = d["total"]
        pct = round(d["terminal"] / tot * 100, 2) if tot else None
        result[(rel, ms)] = {
            "child_total":    tot,
            "child_terminal": d["terminal"],
            "child_at_risk":  d["at_risk"],
            "completion_pct": pct,
        }
    return result


def _batch_run_ts(conn, client: str, account: str, batch_id: int) -> str | None:
    row = conn.execute(
        "SELECT run_ts_utc FROM ss_ingest_batch WHERE batch_id = ? AND client = ? AND account = ?",
        (batch_id, client, account),
    ).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Core computation
# ---------------------------------------------------------------------------

def compute_release_momentum(
    conn,
    client: str,
    account: str,
    current_batch_id: int,
    prior_batch_id: int | None,
) -> list[dict]:
    """Compute release-level momentum rows."""
    current = _completion_by_release(conn, client, account, current_batch_id)
    prior   = _completion_by_release(conn, client, account, prior_batch_id) if prior_batch_id else {}

    current_ts = _batch_run_ts(conn, client, account, current_batch_id)
    prior_ts   = _batch_run_ts(conn, client, account, prior_batch_id) if prior_batch_id else None

    rows = []
    for release, cur_d in sorted(current.items()):
        cur_pct  = cur_d["completion_pct"]
        prior_d  = prior.get(release)
        prior_pct = prior_d["completion_pct"] if prior_d else None

        delta = None
        if cur_pct is not None and prior_pct is not None:
            delta = round(cur_pct - prior_pct, 2)

        trend = _trend_label(delta)
        rows.append({
            "release":              release,
            "current_batch_id":     current_batch_id,
            "prior_batch_id":       prior_batch_id,
            "current_run_ts_utc":   current_ts,
            "prior_run_ts_utc":     prior_ts,
            "milestone_total":      cur_d["milestone_total"],
            "milestone_terminal":   cur_d["milestone_terminal"],
            "milestone_at_risk":    cur_d["milestone_at_risk"],
            "completion_pct":       cur_pct,
            "prior_completion_pct": prior_pct,
            "delta_pct":            delta,
            "trend":                trend,
            "trend_indicator":      _trend_emoji(trend),
        })
    return rows


def compute_milestone_velocity(
    conn,
    client: str,
    account: str,
    current_batch_id: int,
    prior_batch_id: int | None,
) -> list[dict]:
    """Compute milestone-level velocity rows."""
    current = _completion_by_milestone(conn, client, account, current_batch_id)
    prior   = _completion_by_milestone(conn, client, account, prior_batch_id) if prior_batch_id else {}

    current_ts = _batch_run_ts(conn, client, account, current_batch_id)

    rows = []
    for (release, milestone), cur_d in sorted(current.items()):
        cur_pct   = cur_d["completion_pct"]
        prior_d   = prior.get((release, milestone))
        prior_pct = prior_d["completion_pct"] if prior_d else None

        delta = None
        if cur_pct is not None and prior_pct is not None:
            delta = round(cur_pct - prior_pct, 2)

        trend = _trend_label(delta)
        rows.append({
            "release":              release,
            "project_milestone":    milestone,
            "current_batch_id":     current_batch_id,
            "prior_batch_id":       prior_batch_id,
            "current_run_ts_utc":   current_ts,
            "child_total":          cur_d["child_total"],
            "child_terminal":       cur_d["child_terminal"],
            "child_at_risk":        cur_d["child_at_risk"],
            "completion_pct":       cur_pct,
            "prior_completion_pct": prior_pct,
            "delta_pct":            delta,
            "trend":                trend,
            "trend_indicator":      _trend_emoji(trend),
        })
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

    print(f"[ss_momentum] root={root}")
    print(f"[ss_momentum] client={client!r}  account={account!r}")
    print(f"[ss_momentum] db={db_path}")

    batch_ids = _get_batch_ids(conn, client, account)
    if not batch_ids:
        raise RuntimeError("No successful batches found in DB — run ss_pipeline first.")

    current_batch_id = batch_ids[-1]
    prior_batch_id   = batch_ids[-2] if len(batch_ids) >= 2 else None

    print(f"[ss_momentum] current_batch={current_batch_id}  prior_batch={prior_batch_id}")

    # --- Release momentum ---
    rel_rows = compute_release_momentum(conn, client, account, current_batch_id, prior_batch_id)
    rel_cols = [
        "release",
        "current_batch_id", "prior_batch_id",
        "current_run_ts_utc", "prior_run_ts_utc",
        "milestone_total", "milestone_terminal", "milestone_at_risk",
        "completion_pct", "prior_completion_pct", "delta_pct",
        "trend", "trend_indicator",
    ]
    consumer_dir = os.path.join(root, "outputs", "consumer")
    rel_path = os.path.join(consumer_dir, f"ss_ipp_release_momentum_{c_tok}_{a_tok}.csv")
    rel_count = _write_csv(rel_path, rel_rows, rel_cols)
    print(f"[ss_momentum] release_momentum: {rel_count} rows → {os.path.basename(rel_path)}")

    # Print summary to stdout
    for r in rel_rows:
        delta_str = f"{r['delta_pct']:+.1f}pp" if r["delta_pct"] is not None else "n/a"
        print(
            f"  {r['trend_indicator']} {r['release']:<30} "
            f"{r['completion_pct'] or 0:.1f}% complete  "
            f"Δ {delta_str}  [{r['trend']}]"
        )

    # --- Milestone velocity ---
    ms_rows = compute_milestone_velocity(conn, client, account, current_batch_id, prior_batch_id)
    ms_cols = [
        "release", "project_milestone",
        "current_batch_id", "prior_batch_id", "current_run_ts_utc",
        "child_total", "child_terminal", "child_at_risk",
        "completion_pct", "prior_completion_pct", "delta_pct",
        "trend", "trend_indicator",
    ]
    ms_path = os.path.join(consumer_dir, f"ss_ipp_milestone_velocity_{c_tok}_{a_tok}.csv")
    ms_count = _write_csv(ms_path, ms_rows, ms_cols)
    print(f"[ss_momentum] milestone_velocity: {ms_count} rows → {os.path.basename(ms_path)}")

    conn.close()

    return {
        "current_batch_id":   current_batch_id,
        "prior_batch_id":     prior_batch_id,
        "release_momentum":   {"path": rel_path, "row_count": rel_count},
        "milestone_velocity": {"path": ms_path,  "row_count": ms_count},
        "status": "success",
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compute release momentum and milestone velocity from IPP batch history.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module (default: parent of scripts/).",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[ss_momentum] Done.  Status: {result['status']}")
    except Exception as exc:
        print(f"\n[ss_momentum] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
