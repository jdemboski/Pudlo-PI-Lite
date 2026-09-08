"""
delivery_context.py — Shared delivery picture builder for intelligence synthesis.

Computes a per-release delivery context from the reporting DB: workstream features,
blocking RAID/CR consequences, velocity, defect signals, and milestone gate proximity.

Public API:
    build_delivery_context(conn, near_term_releases, all_releases) -> dict[str, dict]

Each release entry contains:
    stage_distribution, active_stage, velocity, workstreams, defect_signals,
    milestone_gates, open_crs

Never raises — all query functions return empty/default structures on error.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

_CLIENT = "SW"
_ACCOUNT = "BIOS"

_FUNNEL_STAGE_MAP = {
    "Backlog": "backlog", "New": "backlog", "To Do": "backlog",
    "Refinement": "backlog", "Analysis": "backlog", "Plan": "backlog",
    "In Progress": "in_progress", "Ready for Development": "in_progress",
    "Assessment": "in_progress", "Review": "in_progress",
    "Workstream Review": "in_progress", "Endorser Review": "in_progress",
    "SIT Testing": "sit", "Ready for SIT": "sit",
    "UAT Testing": "uat", "Ready for UAT": "uat",
    "Done": "done", "Closed": "done", "Resolved": "done",
    "Cancelled": "done", "Not Applicable": "done",
}

_DONE_STATUSES = {"Done", "Closed", "Resolved", "Cancelled", "Not Applicable"}


def _derive_active_stage(stage_dist: dict) -> str:
    """Classify the current delivery phase of a release from its stage distribution."""
    remaining = (
        stage_dist.get("backlog", 0)
        + stage_dist.get("in_progress", 0)
        + stage_dist.get("sit", 0)
        + stage_dist.get("uat", 0)
    )
    if remaining == 0:
        return "closing"
    uat_share = stage_dist.get("uat", 0) / max(remaining, 1)
    sit_share = stage_dist.get("sit", 0) / max(remaining, 1)
    if uat_share >= 0.10:
        return "uat"
    if sit_share >= 0.10:
        return "sit"
    if stage_dist.get("in_progress", 0) > stage_dist.get("backlog", 0):
        return "in_progress"
    return "planning"


def build_delivery_context(
    conn: sqlite3.Connection,
    near_term_releases: list[str],
    all_releases: list[str],
) -> dict[str, dict]:
    """Return a per-release delivery picture for all near-term releases.

    Calls each sub-function independently so a failure in one does not
    prevent other releases or other data types from being populated.
    """
    result: dict[str, dict] = {}

    for release in near_term_releases:
        ctx = _empty_release_context()

        # Stage distribution
        try:
            rows = conn.execute("""
                SELECT ifv.status, COUNT(*) AS n
                FROM issue_fix_version ifv
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ?
                  AND ifv.issue_type = 'Feature'
                GROUP BY ifv.status
            """, [release]).fetchall()
            dist: dict[str, int] = {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 0}
            for row in rows:
                bucket = _FUNNEL_STAGE_MAP.get(row["status"], "in_progress")
                dist[bucket] = dist.get(bucket, 0) + row["n"]
            ctx["stage_distribution"] = dist
            ctx["active_stage"] = _derive_active_stage(dist)
        except Exception:
            pass

        ctx["workstreams"] = _workstream_features(conn, release)

        # Attach blocking consequences to workstreams
        consequences = _blocking_consequences(conn, release)
        for bc in consequences:
            for feature in bc["blocks_features"]:
                for _ws_name, ws_data in ctx["workstreams"].items():
                    for stage_features in ws_data["features_by_stage"].values():
                        if any(f["key"] == feature["key"] for f in stage_features):
                            existing_keys = [c["raid_key"] for c in ws_data["blocking_consequences"]]
                            if bc["raid_key"] not in existing_keys:
                                ws_data["blocking_consequences"].append(bc)

        ctx["velocity"] = _release_velocity(conn, release)
        ctx["defect_signals"] = _defect_signals(conn, release)
        ctx["milestone_gates"] = _milestone_gates_for_release(conn, release)
        ctx["open_crs"] = _open_crs_for_release(conn, release)

        result[release] = ctx

    return result


def _empty_release_context() -> dict:
    return {
        "stage_distribution": {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 0},
        "active_stage": "planning",
        "velocity": {"completion_delta_14d": None, "trajectory": "unknown"},
        "workstreams": {},
        "defect_signals": {
            "open_p1_p2": 0, "trend_direction": "stable",
            "late_breaking_count": 0, "oldest_critical_days": None,
        },
        "milestone_gates": [],
        "open_crs": [],
    }


def _workstream_features(conn: sqlite3.Connection, release: str) -> dict[str, dict]:
    """Features for a release grouped by first component, then by delivery stage."""
    try:
        rows = conn.execute("""
            SELECT ic.issue_key, ic.summary, ifv.status, ic.assignee, ic.extras_json
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            WHERE rm.ipp_release = ?
              AND ifv.issue_type = 'Feature'
              AND ic.active_flag = 1
            ORDER BY ifv.status, ic.issue_key
        """, [release]).fetchall()
    except Exception:
        return {}

    result: dict[str, dict] = {}
    empty_stages = lambda: {"backlog": [], "in_progress": [], "sit": [], "uat": [], "done": []}

    for row in rows:
        extras = {}
        try:
            extras = json.loads(row["extras_json"] or "{}")
        except Exception:
            pass
        components = extras.get("components") or []
        workstream = components[0] if components else "Unclassified"

        stage = _FUNNEL_STAGE_MAP.get(row["status"], "in_progress")
        feature = {
            "key": row["issue_key"],
            "summary": row["summary"],
            "assignee": row["assignee"] or "",
            "status": row["status"],
        }
        ws = result.setdefault(workstream, {"features_by_stage": empty_stages(), "blocking_consequences": []})
        ws["features_by_stage"].setdefault(stage, []).append(feature)

    return result


def _blocking_consequences(conn: sqlite3.Connection, release: str) -> list[dict]:
    """RAID/CR items with outbound Blocks links to active features in this release.

    Filtered to action_priority IN ('Critical', 'High') and excludes features
    in a done/closed/resolved status. Groups multiple blocked features per RAID.
    """
    try:
        rows = conn.execute("""
            SELECT
                rf.issue_key    AS raid_key,
                rf.issue_type   AS raid_type,
                rf.action_priority,
                rf.description  AS situation,
                il.target_issue_key_hint AS blocked_key,
                ic.summary      AS blocked_summary,
                ic.status       AS blocked_status
            FROM raid_hygiene_finding rf
            JOIN issue_link il
                ON il.issue_key = rf.issue_key
                AND il.link_type = 'Blocks'
                AND il.link_direction = 'outward'
            JOIN issue_current ic
                ON ic.issue_key = il.target_issue_key_hint
            JOIN issue_fix_version ifv
                ON ifv.issue_key = il.target_issue_key_hint
            JOIN release_mapping rm
                ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ?
              AND rf.action_priority IN ('Critical', 'High')
              AND ic.status NOT IN ('Done', 'Closed', 'Resolved', 'Cancelled', 'Not Applicable')
              AND ic.active_flag = 1
            ORDER BY rf.action_priority DESC, rf.issue_key
        """, [release]).fetchall()
    except Exception:
        return []

    by_raid: dict[str, dict] = {}
    for row in rows:
        key = row["raid_key"]
        if key not in by_raid:
            by_raid[key] = {
                "raid_key": key,
                "raid_type": row["raid_type"] or "RAID",
                "action_priority": row["action_priority"],
                "situation": (row["situation"] or "")[:300],
                "blocks_features": [],
            }
        stage = _FUNNEL_STAGE_MAP.get(row["blocked_status"], "in_progress")
        by_raid[key]["blocks_features"].append({
            "key": row["blocked_key"],
            "summary": row["blocked_summary"],
            "stage": stage,
        })
    return list(by_raid.values())


def _release_velocity(conn: sqlite3.Connection, release: str) -> dict:
    """14-day completion delta from qualification_history."""
    try:
        rows = conn.execute("""
            SELECT run_date, jira_done_pct
            FROM qualification_history
            WHERE ipp_release = ?
            ORDER BY run_date DESC
            LIMIT 15
        """, [release]).fetchall()
    except Exception:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    if not rows:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    from datetime import date, timedelta
    target_str = (date.today() - timedelta(days=14)).isoformat()

    latest_pct = rows[0]["jira_done_pct"]
    prior_pct = None
    for row in rows:
        if row["run_date"] <= target_str:
            prior_pct = row["jira_done_pct"]
            break

    if prior_pct is None:
        return {"completion_delta_14d": None, "trajectory": "unknown"}

    delta = round(latest_pct - prior_pct, 2)
    if delta >= 3.0:
        trajectory = "accelerating"
    elif delta >= 0.5:
        trajectory = "flat"
    elif delta >= -1.0:
        trajectory = "stalling"
    else:
        trajectory = "decelerating"

    return {"completion_delta_14d": delta, "trajectory": trajectory}


def _defect_signals(conn: sqlite3.Connection, release: str) -> dict:
    """Defect trend signals for a release."""
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    two_weeks_ago = (today - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    seven_days_ago = (today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

    default = {"open_p1_p2": 0, "trend_direction": "stable",
               "late_breaking_count": 0, "oldest_critical_days": None}
    try:
        current_open = conn.execute("""
            SELECT COUNT(*) FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ic.client = 'SW' AND ic.account = 'BIOS'
        """, [release]).fetchone()[0]

        two_wk_open = conn.execute("""
            SELECT COUNT(*) FROM issue_history ih
            JOIN issue_fix_version ifv ON ifv.issue_key = ih.issue_key
                AND ifv.client = ih.client AND ifv.account = ih.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ih.valid_from_utc <= ? AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
              AND ih.active_flag = 1 AND ifv.status_class IN ('active', 'backlog')
              AND ih.client = 'SW' AND ih.account = 'BIOS'
        """, [release, two_weeks_ago, two_weeks_ago]).fetchone()[0]

        delta = current_open - two_wk_open
        trend = "improving" if delta <= -1 else "worsening" if delta > 1 else "stable"

        late_breaking = conn.execute("""
            SELECT COUNT(*) FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN (
                SELECT issue_key, client, account, MIN(valid_from_utc) AS first_seen
                FROM issue_history GROUP BY client, account, issue_key
            ) fs ON fs.issue_key = ic.issue_key
                AND fs.client = ic.client AND fs.account = ic.account
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND COALESCE(fs.first_seen, '9999') >= ?
              AND ic.client = 'SW' AND ic.account = 'BIOS'
        """, [release, seven_days_ago]).fetchone()[0]

        crit_row = conn.execute("""
            SELECT ic.issue_key, MIN(ih.valid_from_utc) AS first_seen
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN issue_history ih ON ih.issue_key = ic.issue_key
                AND ih.client = ic.client AND ih.account = ic.account
            WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
              AND LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest')
              AND ifv.status_class IN ('active','backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ic.client = 'SW' AND ic.account = 'BIOS'
            GROUP BY ic.issue_key ORDER BY first_seen ASC LIMIT 1
        """, [release]).fetchone()

        oldest_age = None
        if crit_row and crit_row["first_seen"]:
            try:
                oldest_age = (today - datetime.fromisoformat(crit_row["first_seen"][:19])).days
            except ValueError:
                pass

        return {
            "open_p1_p2": current_open,
            "trend_direction": trend,
            "late_breaking_count": late_breaking,
            "oldest_critical_days": oldest_age,
        }
    except Exception:
        return default


def _milestone_gates_for_release(conn: sqlite3.Connection, release: str) -> list[dict]:
    """Upcoming milestone gates for a specific release, ordered by date."""
    try:
        rows = conn.execute("""
            SELECT row_label, planned_finish, status,
                   CAST(julianday(planned_finish) - julianday('now') AS INTEGER) AS days_until
            FROM ss_ipp_row_current
            WHERE row_type = 'milestone'
              AND planned_finish >= date('now')
              AND ipp_release = ?
            ORDER BY planned_finish ASC
            LIMIT 5
        """, [release]).fetchall()
    except Exception:
        return []
    return [
        {
            "name": r["row_label"],
            "planned_date": r["planned_finish"],
            "days_until": r["days_until"],
            "status": r["status"] or "Unknown",
        }
        for r in rows
    ]


def _open_crs_for_release(conn: sqlite3.Connection, release: str) -> list[dict]:
    """Open Change Requests linked to a release, sorted by age descending."""
    try:
        rows = conn.execute("""
            SELECT ic.issue_key, ic.summary, ic.status, ic.assignee,
                   CAST(julianday('now') - julianday(MIN(ih.valid_from_utc)) AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            LEFT JOIN issue_history ih ON ih.issue_key = ic.issue_key
            WHERE rm.ipp_release = ?
              AND ifv.issue_type = 'Change Request'
              AND ic.status NOT IN ('Done', 'Closed', 'Resolved', 'Rejected', 'Cancelled')
              AND ic.active_flag = 1
            GROUP BY ic.issue_key, ic.summary, ic.status, ic.assignee
            ORDER BY age_days DESC
            LIMIT 10
        """, [release]).fetchall()
    except Exception:
        return []
    return [
        {
            "key": r["issue_key"],
            "summary": r["summary"],
            "status": r["status"],
            "age_days": r["age_days"] or 0,
        }
        for r in rows
    ]
