import re
import sqlite3
from pathlib import Path
from typing import Optional

_NAME_RE = re.compile(r'\b[A-Z][a-z]+\s+[A-Z][a-z]+\b')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')

_RAID_TYPES = ('RAID: Action Item', 'RAID: Risk', 'RAID: Decision', 'RAID: Issue')
_FEATURE_TYPES = ('Feature', 'Bug')


def scrub_names(text: str) -> str:
    if not text:
        return text
    text = _NAME_RE.sub('[team/role]', text)
    text = _EMAIL_RE.sub('[contact]', text)
    return text


def _scrub(row: dict) -> dict:
    return {k: scrub_names(v) if isinstance(v, str) else v for k, v in row.items()}


def _rows(conn: sqlite3.Connection, sql: str, params: list) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [_scrub(dict(r)) for r in conn.execute(sql, params).fetchall()]


def get_jira_features(db_path: Path, release: str,
                      status: Optional[str] = None,
                      date_range: Optional[dict] = None) -> list[dict]:
    """Get JIRA features/bugs for a fix_version_name (e.g. '2026.Q4.Nov')."""
    placeholders = ','.join('?' for _ in _FEATURE_TYPES)
    where = [
        "ifv.fix_version_name = ?",
        f"ic.issue_type IN ({placeholders})",
    ]
    params: list = [release, *_FEATURE_TYPES]
    if status:
        where.append("ic.status = ?")
        params.append(status)
    if date_range:
        if "start" in date_range:
            where.append("(ic.updated_at >= ? OR ic.resolved_at >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("(ic.updated_at <= ? OR ic.resolved_at <= ?)")
            params += [date_range["end"], date_range["end"]]
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status,
               ifv.fix_version_name, ic.issue_type,
               ic.resolved_at, ic.updated_at
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.updated_at DESC
        LIMIT 50
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)


def get_raid_items(db_path: Path, release: str,
                   severity: Optional[str] = None) -> list[dict]:
    """Get open RAID items for a fix_version_name."""
    placeholders = ','.join('?' for _ in _RAID_TYPES)
    where = [
        "ifv.fix_version_name = ?",
        f"ic.issue_type IN ({placeholders})",
        "ic.status NOT IN ('Done', 'Closed', 'Resolved', 'Complete')",
    ]
    params: list = [release, *_RAID_TYPES]
    if severity:
        where.append("ic.priority = ?")
        params.append(severity)
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status,
               ic.issue_type, ic.priority, ic.updated_at
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.priority NULLS LAST, ic.updated_at DESC
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)


def get_cr_summary(db_path: Path, release: str,
                   status: Optional[str] = None) -> list[dict]:
    """Get Change Requests for a fix_version_name."""
    where = [
        "ifv.fix_version_name = ?",
        "ic.issue_type = 'Change Request'",
    ]
    params: list = [release]
    if status:
        where.append("ic.status = ?")
        params.append(status)
    sql = f"""
        SELECT ic.issue_key, ic.summary, ic.status, ic.updated_at, ic.priority
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ic.issue_key = ifv.issue_key
           AND ic.client = ifv.client
           AND ic.account = ifv.account
        WHERE {' AND '.join(where)}
        ORDER BY ic.updated_at DESC
        LIMIT 20
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)


def get_milestone_signals(db_path: Path, release: str,
                          date_range: Optional[dict] = None) -> list[dict]:
    """Get SS project milestones for an ss_ipp_row_current.release value."""
    where = ["release = ?", "project_milestone = 'Yes'"]
    params: list = [release]
    if date_range:
        if "start" in date_range:
            where.append("(end_date >= ? OR start_date >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("start_date <= ?")
            params.append(date_range["end"])
    sql = f"""
        SELECT activity, status, start_date, end_date,
               flags, workstreams_json, percent_complete
        FROM ss_ipp_row_current
        WHERE {' AND '.join(where)}
        ORDER BY end_date
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)


def get_task_signals(db_path: Path, release: str,
                     status: Optional[str] = None,
                     date_range: Optional[dict] = None) -> list[dict]:
    """Get SS tasks (depth 3-4) for an ss_ipp_row_current.release value."""
    where = ["release = ?", "depth_level IN (3, 4)"]
    params: list = [release]
    if status:
        where.append("status = ?")
        params.append(status)
    if date_range:
        if "start" in date_range:
            where.append("(end_date >= ? OR start_date >= ?)")
            params += [date_range["start"], date_range["start"]]
        if "end" in date_range:
            where.append("start_date <= ?")
            params.append(date_range["end"])
    sql = f"""
        SELECT activity, team_responsible, status,
               start_date, end_date, flags, workstreams_json
        FROM ss_ipp_row_current
        WHERE {' AND '.join(where)}
        ORDER BY end_date
        LIMIT 30
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)


def get_meeting_insights(db_path: Path, date_range: dict,
                         topic: Optional[str] = None) -> list[dict]:
    """Get meeting session briefs and action items for a date range."""
    where = ["ms.session_date >= ?", "ms.session_date <= ?"]
    params: list = [date_range.get("start", ""), date_range.get("end", "9999")]
    if topic:
        where.append("(ms.brief_text LIKE ? OR ms.session_title LIKE ?)")
        params += [f"%{topic}%", f"%{topic}%"]
    sql = f"""
        SELECT ms.id, ms.session_title, ms.session_date,
               ms.brief_text, ms.decisions, ms.risks,
               GROUP_CONCAT(mai.description, ' | ') AS action_items
        FROM meeting_session ms
        LEFT JOIN meeting_action_item_session mais ON mais.session_id = ms.id
        LEFT JOIN meeting_action_item mai ON mai.id = mais.action_item_id
        WHERE {' AND '.join(where)}
        GROUP BY ms.id
        ORDER BY ms.session_date DESC
    """
    with sqlite3.connect(str(db_path)) as conn:
        return _rows(conn, sql, params)
