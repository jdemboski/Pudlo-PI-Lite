"""
Nine-source data assembly for the exec slide generator.
Produces a compact analyst bundle dict consumed by generate_exec_slides.py.
"""
import csv, json, os, sqlite3, sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_SLIDES_DIR = os.path.dirname(_SCRIPTS_DIR)
_ROOT_DIR = os.path.dirname(_EXEC_SLIDES_DIR)
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from shared_lib import open_db
from _biz_days import biz_days
from release_normalizer import normalize_ipp_release, load_release_mapping_config

_SKIP_MEETING_TYPES = {"PMO Operations", "Administrative"}


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _biz_day_filter(date_str: str, days: list[date]) -> bool:
    """Return True if date_str (YYYY-MM-DD prefix) falls within the biz day list."""
    try:
        d = date.fromisoformat(date_str[:10])
        return d in days
    except (ValueError, TypeError):
        return False


def _is_material_shift(before: str, after: str) -> bool:
    """Return True if a fix-version rename represents a month or quarter change."""
    _MONTHS = {"jan", "feb", "mar", "apr", "may", "jun",
               "jul", "aug", "sep", "oct", "nov", "dec"}

    def _parse(fv: str) -> tuple[str, str]:
        parts = fv.strip().split(".")
        if len(parts) == 2:            # YYYY.Mon
            return parts[1].lower(), ""
        if len(parts) >= 3:            # YYYY.Qn.Mon or YYYY.NOAMCoil.Mon etc.
            quarter = next((p for p in parts if p.upper().startswith("Q")), "")
            # Prefer a known 3-letter month abbreviation; fall back to last alpha non-Q part
            non_q_alpha = [p for p in parts if p.isalpha() and not p.upper().startswith("Q")]
            month_candidates = [p for p in non_q_alpha if p.lower() in _MONTHS]
            if month_candidates:
                month = month_candidates[0]
            elif non_q_alpha:
                month = non_q_alpha[-1]
            else:
                month = ""
            return month.lower(), quarter.lower()
        return fv.lower(), ""
    b_month, b_quarter = _parse(before)
    a_month, a_quarter = _parse(after)
    return b_month != a_month or b_quarter != a_quarter


def _resolve_fix_version(ipp_release: str, mapping_cfg: dict) -> Optional[str]:
    result = normalize_ipp_release(ipp_release, mapping_cfg)
    return result.get("jira_fix_version")


# ---------------------------------------------------------------------------
# Source 1: Feature activity (ss_ipp_row_change)
# ---------------------------------------------------------------------------

