"""ccb_pre_validation.py — CCB readiness scorecard.

Runs before the AI review step. For each CR-review candidate, evaluates
10 data-quality checks from the DB and assigns an overall verdict:

  GO_READY_FOR_CCB        Status is "Ready for CCB" — governance checks bypassed,
                          team has already validated the issue.  AI review is high value.
  GO_WITH_WARNINGS        Ready for CCB; some field gaps or data quality notes. Send to AI.
  HOLD_STALE              Status is Done/Rejected/Abandoned — issue is closed. Skip AI.
  HOLD_INSUFFICIENT_DATA  Critical data missing; AI review would produce low-quality output.
  HOLD_APPROVED           Already approved — tracked in Conditions Outstanding only.
  HOLD_NOT_READY_FOR_CCB  Status is pre-CCB (New/Workstream/Endorser). Not eligible.

Usage
-----
    python ccb_pre_validation.py --root <JIRA/>
        [--candidates <path/to/cr_review_candidates.csv>]
        [--output-dir <path>]
        [--run-dir  <path/to/existing/run>]   # reads candidates from run dir
        [--html]                               # also write HTML scorecard report

The --html flag generates an HTML scorecard for demo/sharing.
"""

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

# ── Path injection ────────────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

# Shared platform library (Reporting/shared/scripts/) — provides get_db_path
_SHARED_SCRIPTS_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "..", "shared", "scripts"))
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)
from insight_workbench import (  # noqa: E402
    get_extra,
    payload_richness_score,
    select_best_payload,
)
from shared_lib import get_db_path  # noqa: E402

# ── Status classification ─────────────────────────────────────────────────────
_CLOSED_STATUSES = frozenset({
    "done", "done / change implemented", "implemented",
    "rejected", "abandoned", "fixed", "closed", "resolved",
})

_READY_FOR_CCB_KEYWORD = "ready for ccb"

_GOVERNANCE_FIELDS = [
    ("Custom field (Endorser)",           "endorser"),
    ("Custom field (Approvers)",          "approvers"),
    ("Custom field (Reason for Change)",  "reason_for_change"),
    ("Custom field (Business Value/Benefit)", "business_value"),
]


# ── Individual check helpers ──────────────────────────────────────────────────

def _days_since(date_str: str) -> Optional[int]:
    """Days since an ISO-8601 timestamp string.  None if unparseable."""
    if not date_str:
        return None
    try:
        # handle timezone-offset strings like 2026-08-03T09:27:46.622-0400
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
    except Exception:
        return None


def _days_until(date_str: str) -> Optional[int]:
    """Days until a date string (YYYY-MM-DD). Negative = overdue."""
    if not date_str:
        return None
    try:
        due = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return (due - datetime.now(timezone.utc)).days
    except Exception:
        return None


def _chk(status: str, detail: str, note: str = "") -> dict:
    return {"status": status, "detail": detail, "note": note}


# ── Core scorecard function ───────────────────────────────────────────────────

