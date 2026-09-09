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


def _extract_product_group(components_raw: str | None) -> str:
    if not components_raw:
        return "Unknown"
    try:
        comps = json.loads(components_raw)
        if isinstance(comps, list) and comps:
            return str(comps[0])
        return str(comps)
    except (json.JSONDecodeError, TypeError):
        return str(components_raw).split(",")[0].strip() or "Unknown"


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
            json_extract(ic.extras_json, '$."jira_field::Component/s"') AS components_raw,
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