def query_feature_activity(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return feature-level changes within the biz-day window, enriched with current row metadata."""
    days_set = set(days)
    day_strs = tuple(d.isoformat() for d in days)
    placeholders = ",".join("?" * len(day_strs))

    rows = db.execute(
        f"""
        SELECT c.row_id, c.changed_at_utc, c.field_name, c.old_value, c.new_value,
               h.payload_json
        FROM ss_ipp_row_change c
        LEFT JOIN ss_ipp_row_history h ON c.row_id = h.row_id AND h.is_current = 1
        WHERE c.field_name IN ('status', 'percent_complete', 'flags')
          AND substr(c.changed_at_utc, 1, 10) IN ({placeholders})
        ORDER BY c.changed_at_utc DESC
        """,
        day_strs,
    ).fetchall()

    results = []
    for row in rows:
        payload = {}
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            pass
        release = payload.get("release", "")
        if release not in releases:
            continue
        change = {
            "row_id": row["row_id"],
            "changed_at": row["changed_at_utc"][:10],
            "field": row["field_name"],
            "old_value": row["old_value"],
            "new_value": row["new_value"],
            "activity": payload.get("activity", ""),
            "release": release,
            "team_responsible": payload.get("team_responsible", ""),
            "percent_complete": payload.get("percent_complete", ""),
        }
        # Flag scope decisions: status moved to deferred/cancelled or release changed
        if row["field_name"] == "status" and row["new_value"] and any(
            kw in row["new_value"].lower() for kw in ("defer", "cancel", "depriori", "descope")
        ):
            change["is_scope_decision"] = True
        results.append(change)
    return results


# ---------------------------------------------------------------------------
# Source 2: Release qualification (qualification_history + defect cross-join)
# ---------------------------------------------------------------------------

def query_qualification(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return per-release qualification trend over the biz-day window."""
    day_strs = tuple(d.isoformat() for d in days)
    placeholders = ",".join("?" * len(day_strs))
    rows = db.execute(
        f"""
        SELECT run_date, ipp_release, signal, ipp_completion_pct,
               jira_done_pct, delta_pct, ipp_at_risk
        FROM qualification_history
        WHERE run_date IN ({placeholders})
          AND ipp_release IN ({",".join("?" * len(releases))})
        ORDER BY ipp_release, run_date
        """,
        day_strs + tuple(releases),
    ).fetchall()

    by_release: dict[str, list] = {r: [] for r in releases}
    for row in rows:
        by_release[row["ipp_release"]].append(dict(row))

    results = []
    for release, snapshots in by_release.items():
        if not snapshots:
            continue
        first = snapshots[0]
        last = snapshots[-1]
        ipp_delta = None
        signal_changed = None
        if len(snapshots) >= 2 and first["ipp_completion_pct"] is not None and last["ipp_completion_pct"] is not None:
            ipp_delta = round(last["ipp_completion_pct"] - first["ipp_completion_pct"], 1)
        if len(snapshots) >= 2 and first["signal"] != last["signal"]:
            signal_changed = {"from": first["signal"], "to": last["signal"]}
        results.append({
            "release": release,
            "latest_signal": last["signal"],
            "ipp_completion_pct": last["ipp_completion_pct"],
            "jira_done_pct": last["jira_done_pct"],
            "delta_pct": last["delta_pct"],
            "ipp_at_risk": last["ipp_at_risk"],
            "ipp_week_change": ipp_delta,
            "signal_changed": signal_changed,
            "snapshots": snapshots,
        })
    return results


# ---------------------------------------------------------------------------
# Source 3: Release pressure (cs_jira_release_pressure CSV)
# ---------------------------------------------------------------------------

def query_release_pressure(root: Path, releases: list[str]) -> list[dict]:
    """Read cs_jira_release_pressure CSV and return per-release pressure data."""
    consumer_dir = root / "cross_source" / "outputs" / "consumer"
    pattern = "cs_jira_release_pressure_"
    candidates = sorted(
        [f for f in consumer_dir.glob(f"{pattern}*.csv") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return []

    canonical_rows: dict[str, dict] = {}
    cross_release_items: list[dict] = []

    with open(candidates[0], encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            release = row.get("ipp_release", "")
            if release in releases:
                canonical_rows[release] = row
            elif row.get("non_canonical_fix_versions"):
                cross_release_items.append({
                    "source_release": release,
                    "cross_version": row["non_canonical_fix_versions"],
                    "feature": row.get("summary", ""),
                    "status": row.get("status", ""),
                })

    results = []
    for release in releases:
        row = canonical_rows.get(release)
        if row is None:
            continue
        results.append({
            "release": release,
            "open_count": row.get("open_count", ""),
            "blocked_count": row.get("blocked_count", ""),
            "at_risk_count": row.get("at_risk_count", ""),
            "done_count": row.get("done_count", ""),
            "total_count": row.get("total_count", ""),
            "non_canonical_count": row.get("non_canonical_count", ""),
            "cross_release_items": list(cross_release_items),
        })
    return results


# ---------------------------------------------------------------------------
# Source 4: Defect analytics (issue_current + issue_affects_version)
# ---------------------------------------------------------------------------

_DONE_STATUSES = {"Done", "Abandoned", "Done / Change Implemented", "Resolved"}
_HIGH_PRIORITIES = {"P1 Critical", "P2 High"}


def query_defects(
    db: sqlite3.Connection, days: list[date], releases: list[str], mapping_cfg: dict
) -> list[dict]:
    """Return per-release Bug counts with week-over-week velocity from issue_current."""
    window_start_str = min(days).isoformat()
    results = []
    for ipp_release in releases:
        norm = normalize_ipp_release(ipp_release, mapping_cfg)
        jira_fv = norm.get("jira_fix_version")
        if not jira_fv:
            continue
        try:
            # Primary: bugs tagged via affects_version — no active_flag filter so
            # closed bugs (active_flag=0) are included for this-week velocity calc
            rows = db.execute(
                """
                SELECT ic.issue_key, ic.priority, ic.status, ic.summary,
                       ic.updated_at, ic.resolved_at
                FROM issue_current ic
                JOIN issue_affects_version iav ON ic.issue_key = iav.issue_key
                WHERE ic.issue_type = 'Bug'
                  AND iav.affects_version_name = ?
                """,
                (jira_fv,),
            ).fetchall()
            if not rows:
                # Fallback: bugs tagged via fix_version
                rows = db.execute(
                    """
                    SELECT ic.issue_key, ic.priority, ic.status, ic.summary,
                           ic.updated_at, ic.resolved_at
                    FROM issue_current ic
                    JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                    WHERE ic.issue_type = 'Bug'
                      AND ifv.fix_version_name = ?
                    """,
                    (jira_fv,),
                ).fetchall()
        except sqlite3.OperationalError as e:
            print(f"[exec_slides] defect query failed for {ipp_release}: {e}", flush=True)
            continue

        open_bugs = [r for r in rows if r["status"] not in _DONE_STATUSES]
        critical_open = [r for r in open_bugs if r["priority"] in _HIGH_PRIORITIES]
        active_this_week = [
            r for r in rows
            if r["priority"] in _HIGH_PRIORITIES
            and (r["updated_at"] or "") >= window_start_str
        ]
        closed_this_week = [
            r for r in rows
            if r["priority"] in _HIGH_PRIORITIES
            and r["status"] in _DONE_STATUSES
            and (r["resolved_at"] or "") >= window_start_str
        ]

        # Priority breakdown for open criticals
        by_priority: dict[str, int] = {}
        for r in critical_open:
            p = r["priority"] or "Unknown"
            by_priority[p] = by_priority.get(p, 0) + 1

        results.append({
            "release": ipp_release,
            "jira_fix_version": jira_fv,
            "total_open_bugs": len(open_bugs),
            "open_critical_count": len(critical_open),
            "active_this_week": len(active_this_week),
            "closed_this_week": len(closed_this_week),
            "net_critical_change": len(active_this_week) - len(closed_this_week),
            "priority_breakdown": by_priority,
            "sample_summaries": [r["summary"] for r in critical_open[:5]],
        })
    return results


# ---------------------------------------------------------------------------
# Source 5: Critical RAIDs / CRs (raid_hygiene_finding DB table)
# ---------------------------------------------------------------------------

def query_raids_crs(
    db: sqlite3.Connection, days: list[date], fix_versions: list[str]
) -> list[dict]:
    """Return critical open RAID/CR items relevant to the given JIRA fix versions.

    Joins raid_hygiene_finding → issue_fix_version so only items assigned to
    the tracked releases are returned. Falls back to all critical items if no
    fix_versions supplied.
    """
    window_start = min(days).isoformat()
    try:
        if fix_versions:
            placeholders = ",".join("?" * len(fix_versions))
            rows = db.execute(
                f"""
                SELECT DISTINCT rhf.issue_key, rhf.issue_type, rhf.summary,
                       rhf.severity, rhf.action_priority, rhf.theme, rhf.queue,
                       rhf.status, rhf.assignee, rhf.pov_text,
                       rhf.first_detected_date, rhf.last_seen_date, rhf.due_date,
                       rhf.age_business_days, rhf.overdue_flag, rhf.overdue_business_days
                FROM raid_hygiene_finding rhf
                JOIN issue_fix_version ifv ON rhf.issue_key = ifv.issue_key
                WHERE rhf.action_priority IN ('CRITICAL')
                  AND rhf.status NOT IN ('Done', 'Abandoned', 'Done / Change Implemented')
                  AND ifv.fix_version_name IN ({placeholders})
                ORDER BY rhf.overdue_business_days DESC
                LIMIT 30
                """,
                fix_versions,
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT issue_key, issue_type, summary, severity, action_priority,
                       theme, queue, status, assignee, pov_text,
                       first_detected_date, last_seen_date, due_date,
                       age_business_days, overdue_flag, overdue_business_days
                FROM raid_hygiene_finding
                WHERE action_priority IN ('CRITICAL')
                  AND status NOT IN ('Done', 'Abandoned', 'Done / Change Implemented')
                ORDER BY overdue_business_days DESC
                LIMIT 30
                """,
            ).fetchall()
    except sqlite3.OperationalError as e:
        print(f"[exec_slides] raid_hygiene_finding query failed: {e}", flush=True)
        return []

    results = []
    for row in rows:
        last_seen = (row["last_seen_date"] or "")[:10]
        first_detected = (row["first_detected_date"] or "")[:10]
        is_fresh = last_seen >= window_start or first_detected >= window_start
        results.append({
            "issue_key": row["issue_key"],
            "issue_type": row["issue_type"],
            "title": row["summary"],
            "blocking_fact": row["pov_text"] or row["summary"],
            "severity": row["severity"],
            "action_priority": row["action_priority"],
            "theme": row["theme"],
            "queue": row["queue"],
            "status": row["status"],
            "cr_owner": row["assignee"],
            "last_seen_date": last_seen or None,
            "first_detected_date": first_detected or None,
            "due_date": row["due_date"],
            "age_business_days": row["age_business_days"],
            "overdue_flag": bool(row["overdue_flag"]),
            "overdue_business_days": row["overdue_business_days"],
            "is_fresh_this_week": is_fresh,
        })
    # Deduplicate by issue_key (DISTINCT in SQL doesn't help when joining multi-row fix_version)
    seen: set[str] = set()
    deduped = []
    for r in results:
        if r["issue_key"] not in seen:
            seen.add(r["issue_key"])
            deduped.append(r)
    return deduped


# ---------------------------------------------------------------------------
# Source 5b: JIRA feature-level insight (completed/at-risk Features this week)
# ---------------------------------------------------------------------------

def query_jira_features(
    db: sqlite3.Connection, days: list[date], releases: list[str], mapping_cfg: dict
) -> list[dict]:
    """Return Feature and Change Request issues that moved this week per release.

    Includes at-risk features AND recently completed/implemented change requests
    so Opus can name what specifically changed rather than writing generic completions.
    """
    window_start_str = min(days).isoformat()
    results = []
    for ipp_release in releases:
        norm = normalize_ipp_release(ipp_release, mapping_cfg)
        jira_fv = norm.get("jira_fix_version")
        if not jira_fv:
            continue
        try:
            # At-risk Features (high priority, active this week, not done)
            at_risk_rows = db.execute(
                """
                SELECT ic.issue_key, ic.issue_type, ic.summary, ic.status, ic.priority,
                       ic.updated_at
                FROM issue_current ic
                JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                WHERE ic.issue_type = 'Feature'
                  AND ifv.fix_version_name = ?
                  AND ic.active_flag = 1
                  AND ic.priority IN ('P1 Critical', 'P2 High')
                  AND ic.updated_at >= ?
                ORDER BY ic.priority, ic.updated_at DESC
                LIMIT 20
                """,
                (jira_fv, window_start_str),
            ).fetchall()

            # Recently implemented Change Requests — name them so bullets aren't generic
            cr_rows = db.execute(
                """
                SELECT ic.issue_key, ic.issue_type, ic.summary, ic.status, ic.priority,
                       ic.updated_at
                FROM issue_current ic
                JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                WHERE ic.issue_type = 'Change Request'
                  AND ifv.fix_version_name = ?
                  AND ic.status IN ('Done / Change Implemented', 'Done')
                  AND ic.updated_at >= ?
                ORDER BY ic.updated_at DESC
                LIMIT 10
                """,
                (jira_fv, window_start_str),
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        at_risk = [r for r in at_risk_rows if r["status"] not in _DONE_STATUSES]
        completed_crs = list(cr_rows)

        if at_risk or completed_crs:
            results.append({
                "release": ipp_release,
                "at_risk_features": [
                    {"key": r["issue_key"], "summary": r["summary"], "status": r["status"],
                     "priority": r["priority"]}
                    for r in at_risk[:10]
                ],
                "completed_change_requests": [
                    {"key": r["issue_key"], "summary": r["summary"]}
                    for r in completed_crs[:8]
                ],
            })
    return results


# ---------------------------------------------------------------------------
# Source 5b-2: CR-to-feature count enrichment
# ---------------------------------------------------------------------------

def query_cr_feature_impact(
    db: sqlite3.Connection,
    days: list[date],
    releases: list[str],
    mapping_cfg: dict,
) -> list[dict]:
    """For each CR implemented this week, return linked feature count and in-flight count.

    Finds CRs marked Done/Change Implemented, updated during the biz-day window,
    for tracked releases. For each CR, counts Features in the same fix version
    as a proxy for linked features (direct issue-link table not available).

    Return schema per item:
        {cr_key, cr_summary, release, jira_fix_version, feature_count, in_flight_count}
    """
    window_start_str = min(days).isoformat()
    _NOT_IN_FLIGHT = {"Done", "Done / Change Implemented", "Abandoned"}
    results: list[dict] = []

    for ipp_release in releases:
        norm = normalize_ipp_release(ipp_release, mapping_cfg)
        jira_fv = norm.get("jira_fix_version")
        if not jira_fv:
            continue
        try:
            cr_rows = db.execute(
                """
                SELECT ic.issue_key, ic.summary, ic.updated_at
                FROM issue_current ic
                JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                WHERE ic.issue_type = 'Change Request'
                  AND ic.status IN ('Done / Change Implemented', 'Done')
                  AND ic.updated_at >= ?
                  AND ifv.fix_version_name = ?
                  AND ic.client = 'SW' AND ic.account = 'BIOS'
                ORDER BY ic.updated_at DESC
                LIMIT 10
                """,
                (window_start_str, jira_fv),
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        for cr in cr_rows:
            cr_key = cr["issue_key"]
            try:
                feat_rows = db.execute(
                    """
                    SELECT ic.issue_key, ic.status
                    FROM issue_current ic
                    JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                    WHERE ic.issue_type = 'Feature'
                      AND ifv.fix_version_name = ?
                      AND ic.client = 'SW' AND ic.account = 'BIOS'
                    """,
                    (jira_fv,),
                ).fetchall()
            except sqlite3.OperationalError:
                feat_rows = []

            feature_count = len(feat_rows)
            in_flight_count = sum(
                1 for r in feat_rows if r["status"] not in _NOT_IN_FLIGHT
            )
            results.append({
                "cr_key": cr_key,
                "cr_summary": cr["summary"] or "",
                "release": ipp_release,
                "jira_fix_version": jira_fv,
                "feature_count": feature_count,
                "in_flight_count": in_flight_count,
            })

    return results


# ---------------------------------------------------------------------------
# Source 5c: IPP milestone completions this week (Progress fodder)
# ---------------------------------------------------------------------------

def query_ipp_completions(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return IPP activities that reached Complete/100% this week, grouped by release."""
    day_strs = tuple(d.isoformat() for d in days)
    placeholders = ",".join("?" * len(day_strs))
    try:
        rows = db.execute(
            f"""
            SELECT c.row_id, c.changed_at_utc, c.field_name, c.old_value, c.new_value,
                   h.payload_json
            FROM ss_ipp_row_change c
            LEFT JOIN ss_ipp_row_history h ON c.row_id = h.row_id AND h.is_current = 1
            WHERE c.field_name IN ('status', 'percent_complete')
              AND (
                  (c.field_name = 'status' AND c.new_value IN ('Complete', 'Done', 'Completed'))
                  OR (c.field_name = 'percent_complete' AND c.new_value = '100')
              )
              AND substr(c.changed_at_utc, 1, 10) IN ({placeholders})
            ORDER BY c.changed_at_utc DESC
            """,
            day_strs,
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    results = []
    seen = set()
    for row in rows:
        payload = {}
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            pass
        release = payload.get("release", "")
        if release not in releases:
            continue
        activity = payload.get("activity", "").strip()
        if not activity or row["row_id"] in seen:
            continue
        seen.add(row["row_id"])
        results.append({
            "activity": activity,
            "release": release,
            "team": payload.get("team_responsible", ""),
            "changed_at": row["changed_at_utc"][:10],
            "milestone": payload.get("project_milestone", ""),
        })
    return results


# ---------------------------------------------------------------------------
# Source 5d: RAID recurring themes (Watch Area context)
# ---------------------------------------------------------------------------

_RAID_DONE = {"Done", "Abandoned", "Done / Change Implemented", "Approved"}
_RAID_OPEN_PRIORITIES = ("P0 - To be prioritized", "P1 Critical")


def query_raid_themes(db: sqlite3.Connection) -> list[dict]:
    """Return active P1 Critical RAID issues with description for exec slide Watch Areas.

    Includes description/extras so Opus writes about business risk, not JIRA field values.
    """
    try:
        rows = db.execute(
            """
            SELECT DISTINCT issue_key, issue_type, summary, status, priority,
                   assignee, updated_at, extras_json
            FROM issue_current
            WHERE route_bucket = 'raid'
              AND active_flag = 1
              AND status NOT IN ('Done', 'Abandoned', 'Done / Change Implemented', 'Approved')
              AND priority = 'P1 Critical'
            ORDER BY issue_key
            LIMIT 20
            """,
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    seen: set[str] = set()
    items = []
    for row in rows:
        if row["issue_key"] in seen:
            continue
        seen.add(row["issue_key"])

        # Extract description from extras_json for business risk context
        description = ""
        try:
            extras = json.loads(row["extras_json"] or "{}")
            desc_raw = extras.get("description") or extras.get("jira_field::Description") or ""
            if isinstance(desc_raw, str) and desc_raw.strip():
                description = desc_raw[:300]
            elif isinstance(desc_raw, dict):
                def _extract_text(node):
                    if isinstance(node, str):
                        return node
                    if isinstance(node, dict):
                        if node.get("type") == "text":
                            return node.get("text", "")
                        return "".join(_extract_text(c) for c in node.get("content", []))
                    if isinstance(node, list):
                        return "".join(_extract_text(c) for c in node)
                    return ""
                description = _extract_text(desc_raw)[:300]
        except Exception:
            pass

        items.append({
            "issue_key": row["issue_key"],
            "issue_type": row["issue_type"],
            "summary": row["summary"],
            "status": row["status"],
            "priority": row["priority"],
            "assignee": row["assignee"] or "",
            "updated_at": (row["updated_at"] or "")[:10],
            "description": description.strip(),
            "pov_text": "",
        })

    if not items:
        return []

    return [{"theme": "Critical Open RAIDs", "items": items, "count": len(items)}]


# ---------------------------------------------------------------------------
# Source 6: Meeting minutes (meeting_session table, last 30 days, non-PMO)
# ---------------------------------------------------------------------------

_IPP_INSUFFICIENT = ("`ipp_detail_insufficient`", "ipp_detail_insufficient")


def query_meeting_minutes(db: sqlite3.Connection, as_of: date) -> list[dict]:
    """Return meeting sessions from the last 30 calendar days.

    Uses brief_text when available. Falls back to raw_text (first 800 chars)
    when the extraction AI returned ipp_detail_insufficient — that flag means
    the extractor couldn't find IPP milestone data, not that the meeting had
    no useful content. Raw text often contains rich stakeholder language.
    """
    cutoff = (as_of - timedelta(days=30)).isoformat()
    try:
        rows = db.execute(
            """
            SELECT id, session_title, session_date, brief_text,
                   meeting_type, takeaways, decisions, risks, raw_text
            FROM meeting_session
            WHERE session_date >= ?
            ORDER BY session_date DESC
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    results = []
    for row in rows:
        if (row["meeting_type"] or "") in _SKIP_MEETING_TYPES:
            continue
        brief = (row["brief_text"] or "").strip()
        # If extraction returned the IPP-only placeholder, use raw_text instead —
        # the meeting likely has stakeholder/decision content the extractor missed
        if brief in _IPP_INSUFFICIENT or not brief:
            raw = (row["raw_text"] or "").strip()
            # Skip trivially short transcripts (title-only captures)
            brief = raw[:800] if len(raw) > 80 else ""
        results.append({
            "session_id": row["id"],
            "session_title": row["session_title"],
            "session_date": row["session_date"],
            "brief_text": brief,
            "takeaways": row["takeaways"] or "",
            "decisions": row["decisions"] or "",
            "risks": row["risks"] or "",
        })
    # Only return sessions with substantive content
    return [r for r in results if r["brief_text"]]


def annotate_meetings_with_jira(
    sessions: list[dict], db: sqlite3.Connection, client: str = "SW", account: str = "BIOS"
) -> list[dict]:
    """Cross-reference JIRA keys mentioned in meeting sessions against issue_current.

    For each session, extracts any BDEV-NNNNN keys from brief_text/decisions/risks,
    looks them up in issue_current, and appends a JIRA STATUS ANNOTATIONS block.
    This gives Opus current state alongside meeting context so it can reason about
    what was said vs what actually happened — without conflating stale meeting language
    with current delivery reality.
    """
    import re
    _KEY_PATTERN = re.compile(r'\b(BDEV-\d{4,6})\b', re.IGNORECASE)

    result = []
    for session in sessions:
        text_pool = " ".join([
            session.get("brief_text", ""),
            session.get("decisions", ""),
            session.get("risks", ""),
            session.get("takeaways", ""),
        ])
        keys = list(dict.fromkeys(k.upper() for k in _KEY_PATTERN.findall(text_pool)))

        annotations = []
        if keys:
            try:
                ph = ",".join("?" * len(keys))
                rows = db.execute(
                    f"""
                    SELECT issue_key, issue_type, status, priority, summary, updated_at
                    FROM issue_current
                    WHERE client=? AND account=? AND issue_key IN ({ph})
                    """,
                    [client, account] + keys,
                ).fetchall()
                for row in rows:
                    status = row["status"] or "Unknown"
                    updated = (row["updated_at"] or "")[:10]
                    is_closed = any(s in status.lower() for s in
                                    ("done", "approved", "abandoned", "resolved", "implemented", "closed"))
                    resolved_marker = " [RESOLVED]" if is_closed else " [STILL OPEN]"
                    annotations.append(
                        f"  {row['issue_key']} ({row['issue_type']}) — "
                        f"current status: {status}{resolved_marker} "
                        f"(last updated {updated}) | {(row['summary'] or '')[:70]}"
                    )
            except sqlite3.OperationalError:
                pass

        session = dict(session)
        if annotations:
            session["jira_annotations"] = (
                "JIRA STATUS AS OF TODAY (cross-reference against meeting content above):\n"
                + "\n".join(annotations)
            )
        result.append(session)
    return result


# ---------------------------------------------------------------------------
# Source 7: Scope churn (cs_jira_fix_version_advisory CSV)
# ---------------------------------------------------------------------------

def query_scope_churn(root: Path, releases: list[str], mapping_cfg: dict) -> list[dict]:
    """Return multi-release items touching our tracked releases — scope churn signals.

    The advisory CSV has columns: issue_key, issue_type, status, status_class,
    priority, fix_versions (semicolon-delimited JIRA versions), fix_version_count.
    Items with fix_version_count > 1 span multiple releases and are the churn signal.
    """
    consumer_dir = root / "cross_source" / "outputs" / "consumer"
    candidates = sorted(
        [f for f in consumer_dir.glob("cs_jira_fix_version_advisory_*.csv") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return []

    # Map each IPP release → JIRA fix version for membership testing
    release_to_fv: dict[str, str] = {}
    for ipp_rel in releases:
        norm = normalize_ipp_release(ipp_rel, mapping_cfg)
        fv = norm.get("jira_fix_version")
        if fv:
            release_to_fv[ipp_rel] = fv

    results = []
    with open(candidates[0], encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                fv_count = int(row.get("fix_version_count") or "1")
            except ValueError:
                fv_count = 1
            if fv_count < 2:
                continue  # single-release items are not scope churn
            fix_versions_raw = row.get("fix_versions", "")
            # Find which tracked release(s) this item touches
            for ipp_rel, jira_fv in release_to_fv.items():
                if jira_fv in fix_versions_raw:
                    results.append({
                        "release": ipp_rel,
                        "issue_key": row.get("issue_key", ""),
                        "issue_type": row.get("issue_type", ""),
                        "status": row.get("status", ""),
                        "status_class": row.get("status_class", ""),
                        "priority": row.get("priority", ""),
                        "fix_versions": fix_versions_raw,
                        "fix_version_count": fv_count,
                        "churn_type": "multi_release",
                    })
                    break  # count once even if touching multiple tracked releases
    return results


# ---------------------------------------------------------------------------
# Source 8: Release restructuring (release_drift_warnings.json, material only)
# ---------------------------------------------------------------------------

def query_release_restructuring(root: Path, days: list[date]) -> list[dict]:
    """Return material fix-version shifts detected by the release sentinel."""
    drift_file = root / "exec_report" / "outputs" / "release_drift_warnings.json"
    if not drift_file.exists():
        return []
    try:
        data = json.loads(drift_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    warnings = data if isinstance(data, list) else data.get("warnings", [])
    results = []
    for w in warnings:
        before = w.get("before", "")
        after = w.get("after", "")
        if not _is_material_shift(before, after):
            continue
        detected = w.get("detected_date", w.get("date", ""))
        if not _biz_day_filter(detected, days):
            continue
        results.append({
            "before": before,
            "after": after,
            "affected_features": w.get("affected_features", w.get("count", "")),
            "detected_date": detected[:10] if detected else None,
            "description": w.get("description", ""),
        })
    return results


# ---------------------------------------------------------------------------
# Source 9: Prior week slide JSON
# ---------------------------------------------------------------------------

def load_prior_week(root: Path, as_of: Optional[date] = None) -> Optional[dict]:
    """Return last week's slide JSON, or None if not present or from the same calendar week.

    Same-week slides (e.g. a regeneration earlier today) are excluded — they anchor
    Opus to content we just produced rather than providing genuine prior-week context.
    """
    p = root / "exec_slides" / "outputs" / "prior_week_slide.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    # Guard: skip if the file was written during the same ISO calendar week as as_of
    if as_of is not None:
        try:
            mtime = date.fromtimestamp(p.stat().st_mtime)
            if mtime.isocalendar()[:2] == as_of.isocalendar()[:2]:
                return None
        except (OSError, ValueError):
            pass
    return data


# ---------------------------------------------------------------------------
# Top-level bundle assembler
# ---------------------------------------------------------------------------

def _load_intelligence(root: Path) -> dict:
    """Load intelligence_latest.json — the platform's primary synthesised intelligence."""
    p = root / "exec_report" / "outputs" / "payloads" / "intelligence_latest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _load_program_ops(root: Path) -> dict:
    """Load program_ops_payload_latest.json — per-release delivery narration."""
    p = root / "program_ops" / "outputs" / "program_ops_payload_latest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _format_brief(
    intel: dict,
    program_ops: dict,
    releases: list[str],
    jira_features_all: list[dict],
    defects_all: list[dict],
    qualification_all: list[dict],  # intentionally unused — IPP vs JIRA excluded from exec slides
    scope_churn_all: list[dict],
    meeting_minutes_all: list[dict],
    prior_week: Optional[dict],
    week_start: date,
    week_end: date,
) -> str:
    """Produce a concise pre-formatted analyst brief from synthesised intelligence sources.

    This is what gets sent to Opus Pass 1 instead of a raw 200KB JSON blob.
    Leading with the platform's existing intelligence, supplemented by this week's delta.
    """
    lines: list[str] = []
    lines.append(f"BIOS PROGRAM — ANALYST BRIEF")
    lines.append(f"Week: {week_start.strftime('%b %d')} – {week_end.strftime('%b %d, %Y')}")
    lines.append("")

    # ── Existing synthesised intelligence ─────────────────────────────────
    lines.append("=" * 70)
    lines.append("SECTION A — STANDING PROGRAM INTELLIGENCE (context, not this week's events)")
    lines.append("Use this as background and business stakes. Do NOT report these as things")
    lines.append("that happened this week. They describe the current programme state.")
    lines.append("=" * 70)
    lines.append("")

    if intel:
        headline = intel.get("headline", "")
        if headline:
            lines.append(f"PROGRAM HEADLINE (standing): {headline}")
            lines.append("")

        eb = intel.get("executive_brief", "")
        if eb:
            lines.append("EXECUTIVE BRIEF (standing — scope and state, not this week's events):")
            lines.append(eb[:2000])
            lines.append("")

        ktk = intel.get("key_things_to_know") or []
        if ktk:
            lines.append("KEY FINDINGS (standing — these are the known risks, not new this week):")
            for k in ktk[:8]:
                sev = (k.get("severity") or "").upper()
                conclusion = k.get("conclusion", "")
                stakes = k.get("business_stakes", "")
                cause = k.get("causal_explanation", "")
                lines.append(f"  [{sev}] {conclusion}")
                if stakes:
                    lines.append(f"    Business stakes: {stakes[:250]}")
                if cause:
                    lines.append(f"    Cause: {cause[:200]}")
            lines.append("")

        fh = intel.get("feature_highlights") or []
        if fh:
            lines.append("FEATURE HIGHLIGHTS BY DOMAIN (existing synthesis):")
            for f in fh[:6]:
                domain = f.get("domain", "")
                outcome = f.get("business_outcome", "")
                release = f.get("release", "")
                count = f.get("uat_count", f.get("count", ""))
                lines.append(f"  [{release}] {domain} ({count} features in UAT/SIT):")
                lines.append(f"    {outcome[:300]}")
            lines.append("")

        mbr = intel.get("momentum_by_release") or {}
        if mbr:
            lines.append("MOMENTUM BY RELEASE (existing synthesis):")
            for rel in releases:
                m = mbr.get(rel, {})
                if m:
                    verdict = m.get("trajectory_verdict", "")
                    summary = m.get("one_line_summary", "")
                    lines.append(f"  {rel} [{verdict}]: {summary}")
            lines.append("")

    # ── Program ops narration ──────────────────────────────────────────────
    prog_narration = (program_ops.get("program") or {}).get("narration", "")
    if prog_narration:
        lines.append("PROGRAM OPS NARRATION (pre-meeting brief):")
        lines.append(prog_narration[:1000])
        lines.append("")

    lines.append("=" * 70)
    lines.append(f"SECTION B — THIS WEEK'S DELTA ({week_start.strftime('%b %d')}–{week_end.strftime('%b %d, %Y')})")
    lines.append("These are the events. Progress bullets MUST come from here.")
    lines.append("If a fact below cannot be named specifically, do not write a bullet about it.")
    lines.append("=" * 70)
    lines.append("")

    # ── This week's delta: JIRA features at risk + completed CRs with names ──
    for rel in releases:
        jf = next((f for f in jira_features_all if f["release"] == rel), None)
        if not jf:
            continue
        at_risk = jf.get("at_risk_features") or []
        completed_crs = jf.get("completed_change_requests") or []
        if at_risk or completed_crs:
            lines.append(f"JIRA ACTIVITY THIS WEEK — {rel}:")
            if at_risk:
                lines.append("  Features at-risk (high priority, active this week, not done):")
                for f in at_risk[:10]:
                    lines.append(f"    [{f['status']}] P={f['priority']}: {f['summary']}")
            if completed_crs:
                lines.append("  Change requests implemented this week (name these specifically in any Progress bullet):")
                for cr in completed_crs[:8]:
                    lines.append(f"    IMPLEMENTED: {cr['summary']}")
            lines.append("")

    # ── Defect delta ───────────────────────────────────────────────────────
    for d in defects_all:
        rel = d["release"]
        lines.append(f"DEFECT STATUS — {rel}:")
        lines.append(f"  Open P1/P2: {d['open_critical_count']} (total open bugs: {d['total_open_bugs']})")
        lines.append(f"  Active/changed this week: {d['active_this_week']}, closed: {d['closed_this_week']}")
        if d.get("sample_summaries"):
            lines.append("  Sample open defect titles:")
            for s in d["sample_summaries"][:6]:
                lines.append(f"    - {s[:100]}")
        lines.append("")

    # IPP vs JIRA qualification delta is intentionally excluded from the exec
    # slide context. These are internal data-quality signals for operational
    # dashboards (release_dashboard, exec_report). They must not appear on
    # VP-level executive slides. Do not re-add this block.

    # ── Scope churn ────────────────────────────────────────────────────────
    if scope_churn_all:
        lines.append(f"SCOPE CHURN (multi-release items): {len(scope_churn_all)} items span tracked releases")
        for s in scope_churn_all[:5]:
            lines.append(f"  {s['issue_key']} [{s['issue_type']}] {s['status']}: fix_versions={s['fix_versions']}")
        lines.append("")

    # ── Meeting intelligence ───────────────────────────────────────────────
    substantive = [m for m in (meeting_minutes_all or []) if m.get("brief_text")]
    if substantive:
        lines.append("MEETING INTELLIGENCE (recent sessions with substance):")
        for m in substantive[:8]:
            title = m["session_title"] or ""
            lines.append(f"  [{m['session_date']}] {title}")
            if m["brief_text"]:
                lines.append(f"    Brief: {m['brief_text'][:300]}")
            # Surface decisions and governance-relevant risks
            decisions = m.get("decisions", "")
            if decisions and decisions.strip() not in ("[]", "", "null"):
                lines.append(f"    Decisions: {decisions[:200]}")
            risks = m.get("risks", "")
            if risks and risks.strip() not in ("[]", "", "null") and len(risks) > 10:
                # Pull out key governance/risk items — truncate if too long
                lines.append(f"    Key context: {risks[:400]}")
        lines.append("")

    # ── Prior week context ─────────────────────────────────────────────────
    if prior_week:
        lines.append("PRIOR WEEK SLIDE (for open-loop continuity):")
        for slide in (prior_week.get("slides") or []):
            title = slide.get("slide_title", "")
            lines.append(f"  [{title}] watch areas last week:")
            for w in (slide.get("watch_areas") or [])[:3]:
                lines.append(f"    - {w.get('bold_lead','')}: {w.get('body','')[:120]}")
            lines.append(f"  [{title}] focus areas last week:")
            for f in (slide.get("focus_areas") or [])[:2]:
                lines.append(f"    - {f.get('body','')[:120]}")
        lines.append("")

    return "\n".join(lines)


def assemble_bundle(root: Path, as_of: date, releases: list[str]) -> dict:
    """Assemble analyst brief from synthesised intelligence + this week's delta.

    Returns a dict with a single 'brief' key containing a pre-formatted text
    document that is sent directly to Pass 1 as the user message. This replaces
    the previous raw-JSON bundle approach.
    """
    db_path = str(root / "shared" / "db" / "reporting.db")
    db = open_db(db_path)
    db.row_factory = sqlite3.Row

    days = biz_days(as_of, 5)
    week_start = min(days)
    week_end = max(days)

    mapping_cfg = load_release_mapping_config(str(root))

    release_fix_versions = {}
    for rel in releases:
        fv = _resolve_fix_version(rel, mapping_cfg)
        if fv:
            release_fix_versions[rel] = fv

    defects_all = query_defects(db, days, releases, mapping_cfg)
    jira_features_all = query_jira_features(db, days, releases, mapping_cfg)
    qualification_all = query_qualification(db, days, releases)
    scope_churn_all = query_scope_churn(root, releases, mapping_cfg)
    meetings_all = query_meeting_minutes(db, as_of)
    prior_week = load_prior_week(root)

    intel = _load_intelligence(root)
    program_ops = _load_program_ops(root)

    db.close()

    brief = _format_brief(
        intel=intel,
        program_ops=program_ops,
        releases=releases,
        jira_features_all=jira_features_all,
        defects_all=defects_all,
        qualification_all=qualification_all,
        scope_churn_all=scope_churn_all,
        meeting_minutes_all=meetings_all,
        prior_week=prior_week,
        week_start=week_start,
        week_end=week_end,
    )

    return {
        "as_of": as_of.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "brief": brief,
    }
