"""hr_intelligence.py — Pre-processing layer: computes structured evidence signals.

Public API
----------
build_section_intelligence(conn, section, section_data, windows, active_releases) -> dict

Never raises. All DB calls are wrapped in try/except.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

_HR_SCRIPTS_DIR = Path(__file__).resolve().parent
_SHARED_SCRIPTS_DIR = str(_HR_SCRIPTS_DIR.parents[1] / "shared" / "scripts")
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

try:
    from delivery_context import build_delivery_context, _FUNNEL_STAGE_MAP, _DONE_STATUSES
except ImportError:
    build_delivery_context = None  # type: ignore[assignment]
    _FUNNEL_STAGE_MAP = {}
    _DONE_STATUSES = set()

_SCRIPT_NAME = "hr_intelligence"
_TERMINAL_STATUSES = {"Complete", "Not Applicable"}


def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _empty_evidence() -> dict:
    return {
        "delivery": {
            "pace_signal": None,
            "features_done": 0,
            "features_total": 0,
            "features_in_progress_count": 0,
            "velocity_trajectory": None,
            "workstream_spread": [],
            "features_delivered_this_cycle": [],
        },
        "defects": {
            "risk_assessment": None,
            "open_p1_p2": 0,
            "trend": "stable",
            "late_breaking_count": 0,
            "oldest_critical_days": None,
        },
        "gates": {
            "risk_level": None,
            "upcoming_14d": [],
            "blocking_item": None,
        },
        "business_value": {
            "delivered": [],
            "at_risk": [],
        },
        "cycle_changes": {
            "milestones_achieved": [],
            "milestones_slipped": [],
            "raids_escalated": [],
        },
    }


def _compute_pace_signal(features_done: int, features_total: int, milestones: list, windows: dict) -> Optional[str]:
    if features_total == 0:
        return None
    done_ratio = features_done / features_total
    # Derive release end from latest milestone planned_end
    latest_end: Optional[date] = None
    for m in milestones:
        d = _parse_iso_date(m.get("planned_end"))
        if d and (latest_end is None or d > latest_end):
            latest_end = d
    if latest_end is None:
        return None
    report_date = _parse_iso_date(windows.get("report_date")) or date.today()
    milestone_start = _parse_iso_date(windows.get("milestone_start")) or report_date
    total_span = (latest_end - milestone_start).days
    if total_span <= 0:
        return None
    elapsed = (report_date - milestone_start).days
    expected_ratio = elapsed / total_span
    if done_ratio >= expected_ratio + 0.05:
        return "ahead_pace"
    if done_ratio >= expected_ratio - 0.10:
        return "on_pace"
    return "behind_pace"


def _defect_risk_assessment(open_count: int, trend: str, active_stage: str) -> str:
    if active_stage in ("uat", "closing"):
        if open_count >= 5:
            return "critical"
        if open_count >= 2:
            return "elevated"
        return "moderate" if open_count > 0 else "low"
    if active_stage == "sit":
        if open_count >= 10:
            return "elevated"
        return "moderate" if open_count > 0 else "low"
    return "low" if open_count < 5 else "moderate"


def _workstream_spread(workstreams: dict) -> list[dict]:
    spread = []
    for name, ws_data in workstreams.items():
        by_stage = ws_data.get("features_by_stage") or {}
        total = sum(len(v) for v in by_stage.values())
        done = len(by_stage.get("done") or [])
        if total > 0:
            spread.append({"name": name, "done": done, "total": total, "ratio": done / total})
    if len(spread) < 2:
        return []
    spread.sort(key=lambda x: x["ratio"])
    max_ratio = spread[-1]["ratio"]
    min_ratio = spread[0]["ratio"]
    if (max_ratio - min_ratio) < 0.20:
        return []
    return [spread[0], spread[-1]]


def _features_delivered_in_window(conn: sqlite3.Connection, fix_versions: list[str],
                                   component_filter: list[str], lookback_start: str,
                                   lookback_end: str) -> list[str]:
    results: list[str] = []
    try:
        if fix_versions:
            fv_ph = ",".join("?" * len(fix_versions))
            rows = conn.execute(f"""
                SELECT DISTINCT ic.summary
                FROM issue_current ic
                JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
                WHERE ic.issue_type = 'Feature'
                  AND ic.status IN ('Done', 'Closed', 'Resolved')
                  AND ic.resolved_at BETWEEN ? AND ?
                  AND ifv.fix_version_name IN ({fv_ph})
                ORDER BY ic.resolved_at DESC
                LIMIT 5
            """, [lookback_start, lookback_end] + fix_versions).fetchall()
            results = [r[0] for r in rows if r[0]]
        elif component_filter:
            rows = conn.execute("""
                SELECT ic.summary, ic.extras_json, ic.resolved_at
                FROM issue_current ic
                WHERE ic.issue_type = 'Feature'
                  AND ic.status IN ('Done', 'Closed', 'Resolved')
                  AND ic.resolved_at BETWEEN ? AND ?
                ORDER BY ic.resolved_at DESC
                LIMIT 50
            """, [lookback_start, lookback_end]).fetchall()
            for summary, extras_json, _ in rows:
                if len(results) >= 5:
                    break
                try:
                    components = json.loads(extras_json or "{}").get("components") or []
                except Exception:
                    components = []
                for comp in components:
                    for fv in component_filter:
                        if comp == fv or comp.startswith(f"{fv}:"):
                            results.append(summary)
                            break
                    else:
                        continue
                    break
    except Exception:
        pass
    return results


def _gate_proximity(milestones: list[dict], report_date: date) -> dict:
    upcoming = []
    for m in milestones:
        end = _parse_iso_date(m.get("planned_end"))
        if end is None:
            continue
        days_until = (end - report_date).days
        if 0 <= days_until <= 14:
            upcoming.append({
                "label": m.get("label", ""),
                "planned_end": m.get("planned_end", ""),
                "ipp_status": m.get("ipp_status", ""),
                "days_until": days_until,
            })
    upcoming.sort(key=lambda x: x["days_until"])

    if not upcoming:
        return {"risk_level": "clear", "upcoming_14d": [], "blocking_item": None}

    # Any not-started milestone due within 14d is at risk
    # NOTE: "blocked" risk_level is reserved for future use — emitted when a dependency
    # RAID explicitly blocks a milestone (not yet wired; will be added alongside RAID→milestone links).
    at_risk = [u for u in upcoming if u["ipp_status"] in ("Not Started",)]
    if at_risk:
        return {"risk_level": "at_risk", "upcoming_14d": upcoming, "blocking_item": at_risk[0]["label"]}
    return {"risk_level": "clear", "upcoming_14d": upcoming, "blocking_item": None}


def _escalated_raids_in_window(conn: sqlite3.Connection, fix_versions: list[str],
                                lookback_start: str, lookback_end: str) -> list[str]:
    if not fix_versions:
        return []
    try:
        fv_ph = ",".join("?" * len(fix_versions))
        rows = conn.execute(f"""
            SELECT DISTINCT ic.summary
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
            WHERE ic.issue_type LIKE 'RAID%'
              AND ic.status = 'Escalated'
              AND ic.updated_at BETWEEN ? AND ?
              AND ifv.fix_version_name IN ({fv_ph})
            LIMIT 5
        """, [lookback_start, lookback_end] + fix_versions).fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def _build_release_intelligence(conn: sqlite3.Connection, section: dict,
                                  section_data: dict, windows: dict,
                                  active_releases: list[str]) -> dict:
    evidence = _empty_evidence()
    fix_versions: list[str] = section.get("jira_fix_versions") or []
    release_name: str = (section.get("ipp_release_filter") or [""])[0]
    lookback_start: str = windows.get("lookback_start", "")
    lookback_end: str = windows.get("lookback_end", "")
    report_date = _parse_iso_date(windows.get("report_date")) or date.today()

    # Delivery context from shared module
    ctx: dict = {}
    if build_delivery_context and release_name:
        try:
            ctx = (build_delivery_context(conn, [release_name], active_releases) or {}).get(release_name) or {}
        except Exception:
            pass

    stage_dist = ctx.get("stage_distribution") or {}
    active_stage = ctx.get("active_stage") or "planning"
    features_done = stage_dist.get("done", 0)
    features_total = sum(stage_dist.values())
    features_in_progress = sum(stage_dist.get(s, 0) for s in ("in_progress", "sit", "uat"))

    milestones = section_data.get("milestones") or []
    pace = _compute_pace_signal(features_done, features_total, milestones, windows)

    velocity = ctx.get("velocity") or {}
    # Call once, reuse for both delivery and business_value sections
    delivered_this_cycle = _features_delivered_in_window(
        conn, fix_versions, [], lookback_start, lookback_end
    )
    evidence["delivery"].update({
        "pace_signal": pace,
        "features_done": features_done,
        "features_total": features_total,
        "features_in_progress_count": features_in_progress,
        "velocity_trajectory": velocity.get("trajectory"),
        "workstream_spread": _workstream_spread(ctx.get("workstreams") or {}),
        "features_delivered_this_cycle": delivered_this_cycle,
    })

    defect_sigs = ctx.get("defect_signals") or {}
    open_p1p2 = defect_sigs.get("open_p1_p2", 0)
    trend = defect_sigs.get("trend_direction", "stable")
    evidence["defects"].update({
        "risk_assessment": _defect_risk_assessment(open_p1p2, trend, active_stage),
        "open_p1_p2": open_p1p2,
        "trend": trend,
        "late_breaking_count": defect_sigs.get("late_breaking_count", 0),
        "oldest_critical_days": defect_sigs.get("oldest_critical_days"),
    })

    evidence["gates"] = _gate_proximity(milestones, report_date)

    # Business value at risk from blocking consequences
    at_risk = []
    workstreams = ctx.get("workstreams") or {}
    for ws_data in workstreams.values():
        for bc in (ws_data.get("blocking_consequences") or []):
            if len(at_risk) >= 3:
                break
            at_risk.append({
                "raid_key": bc.get("raid_key", ""),
                "situation_summary": (bc.get("situation") or "")[:120],
                "blocks": [f["summary"] for f in (bc.get("blocks_features") or [])[:2]],
            })

    evidence["business_value"].update({
        "delivered": delivered_this_cycle,
        "at_risk": at_risk,
    })

    prior_delta = section_data.get("prior_delta") or {}
    evidence["cycle_changes"].update({
        "milestones_achieved": prior_delta.get("completed_milestones") or [],
        "milestones_slipped": prior_delta.get("slipped_milestones") or [],
        "raids_escalated": _escalated_raids_in_window(conn, fix_versions, lookback_start, lookback_end),
    })

    return evidence


def _build_workstream_intelligence(conn: sqlite3.Connection, section: dict,
                                    section_data: dict, windows: dict) -> dict:
    evidence = _empty_evidence()
    team_filter: list[str] = section.get("ipp_team_filter") or []
    lookback_start: str = windows.get("lookback_start", "")
    lookback_end: str = windows.get("lookback_end", "")
    report_date = _parse_iso_date(windows.get("report_date")) or date.today()

    # Feature counts across all fix versions, scoped by component
    features_done = 0
    features_in_progress = 0
    features_total = 0
    try:
        rows = conn.execute("""
            SELECT ic.status, ic.extras_json
            FROM issue_current ic
            WHERE ic.issue_type = 'Feature' AND ic.active_flag = 1
        """).fetchall()
        for status, extras_json in rows:
            try:
                components = json.loads(extras_json or "{}").get("components") or []
            except Exception:
                components = []
            matched = any(
                comp == tf or comp.startswith(f"{tf}:")
                for comp in components
                for tf in team_filter
            )
            if not matched:
                continue
            features_total += 1
            stage = _FUNNEL_STAGE_MAP.get(status, "in_progress")
            if stage == "done":
                features_done += 1
            elif stage in ("in_progress", "sit", "uat"):
                features_in_progress += 1
    except Exception:
        pass

    delivered = _features_delivered_in_window(conn, [], team_filter, lookback_start, lookback_end)
    evidence["delivery"].update({
        "features_done": features_done,
        "features_total": features_total,
        "features_in_progress_count": features_in_progress,
        "features_delivered_this_cycle": delivered,
        "velocity_trajectory": None,  # release-level metric only
    })

    milestones = section_data.get("milestones") or []
    evidence["gates"] = _gate_proximity(milestones, report_date)

    evidence["business_value"]["delivered"] = delivered

    prior_delta = section_data.get("prior_delta") or {}
    evidence["cycle_changes"].update({
        "milestones_achieved": prior_delta.get("completed_milestones") or [],
        "milestones_slipped": prior_delta.get("slipped_milestones") or [],
        "raids_escalated": [],
    })

    return evidence


def build_section_intelligence(
    conn: sqlite3.Connection,
    section: dict,
    section_data: dict,
    windows: dict,
    active_releases: list[str],
) -> dict:
    """Return evidence_blocks for one section. Never raises."""
    try:
        section_type = section.get("section_type", "release")
        if section_type == "workstream":
            return _build_workstream_intelligence(conn, section, section_data, windows)
        return _build_release_intelligence(conn, section, section_data, windows, active_releases)
    except Exception as exc:
        print(f"[{_SCRIPT_NAME}] WARNING: intelligence build failed: {exc}", flush=True)
        return _empty_evidence()