def score_issue(conn, client: str, account: str, row: dict) -> dict:
    """
    Run all checks for one issue and return a scorecard dict.

    `row` is a dict from the cr_review_candidates.csv  (or equivalent columns
    pulled directly from issue_current).
    """
    issue_key = row["issue_key"]
    priority  = (row.get("priority") or "").strip()
    status    = (row.get("status")   or "").strip()
    due_date  = (row.get("due_date") or "").strip()
    updated   = (row.get("updated_at") or row.get("updated") or "").strip()
    summary   = (row.get("summary") or "").strip()

    # Pull best payload from history
    payload_row = conn.execute(
        """
        SELECT ih.payload_json FROM issue_current ic
        LEFT JOIN issue_history ih ON ih.version_id = ic.current_version_id
        WHERE ic.client=? AND ic.account=? AND ic.issue_key=?
        """,
        (client, account, issue_key),
    ).fetchone()
    payload_json_str = payload_row[0] if payload_row and payload_row[0] else "{}"
    best_payload = select_best_payload(conn, client, account, issue_key, payload_json_str)
    extras = best_payload.get("extras", {}) or {}
    richness = payload_richness_score(best_payload)

    # Linked issues (from issue_current.extras_json — it's denormalized there)
    ic_row = conn.execute(
        "SELECT extras_json FROM issue_current WHERE client=? AND account=? AND issue_key=?",
        (client, account, issue_key),
    ).fetchone()
    ic_extras = json.loads(ic_row[0]) if ic_row and ic_row[0] else {}
    linked_issues_raw = ic_extras.get("Linked issues", "") or ""
    linked_keys = [k.strip() for k in linked_issues_raw.split(";") if k.strip()]

    # Count linked features/epics — filter by client/account to avoid stale duplicate rows
    feature_count = 0
    if linked_keys:
        ph = ",".join("?" * len(linked_keys))
        rows = conn.execute(
            f"SELECT COUNT(*) FROM issue_current "
            f"WHERE client=? AND account=? AND issue_key IN ({ph}) "
            "AND issue_type IN ('Feature','Epic','Story')",
            [client, account] + linked_keys,
        ).fetchone()
        feature_count = rows[0] if rows else 0

    # Status flags
    status_lower = status.lower()
    is_closed       = any(cs in status_lower for cs in _CLOSED_STATUSES)
    is_ready_ccb    = _READY_FOR_CCB_KEYWORD in status_lower
    is_approved     = "approved" in status_lower and "ready" not in status_lower
    bypass_gov      = is_ready_ccb  # bypass governance field checks

    # ── Check 1: Status validity ─────────────────────────────────────────────
    if is_closed:
        chk_status = _chk("fail", f"Status '{status}' is closed — no CCB action needed")
    elif is_approved:
        chk_status = _chk("warn", f"Status '{status}' — past CCB, brief has limited utility")
    else:
        chk_status = _chk("pass", f"Status '{status}' is in active CCB workflow")

    # ── Check 2: Priority ────────────────────────────────────────────────────
    if priority.startswith(("P0", "P1")):
        chk_priority = _chk("pass", f"{priority} — critical priority")
    elif priority.startswith("P2"):
        chk_priority = _chk("pass", f"{priority} — standard review priority")
    else:
        chk_priority = _chk("warn", f"{priority} — below typical CCB review threshold")

    # ── Check 3: Payload richness ────────────────────────────────────────────
    if richness >= 220:
        chk_richness = _chk("pass", f"Score {richness} — sufficient context for AI review")
    elif richness >= 100:
        chk_richness = _chk("warn", f"Score {richness} — marginal; AI output may lack depth")
    else:
        chk_richness = _chk("fail", f"Score {richness} — insufficient content for quality AI review")

    # ── Check 4: Endorser ────────────────────────────────────────────────────
    endorser = get_extra(extras, "Custom field (Endorser)")
    if bypass_gov:
        chk_endorser = _chk("bypass", "Bypassed — Ready for CCB (governance pre-validated)")
    elif endorser:
        chk_endorser = _chk("pass", f"Endorser: {endorser[:60]}")
    else:
        chk_endorser = _chk("fail", "Endorser not set — required before CCB")

    # ── Check 5: Approvers ───────────────────────────────────────────────────
    approvers_raw = get_extra(extras, "Custom field (Approvers)")
    # Approvers field may be JSON array of user objects — count names
    approver_names = []
    if approvers_raw:
        try:
            user_list = json.loads(approvers_raw)
            if isinstance(user_list, list):
                approver_names = [u.get("displayName", "") for u in user_list if isinstance(u, dict)]
            else:
                approver_names = [approvers_raw]
        except (json.JSONDecodeError, AttributeError):
            approver_names = [approvers_raw] if approvers_raw else []
    approver_names = [n for n in approver_names if n]

    if bypass_gov:
        chk_approvers = _chk("bypass", "Bypassed — Ready for CCB (governance pre-validated)")
    elif approver_names:
        chk_approvers = _chk("pass", f"{len(approver_names)} approver(s): {', '.join(approver_names[:3])}")
    else:
        chk_approvers = _chk("fail", "No approvers set — required before CCB")

    # ── Check 6: Reason for Change ───────────────────────────────────────────
    rfc = get_extra(extras, "Custom field (Reason for Change)")
    if bypass_gov:
        chk_rfc = _chk("bypass", "Bypassed — Ready for CCB (governance pre-validated)")
    elif rfc and len(rfc) > 30:
        chk_rfc = _chk("pass", f"Populated ({len(rfc)} chars)")
    elif rfc:
        chk_rfc = _chk("warn", f"Very short ({len(rfc)} chars) — may not provide enough context")
    else:
        chk_rfc = _chk("warn", "Not populated — AI summary will lack change rationale")

    # ── Check 7: Linked issues ───────────────────────────────────────────────
    if feature_count > 0:
        chk_links = _chk("pass", f"{len(linked_keys)} linked issue(s), {feature_count} Feature/Epic/Story")
    elif linked_keys:
        chk_links = _chk("warn", f"{len(linked_keys)} linked issue(s) — no Features/Epics found")
    else:
        chk_links = _chk("warn", "No linked issues — impact scope unclear")

    # ── Check 8: Due date ────────────────────────────────────────────────────
    days_until = _days_until(due_date) if due_date else None
    if days_until is None:
        chk_due = _chk("warn", "No due date set")
    elif days_until >= 0:
        chk_due = _chk("pass", f"Due in {days_until}d ({due_date})")
    elif days_until >= -60:
        chk_due = _chk("warn", f"{abs(days_until)}d overdue ({due_date})")
    else:
        chk_due = _chk("fail", f"{abs(days_until)}d overdue — likely stale ({due_date})")

    # ── Check 9: Recent activity ─────────────────────────────────────────────
    days_stale = _days_since(updated) if updated else None
    if days_stale is None:
        chk_activity = _chk("warn", "Last update date unavailable")
    elif days_stale <= 7:
        chk_activity = _chk("pass", f"Updated {days_stale}d ago — actively worked")
    elif days_stale <= 21:
        chk_activity = _chk("pass", f"Updated {days_stale}d ago")
    elif days_stale <= 45:
        chk_activity = _chk("warn", f"Last updated {days_stale}d ago — may be stale")
    else:
        chk_activity = _chk("fail", f"Last updated {days_stale}d ago — likely abandoned")

    # ── Check 10: Comments ───────────────────────────────────────────────────
    comments = get_extra(extras, "Comment")
    if comments and len(comments) > 50:
        chk_comments = _chk("pass", f"Comments present ({len(comments)} chars in best payload)")
    elif comments:
        chk_comments = _chk("warn", "Very short comment history")
    else:
        chk_comments = _chk("warn", "No comments in payload — narrative context limited")

    # ── Overall verdict ──────────────────────────────────────────────────────
    checks = {
        "status_validity": chk_status,
        "priority":        chk_priority,
        "payload_richness": chk_richness,
        "endorser":        chk_endorser,
        "approvers":       chk_approvers,
        "reason_for_change": chk_rfc,
        "linked_issues":   chk_links,
        "due_date":        chk_due,
        "recent_activity": chk_activity,
        "comments":        chk_comments,
    }

    fail_count = sum(1 for c in checks.values() if c["status"] == "fail")
    warn_count = sum(1 for c in checks.values() if c["status"] == "warn")

    # ── Status gate (primary filter — applied before any data-quality scoring) ──
    # Only "Ready for CCB" warrants an AI brief.  Approved items are tracked via
    # the Conditions Outstanding table only; all other statuses are pre-CCB pipeline
    # and must not appear in the brief.
    if is_closed:
        verdict = "HOLD_STALE"
    elif is_approved:
        verdict = "HOLD_APPROVED"          # Conditions Outstanding only — no AI brief
    elif not is_ready_ccb:
        verdict = "HOLD_NOT_READY_FOR_CCB" # Pre-CCB stage (New/Workstream/Endorser/etc.)
    elif richness < 100 and fail_count >= 3:
        verdict = "HOLD_INSUFFICIENT_DATA"
    elif warn_count == 0:
        verdict = "GO_READY_FOR_CCB"
    else:
        verdict = "GO_WITH_WARNINGS"

    _HOLD_VERDICTS = frozenset({
        "HOLD_STALE", "HOLD_INSUFFICIENT_DATA",
        "HOLD_APPROVED", "HOLD_NOT_READY_FOR_CCB",
    })
    ai_eligible = verdict not in _HOLD_VERDICTS

    return {
        "issue_key":       issue_key,
        "summary":         summary[:80],
        "priority":        priority,
        "status":          status,
        "due_date":        due_date,
        "richness_score":  richness,
        "linked_count":    len(linked_keys),
        "feature_count":   feature_count,
        "fail_count":      fail_count,
        "warn_count":      warn_count,
        "verdict":         verdict,
        "ai_eligible":     ai_eligible,
        "bypass_reason":   "Ready for CCB — governance pre-validated" if bypass_gov else "",
        "checks":          checks,
    }


