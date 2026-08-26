"""ss_brief.py — Pre-Call Delivery Brief for PI Enablement Lite.

Generates a structured program-management brief intended to anchor the weekly
IPP review session around decisions and confirmations — not a data recitation.

The format follows the CCB brief convention used in this program:
  — Situation paragraph (what and why it matters)
  — Numbered discussion points with Owner and Target
  — Single recommended action per item
  — Formal language; no emoji in body text

Structure
---------
  SECTION 1 — Decision Items
      Items requiring a response or confirmation at this call.
      Ranked by severity.  Max 5 items surfaced; remainder in Section 2.
      Each item: Situation / Discussion points / Recommended action.

  SECTION 2 — Active Monitoring
      Patterns under observation; no action required today.
      Each item: Observation / Watch condition for escalation.

  SECTION 3 — Release Status
      Consent agenda.  Clean tabular summary — IPP completion + JIRA pipeline.
      No discussion required unless an item is challenged.

Outputs
-------
  outputs/briefs/ss_brief_{client}_{account}_{YYYYMMDD}.md
  outputs/briefs/ss_brief_latest_{c}_{a}.md   (stable path for downstream tools)

Usage
-----
    python ss_brief.py --root <Reporting/Smartsheet>
    python ss_brief.py --root <Reporting/Smartsheet> --focus-limit 5 --as-of "2026-08-11"
"""

import argparse
import csv
import os
import shutil
import sys
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from ss_shared import (  # noqa: E402
    load_ss_config,
    safe_token,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_DEFAULT_FOCUS_LIMIT = 5
_SEV_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}

_TREND_TEXT = {
    "accelerating":  "Accelerating",
    "progressing":   "Progressing",
    "flat":          "Flat",
    "decelerating":  "Decelerating",
    "stalling":      "Stalling",
    "no_prior_data": "—",
}

# JIRA pressure thresholds
_BUG_CRITICAL_FOCUS   = 1
_BUG_HIGH_WATCH       = 5
_CR_HIGH_FOCUS        = 10
_CR_WATCH             = 3
_RAID_ESCALATED_FOCUS = 1
_RAID_HIGH_WATCH      = 5


# ---------------------------------------------------------------------------
# Data loaders
# ---------------------------------------------------------------------------

