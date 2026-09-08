"""
generate_structural_findings.py — Deterministic intelligence generation
================================================================================
Replaces hand-authored (Claude-session) findings for the structural,
mechanically-detectable categories with output computed directly from SQL.

Why this exists
----------------
intelligence_latest.json was previously hand-written by a Claude Code session
reading the DB and typing out findings + an `issue_filter` per finding. That
meant "fresh insights every day" actually required a human to open a session
and ask for a regeneration — nothing in the pipeline could do it unattended.
It also meant an `issue_filter` could silently go stale: the finding gets
rewritten to be about a new person/release/theme, but the filter underneath
it still searches for whatever the *previous* version was about (see
validate_intelligence.py check #5, added after exactly this failure mode was
demonstrated).

This script removes that dependency for everything that's actually
mechanical: concentration risk, unowned escalations, stale decisions, and
per-release stage bottlenecks. Each finding's `issue_filter` is derived from
the exact same query parameters used to compute the finding, so it is
*structurally* impossible for them to drift apart — there's no separate
"remember to update the filter" step because there's no separate step at all.

What this does NOT replace
---------------------------
Findings that require noticing a pattern nobody queried for — e.g. "a Quality
Category field is being removed across 5 unrelated systems with no shared
cutover date" — came from a human/Claude actually reading feature summaries
and connecting them. No SQL query template produces that. Those stay as
occasional manual additions (see `manual_findings` merge below), each dated,
so the page never implies a manually-discovered insight is fresher than it
is.

Usage
-----
    python exec_report/scripts/generate_structural_findings.py --root .
    python exec_report/scripts/generate_structural_findings.py --root . --dry-run

Exit codes: 0 = wrote file, 1 = error, matches project convention.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

_DB_REL = "shared/db/reporting.db"
_PAYLOAD_DIR = "exec_report/outputs/payloads"
_INTELLIGENCE_REL = "exec_report/outputs/payloads/intelligence_latest.json"

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]

_FUNNEL_STAGE_MAP = {
    "Backlog": "backlog", "New": "backlog", "To Do": "backlog",
    "Refinement": "backlog", "Analysis": "backlog", "Plan": "backlog",
    "In Progress": "in_progress", "Ready for Development": "in_progress",
    "Assessment": "in_progress", "Review": "in_progress",
    "Workstream Review": "in_progress", "Endorser Review": "in_progress",
    "Ready for SIT": "sit", "SIT Testing": "sit",
    "UAT Testing": "uat", "Test": "uat",
    "Done": "done", "Done / Change Implemented": "done",
}
_STAGE_LABELS = {"backlog": "Backlog", "in_progress": "In Progress", "sit": "SIT", "uat": "UAT", "done": "Done"}


def _find_root(start: str = ".") -> Path:
    p = Path(start).resolve()
    for candidate in [p, *p.parents]:
        if (candidate / "run_pipeline.ps1").exists():
            return candidate
    return p


def _db_conn(root: Path) -> Optional[sqlite3.Connection]:
    db = root / _DB_REL
    if not db.exists():
        return None
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _load_payload(root: Path) -> dict:
    payload_dir = root / _PAYLOAD_DIR
    if not payload_dir.exists():
        return {}
    files = sorted(payload_dir.glob("exec_report_payload_*.json"), reverse=True)
    if not files:
        return {}
    try:
        return json.loads(files[0].read_text(encoding="utf-8"))
    except Exception:
        return {}


def _release_map(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """ipp_release -> jira_fix_version for the given releases."""
    placeholders = ",".join("?" for _ in releases)
    rows = conn.execute(
        f"SELECT ipp_release, jira_fix_version FROM release_mapping WHERE ipp_release IN ({placeholders})",
        releases,
    ).fetchall()
    return {r["ipp_release"]: r["jira_fix_version"] for r in rows}


def _funnel_by_release(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """release -> {backlog, in_progress, sit, uat, done, total}, real JIRA-status counts."""
    placeholders = ",".join("?" for _ in releases)
    rows = conn.execute(f"""
        SELECT rm.ipp_release AS release_name, ifv.status, COUNT(*) AS n
        FROM issue_fix_version ifv
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        WHERE ifv.issue_type = 'Feature' AND ifv.client = 'SW' AND ifv.account = 'BIOS'
          AND rm.ipp_release IN ({placeholders})
        GROUP BY rm.ipp_release, ifv.status
    """, releases).fetchall()
    out: dict = {}
    for r in rows:
        rel = r["release_name"]
        bucket = _FUNNEL_STAGE_MAP.get(r["status"], "other")
        d = out.setdefault(rel, {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 0, "total": 0})
        d[bucket] += r["n"]
        d["total"] += r["n"]
    return out


def _top_assignee_by_release(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """release -> [(assignee, n), ...] sorted desc, for Feature issues in SIT/Ready-for-SIT/UAT."""
    placeholders = ",".join("?" for _ in releases)
    rows = conn.execute(f"""
        SELECT rm.ipp_release AS release_name, ic.assignee AS assignee, COUNT(*) AS n
        FROM issue_fix_version ifv
        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
        JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            AND ic.client = ifv.client AND ic.account = ifv.account
        WHERE ifv.issue_type = 'Feature'
          AND ifv.status IN ('SIT Testing', 'Ready for SIT', 'UAT Testing')
          AND COALESCE(ifv.canonical_release_flag, 1) = 1
          AND ifv.client = 'SW' AND ifv.account = 'BIOS'
          AND ic.assignee IS NOT NULL AND ic.assignee != ''
          AND rm.ipp_release IN ({placeholders})
        GROUP BY rm.ipp_release, ic.assignee
        ORDER BY rm.ipp_release, n DESC
    """, releases).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["release_name"], []).append((r["assignee"], r["n"]))
    return out


# ── Finding generators ─────────────────────────────────────────────────────────
# Each returns a finding dict, or None if the release doesn't clear the
# threshold for this category. issue_filter is always built from the exact
# same variables (release/assignee/stage) used to compute the finding.

_OWNER_ROLE_BY_CATEGORY = {
    "unowned-escalations": "CCB Chair",
    "stale-decisions": "PMO Lead",
    "concentration": "Release Manager",
    "stage-bottleneck": "Release Manager",
    "milestone-overdue": "PMO Lead",
    "discovered-pattern": "Release Manager",
}


def gen_concentration_risk(release: str, fix_version: str, funnel: dict, top_assignees: list) -> Optional[dict]:
    f = funnel.get(release)
    if not f or f["total"] == 0 or not top_assignees:
        return None
    sit_uat_total = f["sit"] + f["uat"]
    if sit_uat_total == 0:
        return None
    top_name, top_n = top_assignees[0]
    share = top_n / f["total"]
    if share < 0.20:
        return None
    sev = "CRITICAL" if share >= 0.30 else "WARNING"
    return {
        "id": f"auto-conc-{fix_version}",
        "severity": sev,
        "title": f"{release}: one person ({top_name}) is assigned {top_n} of {f['total']} features ({share:.0%})",
        "body": (
            f"{top_name} is assigned {top_n} of {release}'s {f['total']} features currently in SIT, "
            f"Ready for SIT, or UAT Testing — {share:.0%} of the release's total scope. No single person "
            f"can clear that share of a release alone without help."
        ),
        "release": release,
        "metric": f"{top_name}: {top_n} of {f['total']} features ({share:.0%})",
        "action": f"Assess whether {top_name}'s {release} queue can be redistributed or given additional support before the release gate.",
        "evidence_items": [
            {"label": f"{release} features in SIT/Ready-for-SIT/UAT", "detail": f"{sit_uat_total} of {f['total']}", "tag": "bottleneck"},
            {"label": f"{top_name} — assigned features in this set", "detail": f"{top_n} ({share:.0%} of release)", "tag": "concentration"},
        ],
        "issue_filter": {"release": fix_version, "q": top_name, "type": "Feature"},
        "auto_generated": True,
        "category": "concentration",
    }


def gen_stage_bottleneck(release: str, fix_version: str, funnel: dict) -> Optional[dict]:
    f = funnel.get(release)
    if not f or f["total"] == 0:
        return None
    candidates = [(k, f[k]) for k in ("in_progress", "sit", "uat")]
    stage, n = max(candidates, key=lambda kv: kv[1])
    share = n / f["total"]
    if share < 0.35:
        return None
    label = _STAGE_LABELS[stage]
    return {
        "id": f"auto-stage-{fix_version}",
        "severity": "WARNING",
        "title": f"{release}: {label} holds {share:.0%} of the release ({n} of {f['total']} features)",
        "body": (
            f"{n} of {release}'s {f['total']} features ({share:.0%}) are sitting in {label}. "
            f"When one stage holds more than a third of a release's remaining scope, that stage — "
            f"not overall scope — is the thing determining whether the release date holds."
        ),
        "release": release,
        "metric": f"{n} of {f['total']} features in {label} ({share:.0%})",
        "action": f"Confirm {label} throughput/capacity for {release} this week — this is the stage the release date now depends on.",
        "evidence_items": [
            {"label": f"{release} features in {label}", "detail": f"{n} of {f['total']} ({share:.0%})", "tag": "bottleneck"},
        ],
        "issue_filter": {"release": fix_version, "type": "Feature"},
        "auto_generated": True,
        "category": "stage-bottleneck",
    }


def gen_unowned_escalations(payload: dict) -> Optional[dict]:
    er = payload.get("escalation_radar", {})
    items = er.get("escalate_to_ccb", [])
    unowned = [i for i in items if not (i.get("owner") or "").strip()]
    if not unowned:
        return None
    unowned.sort(key=lambda i: -(i.get("severity_score") or 0))
    top = unowned[:5]
    keys = ", ".join(i.get("issue_key", "?") for i in top)
    return {
        "id": "auto-unowned-escalations",
        "severity": "CRITICAL",
        "title": f"{len(unowned)} board-level escalation(s) have no named owner",
        "body": (
            f"{len(unowned)} item(s) flagged ESCALATE_TO_CCB have no assigned owner: {keys}"
            f"{' and others' if len(unowned) > 5 else ''}. These require an executive decision no "
            f"project team can make on its own — until someone is named accountable, review cycles alone won't move them."
        ),
        "release": None,
        "metric": f"{len(unowned)} unowned escalation(s), highest severity {top[0].get('severity_score','?')}",
        "action": "Assign a named executive owner to each unowned escalation before the next CCB session.",
        "evidence_items": [
            {"key": i.get("issue_key"), "label": i.get("summary", ""), "detail": f"Severity {i.get('severity_score','?')} · Owner: unassigned", "tag": "unowned"}
            for i in top
        ],
        "issue_filter": {"tab": "escalations"},
        "auto_generated": True,
        "category": "unowned-escalations",
    }


def gen_stale_decisions(payload: dict, threshold_days: int = 90) -> Optional[dict]:
    dn = payload.get("decisions_needed", {})
    items = dn.get("open_decisions", [])
    stale = [i for i in items if (i.get("days_overdue") or 0) >= threshold_days]
    if not stale:
        return None
    stale.sort(key=lambda i: -(i.get("days_overdue") or 0))
    top = stale[:5]
    oldest = top[0]
    return {
        "id": "auto-stale-decisions",
        "severity": "WARNING",
        "title": f"{len(stale)} open decision(s) unresolved for {threshold_days}+ days",
        "body": (
            f"The oldest open decision ({oldest.get('issue_key','?')}, {oldest.get('summary','')}) has been "
            f"open {oldest.get('days_overdue','?')} days, owned by {oldest.get('owner','Unassigned')}. "
            f"At this age these aren't pending — they're effectively abandoned, and the real risk is a "
            f"downstream dependency landing on a decision nobody actually made."
        ),
        "release": None,
        "metric": f"{oldest.get('days_overdue','?')}-day-old decision still open; {len(stale)} over {threshold_days} days unresolved",
        "action": f"Close or formally defer any decision open more than {threshold_days} days by end of this sprint.",
        "evidence_items": [
            {"key": i.get("issue_key"), "label": i.get("summary", ""), "detail": f"{i.get('days_overdue','?')} days open · {i.get('owner','Unassigned')}", "tag": "stale"}
            for i in top
        ],
        "issue_filter": {"tab": "decisions"},
        "auto_generated": True,
        "category": "stale-decisions",
    }


def _overdue_milestones_by_owner(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """release -> [(activity_owner, overdue_count), ...] sorted desc, from IPP data.
    Note: activity_owner is often a raw comma-joined multi-name string as
    recorded in Smartsheet — this reflects that faithfully rather than
    guessing how to split it."""
    placeholders = ",".join("?" for _ in releases)
    rows = conn.execute(f"""
        SELECT release, activity_owner, COUNT(*) AS n
        FROM ss_ipp_row_current
        WHERE flags LIKE '%late%' AND release IN ({placeholders})
        GROUP BY release, activity_owner
        ORDER BY release, n DESC
    """, releases).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["release"], []).append((r["activity_owner"], r["n"]))
    return out


def gen_milestone_overdue_concentration(conn: sqlite3.Connection, releases: list[str], threshold: int = 15) -> Optional[dict]:
    """Milestones aren't JIRA issues, so this finding gets no issue_filter —
    there's no honest query against issue_current that represents them."""
    by_release = _overdue_milestones_by_owner(conn, releases)
    hits = []
    for release, owners in by_release.items():
        if not owners:
            continue
        top_owner, n = owners[0]
        if n >= threshold:
            hits.append((release, top_owner, n))
    if not hits:
        return None
    hits.sort(key=lambda h: -h[2])
    total_overdue = sum(h[2] for h in hits)
    releases_str = ", ".join(sorted({h[0] for h in hits}))
    return {
        "id": "auto-milestone-overdue",
        "severity": "CRITICAL" if len(hits) > 1 else "WARNING",
        "title": f"Overdue milestone concentration across {releases_str}: {total_overdue} items on {len(hits)} release(s), same team(s) each time",
        "body": (
            "One team/owner carries the largest share of overdue milestones in more than one near-term "
            "release simultaneously: " +
            "; ".join(f"{h[1]} — {h[2]} overdue in {h[0]}" for h in hits) +
            ". A delivery that depends on the same people across multiple simultaneous releases has no "
            "slack left to absorb further slippage."
        ),
        "release": hits[0][0],
        "metric": "; ".join(f"{h[0]}: {h[2]} overdue ({h[1]})" for h in hits),
        "action": "Assess whether the overdue-carrying team's workload can be redistributed across the affected releases, or whether milestones should be descoped/deferred.",
        "evidence_items": [
            {"label": f"Overdue milestones — {h[0]}", "detail": f"{h[2]} items · {h[1]}", "tag": "overdue"}
            for h in hits
        ],
        # Intentionally no issue_filter: these are Smartsheet IPP milestones,
        # not JIRA issues — a filter here would either be misleading (an
        # unrelated query) or silently empty. See module docstring.
        "auto_generated": True,
        "category": "milestone-overdue",
    }