# ── Run scorecard for all candidates ─────────────────────────────────────────

def run_pre_validation(
    jira_root: str,
    candidates_csv: str,
    output_dir: str,
    write_html: bool = False,
) -> list:
    """Score all candidates and return list of scorecard dicts."""
    import sqlite3

    db_path = get_db_path(jira_root)
    conn = sqlite3.connect(db_path)

    # Load engagement config for client/account
    cfg_path = os.path.join(jira_root, "config", "jira_pipeline_config.json")
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    client  = cfg.get("client",  "default_client")
    account = cfg.get("account", "default_account")

    # Prefer profile if set
    profile_path = os.path.join(jira_root, "config", "profiles", "jira_pipeline_config_sw_bios.json")
    if os.path.isfile(profile_path):
        with open(profile_path, encoding="utf-8") as fh:
            profile = json.load(fh)
        client  = profile.get("client",  client)
        account = profile.get("account", account)

    # Load candidates CSV
    with open(candidates_csv, newline="", encoding="utf-8") as fh:
        candidates = list(csv.DictReader(fh))

    # Augment with updated_at from DB (candidates CSV may not have it)
    for c in candidates:
        if not c.get("updated_at"):
            db_row = conn.execute(
                "SELECT updated_at, summary FROM issue_current WHERE issue_key=?",
                (c["issue_key"],),
            ).fetchone()
            if db_row:
                c["updated_at"] = db_row[0] or ""
                c.setdefault("summary", db_row[1] or "")

    results = []
    for cand in candidates:
        sc = score_issue(conn, client, account, cand)
        results.append(sc)
        verdict_icon = {
            "GO_READY_FOR_CCB":      "[GO] ",
            "GO_WITH_WARNINGS":      "[GO!]",
            "HOLD_STALE":            "[HLD]",
            "HOLD_INSUFFICIENT_DATA":"[HLD]",
            "HOLD_APPROVED":         "[APV]",
            "HOLD_NOT_READY_FOR_CCB":"[PRE]",
        }.get(sc["verdict"], "[ ? ]")
        print(f"  {verdict_icon} {sc['issue_key']:12} {sc['verdict']:25}  "
              f"richness={sc['richness_score']:3}  "
              f"fails={sc['fail_count']}  warns={sc['warn_count']}  "
              f"| {sc['status']:30} {sc['priority']}")

    conn.close()

    # Write CSV
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, "ccb_readiness_report.csv")
    _write_csv(results, csv_path)
    print(f"\n[pre_validation] CSV -> {csv_path}")

    # Write HTML
    if write_html:
        html_path = os.path.join(output_dir, "ccb_readiness_report.html")
        _write_html(results, html_path)
        print(f"[pre_validation] HTML -> {html_path}")

    # Summary
    counts = {}
    for sc in results:
        counts[sc["verdict"]] = counts.get(sc["verdict"], 0) + 1
    eligible = sum(1 for sc in results if sc["ai_eligible"])
    total    = len(results)
    print(f"\n[pre_validation] {total} candidates  ->  "
          f"{eligible} AI-eligible, {total - eligible} HOLD")
    for v, n in sorted(counts.items()):
        print(f"    {v}: {n}")

    # Auto-generate conditions_outstanding.json stub for HOLD_APPROVED items.
    # Only writes if the file doesn't already exist (won't overwrite a manually edited file).
    approved_items = [sc for sc in results if sc["verdict"] == "HOLD_APPROVED"]
    conditions_path = os.path.join(output_dir, "conditions_outstanding.json")
    if approved_items and not os.path.isfile(conditions_path):
        stubs = [
            {
                "issue": sc["issue_key"],
                "approval_date": "FILL_IN",
                "condition": "FILL_IN",
                "owner": "FILL_IN",
                "due": sc.get("due_date", "FILL_IN") or "FILL_IN",
                "status": "Open",
            }
            for sc in approved_items
        ]
        with open(conditions_path, "w", encoding="utf-8") as fh:
            json.dump(stubs, fh, indent=2)
        print(f"[pre_validation] Conditions Outstanding stub -> {conditions_path}")
        print(f"    ({len(stubs)} HOLD_APPROVED items — fill in approval_date, condition, and owner)")
    elif approved_items and os.path.isfile(conditions_path):
        print("[pre_validation] conditions_outstanding.json already exists — not overwritten.")

    return results


