"""program_ops_signals.py — Signal assembly for Program Operations briefing.

Builds per-release and program-level digests from JIRA DB tables and
Smartsheet CSVs. The narration_context field is safe for Claude — it
never contains hygiene, alignment gap, delta_pct, or significant_gap.
"""

import csv
import json
import os
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

# ── Lineage state ─────────────────────────────────────────────────────────────

def _lineage_state(jira_done_pct: float) -> str:
    """Classify RAID/defect lineage coherence relative to release completion."""
    if jira_done_pct >= 90.0:
        return "confirm_if_blocking"
    if jira_done_pct >= 50.0:
        return "context"
    return "active_risk"


# ── CSV helper ────────────────────────────────────────────────────────────────

def _find_latest_ss_csv(ss_consumer_dir: Optional[Path], name: str) -> Optional[Path]:
    """Return most-recently-modified {name}_*.csv, or None if not found."""
    if not ss_consumer_dir or not ss_consumer_dir.is_dir():
        return None
    matches = list(ss_consumer_dir.glob(f"{name}_*.csv"))
    if not matches:
        return None
    return max(matches, key=os.path.getmtime)


# ── Jira done pct helper ──────────────────────────────────────────────────────

def _get_jira_done_pct(conn: sqlite3.Connection, release_name: str) -> float:
    try:
        row = conn.execute(
            "SELECT jira_done_pct FROM cross_source_qualification "
            "WHERE jira_fix_version = ? ORDER BY run_ts DESC LIMIT 1",
            (release_name,),
        ).fetchone()
        return float(row["jira_done_pct"]) if row and row["jira_done_pct"] is not None else 0.0
    except Exception:
        return 0.0


def _get_velocity(conn: sqlite3.Connection, release_name: str) -> str:
    try:
        row = conn.execute(
            "SELECT velocity_signal FROM cross_source_qualification "
            "WHERE jira_fix_version = ? ORDER BY run_ts DESC LIMIT 1",
            (release_name,),
        ).fetchone()
        if row and row[0]:
            return row[0]
    except Exception:
        pass
    return "→"


# ── RAID / CR signals ─────────────────────────────────────────────────────────

def _get_raid_cr_signals(
    conn: sqlite3.Connection,
    release_name: str,
    window_days: int,
    stale_p1_days: int,
) -> list:
    done_pct = _get_jira_done_pct(conn, release_name)
    try:
        rows = conn.execute(
            """
            SELECT
                ic.issue_key, ic.summary, ic.status, ic.priority,
                ic.assignee, ic.route_bucket, ic.type,
                CAST(JULIANDAY('now') - JULIANDAY(ic.updated_at) AS INTEGER) AS days_stale,
                chd.rationale, chd.action_items_json, chd.decision
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            LEFT JOIN (
                SELECT issue_key, rationale, action_items_json, decision
                FROM ccb_human_decision
                GROUP BY issue_key
                HAVING decided_at_utc = MAX(decided_at_utc)
            ) chd ON ic.issue_key = chd.issue_key
            WHERE ifv.fix_version_name = ?
              AND ic.type IN ('RAID', 'CR')
              AND ic.status NOT IN ('Done','Closed','Resolved','Won''t Fix')
              AND (
                  ic.priority IN ('P1','P2','Critical','High')
                  OR ic.route_bucket = 'ESCALATE_TO_CCB'
              )
            ORDER BY
                CASE ic.priority
                    WHEN 'P1' THEN 1 WHEN 'Critical' THEN 1
                    WHEN 'P2' THEN 2 WHEN 'High' THEN 2
                    ELSE 3 END,
                days_stale DESC
            """,
            (release_name,),
        ).fetchall()
    except Exception:
        return []

    signals = []
    for r in rows:
        r = dict(r)
        ls = _lineage_state(done_pct)
        severity = "high" if r["priority"] in ("P1", "Critical") else "medium"
        if ls == "confirm_if_blocking":
            severity = "medium"

        headline = (
            f"{r['issue_key']}: {r['summary'][:80]}"
            f" ({r['priority']}, {r['assignee'] or 'Unassigned'})"
        )
        body = f"Status: {r['status']}."
        if r.get("rationale"):
            body += f" Board: {r['rationale'][:120]}"
        if ls == "confirm_if_blocking":
            body += f" Release {done_pct:.0f}% complete — verify if still blocking."

        signals.append({
            "signal_key": f"raid_cr_{r['issue_key']}",
            "signal_type": "raid" if r["type"] == "RAID" else "cr",
            "issue_key": r["issue_key"],
            "headline": headline,
            "body": body,
            "severity": severity,
            "lineage_state": ls,
            "details": {
                "issue_key": r["issue_key"],
                "summary": r["summary"],
                "status": r["status"],
                "priority": r["priority"],
                "assignee": r["assignee"],
                "days_stale": r["days_stale"],
                "rationale": r.get("rationale"),
                "decision": r.get("decision"),
                "action_items": json.loads(r["action_items_json"] or "[]"),
            },
        })
    return signals