# ai_call is imported lazily inside generate_release_narratives so that the
# Reporting root can be added to sys.path first.  It is declared here at
# module level so tests can patch it via
# "exec_report.scripts.generate_structural_findings.ai_call".
try:
    import sys as _sys
    _rroot = str(Path(__file__).resolve().parents[2])
    if _rroot not in _sys.path:
        _sys.path.insert(0, _rroot)
    from shared.scripts.ai_client import call as ai_call  # type: ignore[assignment]
except Exception:
    ai_call = None  # type: ignore[assignment]

_HEADLINE_SYSTEM = (
    "You write executive-level release status headlines. "
    "Write ONE sentence, maximum 20 words. "
    "The sentence must make a forward-looking judgment about the release trajectory — "
    "what does the pattern of signals suggest will happen? "
    "Prohibited: system tool names (IPP, JIRA, Smartsheet, CCB, SAP) and raw metric counts. "
    "Business terms like UAT, go-live, cutover, and workstream are allowed. "
    "If the data is insufficient for a meaningful judgment, respond with exactly: null"
)

_BVB_SYSTEM = (
    "You are summarizing the business value of a software release. "
    "Given a list of feature titles, write exactly 3-4 short bullets (each ≤12 words) "
    "describing what business capabilities or outcomes will be delivered. "
    "Focus on business value and user impact, not technical implementation. "
    "Output ONLY a JSON array of strings. No preamble, no explanation."
)

_RSB_SYSTEM = (
    "You are briefing a senior stakeholder on a software release. "
    "Write 4-6 bullet points covering: feature delivery standing, open bug posture, "
    "and RAID/CR status. Frame each bullet around business impact — avoid naming "
    "people or quoting specific dates. "
    "Output ONLY a JSON array of strings. No preamble."
)

_FPM_SYSTEM = (
    "You are categorizing software features by product area. "
    "Given a list of feature summaries and a set of existing product categories, "
    "assign each feature to the most fitting category. If none fits, suggest a new "
    "short category name (≤3 words). "
    "Output ONLY a JSON object mapping feature issue_key to category string. No preamble."
)

