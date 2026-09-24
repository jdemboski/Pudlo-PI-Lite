import argparse
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional


def load_config(root: Path) -> dict:
    cfg_path = root / "hot_topics" / "config" / "hot_topics_config.json"
    with open(cfg_path) as f:
        return json.load(f)


def _db_path(root: Path, cfg: dict) -> Path:
    return root / cfg.get("db_path", "shared/db/reporting.db")


def _current_week(window_days: int = 7) -> tuple[date, date]:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=window_days - 1)


def _active_releases(conn: sqlite3.Connection, section_map: dict,
                     jira_map: dict) -> list[dict]:
    rows = conn.execute("""
        SELECT DISTINCT release
        FROM ss_ipp_row_current
        WHERE status NOT IN ('Complete', 'Not Applicable')
          AND release IS NOT NULL AND release != ''
        ORDER BY release
    """).fetchall()
    result = []
    for (rel,) in rows:
        if rel not in section_map:
            continue
        result.append({
            "name": rel,
            "section": section_map[rel],
            "ss_release": rel,
            "jira_fix_version": jira_map.get(rel, ""),
            "signal_counts": _signal_counts(conn, rel, jira_map.get(rel, "")),
        })
    return result


def _signal_counts(conn: sqlite3.Connection, ss_release: str,
                   jira_fix_version: str) -> dict:
    ss_in_progress = conn.execute(
        "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release=? AND status='In Progress'",
        [ss_release]
    ).fetchone()[0]
    ss_at_risk = conn.execute(
        "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release=? AND status='At Risk'",
        [ss_release]
    ).fetchone()[0]
    jira_done = jira_in_progress = 0
    if jira_fix_version:
        jira_done = conn.execute(
            "SELECT COUNT(*) FROM issue_fix_version WHERE fix_version_name=? AND status_class='done'",
            [jira_fix_version]
        ).fetchone()[0]
        jira_in_progress = conn.execute(
            "SELECT COUNT(*) FROM issue_fix_version WHERE fix_version_name=? AND status_class IN ('active','backlog')",
            [jira_fix_version]
        ).fetchone()[0]
    return {
        "ss_tasks_in_progress": ss_in_progress,
        "ss_tasks_at_risk": ss_at_risk,
        "jira_features_done": jira_done,
        "jira_features_in_progress": jira_in_progress,
    }


def _meeting_sessions(conn: sqlite3.Connection,
                      week_start: date, week_end: date) -> list[dict]:
    rows = conn.execute(
        """SELECT id, session_title, session_date
           FROM meeting_session
           WHERE session_date >= ? AND session_date <= ?
           ORDER BY session_date""",
        [week_start.isoformat(), week_end.isoformat()]
    ).fetchall()
    return [{"session_id": r[0], "title": r[1], "date": r[2]} for r in rows]


def _load_prior_issue(outputs_dir: Path) -> Optional[dict]:
    if not outputs_dir.exists():
        return None
    pattern = re.compile(r"hot_topics_(\d{4}-\d{2}-\d{2})\.html$")
    candidates = sorted(
        [p for p in outputs_dir.glob("hot_topics_*.html") if pattern.match(p.name)],
        key=lambda p: p.name,
        reverse=True
    )
    if not candidates:
        return None
    p = candidates[0]
    m = pattern.match(p.name)
    raw_html = p.read_text(encoding="utf-8")
    plain = re.sub(r'<[^>]+>', ' ', raw_html)
    plain = re.sub(r'\s+', ' ', plain).strip()
    return {"date": m.group(1), "items_plain_text": plain[:8000]}


def build_bootstrap(root: Path,
                    week_start: Optional[date] = None,
                    week_end: Optional[date] = None) -> dict:
    cfg = load_config(root)
    db = _db_path(root, cfg)
    outputs_dir = root / cfg["outputs_dir"]
    section_map: dict = cfg.get("release_section_map", {})
    jira_map: dict = cfg.get("jira_fix_version_map", {})
    window_days: int = cfg.get("week_window_days", 7)

    if week_start is None or week_end is None:
        week_start, week_end = _current_week(window_days)

    with sqlite3.connect(str(db)) as conn:
        active = _active_releases(conn, section_map, jira_map)
        sessions = _meeting_sessions(conn, week_start, week_end)

    prior = _load_prior_issue(outputs_dir)
    ctx: dict = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "week_window": {"start": week_start.isoformat(), "end": week_end.isoformat()},
        "active_releases": active,
        "meeting_sessions_this_week": sessions,
        "prior_issue_available": prior is not None,
    }
    if prior:
        ctx["prior_issue"] = prior
    return ctx


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        ctx = build_bootstrap(root)
    except Exception as exc:
        print(f"[assemble] FATAL: {exc}")
        return 1
    cfg = load_config(root)
    out = root / cfg["outputs_dir"] / "hot_topics_context.json"
    out.write_text(json.dumps(ctx, indent=2), encoding="utf-8")
    print(f"[assemble] Bootstrap written -> {out}")
    n = len(ctx["active_releases"])
    m = len(ctx["meeting_sessions_this_week"])
    print(f"[assemble] {n} active releases, {m} meeting sessions this week")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