# ── Defect signals ────────────────────────────────────────────────────────────

def _get_defect_signals(
    conn: sqlite3.Connection,
    release_name: str,
    stale_p1_days: int,
    stale_defect_days: int,
) -> list:
    done_pct = _get_jira_done_pct(conn, release_name)
    try:
        rows = conn.execute(
            """
            SELECT
                ic.issue_key, ic.summary, ic.status, ic.priority,
                ic.assignee, ic.route_bucket,
                CAST(JULIANDAY('now') - JULIANDAY(ic.updated_at) AS INTEGER) AS days_stale
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            WHERE ifv.fix_version_name = ?
              AND ic.type = 'Bug'
              AND ic.status NOT IN ('Done','Closed','Resolved','Won''t Fix')
            ORDER BY
                CASE ic.priority
                    WHEN 'P1' THEN 1 WHEN 'Critical' THEN 1
                    WHEN 'P2' THEN 2 WHEN 'High' THEN 2
                    ELSE 3 END,
                days_stale DESC
            """,
            (release_name,),
        ).fetchall()
    except Exception:
        return []

    bugs = [dict(r) for r in rows]
    signals = []
    seen_keys = set()

    # defect_phase_blocker: bugs in SIT or UAT route_bucket
    for b in bugs:
        if b["route_bucket"] in ("SIT", "UAT"):
            signals.append({
                "signal_key": f"defect_phase_blocker_{b['issue_key']}",
                "signal_type": "defect_phase_blocker",
                "headline": (
                    f"{b['issue_key']}: {b['summary'][:70]} — blocking {b['route_bucket']} exit"
                    f" ({b['days_stale']}d stale)"
                ),
                "body": f"Assigned: {b['assignee'] or 'Unassigned'}. Priority: {b['priority']}.",
                "severity": "high",
                "lineage_state": None,
                "details": b,
            })
            # Note: NOT added to seen_keys — a phase-blocker can also be p1_stale

    # defect_p1_stale: P1/Critical open beyond stale_p1_days
    for b in bugs:
        if b["issue_key"] in seen_keys:
            continue
        if b["priority"] in ("P1", "Critical") and b["days_stale"] >= stale_p1_days:
            ls = _lineage_state(done_pct)
            signals.append({
                "signal_key": f"defect_p1_stale_{b['issue_key']}",
                "signal_type": "defect_p1_stale",
                "headline": (
                    f"{b['issue_key']}: {b['summary'][:70]} — open {b['days_stale']}d"
                    f" ({b['assignee'] or 'Unassigned'})"
                ),
                "body": (
                    f"P1 defect stale beyond {stale_p1_days}-day threshold."
                    + (" Verify still blocking — release well advanced." if ls == "confirm_if_blocking" else "")
                ),
                "severity": "high" if ls != "confirm_if_blocking" else "medium",
                "lineage_state": ls,
                "details": b,
            })
            seen_keys.add(b["issue_key"])

    # defect_lineage_stale: P1/P2 open but release >= 85% complete
    if done_pct >= 85.0:
        for b in bugs:
            if b["issue_key"] in seen_keys:
                continue
            if b["priority"] in ("P1", "P2", "Critical", "High"):
                signals.append({
                    "signal_key": f"defect_lineage_stale_{b['issue_key']}",
                    "signal_type": "defect_lineage_stale",
                    "headline": (
                        f"Confirm {b['issue_key']} still blocking — {done_pct:.0f}% complete"
                    ),
                    "body": f"{b['summary'][:80]}. {b['priority']}, {b['assignee'] or 'Unassigned'}.",
                    "severity": "medium",
                    "lineage_state": "confirm_if_blocking",
                    "details": b,
                })
                seen_keys.add(b["issue_key"])

    # defect_concentration: one owner with >= 2 P1/P2 bugs
    owner_counts = Counter(
        b["assignee"] for b in bugs
        if b["assignee"] and b["priority"] in ("P1", "P2", "Critical", "High")
    )
    for owner, count in owner_counts.items():
        if count >= 2:
            signals.append({
                "signal_key": f"defect_concentration_{owner.replace(' ','_')}",
                "signal_type": "defect_concentration",
                "headline": f"{owner} owns {count} P1/P2 bugs in {release_name} — risk amplifier",
                "body": "Single-owner concentration on critical defects increases delivery risk.",
                "severity": "medium",
                "lineage_state": None,
                "details": {"owner": owner, "count": count},
            })

    # defect_trend_rising: bugs_open up > 20% vs prior snapshot
    try:
        trend_rows = conn.execute(
            "SELECT bugs_open FROM cs_jira_release_pressure "
            "WHERE ipp_release = ? ORDER BY run_ts DESC LIMIT 2",
            (release_name,),
        ).fetchall()
        if len(trend_rows) == 2:
            current, prior = int(trend_rows[0][0] or 0), int(trend_rows[1][0] or 0)
            if prior > 0 and (current - prior) / prior > 0.20:
                delta = current - prior
                signals.append({
                    "signal_key": f"defect_trend_rising_{release_name}",
                    "signal_type": "defect_trend_rising",
                    "headline": f"Defect count rising in {release_name}: {prior} → {current} (+{delta})",
                    "body": "Defect discovery outpacing resolution — investigate test coverage.",
                    "severity": "medium",
                    "lineage_state": None,
                    "details": {"current": current, "prior": prior, "delta": delta},
                })
    except Exception:
        pass

    return signals


