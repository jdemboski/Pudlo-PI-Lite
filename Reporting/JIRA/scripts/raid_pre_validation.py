"""raid_pre_validation.py — RAID item relevance scorecard for CCB.

Selects active RAID items (Risk, Issue, Decision, Action Item) meeting
P1/P2 priority thresholds and scores them for CCB relevance.

Selection criteria (P1/P2 only):
  RAID: Risk        P1 Critical (any) OR P2 High with score>=20 or Escalate=Yes
  RAID: Issue       P1 Critical (any) OR P2 High with Escalate=Yes
  RAID: Decision    P1/P2, Status in (Review, Assessment),
                    Type in (Deployment, Program, Solution)
  RAID: Action Item P1 Critical only

Verdicts:
  ESCALATE_TO_CCB  High severity; requires direct CCB attention or decision.
  CCB_AWARENESS    Moderate severity; board should be aware.
  MONITOR_ONLY     Lower priority; track but don't present to CCB.
  NOT_SELECTED     Did not meet selection criteria (excluded from output by default).

Usage
-----
    python raid_pre_validation.py --root <JIRA/>
        [--run-dir   <path>]     # write output alongside CCB run artifacts
        [--output-dir <path>]    # override output location
        [--html]                 # also write HTML report
        [--all]                  # include MONITOR_ONLY items in output
"""

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Optional

# Ensure emoji in print() survives Windows cp1252 terminals
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

# ── Path injection ────────────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

# Shared platform library (Reporting/shared/scripts/) — provides get_db_path
_SHARED_SCRIPTS_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "..", "shared", "scripts"))
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)
from shared_lib import get_db_path  # noqa: E402

# ── Status classification ─────────────────────────────────────────────────────
_CLOSED_STATUSES = frozenset({
    "done", "fixed", "closed", "resolved", "abandoned", "rejected",
    "approved",  # Decisions that are already approved are closed for CCB purposes
})

# ── Field decoder ─────────────────────────────────────────────────────────────

def _exfield(extras_json_str: str, key: str) -> str:
    """Extract a human-readable value from extras_json for Jira option fields.

    Jira single-select fields are stored as {"id": "...", "value": "...", "self": "..."}.
    This extracts the human-readable 'value' key, falling back to 'id' or the raw string.
    """
    ex = json.loads(extras_json_str) if extras_json_str else {}
    raw = ex.get(key, "")
    if isinstance(raw, dict):
        return str(raw.get("value", raw.get("id", ""))).strip()
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return str(parsed.get("value", parsed.get("id", ""))).strip()
        except (json.JSONDecodeError, TypeError):
            pass
        return raw.strip()
    return str(raw).strip()


def _exposure_score(extras_json_str: str) -> int:
    ex = json.loads(extras_json_str) if extras_json_str else {}
    raw = ex.get("jira_field::Risk Exposure Score", "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


# ── Date helpers ──────────────────────────────────────────────────────────────

def _days_since(date_str: str) -> Optional[int]:
    if not date_str:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(date_str[:26], fmt[:len(fmt)])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - dt).days
        except ValueError:
            continue
    return None


def _chk(status: str, detail: str) -> dict:
    return {"status": status, "detail": detail}


# ── Selection filter ──────────────────────────────────────────────────────────

def _meets_selection_criteria(
    issue_type: str, priority: str, status: str,
    escalate: str, exposure_score: int, raid_type: str,
) -> bool:
    """Return True if this RAID item meets P1/P2 inclusion criteria."""
    status_l = status.lower()
    if any(cs in status_l for cs in _CLOSED_STATUSES):
        return False

    if issue_type == "RAID: Risk":
        if priority not in ("P1 Critical", "P2 High"):
            return False
        if priority == "P2 High":
            return exposure_score >= 20 or escalate == "Yes"
        return True  # P1 always included

    if issue_type == "RAID: Issue":
        if priority not in ("P1 Critical", "P2 High"):
            return False
        if priority == "P2 High":
            return escalate == "Yes"
        return True  # P1 always included

    if issue_type == "RAID: Decision":
        if priority not in ("P1 Critical", "P2 High"):
            return False
        if status not in ("Review", "Assessment"):
            return False
        return raid_type in ("Deployment", "Program", "Solution")

    if issue_type == "RAID: Action Item":
        return priority == "P1 Critical"

    return False


# ── Scoring ───────────────────────────────────────────────────────────────────