_SYNTHESIS_SYSTEM = """You are a senior delivery partner writing a daily program intelligence brief \
for the SW/BIOS ERP implementation — Oracle Cloud ERP replacing Oracle 11i across NOAM Coil \
manufacturing sites (NOAM), EMEA manufacturing and distribution sites, and LATAM distribution sites. \
Workstreams: PMI (process/manufacturing), OTI (order/transportation), ITC/Finance, STP (procurement), \
C&T (change management and training), Data. Current phase: UAT for near-term releases.

Program success means: the right business capabilities land on schedule with the user communities \
ready to adopt them. This is the anchor for what "mission critical" means.

MISSION-CRITICAL FILTER — apply before including any output item:
An item is mission critical if a program executive reading only this item would have information \
that changes their decision-making or risk exposure today. Automatically exclude:
- Governance hygiene: open ticket counts, unassigned owner fields, escalations with no named owner, \
  record ages without a stated business consequence, overdue dates presented as facts without showing \
  what capability is blocked
- x-of-y counts without a named business consequence for a specific release or capability
- Status descriptions that would be equally true for any large ERP program ("RAID items remain open", \
  "milestones are overdue", "decisions are pending")
- Conclusions that describe what the data shows rather than what it means for program success
Note: "six escalations have no named owner" does NOT pass the filter. "The six unowned escalations \
include the OSD cloud migration, which now operates 44 days past EOL and is accumulating live tax \
exposure" DOES pass — because the business consequence is named.

YOUR ANALYTICAL TASK:
1. For each near-term release, state the root cause of its current delivery status — not the metric \
that signals it, but the program-level decision, condition, or structural pattern that produced that state.
2. Identify cross-release patterns: the same root condition present across multiple releases simultaneously.
3. Apply the mission-critical filter. Remove everything that does not survive it.
4. Write conclusions from what remains. Evidence supports conclusions; it does not lead.

WRITING RULES:
executive_brief: Start from the most important program conclusion today. Never open with a capability \
inventory ("November 2026 carries X, Y, Z...") — that is table-setting, not insight. \
Paragraph 1: the root condition driving program risk, the specific capabilities affected, and why now. \
Paragraph 2: what the program state must look like for the risk to close — described factually as \
conditions, not as directives, asks, or recommendations. Do not tell leaders what to do. This is a \
status update, not a decision memo.

key_things_to_know: Four required fields per item — all must appear:
- conclusion (≤20 words): the call. What is true and why it matters. Not what the data shows.
- causal_explanation (1-2 sentences): what produced this situation — decision, condition, or structural \
pattern at the root. Not the symptom.
- business_stakes (1 sentence): what specific business capability or program outcome suffers if unresolved.
- resolution (1 sentence): the specific program condition that, when present, closes this item — \
described as a fact about program state, not a directive or ask. Example: "France e-invoicing closes \
when a resource is confirmed and the delivery sprint is planned before the statutory deadline."

why_status: Start with root cause — not a metric. "November is AT RISK because IPP is 67%" names a \
symptom, not a cause. Name the program-level condition, name the capabilities affected, close with \
what changes the verdict.

critical_item_context: root_cause is what drives the item — distinct from its consequence.

NAMING RULE: Individual names appear ONLY when they establish concentration risk that cannot be \
described without naming who holds what share. "A single assignee holds 38% of November UAT" is \
preferable to naming the individual unless the name is already public program record for this risk. \
When in doubt, describe the role or position ("the primary UAT coordinator") not the person.

PROHIBITED everywhere:
- "may", "could potentially", any hedge language
- Opening executive_brief with a capability inventory ("Release X carries A, B, C...")
- Governance hygiene items (unowned escalation counts, unnamed owner fields, overdue dates without \
  business consequence) — these fail the mission-critical filter and must be excluded
- Conclusions equally true for any large ERP program
- Restating data as insight
- Directives, asks, or recommendations ("requires X to happen", "needs a decision", "should", \
  "must", "the team should", "leadership should", "requires executive action", \
  "requires a deliberate choice")
- Banned filler words: "progressing well", "various", "some", "ongoing efforts", "as needed"
- Ticket IDs or exact dates in executive_brief or key_things_to_know conclusion/causal fields — \
  JIRA keys belong only in critical_item_context.key

Return ONLY valid JSON — no preamble, no markdown fences:
{
  "executive_brief": "<Two paragraphs separated by \\n\\n. P1: root condition, specific capabilities \
affected, why now — no capability inventory opener. P2: the program conditions that must be present \
for this risk to close — factual, no directives, no asks, no 'should/must/requires' language.>",
  "headline": "<One sharp sentence — the single most important thing today.>",
  "kpi_signals": [
    {
      "label": "<metric category>",
      "value": "<clean value: '95%' or '36 overdue' — not 'X of Y (Z%)'>",
      "signal": "<'red'|'amber'|'green'>",
      "context": "<one sentence: consequence for release outcome>",
      "related_finding": "<finding id or null>",
      "delta": "<'+6% since last run' or null>"
    }
  ],
  "key_things_to_know": [
    {
      "severity": "<'critical'|'warning'|'info'>",
      "conclusion": "<≤20 words. The call. What is true and why it matters.>",
      "causal_explanation": "<1-2 sentences. What produced this — decision, condition, or pattern. Not the symptom.>",
      "business_stakes": "<1 sentence. What capability suffers if unresolved.>",
      "resolution": "<1 sentence. What resolves this and by when the decision window closes.>",
      "related_finding": "<finding id or null>"
    }
  ],
  "why_status": {
    "<release name>": {
      "verdict": "<'AT RISK'|'WATCH'|'ON TRACK'>",
      "explanation": "<2-3 sentences. Root cause first — the program-level condition, not the metric. Capabilities affected. What changes the verdict.>"
    }
  },
  "momentum_by_release": {
    "<release name>": {
      "trajectory_verdict": "<'AT RISK'|'WATCH'|'ON TRACK'>",
      "one_line_summary": "<one sentence: business domains this release carries, what controls shipment>"
    }
  },
  "feature_highlights": [
    {
      "domain": "<business domain>",
      "count": "<integer>",
      "uat_count": "<integer>",
      "sit_count": "<integer>",
      "business_outcome": "<ONE sentence with active verb. What business capability lands when these ship.>",
      "release": "<primary release name>",
      "status_note": "<e.g. '4 of 4 in UAT'>"
    }
  ],
  "critical_item_context": [
    {
      "key": "<BDEV-XXXXX>",
      "type": "<RAID|CR|Defect>",
      "gate_at_risk": "<specific gate threatened>",
      "root_cause": "<one sentence: what is driving this item — not its consequence>",
      "consequence": "<one sentence: what happens at that gate if this stays open>",
      "blocked_work": "<brief description of what is waiting>",
      "blocks_count": "<integer>"
    }
  ]
}

kpi_signals: exactly 4. key_things_to_know: 3-5 items, each different root cause. \
why_status: one entry per near-term release that has data. feature_highlights: 2-4 domain groups. \
critical_item_context: 3-5 items."""


def _validate_synthesis(data: dict) -> list:
    errors = []
    for key in ("executive_brief", "headline", "kpi_signals", "key_things_to_know",
                "why_status", "momentum_by_release", "feature_highlights", "critical_item_context"):
        if key not in data:
            errors.append(f"Missing required key: {key}")

    # kpi_signals: exactly 4
    sigs = data.get("kpi_signals", [])
    if len(sigs) != 4:
        errors.append(f"kpi_signals must have exactly 4 items, got {len(sigs)}")
    for i, s in enumerate(sigs):
        for f in ("label", "value", "signal", "context"):
            if f not in s:
                errors.append(f"kpi_signals[{i}] missing: {f}")
        if s.get("signal") not in ("red", "amber", "green"):
            errors.append(f"kpi_signals[{i}].signal must be red/amber/green, got {s.get('signal')!r}")

    # key_things_to_know: 3-5 items with new required fields
    ktk = data.get("key_things_to_know", [])
    if not (3 <= len(ktk) <= 5):
        errors.append(f"key_things_to_know must have 3-5 items, got {len(ktk)}")
    for i, item in enumerate(ktk):
        for f in ("severity", "conclusion", "causal_explanation", "business_stakes",
                  "resolution", "related_finding"):
            if f not in item:
                errors.append(f"key_things_to_know[{i}] missing: {f}")
        conclusion = item.get("conclusion", "")
        if conclusion and len(conclusion.split()) > 25:
            errors.append(f"key_things_to_know[{i}].conclusion too long ({len(conclusion.split())} words, max 25)")

    # why_status: required, each entry needs verdict + explanation
    why = data.get("why_status", {})
    if not isinstance(why, dict) or not why:
        errors.append("why_status must be a non-empty dict with one entry per near-term release")
    else:
        for rel, ws in why.items():
            if "verdict" not in ws:
                errors.append(f"why_status['{rel}'] missing: verdict")
            if "explanation" not in ws:
                errors.append(f"why_status['{rel}'] missing: explanation")
            explanation = ws.get("explanation", "")
            if explanation and len(explanation.split()) < 20:
                errors.append(f"why_status['{rel}'].explanation too short ({len(explanation.split())} words, min 20)")

    # feature_highlights: domain and business_outcome required
    for i, fh in enumerate(data.get("feature_highlights", [])):
        for f in ("domain", "business_outcome"):
            if f not in fh:
                errors.append(f"feature_highlights[{i}] missing: {f}")

    # critical_item_context: gate_at_risk + consequence + root_cause
    for i, ci in enumerate(data.get("critical_item_context", [])):
        for f in ("gate_at_risk", "consequence", "root_cause"):
            if f not in ci:
                errors.append(f"critical_item_context[{i}] missing: {f}")

    return errors


def _ktk_fallback(findings: list) -> list:
    """Deterministic KTK from top 4 findings — used when AI synthesis is unavailable."""
    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    ranked = sorted(findings, key=lambda f: sev_rank.get(f.get("severity"), 3))
    items = [
        {
            "severity": f.get("severity", "INFO").lower(),
            "conclusion": f.get("title", ""),
            "causal_explanation": f.get("body", ""),
            "business_stakes": "",
            "resolution": f.get("action", ""),
            "related_finding": f.get("id"),
        }
        for f in ranked[:4]
    ]
    _PLACEHOLDER = {
        "severity": "info",
        "conclusion": "No additional findings at this time.",
        "causal_explanation": "",
        "business_stakes": "",
        "resolution": "",
        "related_finding": None,
    }
    while len(items) < 3:
        items.append(_PLACEHOLDER.copy())
    return items


