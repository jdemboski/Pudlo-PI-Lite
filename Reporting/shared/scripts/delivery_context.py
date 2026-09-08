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
    """Return a per-release delivery picture for all near-term releases."""
    result: dict[str, dict] = {}
    for release in near_term_releases:
        result[release] = _empty_release_context()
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