# ── CSV writer ────────────────────────────────────────────────────────────────

_CHECK_NAMES = [
    "status_validity", "priority", "payload_richness",
    "endorser", "approvers", "reason_for_change",
    "linked_issues", "due_date", "recent_activity", "comments",
]

def _write_csv(results: list, path: str) -> None:
    cols = [
        "issue_key", "summary", "priority", "status", "due_date",
        "richness_score", "linked_count", "feature_count",
        "fail_count", "warn_count", "verdict", "ai_eligible", "bypass_reason",
    ] + [f"{n}_{s}" for n in _CHECK_NAMES for s in ("status", "detail")]

    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for sc in results:
            row = [
                sc["issue_key"], sc["summary"], sc["priority"], sc["status"],
                sc["due_date"], sc["richness_score"], sc["linked_count"],
                sc["feature_count"], sc["fail_count"], sc["warn_count"],
                sc["verdict"], sc["ai_eligible"], sc["bypass_reason"],
            ]
            for n in _CHECK_NAMES:
                chk = sc["checks"].get(n, {})
                row += [chk.get("status", ""), chk.get("detail", "")]
            w.writerow(row)


# ── HTML writer ───────────────────────────────────────────────────────────────

_VERDICT_META = {
    "GO_READY_FOR_CCB":      ("GO — Ready for CCB",        "#22c55e", "Ready for CCB; governance checks bypassed by team pre-validation."),
    "GO_WITH_WARNINGS":      ("GO with warnings",           "#fde68a", "Ready for CCB; some field gaps or data quality notes."),
    "HOLD_STALE":            ("HOLD — Stale/closed",        "#fca5a5", "Issue is closed/rejected/abandoned. No CCB action needed."),
    "HOLD_INSUFFICIENT_DATA":("HOLD — Insufficient data",   "#f87171", "Critical data missing. Address before AI review."),
    "HOLD_APPROVED":         ("HOLD — Already approved",    "#bfdbfe", "Approved item tracked in Conditions Outstanding only. No AI brief generated."),
    "HOLD_NOT_READY_FOR_CCB":("HOLD — Not ready for CCB",  "#e5e7eb", "Status is pre-CCB (New/Workstream/Endorser/etc.). Not eligible for CCB brief."),
}