def _why_status_fallback(releases: list, release_picture: list, findings: list) -> dict:
    """Deterministic why_status when AI synthesis is unavailable.

    Derives verdict from findings severity and explanation from health driver logic.
    """
    sev_by_release: dict[str, str] = {}
    for f in findings:
        rel = f.get("release")
        if not rel:
            continue
        sev = f.get("severity", "INFO")
        if sev == "CRITICAL":
            sev_by_release[rel] = "CRITICAL"
        elif sev == "WARNING" and sev_by_release.get(rel) != "CRITICAL":
            sev_by_release[rel] = "WARNING"

    pic_by_release = {p["release"]: p for p in release_picture}

    result = {}
    for rel in releases:
        sev = sev_by_release.get(rel, "INFO")
        if sev == "CRITICAL":
            verdict = "AT RISK"
        elif sev == "WARNING":
            verdict = "WATCH"
        else:
            verdict = "ON TRACK"

        p = pic_by_release.get(rel, {})
        done_pct = p.get("features_done_pct", 0) or 0
        signal = p.get("plan_vs_delivery_signal", "unknown")
        bugs = p.get("critical_bugs_open", 0) or 0

        parts = []
        if signal in ("significant_gap", "critical"):
            parts.append(f"delivery alignment shows a significant gap between planned and actual progress")
        if bugs > 0:
            parts.append(f"{bugs} critical defect(s) remain open")
        if done_pct < 50:
            parts.append(f"feature completion is at {done_pct:.0f}%")
        explanation = (
            f"{rel} is {verdict}. "
            + ("; ".join(parts) + "." if parts else "No critical signals detected.")
            + " Review program data for details."
        )
        result[rel] = {"verdict": verdict, "explanation": explanation}

    return result


def generate_intelligence_synthesis(
    findings: list,
    release_picture: list,
    owner_concentration: list,
    near_done_features: list,
    item_content: dict,
    milestone_gates: list,
    prev_kpi_by_label: dict,
    previous_verdict,
) -> dict | None:
    context: dict = {
        "findings": findings,
        "release_picture": release_picture,
        "owner_concentration": owner_concentration,
        "near_done_features": near_done_features,
        "item_content": item_content,
        "milestone_gates": milestone_gates,
    }
    if prev_kpi_by_label:
        context["delta_context"] = {
            "previous_kpi_signals": prev_kpi_by_label,
            "previous_verdict": previous_verdict,
        }

    analytical_task = (
        "ANALYTICAL TASK:\n"
        "Step 1 — For each near-term release in the data, state in one sentence the root cause "
        "(not the symptom) of its current delivery status.\n"
        "Step 2 — What cross-release patterns emerge from those root causes?\n"
        "Step 3 — Apply the mission-critical filter. Would a program executive reading only this "
        "conclusion have information that changes their decision-making today? If not, exclude it.\n"
        "Step 4 — Write the output JSON from your conclusions.\n\n"
        "PROGRAM DATA:\n"
    )
    user_content = analytical_task + json.dumps(context)

    try:
        from shared.scripts.shared_lib import load_ai_style_guide as _load_sg
        _style_addendum = _load_sg()
    except Exception:
        _style_addendum = ""
    _effective_system = (
        _SYNTHESIS_SYSTEM
        + ("\n\nADDITIONAL WRITING STANDARDS (apply to all output fields):\n" + _style_addendum
           if _style_addendum else "")
    )

    for attempt in range(2):
        try:
            result = ai_call(
                "intelligence_synthesis",
                [{"role": "user", "content": user_content}],
                system=_effective_system,
                thinking={"type": "enabled", "budget_tokens": 8000},
                max_tokens=16000,
            )
            raw = result.content.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
                raw = raw.rstrip().rstrip("`").rstrip()
            parsed = json.loads(raw)
            errors = _validate_synthesis(parsed)
            if not errors:
                return parsed
            retry_context = dict(context)
            retry_context["_fix_these_errors"] = errors
            user_content = analytical_task + json.dumps(retry_context)
        except Exception as exc:
            print(
                f"[generate_structural_findings] synthesis attempt {attempt + 1} failed: {exc}",
                flush=True,
            )
            if attempt == 1:
                return None

    return None


def generate_release_narratives(root: Path, run_id: str | None = None) -> dict:
    """Calls Sonnet once per active release to generate the card outcome headline.

    Reads the hub cache written by release_hub.py. Returns a dict keyed by
    release name. Returns {} if hub cache is missing or unreadable.
    """
    cache_path = root / "exec_report" / "outputs" / "release_pages" / ".hub_cache.json"
    if not cache_path.exists():
        return {}
    try:
        cache: dict = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    narratives: dict = {}
    for _key, rd in cache.items():
        release = rd.get("release", "")
        if not release:
            continue

        # Hub cache fields are flat on rd (no "update" nesting in current format)
        _upd = rd.get("update", rd)  # flat-first: try update key, fall back to rd itself
        at_risk: list = _upd.get("at_risk", [])
        accomplished: list = _upd.get("accomplished", [])
        key_ask: str | None = _upd.get("key_ask") or (rd.get("actions", [None])[0] if rd.get("actions") else None)
        # health_label not stored in cache — infer from signal presence
        health_label: str = rd.get("health_label") or ("At Risk" if at_risk else "On Track")

        payload_parts = [f"Release: {release}", f"Health status: {health_label}"]
        if at_risk:
            payload_parts.append("At-risk signals: " + "; ".join(at_risk[:3]))
        if accomplished:
            payload_parts.append("Recent accomplishments: " + "; ".join(accomplished[:2]))
        if key_ask:
            payload_parts.append(f"Key ask from program team: {key_ask}")

        messages = [{"role": "user", "content": "\n".join(payload_parts)}]

        headline: str | None = None
        try:
            if ai_call is None:
                raise RuntimeError("ai_call not available")
            result = ai_call("release_card_headline", messages, system=_HEADLINE_SYSTEM, run_id=run_id)
            if getattr(result, "ok", True):
                raw = result.content.strip().strip('"').strip("'")
                if raw.lower() == "null":
                    headline = None
                elif len(raw.split()) > 20:
                    headline = None
                else:
                    headline = raw
        except Exception:
            headline = None

        # Query features for this release for value narratives
        features_for_narr: list[dict] = []
        conn_narr = _db_conn(root)
        if conn_narr:
            try:
                frows = conn_narr.execute("""
                    SELECT ifv.issue_key, ic.summary, ifv.status_class,
                           json_extract(ic.extras_json, '$."Custom field (Product Line)"') AS product_line
                    FROM issue_fix_version ifv
                    JOIN issue_current ic ON ic.issue_key = ifv.issue_key
                    JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE ifv.issue_type = 'Feature'
                      AND rm.ipp_release = ?
                      AND ic.active_flag = 1
                      AND ifv.client = 'SW' AND ifv.account = 'BIOS'
                    LIMIT 200
                """, [release]).fetchall()
                features_for_narr = [dict(r) for r in frows]
            except Exception:
                pass
            finally:
                conn_narr.close()

        feature_summaries = [f["summary"] for f in features_for_narr if f.get("summary")]

        bvb = _generate_business_value_bullets(release, feature_summaries, run_id=run_id)

        # Pressure data for summary bullets (reuse _pressure_by_release if conn available)
        conn_p = _db_conn(root)
        pressure_data: dict = {}
        qual_data: dict = {}
        if conn_p:
            try:
                pressure_data = _pressure_by_release(conn_p, [release]).get(release, {})
                qual_data = _qual_signals(conn_p, [release]).get(release, {})
            except Exception:
                pass
            finally:
                conn_p.close()

        rsb = _generate_release_summary_bullets(
            release, features_for_narr, pressure_data, qual_data, run_id=run_id
        )

        uncategorized = [f for f in features_for_narr if not f.get("product_line")]
        existing_cats = list({f["product_line"] for f in features_for_narr if f.get("product_line")})
        fpm = _assign_product_categories(release, uncategorized, existing_cats, run_id=run_id)

        narratives[release] = {
            "headline": headline,
            "at_risk_bullets": at_risk,
            "accomplished_bullets": accomplished,
            "key_ask": key_ask,
            "business_value_bullets": bvb,
            "release_summary_bullets": rsb,
            "feature_product_map": fpm,
        }

    return narratives


def _parse_json_safe(text: str):
    """Extract JSON from text that may be wrapped in fenced code blocks."""
    import re as _re
    text = text.strip()
    m = _re.search(r'```(?:json)?\s*([\s\S]+?)\s*```', text)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        return None


def _generate_business_value_bullets(
    release: str,
    feature_summaries: list[str],
    run_id: str | None = None,
) -> list[str]:
    if not feature_summaries:
        return []
    content = f"Release: {release}\nFeatures:\n" + "\n".join(f"- {s}" for s in feature_summaries[:20])
    messages = [{"role": "user", "content": content}]
    try:
        if ai_call is None:
            return []
        result = ai_call("release_value_bullets", messages, system=_BVB_SYSTEM, run_id=run_id)
        if not getattr(result, "ok", True):
            return []
        parsed = _parse_json_safe(result.content)
        if isinstance(parsed, list):
            return [str(b).strip() for b in parsed if str(b).strip()][:4]
    except Exception:
        pass
    return []


def _generate_release_summary_bullets(
    release: str,
    features: list[dict],
    pressure: dict,
    qual: dict,
    run_id: str | None = None,
) -> list[str]:
    done = sum(1 for f in features if (f.get("status_class") or "") == "done")
    total = len(features)
    p = pressure or {}
    q = qual or {}
    content_parts = [
        f"Release: {release}",
        f"Feature delivery: {done}/{total} features done" + (f", {total-done} in flight" if total > done else ""),
        f"Open critical bugs: {p.get('bugs_critical_open', 0)}",
        f"Open CRs: {p.get('cr_open', 0)}, Escalated RAID: {p.get('raid_escalated', 0)}",
        f"IPP completion: {q.get('ipp_completion_pct', 0):.0f}%, delivery done: {q.get('jira_done_pct', 0):.0f}%",
    ]
    messages = [{"role": "user", "content": "\n".join(content_parts)}]
    try:
        if ai_call is None:
            return []
        result = ai_call("release_summary_bullets", messages, system=_RSB_SYSTEM, run_id=run_id)
        if not getattr(result, "ok", True):
            return []
        parsed = _parse_json_safe(result.content)
        if isinstance(parsed, list):
            return [str(b).strip() for b in parsed if str(b).strip()][:6]
    except Exception:
        pass
    return []