def score_raid_item(conn, client: str, account: str, row: dict) -> dict:
    """Score one RAID item for CCB relevance. Returns a scorecard dict."""
    issue_key   = row["issue_key"]
    issue_type  = row["issue_type"]
    status      = row["status"]
    priority    = row["priority"]
    summary     = (row.get("summary") or "").strip()
    ej          = row.get("extras_json") or ""
    updated_at  = (row.get("updated_at") or "").strip()

    escalate       = _exfield(ej, "jira_field::Escalate")
    impact         = _exfield(ej, "jira_field::Impact")
    raid_type      = _exfield(ej, "jira_field::Type")
    exp_score      = _exposure_score(ej)
    linked_raw     = json.loads(ej).get("Linked issues", "") if ej else ""
    linked_keys    = [k.strip() for k in linked_raw.split(";") if k.strip()]

    # Count active CRs linked to this RAID item
    active_cr_count = 0
    if linked_keys:
        ph = ",".join("?" * len(linked_keys))
        result = conn.execute(
            f"SELECT COUNT(*) FROM issue_current "
            f"WHERE client=? AND account=? AND route_bucket='change' "
            f"AND issue_key IN ({ph}) "
            "AND status NOT IN ('Done','Done / Change Implemented','Implemented',"
            "                   'Rejected','Abandoned')",
            [client, account] + linked_keys,
        ).fetchone()
        active_cr_count = result[0] if result else 0

    days_stale = _days_since(updated_at)

    # ── Individual checks ─────────────────────────────────────────────────────
    checks = {}

    # Priority
    if priority == "P1 Critical":
        checks["priority"] = _chk("pass", "P1 Critical — highest program priority")
    else:
        checks["priority"] = _chk("pass", "P2 High — standard review threshold")

    # Escalation
    if escalate == "Yes":
        checks["escalation"] = _chk("pass", "Escalated — executive attention required")
    elif escalate == "No":
        checks["escalation"] = _chk("info", "Not escalated")
    else:
        checks["escalation"] = _chk("info", "Escalation status not set")

    # Risk exposure score (Risks only)
    if issue_type == "RAID: Risk":
        if exp_score >= 20:
            checks["risk_score"] = _chk("pass", f"Exposure score {exp_score} — high risk")
        elif exp_score >= 15:
            checks["risk_score"] = _chk("warn", f"Exposure score {exp_score} — moderate risk")
        elif exp_score > 0:
            checks["risk_score"] = _chk("info", f"Exposure score {exp_score} — low risk")
        else:
            checks["risk_score"] = _chk("info", "No risk exposure score populated")

    # Impact field
    if impact and impact not in ("", "None"):
        try:
            level = int(impact.split("-")[0])
            if level >= 4:
                checks["impact"] = _chk("pass", f"Impact: {impact} — significant/major")
            else:
                checks["impact"] = _chk("warn", f"Impact: {impact}")
        except ValueError:
            checks["impact"] = _chk("warn", f"Impact: {impact}")
    else:
        checks["impact"] = _chk("info", "Impact field not populated")

    # Active linked CRs
    if active_cr_count >= 2:
        checks["linked_crs"] = _chk("pass", f"{active_cr_count} active CRs linked — direct delivery risk")
    elif active_cr_count == 1:
        checks["linked_crs"] = _chk("pass", "1 active CR linked")
    else:
        checks["linked_crs"] = _chk("info", "No active CRs linked in this field")

    # Recent activity
    if days_stale is None:
        checks["activity"] = _chk("info", "Last update date unavailable")
    elif days_stale <= 14:
        checks["activity"] = _chk("pass", f"Updated {days_stale}d ago — active")
    elif days_stale <= 45:
        checks["activity"] = _chk("warn", f"Updated {days_stale}d ago — may need follow-up")
    else:
        checks["activity"] = _chk("warn", f"Updated {days_stale}d ago — long-standing")

    # Decision type (Decisions only)
    if issue_type == "RAID: Decision":
        if raid_type in ("Deployment", "Program"):
            checks["decision_type"] = _chk("pass", f"Type: {raid_type} — CCB-relevant decision")
        elif raid_type == "Solution":
            checks["decision_type"] = _chk("warn", f"Type: {raid_type} — may need CCB awareness")
        elif raid_type:
            checks["decision_type"] = _chk("info", f"Type: {raid_type}")
        else:
            checks["decision_type"] = _chk("info", "Decision type not set")

    # ── Severity scoring ──────────────────────────────────────────────────────
    severity = 0
    if priority == "P1 Critical":
        severity += 3
    elif priority == "P2 High":
        severity += 1

    if escalate == "Yes":
        severity += 2

    if exp_score >= 20:
        severity += 2
    elif exp_score >= 15:
        severity += 1

    try:
        impact_num = int(impact.split("-")[0]) if impact else 0
        if impact_num >= 5:
            severity += 2
        elif impact_num >= 4:
            severity += 1
    except (ValueError, IndexError):
        pass

    if active_cr_count > 0:
        severity += 1

    # ── Verdict ────────────────────────────────────────────────────────────────
    # ESCALATE: severity ≥ 5, OR P1 + escalated, OR P1 + linked active CR
    if severity >= 5 or (priority == "P1 Critical" and escalate == "Yes"):
        verdict = "ESCALATE_TO_CCB"
    elif severity >= 3:
        verdict = "CCB_AWARENESS"
    else:
        verdict = "MONITOR_ONLY"

    ai_eligible = verdict in ("ESCALATE_TO_CCB", "CCB_AWARENESS")

    return {
        "issue_key":        issue_key,
        "issue_type":       issue_type,
        "summary":          summary[:80],
        "priority":         priority,
        "status":           status,
        "assignee":         (row.get("assignee") or "").strip(),
        "due_date":         (row.get("due_date") or "").strip(),
        "escalate":         escalate,
        "impact":           impact,
        "exposure_score":   exp_score,
        "raid_type":        raid_type,
        "active_cr_count":  active_cr_count,
        "days_stale":       days_stale or 0,
        "severity_score":   severity,
        "verdict":          verdict,
        "ai_eligible":      ai_eligible,
        "checks":           checks,
    }


