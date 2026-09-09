from __future__ import annotations
import json
import sqlite3
from datetime import date, datetime, timedelta
from collections import Counter

_CRITICAL_PRIORITIES = {"critical", "blocker", "highest"}
_OPEN_CLASSES = {"active", "backlog"}


def _normalize_phase(raw: str | None) -> str:
    if not raw:
        return "Unknown"
    r = raw.upper()
    if "PROD" in r:
        return "Prod"
    if "UAT" in r:
        return "UAT"
    if "SIT" in r:
        return "SIT"
    return "Unknown"


def _extract_product_group(raw: str | None) -> str:
    if not raw:
        return "Unknown"
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return str(obj.get("value", "Unknown"))
        if isinstance(obj, list) and obj:
            first = obj[0]
            return str(first.get("value", "Unknown")) if isinstance(first, dict) else str(first)
        return str(obj)
    except (json.JSONDecodeError, TypeError):
        return str(raw).split(",")[0].strip() or "Unknown"


def _to_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        return None


def get_release_defects(
    db: sqlite3.Connection, release: str, include_closed: bool = True
) -> list[dict]:
    rows = db.execute("""
        SELECT
            ic.issue_key,
            ic.priority,
            ic.status,
            ifv.status_class,
            ic.summary,
            ic.assignee,
            ic.resolved_at,
            ifv.is_multi_release,
            json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
            json_extract(ic.extras_json, '$."jira_field::Product Group"') AS components_raw,
            MIN(ih.valid_from_utc) AS first_seen_utc
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key
            AND ifv.client = ic.client
            AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        LEFT JOIN issue_history ih
            ON ih.issue_key = ic.issue_key
            AND ih.client = ic.client
            AND ih.account = ic.account
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'defect'
          AND ic.client = 'SW' AND ic.account = 'BIOS'
        GROUP BY ic.issue_key
        ORDER BY
            CASE WHEN LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest') THEN 0 ELSE 1 END,
            CASE ifv.status_class WHEN 'active' THEN 0 WHEN 'backlog' THEN 1 ELSE 2 END
    """, (release,)).fetchall()

    today = date.today()
    result = []
    for row in rows:
        d = dict(row)
        d["phase"] = _normalize_phase(d.pop("environment", None))
        d["product_group"] = _extract_product_group(d.pop("components_raw", None))
        d["is_multi_release"] = bool(d.get("is_multi_release"))
        first_seen = _to_date(d.get("first_seen_utc"))
        d["age_days"] = (today - first_seen).days if first_seen else 0
        d["is_new"] = d["age_days"] <= 7 if first_seen else False
        d["is_linked_to_feature"] = False
        d["blocking_feature_keys"] = []
        if not include_closed and d["status_class"] not in _OPEN_CLASSES:
            continue
        result.append(d)
    return result


def get_defect_distributions(defects: list[dict]) -> dict:
    total = len(defects)
    if total == 0:
        return {"by_priority": [], "by_phase": [], "by_product_group": [], "by_status_class": []}

    def to_dist(counter: Counter) -> list[dict]:
        return [
            {"label": label, "count": count, "pct": round(count / total * 100, 1)}
            for label, count in counter.most_common()
        ]

    return {
        "by_priority": to_dist(Counter(d["priority"] or "Unknown" for d in defects)),
        "by_phase": to_dist(Counter(d["phase"] for d in defects)),
        "by_product_group": to_dist(Counter(d["product_group"] for d in defects)),
        "by_status_class": to_dist(Counter(d["status_class"] or "Unknown" for d in defects)),
    }


def get_extended_summary(defects: list[dict]) -> dict:
    open_defects = [d for d in defects if d["status_class"] in _OPEN_CLASSES]
    critical_open = [
        d for d in open_defects
        if (d.get("priority") or "").lower() in _CRITICAL_PRIORITIES
    ]
    by_phase: dict[str, int] = {"UAT": 0, "SIT": 0, "Prod": 0, "Unknown": 0}
    for d in open_defects:
        by_phase[d["phase"]] = by_phase.get(d["phase"], 0) + 1

    new_defects = [d for d in open_defects if d["is_new"]]

    oldest_key: str | None = None
    oldest_age = 0
    for d in critical_open:
        if d["age_days"] > oldest_age:
            oldest_age = d["age_days"]
            oldest_key = d["issue_key"]

    return {
        "total": len(defects),
        "open": len(open_defects),
        "critical_open": len(critical_open),
        "by_phase": by_phase,
        "new_7d": len(new_defects),
        "oldest_critical_key": oldest_key,
        "oldest_critical_age_days": oldest_age,
        "multi_release": sum(1 for d in defects if d["is_multi_release"]),
    }