_TAXONOMY_SYSTEM = (
    "You are defining product area categories for a software ERP release. "
    "Given a sample of feature titles, return a JSON array of 5-10 short category names (2-4 words each) "
    "that cover the functional areas represented. Be specific to the domain, not generic. "
    "Output ONLY a JSON array of strings. No preamble."
)

_CLASSIFY_SYSTEM = (
    "You are classifying software features into product area categories. "
    "Given a taxonomy of categories and a list of features, assign each feature to the best-matching category. "
    "Use ONLY the categories provided. "
    "Output ONLY a JSON object mapping issue_key to category name. No preamble."
)


def _assign_product_categories(
    release: str,
    uncategorized: list[dict],
    existing_categories: list[str],
    run_id: str | None = None,
) -> dict[str, str]:
    """Returns {issue_key: category} for all uncategorized features using a two-pass approach:
    1. Build taxonomy from a sample of features (or reuse existing_categories)
    2. Classify all features in batches of 50 against the taxonomy
    """
    if not uncategorized or ai_call is None:
        return {}

    # Pass 1: establish taxonomy
    if existing_categories:
        taxonomy = existing_categories
    else:
        sample_lines = "\n".join(f"- {f.get('summary','')}" for f in uncategorized[:30])
        try:
            result = ai_call("feature_taxonomy", [{"role": "user", "content": f"Release: {release}\nFeatures:\n{sample_lines}"}],
                             system=_TAXONOMY_SYSTEM, run_id=run_id)
            if getattr(result, "ok", True):
                parsed = _parse_json_safe(result.content)
                taxonomy = parsed if isinstance(parsed, list) else []
            else:
                taxonomy = []
        except Exception:
            taxonomy = []
        if not taxonomy:
            return {}

    cats_str = ", ".join(str(c) for c in taxonomy)

    # Pass 2: classify in batches of 50
    output: dict[str, str] = {}
    for i in range(0, len(uncategorized), 50):
        batch = uncategorized[i:i + 50]
        lines = "\n".join(f"{f['issue_key']}: {f.get('summary','')}" for f in batch)
        content = f"Categories: {cats_str}\n\nFeatures:\n{lines}"
        try:
            result = ai_call("feature_product_map", [{"role": "user", "content": content}],
                             system=_CLASSIFY_SYSTEM, run_id=run_id)
            if not getattr(result, "ok", True):
                continue
            parsed = _parse_json_safe(result.content)
            if isinstance(parsed, dict):
                output.update({k: str(v) for k, v in parsed.items() if k and v})
        except Exception:
            continue

    return output


# ── Delivery-intelligence DB helpers ─────────────────────────────────────────

def _pressure_by_release(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """ipp_release -> pressure metrics from cs_jira_release_pressure (latest run_ts)."""
    placeholders = ",".join("?" for _ in releases)
    try:
        rows = conn.execute(f"""
            SELECT ipp_release, features_total, features_done, features_done_pct,
                   features_late_stage, bugs_critical_open, cr_open, raid_escalated
            FROM cs_jira_release_pressure
            WHERE client='SW' AND account='BIOS'
              AND ipp_release IN ({placeholders})
              AND run_ts = (SELECT MAX(run_ts) FROM cs_jira_release_pressure
                            WHERE client='SW' AND account='BIOS')
        """, releases).fetchall()
    except Exception:
        return {}
    return {r["ipp_release"]: dict(r) for r in rows}


def _qual_signals(conn: sqlite3.Connection, releases: list[str]) -> dict:
    """ipp_release -> qualification signals from the latest view."""
    placeholders = ",".join("?" for _ in releases)
    try:
        rows = conn.execute(f"""
            SELECT ipp_release, signal, ipp_completion_pct, jira_done_pct,
                   delta_pct, ipp_at_risk
            FROM cross_source_qualification_latest
            WHERE client='SW' AND account='BIOS'
              AND ipp_release IN ({placeholders})
        """, releases).fetchall()
    except Exception:
        return {}
    return {r["ipp_release"]: dict(r) for r in rows}


def _near_done_features(conn: sqlite3.Connection, releases: list[str], limit: int = 15) -> list[dict]:
    """Features in UAT or SIT — closest to the finish line across near-term releases."""
    placeholders = ",".join("?" for _ in releases)
    try:
        rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ifv.status, ic.assignee, rm.ipp_release
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
                AND ic.client = ifv.client AND ic.account = ifv.account
            WHERE ifv.issue_type = 'Feature'
              AND ifv.status IN ('UAT Testing', 'SIT Testing', 'Ready for SIT')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({placeholders})
            ORDER BY
              CASE ifv.status
                WHEN 'UAT Testing' THEN 1 WHEN 'SIT Testing' THEN 2
                WHEN 'Ready for SIT' THEN 3 ELSE 4 END,
              ic.updated_at DESC
            LIMIT ?
        """, [*releases, limit]).fetchall()
    except Exception:
        return []
    features = [
        {**dict(r), "description": None, "blocker_warning": None}
        for r in rows
    ]

    # Enrich with description from extras_json
    keys = [f["issue_key"] for f in features]
    if keys:
        kp = ",".join("?" * len(keys))
        try:
            desc_rows = conn.execute(
                f"SELECT issue_key, json_extract(extras_json, '$.description') FROM issue_current"
                f" WHERE issue_key IN ({kp}) AND client='SW' AND account='BIOS'",
                keys,
            ).fetchall()
            desc_map = {r[0]: (r[1] or "")[:300] or None for r in desc_rows}
            for f in features:
                f["description"] = desc_map.get(f["issue_key"])
        except Exception:
            pass  # extras_json column absent in older DBs — leave description as None

        # Enrich with open blockers
        blockers = _open_blockers_for_issues(conn, keys)
        for f in features:
            bl = blockers.get(f["issue_key"], [])
            if bl:
                b = bl[0]
                f["blocker_warning"] = f"Blocked by {b['key']} — {b['summary']}"

    return features


def _critical_open_issues(conn: sqlite3.Connection, releases: list[str], limit: int = 12) -> list[dict]:
    """Critical/high-priority open CRs and Defects across near-term releases."""
    placeholders = ",".join("?" for _ in releases)
    try:
        rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ic.priority, ifv.issue_type,
                   ifv.status, ic.assignee, rm.ipp_release
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
                AND ic.client = ifv.client AND ic.account = ifv.account
            WHERE ifv.issue_type IN ('Change Request', 'Defect', 'Bug')
              AND ic.priority IN ('Critical', 'Highest', '1 - Critical', '2 - High', 'High')
              AND ifv.status NOT IN (
                  'Done', 'Done / Change Implemented', 'Closed', 'Resolved', 'Rejected'
              )
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({placeholders})
            ORDER BY
              CASE ic.priority
                WHEN 'Critical' THEN 1 WHEN 'Highest' THEN 1 WHEN '1 - Critical' THEN 1
                WHEN '2 - High' THEN 2 WHEN 'High' THEN 2 ELSE 3 END
            LIMIT ?
        """, [*releases, limit]).fetchall()
    except Exception:
        return []
    items = [
        {**dict(r), "description": None, "blocks_count": 0}
        for r in rows
    ]

    keys = [i["issue_key"] for i in items]
    if keys:
        kp = ",".join("?" * len(keys))

        # Description from extras_json
        try:
            desc_rows = conn.execute(
                f"SELECT issue_key, json_extract(extras_json, '$.description') FROM issue_current"
                f" WHERE issue_key IN ({kp}) AND client='SW' AND account='BIOS'",
                keys,
            ).fetchall()
            desc_map = {r[0]: (r[1] or "")[:300] or None for r in desc_rows}
            for i in items:
                i["description"] = desc_map.get(i["issue_key"])
        except Exception:
            pass  # extras_json column absent in older DBs — leave description as None

        # Downstream blocks count
        blocked = _downstream_blocked_by_issues(conn, keys)
        for i in items:
            i["blocks_count"] = blocked.get(i["issue_key"], 0)

    return items


