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
            # Primary: bugs tagged via affects_version (defect_analytics.py pattern)
            rows = db.execute(
                """
                SELECT ic.issue_key, ic.priority, ic.status, ic.summary,
                       ic.updated_at, ic.resolved_at
                FROM issue_current ic
                JOIN issue_affects_version iav ON ic.issue_key = iav.issue_key
                WHERE ic.issue_type = 'Bug'
                  AND iav.affects_version_name = ?
                  AND ic.active_flag = 1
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
                      AND ic.active_flag = 1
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
    """Return Feature-type issues that completed or moved to at-risk this week per release."""
    window_start_str = min(days).isoformat()
    results = []
    for ipp_release in releases:
        norm = normalize_ipp_release(ipp_release, mapping_cfg)
        jira_fv = norm.get("jira_fix_version")
        if not jira_fv:
            continue
        try:
            rows = db.execute(
                """
                SELECT ic.issue_key, ic.summary, ic.status, ic.priority,
                       ic.updated_at, ic.resolved_at
                FROM issue_current ic
                JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
                WHERE ic.issue_type = 'Feature'
                  AND ifv.fix_version_name = ?
                  AND ic.active_flag = 1
                  AND ic.updated_at >= ?
                ORDER BY ic.updated_at DESC
                LIMIT 50
                """,
                (jira_fv, window_start_str),
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        completed = [r for r in rows if r["status"] in _DONE_STATUSES]
        at_risk = [r for r in rows if r["status"] not in _DONE_STATUSES
                   and r["priority"] in _HIGH_PRIORITIES]

        if completed or at_risk:
            results.append({
                "release": ipp_release,
                "completed_features": [
                    {"key": r["issue_key"], "summary": r["summary"], "priority": r["priority"]}
                    for r in completed[:10]
                ],
                "at_risk_features": [
                    {"key": r["issue_key"], "summary": r["summary"], "status": r["status"],
                     "priority": r["priority"]}
                    for r in at_risk[:10]
                ],
            })
    return results


# ---------------------------------------------------------------------------
# Source 6: Meeting minutes (meeting_session table, last 30 days, non-PMO)
# ---------------------------------------------------------------------------

def query_meeting_minutes(db: sqlite3.Connection, as_of: date) -> list[dict]:
    """Return non-PMO meeting sessions from the last 30 calendar days."""
    cutoff = (as_of - timedelta(days=30)).isoformat()
    try:
        rows = db.execute(
            """
            SELECT id, session_title, session_date, brief_text,
                   meeting_type, takeaways, decisions, risks
            FROM meeting_session
            WHERE session_date >= ?
            ORDER BY session_date DESC
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "session_id": row["id"],
            "session_title": row["session_title"],
            "session_date": row["session_date"],
            "brief_text": row["brief_text"] or "",
            "takeaways": row["takeaways"] or "",
            "decisions": row["decisions"] or "",
            "risks": row["risks"] or "",
        }
        for row in rows
        if (row["meeting_type"] or "") not in _SKIP_MEETING_TYPES
    ]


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

def load_prior_week(root: Path) -> Optional[dict]:
    """Return last week's slide JSON, or None if not present."""
    p = root / "exec_slides" / "outputs" / "prior_week_slide.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# ---------------------------------------------------------------------------
# Top-level bundle assembler
# ---------------------------------------------------------------------------

def assemble_bundle(root: Path, as_of: date, releases: list[str]) -> dict:
    """Assemble the full 9-source analyst bundle for exec slide synthesis."""
    db_path = str(root / "shared" / "db" / "reporting.db")
    db = open_db(db_path)
    db.row_factory = sqlite3.Row

    days = biz_days(as_of, 5)
    week_start = min(days)
    week_end = max(days)

    mapping_cfg = load_release_mapping_config(str(root))

    # Resolve fix versions for each release
    release_fix_versions = {}
    for rel in releases:
        fv = _resolve_fix_version(rel, mapping_cfg)
        if fv:
            release_fix_versions[rel] = fv

    feature_activity_all = query_feature_activity(db, days, releases)
    qualification_all = query_qualification(db, days, releases)
    release_pressure_all = query_release_pressure(root, releases)
    defects_all = query_defects(db, days, releases, mapping_cfg)
    fix_versions_tracked = [fv for fv in release_fix_versions.values() if fv]
    raids_all = query_raids_crs(db, days, fix_versions_tracked)
    jira_features_all = query_jira_features(db, days, releases, mapping_cfg)
    meetings_all = query_meeting_minutes(db, as_of)
    scope_churn_all = query_scope_churn(root, releases, mapping_cfg)
    restructuring = query_release_restructuring(root, days)
    prior_week = load_prior_week(root)

    release_contexts = {}
    for rel in releases:
        qual = next((q for q in qualification_all if q["release"] == rel), None)
        pressure = next((p for p in release_pressure_all if p["release"] == rel), None)
        defects = next((d for d in defects_all if d["release"] == rel), None)
        jira_features = next((f for f in jira_features_all if f["release"] == rel), None)
        release_contexts[rel] = {
            "fix_version": release_fix_versions.get(rel),
            "jira_features": jira_features,
            "feature_activity": [a for a in feature_activity_all if a.get("release") == rel],
            "qualification": qual,
            "release_pressure": pressure,
            "defects": defects,
            "raids_crs": raids_all,
            "meeting_minutes": meetings_all,
            "scope_churn": [s for s in scope_churn_all if s.get("release") == rel],
        }

    db.close()
    return {
        "as_of": as_of.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "biz_days": [d.isoformat() for d in days],
        "headline_context": {
            "jira_features": jira_features_all,
            "feature_activity": feature_activity_all,
            "qualification": qualification_all,
            "release_pressure": release_pressure_all,
            "defects": defects_all,
            "raids_crs": raids_all,
            "meeting_minutes": meetings_all,
            "scope_churn": scope_churn_all,
            "release_restructuring": restructuring,
            "prior_week": prior_week,
        },
        "release_contexts": release_contexts,
    }
