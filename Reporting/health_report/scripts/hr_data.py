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

def _get_milestones(conn: sqlite3.Connection, section: dict) -> list:
    """Query ss_ipp_row_current for depth_level=2 rows matching section scope.

    Filter: archive NOT IN ('Y', 'Pending') or archive IS NULL.

    Scope logic:
    - If ipp_release_filter is non-empty: WHERE release IN (ipp_release_filter)
    - If ipp_team_filter is non-empty:    AND team_responsible IN (ipp_team_filter)
    - If both are empty:                  return []  (no scope = no milestones)
    - If only ipp_team_filter set:        WHERE team_responsible IN (ipp_team_filter)
    """
    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []

    if not release_filter and not team_filter:
        return []

    conditions = ["depth_level = ?", "COALESCE(archive, '') NOT IN ('Y', 'Pending')"]
    params: list = [2]

    if release_filter:
        placeholders = ",".join("?" * len(release_filter))
        conditions.append(f"release IN ({placeholders})")
        params.extend(release_filter)

    if team_filter:
        placeholders = ",".join("?" * len(team_filter))
        conditions.append(f"team_responsible IN ({placeholders})")
        params.extend(team_filter)

    sql = (
        "SELECT activity, start_date, end_date, status, percent_complete, project_milestone "
        "FROM ss_ipp_row_current "
        "WHERE " + " AND ".join(conditions)
    )

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []

    milestones = []
    for activity, start_date, end_date, status, pct, proj_milestone in rows:
        rag = _derive_rag(status or "", end_date)
        milestones.append({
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
    fix_versions: list = section.get("jira_fix_versions") or []

    # ------------------------------------------------------------------
    # Source 1: IPP — rows that changed to a terminal status in the window
    # ------------------------------------------------------------------
    if release_filter or team_filter:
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
            tp = ",".join("?" * len(team_filter))
            scope_conditions.append(f"cur.team_responsible IN ({tp})")
            scope_params.extend(team_filter)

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
            SELECT ic.issue_key, ic.summary, ic.resolved_at, ic.issue_type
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

    # ------------------------------------------------------------------
    # Source 3: Meeting notes — sessions in window
    # ------------------------------------------------------------------
    try:
        meet_sql = """
            SELECT session_title, meeting_type, session_date, brief_text
            FROM meeting_session
            WHERE session_date BETWEEN ? AND ?
        """
        for session_title, meeting_type, session_date, brief_text in conn.execute(
            meet_sql, [window_start, window_end]
        ).fetchall():
            label = session_title or meeting_type or "Meeting"
            detail = (brief_text or "")[:300]
            activities.append({
                "label": label,
                "source": "meeting_notes",
                "activity_owner": "",
                "date": session_date or "",
                "detail": detail,
            })
    except sqlite3.OperationalError:
        pass

    return activities


# ===========================================================================
# Planned activities
# ===========================================================================

def _get_planned(
    conn: sqlite3.Connection,
    section: dict,
    window_end: str,
    window_days: int = 14,
) -> list:
    """Activities due in the next window_days after window_end.

    Sources: IPP (non-terminal items by end_date) and JIRA (by due_date).
    """
    next_window_end = (date.fromisoformat(window_end) + timedelta(days=window_days)).isoformat()

    activities = []
    release_filter: list = section.get("ipp_release_filter") or []
    team_filter: list = section.get("ipp_team_filter") or []
    fix_versions: list = section.get("jira_fix_versions") or []

    # ------------------------------------------------------------------
    # IPP: non-terminal rows with end_date in the upcoming window
    # ------------------------------------------------------------------
    if release_filter or team_filter:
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
            tp = ",".join("?" * len(team_filter))
            scope_conditions.append(f"team_responsible IN ({tp})")
            scope_params.extend(team_filter)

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
            SELECT ic.issue_key, ic.summary, ic.due_date, ic.assignee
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

    meeting_notes_count = sum(1 for a in accomplished if a["source"] == "meeting_notes")
    if meeting_notes_count == 0:
        data_flags.append("no_meeting_notes_in_window")

    # --- Planned activities ---
    planned = _get_planned(conn, section, window_end)

    # --- Prior delta ---
    # cycle_id is derived from window_end (used as a deterministic identifier)
    cycle_id = window_end
    prior_snapshot = get_prior_milestone_snapshot(conn, section_id, cycle_id)
    if not prior_snapshot:
        data_flags.append("no_prior_cycle")
    prior_delta = _compute_delta(milestones, prior_snapshot)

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
        "prior_delta": prior_delta,
        "data_flags": data_flags,
    }