def _synthesis_item_content(
    payload: dict, conn: sqlite3.Connection, releases: list
) -> dict:
    """Full item content for synthesis: escalated RAIDs (from payload),
    open CRs, and critical/P1 defects (both from DB) per release."""
    # ── Escalated RAIDs from payload (already rich: summary, owner, situation) ──
    raw_raids = (payload.get("escalation_radar") or {}).get("escalate_to_ccb") or []
    escalated_raids = [
        {
            "issue_key": r.get("issue_key", ""),
            "summary": r.get("summary", ""),
            "owner": r.get("owner", ""),
            "status": r.get("status", ""),
            "situation": r.get("brief_situation") or r.get("situation") or "",
        }
        for r in raw_raids[:5]
    ]

    open_crs: dict = {}
    critical_defects: dict = {}

    if not releases:
        return {"escalated_raids": escalated_raids, "open_crs": open_crs, "critical_defects": critical_defects}

    kp = ",".join("?" * len(releases))

    # ── Open CRs: up to 3 per release, age from first issue_history record ───
    try:
        cr_rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ic.assignee AS owner,
                   ifv.status, rm.ipp_release,
                   CAST(
                       (julianday('now') - julianday(MIN(ih.valid_from_utc)))
                   AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic
                ON ic.issue_key = ifv.issue_key
               AND ic.client = ifv.client AND ic.account = ifv.account
            LEFT JOIN issue_history ih
                ON ih.issue_key = ifv.issue_key
               AND ih.client = ifv.client AND ih.account = ifv.account
               AND ih.active_flag = 1
            WHERE ifv.issue_type = 'Change Request'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({kp})
            GROUP BY ifv.issue_key, ic.summary, ic.assignee, ifv.status, rm.ipp_release
            ORDER BY rm.ipp_release, age_days DESC
        """, releases).fetchall()
        seen: dict = {}
        for r in cr_rows:
            rel = r["ipp_release"]
            if seen.get(rel, 0) >= 3:
                continue
            open_crs.setdefault(rel, []).append({
                "issue_key": r["issue_key"],
                "summary": r["summary"] or "",
                "owner": r["owner"] or "",
                "status": r["status"] or "",
                "age_days": r["age_days"] or 0,
            })
            seen[rel] = seen.get(rel, 0) + 1
    except Exception:
        pass

    # ── Critical/P1 defects: up to 5 per release, P1 first then P2 by age ──
    try:
        def_rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ic.priority,
                   ic.assignee AS owner, rm.ipp_release,
                   CAST(
                       (julianday('now') - julianday(MIN(ih.valid_from_utc)))
                   AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic
                ON ic.issue_key = ifv.issue_key
               AND ic.client = ifv.client AND ic.account = ifv.account
            LEFT JOIN issue_history ih
                ON ih.issue_key = ifv.issue_key
               AND ih.client = ifv.client AND ih.account = ifv.account
               AND ih.active_flag = 1
            WHERE ifv.route_bucket = 'defect'
              AND ic.priority IN (
                  'Critical','Highest','1 - Critical','Blocker','High','2 - High'
              )
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({kp})
            GROUP BY ifv.issue_key, ic.summary, ic.priority, ic.assignee, rm.ipp_release
            ORDER BY rm.ipp_release,
                     CASE ic.priority
                       WHEN 'Critical' THEN 1 WHEN 'Highest' THEN 1
                       WHEN '1 - Critical' THEN 1 WHEN 'Blocker' THEN 1
                       WHEN 'High' THEN 2 WHEN '2 - High' THEN 2
                       ELSE 3 END,
                     age_days DESC
        """, releases).fetchall()
        seen2: dict = {}
        for r in def_rows:
            rel = r["ipp_release"]
            if seen2.get(rel, 0) >= 5:
                continue
            critical_defects.setdefault(rel, []).append({
                "issue_key": r["issue_key"],
                "summary": r["summary"] or "",
                "priority": r["priority"] or "",
                "owner": r["owner"] or "",
                "age_days": r["age_days"] or 0,
            })
            seen2[rel] = seen2.get(rel, 0) + 1
    except Exception:
        pass

    return {
        "escalated_raids": escalated_raids,
        "open_crs": open_crs,
        "critical_defects": critical_defects,
    }


# ── Task-3 enrichment helpers ──────────────────────────────────────────────────

_DONE_STATUSES = (
    "Done", "Done / Change Implemented", "Closed", "Resolved", "Rejected"
)


def _open_blockers_for_issues(
    conn: sqlite3.Connection, issue_keys: list
) -> dict:
    """Return {issue_key: [{key, summary, status}]} for open inward Blocks links."""
    if not issue_keys:
        return {}
    kp = ",".join("?" * len(issue_keys))
    dp = ",".join("?" * len(_DONE_STATUSES))
    rows = conn.execute(
        f"""
        SELECT il.issue_key, il.target_issue_key_hint, ic.summary, ic.status
        FROM issue_link il
        JOIN issue_current ic
          ON ic.issue_key = il.target_issue_key_hint
         AND ic.client = il.client AND ic.account = il.account
        WHERE il.issue_key IN ({kp})
          AND il.link_type = 'Blocks'
          AND il.link_direction = 'inward'
          AND ic.status NOT IN ({dp})
          AND il.client = 'SW' AND il.account = 'BIOS'
        """,
        list(issue_keys) + list(_DONE_STATUSES),
    ).fetchall()
    result: dict = {}
    for ik, bk, bs, bst in rows:
        result.setdefault(ik, []).append({"key": bk, "summary": bs, "status": bst})
    return result


def _downstream_blocked_by_issues(
    conn: sqlite3.Connection, issue_keys: list
) -> dict:
    """Return {issue_key: count} of open outward Blocks links."""
    if not issue_keys:
        return {}
    kp = ",".join("?" * len(issue_keys))
    dp = ",".join("?" * len(_DONE_STATUSES))
    rows = conn.execute(
        f"""
        SELECT il.issue_key, COUNT(*) AS cnt
        FROM issue_link il
        JOIN issue_current ic
          ON ic.issue_key = il.target_issue_key_hint
         AND ic.client = il.client AND ic.account = il.account
        WHERE il.issue_key IN ({kp})
          AND il.link_type = 'Blocks'
          AND il.link_direction = 'outward'
          AND ic.status NOT IN ({dp})
          AND il.client = 'SW' AND il.account = 'BIOS'
        GROUP BY il.issue_key
        """,
        list(issue_keys) + list(_DONE_STATUSES),
    ).fetchall()
    return {ik: cnt for ik, cnt in rows}


def _upcoming_milestone_gates(conn: sqlite3.Connection) -> list:
    """Return next 3 future milestones across near-term releases."""
    kp = ",".join("?" * len(NEAR_TERM_RELEASES))
    try:
        rows = conn.execute(
            f"""
            SELECT rm.ipp_release, sr.row_label, sr.planned_finish,
                   CAST(julianday(sr.planned_finish) - julianday('now') AS INTEGER)
            FROM ss_ipp_row_current sr
            JOIN release_mapping rm ON rm.ipp_release = sr.ipp_release
            WHERE sr.row_type = 'milestone'
              AND sr.planned_finish >= date('now')
              AND rm.ipp_release IN ({kp})
            ORDER BY sr.planned_finish ASC
            LIMIT 3
            """,
            NEAR_TERM_RELEASES,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {"release": r, "milestone_name": m, "planned_date": d, "days_until": u}
        for r, m, d, u in rows
    ]