# ── Main runner ───────────────────────────────────────────────────────────────

def run_raid_pre_validation(
    jira_root: str,
    output_dir: str,
    write_html: bool = False,
    include_monitor: bool = False,
) -> list:
    """Select and score RAID items; write CSV (and optionally HTML). Returns results."""
    import sqlite3

    db_path = get_db_path(jira_root)
    conn = sqlite3.connect(db_path)

    # Load client/account from config
    cfg_path = os.path.join(jira_root, "config", "jira_pipeline_config.json")
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    client  = cfg.get("client",  "default_client")
    account = cfg.get("account", "default_account")
    profile_path = os.path.join(
        jira_root, "config", "profiles", "jira_pipeline_config_sw_bios.json"
    )
    if os.path.isfile(profile_path):
        with open(profile_path, encoding="utf-8") as fh:
            profile = json.load(fh)
        client  = profile.get("client",  client)
        account = profile.get("account", account)

    # Fetch all active RAID items
    all_raid = conn.execute(
        "SELECT issue_key, issue_type, status, priority, summary, extras_json, updated_at, "
        "assignee, due_date "
        "FROM issue_current "
        "WHERE client=? AND account=? AND route_bucket=? "
        "ORDER BY priority, issue_type",
        (client, account, "raid"),
    ).fetchall()

    cols = ("issue_key", "issue_type", "status", "priority", "summary", "extras_json", "updated_at",
            "assignee", "due_date")

    selected = []
    skipped = 0
    for raw in all_raid:
        row = dict(zip(cols, raw))
        ej = row.get("extras_json") or ""
        escalate   = _exfield(ej, "jira_field::Escalate")
        exp_score  = _exposure_score(ej)
        raid_type  = _exfield(ej, "jira_field::Type")

        if not _meets_selection_criteria(
            row["issue_type"], row["priority"], row["status"],
            escalate, exp_score, raid_type,
        ):
            skipped += 1
            continue

        sc = score_raid_item(conn, client, account, row)
        selected.append(sc)

        icon_map = {
            "ESCALATE_TO_CCB": "🔴",
            "CCB_AWARENESS":   "🟡",
            "MONITOR_ONLY":    "⚪",
        }
        icon = icon_map.get(sc["verdict"], "?")
        print(f"  {icon} {sc['issue_key']:14} {sc['verdict']:20}  "
              f"sev={sc['severity_score']}  {sc['issue_type']:<22}  {sc['status']:<15}  "
              f"{sc['priority']}")

    conn.close()

    # Filter output unless --all requested
    output_items = selected if include_monitor else [
        s for s in selected if s["verdict"] != "MONITOR_ONLY"
    ]

    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, "raid_readiness_report.csv")
    _write_csv(output_items, csv_path)
    print(f"\n[raid_pre_validation] CSV -> {csv_path}")

    if write_html:
        html_path = os.path.join(output_dir, "raid_readiness_report.html")
        _write_html(output_items, html_path)
        print(f"[raid_pre_validation] HTML -> {html_path}")

    # Summary
    counts: dict = {}
    for sc in selected:
        counts[sc["verdict"]] = counts.get(sc["verdict"], 0) + 1

    total_selected = len(selected)
    ai_eligible    = sum(1 for s in selected if s["ai_eligible"])
    print(f"\n[raid_pre_validation] {len(all_raid)} active RAID items scanned, "
          f"{total_selected} selected, {skipped} excluded by criteria")
    print(f"[raid_pre_validation] {ai_eligible} AI-eligible "
          f"(ESCALATE_TO_CCB + CCB_AWARENESS)")
    for v, n in sorted(counts.items()):
        print(f"    {v}: {n}")

    return output_items