def _load_csv(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _load_implicit_risk(consumer_dir, c_tok, a_tok) -> list[dict]:
    rows = _load_csv(os.path.join(consumer_dir, f"ss_ipp_implicit_risk_{c_tok}_{a_tok}.csv"))
    rows.sort(key=lambda r: (
        _SEV_ORDER.get(r.get("severity", "LOW"), 9),
        r.get("release", ""),
        r.get("signal_type", ""),
    ))
    return rows


def _load_momentum(consumer_dir, c_tok, a_tok) -> list[dict]:
    return _load_csv(os.path.join(consumer_dir, f"ss_ipp_release_momentum_{c_tok}_{a_tok}.csv"))


def _load_at_risk(consumer_dir, c_tok, a_tok) -> list[dict]:
    return _load_csv(os.path.join(consumer_dir, f"ss_ipp_at_risk_overdue_{c_tok}_{a_tok}.csv"))


def _load_accountability(consumer_dir, c_tok, a_tok) -> list[dict]:
    return _load_csv(os.path.join(consumer_dir, f"ss_ipp_accountability_gaps_{c_tok}_{a_tok}.csv"))


def _load_jira_pressure(cross_dir, c_tok, a_tok) -> list[dict]:
    return _load_csv(os.path.join(cross_dir, f"cs_jira_release_pressure_{c_tok}_{a_tok}.csv"))


def _pressure_index(pressure_rows: list[dict]) -> dict[str, dict]:
    idx = {}
    for r in pressure_rows:
        rel = r.get("ipp_release", "")
        if rel and rel not in idx:
            idx[rel] = r
    return idx


def _int(val) -> int:
    try:
        return int(val or 0)
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------------------
# Signal vocabulary — labels, decision points, recommended actions, watch conds
# ---------------------------------------------------------------------------

def _signal_label(sig: str) -> str:
    """Short descriptive label for a signal type."""
    table = {
        "STATUS_CHILD_DISAGREE:COMPLETE_INCOMPLETE_CHILDREN":
            "Status Inconsistency — Milestone Closed with Open Children",
        "STATUS_CHILD_DISAGREE:NOT_STARTED_ACTIVE_CHILDREN":
            "Status Inconsistency — Not Started with Active Children",
        "STATUS_CHILD_DISAGREE:IN_PROGRESS_AT_RISK_CHILDREN":
            "Status Inconsistency — In Progress with At Risk Children",
        "STALLED_IN_PROGRESS":
            "Stalled In Progress Milestone",
        "PREDECESSOR_BLOCK":
            "Predecessor Dependency Block",
        "FLAT_ACTIVE_RELEASE":
            "No Progress Recorded — Active Release",
        "AT_RISK_CLUSTER":
            "At Risk Activity Cluster",
        "JIRA_CRITICAL_BUGS":
            "Critical Defects Open",
        "JIRA_ESCALATED_RAID":
            "RAID Items Escalated",
        "JIRA_ALL_EARLY_PIPELINE":
            "Feature Pipeline — No Testing Entry",
        "JIRA_HIGH_CR_QUEUE":
            "Change Request Queue — High Volume",
        "JIRA_HIGH_BUG_PRESSURE":
            "Elevated Open Defect Count",
        "JIRA_HIGH_RAID_PRESSURE":
            "Elevated Open RAID Volume",
        "JIRA_CR_QUEUE":
            "Change Requests Pending Approval",
    }
    for k, v in table.items():
        if sig.startswith(k):
            return v
    return sig


def _recommended_action(sig: str) -> str:
    """Recommended action directive — single imperative phrase."""
    table = {
        "STATUS_CHILD_DISAGREE:COMPLETE_INCOMPLETE_CHILDREN":
            "REOPEN or formally retire outstanding children and update milestone status",
        "STATUS_CHILD_DISAGREE:NOT_STARTED_ACTIVE_CHILDREN":
            "UPDATE IPP status to In Progress to reflect the actual delivery state",
        "STATUS_CHILD_DISAGREE:IN_PROGRESS_AT_RISK_CHILDREN":
            "ESCALATE milestone to At Risk and confirm the recovery plan",
        "STALLED_IN_PROGRESS":
            "CONFIRM the blocking factor and establish a target start date",
        "PREDECESSOR_BLOCK":
            "REVIEW upstream dependency timeline; escalate if the dependency is at risk",
        "FLAT_ACTIVE_RELEASE":
            "CONFIRM whether absence of progress is planned or indicative of a stall",
        "AT_RISK_CLUSTER":
            "ESCALATE milestone to At Risk and confirm a coordinated recovery plan",
        "JIRA_CRITICAL_BUGS":
            "ENGAGE QA lead to confirm go/no-go criteria and resolution timeline",
        "JIRA_ESCALATED_RAID":
            "ESCALATE to program leadership and assign resolution ownership",
        "JIRA_ALL_EARLY_PIPELINE":
            "REVIEW release schedule feasibility with delivery lead",
        "JIRA_HIGH_CR_QUEUE":
            "CONFIRM CCB decision roadmap and approval timeline",
        "JIRA_HIGH_BUG_PRESSURE":
            "CONFIRM defect backlog plan and resource allocation against the release window",
        "JIRA_HIGH_RAID_PRESSURE":
            "CONFIRM RAID review cadence and ensure all items are actively assigned",
        "JIRA_CR_QUEUE":
            "MONITOR approval status; flag if the CCB cycle will create a timeline risk",
    }
    for k, v in table.items():
        if sig.startswith(k):
            return v
    return "CONFIRM current status and assign ownership"


def _watch_condition(sig: str) -> str:
    """Condition that would escalate a watch item to a decision item."""
    table = {
        "STATUS_CHILD_DISAGREE:COMPLETE_INCOMPLETE_CHILDREN":
            "Status remains inconsistent beyond the next update cycle",
        "STATUS_CHILD_DISAGREE:NOT_STARTED_ACTIVE_CHILDREN":
            "Active work is not reflected in status by the next cycle",
        "STATUS_CHILD_DISAGREE:IN_PROGRESS_AT_RISK_CHILDREN":
            "At Risk children remain unresolved at the next review",
        "STALLED_IN_PROGRESS":
            "No progress update is provided by the next call",
        "PREDECESSOR_BLOCK":
            "Upstream dependency slips or is not confirmed as cleared",
        "FLAT_ACTIVE_RELEASE":
            "No progress is recorded in the following update cycle",
        "AT_RISK_CLUSTER":
            "Cluster expands or milestone status is not updated",
        "JIRA_CRITICAL_BUGS":
            "Critical defects remain open at the next call or count increases",
        "JIRA_ESCALATED_RAID":
            "Escalated status persists beyond two review cycles",
        "JIRA_ALL_EARLY_PIPELINE":
            "No features enter the testing stage within two weeks",
        "JIRA_HIGH_CR_QUEUE":
            "CR queue grows or approval cycle extends beyond the next CCB",
        "JIRA_HIGH_BUG_PRESSURE":
            "Open defect count increases or resolution rate slows",
        "JIRA_HIGH_RAID_PRESSURE":
            "RAID items are not actively assigned or count increases",
        "JIRA_CR_QUEUE":
            "CRs remain unapproved beyond the next CCB cycle",
    }
    for k, v in table.items():
        if sig.startswith(k):
            return v
    return "Status deteriorates or no action is confirmed"


def _decision_points(finding: dict) -> list[str]:
    """Numbered discussion points for a focus item — each with Owner and Target."""
    sig  = finding.get("signal_type", "")
    rel  = finding.get("release", "")
    ms   = finding.get("project_milestone", "") or finding.get("activity", "")
    item = ms or rel

    if sig.startswith("STATUS_CHILD_DISAGREE:COMPLETE_INCOMPLETE_CHILDREN"):
        return [
            f"Are the outstanding children under **{item}** being formally retired, "
            f"or should the milestone be reopened?  \n"
            f"   Owner: Team Lead | Target: This call",
            "If the milestone is reopened, what is the revised target completion date?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig.startswith("STATUS_CHILD_DISAGREE:NOT_STARTED_ACTIVE_CHILDREN"):
        return [
            f"Should **{item}** be updated to In Progress to reflect the active work underway?  \n"
            f"   Owner: Team Lead | Target: This call",
            "Does the active work-in-progress carry a risk of not completing within the current milestone window?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig.startswith("STATUS_CHILD_DISAGREE:IN_PROGRESS_AT_RISK_CHILDREN"):
        return [
            f"Should **{item}** be escalated to At Risk, and what is the recovery path for the flagged sub-items?  \n"
            f"   Owner: Team Lead | Target: This call",
            "Are additional resources or a scope change required to recover within the release window?  \n"
            "   Owner: Release Manager | Target: Next call",
        ]
    if sig == "STALLED_IN_PROGRESS":
        return [
            f"What is blocking activity under **{item}**, and who is accountable for resolution?  \n"
            f"   Owner: Team Lead | Target: This call",
            "Should the status be updated to reflect the current blocked state pending resolution?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig == "PREDECESSOR_BLOCK":
        pred = finding.get("predecessor_activity", "upstream task")
        return [
            f"Is the predecessor task (**{pred}**) on track to clear in time to prevent schedule slip for **{item}**?  \n"
            f"   Owner: Team Lead | Target: This call",
            "If the dependency is at risk, does this create a release-level schedule impact requiring escalation?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig == "FLAT_ACTIVE_RELEASE":
        return [
            f"Is the absence of measurable progress in **{rel}** an expected gap in the update cycle, "
            f"or does it indicate a real delivery stall?  \n"
            f"   Owner: Release Manager | Target: This call",
            "If a stall, what action is being taken and by when should progress resume?  \n"
            "   Owner: Program PMO | Target: Next call",
        ]
    if sig == "AT_RISK_CLUSTER":
        ar = finding.get("child_at_risk", "multiple")
        return [
            f"Should **{item}** be escalated to At Risk given {ar} at-risk sub-items not reflected in the current status?  \n"
            f"   Owner: Team Lead | Target: This call",
            "Is there a coordinated recovery plan in place across the affected sub-items?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig == "JIRA_CRITICAL_BUGS":
        return [
            f"Are the critical/blocker defects tagged to **{rel}** actively being worked, "
            f"and what is the projected resolution date?  \n"
            f"   Owner: QA Lead | Target: This call",
            "Do the open critical defects create a go/no-go risk for the release target date?  \n"
            "   Owner: Release Manager | Target: This call",
        ]
    if sig == "JIRA_ESCALATED_RAID":
        return [
            f"What is the resolution path and owner for the escalated RAID item(s) against **{rel}**?  \n"
            f"   Owner: Program PMO | Target: This call",
            "Does the escalation introduce a delivery or compliance risk requiring program leadership visibility?  \n"
            "   Owner: Program Lead | Target: This call",
        ]
    if sig == "JIRA_ALL_EARLY_PIPELINE":
        return [
            f"Given no features tagged to **{rel}** have entered SIT or UAT, "
            f"is the release timeline still achievable?  \n"
            f"   Owner: Release Manager | Target: This call",
            "What is the projected date for the first features to enter testing, "
            "and does this create a compression risk?  \n"
            "   Owner: Delivery Lead | Target: Next call",
        ]
    if sig == "JIRA_HIGH_CR_QUEUE":
        return [
            f"Are the open Change Requests for **{rel}** approved and prioritised for development?  \n"
            f"   Owner: Release Manager | Target: This call",
            "Is the CCB approval cycle on track, or are pending decisions creating a timeline bottleneck?  \n"
            "   Owner: Program PMO | Target: Next call",
        ]
    return [
        f"Confirm current status for **{item}** and assign an owner for resolution.  \n"
        f"   Owner: Team Lead | Target: This call",
    ]


# ---------------------------------------------------------------------------
# JIRA pressure → synthetic finding dicts
# ---------------------------------------------------------------------------

def _build_jira_pressure_findings(pressure_rows: list[dict]) -> list[dict]:
    """Generate findings from JIRA pressure data (same shape as implicit risk rows)."""
    findings = []
    for p in pressure_rows:
        rel        = p.get("ipp_release", "")
        ft         = _int(p.get("features_total"))
        fl         = _int(p.get("features_late_stage"))
        bugs_open  = _int(p.get("bugs_open"))
        bugs_crit  = _int(p.get("bugs_critical_open"))
        cr_open    = _int(p.get("cr_open"))
        raid_open  = _int(p.get("raid_open"))
        raid_esc   = _int(p.get("raid_escalated"))
        fv         = p.get("jira_fix_version", "")

        if bugs_crit >= _BUG_CRITICAL_FOCUS:
            findings.append({
                "signal_type": "JIRA_CRITICAL_BUGS", "severity": "HIGH", "release": rel,
                "description": (
                    f"{bugs_crit} critical or blocker defect(s) remain open against {fv} "
                    f"({bugs_open} total open defects). Critical defects at this stage risk "
                    f"release stability and may trigger a go/no-go decision."
                ),
            })
        if raid_esc >= _RAID_ESCALATED_FOCUS:
            findings.append({
                "signal_type": "JIRA_ESCALATED_RAID", "severity": "HIGH", "release": rel,
                "description": (
                    f"{raid_esc} RAID item(s) in Escalated status against {fv}. "
                    f"Escalated items require leadership attention and may be blocking delivery "
                    f"or introducing unresolved program risk."
                ),
            })
        if ft > 0 and fl == 0:
            others = f" Combined with {bugs_open} open defect(s) and {cr_open} open CR(s)." if (bugs_open or cr_open) else ""
            findings.append({
                "signal_type": "JIRA_ALL_EARLY_PIPELINE", "severity": "MEDIUM", "release": rel,
                "description": (
                    f"{ft} feature(s) are tagged to {fv} and none have entered SIT or UAT testing.{others} "
                    f"The entire feature pipeline remains pre-testing, which may compress the test "
                    f"window if the release target is approaching."
                ),
            })
        if cr_open >= _CR_HIGH_FOCUS:
            findings.append({
                "signal_type": "JIRA_HIGH_CR_QUEUE", "severity": "MEDIUM", "release": rel,
                "description": (
                    f"{cr_open} Change Request(s) are open or pending approval against {fv}. "
                    f"A high-volume CR queue at this stage can signal scope drift or delayed "
                    f"decisions that compress development and testing time."
                ),
            })
        if bugs_open >= _BUG_HIGH_WATCH and bugs_crit == 0:
            findings.append({
                "signal_type": "JIRA_HIGH_BUG_PRESSURE", "severity": "MEDIUM", "release": rel,
                "description": (
                    f"{bugs_open} open defect(s) are recorded against {fv} (none critical). "
                    f"A growing defect backlog against an active release warrants tracking to "
                    f"ensure resolution pace does not compress the test window."
                ),
            })
        if raid_open >= _RAID_HIGH_WATCH and raid_esc == 0:
            findings.append({
                "signal_type": "JIRA_HIGH_RAID_PRESSURE", "severity": "MEDIUM", "release": rel,
                "description": (
                    f"{raid_open} open RAID item(s) (risks, issues, actions, decisions combined) "
                    f"are recorded against {fv}. High RAID volume against an active release "
                    f"increases overall delivery uncertainty."
                ),
            })
        if _CR_WATCH <= cr_open < _CR_HIGH_FOCUS:
            findings.append({
                "signal_type": "JIRA_CR_QUEUE", "severity": "LOW", "release": rel,
                "description": (
                    f"{cr_open} Change Request(s) pending approval against {fv}. "
                    f"Monitor for approval delays that could affect the delivery schedule."
                ),
            })

    findings.sort(key=lambda f: (_SEV_ORDER.get(f["severity"], 9), f["release"]))
    return findings


# ---------------------------------------------------------------------------
# Brief section builders
# ---------------------------------------------------------------------------

def _build_focus_section(focus_items: list) -> str:
    if not focus_items:
        return "_No items requiring a decision at this call._\n"
    lines = []
    for i, f in enumerate(focus_items, 1):
        rel  = f.get("release", "")
        sev  = f.get("severity", "")
        sig  = f.get("signal_type", "")
        src  = "JIRA" if sig.startswith("JIRA_") else "IPP"
        label = _signal_label(sig)
        ms   = f.get("project_milestone", "") or f.get("activity", "")

        lines.append(f"### {i}. {label}")
        lines.append(f"**Priority:** {sev} | **Release:** {rel} | **Source:** {src} data")
        lines.append("")
        lines.append(f"**Situation:** {f.get('description', '')}")
        lines.append("")
        if ms:
            lines.append(f"**Activity:** {ms}")
            lines.append("")
        lines.append("**Discussion points:**")
        lines.append("")
        for dp_i, dp in enumerate(_decision_points(f), 1):
            lines.append(f"{dp_i}. {dp}")
        lines.append("")
        action = _recommended_action(sig)
        lines.append(f"**Recommended action:** {action}")
        lines.append("")
        if i < len(focus_items):
            lines.append("---")
            lines.append("")
    return "\n".join(lines)


def _build_watch_section(watch_items: list) -> str:
    if not watch_items:
        return "_No items for active monitoring this week._\n"
    lines = []
    for f in watch_items:
        rel = f.get("release", "")
        sig = f.get("signal_type", "")
        src = "JIRA" if sig.startswith("JIRA_") else "IPP"
        label = _signal_label(sig)
        lines.append(f"**{label}** — {rel} *(Source: {src})*")
        lines.append(f"Observation: {f.get('description', '')}")
        lines.append(f"Watch for: {_watch_condition(sig)}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _build_pulse_section(momentum_rows: list, pressure_index: dict) -> str:
    if not momentum_rows:
        return "_No momentum data available._\n"

    lines = []
    lines.append(
        "| Release | IPP Completion | Trend | Active MS"
        " | Features (done/total · in testing) | Open Defects | Open CRs | Open RAID |"
    )
    lines.append(
        "|---------|---------------|-------|----------"
        "|------------------------------------|--------------|----------|-----------|"
    )
    for r in sorted(momentum_rows, key=lambda x: x.get("release", "")):
        rel       = r.get("release", "")
        pct       = r.get("completion_pct", "")
        trend     = r.get("trend", "no_prior_data")
        trend_lbl = _TREND_TEXT.get(trend, trend)
        total     = int(r.get("milestone_total", 0) or 0)
        terminal  = int(r.get("milestone_terminal", 0) or 0)
        active    = total - terminal
        try:
            pct_str = f"{float(pct):.0f}%"
        except (ValueError, TypeError):
            pct_str = "—"

        p = pressure_index.get(rel)
        if p:
            ft  = _int(p.get("features_total"))
            fd  = _int(p.get("features_done"))
            fl  = _int(p.get("features_late_stage"))
            bug = _int(p.get("bugs_open"))
            cr  = _int(p.get("cr_open"))
            raid= _int(p.get("raid_open"))
            resc= _int(p.get("raid_escalated"))
            feat_cell = f"{fd}/{ft} ({fl} in testing)" if ft else "—"
            bug_cell  = str(bug) if (bug or _int(p.get("bugs_done"))) else "—"
            cr_cell   = str(cr)  if (cr  or _int(p.get("cr_implemented"))) else "—"
            raid_note = " (escalated)" if resc else ""
            raid_cell = f"{raid}{raid_note}" if raid else "—"
        else:
            feat_cell = bug_cell = cr_cell = raid_cell = "—"

        lines.append(
            f"| {rel} | {pct_str} | {trend_lbl} | {active}"
            f" | {feat_cell} | {bug_cell} | {cr_cell} | {raid_cell} |"
        )

    lines.append("")
    lines.append(
        "_Features: done count reflects JIRA fix_version attribution; "
        "in testing = UAT/SIT. Defects, CRs, and RAID show open items only._"
    )
    return "\n".join(lines) + "\n"


def _build_at_risk_summary(at_risk_rows: list) -> str:
    if not at_risk_rows:
        return "_No explicitly flagged items._\n"
    by_release: dict = {}
    for r in at_risk_rows:
        rel = r.get("release", "")
        by_release[rel] = by_release.get(rel, 0) + 1
    lines = []
    for rel, cnt in sorted(by_release.items(), key=lambda x: -x[1]):
        lines.append(f"- **{rel}**: {cnt} item(s) flagged At Risk or overdue in the IPP")
    return "\n".join(lines) + "\n"


def _build_accountability_summary(acct_rows: list) -> str:
    if not acct_rows:
        return "_No unowned active milestones._\n"
    by_release: dict = {}
    for r in acct_rows:
        rel = r.get("release", "")
        if int(r.get("depth_level", 0) or 0) == 2:
            by_release[rel] = by_release.get(rel, 0) + 1
    if not by_release:
        return "_No unowned active milestones._\n"
    lines = []
    for rel, cnt in sorted(by_release.items(), key=lambda x: -x[1]):
        lines.append(f"- **{rel}**: {cnt} active milestone(s) with no assigned owner")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Brief assembly
# ---------------------------------------------------------------------------

def build_brief(
    as_of: str,
    focus_items: list,
    watch_items: list,
    momentum_rows: list,
    pressure_index: dict,
    at_risk_rows: list,
    acct_rows: list,
    client: str,
    account: str,
) -> str:
    total_findings = len(focus_items) + len(watch_items)
    high_count     = sum(1 for f in focus_items + watch_items if f.get("severity") == "HIGH")
    jira_count     = sum(1 for f in focus_items + watch_items
                         if f.get("signal_type", "").startswith("JIRA_"))
    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    lines = [
        "<!-- PI Enablement Lite — Program Delivery Brief -->",
        "",
        "# IPP Weekly Review — Program Delivery Brief",
        f"**Program:** {client} / {account}  |  **Date:** {as_of}  |  **Classification:** Internal Use Only",
        (f"**Signals:** {total_findings} total "
         f"({high_count} HIGH · {jira_count} JIRA-sourced · "
         f"{total_findings - jira_count} IPP-sourced)"),
        "",
        "> **Purpose:** This brief is structured to anchor the weekly IPP review call around decisions "
        "and confirmations required from owners. Items in Section 1 require a response or confirmation "
        "at this call. Section 2 items are under active monitoring and will escalate if the stated "
        "watch condition is met. Section 3 is the consent agenda — no discussion required unless "
        "an item is challenged.",
        "",
        "---",
        "",
        "## SECTION 1 — Decision Items",
        "*(Response required at this call)*",
        "",
        _build_focus_section(focus_items),
        "",
        "---",
        "",
        "## SECTION 2 — Active Monitoring",
        "*(No action required today — see watch conditions for escalation triggers)*",
        "",
        _build_watch_section(watch_items),
        "---",
        "",
        "## SECTION 3 — Release Status",
        "*(Consent agenda — confirm as-is unless challenged)*",
        "",
        _build_pulse_section(momentum_rows, pressure_index),
        "",
        "### Explicitly Flagged — At Risk or Overdue",
        "",
        _build_at_risk_summary(at_risk_rows),
        "",
        "### Unowned Active Milestones",
        "",
        _build_accountability_summary(acct_rows),
        "",
        "---",
        f"*Generated {gen_ts} by PI Enablement Lite / ss_brief.py*",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root    = os.path.abspath(args.root)
    cfg     = load_ss_config(root)
    client  = cfg.get("client",  "unknown_client")
    account = cfg.get("account", "unknown_account")
    c_tok   = safe_token(client)
    a_tok   = safe_token(account)

    focus_limit = getattr(args, "focus_limit", _DEFAULT_FOCUS_LIMIT)
    as_of = getattr(args, "as_of", None) or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    consumer_dir = os.path.join(root, "outputs", "consumer")
    cross_dir    = os.path.join(os.path.dirname(root), "cross_source", "outputs", "consumer")

    print(f"[ss_brief] root={root}")
    print(f"[ss_brief] client={client!r}  account={account!r}  as_of={as_of}")

    implicit_risk  = _load_implicit_risk(consumer_dir, c_tok, a_tok)
    momentum       = _load_momentum(consumer_dir, c_tok, a_tok)
    at_risk        = _load_at_risk(consumer_dir, c_tok, a_tok)
    accountability = _load_accountability(consumer_dir, c_tok, a_tok)
    jira_pressure  = _load_jira_pressure(cross_dir, c_tok, a_tok)
    pressure_idx   = _pressure_index(jira_pressure)

    print(f"[ss_brief] {len(implicit_risk)} implicit risk signals, {len(momentum)} releases, "
          f"{len(at_risk)} at-risk rows, {len(accountability)} accountability gaps, "
          f"{len(jira_pressure)} JIRA pressure rows")

    jira_findings = _build_jira_pressure_findings(jira_pressure)
    print(f"[ss_brief] JIRA findings: {len(jira_findings)} "
          f"({sum(1 for f in jira_findings if f['severity']=='HIGH')} HIGH, "
          f"{sum(1 for f in jira_findings if f['severity']=='MEDIUM')} MEDIUM, "
          f"{sum(1 for f in jira_findings if f['severity']=='LOW')} LOW)")

    all_findings = sorted(
        implicit_risk + jira_findings,
        key=lambda f: (
            _SEV_ORDER.get(f.get("severity", "LOW"), 9),
            f.get("release", ""),
            f.get("signal_type", ""),
        ),
    )

    focus_items = [f for f in all_findings if f.get("severity") == "HIGH"][:focus_limit]
    watch_items = [f for f in all_findings if f not in focus_items]

    if len(focus_items) < focus_limit:
        remaining    = focus_limit - len(focus_items)
        medium_items = [f for f in all_findings
                        if f.get("severity") == "MEDIUM" and f not in focus_items][:remaining]
        focus_items += medium_items
        watch_items  = [f for f in all_findings if f not in focus_items]

    print(f"[ss_brief] Focus items: {len(focus_items)}, Watch items: {len(watch_items)}")

    brief_text = build_brief(
        as_of=as_of,
        focus_items=focus_items,
        watch_items=watch_items,
        momentum_rows=momentum,
        pressure_index=pressure_idx,
        at_risk_rows=at_risk,
        acct_rows=accountability,
        client=client,
        account=account,
    )

    briefs_dir  = os.path.join(root, "outputs", "briefs")
    os.makedirs(briefs_dir, exist_ok=True)

    dated_name  = f"ss_brief_{c_tok}_{a_tok}_{as_of.replace('-','')}.md"
    latest_name = f"ss_brief_latest_{c_tok}_{a_tok}.md"
    dated_path  = os.path.join(briefs_dir, dated_name)
    latest_path = os.path.join(briefs_dir, latest_name)

    with open(dated_path, "w", encoding="utf-8") as fh:
        fh.write(brief_text)
    shutil.copy2(dated_path, latest_path)

    print(f"[ss_brief] Brief written → {dated_name}")
    print(f"[ss_brief] Latest copy  → {latest_name}")

    return {
        "as_of":         as_of,
        "focus_count":   len(focus_items),
        "watch_count":   len(watch_items),
        "jira_findings": len(jira_findings),
        "brief_path":    dated_path,
        "latest_path":   latest_path,
        "status":        "success",
    }


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Generate the weekly IPP pre-call delivery brief.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module.",
    )
    p.add_argument(
        "--focus-limit", type=int, default=_DEFAULT_FOCUS_LIMIT, dest="focus_limit",
        help=f"Max items in the Decision section (default: {_DEFAULT_FOCUS_LIMIT}).",
    )
    p.add_argument(
        "--as-of", default="", dest="as_of",
        help="Override the 'as of' date in the brief (YYYY-MM-DD). Defaults to today.",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[ss_brief] Done.  Status: {result['status']}")
    except Exception as exc:
        print(f"\n[ss_brief] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