def _defect_trend_context(conn: sqlite3.Connection, releases: list) -> dict:
    """Return defect trend context keyed by ipp_release for AI prompt enrichment.

    Queries: bugs_open (current), late_breaking_count (first seen <= 7 days),
    trend_direction (14-day delta), oldest_critical_age_days.
    Runs while conn is open — call before conn.close().
    """
    result = {}
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    two_weeks_ago = (today - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    seven_days_ago = (today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

    for release in releases:
        try:
            # Current open count
            current_open = conn.execute("""
                SELECT COUNT(*) FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ifv.status_class IN ('active', 'backlog')
                  AND COALESCE(ifv.canonical_release_flag, 1) = 1
                  AND ic.client = 'SW' AND ic.account = 'BIOS'
            """, [release]).fetchone()[0]

            # Two-week-ago snapshot from issue_history
            two_wk_open = conn.execute("""
                SELECT COUNT(*) FROM issue_history ih
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ih.issue_key
                    AND ifv.client = ih.client AND ifv.account = ih.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ih.valid_from_utc <= ?
                  AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                  AND ih.active_flag = 1
                  AND ifv.status_class IN ('active', 'backlog')
                  AND ih.client = 'SW' AND ih.account = 'BIOS'
            """, [release, two_weeks_ago, two_weeks_ago]).fetchone()[0]

            delta = current_open - two_wk_open
            if delta <= -1:
                trend = "improving"
            elif delta > 1:
                trend = "worsening"
            else:
                trend = "stable"

            # Late-breaking: open defects first seen within last 7 days
            late_breaking = conn.execute("""
                SELECT COUNT(*) FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                LEFT JOIN (
                    SELECT issue_key, client, account, MIN(valid_from_utc) AS first_seen
                    FROM issue_history GROUP BY client, account, issue_key
                ) fs ON fs.issue_key = ic.issue_key
                    AND fs.client = ic.client AND fs.account = ic.account
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND ifv.status_class IN ('active', 'backlog')
                  AND COALESCE(ifv.canonical_release_flag, 1) = 1
                  AND COALESCE(fs.first_seen, '9999') >= ?
                  AND ic.client = 'SW' AND ic.account = 'BIOS'
            """, [release, seven_days_ago]).fetchone()[0]

            # Oldest open critical
            crit_row = conn.execute("""
                SELECT ic.issue_key, MIN(ih.valid_from_utc) AS first_seen
                FROM issue_current ic
                JOIN issue_fix_version ifv
                    ON ifv.issue_key = ic.issue_key
                    AND ifv.client = ic.client AND ifv.account = ic.account
                JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                LEFT JOIN issue_history ih
                    ON ih.issue_key = ic.issue_key
                    AND ih.client = ic.client AND ih.account = ic.account
                WHERE rm.ipp_release = ? AND ifv.route_bucket = 'defect'
                  AND LOWER(COALESCE(ic.priority,'')) IN ('critical','blocker','highest')
                  AND ifv.status_class IN ('active','backlog')
                  AND COALESCE(ifv.canonical_release_flag, 1) = 1
                  AND ic.client = 'SW' AND ic.account = 'BIOS'
                GROUP BY ic.issue_key
                ORDER BY first_seen ASC LIMIT 1
            """, [release]).fetchone()

            oldest_age = None
            if crit_row and crit_row["first_seen"]:
                try:
                    oldest_age = (today - datetime.fromisoformat(
                        crit_row["first_seen"][:19])).days
                except ValueError:
                    pass

        except Exception:
            current_open = 0
            trend = "stable"
            late_breaking = 0
            oldest_age = None

        result[release] = {
            "bugs_open": current_open,
            "late_breaking_count": late_breaking,
            "trend_direction": trend,
            "oldest_critical_age_days": oldest_age,
        }
    return result


def _delta_signals(payload_dir: Path) -> tuple:
    """Return (prev_kpi_by_label, previous_verdict) from last intelligence_latest.json."""
    path = payload_dir / "intelligence_latest.json"
    if not path.exists():
        return {}, None
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}, None
    prev_signals = prev.get("kpi_signals", [])
    by_label = {
        s["label"]: s["value"]
        for s in prev_signals
        if "label" in s and "value" in s
    }
    return by_label, prev.get("overall_verdict")


def generate_delivery_insights(
    funnel: dict,
    pressure: dict,
    qual: dict,
    near_done: list[dict],
    critical: list[dict],
    payload: dict,
) -> Optional[dict]:
    """AI delivery narrative: momentum + feature highlights + critical item context.
    Returns None if AI is unavailable or data is insufficient."""
    if ai_call is None:
        return None

    release_summaries = []
    for rel in NEAR_TERM_RELEASES:
        f = funnel.get(rel, {})
        p = pressure.get(rel, {})
        total = f.get("total") or 0
        if not total:
            continue
        done_pct = p.get("features_done_pct")
        if done_pct is None:
            done_pct = round(f.get("done", 0) / total * 100) if total else 0
        release_summaries.append({
            "release": rel,
            "features_done_pct": done_pct,
            "features_near_done_uat_sit": f.get("sit", 0) + f.get("uat", 0),
            "features_total": total,
            "bugs_critical_open": p.get("bugs_critical_open") or 0,
            "cr_open": p.get("cr_open") or 0,
            "raid_escalated": p.get("raid_escalated") or 0,
        })

    escalated_raids = [
        {"key": i.get("issue_key", ""), "summary": i.get("summary", ""),
         "type": "RAID", "severity": i.get("severity_score")}
        for i in (payload.get("escalation_radar", {}).get("escalate_to_ccb", []) or [])[:5]
    ]

    if not any(r["features_total"] for r in release_summaries):
        return None

    system = (
        "You are a senior program delivery analyst. Return a JSON object with exactly three fields:\n"
        "- delivery_momentum: 2-3 sentence paragraph on delivery trajectory. "
        "Be specific — name releases, what is accelerating or stalling. Plain English, no JIRA/IPP acronyms.\n"
        '- feature_highlights: array of 3-5 objects for features in UAT or SIT (nearest to completion). '
        'Each: {"key":"BDEV-xxxxx","summary":"concise title","status":"UAT Testing|SIT Testing|...","release":"release name",'
        '"context":"One sentence on why this feature matters for delivery — what gap it closes or what milestone it unlocks."}\n'
        '- critical_item_context: array of top 3-5 critical open items threatening delivery. '
        'Each: {"key":"BDEV-xxxxx","type":"RAID|CR|Defect","summary":"concise title",'
        '"impact":"One sentence on what delivery outcome is at risk if this stays open."}\n'
        "Return ONLY valid JSON. No preamble, no markdown fences."
    )

    try:
        result = ai_call(
            "delivery_insights",
            [{"role": "user", "content": json.dumps({
                "releases": release_summaries,
                "near_done_features": near_done,
                "critical_open_items": critical,
                "escalated_raids": escalated_raids,
            }, ensure_ascii=False)}],
            system=system,
        )
        raw = result.content.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        insights = json.loads(raw)
        if not isinstance(insights.get("delivery_momentum"), str):
            return None
        return insights
    except Exception as exc:
        print(f"[generate_structural_findings] delivery_insights unavailable: {exc}", flush=True)
        return None


def generate_ktk_insights(
    funnel: dict,
    top_assignees: dict,
    pressure: dict,
    qual: dict,
    delivery_insights: Optional[dict],
) -> Optional[list[dict]]:
    """AI cross-cutting business insight bullets for the KTK panel.
    Focuses on outcomes, people, and delivery dynamics — not hygiene items.
    Falls back to title-copy when unavailable."""
    if ai_call is None:
        return None

    release_picture = []
    for rel in NEAR_TERM_RELEASES:
        f = funnel.get(rel, {})
        p = pressure.get(rel, {})
        q = qual.get(rel, {})
        total = f.get("total") or 0
        if not total:
            continue
        done_pct = p.get("features_done_pct")
        if done_pct is None:
            done_pct = round(f.get("done", 0) / total * 100) if total else 0
        release_picture.append({
            "release": rel,
            "features_done_pct": done_pct,
            "features_near_done_uat_sit": f.get("sit", 0) + f.get("uat", 0),
            "features_total": total,
            "stage_distribution": {
                "backlog": f.get("backlog", 0), "in_progress": f.get("in_progress", 0),
                "sit": f.get("sit", 0), "uat": f.get("uat", 0), "done": f.get("done", 0),
            },
            "plan_vs_delivery_signal": q.get("signal", "unknown"),
            "plan_completion_pct": q.get("ipp_completion_pct"),
            "milestones_at_risk": q.get("ipp_at_risk"),
            "critical_bugs_open": p.get("bugs_critical_open") or 0,
            "change_requests_open": p.get("cr_open") or 0,
        })

    owner_concentration = []
    for rel, assignees in top_assignees.items():
        if not assignees:
            continue
        f = funnel.get(rel, {})
        total = f.get("total") or 0
        if not total:
            continue
        top_name, top_n = assignees[0]
        owner_concentration.append({
            "release": rel, "person": top_name,
            "features_in_uat_sit": top_n, "release_total_features": total,
            "share_pct": round(top_n / total * 100),
        })

    if not release_picture:
        return None

    context: dict = {"releases": release_picture, "owner_concentration": owner_concentration}
    if delivery_insights and delivery_insights.get("delivery_momentum"):
        context["delivery_momentum_already_shown"] = delivery_insights["delivery_momentum"]

    system = (
        "You are a senior program delivery analyst. Return a JSON array of 4-6 insight objects.\n"
        'Each must have: "severity" (one of "critical","warning","info") and "text" (one sentence, max 35 words).\n\n'
        "Focus on:\n"
        "- Business outcomes: what is and is not on track to ship; which workstreams are at risk\n"
        "- People patterns: who carries concentrated load across releases; single points of failure\n"
        "- Delivery dynamics: velocity, stage concentration, what is accelerating or stalling\n"
        "- Cross-release patterns: the same dynamic appearing in more than one release simultaneously\n\n"
        "Exclude: hygiene items (unassigned fields, stale records, missing approvals), "
        "simple count restatements, tool names (JIRA, IPP, Smartsheet, SAP).\n"
        "Return ONLY a valid JSON array — no preamble, no markdown fences."
    )

    try:
        result = ai_call(
            "ktk_insights",
            [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
            system=system,
        )
        raw = result.content.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        items = json.loads(raw)
        if not isinstance(items, list) or not items:
            return None
        return [
            {"severity": str(i.get("severity", "info")).lower(), "text": str(i.get("text", ""))}
            for i in items if i.get("text")
        ] or None
    except Exception as exc:
        print(f"[generate_structural_findings] ktk_insights unavailable: {exc}", flush=True)
        return None


def generate(root: Path, run_id: str | None = None) -> dict:
    conn = _db_conn(root)
    if not conn:
        raise RuntimeError(f"DB not found under {root}")
    payload = _load_payload(root)

    rel_map = _release_map(conn, NEAR_TERM_RELEASES)
    funnel = _funnel_by_release(conn, NEAR_TERM_RELEASES)
    top_assignees = _top_assignee_by_release(conn, NEAR_TERM_RELEASES)

    findings: list[dict] = []

    # Cross-release structural findings (order = severity-ish priority)
    esc = gen_unowned_escalations(payload)
    if esc:
        findings.append(esc)
    dec = gen_stale_decisions(payload)
    if dec:
        findings.append(dec)

    # Per-release structural findings
    for release in NEAR_TERM_RELEASES:
        fix_version = rel_map.get(release)
        if not fix_version:
            continue
        conc = gen_concentration_risk(release, fix_version, funnel, top_assignees.get(release, []))
        if conc:
            findings.append(conc)
        bottleneck = gen_stage_bottleneck(release, fix_version, funnel)
        if bottleneck:
            findings.append(bottleneck)

    milestone = gen_milestone_overdue_concentration(conn, NEAR_TERM_RELEASES)
    if milestone:
        findings.append(milestone)

    # Gather data for AI sections while DB is still open
    pressure_data = _pressure_by_release(conn, NEAR_TERM_RELEASES)
    qual_data = _qual_signals(conn, NEAR_TERM_RELEASES)
    near_done = _near_done_features(conn, NEAR_TERM_RELEASES)
    critical_items = _critical_open_issues(conn, NEAR_TERM_RELEASES)
    milestone_gates = _upcoming_milestone_gates(conn)
    defect_context = _defect_trend_context(conn, NEAR_TERM_RELEASES)
    item_content = _synthesis_item_content(payload, conn, NEAR_TERM_RELEASES)

    conn.close()

    # ── Build release_picture and owner_concentration for synthesis ───────────
    release_picture = []
    for rel in NEAR_TERM_RELEASES:
        f = funnel.get(rel, {})
        p = pressure_data.get(rel, {})
        q = qual_data.get(rel, {})
        total = f.get("total") or 0
        if not total:
            continue
        done_pct = p.get("features_done_pct")
        if done_pct is None:
            done_pct = round(f.get("done", 0) / total * 100) if total else 0
        d = defect_context.get(rel, {})
        release_picture.append({
            "release": rel,
            "features_done_pct": done_pct,
            "features_near_done_uat_sit": f.get("sit", 0) + f.get("uat", 0),
            "features_total": total,
            "stage_distribution": {
                "backlog": f.get("backlog", 0), "in_progress": f.get("in_progress", 0),
                "sit": f.get("sit", 0), "uat": f.get("uat", 0), "done": f.get("done", 0),
            },
            "plan_vs_delivery_signal": q.get("signal", "unknown"),
            "plan_completion_pct": q.get("ipp_completion_pct"),
            "milestones_at_risk": q.get("ipp_at_risk"),
            "critical_bugs_open": p.get("bugs_critical_open") or 0,
            "bugs_open": d.get("bugs_open", p.get("bugs_open") or 0),
            "bugs_multi_release": p.get("bugs_multi_release") or 0,
            "late_breaking_defect_count": d.get("late_breaking_count", 0),
            "defect_trend_direction": d.get("trend_direction", "stable"),
            "oldest_critical_defect_days": d.get("oldest_critical_age_days"),
            "change_requests_open": p.get("cr_open") or 0,
        })

    owner_concentration = []
    for rel, assignees in top_assignees.items():
        if not assignees:
            continue
        f = funnel.get(rel, {})
        total = f.get("total") or 0
        if not total:
            continue
        top_name, top_n = assignees[0]
        owner_concentration.append({
            "release": rel, "person": top_name,
            "features_in_uat_sit": top_n, "release_total_features": total,
            "share_pct": round(top_n / total * 100),
        })

    # ── AI synthesis (replaces generate_ktk_insights + generate_delivery_insights) ──
    payload_dir = root / _PAYLOAD_DIR
    prev_kpi_by_label, previous_verdict = _delta_signals(payload_dir)

    synthesis = generate_intelligence_synthesis(
        findings=findings,
        release_picture=release_picture,
        owner_concentration=owner_concentration,
        near_done_features=near_done,
        item_content=item_content,
        milestone_gates=milestone_gates,
        prev_kpi_by_label=prev_kpi_by_label,
        previous_verdict=previous_verdict,
    )

    # Merge in any manually-curated findings (discovered patterns a script
    # can't derive) from a sidecar file, each carrying its own review date so
    # the page never implies a manual insight is as fresh as the auto ones.
    manual_path = root / _PAYLOAD_DIR / "manual_findings.json"
    manual_findings = []
    if manual_path.exists():
        try:
            manual_findings = json.loads(manual_path.read_text(encoding="utf-8"))
        except Exception:
            manual_findings = []

    all_findings = findings + manual_findings
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # ── Derived sections (all computed from `all_findings`, so nothing here
    #    can drift from the findings that produced it) ──────────────────────
    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    ranked = sorted(all_findings, key=lambda f: sev_rank.get(f.get("severity"), 3))

    if synthesis:
        key_things_to_know = synthesis.get("key_things_to_know", [])
        why_status = synthesis.get("why_status", {})
    else:
        key_things_to_know = _ktk_fallback(all_findings)
        why_status = _why_status_fallback(NEAR_TERM_RELEASES, release_picture, all_findings)

    recommended_actions = []
    for i, f in enumerate(ranked):
        if not f.get("action"):
            continue
        category = f.get("category", "")
        owner = _OWNER_ROLE_BY_CATEGORY.get(category, "PMO Lead")
        deadline = "immediate" if f.get("severity") == "CRITICAL" else "this week" if f.get("severity") == "WARNING" else "by next board"
        recommended_actions.append({
            "priority": i + 1,
            "owner": owner,
            "action": f["action"],
            "deadline": deadline,
        })

    critical_releases = sorted({f["release"] for f in all_findings if f.get("release") and f.get("severity") == "CRITICAL"})
    warning_releases = sorted({f["release"] for f in all_findings if f.get("release") and f.get("severity") == "WARNING"})
    verdict_scope_releases = critical_releases or warning_releases
    overall_verdict = "AT RISK" if critical_releases else ("WATCH" if warning_releases else "ON TRACK")
    overall_color = "red" if overall_verdict == "AT RISK" else ("amber" if overall_verdict == "WATCH" else "green")

    n_critical = sum(1 for f in all_findings if f.get("severity") == "CRITICAL")
    n_warning = sum(1 for f in all_findings if f.get("severity") == "WARNING")
    if verdict_scope_releases:
        headline = (
            f"{n_critical} critical and {n_warning} warning finding(s) detected across "
            f"{', '.join(verdict_scope_releases)} as of {now} — generated directly from live JIRA and IPP data."
        )
    else:
        headline = f"No critical or warning findings detected as of {now} — generated directly from live JIRA and IPP data."

    release_narratives = generate_release_narratives(root, run_id=run_id)

    result = {
        "generated_by": "generate_structural_findings.py (deterministic)",
        "generated_at": now,
        "auto_finding_count": len(findings),
        "manual_finding_count": len(manual_findings),
        "headline": headline,
        "overall_verdict": overall_verdict,
        "overall_color": overall_color,
        "verdict_scope": ", ".join(verdict_scope_releases) if verdict_scope_releases else None,
        "key_things_to_know": key_things_to_know,
        "why_status": why_status,
        "key_findings": all_findings,
        "recommended_actions": recommended_actions,
        "release_narratives": release_narratives,
    }

    # ── Merge synthesis fields ──────────────────────────────────────────────
    if synthesis:
        result["executive_brief"] = synthesis.get("executive_brief")
        result["headline"] = synthesis.get("headline") or result.get("headline")
        result["kpi_signals"] = synthesis.get("kpi_signals", [])
        result["key_things_to_know"] = synthesis.get("key_things_to_know", [])
        result["momentum_by_release"] = synthesis.get("momentum_by_release", {})
        result["feature_highlights"] = synthesis.get("feature_highlights", [])
        result["critical_item_context"] = synthesis.get("critical_item_context", [])
        result["why_status"] = synthesis.get("why_status", why_status)
    else:
        # Deterministic fallback for all synthesis fields
        result["kpi_signals"] = []  # frontend handles empty → falls back to fixed tiles
        result["feature_highlights"] = [
            {**f, "business_outcome": None, "blocker_warning": f.get("blocker_warning")}
            for f in near_done
        ]
        result["critical_item_context"] = [
            {**c, "business_exposure": None}
            for c in critical_items
        ]

    # Remove legacy fields no longer written
    result.pop("delivery_insights", None)
    result.pop("kpi_context", None)

    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=".")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    root = _find_root(args.root)

    try:
        result = generate(root)
    except Exception as exc:
        print(f"[generate_structural_findings] ERROR: {exc}")
        return 1

    print(f"[generate_structural_findings] {result['auto_finding_count']} auto findings, "
          f"{result['manual_finding_count']} manual findings merged.")

    if args.dry_run:
        print(json.dumps(result, indent=2))
        return 0

    out_path = root / _INTELLIGENCE_REL
    # Merge into the existing file rather than clobber the other sections
    # (release_narratives, release_blurbs) that this script doesn't generate.
    existing = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    # Clear AI-only sections that are date-anchored when the brief is from a
    # different day — keeping stale "yesterday" changes would be misleading.
    existing_date = (existing.get("generated_at") or "")[:10]
    if existing_date != result["generated_at"][:10]:
        existing.pop("key_changes_from_yesterday", None)
        existing.pop("analysis_scope", None)
    existing.update(result)
    existing.pop("delivery_insights", None)   # remove stale key if present from prior run
    existing.pop("kpi_context", None)         # remove stale key if present from prior run

    # Apply manual overrides LAST so hand-crafted values always win over auto.
    # Edit exec_report/outputs/payloads/intelligence_manual_overrides.json to
    # set executive_brief, headline, verdict_scope, or key_things_to_know without
    # fear of the pipeline wiping them.  Commit that file — never commit
    # intelligence_latest.json directly.
    # Note: kpi_context in overrides is intentionally ignored (replaced by kpi_signals).
    overrides_path = root / _PAYLOAD_DIR / "intelligence_manual_overrides.json"
    if overrides_path.exists():
        try:
            overrides = json.loads(overrides_path.read_text(encoding="utf-8"))
            if overrides:
                applied = 0
                if overrides.get("executive_brief"):
                    existing["executive_brief"] = overrides["executive_brief"]
                    applied += 1
                if overrides.get("headline"):
                    existing["headline"] = overrides["headline"]
                    applied += 1
                if overrides.get("key_things_to_know"):
                    existing["key_things_to_know"] = overrides["key_things_to_know"]
                    applied += 1
                # kpi_context from overrides intentionally ignored (replaced by kpi_signals)
                if applied:
                    print(f"[generate_structural_findings] Applied {applied} manual override field(s) from intelligence_manual_overrides.json")
        except Exception as exc:
            print(f"[generate_structural_findings] WARNING: could not read intelligence_manual_overrides.json: {exc}")

    out_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    print(f"[generate_structural_findings] Wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