# ── CSV writer ────────────────────────────────────────────────────────────────

_CHECK_NAMES = [
    "priority", "escalation", "risk_score", "impact",
    "linked_crs", "activity", "decision_type",
]

def _write_csv(results: list, path: str) -> None:
    cols = [
        "issue_key", "issue_type", "summary", "priority", "status",
        "assignee", "due_date",
        "escalate", "impact", "exposure_score", "raid_type",
        "active_cr_count", "days_stale", "severity_score",
        "verdict", "ai_eligible",
    ] + [f"{n}_{s}" for n in _CHECK_NAMES for s in ("status", "detail")]

    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for sc in results:
            row = [
                sc["issue_key"], sc["issue_type"], sc["summary"],
                sc["priority"], sc["status"],
                sc.get("assignee", ""), sc.get("due_date", ""),
                sc["escalate"], sc["impact"],
                sc["exposure_score"], sc["raid_type"], sc["active_cr_count"],
                sc["days_stale"], sc["severity_score"], sc["verdict"], sc["ai_eligible"],
            ]
            for n in _CHECK_NAMES:
                chk = sc["checks"].get(n, {})
                row += [chk.get("status", ""), chk.get("detail", "")]
            w.writerow(row)


# ── HTML writer ───────────────────────────────────────────────────────────────

_VERDICT_META = {
    "ESCALATE_TO_CCB": ("🔴 Escalate to CCB",   "#fee2e2", "#f87171",
                        "High severity — requires direct CCB attention or decision."),
    "CCB_AWARENESS":   ("🟡 CCB Awareness",       "#fef9c3", "#fbbf24",
                        "Board should be informed; may require action if unaddressed."),
    "MONITOR_ONLY":    ("⚪ Monitor Only",         "#f3f4f6", "#9ca3af",
                        "Lower priority; tracked but not requiring CCB presentation."),
}