_STATUS_ICON = {"pass": "✅", "warn": "⚠️", "fail": "❌", "bypass": "↷", "info": "ℹ️"}
_STATUS_COLOR = {"pass": "#dcfce7", "warn": "#fef9c3", "fail": "#fee2e2", "bypass": "#ede9fe", "info": "#f0f9ff"}

def _write_html(results: list, path: str) -> None:
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Summary counts
    counts = {}
    for sc in results:
        counts[sc["verdict"]] = counts.get(sc["verdict"], 0) + 1
    eligible  = sum(1 for sc in results if sc["ai_eligible"])
    total     = len(results)

    rows_html = ""
    for i, sc in enumerate(results):
        meta = _VERDICT_META.get(sc["verdict"], (sc["verdict"], "#e5e7eb", ""))
        verdict_label, verdict_color, verdict_desc = meta

        checks_html = ""
        for cname in _CHECK_NAMES:
            chk = sc["checks"].get(cname, {})
            cst = chk.get("status", "info")
            icon = _STATUS_ICON.get(cst, "")
            bg   = _STATUS_COLOR.get(cst, "#f9fafb")
            label = cname.replace("_", " ").title()
            detail = chk.get("detail", "")
            checks_html += f"""
              <tr style="background:{bg}">
                <td style="padding:4px 8px;font-size:12px;color:#374151">{icon} {label}</td>
                <td style="padding:4px 8px;font-size:12px;color:#6b7280">{detail}</td>
              </tr>"""

        bypass_note = f'<div style="font-size:11px;color:#7c3aed;margin-top:4px">↷ {sc["bypass_reason"]}</div>' if sc["bypass_reason"] else ""

        rows_html += f"""
    <div style="border:1px solid #e5e7eb;border-radius:8px;margin-bottom:16px;overflow:hidden">
      <div style="background:{verdict_color};padding:10px 16px;display:flex;justify-content:space-between;align-items:center;cursor:pointer"
           onclick="document.getElementById('detail-{i}').style.display=document.getElementById('detail-{i}').style.display==='none'?'block':'none'">
        <div>
          <span style="font-weight:700;font-size:14px">{sc['issue_key']}</span>
          <span style="font-size:12px;color:#374151;margin-left:10px">{sc['priority']} | {sc['status']}</span>
          <div style="font-size:12px;color:#374151;margin-top:2px">{sc['summary']}</div>
          {bypass_note}
        </div>
        <div style="text-align:right">
          <div style="font-weight:700;font-size:13px">{verdict_label}</div>
          <div style="font-size:11px;color:#6b7280">richness {sc['richness_score']} · {sc['fail_count']} fail · {sc['warn_count']} warn</div>
        </div>
      </div>
      <div id="detail-{i}" style="display:none">
        <div style="padding:8px 16px;background:#f9fafb;font-size:12px;color:#6b7280">{verdict_desc}</div>
        <table style="width:100%;border-collapse:collapse">
          {checks_html}
        </table>
      </div>
    </div>"""

    summary_cards = ""
    for v in ["GO_READY_FOR_CCB", "GO_WITH_WARNINGS", "HOLD_APPROVED",
              "HOLD_NOT_READY_FOR_CCB", "HOLD_STALE", "HOLD_INSUFFICIENT_DATA"]:
        n = counts.get(v, 0)
        if n == 0:
            continue
        meta = _VERDICT_META.get(v, (v, "#e5e7eb", ""))
        summary_cards += f"""
      <div style="background:{meta[1]};border-radius:8px;padding:12px 18px;text-align:center;min-width:140px">
        <div style="font-size:24px;font-weight:700">{n}</div>
        <div style="font-size:12px;margin-top:2px">{meta[0]}</div>
      </div>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CCB Pre-Validation Scorecard</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
           margin: 0; padding: 24px; background: #f9fafb; color: #111827; }}
    h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 4px; }}
    .meta {{ font-size: 13px; color: #6b7280; margin-bottom: 20px; }}
    .cards {{ display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 24px; }}
  </style>
</head>
<body>
  <h1>CCB Pre-Validation Scorecard</h1>
  <div class="meta">Generated {run_ts} · {total} candidates · {eligible} AI-eligible</div>
  <div class="cards">{summary_cards}</div>
  <div style="font-size:12px;color:#6b7280;margin-bottom:16px">
    Click any issue row to expand check details.
    <strong>HOLD</strong> items should not be sent to AI review.
    <strong>Ready for CCB</strong> bypass means governance fields were pre-validated by the team.
  </div>
  {rows_html}
</body>
</html>"""

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)