def get_defect_timeline(defects: list[dict], days: int = 90) -> list[dict]:
    today = date.today()
    start = today - timedelta(days=days - 1)

    new_by_date: dict[date, int] = {}
    closed_by_date: dict[date, int] = {}

    for d in defects:
        created = _to_date(d.get("first_seen_utc"))
        if created and created >= start:
            new_by_date[created] = new_by_date.get(created, 0) + 1
        resolved = _to_date(d.get("resolved_at"))
        if resolved and resolved >= start:
            closed_by_date[resolved] = closed_by_date.get(resolved, 0) + 1

    # Seed running total with defects opened before window that are still open
    running_open = sum(
        1 for d in defects
        if (_to_date(d.get("first_seen_utc")) or date.min) < start
        and d["status_class"] in _OPEN_CLASSES
    )

    timeline = []
    current = start
    while current <= today:
        new_today = new_by_date.get(current, 0)
        closed_today = closed_by_date.get(current, 0)
        running_open = max(0, running_open + new_today - closed_today)
        timeline.append({
            "date": current.isoformat(),
            "new_count": new_today,
            "closed_count": closed_today,
            "reopened_count": 0,
            "open_total": running_open,
        })
        current += timedelta(days=1)
    return timeline


def get_defect_forecast(timeline: list[dict]) -> dict:
    _empty = {"projected_close_date": None, "projected_zero_days": None,
               "confidence": "low", "slope": 0.0}
    if len(timeline) < 7:
        return _empty

    recent = timeline[-30:]
    n = len(recent)
    xs = list(range(n))
    ys = [p["open_total"] for p in recent]

    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return _empty

    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    intercept = mean_y - slope * mean_x

    if slope >= 0:
        return {**_empty, "slope": round(slope, 3)}

    days_from_end = int(-intercept / slope) - (n - 1)
    if days_from_end <= 0 or days_from_end > 365:
        return {**_empty, "slope": round(slope, 3)}

    projected = date.today() + timedelta(days=days_from_end)

    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    r2 = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0
    confidence = "high" if r2 > 0.8 else "medium" if r2 > 0.5 else "low"

    return {
        "projected_close_date": projected.isoformat(),
        "projected_zero_days": days_from_end,
        "confidence": confidence,
        "slope": round(slope, 3),
    }


def get_defect_density(db: sqlite3.Connection, release: str) -> dict:
    open_count = db.execute("""
        SELECT COUNT(DISTINCT ic.issue_key)
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key AND ifv.client = ic.client AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'defect'
          AND ifv.status_class IN ('active','backlog')
          AND ic.client = 'SW' AND ic.account = 'BIOS'
    """, (release,)).fetchone()[0]

    feature_count = db.execute("""
        SELECT COUNT(DISTINCT ic.issue_key)
        FROM issue_current ic
        JOIN issue_fix_version ifv
            ON ifv.issue_key = ic.issue_key AND ifv.client = ic.client AND ifv.account = ic.account
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        WHERE rm.ipp_release = ?
          AND ifv.route_bucket = 'feature'
          AND ifv.status_class IN ('active','backlog')
          AND ic.client = 'SW' AND ic.account = 'BIOS'
    """, (release,)).fetchone()[0]

    ratio = round(open_count / feature_count, 2) if feature_count > 0 else 0.0
    signal = "high" if ratio > 1.0 else "medium" if ratio >= 0.5 else "low"
    return {"open_defects": open_count, "active_features": feature_count,
            "density_ratio": ratio, "signal": signal}


def get_feature_impact(db: sqlite3.Connection, defects: list[dict]) -> list[dict]:
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "issue_link" not in tables:
        return []

    open_keys = [d["issue_key"] for d in defects if d["status_class"] in _OPEN_CLASSES]
    if not open_keys:
        return []

    ph = ",".join("?" * len(open_keys))
    try:
        rows = db.execute(f"""
            SELECT il.target_issue_key_hint AS feature_key,
                   COALESCE(ic.summary, il.target_issue_key_hint) AS feature_summary,
                   COUNT(DISTINCT il.issue_key) AS blocking_defect_count,
                   MAX(CASE WHEN LOWER(COALESCE(src.priority,'')) IN ('critical','blocker','highest')
                            THEN 'Critical'
                            WHEN LOWER(COALESCE(src.priority,'')) = 'high' THEN 'High'
                            ELSE 'Medium' END) AS highest_priority
            FROM issue_link il
            LEFT JOIN issue_current ic
                ON ic.issue_key = il.target_issue_key_hint
                AND ic.client = 'SW' AND ic.account = 'BIOS'
            LEFT JOIN issue_current src
                ON src.issue_key = il.issue_key
                AND src.client = 'SW' AND src.account = 'BIOS'
            WHERE il.issue_key IN ({ph})
              AND il.link_type = 'Blocks'
              AND il.link_direction = 'outward'
              AND il.target_issue_key_hint IS NOT NULL
              AND il.target_issue_key_hint != ''
              AND il.client = 'SW' AND il.account = 'BIOS'
            GROUP BY il.target_issue_key_hint
            ORDER BY blocking_defect_count DESC
            LIMIT 10
        """, open_keys).fetchall()
    except Exception:
        return []

    return [dict(r) for r in rows]
