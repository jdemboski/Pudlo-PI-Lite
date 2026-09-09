"""hr_data.py — Data gathering layer for the Program Health Report.

Pure data module — no AI, no rendering.  Returns structured Python dicts/lists
for one section of the health report.  Called by health_report.py (Task 7)
once per enabled section.

Public API
----------
gather_section_data(conn, section, window_start, window_end) -> dict
get_prior_milestone_snapshot(conn, section_id, current_cycle_id) -> dict
save_milestone_snapshot(conn, cycle_id, section_id, milestones) -> None

Private helpers (importable for testing)
-----------------------------------------
_derive_rag, _rollup_rag, _compute_delta
_get_milestones, _get_raids, _get_accomplished, _get_planned
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import date, timedelta
import json
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Shared-lib bootstrap (fallback path for direct unit-test execution)
# ---------------------------------------------------------------------------

_HR_SCRIPTS_DIR = Path(__file__).resolve().parent
_SHARED_SCRIPTS_DIR = str(_HR_SCRIPTS_DIR.parents[1] / "shared" / "scripts")
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

# ---------------------------------------------------------------------------
# Constants — IPP status vocabulary
# Do NOT import from ss_shared; these are intentionally inlined to decouple.
# ---------------------------------------------------------------------------

_TERMINAL_STATUSES = {"Complete", "Not Applicable"}
_NOT_STARTED_STATUS = "Not Started"
_IN_PROGRESS_STATUS = "In Progress"
_AT_RISK_STATUS = "At Risk"

# RAG priority for rollup (higher = worse)
_RAG_PRIORITY = {"R": 5, "Y": 4, "G": 3, "NS": 2, "C": 1}

_SCRIPT_NAME = "hr_data"

_DEFAULT_WINDOWS = {
    "report_date": "auto",
    "lookback": {"unit": "business_days", "value": 10},
    "lookahead": {"unit": "business_days", "value": 10},
    "milestone_lookback": {"unit": "business_days", "value": 30},
    "milestone_horizon": {"unit": "business_days", "value": 30},
}

_DEFAULT_RAID_FILTER = {
    "include_types": ["Risk", "Issue", "Dependency"],
    "priority_in": ["High", "Critical"],
    "status_in": ["Open", "In Progress", "Escalated"],
    "exclude_status": ["Closed", "Resolved", "Rejected", "Done", "Cancelled", "Implemented"],
    "freshness": {"field": "updated_at", "within": {"unit": "business_days", "value": 30}},
    "sort": {"by": ["priority_rank", "due_date"]},
    "max_items": 5,
}

_DEFAULT_DELIVERY_FILTER = {
    "issue_types": {
        "features": ["Story", "Feature", "Epic"],
        "bugs": ["Bug", "Defect"],
    },
    "delivered_status_in": ["Done", "Closed", "Resolved", "Fixed", "Implemented"],
    "delivered_date_field": "resolved_at",
    "window": "lookback",
    "scope": {"source": "manifest"},
    "group_by": ["workstream", "issue_class"],
    "metrics": ["count_delivered", "count_open_carryover"],
}


def _merge_config(defaults: dict, overrides: Optional[dict]) -> dict:
    merged = json.loads(json.dumps(defaults))
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(row[1]) for row in rows if len(row) > 1}


def _normalize_text(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else " " for ch in str(value or "")).strip()


def _is_terminal_status(status: str) -> bool:
    return str(status or "").strip() in _TERMINAL_STATUSES


def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    text = text[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + ((nth - 1) * 7))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        current = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        current = date(year, month + 1, 1) - timedelta(days=1)
    while current.weekday() != weekday:
        current -= timedelta(days=1)
    return current


def _observed_day(value: date) -> date:
    if value.weekday() == 5:
        return value - timedelta(days=1)
    if value.weekday() == 6:
        return value + timedelta(days=1)
    return value


def _us_federal_holidays(year: int) -> set[date]:
    return {
        _observed_day(date(year, 1, 1)),
        _nth_weekday_of_month(year, 1, 0, 3),
        _nth_weekday_of_month(year, 2, 0, 3),
        _last_weekday_of_month(year, 5, 0),
        _observed_day(date(year, 6, 19)),
        _observed_day(date(year, 7, 4)),
        _nth_weekday_of_month(year, 9, 0, 1),
        _nth_weekday_of_month(year, 10, 0, 2),
        _observed_day(date(year, 11, 11)),
        _nth_weekday_of_month(year, 11, 3, 4),
        _observed_day(date(year, 12, 25)),
    }


def _is_business_day(value: date, include_holidays: bool = True) -> bool:
    if value.weekday() >= 5:
        return False
    if include_holidays and value in _us_federal_holidays(value.year):
        return False
    return True


def _shift_days(start: date, unit: str, amount: int) -> date:
    if unit == "calendar_days":
        return start + timedelta(days=amount)

    current = start
    step = 1 if amount >= 0 else -1
    remaining = abs(amount)
    while remaining > 0:
        current += timedelta(days=step)
        if _is_business_day(current):
            remaining -= 1
    return current


def resolve_windows(report_date: Optional[str], config: dict) -> tuple[str, str, str, str, str, str]:
    windows_cfg = _merge_config(_DEFAULT_WINDOWS, config.get("windows") or {})
    if report_date in (None, "", "auto"):
        base_date = date.today()
    else:
        base_date = date.fromisoformat(str(report_date))

    lookback_cfg = windows_cfg["lookback"]
    lookahead_cfg = windows_cfg["lookahead"]
    milestone_lookback_cfg = windows_cfg["milestone_lookback"]
    milestone_cfg = windows_cfg["milestone_horizon"]

    lookback_start = _shift_days(base_date, lookback_cfg["unit"], -int(lookback_cfg["value"]))
    lookback_end = base_date
    lookahead_start = base_date
    lookahead_end = _shift_days(base_date, lookahead_cfg["unit"], int(lookahead_cfg["value"]))
    milestone_start = _shift_days(base_date, milestone_lookback_cfg["unit"], -int(milestone_lookback_cfg["value"]))
    milestone_end = _shift_days(base_date, milestone_cfg["unit"], int(milestone_cfg["value"]))

    return (
        lookback_start.isoformat(),
        lookback_end.isoformat(),
        lookahead_start.isoformat(),
        lookahead_end.isoformat(),
        milestone_start.isoformat(),
        milestone_end.isoformat(),
    )


def _days_between_business(start: date, end: date) -> int:
    if end < start:
        return -_days_between_business(end, start)
    count = 0
    current = start
    while current < end:
        current += timedelta(days=1)
        if _is_business_day(current):
            count += 1
    return count


def _matches_scope_values(record_value, allowed_values: list[str]) -> bool:
    if not allowed_values:
        return True
    if isinstance(record_value, list):
        return any(str(item or "") in allowed_values for item in record_value)
    return str(record_value or "") in allowed_values


def _workstream_scope_clause(workstream_filter: list[str]) -> tuple[str, list]:
    """Generate SQL WHERE clause matching rows whose workstreams_json array contains any filter value.

    Uses json_each so "PMI" matches rows with workstreams_json = '["PMI","OTI"]'.
    Returns ("", []) for empty filter.
    """
    if not workstream_filter:
        return "", []
    placeholders = ",".join("?" * len(workstream_filter))
    clause = (
        f"row_id IN ("
        f"SELECT r2.row_id FROM ss_ipp_row_current r2, json_each(r2.workstreams_json) j2 "
        f"WHERE j2.value IN ({placeholders}))"
    )
    return clause, list(workstream_filter)


def _team_scope_clause(team_filter: list[str]) -> tuple[str, list]:
    """Generate SQL WHERE clause matching team and all sub-teams via prefix.

    "C&T" matches team_responsible = 'C&T' OR team_responsible LIKE 'C&T:%'
    Returns ("", []) for empty filter.
    """
    if not team_filter:
        return "", []
    clauses: list[str] = []
    params: list[str] = []
    for team in team_filter:
        clauses.append("(team_responsible = ? OR team_responsible LIKE ?)")
        params.extend([team, f"{team}:%"])
    return "(" + " OR ".join(clauses) + ")", params


def _dedupe_records(records: list[dict], key_fields: list[str]) -> list[dict]:
    seen: set[tuple[str, ...]] = set()
    deduped: list[dict] = []
    for record in records:
        key = tuple(str(record.get(field) or "") for field in key_fields)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(record)
    return deduped


def _filter_issues_by_component(issues: list[dict], component_filter: list[str]) -> list[dict]:
    """Return issues where at least one component matches the filter (prefix or exact).

    "C&T" matches "C&T" exactly and "C&T: Communications", "C&T: ECE", etc.
    Empty component_filter returns all issues unchanged.
    """
    if not component_filter:
        return issues
    result = []
    for issue in issues:
        components = issue.get("components") or []
        for comp in components:
            for fv in component_filter:
                if comp == fv or comp.startswith(f"{fv}:"):
                    result.append(issue)
                    break
            else:
                continue
            break
    return result


def _priority_rank(priority: str) -> int:
    normalized = _normalize_text(priority)
    if "critical" in normalized or normalized.startswith("p0") or normalized.startswith("p1"):
        return 0
    if "high" in normalized or normalized.startswith("p2"):
        return 1
    if "medium" in normalized or normalized.startswith("p3"):
        return 2
    return 3


def _extract_manifest_scope(manifest: dict) -> dict:
    resolved = manifest.get("resolved") or {}
    delivery = resolved.get("delivery") or {}
    features = delivery.get("features") or {}
    bugs = delivery.get("bugs") or {}
    raid = resolved.get("raid") or {}
    return {
        "fix_versions": sorted(
            {
                value
                for value in list(features.get("fix_version_in") or [])
                + list(bugs.get("fix_version_in") or [])
                + list(raid.get("values") or [])
                if value
            }
        ),
        "business_units": sorted(
            {
                value
                for value in list(features.get("business_unit_in") or [])
                + list(bugs.get("business_unit_in") or [])
                + ([raid.get("values")[0]] if raid.get("match_on") == ["business_unit"] and raid.get("values") else [])
                if value
            }
        ),
        "components": sorted(
            {
                value
                for value in list(features.get("component_in") or []) + list(bugs.get("component_in") or [])
                if value
            }
        ),
    }


def filter_raid(records: list[dict], raid_filter: dict, manifest: dict, windows: dict) -> list[dict]:
    cfg = _merge_config(_DEFAULT_RAID_FILTER, raid_filter)
    scope = _extract_manifest_scope(manifest)
    report_date = _parse_iso_date(windows.get("report_date")) or date.today()
    freshness_cfg = cfg.get("freshness") or {}
    freshness_within = int(((freshness_cfg.get("within") or {}).get("value", 30)))
    include_types = [_normalize_text(value) for value in cfg.get("include_types") or []]
    include_priorities = {_normalize_text(value) for value in cfg.get("priority_in") or []}
    include_statuses = {_normalize_text(value) for value in cfg.get("status_in") or []}
    exclude_statuses = {_normalize_text(value) for value in cfg.get("exclude_status") or []}

    filtered: list[dict] = []
    for record in records:
        issue_type = _normalize_text(record.get("issue_type", ""))
        if include_types and not any(token in issue_type for token in include_types):
            continue

        priority = _normalize_text(record.get("priority", ""))
        if include_priorities and not any(token in priority for token in include_priorities):
            continue

        status = _normalize_text(record.get("status", ""))
        if exclude_statuses and any(token in status for token in exclude_statuses):
            continue
        if include_statuses and not any(token in status for token in include_statuses):
            continue

        if scope["fix_versions"] and not _matches_scope_values(record.get("fix_versions", []), scope["fix_versions"]):
            continue
        if scope["business_units"] and not _matches_scope_values(record.get("business_unit"), scope["business_units"]):
            continue
        if scope["components"] and not _matches_scope_values(record.get("components", []), scope["components"]):
            continue

        freshness_field = freshness_cfg.get("field", "updated_at")
        freshness_date = _parse_iso_date(record.get(freshness_field))
        if freshness_date is not None and freshness_cfg.get("within"):
            age = _days_between_business(freshness_date, report_date)
            if age > freshness_within:
                continue

        filtered.append(record)

    filtered = _dedupe_records(filtered, ["issue_key"])
    filtered.sort(
        key=lambda item: (
            _priority_rank(item.get("priority", "")),
            item.get("due_date") or "9999-12-31",
            item.get("updated_at") or "",
        )
    )
    return filtered[: int(cfg.get("max_items", 5))]


def pull_delivery(jira_issues: list[dict], delivery_filter: dict, windows: dict, manifest: dict) -> dict:
    cfg = _merge_config(_DEFAULT_DELIVERY_FILTER, delivery_filter)
    issue_types = cfg.get("issue_types") or {}
    feature_types = {_normalize_text(value) for value in issue_types.get("features") or []}
    bug_types = {_normalize_text(value) for value in issue_types.get("bugs") or []}
    delivered_statuses = {_normalize_text(value) for value in cfg.get("delivered_status_in") or []}
    delivered_date_field = str(cfg.get("delivered_date_field") or "resolved_at")
    lookback_start = _parse_iso_date(windows.get("lookback_start"))
    lookback_end = _parse_iso_date(windows.get("lookback_end"))
    report_date = _parse_iso_date(windows.get("report_date")) or date.today()
    scope = _extract_manifest_scope(manifest)

    summary = {
        "workstream": manifest.get("anchor", ""),
        "delivered_feature_count": 0,
        "delivered_bug_count": 0,
        "delivered_feature_examples": [],
        "delivered_bug_examples": [],
        "count_open_carryover": 0,
        "open_feature_count": 0,
        "open_bug_count": 0,
        "carryover_items": [],
        "slipped_items": [],
    }

    scoped_issues: list[dict] = []
    for issue in jira_issues:
        issue_type = _normalize_text(issue.get("issue_type", ""))
        status = _normalize_text(issue.get("status", ""))
        if scope["fix_versions"] and not _matches_scope_values(issue.get("fix_versions", []), scope["fix_versions"]):
            continue
        if scope["business_units"] and not _matches_scope_values(issue.get("business_unit"), scope["business_units"]):
            continue
        if scope["components"] and not _matches_scope_values(issue.get("components", []), scope["components"]):
            continue
        scoped_issues.append(issue)

    for issue in _dedupe_records(scoped_issues, ["issue_key"]):
        issue_type = _normalize_text(issue.get("issue_type", ""))
        status = _normalize_text(issue.get("status", ""))

        delivered_date = _parse_iso_date(issue.get(delivered_date_field))
        due_date = _parse_iso_date(issue.get("due_date"))
        delivered_in_window = (
            delivered_date is not None
            and lookback_start is not None
            and lookback_end is not None
            and lookback_start <= delivered_date <= lookback_end
            and any(token in status for token in delivered_statuses)
        )

        if any(token in issue_type for token in feature_types):
            if delivered_in_window:
                summary["delivered_feature_count"] += 1
                summary["delivered_feature_examples"].append({
                    "issue_key": issue.get("issue_key", ""),
                    "summary": issue.get("summary", ""),
                    "resolved_at": issue.get("resolved_at", ""),
                })
        elif any(token in issue_type for token in bug_types):
            if delivered_in_window:
                summary["delivered_bug_count"] += 1
                summary["delivered_bug_examples"].append({
                    "issue_key": issue.get("issue_key", ""),
                    "summary": issue.get("summary", ""),
                    "resolved_at": issue.get("resolved_at", ""),
                })
        else:
            continue

        if not delivered_in_window and not any(token in status for token in delivered_statuses):
            carryover = {
                "issue_key": issue.get("issue_key", ""),
                "issue_type": issue.get("issue_type", ""),
                "summary": issue.get("summary", ""),
                "status": issue.get("status", ""),
                "due_date": issue.get("due_date"),
                "slipped": bool(due_date and lookback_start and due_date < lookback_start),
            }
            summary["carryover_items"].append(carryover)
            summary["count_open_carryover"] += 1
            if any(token in issue_type for token in feature_types):
                summary["open_feature_count"] += 1
            elif any(token in issue_type for token in bug_types):
                summary["open_bug_count"] += 1
            if carryover["slipped"]:
                summary["slipped_items"].append(carryover)

    summary["report_date"] = report_date.isoformat()
    summary["delivered_feature_examples"] = _dedupe_records(
        summary["delivered_feature_examples"],
        ["issue_key", "summary"],
    )[:5]
    summary["delivered_bug_examples"] = _dedupe_records(
        summary["delivered_bug_examples"],
        ["issue_key", "summary"],
    )[:5]
    summary["carryover_items"] = _dedupe_records(summary["carryover_items"], ["issue_key", "issue_type"])
    summary["slipped_items"] = _dedupe_records(summary["slipped_items"], ["issue_key", "issue_type"])
    return summary


def _load_jira_issue_rows(conn: sqlite3.Connection) -> list[dict]:
    if not _table_exists(conn, "issue_current"):
        return []

    has_fix_version = _table_exists(conn, "issue_fix_version")
    issue_to_fix_versions: dict[str, list[str]] = {}
    if has_fix_version:
        for issue_key, fix_version_name in conn.execute(
            "SELECT issue_key, fix_version_name FROM issue_fix_version"
        ).fetchall():
            issue_to_fix_versions.setdefault(issue_key, []).append(fix_version_name)

    issue_columns = _table_columns(conn, "issue_current")
    extras_select = "COALESCE(extras_json, '')" if "extras_json" in issue_columns else "''"

    rows = []
    query = f"""
        SELECT issue_key, issue_type, summary, priority, status, assignee,
               updated_at, resolved_at, due_date, {extras_select}
        FROM issue_current
    """
    for issue_key, issue_type, summary, priority, status, assignee, updated_at, resolved_at, due_date, extras_json in conn.execute(
        query
    ).fetchall():
        try:
            extras = json.loads(extras_json) if extras_json else {}
        except json.JSONDecodeError:
            extras = {}
        components = extras.get("components") or extras.get("Components") or []
        if isinstance(components, str):
            components = [components]
        rows.append(
            {
                "issue_key": issue_key or "",
                "issue_type": issue_type or "",
                "summary": summary or "",
                "priority": priority or "",
                "status": status or "",
                "assignee": assignee or "",
                "updated_at": updated_at or "",
                "resolved_at": resolved_at or "",
                "due_date": due_date or "",
                "fix_versions": issue_to_fix_versions.get(issue_key, []),
                "business_unit": str(extras.get("Custom field (Business Unit)") or "").strip(),
                "components": [str(value).strip() for value in components if str(value).strip()],
            }
        )
    return rows


# ===========================================================================
# RAG derivation and rollup
# ===========================================================================

def _derive_rag(ipp_status: str, planned_end_str: Optional[str]) -> str:
    """Derive a RAG flag from IPP status and planned end date.

    Returns: "C" | "G" | "Y" | "R" | "NS"
    """
    today = date.today()

    if ipp_status in _TERMINAL_STATUSES:
        return "C"

    planned_end = None
    if planned_end_str:
        try:
            planned_end = date.fromisoformat(planned_end_str)
        except ValueError:
            pass

    if ipp_status == _NOT_STARTED_STATUS:
        if planned_end and planned_end < today:
            return "R"   # overdue not-started
        return "NS"

    if ipp_status == _AT_RISK_STATUS:
        return "Y"

    if ipp_status == _IN_PROGRESS_STATUS:
        if planned_end:
            slip_days = (today - planned_end).days
            if slip_days > 3:
                return "R"
            elif slip_days > 0:
                return "Y"
        return "G"

    return "NS"  # unknown status


def _rollup_rag(milestones: list) -> str:
    """Return the worst-case RAG flag across all milestones.

    Priority: R > Y > G > NS > C.  Returns "NS" if milestones is empty.
    """
    if not milestones:
        return "NS"
    return max(milestones, key=lambda m: _RAG_PRIORITY.get(m["rag_flag"], 0))["rag_flag"]


# ===========================================================================
# Milestone query
# ===========================================================================

def _get_milestones(
    conn: sqlite3.Connection,
    section: dict,
    milestone_start: Optional[str] = None,
    milestone_end: Optional[str] = None,
) -> list:
    """Query ss_ipp_row_current for depth_level=2 rows matching section scope.

    When milestone_start and milestone_end are both provided:
      - Rows with end_date BETWEEN milestone_start AND milestone_end are included.
      - Rows with NULL end_date are included only if status is non-terminal.
    When only milestone_end is provided (legacy): end_date IS NULL OR end_date <= milestone_end.
    When neither is provided: no date filter applied.

    Filter: archive NOT IN ('Y', 'Pending') or archive IS NULL.

    Scope logic:
    - If ipp_release_filter is non-empty: WHERE release IN (ipp_release_filter)
    - If ipp_team_filter is non-empty:    AND team_responsible IN (ipp_team_filter)
    - If both are empty:                  return []  (no scope = no milestones)
    - If only ipp_team_filter set:        WHERE team_responsible IN (ipp_team_filter)
    """
    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []
    workstream_filter: list = section.get("ipp_workstream_filter") or []

    if not release_filter and not team_filter and not workstream_filter:
        return []

    terminal_vals = list(_TERMINAL_STATUSES)
    tv_ph = ",".join("?" * len(terminal_vals))

    conditions = ["depth_level = ?", "COALESCE(archive, '') NOT IN ('Y', 'Pending')"]
    params: list = [2]

    if release_filter:
        placeholders = ",".join("?" * len(release_filter))
        conditions.append(f"release IN ({placeholders})")
        params.extend(release_filter)

    if team_filter:
        team_clause, team_params = _team_scope_clause(team_filter)
        conditions.append(team_clause)
        params.extend(team_params)

    if workstream_filter:
        ws_clause, ws_params = _workstream_scope_clause(workstream_filter)
        conditions.append(ws_clause)
        params.extend(ws_params)

    if milestone_start and milestone_end:
        conditions.append(
            f"((end_date IS NULL AND status NOT IN ({tv_ph}))"
            " OR (end_date BETWEEN ? AND ?))"
        )
        params.extend(terminal_vals)
        params.extend([milestone_start, milestone_end])
    elif milestone_end:
        conditions.append("(end_date IS NULL OR end_date <= ?)")
        params.append(milestone_end)

    sql = (
        "SELECT row_id, activity, start_date, end_date, status, percent_complete, project_milestone "
        "FROM ss_ipp_row_current "
        "WHERE " + " AND ".join(conditions)
    )

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []

    milestones = []
    for row_id, activity, start_date, end_date, status, pct, proj_milestone in rows:
        rag = _derive_rag(status or "", end_date)
        milestones.append({
            "row_id": row_id or "",
            "label": activity or "",
            "planned_start": start_date or None,
            "planned_end": end_date or None,
            "actual_end": None,  # IPP doesn't track actual_end
            "ipp_status": status or "",
            "rag_flag": rag,
            "child_completion_pct": float(pct) if pct is not None else None,
            "project_milestone": proj_milestone or "",
        })
    return milestones


def _recently_completed_row_ids(
    conn: sqlite3.Connection,
    section: dict,
    window_start: str,
    window_end: str,
) -> set[str]:
    if not _table_exists(conn, "ss_ipp_row_change") or not _table_exists(conn, "ss_ipp_row_current"):
        return set()

    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []
    workstream_filter: list = section.get("ipp_workstream_filter") or []
    if not release_filter and not team_filter and not workstream_filter:
        return set()

    terminal_vals = list(_TERMINAL_STATUSES)
    tv_ph = ",".join("?" * len(terminal_vals))
    scope_conditions: list[str] = []
    scope_params: list[str] = []

    if release_filter:
        rp = ",".join("?" * len(release_filter))
        scope_conditions.append(f"cur.release IN ({rp})")
        scope_params.extend(release_filter)
    if team_filter:
        team_clause, team_params = _team_scope_clause(team_filter)
        scope_conditions.append(team_clause.replace("team_responsible", "cur.team_responsible"))
        scope_params.extend(team_params)
    if workstream_filter:
        ws_clause, ws_params = _workstream_scope_clause(workstream_filter)
        scope_conditions.append(ws_clause.replace("row_id", "cur.row_id"))
        scope_params.extend(ws_params)

    scope_clause = " AND ".join(scope_conditions) if scope_conditions else "1=1"
    sql = f"""
        SELECT DISTINCT chg.row_id
        FROM ss_ipp_row_change chg
        JOIN ss_ipp_row_current cur ON chg.row_id = cur.row_id
        WHERE chg.change_type = 'status_change'
          AND chg.new_value IN ({tv_ph})
          AND chg.changed_at_utc BETWEEN ? AND ?
          AND {scope_clause}
    """
    params = terminal_vals + [window_start, window_end] + scope_params
    try:
        return {row_id for (row_id,) in conn.execute(sql, params).fetchall() if row_id}
    except sqlite3.OperationalError:
        return set()


def _filter_relevant_milestones(
    milestones: list[dict],
    recent_terminal_row_ids: set[str],
) -> list[dict]:
    if not milestones:
        return []

    filtered: list[dict] = []
    for milestone in milestones:
        if _is_terminal_status(milestone.get("ipp_status", "")):
            if milestone.get("row_id") not in recent_terminal_row_ids:
                continue
        filtered.append(milestone)

    filtered.sort(
        key=lambda item: (
            item.get("planned_end") or "9999-12-31",
            item.get("planned_start") or "9999-12-31",
            item.get("label") or "",
        )
    )
    return filtered


# ===========================================================================
# RAID query
# ===========================================================================

def _get_raids(
    conn: sqlite3.Connection,
    section: dict,
    min_priority: str,
    max_raids: int,
) -> list:
    """Query RAID items from issue_current JOIN issue_fix_version.

    Priority filter:
    - "High"     minimum → ["High", "Critical"]
    - "Critical" minimum → ["Critical"]

    Returns [] if jira_fix_versions is empty (no JIRA scope).
    """
    fix_versions: list = section.get("jira_fix_versions") or []
    if not fix_versions:
        return []

    if min_priority == "Critical":
        priority_values = ["Critical"]
    else:
        priority_values = ["High", "Critical"]

    fix_ph = ",".join("?" * len(fix_versions))
    pri_ph = ",".join("?" * len(priority_values))

    sql = f"""
        SELECT
            ic.issue_key,
            ic.issue_type,
            ic.summary,
            ic.priority,
            ic.status,
            ic.assignee,
            ic.updated_at,
            ifv.fix_version_name
        FROM issue_current ic
        JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
        WHERE ic.issue_type LIKE 'RAID%'
          AND ic.priority IN ({pri_ph})
          AND ifv.fix_version_name IN ({fix_ph})
        ORDER BY
            CASE ic.priority WHEN 'Critical' THEN 0 WHEN 'High' THEN 1 ELSE 2 END,
            ic.updated_at DESC
        LIMIT ?
    """
    params = priority_values + fix_versions + [max_raids]

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []

    raids = []
    for issue_key, issue_type, summary, priority, status, assignee, updated_at, fix_ver in rows:
        raids.append({
            "issue_key": issue_key or "",
            "issue_type": issue_type or "",
            "summary": summary or "",
            "priority": priority or "",
            "status": status or "",
            "assignee": assignee or "",
            "updated_at": updated_at or "",
            "fix_version": fix_ver or "",
        })
    return raids


# ===========================================================================
# Accomplished activities (3 sources)
# ===========================================================================

def _get_accomplished(
    conn: sqlite3.Connection,
    section: dict,
    window_start: str,
    window_end: str,
) -> list:
    """Gather accomplished activities from IPP, JIRA, and meeting notes.

    Each source is handled gracefully — missing tables return no items.
    """
    activities = []
    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []
    workstream_filter: list = section.get("ipp_workstream_filter") or []
    fix_versions: list = section.get("jira_fix_versions") or []

    # ------------------------------------------------------------------
    # Source 1: IPP — rows that changed to a terminal status in the window
    # ------------------------------------------------------------------
    if release_filter or team_filter or workstream_filter:
        terminal_vals = list(_TERMINAL_STATUSES)
        tv_ph = ",".join("?" * len(terminal_vals))

        # Build scope filter on ss_ipp_row_current side
        scope_conditions = []
        scope_params: list = []
        if release_filter:
            rp = ",".join("?" * len(release_filter))
            scope_conditions.append(f"cur.release IN ({rp})")
            scope_params.extend(release_filter)
        if team_filter:
            team_clause, team_params = _team_scope_clause(team_filter)
            scope_conditions.append(team_clause.replace("team_responsible", "cur.team_responsible"))
            scope_params.extend(team_params)
        if workstream_filter:
            ws_clause, ws_params = _workstream_scope_clause(workstream_filter)
            scope_conditions.append(ws_clause.replace("row_id", "cur.row_id"))
            scope_params.extend(ws_params)

        scope_clause = " AND ".join(scope_conditions) if scope_conditions else "1=1"

        ipp_sql = f"""
            SELECT chg.row_id, cur.activity, chg.changed_at_utc
            FROM ss_ipp_row_change chg
            JOIN ss_ipp_row_current cur ON chg.row_id = cur.row_id
            WHERE chg.change_type = 'status_change'
              AND chg.new_value IN ({tv_ph})
              AND chg.changed_at_utc BETWEEN ? AND ?
              AND {scope_clause}
        """
        ipp_params = terminal_vals + [window_start, window_end] + scope_params

        try:
            for row_id, activity, changed_at in conn.execute(ipp_sql, ipp_params).fetchall():
                activities.append({
                    "label": activity or row_id or "",
                    "source": "ipp",
                    "activity_owner": "",
                    "date": (changed_at or "")[:10],
                    "detail": "",
                })
        except sqlite3.OperationalError:
            pass

    # ------------------------------------------------------------------
    # Source 2: JIRA — issues resolved in the window matching fix versions
    # ------------------------------------------------------------------
    if fix_versions:
        fv_ph = ",".join("?" * len(fix_versions))
        jira_sql = f"""
            SELECT DISTINCT ic.issue_key, ic.summary, ic.resolved_at, ic.issue_type
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            WHERE ic.resolved_at BETWEEN ? AND ?
              AND ifv.fix_version_name IN ({fv_ph})
              AND ic.issue_type NOT LIKE 'RAID%'
        """
        jira_params = [window_start, window_end] + fix_versions

        try:
            for issue_key, summary, resolved_at, issue_type in conn.execute(jira_sql, jira_params).fetchall():
                activities.append({
                    "label": summary or issue_key or "",
                    "source": "jira",
                    "activity_owner": "",
                    "date": (resolved_at or "")[:10],
                    "detail": issue_type or "",
                })
        except sqlite3.OperationalError:
            pass

    activities = _dedupe_records(activities, ["source", "label", "date"])
    activities.sort(key=lambda item: (item.get("date") or "", item.get("source") or "", item.get("label") or ""), reverse=True)
    return activities


def _get_meeting_context(
    conn: sqlite3.Connection,
    window_start: str,
    window_end: str,
) -> list[dict]:
    try:
        meet_sql = """
            SELECT session_title, meeting_type, session_date, brief_text
            FROM meeting_session
            WHERE session_date BETWEEN ? AND ?
            ORDER BY session_date DESC
        """
        rows = conn.execute(meet_sql, [window_start, window_end]).fetchall()
    except sqlite3.OperationalError:
        return []

    context_rows = []
    for session_title, meeting_type, session_date, brief_text in rows:
        context_rows.append({
            "label": session_title or meeting_type or "Meeting",
            "meeting_type": meeting_type or "",
            "date": session_date or "",
            "detail": (brief_text or "")[:300],
        })
    return context_rows


# ===========================================================================
# Planned activities
# ===========================================================================

def _get_planned(
    conn: sqlite3.Connection,
    section: dict,
    window_end: str,
    window_days: int = 14,
    lookahead_end: Optional[str] = None,
) -> list:
    """Activities due in the next window_days after window_end.

    Sources: IPP (non-terminal items by end_date) and JIRA (by due_date).
    """
    next_window_end = lookahead_end or (date.fromisoformat(window_end) + timedelta(days=window_days)).isoformat()

    activities = []
    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []
    workstream_filter: list = section.get("ipp_workstream_filter") or []
    fix_versions: list = section.get("jira_fix_versions") or []

    # ------------------------------------------------------------------
    # IPP: non-terminal rows with end_date in the upcoming window
    # ------------------------------------------------------------------
    if release_filter or team_filter or workstream_filter:
        terminal_vals = list(_TERMINAL_STATUSES)
        tv_ph = ",".join("?" * len(terminal_vals))

        scope_conditions: list = ["depth_level = ?", f"status NOT IN ({tv_ph})", "end_date BETWEEN ? AND ?"]
        scope_params: list = [2] + terminal_vals + [window_end, next_window_end]

        scope_conditions.append("COALESCE(archive, '') NOT IN ('Y', 'Pending')")

        if release_filter:
            rp = ",".join("?" * len(release_filter))
            scope_conditions.append(f"release IN ({rp})")
            scope_params.extend(release_filter)
        if team_filter:
            team_clause, team_params = _team_scope_clause(team_filter)
            scope_conditions.append(team_clause)
            scope_params.extend(team_params)
        if workstream_filter:
            ws_clause, ws_params = _workstream_scope_clause(workstream_filter)
            scope_conditions.append(ws_clause)
            scope_params.extend(ws_params)

        ipp_sql = (
            "SELECT activity, end_date, activity_owner "
            "FROM ss_ipp_row_current "
            "WHERE " + " AND ".join(scope_conditions)
        )

        try:
            for activity, end_date, owner in conn.execute(ipp_sql, scope_params).fetchall():
                activities.append({
                    "label": activity or "",
                    "source": "ipp",
                    "activity_owner": owner or "",
                    "date": end_date or "",
                    "detail": "",
                })
        except sqlite3.OperationalError:
            pass

    # ------------------------------------------------------------------
    # JIRA: issues with due_date in the upcoming window matching fix versions
    # ------------------------------------------------------------------
    if fix_versions:
        fv_ph = ",".join("?" * len(fix_versions))
        jira_sql = f"""
            SELECT DISTINCT ic.issue_key, ic.summary, ic.due_date, ic.assignee
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            WHERE ic.due_date BETWEEN ? AND ?
              AND ifv.fix_version_name IN ({fv_ph})
              AND ic.issue_type NOT LIKE 'RAID%'
        """
        jira_params = [window_end, next_window_end] + fix_versions

        try:
            for issue_key, summary, due_date, assignee in conn.execute(jira_sql, jira_params).fetchall():
                activities.append({
                    "label": summary or issue_key or "",
                    "source": "jira",
                    "activity_owner": assignee or "",
                    "date": due_date or "",
                    "detail": "",
                })
        except sqlite3.OperationalError:
            pass

    return activities


# ===========================================================================
# Prior delta computation
# ===========================================================================

def _compute_delta(current_milestones: list, prior_snapshot: dict) -> dict:
    """Compare current milestones against prior_snapshot.

    Args:
        current_milestones: list of milestone dicts (with "label", "rag_flag", "ipp_status")
        prior_snapshot:     {label: {"rag_flag": str, "ipp_status": str}} from prior cycle

    Returns:
        {
            "completed_milestones": list,
            "slipped_milestones": list,
            "new_milestones": list,
            "rag_changes": list of {"label", "from", "to"}
        }
    """
    completed: list = []
    slipped: list = []
    new_milestones: list = []
    rag_changes: list = []

    rag_priority = _RAG_PRIORITY
    # "worsened" means higher numeric priority (R > Y > G > NS > C)
    prior_labels = set(prior_snapshot.keys())

    for m in current_milestones:
        label = m["label"]
        cur_rag = m["rag_flag"]

        if label not in prior_labels:
            new_milestones.append(label)
            continue

        prior = prior_snapshot[label]
        prev_rag = prior.get("rag_flag", "NS")

        if cur_rag != prev_rag:
            rag_changes.append({"label": label, "from": prev_rag, "to": cur_rag})
            if cur_rag == "C" and prev_rag != "C":
                completed.append(label)
            elif rag_priority.get(cur_rag, 0) > rag_priority.get(prev_rag, 0):
                slipped.append(label)

    return {
        "completed_milestones": completed,
        "slipped_milestones": slipped,
        "new_milestones": new_milestones,
        "rag_changes": rag_changes,
    }


# ===========================================================================
# Snapshot persistence
# ===========================================================================

def get_prior_milestone_snapshot(
    conn: sqlite3.Connection,
    section_id: str,
    current_cycle_id: str,
) -> dict:
    """Return {milestone_label: {"rag_flag": str, "ipp_status": str}} for the
    most recent prior cycle of the same section.

    Returns {} if no prior cycle exists.
    """
    try:
        # Step 1: find most recent prior cycle for this section
        max_cycle_row = conn.execute(
            """SELECT MAX(cycle_id) FROM health_report_milestone_snapshot
               WHERE section_id = ? AND cycle_id < ?""",
            [section_id, current_cycle_id]
        ).fetchone()
        if not max_cycle_row or max_cycle_row[0] is None:
            return {}

        prior_cycle_id = max_cycle_row[0]

        # Step 2: get all milestones for that specific prior cycle
        rows = conn.execute(
            """SELECT milestone_label, rag_flag, ipp_status
               FROM health_report_milestone_snapshot
               WHERE section_id = ? AND cycle_id = ?""",
            [section_id, prior_cycle_id]
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    return {label: {"rag_flag": rag or "NS", "ipp_status": ipp or ""}
            for label, rag, ipp in rows}


def save_milestone_snapshot(
    conn: sqlite3.Connection,
    cycle_id: str,
    section_id: str,
    milestones: list,
) -> None:
    """Upsert current milestones into health_report_milestone_snapshot.

    Uses INSERT OR REPLACE so repeated runs are idempotent.
    """
    try:
        sql = """
            INSERT OR REPLACE INTO health_report_milestone_snapshot
                (cycle_id, section_id, milestone_label, planned_start, planned_end,
                 actual_end, rag_flag, ipp_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        for m in milestones:
            conn.execute(sql, [
                cycle_id,
                section_id,
                m.get("label", ""),
                m.get("planned_start"),
                m.get("planned_end"),
                m.get("actual_end"),
                m.get("rag_flag", "NS"),
                m.get("ipp_status", ""),
            ])
        conn.commit()
    except sqlite3.OperationalError as exc:
        print(f"[{_SCRIPT_NAME}] WARNING: could not save milestone snapshot: {exc}", flush=True)


# ===========================================================================
# Main public entry point
# ===========================================================================

def gather_section_data(
    conn: sqlite3.Connection,
    section: dict,
    window_start: str,
    window_end: str,
) -> dict:
    """Gather all data needed to author one health report section.

    Args:
        conn:         open sqlite3.Connection to reporting.db
        section:      section dict from health_report_config.json
        window_start: ISO date "YYYY-MM-DD" — start of reporting period
        window_end:   ISO date "YYYY-MM-DD" — end of reporting period

    Returns a dict with keys: section_id, section_label, milestones, track_rag,
    raids, accomplished, planned, prior_delta, data_flags.
    """
    section_id: str = section.get("id", "")
    section_label: str = section.get("label", "")
    fix_versions: list = section.get("jira_fix_versions") or []
    min_priority: str = section.get("min_priority", "High")
    max_raids: int = section.get("max_raids", 5)

    print(f"[{_SCRIPT_NAME}] gathering section: {section_id!r}", flush=True)

    data_flags: list = []

    # --- Milestones ---
    milestones = _get_milestones(conn, section)
    if not milestones:
        data_flags.append("ipp_detail_insufficient")

    track_rag = _rollup_rag(milestones)

    # --- RAIDs ---
    if not fix_versions:
        data_flags.append("no_jira_scope")
    raids = _get_raids(conn, section, min_priority, max_raids)

    # --- Accomplished activities ---
    accomplished = _get_accomplished(conn, section, window_start, window_end)

    # --- Planned activities ---
    planned = _get_planned(conn, section, window_end)

    meeting_context = _get_meeting_context(conn, window_start, window_end)

    # --- Delivery summary (all section types) ---
    section_type = section.get("section_type", "release")
    component_filter: list[str] = []
    if section_type == "workstream" and not fix_versions:
        component_filter = section.get("ipp_team_filter") or []

    jira_issues = _load_jira_issue_rows(conn)

    delivery_summary: Optional[dict] = None
    if fix_versions:
        # Release sections: scope by fix version via synthetic manifest
        synthetic_manifest: dict = {
            "anchor": section_label,
            "resolved": {
                "delivery": {
                    "features": {"fix_version_in": fix_versions, "business_unit_in": [], "component_in": []},
                    "bugs": {"fix_version_in": fix_versions, "business_unit_in": [], "component_in": []},
                },
                "raid": {"values": [], "match_on": []},
            },
        }
        delivery_windows = {
            "lookback_start": window_start,
            "lookback_end": window_end,
            "report_date": window_end,
        }
        delivery_summary = pull_delivery(jira_issues, {}, delivery_windows, synthetic_manifest)
    elif component_filter:
        # Workstream sections: scope by component prefix
        scoped_issues = _filter_issues_by_component(jira_issues, component_filter)
        delivery_windows = {
            "lookback_start": window_start,
            "lookback_end": window_end,
            "report_date": window_end,
        }
        delivery_summary = pull_delivery(scoped_issues, {}, delivery_windows, {})

    # --- Prior delta ---
    # cycle_id is derived from window_end (used as a deterministic identifier)
    cycle_id = window_end
    prior_snapshot = get_prior_milestone_snapshot(conn, section_id, cycle_id)
    if not prior_snapshot:
        data_flags.append("no_prior_cycle")
    prior_delta = _compute_delta(milestones, prior_snapshot)

    meeting_notes_count = len(meeting_context)
    if meeting_notes_count == 0:
        data_flags.append("no_meeting_notes_in_window")

    print(
        f"[{_SCRIPT_NAME}] {section_id}: {len(milestones)} milestones, "
        f"{len(raids)} RAIDs, {len(accomplished)} accomplished, "
        f"{len(planned)} planned, track_rag={track_rag}",
        flush=True,
    )

    return {
        "section_id": section_id,
        "section_label": section_label,
        "milestones": milestones,
        "track_rag": track_rag,
        "raids": raids,
        "accomplished": accomplished,
        "planned": planned,
        "meeting_context": meeting_context,
        "prior_delta": prior_delta,
        "data_flags": data_flags,
        "window_start": window_start,
        "window_end": window_end,
        "delivery_summary": delivery_summary,
    }


def gather_anchor_section_data(
    conn: sqlite3.Connection,
    section: dict,
    windows: dict,
    manifest: dict,
    cfg: dict,
) -> dict:
    """Gather anchor-driven section data using confirmed manifest scope."""
    section_data = gather_section_data(
        conn,
        section,
        windows["lookback_start"],
        windows["lookback_end"],
    )
    section_data["window_start"] = windows["lookback_start"]
    section_data["window_end"] = windows["lookback_end"]

    recent_terminal_ids = _recently_completed_row_ids(
        conn,
        section,
        windows["lookback_start"],
        windows["lookback_end"],
    )
    milestones = _get_milestones(
        conn, section,
        milestone_start=windows.get("milestone_start"),
        milestone_end=windows.get("milestone_end"),
    )
    milestones = _filter_relevant_milestones(milestones, recent_terminal_ids)
    if milestones:
        section_data["milestones"] = milestones
        section_data["track_rag"] = _rollup_rag(milestones)

    raid_records = _load_jira_issue_rows(conn)
    raids = filter_raid(raid_records, cfg.get("raid_filter") or {}, manifest, windows)
    section_data["raids"] = raids
    section_data["raid_summary_message"] = (
        "No items currently require escalation." if not raids else ""
    )

    delivery_summary = pull_delivery(
        raid_records,
        cfg.get("delivery_filter") or {},
        windows,
        manifest,
    )
    section_data["delivery_summary"] = delivery_summary
    return section_data