# ── CLI ───────────────────────────────────────────────────────────────────────

def _find_latest_run_dir(jira_root: str, mode: str = "cr_review") -> Optional[str]:
    """Find the run directory with the most-recent embedded timestamp.

    Directory names follow the pattern  <prefix>_<YYYYMMDDTHHMMSSZ>_<mode>.
    Sort by the embedded ISO timestamp, not filesystem mtime.
    """
    import re as _re
    runs_dir = os.path.join(jira_root, "outputs", "insight", "runs")
    if not os.path.isdir(runs_dir):
        return None
    ts_pattern = _re.compile(r"(\d{8}T\d{6}Z)")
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
    if not dirs:
        return None
    return max(dirs, key=lambda x: x[0])[1]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="CCB pre-validation scorecard")
    p.add_argument("--root",       required=True, help="Path to JIRA/ directory")
    p.add_argument("--candidates", default="",    help="Path to cr_review_candidates.csv")
    p.add_argument("--run-dir",    default="",    help="Path to insight run directory (reads candidates.csv from it)")
    p.add_argument("--output-dir", default="",    help="Override output directory")
    p.add_argument("--html",       action="store_true", help="Also generate HTML report")
    args = p.parse_args(argv)

    jira_root = os.path.normpath(args.root)

    # Resolve candidates CSV
    candidates_csv = args.candidates
    if not candidates_csv:
        run_dir = args.run_dir or _find_latest_run_dir(jira_root) or ""
        if run_dir:
            candidates_csv = os.path.join(run_dir, "cr_review_candidates.csv")
    if not candidates_csv or not os.path.isfile(candidates_csv):
        print("[pre_validation] ERROR: cannot find cr_review_candidates.csv. "
              "Pass --candidates or --run-dir.", file=sys.stderr)
        return 1

    output_dir = args.output_dir or os.path.dirname(candidates_csv)
    print(f"[pre_validation] Scoring candidates from: {candidates_csv}")
    run_pre_validation(jira_root, candidates_csv, output_dir, write_html=args.html)
    return 0


if __name__ == "__main__":
    sys.exit(main())
