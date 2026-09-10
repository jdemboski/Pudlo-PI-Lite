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
_OPEN_STATUSES = {"open", "in progress", "in-progress", "active", "not started"}
_CRITICAL_PRIORITIES = {"p1", "p2", "critical", "blocker", "highest"}
_RAID_FRESH_DAYS = 10  # RAIDs unchanged longer than this are background, not signal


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
# Source 4: Defect analytics (DB query with WoW velocity)
# ---------------------------------------------------------------------------

def query_defects(
    db: sqlite3.Connection, days: list[date], releases: list[str]
) -> list[dict]:
    """Return per-release defect counts with week-over-week velocity."""
    results = []
    for release in releases:
        try:
            all_rows = db.execute(
                """
                SELECT priority, status, category, created_date, resolved_date, release
                FROM defect
                WHERE release = ?
                """,
                (release,),
            ).fetchall()
        except sqlite3.OperationalError:
            # defect table may not exist; skip gracefully
            continue

        window_start = min(days)
        current_open = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and (r["status"] or "").lower() in _OPEN_STATUSES
        ]
        new_this_week = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and _biz_day_filter(r["created_date"] or "", days)
        ]
        closed_this_week = [
            r for r in all_rows
            if (r["priority"] or "").lower() in _CRITICAL_PRIORITIES
            and _biz_day_filter(r["resolved_date"] or "", days)
        ]
        # Category breakdown for open criticals
        by_category: dict[str, int] = {}
        for r in current_open:
            cat = (r["category"] or "Uncategorised").strip()
            by_category[cat] = by_category.get(cat, 0) + 1

        results.append({
            "release": release,
            "open_critical_count": len(current_open),
            "new_this_week": len(new_this_week),
            "closed_this_week": len(closed_this_week),
            "net_change": len(new_this_week) - len(closed_this_week),
            "category_breakdown": by_category,
        })
    return results


# ---------------------------------------------------------------------------
# Source 5: Critical RAIDs / CRs (CCB response JSON files, freshness-gated)
# ---------------------------------------------------------------------------

def query_raids_crs(root: Path, days: list[date]) -> list[dict]:
    """Return ESCALATE_TO_CCB items, tagging freshness relative to the biz-day window."""
    responses_dir = root / "JIRA" / "outputs" / "runs"
    if not responses_dir.exists():
        return []
    window_start = min(days)
    fresh_cutoff = window_start - timedelta(days=_RAID_FRESH_DAYS)
    results = []
    for run_dir in sorted(responses_dir.iterdir(), reverse=True)[:3]:
        resp_dir = run_dir / "responses"
        if not resp_dir.exists():
            continue
        for jf in resp_dir.glob("*_record.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if data.get("recommended_posture") != "ESCALATE_TO_CCB":
                continue
            last_activity = data.get("last_activity_date") or data.get("updated_date", "")
            try:
                la_date = date.fromisoformat(last_activity[:10]) if last_activity else None
            except ValueError:
                la_date = None
            is_fresh = la_date is not None and la_date >= fresh_cutoff
            results.append({
                "issue_key": data.get("issue_key", ""),
                "title": data.get("change_intent", data.get("title", "")),
                "blocking_fact": data.get("blocking_fact", ""),
                "recommended_decision": data.get("recommended_decision", ""),
                "cr_owner": data.get("cr_owner", ""),
                "last_activity_date": last_activity[:10] if last_activity else None,
                "is_fresh_this_week": is_fresh,
            })
    # deduplicate by issue_key (keep most recent)
    seen: set[str] = set()
    deduped = []
    for r in results:
        if r["issue_key"] not in seen:
            seen.add(r["issue_key"])
            deduped.append(r)
    return deduped


# ---------------------------------------------------------------------------
# Source 6: Meeting minutes (meeting_session table, last 14 days, non-PMO)
# ---------------------------------------------------------------------------

def query_meeting_minutes(db: sqlite3.Connection, as_of: date) -> list[dict]:
    """Return non-PMO meeting sessions from the last 14 calendar days."""
    cutoff = (as_of - timedelta(days=14)).isoformat()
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

def query_scope_churn(root: Path, releases: list[str]) -> list[dict]:
    """Return scope churn signals: features slipped between fix versions."""
    consumer_dir = root / "cross_source" / "outputs" / "consumer"
    candidates = sorted(
        [f for f in consumer_dir.glob("cs_jira_fix_version_advisory_*.csv") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return []
    results = []
    with open(candidates[0], encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            canonical = row.get("canonical_release", "")
            if canonical not in releases:
                continue
            results.append({
                "release": canonical,
                "issue_key": row.get("issue_key", ""),
                "summary": row.get("summary", ""),
                "churn_type": row.get("churn_type", row.get("advisory_type", "")),
                "slipped_in": row.get("slipped_in", ""),
                "non_canonical_fix_versions": row.get("non_canonical_fix_versions", ""),
            })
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
    defects_all = query_defects(db, days, releases)
    raids_all = query_raids_crs(root, days)
    meetings_all = query_meeting_minutes(db, as_of)
    scope_churn_all = query_scope_churn(root, releases)
    restructuring = query_release_restructuring(root, days)
    prior_week = load_prior_week(root)

    release_contexts = {}
    for rel in releases:
        qual = next((q for q in qualification_all if q["release"] == rel), None)
        pressure = next((p for p in release_pressure_all if p["release"] == rel), None)
        defects = next((d for d in defects_all if d["release"] == rel), None)
        release_contexts[rel] = {
            "fix_version": release_fix_versions.get(rel),
            "feature_activity": [a for a in feature_activity_all if a.get("release") == rel],
            "qualification": qual,
            "release_pressure": pressure,
            "defects": defects,
            "raids_crs": [r for r in raids_all],   # raids are cross-release; filter by title/key in Pass 1
            "meeting_minutes": meetings_all,         # Pass 1 correlates by content
            "scope_churn": [s for s in scope_churn_all if s.get("release") == rel],
        }

    db.close()
    return {
        "as_of": as_of.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "biz_days": [d.isoformat() for d in days],
        "headline_context": {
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