_STATUS_ICON  = {"pass": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️"}
_STATUS_COLOR = {"pass": "#dcfce7", "warn": "#fef9c3", "fail": "#fee2e2", "info": "#f0f9ff"}

_TYPE_ICON = {
    "RAID: Risk":        "⚠️",
    "RAID: Issue":       "🔥",
    "RAID: Decision":    "⚖️",
    "RAID: Action Item": "📋",
}

def _write_html(results: list, path: str) -> None:
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    counts: dict = {}
    for sc in results:
        counts[sc["verdict"]] = counts.get(sc["verdict"], 0) + 1
    ai_eligible = sum(1 for sc in results if sc["ai_eligible"])

    rows_html = ""
    for i, sc in enumerate(results):
        meta  = _VERDICT_META.get(sc["verdict"], (sc["verdict"], "#e5e7eb", "#9ca3af", ""))
        vlabel, vbg, vborder, vdesc = meta
        ticon = _TYPE_ICON.get(sc["issue_type"], "📌")

        checks_html = ""
        for cname in _CHECK_NAMES:
            chk = sc["checks"].get(cname)
            if chk is None:
                continue
            cst  = chk.get("status", "info")
            icon = _STATUS_ICON.get(cst, "")
            bg   = _STATUS_COLOR.get(cst, "#f9fafb")
            label = cname.replace("_", " ").title()
            detail = chk.get("detail", "")
            checks_html += f"""
              <tr style="background:{bg}">
                <td style="padding:4px 8px;font-size:12px;color:#374151">{icon} {label}</td>
                <td style="padding:4px 8px;font-size:12px;color:#6b7280">{detail}</td>
              </tr>"""

        esc_badge = (
            '<span style="background:#fef3c7;color:#92400e;font-size:10px;'
            'padding:2px 6px;border-radius:4px;margin-left:6px">ESCALATED</span>'
            if sc["escalate"] == "Yes" else ""
        )
        score_badge = (
            f'<span style="background:#fee2e2;color:#991b1b;font-size:10px;'
            f'padding:2px 6px;border-radius:4px;margin-left:6px">score={sc["exposure_score"]}</span>'
            if sc["exposure_score"] >= 15 else ""
        )

        rows_html += f"""
    <div style="border:1px solid {vborder};border-radius:8px;margin-bottom:14px;overflow:hidden">
      <div style="background:{vbg};padding:10px 16px;display:flex;justify-content:space-between;align-items:flex-start;cursor:pointer"
           onclick="document.getElementById('rd-{i}').style.display=document.getElementById('rd-{i}').style.display==='none'?'block':'none'">
        <div style="flex:1">
          <span style="font-size:15px">{ticon}</span>
          <span style="font-weight:700;font-size:14px;margin-left:6px">{sc['issue_key']}</span>
          <span style="font-size:12px;color:#374151;margin-left:6px">{sc['issue_type']} · {sc['priority']} · {sc['status']}</span>
          {esc_badge}{score_badge}
          <div style="font-size:12px;color:#374151;margin-top:4px">{sc['summary']}</div>
        </div>
        <div style="text-align:right;min-width:140px;margin-left:12px">
          <div style="font-weight:700;font-size:12px">{vlabel}</div>
          <div style="font-size:11px;color:#6b7280;margin-top:2px">sev={sc['severity_score']} · {sc['active_cr_count']} CR link(s)</div>
        </div>
      </div>
      <div id="rd-{i}" style="display:none">
        <div style="padding:8px 16px;background:#f9fafb;font-size:12px;color:#6b7280">{vdesc}</div>
        <table style="width:100%;border-collapse:collapse">{checks_html}</table>
      </div>
    </div>"""

    summary_cards = ""
    for v in ["ESCALATE_TO_CCB", "CCB_AWARENESS", "MONITOR_ONLY"]:
        n = counts.get(v, 0)
        if n == 0:
            continue
        meta = _VERDICT_META.get(v, (v, "#e5e7eb", "#9ca3af", ""))
        summary_cards += f"""
      <div style="background:{meta[1]};border:1px solid {meta[2]};border-radius:8px;
                  padding:12px 18px;text-align:center;min-width:130px">
        <div style="font-size:22px;font-weight:700">{n}</div>
        <div style="font-size:11px;margin-top:2px">{meta[0]}</div>
      </div>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>RAID Readiness Report — CCB</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
           margin: 0; padding: 24px; background: #f9fafb; color: #111827; }}
    h1 {{ font-size: 20px; font-weight: 700; margin-bottom: 4px; }}
    .meta {{ font-size: 13px; color: #6b7280; margin-bottom: 20px; }}
    .cards {{ display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 24px; }}
  </style>
</head>
<body>
  <h1>RAID Readiness Report — CCB</h1>
  <div class="meta">Generated {run_ts} · {len(results)} items selected · {ai_eligible} AI-eligible</div>
  <div class="cards">{summary_cards}</div>
  <div style="font-size:12px;color:#6b7280;margin-bottom:16px">
    Click any row to expand signal details. P1/P2 items only.
    <strong>Escalate to CCB</strong> = board attention required.
    <strong>CCB Awareness</strong> = board should be informed.
  </div>
  {rows_html}
</body>
</html>"""

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)


# ── Run-dir finder ────────────────────────────────────────────────────────────

def _find_latest_run_dir(jira_root: str, mode: str = "cr_review") -> Optional[str]:
    runs_dir = os.path.join(jira_root, "outputs", "insight", "runs")
    if not os.path.isdir(runs_dir):
        return None
    ts_pattern = re.compile(r"(\d{8}T\d{6}Z)")
    dirs = []
    for d in os.listdir(runs_dir):
        if mode not in d:
            continue
        full = os.path.join(runs_dir, d)
        if not os.path.isdir(full):
            continue
        m = ts_pattern.search(d)
        ts = m.group(1) if m else "00000000T000000Z"
        dirs.append((ts, full))
    return max(dirs, key=lambda x: x[0])[1] if dirs else None


# ── CLI ───────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="RAID item relevance scorecard for CCB")
    p.add_argument("--root",       required=True, help="Path to JIRA/ directory")
    p.add_argument("--run-dir",    default="",    help="Insight run directory (output written here)")
    p.add_argument("--output-dir", default="",    help="Override output directory")
    p.add_argument("--html",       action="store_true", help="Also generate HTML report")
    p.add_argument("--all",        action="store_true", help="Include MONITOR_ONLY items in output")
    args = p.parse_args(argv)

    jira_root = os.path.normpath(args.root)

    # Resolve output directory
    output_dir = args.output_dir
    if not output_dir:
        run_dir = args.run_dir or _find_latest_run_dir(jira_root) or ""
        output_dir = run_dir or os.path.join(jira_root, "outputs", "insight")

    print(f"[raid_pre_validation] Scanning RAID items from: {jira_root}")
    run_raid_pre_validation(
        jira_root=jira_root,
        output_dir=output_dir,
        write_html=args.html,
        include_monitor=args.all,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