# ── Milestone signals (from IPP CSVs) ─────────────────────────────────────────

def _get_milestone_signals(
    ss_consumer_dir: Optional[Path],
    release_name: str,
    window_days: int,
) -> list:
    signals = []
    today = date.today()
    cutoff = today + timedelta(days=window_days)

    ms_path = _find_latest_ss_csv(ss_consumer_dir, "ss_ipp_milestone_status")
    if ms_path:
        try:
            with open(ms_path, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    rel = (row.get("release") or "").strip()
                    if rel != release_name:
                        continue
                    if (row.get("milestone_status") or "") == "Complete":
                        continue
                    end_str = (row.get("end_date") or "").strip()
                    if not end_str:
                        continue
                    try:
                        end_dt = date.fromisoformat(end_str)
                    except ValueError:
                        continue
                    if end_dt > cutoff:
                        continue
                    overdue = end_dt < today
                    days_diff = abs((end_dt - today).days)
                    label = "OVERDUE" if overdue else f"T-{days_diff}d"
                    activity = (row.get("milestone_activity") or "Milestone")[:60]
                    signals.append({
                        "signal_key": f"milestone_{label}_{activity[:20].replace(' ','_')}",
                        "signal_type": "milestone_overdue" if overdue else "milestone_near",
                        "headline": f"{activity} — {end_str} ({row.get('team_responsible','?')})",
                        "body": f"Status: {row.get('milestone_status','?')}. Overdue children: {row.get('child_overdue_count','0')}.",
                        "severity": "high" if overdue else ("high" if days_diff <= 3 else "medium"),
                        "lineage_state": None,
                        "details": dict(row),
                    })
        except Exception:
            pass

    return signals


# ── Feature delivery summary ───────────────────────────────────────────────────

def _get_feature_summary(conn: sqlite3.Connection, release_name: str) -> dict:
    try:
        row = conn.execute(
            "SELECT features_total, features_done, features_done_pct "
            "FROM cs_jira_release_pressure WHERE ipp_release = ? "
            "ORDER BY run_ts DESC LIMIT 1",
            (release_name,),
        ).fetchone()
        if row:
            return {
                "features_total": int(row[0] or 0),
                "features_done": int(row[1] or 0),
                "features_done_pct": float(row[2] or 0),
            }
    except Exception:
        pass
    return {"features_total": 0, "features_done": 0, "features_done_pct": 0.0}


def _get_in_flight_features(conn: sqlite3.Connection, release_name: str) -> list:
    try:
        rows = conn.execute(
            """
            SELECT ic.issue_key, ic.summary, ic.assignee, ic.priority, ic.status
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            WHERE ifv.fix_version_name = ?
              AND ic.type = 'Feature'
              AND ic.status NOT IN ('Done','Closed','Resolved')
            ORDER BY
                CASE ic.priority
                    WHEN 'P1' THEN 1 WHEN 'Critical' THEN 1
                    WHEN 'P2' THEN 2 WHEN 'High' THEN 2
                    ELSE 3 END
            LIMIT 5
            """,
            (release_name,),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# ── Context builder (never includes hygiene terms) ────────────────────────────

_FORBIDDEN = ["hygiene", "alignment gap", "delta_pct", "significant_gap"]


def _build_narration_context(
    release_name: str,
    jira_done_pct: float,
    velocity: str,
    signals: list,
    feature_summary: dict,
    in_flight: list,
) -> str:
    lines = [
        f"Release: {release_name}",
        f"Completion: {jira_done_pct:.0f}% ({velocity})",
        f"Features: {feature_summary['features_done']}/{feature_summary['features_total']} done",
    ]
    if in_flight:
        lines.append("In-flight features (top 5 by priority):")
        for f in in_flight:
            lines.append(f"  - {f['issue_key']}: {f['summary'][:80]} [{f['status']}, {f['assignee'] or 'Unassigned'}]")

    if signals:
        lines.append("\nDelivery signals:")
        for s in signals:
            lines.append(f"  [{s['signal_type'].upper()}] {s['headline']}")
            if s.get("body"):
                lines.append(f"    {s['body']}")

    ctx = "\n".join(lines)
    # Safety check — strip any forbidden terms (should never appear, but guard)
    for term in _FORBIDDEN:
        ctx = ctx.replace(term, "")
    return ctx


# ── Public: per-release digest ────────────────────────────────────────────────

def assemble_release_digest(
    conn: sqlite3.Connection,
    release_name: str,
    config: dict,
    ss_consumer_dir: Optional[Path],
) -> dict:
    window = config.get("hot_topic_window_days", 10)
    stale_p1 = config.get("stale_p1_days", 7)
    stale_def = config.get("stale_defect_days", 14)

    jira_done_pct = _get_jira_done_pct(conn, release_name)
    velocity = _get_velocity(conn, release_name)
    feature_summary = _get_feature_summary(conn, release_name)
    in_flight = _get_in_flight_features(conn, release_name)

    raid_cr = _get_raid_cr_signals(conn, release_name, window, stale_p1)
    defects = _get_defect_signals(conn, release_name, stale_p1, stale_def)
    milestones = _get_milestone_signals(ss_consumer_dir, release_name, window)

    signals = raid_cr + defects + milestones
    # Order: high severity first, then medium
    signals.sort(key=lambda s: 0 if s["severity"] == "high" else 1)

    narration_context = _build_narration_context(
        release_name, jira_done_pct, velocity, signals, feature_summary, in_flight
    )

    # Derive health colour
    p1_bugs = sum(1 for d in defects if d["signal_type"] in ("defect_p1_stale", "defect_phase_blocker"))
    high_raids = sum(1 for r in raid_cr if r["lineage_state"] == "active_risk")
    health = "Green"
    if jira_done_pct < 50 or high_raids > 0:
        health = "Red"
    elif jira_done_pct < 80 or p1_bugs > 0:
        health = "Amber"

    return {
        "release": release_name,
        "jira_done_pct": jira_done_pct,
        "velocity_arrow": velocity,
        "health": health,
        "signals": signals,
        "narration_context": narration_context,
        "kpi": {
            "features_total": feature_summary["features_total"],
            "features_done": feature_summary["features_done"],
            "bugs_p1_open": sum(1 for b in defects if "p1_stale" in b["signal_type"] or "phase_blocker" in b["signal_type"]),
            "raid_open": len(raid_cr),
        },
    }


# ── Public: program-level digest ──────────────────────────────────────────────

def assemble_program_digest(
    conn: sqlite3.Connection,
    config: dict,
    ss_consumer_dir: Optional[Path],
) -> dict:
    scope = config.get("scope_releases", [])
    releases = []
    all_signals = []

    for release_name in scope:
        d = assemble_release_digest(conn, release_name, config, ss_consumer_dir)
        releases.append(d)
        all_signals.extend(d["signals"])

    # De-duplicate signals by key
    seen = set()
    unique_signals = []
    for s in all_signals:
        if s["signal_key"] not in seen:
            unique_signals.append(s)
            seen.add(s["signal_key"])
    unique_signals.sort(key=lambda s: 0 if s["severity"] == "high" else 1)

    # Open actions count
    open_actions = 0
    try:
        row = conn.execute(
            "SELECT COUNT(DISTINCT ai.id) FROM meeting_action_item ai "
            "JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id "
            "JOIN meeting_session ms ON ms.id = mais.session_id "
            "WHERE ms.meeting_type = 'Program Operations' AND ai.status != 'done'"
        ).fetchone()
        open_actions = int(row[0] or 0)
    except Exception:
        pass

    # Cross-release KPI totals
    features_in_flight = sum(
        max(0, d["kpi"]["features_total"] - d["kpi"]["features_done"]) for d in releases
    )

    ctx_parts = []
    for d in releases:
        ctx_parts.append(d["narration_context"])
    program_context = "\n\n---\n\n".join(ctx_parts)
    for term in _FORBIDDEN:
        program_context = program_context.replace(term, "")

    return {
        "releases": releases,
        "signals": unique_signals,
        "narration_context": program_context,
        "kpi": {
            "features_in_flight": features_in_flight,
            "open_actions": open_actions,
        },
    }
