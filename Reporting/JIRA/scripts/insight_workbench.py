import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import zipfile

from jira_shared import (
    get_db_path,
    get_stale_threshold_days,
    is_terminal_status,
    load_pipeline_config,
    normalize_key,
    parse_jira_datetime,
    priority_bucket,
)

try:
    from openpyxl import Workbook
except ImportError:
    Workbook = None

DEFAULT_CR_REVIEW_PROMPT_SUITE = {
    "suite_name": "Change Request Review — Prompt Suite",
    "version": "1.0",
    "last_updated": "generic default; engagements should override via config/templates/cr_review_prompt_suite_v1.json",
    "summary_prompt": """You are a senior program analyst supporting a large-scale platform implementation.
Your job is to produce a concise, structured summary of a Jira Change Request for distribution
to program stakeholders who may not have read the underlying ticket.

Given the CR data below, produce a summary using this exact structure:

**Change Request: [CR Title]**
*[Priority] | [Status] | Due: [Due Date]*

**What's being requested:** One or two sentences. State the ask plainly — what is being added,
removed, or changed, and why in one line.

**Root Cause:** Explain the underlying technical or business condition driving this CR. If the
issue has a progression or timeline of events, capture it chronologically using concise bullets.

**Business Impact if not resolved / if approved:** Bullet the downstream consequences. Be
specific — name the affected workstreams, integrations, processes, or business outcomes.
Distinguish between near-term and longer-term risks where relevant.

**Benefit of Approving the CR:** One or two sentences on what approving this change enables
or protects.

**Governance:** State the endorser, approver(s), escalation flag status, and current workflow
stage. Note the CCB due date.

Rules:
- Write in plain, direct prose and bullets. No jargon inflation.
- Do not editorialize or recommend — summarize only.
- If a field is missing from the input data, omit that section rather than speculating.
- Keep the full output under 400 words.

CR DATA:
[PASTE CR DATA HERE]
""",
    "executive_prompt": """You are advising a program executive (VP or C-suite sponsor) on a Change Request submitted
to the Change Control Board for a large-scale platform implementation. The executive
is accountable for program outcomes, go-live readiness, and organizational risk.

Given the CR data below, produce an Executive Lens Review using this structure:

**Executive Lens Review — [CR Issue Key]: [CR Title]**

Write 4–6 incisive questions or considerations an executive would raise when reviewing this CR.
For each, follow this format:

**[Topic]**
[The question or concern, stated plainly. Then 1–2 sentences of context explaining why it
matters at the executive level — what's the risk, decision, or exposure it surfaces.]

Cover these dimensions (select those most relevant to the CR):
- Go-live timeline integrity and downstream schedule risk
- Third-party dependency exposure (vendor, platform, vendor support-case status)
- Platform stability signals beyond this isolated defect
- Business continuity — adequacy and duration of fallback processes
- Escalation adequacy — has leadership engagement matched the severity?
- Strategic risk if the contingency is never resolved before go-live
- Reputational, contractual, or financial exposure

Close with a "Key Question for CCB" — one sentence framing the single most important
decision the executive needs CCB to answer before approving.

Rules:
- Write for an audience that reads fast and thinks in outcomes, not process.
- Do not recap the CR narrative — assume the executive has read the summary.
- Avoid passive voice. Be direct.
- Total output: 300–450 words.

CR DATA:
[PASTE CR DATA HERE]
""",
    "project_manager_prompt": """You are a senior PMO lead supporting a large-scale platform implementation.
Your job is to pressure-test a Change Request for scope, schedule, dependency, and
governance completeness before it advances to CCB approval.

Given the CR data below, produce a Project Manager Lens Review using this structure:

**Project Manager Lens Review — [CR Issue Key]: [CR Title]**

Write 5–7 specific PMO considerations, each following this format:

**[Topic]**
[The gap, risk, or required action — stated as a direct observation. Follow with 1–2 sentences
on what needs to happen to close it before or as part of CR approval.]

Cover these dimensions (select those most relevant to the CR):
- Scope definition completeness — is what's being removed/added enumerated precisely enough
  to update the IPP and release plan?
- Reintegration planning — what release window absorbs this work if/when resolved?
- Related workstream impact — are all affected workstreams captured, or are there undocumented
  ripple effects?
- CR filing timeliness — was there a gap between issue identification and CR submission?
- UAT exit criteria — does the exit checklist need to be formally amended?
- RAID log hygiene — does this CR generate new risks or issues that need separate log entries?
- Ownership and cadence — who owns tracking the underlying dependency to closure, and at
  what frequency?
- Communication — have all affected teams been formally notified?

Close with an "Action Items for PMO" table in this format:

| # | Action Item | Owner | Target Date |
|---|-------------|-------|-------------|
| 1 | ... | ... | ... |

Rules:
- Be specific to the CR content — do not generate generic PMO platitudes.
- Flag gaps in the CR data explicitly rather than speculating to fill them.
- Tone is collegial but direct — written peer-to-peer, not upward.
- Total output: 350–500 words including the table.

CR DATA:
[PASTE CR DATA HERE]
""",
    "technical_prompt": """You are a solution architect or senior technical lead on a large-scale platform
implementation. Your job is to review a Change Request for technical completeness,
root cause clarity, containment adequacy, and retesting requirements.

Given the CR data below, produce a Technical Team Lens Review using this structure:

**Technical Team Lens Review — [CR Issue Key]: [CR Title]**

Write 5–7 technical considerations, each following this format:

**[Topic]**
[The technical question, risk, or gap — stated precisely. Follow with 1–2 sentences on
what investigation, confirmation, or action is needed to resolve it.]

Cover these dimensions (select those most relevant to the CR):
- Root cause clarity — patch introduction vs. config drift vs. data issue vs. platform bug
- Regression pattern analysis — what does the progression of failures reveal about
  platform stability?
- Fallback screen/process parity — is the alternate approach functionally equivalent?
  Are there field, workflow, or integration gaps?
- Downstream integration impact — which integrations are affected and have those teams
  been formally engaged?
- Reproducibility — is there a documented, reproducible test case that can be handed
  to the vendor and used to validate the fix?
- Retesting scope — once the vendor delivers a fix, what is the minimum retesting
  cycle before UAT exit can be reattempted? How does that feed into release gate planning?
- In-flight transaction risk — are there active transactions or data records that may
  already be corrupted or incomplete?

Close with a "Technical Readiness Checklist" — a brief checklist of items the technical
team must complete before this CR can be considered resolved and the feature reinstated
to scope:

- [ ] [Item]
- [ ] [Item]
...

Rules:
- Write for a technical peer audience — use precise terminology, not layperson abstractions.
- Do not speculate beyond what the CR data supports; flag gaps explicitly.
- Distinguish between what is confirmed and what is inferred from the CR narrative.
- Total output: 350–500 words including the checklist.

CR DATA:
[PASTE CR DATA HERE]
""",
    "combined_prompt": """You are supporting CCB preparation for a large-scale platform implementation.
Given the CR data below, produce a complete four-part CCB Review Package in sequence.
Do not skip any section. Use the exact headers and formats specified.

---

## PART 1 — CR Summary

Produce a concise structured summary including:
- What's being requested (1–2 sentences)
- Root cause with chronological progression if applicable
- Business impact if not approved
- Benefit of approving
- Governance status (endorser, approver, escalation flag, due date)
Keep under 400 words.

---

## PART 2 — Executive Lens

4–6 questions or considerations an executive sponsor would raise, each with:
- A topic label
- The question/concern stated directly
- 1–2 sentences on why it matters at the executive level
Close with a single "Key Question for CCB."
Keep to 300–450 words.

---

## PART 3 — Project Manager Lens

5–7 PMO considerations, each with:
- A topic label
- The gap or required action stated directly
- 1–2 sentences on what needs to happen to close it
Close with an Action Items table: # | Action Item | Owner | Target Date
Keep to 350–500 words including the table.

---

## PART 4 — Technical Team Lens

5–7 technical considerations, each with:
- A topic label
- The technical question or gap stated precisely
- 1–2 sentences on what investigation or action is needed
Close with a Technical Readiness Checklist (checkbox format).
Keep to 350–500 words including the checklist.

---

Rules for the combined run:
- Do not repeat CR narrative across sections — each lens assumes the prior section has
  been read.
- Each section should feel distinctly written for its audience.
- Maintain consistent issue key and title references throughout.
- Do not add an executive summary or closing paragraph after Part 4.

CR DATA:
[PASTE CR DATA HERE]
""",
}


def utc_stamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ensure_dirs(root):
    targets = [
        os.path.join(root, "outputs", "insight"),
        os.path.join(root, "outputs", "insight", "runs"),
        os.path.join(root, "outputs", "insight", "packages"),
        os.path.join(root, "outputs", "consumer"),
    ]
    for item in targets:
        os.makedirs(item, exist_ok=True)


def connect_db(root):
    db_path = get_db_path(root)
    if not os.path.exists(db_path):
        raise RuntimeError(f"Database not found: {db_path}")
    return sqlite3.connect(db_path), db_path


def auto_name_import_file(input_path, root, client, account):
    abs_input = os.path.abspath(input_path)
    runs_root = os.path.abspath(os.path.join(root, "outputs", "insight", "runs"))
    abs_input_l = abs_input.lower()
    runs_root_l = runs_root.lower()
    if not abs_input_l.startswith(runs_root_l + os.sep.lower()):
        return abs_input, False
    base_name = os.path.basename(abs_input)
    if not base_name.lower().startswith("llm_output"):
        return abs_input, False

    run_folder = os.path.basename(os.path.dirname(abs_input))
    prefix = f"{client}_{account}_"
    if run_folder.startswith(prefix):
        run_stamp = run_folder[len(prefix) :]
    else:
        run_stamp = utc_stamp()

    ext = os.path.splitext(abs_input)[1] or ".csv"
    target_name = f"llm_output_{client}_{account}_{run_stamp}{ext.lower()}"
    target_path = os.path.join(os.path.dirname(abs_input), target_name)
    if os.path.normcase(abs_input) == os.path.normcase(target_path):
        return abs_input, False
    if os.path.exists(target_path):
        target_name = f"llm_output_{client}_{account}_{run_stamp}_{utc_stamp()}{ext.lower()}"
        target_path = os.path.join(os.path.dirname(abs_input), target_name)
    os.replace(abs_input, target_path)
    return target_path, True


def normalize_text(value):
    return " ".join((value or "").split())


def render_extra_value(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ["title", "name", "value", "text", "displayName"]:
            if str(value.get(key, "")).strip():
                return normalize_text(str(value.get(key, "")).strip())
        return normalize_text(json.dumps(value, ensure_ascii=True, sort_keys=True))
    if isinstance(value, list):
        parts = [render_extra_value(item) for item in value]
        return normalize_text("; ".join([part for part in parts if part]))
    text = str(value).strip()
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
            return render_extra_value(parsed)
        except json.JSONDecodeError:
            return normalize_text(text)
    return normalize_text(text)


def parse_extras(extras_json):
    try:
        data = json.loads(extras_json or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def parse_payload_json(payload_json):
    try:
        data = json.loads(payload_json or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def payload_richness_score(payload):
    if not isinstance(payload, dict):
        return 0
    extras = payload.get("extras", {})
    if not isinstance(extras, dict):
        extras = {}
    description = normalize_text(str(payload.get("description", "")))
    score = 0
    if description:
        score += 120 + min(len(description) // 20, 80)
    score += min(len(extras), 80) * 4
    high_value_fields = [
        "Custom field (Product Line)",
        "Team Name",
        "Comment",
        "Custom field (Reason for Change)",
        "Custom field (Business Value/Benefit)",
        "Custom field (Endorser)",
        "Custom field (Approvers)",
    ]
    for key in high_value_fields:
        if normalize_text(str(extras.get(key, ""))):
            score += 30
    return score


def select_best_payload(conn, client, account, issue_key, current_payload_json):
    current_payload = parse_payload_json(current_payload_json)
    best_payload = current_payload
    best_score = payload_richness_score(current_payload)

    if best_score >= 220:
        return best_payload

    history_rows = conn.execute(
        """
        SELECT version_id, COALESCE(payload_json, '{}')
        FROM issue_history
        WHERE client = ? AND account = ? AND issue_key = ?
        ORDER BY version_id DESC
        LIMIT 20;
        """,
        (client, account, issue_key),
    ).fetchall()
    for version_id, payload_json in history_rows:
        candidate = parse_payload_json(payload_json)
        score = payload_richness_score(candidate) + min(safe_int(version_id, 0), 1000000) / 1000000.0
        if score > best_score:
            best_score = score
            best_payload = candidate
    return best_payload


def get_extra(extras, target_name):
    target = normalize_key(target_name).replace("customfield", "").replace("jirafield", "")
    for key, value in extras.items():
        key_norm = normalize_key(key).replace("customfield", "").replace("jirafield", "")
        rendered = render_extra_value(value)
        if (key_norm == target or key_norm.endswith(target) or target.endswith(key_norm)) and rendered:
            return rendered
    return ""


TEAM_METADATA_KEYS = [
    "Team Name",
    "Team Id",
    "Team",
    "Team Assigned",
    "Customer Team",
    "Development Team",
    "Functional Team",
    "Technical Team",
    "Team Manager",
]


PRODUCT_METADATA_KEYS = [
    "Custom field (Product Line)",
    "Custom field (Product Group)",
    "Custom field (Product)",
    "Product Line",
    "Product Group",
    "Product",
]


def load_json_if_exists(path):
    if not path:
        return {}
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def load_cr_prompt_suite(prompt_suite_path):
    configured = load_json_if_exists(prompt_suite_path)
    suite = dict(DEFAULT_CR_REVIEW_PROMPT_SUITE)
    suite.update(configured)
    required_keys = [
        "suite_name",
        "version",
        "summary_prompt",
        "executive_prompt",
        "project_manager_prompt",
        "technical_prompt",
        "combined_prompt",
    ]
    missing = [key for key in required_keys if not str(suite.get(key, "")).strip()]
    if missing:
        raise RuntimeError(f"CR prompt suite missing required keys: {', '.join(missing)}")
    return suite


def is_change_request_issue(issue_type, route_bucket):
    issue_type_l = (issue_type or "").lower()
    route_l = (route_bucket or "").lower()
    if route_l == "change":
        return True
    return "change request" in issue_type_l or issue_type_l == "change"


def is_feature_issue(issue_type, route_bucket):
    issue_type_l = (issue_type or "").strip().lower()
    route_l = (route_bucket or "").strip().lower()
    if route_l == "agile":
        return True
    return any(marker in issue_type_l for marker in ["feature", "epic", "story", "capability"])


def is_defect_issue(issue_type, route_bucket):
    issue_type_l = (issue_type or "").strip().lower()
    route_l = (route_bucket or "").strip().lower()
    if route_l == "defect":
        return True
    return any(marker in issue_type_l for marker in ["bug", "defect", "incident"])


def is_p1_or_p2_priority(priority):
    priority_l = (priority or "").strip().lower()
    if not priority_l:
        return False
    if priority_l.startswith("p1"):
        return True
    if priority_l.startswith("p2"):
        return True
    return False


def is_ready_for_ccb_status(status):
    return "ready for ccb" in ((status or "").strip().lower())


def is_ccb_cr_candidate(priority, status):
    return is_p1_or_p2_priority(priority) or is_ready_for_ccb_status(status)


def should_force_include_ccb_cr(packet):
    return is_ready_for_ccb_status(packet.get("status", ""))



def due_date_within_window(due_date, now_utc, stale_days, lookahead_days):
    due_dt = parse_jira_datetime(due_date)
    if not due_dt:
        return False, None
    delta = (due_dt.date() - now_utc.date()).days
    return (-abs(stale_days) <= delta <= abs(lookahead_days)), delta


def compute_cr_review_score(packet):
    bucket = priority_bucket(packet.get("priority", ""))
    status_text = (packet.get("status", "") or "").lower()
    days_to_due = packet.get("days_to_due")
    overdue_days = packet.get("overdue_days")
    linked_feature_count = safe_int(packet.get("linked_feature_count"), 0)
    linked_active_feature_count = safe_int(packet.get("linked_active_feature_count"), 0)
    score = 0

    if bucket == "p1":
        score += 60
    elif bucket == "p2":
        score += 45
    elif bucket == "p0":
        score += 50
    else:
        score += 10

    if "ready for ccb" in status_text:
        score += 35
    elif "ccb" in status_text:
        score += 25
    elif "review" in status_text:
        score += 15
    else:
        score += 5

    if overdue_days is not None and overdue_days > 0:
        score += min(overdue_days, 21)
    elif days_to_due is not None:
        if days_to_due <= 3:
            score += 20
        elif days_to_due <= 7:
            score += 15
        elif days_to_due <= 14:
            score += 8
        elif days_to_due <= 30:
            score += 3
    if linked_feature_count > 0:
        score += min(linked_feature_count * 2, 10)
    if linked_active_feature_count > 0:
        score += min(linked_active_feature_count * 4, 16)
    return score


def is_raid_issue(issue_type, route_bucket):
    issue_type_l = (issue_type or "").lower()
    route_l = (route_bucket or "").lower()
    if route_l == "raid":
        return True
    return any(marker in issue_type_l for marker in ["raid", "risk", "issue", "dependency", "assumption", "action item"])


def summarize_linked_feature_context(linked_issues_context, config=None):
    context_text = str(linked_issues_context or "").strip()
    if not context_text:
        return {
            "linked_feature_count": 0,
            "linked_active_feature_count": 0,
            "linked_feature_keys": "",
            "linked_feature_context_summary": "",
            "feature_impact_severity": "",
        }
    feature_count = 0
    active_feature_count = 0
    feature_keys = []
    for part in context_text.split(" | "):
        chunk = (part or "").strip()
        if not chunk or "[" not in chunk or "]" not in chunk:
            continue
        prefix, bracket_payload = chunk.split("[", 1)
        bracket_payload = bracket_payload.rsplit("]", 1)[0]
        payload_parts = [value.strip() for value in bracket_payload.split("|")]
        if not payload_parts:
            continue
        linked_issue_type = payload_parts[0] if len(payload_parts) > 0 else ""
        linked_status = payload_parts[1] if len(payload_parts) > 1 else ""
        if not is_feature_issue(linked_issue_type, ""):
            continue
        feature_count += 1
        if not is_terminal_status(linked_status, config):
            active_feature_count += 1
        linked_issue_key = prefix.rsplit(":", 1)[-1].strip()
        if linked_issue_key and linked_issue_key not in feature_keys:
            feature_keys.append(linked_issue_key)
    if feature_count <= 0:
        return {
            "linked_feature_count": 0,
            "linked_active_feature_count": 0,
            "linked_feature_keys": "",
            "linked_feature_context_summary": "",
            "feature_impact_severity": "",
        }
    keys_text = ",".join(feature_keys[:10])
    summary = f"{active_feature_count} active of {feature_count} linked feature items"
    severity = "low"
    if active_feature_count >= 3 or feature_count >= 5:
        severity = "high"
    elif active_feature_count >= 1 or feature_count >= 2:
        severity = "medium"
    return {
        "linked_feature_count": feature_count,
        "linked_active_feature_count": active_feature_count,
        "linked_feature_keys": keys_text,
        "linked_feature_context_summary": summary,
        "feature_impact_severity": severity,
    }


def summarize_linked_defect_context(linked_issues_context, config=None):
    context_text = str(linked_issues_context or "").strip()
    if not context_text:
        return {
            "linked_defect_count": 0,
            "linked_active_defect_count": 0,
            "linked_open_p1_p2_defect_count": 0,
            "linked_defect_keys": "",
            "linked_defect_context_summary": "",
        }
    defect_count = 0
    active_defect_count = 0
    p1_p2_open_count = 0
    defect_keys = []
    for part in context_text.split(" | "):
        chunk = (part or "").strip()
        if not chunk or "[" not in chunk or "]" not in chunk:
            continue
        prefix, bracket_payload = chunk.split("[", 1)
        bracket_payload = bracket_payload.rsplit("]", 1)[0]
        payload_parts = [value.strip() for value in bracket_payload.split("|")]
        if not payload_parts:
            continue
        linked_issue_type = payload_parts[0] if len(payload_parts) > 0 else ""
        linked_status = payload_parts[1] if len(payload_parts) > 1 else ""
        linked_priority = payload_parts[2] if len(payload_parts) > 2 else ""
        if not is_defect_issue(linked_issue_type, ""):
            continue
        defect_count += 1
        if not is_terminal_status(linked_status, config):
            active_defect_count += 1
            if is_p1_or_p2_priority(linked_priority):
                p1_p2_open_count += 1
        linked_issue_key = prefix.rsplit(":", 1)[-1].strip()
        if linked_issue_key and linked_issue_key not in defect_keys:
            defect_keys.append(linked_issue_key)
    if defect_count <= 0:
        return {
            "linked_defect_count": 0,
            "linked_active_defect_count": 0,
            "linked_open_p1_p2_defect_count": 0,
            "linked_defect_keys": "",
            "linked_defect_context_summary": "",
        }
    keys_text = ",".join(defect_keys[:10])
    summary = f"{active_defect_count} active of {defect_count} linked defects; {p1_p2_open_count} active P1/P2"
    return {
        "linked_defect_count": defect_count,
        "linked_active_defect_count": active_defect_count,
        "linked_open_p1_p2_defect_count": p1_p2_open_count,
        "linked_defect_keys": keys_text,
        "linked_defect_context_summary": summary,
    }


def is_key_review_candidate_route(packet, include_raid):
    if is_change_request_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")):
        return True
    if include_raid and is_raid_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")):
        return True
    return False


def is_recently_updated(days_since_update, max_days_since_update):
    if days_since_update is None:
        return False
    return safe_int(days_since_update, 9999) <= max_days_since_update


def build_key_review_score(packet):
    base = compute_cr_review_score(packet)
    issue_type_l = (packet.get("issue_type", "") or "").lower()
    route_l = (packet.get("route_bucket", "") or "").lower()
    status_l = (packet.get("status", "") or "").lower()
    days_since_update = packet.get("days_since_update")

    if route_l == "raid" or "raid" in issue_type_l:
        base += 12
    if "escalat" in status_l:
        base += 12
    if days_since_update is not None:
        days = safe_int(days_since_update, 9999)
        if days <= 2:
            base += 12
        elif days <= 7:
            base += 8
        elif days <= 14:
            base += 3
        else:
            base -= min(days - 14, 25)
    return base


def write_key_review_excel(path, records):
    if Workbook is None:
        return ""
    wb = Workbook()
    ws = wb.active
    ws.title = "Top Review Items"
    headers = [
        "issue_key",
        "issue_type",
        "route_bucket",
        "status",
        "priority",
        "due_date",
        "days_to_due",
        "days_since_update",
        "urgency_bucket",
        "review_score",
        "score_debug",
        "selection_reason",
        "summary",
        "description",
        "comments_context",
        "source_field_availability",
        "assignee",
        "bundle_file",
        "data_file",
    ]
    ws.append(headers)
    for row in records:
        ws.append([row.get(h, "") for h in headers])
    wb.save(path)
    return path


def render_prompt_suite_for_packet(base_suite, packet):
    if is_change_request_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")):
        return dict(base_suite)
    raid_suite = {}
    replacements = [
        ("Change Request", "RAID Item"),
        ("CR ", "RAID "),
        ("CR:", "RAID:"),
        ("CCB", "governance board"),
    ]
    for key, value in base_suite.items():
        if not isinstance(value, str):
            raid_suite[key] = value
            continue
        text = value
        for src, dst in replacements:
            text = text.replace(src, dst)
        raid_suite[key] = text
    return raid_suite


def replace_cr_data_placeholder(prompt_text, cr_data_text):
    markers = ["[PASTE CR DATA HERE]", "[PASTE RAID DATA HERE]"]
    rendered = prompt_text
    replaced = False
    for marker in markers:
        if marker in rendered:
            rendered = rendered.replace(marker, cr_data_text)
            replaced = True
    if replaced:
        return rendered
    return f"{prompt_text.rstrip()}\n\nINPUT DATA:\n{cr_data_text}\n"


def to_review_mode_label(execution_mode):
    if execution_mode == "api":
        return "api_enabled_claude_first"
    if execution_mode == "no-api":
        return "no_api_deterministic_template"
    return "hybrid"


def build_cr_data_text(packet):
    governance = packet.get("governance_signals", {}) or {}
    extras = packet.get("extras_json", {}) or {}
    all_jira_fields = packet.get("all_jira_fields_json", {}) or {}
    availability = packet.get("source_field_availability", {}) or {}
    fields = [
        ("Issue Key", packet.get("issue_key", "")),
        ("Issue Type", packet.get("issue_type", "")),
        ("Route Bucket", packet.get("route_bucket", "")),
        ("Project Key", packet.get("project_key", "")),
        ("Project Name", packet.get("project_name", "")),
        ("Status", packet.get("status", "")),
        ("Priority", packet.get("priority", "")),
        ("Summary", packet.get("summary", "")),
        ("Description", packet.get("description", "")),
        ("Latest Comments", packet.get("comments_context", "")),
        ("Comment", get_extra(extras, "Comment")),
        ("Comments", get_extra(extras, "Comments")),
        ("Reason for Change", governance.get("reason_for_change", "")),
        ("Business Value/Benefit", governance.get("business_value_benefit", "")),
        ("Assignee", packet.get("assignee", "")),
        ("Reporter", packet.get("reporter", "")),
        ("Issue Id", packet.get("issue_id", "")),
        ("Created At", packet.get("created_at", "")),
        ("Resolved At", packet.get("resolved_at", "")),
        ("Team Name", get_extra(extras, "Team Name")),
        ("Team Id", get_extra(extras, "Team Id")),
        ("Product", get_extra(extras, "Custom field (Product)")),
        ("Product Group", get_extra(extras, "Custom field (Product Group)")),
        ("Product Line", get_extra(extras, "Custom field (Product Line)")),
        ("Endorser", governance.get("endorser", "")),
        ("Approvers", governance.get("approvers", "")),
        ("Due Date", packet.get("due_date", "")),
        ("Updated At", packet.get("updated_at", "")),
        ("Status Change History", governance.get("status_change_history", "")),
        ("Escalation Flag", get_extra(extras, "Custom field (Escalate)")),
        ("Impact", governance.get("impact", "")),
        ("Probability", governance.get("probability", "")),
        ("Risk Exposure Score", governance.get("risk_exposure_score", "")),
        ("Mitigation Plan", governance.get("mitigation_plan", "")),
        ("Contingency Plan", governance.get("contingency_plan", "")),
        ("Linked Issues Context", packet.get("linked_issues_context", "")),
        ("Linked Context Depth", packet.get("linked_context_depth", "")),
        ("Linked Defect Count", packet.get("linked_defect_count", "")),
        ("Linked Active Defect Count", packet.get("linked_active_defect_count", "")),
        ("Linked Open P1/P2 Defect Count", packet.get("linked_open_p1_p2_defect_count", "")),
        ("Linked Defect Keys", packet.get("linked_defect_keys", "")),
        ("Linked Defect Context Summary", packet.get("linked_defect_context_summary", "")),
        ("Linked Feature Count", packet.get("linked_feature_count", "")),
        ("Linked Active Feature Count", packet.get("linked_active_feature_count", "")),
        ("Feature Impact Severity", packet.get("feature_impact_severity", "")),
        ("Linked Feature Keys", packet.get("linked_feature_keys", "")),
        ("Linked Feature Context Summary", packet.get("linked_feature_context_summary", "")),
        ("Recent Change Context", packet.get("recent_change_context", "")),
        ("Time Sensitivity Summary", packet.get("time_sensitivity_summary", "")),
        (
            "Source Field Availability",
            "summary={summary}; description={description}; comments={comments}; team_metadata={team}; product_metadata={product}".format(
                summary=availability.get("summary", False),
                description=availability.get("description", False),
                comments=availability.get("comments", False),
                team=availability.get("team_metadata", False),
                product=availability.get("product_metadata", False),
            ),
        ),
    ]
    parts = []
    for key, value in fields:
        value_text = normalize_text(str(value or ""))
        if value_text:
            parts.append(f"{key}:\t{value_text}")
    extras_rows = flatten_extras_for_prompt(extras)
    if extras_rows:
        parts.append("All Jira Extra Fields (flattened):")
        for key, value in extras_rows:
            parts.append(f"Extra::{key}:\t{value}")
        parts.append("All Jira Extra Fields (raw json):")
        parts.append(json.dumps(extras, ensure_ascii=True))
    if all_jira_fields:
        parts.append("All Jira Fields (raw payload json):")
        parts.append(json.dumps(all_jira_fields, ensure_ascii=True))
    return "\n".join(parts)


def has_required_llm_context(packet):
    availability = packet.get("source_field_availability", {}) or {}
    extras = packet.get("extras_json", {}) or {}
    missing = []
    if not availability.get("summary", False):
        missing.append("summary")
    if not availability.get("description", False):
        missing.append("description")
    if not availability.get("comments", False):
        missing.append("comments")
    team_name = first_nonempty([get_extra(extras, key) for key in TEAM_METADATA_KEYS])
    if not team_name:
        missing.append("team_metadata")
    product_line = first_nonempty([get_extra(extras, key) for key in PRODUCT_METADATA_KEYS])
    if not product_line:
        missing.append("product_metadata")
    return (len(missing) == 0), missing


def ensure_cr_review_history_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_cr_review_history (
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            run_stamp TEXT NOT NULL,
            prompt_suite_name TEXT NOT NULL,
            prompt_suite_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            model_label TEXT NOT NULL,
            review_mode TEXT NOT NULL,
            review_score INTEGER NOT NULL,
            eligibility_reason TEXT NOT NULL,
            created_at_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_cr_review_history_issue
        ON issue_cr_review_history(client, account, issue_key, created_at_utc DESC);
        """
    )
    conn.commit()


def derive_issue_definition(issue_type, summary, extras):
    issue_type_l = (issue_type or "").lower()
    summary_l = (summary or "").lower()
    if "risk" in issue_type_l:
        return "Potential future event that may negatively impact delivery if not mitigated."
    if "issue" in issue_type_l:
        return "Active problem currently impacting delivery, quality, or timeline."
    if "action item" in issue_type_l:
        return "Assigned action required to progress mitigation or resolution activities."
    if "decision" in issue_type_l:
        return "Governance decision point requiring clear rationale, ownership, and downstream linkage."
    if "change request" in issue_type_l or "change" in issue_type_l:
        return "Requested change to scope, process, or delivery artifact requiring review/approval."
    if any(x in summary_l for x in ("risk", "issue", "decision", "action")):
        return "Governance item requiring triage and ownership."
    return "Delivery governance item requiring contextual interpretation."


def derive_impact_seed(issue_type, priority, status, extras, hygiene_context, sla_context):
    impact_fields = [
        get_extra(extras, "Custom field (Impact)"),
        get_extra(extras, "Custom field (Business Value/Benefit)"),
        get_extra(extras, "Custom field (Risk Exposure Score)"),
    ]
    impact_fields = [x for x in impact_fields if x]
    priority_text = (priority or "").strip()
    status_text = (status or "").strip()
    notes = []
    if priority_text:
        notes.append(f"Priority is {priority_text}.")
    if status_text:
        notes.append(f"Current status is {status_text}.")
    if impact_fields:
        notes.append("Impact indicators: " + "; ".join(impact_fields[:3]) + ".")
    if "sla_breach" in (hygiene_context or "").lower() or "breach_flag=1" in (sla_context or "").lower():
        notes.append("SLA risk signals are present.")
    if "escalat" in status_text.lower():
        notes.append("Item appears escalated and may require leadership attention.")
    return " ".join(notes).strip()


def derive_exec_seed(issue_key, issue_type, summary, status, assignee, impact_seed, linked_context, change_context):
    owner = assignee or "Unassigned owner"
    link_flag = "linked dependencies found" if linked_context else "no linked dependencies captured"
    change_flag = "recent changes detected" if change_context else "limited recent change history"
    return (
        f"{issue_key} ({issue_type}) is currently '{status}'. "
        f"Owner: {owner}. Summary: {normalize_text(summary)}. "
        f"{impact_seed} Context signals: {link_flag}; {change_flag}."
    ).strip()


def derive_question_pack(issue_type, route_bucket):
    issue_type_l = (issue_type or "").lower()
    route_l = (route_bucket or "").lower()
    questions = [
        "What is this item fundamentally about in one sentence?",
        "What is the likely business impact if unresolved?",
        "What action should leadership ask for next?",
    ]
    if "risk" in issue_type_l or route_l == "raid":
        questions.extend(
            [
                "Is mitigation quality sufficient based on available fields?",
                "Does this item indicate potential timeline or scope slippage?",
            ]
        )
    if "decision" in issue_type_l:
        questions.extend(
            [
                "Is decision rationale complete and actionable?",
                "Which dependent artifacts or teams are likely impacted?",
            ]
        )
    if "change" in issue_type_l:
        questions.extend(
            [
                "Is approval context strong enough to proceed?",
                "Does this request imply cost/schedule risk beyond current plan?",
            ]
        )
    return " | ".join(questions)


def derive_time_sensitivity(updated_at, due_date, status, priority, sla_context, now_utc, config=None, route_bucket=None):
    updated_dt = parse_jira_datetime(updated_at)
    due_dt = parse_jira_datetime(due_date)
    days_since_update = None
    days_to_due = None
    overdue_days = None

    if updated_dt:
        days_since_update = (now_utc - updated_dt).days
    if due_dt:
        days_to_due = (due_dt.date() - now_utc.date()).days
        overdue_days = abs(days_to_due) if days_to_due < 0 else 0

    breach_flag = "breach_flag=1" in (sla_context or "").lower()
    status_l = (status or "").lower()
    priority_l = (priority or "").lower()

    reasons = []
    urgency_bucket = "monitor"

    if days_to_due is not None and days_to_due < 0:
        urgency_bucket = "critical_now"
        reasons.append(f"Overdue by {abs(days_to_due)} day(s).")
    elif days_to_due is not None and days_to_due <= 7:
        urgency_bucket = "action_this_week"
        reasons.append(f"Due in {days_to_due} day(s).")
    if breach_flag:
        urgency_bucket = "critical_now"
        reasons.append("SLA breach flag is active.")
    stale_threshold_days = get_stale_threshold_days(config, route=route_bucket)
    if days_since_update is not None and days_since_update >= stale_threshold_days and urgency_bucket != "critical_now":
        urgency_bucket = "watch_stale"
        reasons.append(f"No update for {days_since_update} day(s).")
    if "blocked" in status_l or "escalat" in status_l:
        urgency_bucket = "critical_now"
        reasons.append(f"Status '{status}' indicates elevated risk.")
    if not reasons:
        reasons.append("No immediate time-critical trigger detected.")

    if "p0" in priority_l or "critical" in priority_l:
        reasons.append("High priority classification present.")

    summary = (
        f"Current date reference: {now_utc.date().isoformat()}; "
        f"urgency_bucket={urgency_bucket}; "
        f"days_to_due={'' if days_to_due is None else days_to_due}; "
        f"days_since_update={'' if days_since_update is None else days_since_update}; "
        f"overdue_days={'' if overdue_days is None else overdue_days}. "
        + " ".join(reasons)
    )
    return urgency_bucket, summary, days_to_due, days_since_update, overdue_days


def chunk_items(items, chunk_size):
    if chunk_size <= 0:
        return [items]
    return [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]


def parse_iso_datetime(value):
    text = (value or "").strip()
    if not text:
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def context_hash(packet):
    material = {
        "issue_key": packet.get("issue_key", ""),
        "issue_type": packet.get("issue_type", ""),
        "status": packet.get("status", ""),
        "description": packet.get("description", ""),
        "project_key": packet.get("project_key", ""),
        "priority": packet.get("priority", ""),
        "assignee": packet.get("assignee", ""),
        "reporter": packet.get("reporter", ""),
        "updated_at": packet.get("updated_at", ""),
        "due_date": packet.get("due_date", ""),
        "route_bucket": packet.get("route_bucket", ""),
        "project_name": packet.get("project_name", ""),
        "governance_signals": packet.get("governance_signals", {}),
        "urgency_bucket": packet.get("urgency_bucket", ""),
        "time_sensitivity_summary": packet.get("time_sensitivity_summary", ""),
        "days_to_due": packet.get("days_to_due", ""),
        "days_since_update": packet.get("days_since_update", ""),
        "overdue_days": packet.get("overdue_days", ""),
        "comments_context": packet.get("comments_context", ""),
        "linked_issues_context": packet.get("linked_issues_context", ""),
        "recent_change_context": packet.get("recent_change_context", ""),
        "hygiene_context": packet.get("hygiene_context", ""),
        "sla_context": packet.get("sla_context", ""),
        "extras_json": packet.get("extras_json", {}),
        "all_jira_fields_json": packet.get("all_jira_fields_json", {}),
        "source_field_availability": json.dumps(packet.get("source_field_availability", {}), ensure_ascii=True),
    }
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def ensure_review_state_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_insight_review_state (
            review_state_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            last_seen_context_hash TEXT,
            last_seen_at_utc TEXT,
            last_exported_context_hash TEXT,
            last_exported_at_utc TEXT,
            last_analyzed_context_hash TEXT,
            last_analyzed_at_utc TEXT,
            last_review_reason TEXT,
            last_urgency_bucket TEXT,
            updated_at_utc TEXT,
            UNIQUE(client, account, issue_key)
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_insight_review_state_lookup
        ON issue_insight_review_state(client, account, issue_key);
        """
    )
    conn.commit()


def load_review_state_map(conn, client, account):
    rows = conn.execute(
        """
        SELECT issue_key, COALESCE(last_analyzed_context_hash, ''), COALESCE(last_analyzed_at_utc, ''),
               COALESCE(last_exported_context_hash, ''), COALESCE(last_exported_at_utc, '')
        FROM issue_insight_review_state
        WHERE client = ? AND account = ?;
        """,
        (client, account),
    ).fetchall()
    state = {}
    for issue_key, analyzed_hash, analyzed_at, exported_hash, exported_at in rows:
        state[issue_key] = {
            "analyzed_hash": analyzed_hash,
            "analyzed_at": analyzed_at,
            "exported_hash": exported_hash,
            "exported_at": exported_at,
        }
    return state


def should_select_packet(packet, state, now_utc):
    cooldown_days = {
        "critical_now": 1,
        "action_this_week": 3,
        "watch_stale": 7,
        "monitor": 30,
    }
    current_hash = context_hash(packet)
    urgency = packet.get("urgency_bucket", "monitor")
    cooldown = cooldown_days.get(urgency, 14)
    if not state:
        return True, "new_issue", current_hash

    analyzed_hash = state.get("analyzed_hash", "")
    analyzed_at = state.get("analyzed_at", "")
    exported_hash = state.get("exported_hash", "")
    exported_at = state.get("exported_at", "")

    if not analyzed_hash:
        # Avoid repeated token spend if the same payload was already exported recently but not yet imported.
        if exported_hash == current_hash and exported_at:
            exported_dt = parse_iso_datetime(exported_at)
            if exported_dt and (now_utc - exported_dt).days < 1:
                return False, "recently_exported_same_context", current_hash
        return True, "never_analyzed", current_hash

    if analyzed_hash != current_hash:
        return True, "material_change_detected", current_hash

    analyzed_dt = parse_iso_datetime(analyzed_at)
    if not analyzed_dt:
        return True, "missing_analyzed_timestamp", current_hash
    days_since_analyzed = (now_utc - analyzed_dt).days
    if days_since_analyzed >= cooldown:
        return True, f"cooldown_elapsed_{cooldown}d", current_hash
    return False, f"unchanged_within_cooldown_{cooldown}d", current_hash


def upsert_review_state_seen(conn, client, account, issue_key, hash_value, now_iso):
    conn.execute(
        """
        INSERT INTO issue_insight_review_state(
            client, account, issue_key, last_seen_context_hash, last_seen_at_utc, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(client, account, issue_key) DO UPDATE SET
            last_seen_context_hash = excluded.last_seen_context_hash,
            last_seen_at_utc = excluded.last_seen_at_utc,
            updated_at_utc = excluded.updated_at_utc;
        """,
        (client, account, issue_key, hash_value, now_iso, now_iso),
    )


def upsert_review_state_exported(conn, client, account, issue_key, hash_value, now_iso, reason, urgency):
    conn.execute(
        """
        INSERT INTO issue_insight_review_state(
            client, account, issue_key, last_exported_context_hash, last_exported_at_utc,
            last_review_reason, last_urgency_bucket, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(client, account, issue_key) DO UPDATE SET
            last_exported_context_hash = excluded.last_exported_context_hash,
            last_exported_at_utc = excluded.last_exported_at_utc,
            last_review_reason = excluded.last_review_reason,
            last_urgency_bucket = excluded.last_urgency_bucket,
            updated_at_utc = excluded.updated_at_utc;
        """,
        (client, account, issue_key, hash_value, now_iso, reason, urgency, now_iso),
    )


def upsert_review_state_analyzed(conn, client, account, issue_key, hash_value, now_iso, urgency):
    conn.execute(
        """
        INSERT INTO issue_insight_review_state(
            client, account, issue_key, last_analyzed_context_hash, last_analyzed_at_utc,
            last_review_reason, last_urgency_bucket, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(client, account, issue_key) DO UPDATE SET
            last_analyzed_context_hash = excluded.last_analyzed_context_hash,
            last_analyzed_at_utc = excluded.last_analyzed_at_utc,
            last_review_reason = excluded.last_review_reason,
            last_urgency_bucket = excluded.last_urgency_bucket,
            updated_at_utc = excluded.updated_at_utc;
        """,
        (client, account, issue_key, hash_value, now_iso, "imported_analysis", urgency, now_iso),
    )


def build_issue_packet(conn, client, account, row, now_utc, config=None):
    (
        issue_key,
        issue_id,
        issue_type,
        status,
        summary,
        project_key,
        priority,
        assignee,
        reporter,
        updated_at,
        resolved_at,
        due_date,
        route_bucket,
        extras_json,
        payload_json,
    ) = row
    payload = select_best_payload(conn, client, account, issue_key, payload_json)
    payload_extras = payload.get("extras", {})
    if not isinstance(payload_extras, dict):
        payload_extras = {}
    extras = parse_extras(extras_json)
    merged_extras = dict(payload_extras)
    merged_extras.update(extras)
    description_raw = first_nonempty([payload.get("description", ""), get_extra(payload_extras, "Description")])
    created_at = first_nonempty([payload.get("created_at", ""), get_extra(payload_extras, "Created")])
    project_name = first_nonempty([payload.get("project_name", ""), get_extra(payload_extras, "Project Name")])
    effective_summary = derive_summary(summary, merged_extras)
    description = derive_description(description_raw, merged_extras)
    comments_context = summarize_comments_from_extras(extras_json)
    if not comments_context:
        comments_context = summarize_comments_from_extras(json.dumps(payload_extras, ensure_ascii=True))
    has_comment_source = bool(first_nonempty([get_extra(merged_extras, "Comment"), get_extra(merged_extras, "Comments"), comments_context]))
    has_description_source = bool(description)
    has_summary_source = bool(first_nonempty([summary, get_extra(merged_extras, "Summary"), get_extra(merged_extras, "Custom field (Summary)")]))
    has_team_source = bool(first_nonempty([get_extra(merged_extras, key) for key in TEAM_METADATA_KEYS]))
    has_product_source = bool(
        first_nonempty(
            [get_extra(merged_extras, key) for key in PRODUCT_METADATA_KEYS]
        )
    )
    linked_issues_context = aggregate_issue_links(conn, client, account, issue_key)
    linked_feature_context = summarize_linked_feature_context(linked_issues_context, config)
    linked_defect_context = summarize_linked_defect_context(linked_issues_context, config)
    recent_change_context = aggregate_issue_changes(conn, client, account, issue_key)
    hygiene_context = aggregate_hygiene(conn, client, account, issue_key)
    sla_context = aggregate_sla(conn, client, account, issue_key)
    issue_definition_seed = derive_issue_definition(issue_type, effective_summary, merged_extras)
    impact_seed = derive_impact_seed(issue_type, priority, status, merged_extras, hygiene_context, sla_context)
    exec_summary_seed = derive_exec_seed(
        issue_key=issue_key,
        issue_type=issue_type,
        summary=effective_summary,
        status=status,
        assignee=assignee,
        impact_seed=impact_seed,
        linked_context=linked_issues_context,
        change_context=recent_change_context,
    )
    analysis_question_pack = derive_question_pack(issue_type, route_bucket)
    urgency_bucket, time_sensitivity_summary, days_to_due, days_since_update, overdue_days = derive_time_sensitivity(
        updated_at=updated_at,
        due_date=due_date,
        status=status,
        priority=priority,
        sla_context=sla_context,
        now_utc=now_utc,
        config=config,
        route_bucket=route_bucket,
    )
    governance_signals = {
        "impact": get_extra(merged_extras, "Custom field (Impact)"),
        "probability": get_extra(merged_extras, "Custom field (Probability)"),
        "risk_exposure_score": get_extra(merged_extras, "Custom field (Risk Exposure Score)"),
        "mitigation_plan": get_extra(merged_extras, "Custom field (Mitigation Plan)"),
        "contingency_plan": get_extra(merged_extras, "Custom field (Contingency Plan)"),
        "reason_for_change": get_extra(merged_extras, "Custom field (Reason for Change)"),
        "business_value_benefit": get_extra(merged_extras, "Custom field (Business Value/Benefit)"),
        "approvers": get_extra(merged_extras, "Custom field (Approvers)"),
        "endorser": get_extra(merged_extras, "Custom field (Endorser)"),
        "status_change_history": get_extra(merged_extras, "Custom field (Status Change History)"),
    }
    packet = {
        "issue_key": issue_key,
        "issue_id": issue_id,
        "issue_type": issue_type,
        "status": status,
        "summary": effective_summary,
        "description": description,
        "project_key": project_key,
        "project_name": project_name,
        "priority": priority,
        "assignee": assignee,
        "reporter": reporter,
        "updated_at": updated_at,
        "created_at": created_at,
        "resolved_at": resolved_at,
        "due_date": due_date,
        "route_bucket": route_bucket,
        "issue_definition_seed": issue_definition_seed,
        "impact_seed": impact_seed,
        "exec_summary_seed": exec_summary_seed,
        "analysis_question_pack": analysis_question_pack,
        "governance_signals": governance_signals,
        "urgency_bucket": urgency_bucket,
        "time_sensitivity_summary": time_sensitivity_summary,
        "days_to_due": days_to_due,
        "days_since_update": days_since_update,
        "overdue_days": overdue_days,
        "comments_context": comments_context,
        "linked_issues_context": linked_issues_context,
        "linked_context_depth": 1,
        "linked_defect_count": linked_defect_context.get("linked_defect_count", 0),
        "linked_active_defect_count": linked_defect_context.get("linked_active_defect_count", 0),
        "linked_open_p1_p2_defect_count": linked_defect_context.get("linked_open_p1_p2_defect_count", 0),
        "linked_defect_keys": linked_defect_context.get("linked_defect_keys", ""),
        "linked_defect_context_summary": linked_defect_context.get("linked_defect_context_summary", ""),
        "linked_feature_count": linked_feature_context.get("linked_feature_count", 0),
        "linked_active_feature_count": linked_feature_context.get("linked_active_feature_count", 0),
        "feature_impact_severity": linked_feature_context.get("feature_impact_severity", ""),
        "linked_feature_keys": linked_feature_context.get("linked_feature_keys", ""),
        "linked_feature_context_summary": linked_feature_context.get("linked_feature_context_summary", ""),
        "recent_change_context": recent_change_context,
        "hygiene_context": hygiene_context,
        "sla_context": sla_context,
        "extras_json": merged_extras,
        "payload_json": payload,
        "all_jira_fields_json": payload,
        "source_field_availability": {
            "summary": has_summary_source,
            "description": has_description_source,
            "comments": has_comment_source,
            "team_metadata": has_team_source,
            "product_metadata": has_product_source,
        },
    }
    return packet


def fetch_issue_context_row_by_key(conn, client, account, issue_key):
    return conn.execute(
        """
        SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
               COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
               COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
               COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{}')
        FROM issue_current ic
        LEFT JOIN issue_history ih
          ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
        WHERE ic.client = ? AND ic.account = ? AND ic.issue_key = ?
        LIMIT 1;
        """,
        (client, account, issue_key),
    ).fetchone()


def safe_int(value, default=0):
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (ValueError, TypeError):
        return default


def queue_sort_key(packet):
    urgency_rank = {
        "critical_now": 0,
        "action_this_week": 1,
        "watch_stale": 2,
        "monitor": 3,
    }
    reason_rank = {
        "material_change_detected": 0,
        "new_issue": 1,
        "never_analyzed": 2,
        "missing_analyzed_timestamp": 3,
    }
    urgency = packet.get("urgency_bucket", "monitor")
    reason = packet.get("selection_reason", "")
    overdue_days = safe_int(packet.get("overdue_days"), 0)
    days_to_due = safe_int(packet.get("days_to_due"), 9999)
    stale_days = safe_int(packet.get("days_since_update"), 0)
    priority_text = str(packet.get("priority", "")).lower()
    priority_rank = 1
    if "p0" in priority_text or "critical" in priority_text:
        priority_rank = 0
    elif "p1" in priority_text or "highest" in priority_text:
        priority_rank = 1
    elif "p2" in priority_text or "high" in priority_text:
        priority_rank = 2
    elif "p3" in priority_text or "medium" in priority_text:
        priority_rank = 3
    else:
        priority_rank = 4
    return (
        urgency_rank.get(urgency, 9),
        priority_rank,
        -overdue_days,
        days_to_due,
        -stale_days,
        reason_rank.get(reason, 9),
        packet.get("issue_key", ""),
    )


def is_active_status(status_text, config=None, route=None):
    return not is_terminal_status(status_text, config, route=route)


def is_p1_ready_for_ccb(packet):
    return priority_bucket(packet.get("priority", "")) == "p1" and is_ready_for_ccb_status(packet.get("status", ""))


def write_queue_file(queue_csv, stamp, packets, batch_size):
    sorted_packets = sorted(packets, key=queue_sort_key)
    generated_at = dt.datetime.now(dt.timezone.utc).isoformat()
    with open(queue_csv, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "queue_generated_at_utc",
                "queue_stamp",
                "issue_key",
                "issue_type",
                "status",
                "priority",
                "assignee",
                "route_bucket",
                "urgency_bucket",
                "selection_reason",
                "days_to_due",
                "overdue_days",
                "days_since_update",
                "recommended_batch_number",
                "recommended_batch_position",
                "time_sensitivity_summary",
                "summary",
            ]
        )
        for idx, packet in enumerate(sorted_packets, start=1):
            batch_number = ((idx - 1) // batch_size) + 1 if batch_size > 0 else 1
            batch_position = ((idx - 1) % batch_size) + 1 if batch_size > 0 else idx
            writer.writerow(
                [
                    generated_at,
                    stamp,
                    packet.get("issue_key", ""),
                    packet.get("issue_type", ""),
                    packet.get("status", ""),
                    packet.get("priority", ""),
                    packet.get("assignee", ""),
                    packet.get("route_bucket", ""),
                    packet.get("urgency_bucket", ""),
                    packet.get("selection_reason", ""),
                    packet.get("days_to_due", ""),
                    packet.get("overdue_days", ""),
                    packet.get("days_since_update", ""),
                    batch_number,
                    batch_position,
                    packet.get("time_sensitivity_summary", ""),
                    packet.get("summary", ""),
                ]
            )


def write_review_queue_csv(root, client, account, stamp, packets, batch_size, config=None):
    queue_csv = os.path.join(root, "outputs", "consumer", f"smart_review_queue_{client}_{account}.csv")
    active_queue_csv = os.path.join(root, "outputs", "consumer", f"smart_review_queue_active_only_{client}_{account}.csv")
    write_queue_file(queue_csv=queue_csv, stamp=stamp, packets=packets, batch_size=batch_size)
    active_packets = [
        packet
        for packet in packets
        if is_active_status(packet.get("status", ""), config, route=packet.get("route_bucket", ""))
    ]
    write_queue_file(queue_csv=active_queue_csv, stamp=stamp, packets=active_packets, batch_size=batch_size)
    return {
        "all_queue_csv": queue_csv,
        "active_only_queue_csv": active_queue_csv,
        "all_queue_count": len(packets),
        "active_only_queue_count": len(active_packets),
    }


def zip_run_directory(run_dir, zip_path):
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for current_root, _, files in os.walk(run_dir):
            for name in files:
                full_path = os.path.join(current_root, name)
                rel_path = os.path.relpath(full_path, run_dir)
                zf.write(full_path, arcname=rel_path)


def ensure_insight_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_insight_snapshot (
            insight_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            analyzed_at_utc TEXT NOT NULL,
            source_batch_id INTEGER,
            analyst_name TEXT,
            prompt_version TEXT,
            model_label TEXT,
            issue_intent TEXT,
            business_impact_summary TEXT,
            impact_domain TEXT,
            severity_assessment TEXT,
            resolution_confidence TEXT,
            blocker_likelihood REAL,
            next_best_action TEXT,
            exec_brief TEXT,
            missing_information TEXT,
            analysis_confidence TEXT,
            raw_response_json TEXT,
            UNIQUE(client, account, issue_key, analyzed_at_utc)
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_insight_snapshot_latest
        ON issue_insight_snapshot(client, account, issue_key, analyzed_at_utc DESC);
        """
    )
    conn.commit()


def fetch_issue_context_rows(conn, client, account, limit):
    if limit and limit > 0:
        rows = conn.execute(
            """
            SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
                   COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
                   COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
                   COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{}')
            FROM issue_current ic
            LEFT JOIN issue_history ih
              ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
            WHERE ic.client = ? AND ic.account = ?
            ORDER BY ic.active_flag DESC, ic.updated_at DESC, ic.issue_key
            LIMIT ?;
            """,
            (client, account, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
                   COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
                   COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
                   COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{}')
            FROM issue_current ic
            LEFT JOIN issue_history ih
              ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
            WHERE ic.client = ? AND ic.account = ?
            ORDER BY ic.active_flag DESC, ic.updated_at DESC, ic.issue_key;
            """,
            (client, account),
        ).fetchall()
    return rows


def fetch_cr_review_context_rows(conn, client, account, limit):
    """Optimized fetch for CR review: retrieves Change Requests that are either
    P1/P2 priority or already in Ready for CCB status."""
    where_clauses = [
        "ic.client = ?",
        "ic.account = ?",
        "ic.route_bucket = 'change'",
        "("
        "ic.priority LIKE 'P1%' OR ic.priority LIKE 'P2%' OR ic.priority LIKE 'P0%' "
        "OR LOWER(COALESCE(ic.status, '')) LIKE '%ready for ccb%'"
        ")",
    ]
    params = [client, account]
    where_sql = " AND ".join(where_clauses)
    limit_sql = f" LIMIT {limit}" if limit and limit > 0 else ""

    sql = f"""
        SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
               COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
               COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
               COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{{}}')
        FROM issue_current ic
        LEFT JOIN issue_history ih
          ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
        WHERE {where_sql}
        ORDER BY ic.active_flag DESC, ic.updated_at DESC, ic.issue_key{limit_sql};
    """
    return conn.execute(sql, params).fetchall()


def aggregate_issue_links(conn, client, account, issue_key):
    current_row = conn.execute(
        """
        SELECT last_seen_batch_id
        FROM issue_current
        WHERE client = ? AND account = ? AND issue_key = ?
        LIMIT 1;
        """,
        (client, account, issue_key),
    ).fetchone()
    if not current_row:
        return ""
    links = conn.execute(
        """
        SELECT link_direction, link_type, target_value,
               COALESCE(target_issue_key_hint, ''), COALESCE(target_issue_id_hint, '')
        FROM issue_link
        WHERE client = ? AND account = ? AND issue_key = ? AND batch_id = ?
        ORDER BY link_id DESC
        LIMIT 25;
        """,
        (client, account, issue_key, current_row[0]),
    ).fetchall()
    if not links:
        return ""
    parts = []
    for direction, link_type, target_value, target_key_hint, target_id_hint in links:
        target_row = None
        for candidate_key in [target_key_hint, target_value]:
            value = (candidate_key or "").strip()
            if re.match(r"^[A-Za-z]+-\d+$", value):
                target_row = conn.execute(
                    """
                    SELECT issue_key, COALESCE(issue_type, ''), COALESCE(status, ''), COALESCE(summary, '')
                    FROM issue_current
                    WHERE client = ? AND account = ? AND issue_key = ?
                    LIMIT 1;
                    """,
                    (client, account, value),
                ).fetchone()
                if target_row:
                    break
        if not target_row:
            for candidate_id in [target_id_hint, target_value]:
                value = (candidate_id or "").strip()
                if value.isdigit():
                    target_row = conn.execute(
                        """
                        SELECT issue_key, COALESCE(issue_type, ''), COALESCE(status, ''), COALESCE(summary, '')
                        FROM issue_current
                        WHERE client = ? AND account = ? AND issue_id = ?
                        LIMIT 1;
                        """,
                        (client, account, value),
                    ).fetchone()
                    if target_row:
                        break
        if target_row:
            target_priority = conn.execute(
                """
                SELECT COALESCE(priority, '')
                FROM issue_current
                WHERE client = ? AND account = ? AND issue_key = ?
                LIMIT 1;
                """,
                (client, account, target_row[0]),
            ).fetchone()
            priority_value = target_priority[0] if target_priority else ""
            parts.append(
                f"{direction}:{link_type}:{target_row[0]}[{target_row[1]}|{target_row[2]}|{priority_value}|{normalize_text(target_row[3])}]"
            )
        else:
            parts.append(f"{direction}:{link_type}:{target_value}")
    return " | ".join(parts)


def aggregate_issue_changes(conn, client, account, issue_key):
    changes = conn.execute(
        """
        SELECT changed_at_utc, change_type, changed_fields_json
        FROM issue_change
        WHERE client = ? AND account = ? AND issue_key = ?
        ORDER BY change_id DESC
        LIMIT 10;
        """,
        (client, account, issue_key),
    ).fetchall()
    if not changes:
        return ""
    parts = []
    for changed_at, change_type, fields_json in changes:
        parts.append(f"{changed_at}:{change_type}:{fields_json}")
    return " | ".join(parts)


def aggregate_hygiene(conn, client, account, issue_key):
    findings = conn.execute(
        """
        SELECT finding_type, severity, details
        FROM hygiene_finding
        WHERE client = ? AND account = ? AND issue_key = ?
        ORDER BY finding_id DESC
        LIMIT 10;
        """,
        (client, account, issue_key),
    ).fetchall()
    if not findings:
        return ""
    return " | ".join([f"{f}:{s}:{normalize_text(d)}" for f, s, d in findings])


def aggregate_sla(conn, client, account, issue_key):
    row = conn.execute(
        """
        SELECT open_age_days, stale_days_since_update, overdue_days, breach_flag
        FROM issue_sla_snapshot
        WHERE client = ? AND account = ? AND issue_key = ?
        ORDER BY snapshot_id DESC
        LIMIT 1;
        """,
        (client, account, issue_key),
    ).fetchone()
    if not row:
        return ""
    return (
        f"open_age_days={row[0]}; stale_days_since_update={row[1]}; "
        f"overdue_days={row[2]}; breach_flag={row[3]}"
    )


def summarize_comments_from_extras(extras_json):
    try:
        extras = json.loads(extras_json or "{}")
    except json.JSONDecodeError:
        return ""
    comments = []
    for key, value in extras.items():
        if "comment" in key.lower() and str(value).strip():
            text = normalize_text(str(value))
            if ";" in text:
                parts = text.split(";", 2)
                text = parts[2] if len(parts) >= 3 else text
            comments.append(f"{key}:{text}")
    return " | ".join(comments[:5])


def first_nonempty(values):
    for value in values:
        if normalize_text(str(value or "")):
            return normalize_text(str(value))
    return ""


def derive_description(primary_description, extras):
    return first_nonempty(
        [
            primary_description,
            get_extra(extras, "Description"),
            get_extra(extras, "Custom field (Description)"),
            get_extra(extras, "Custom field (Reason for Change)"),
            get_extra(extras, "Custom field (Description Template)"),
        ]
    )


def derive_summary(summary, extras):
    return first_nonempty(
        [
            summary,
            get_extra(extras, "Summary"),
            get_extra(extras, "Custom field (Summary)"),
            get_extra(extras, "Custom field (Title)"),
            derive_description("", extras),
        ]
    )


def flatten_extras_for_prompt(extras):
    if not isinstance(extras, dict) or not extras:
        return []
    rows = []
    for key in sorted(extras.keys(), key=lambda x: str(x).lower()):
        value = extras.get(key)
        value_text = normalize_text(str(value or ""))
        if value_text:
            rows.append((str(key), value_text))
    return rows


def export_pack(root, client, account, limit, batch_size, selection_mode):
    ensure_dirs(root)
    config = load_pipeline_config(root)
    conn, db_path = connect_db(root)
    try:
        ensure_review_state_table(conn)
        rows = fetch_issue_context_rows(conn, client, account, limit)
        state_map = load_review_state_map(conn, client, account)
        stamp = utc_stamp()
        run_folder_name = f"{client}_{account}_{stamp}"
        run_dir = os.path.join(root, "outputs", "insight", "runs", run_folder_name)
        os.makedirs(run_dir, exist_ok=True)
        out_csv = os.path.join(run_dir, "llm_input_pack.csv")
        out_jsonl = os.path.join(run_dir, "llm_input_packets.jsonl")
        prompt_txt = os.path.join(run_dir, "llm_prompt_template.txt")
        selection_summary_path = os.path.join(run_dir, "llm_selection_summary.json")

        now_utc = dt.datetime.now(dt.timezone.utc)
        now_iso = now_utc.isoformat()
        column_headers = [
            "issue_key",
            "issue_type",
            "status",
            "summary",
            "project_key",
            "priority",
            "assignee",
            "reporter",
            "updated_at",
            "due_date",
            "route_bucket",
            "issue_definition_seed",
            "impact_seed",
            "exec_summary_seed",
            "analysis_question_pack",
            "governance_signals",
            "urgency_bucket",
            "time_sensitivity_summary",
            "days_to_due",
            "days_since_update",
            "overdue_days",
            "comments_context",
            "linked_issues_context",
            "recent_change_context",
            "hygiene_context",
            "sla_context",
            "extras_json",
            "selection_reason",
        ]
        selected_packets = []
        skipped_reason_counts = {}
        selected_reason_counts = {}
        for row in rows:
            packet = build_issue_packet(conn, client, account, row, now_utc, config)
            selected = True
            reason = "full_export"
            hash_value = context_hash(packet)
            if selection_mode == "smart":
                selected, reason, hash_value = should_select_packet(packet, state_map.get(packet["issue_key"]), now_utc)
            packet["selection_reason"] = reason
            packet["context_hash"] = hash_value
            upsert_review_state_seen(conn, client, account, packet["issue_key"], hash_value, now_iso)
            if selected:
                upsert_review_state_exported(
                    conn,
                    client,
                    account,
                    packet["issue_key"],
                    hash_value,
                    now_iso,
                    reason,
                    packet.get("urgency_bucket", "monitor"),
                )
                selected_packets.append(packet)
                selected_reason_counts[reason] = selected_reason_counts.get(reason, 0) + 1
            else:
                skipped_reason_counts[reason] = skipped_reason_counts.get(reason, 0) + 1
        conn.commit()

        with open(out_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(column_headers)
            for packet in selected_packets:
                writer.writerow(
                    [
                        packet.get("issue_key", ""),
                        packet.get("issue_type", ""),
                        packet.get("status", ""),
                        packet.get("summary", ""),
                        packet.get("project_key", ""),
                        packet.get("priority", ""),
                        packet.get("assignee", ""),
                        packet.get("reporter", ""),
                        packet.get("updated_at", ""),
                        packet.get("due_date", ""),
                        packet.get("route_bucket", ""),
                        packet.get("issue_definition_seed", ""),
                        packet.get("impact_seed", ""),
                        packet.get("exec_summary_seed", ""),
                        packet.get("analysis_question_pack", ""),
                        json.dumps(packet.get("governance_signals", {}), ensure_ascii=True),
                        packet.get("urgency_bucket", ""),
                        packet.get("time_sensitivity_summary", ""),
                        "" if packet.get("days_to_due") is None else packet.get("days_to_due"),
                        "" if packet.get("days_since_update") is None else packet.get("days_since_update"),
                        "" if packet.get("overdue_days") is None else packet.get("overdue_days"),
                        packet.get("comments_context", ""),
                        packet.get("linked_issues_context", ""),
                        packet.get("recent_change_context", ""),
                        packet.get("hygiene_context", ""),
                        packet.get("sla_context", ""),
                        json.dumps(packet.get("extras_json", {}), ensure_ascii=True),
                        packet.get("selection_reason", ""),
                    ]
                )

        with open(out_jsonl, "w", encoding="utf-8") as handle:
            for packet in selected_packets:
                handle.write(json.dumps(packet, ensure_ascii=True) + "\n")

        batch_root = os.path.join(run_dir, "batches")
        os.makedirs(batch_root, exist_ok=True)
        batches = chunk_items(selected_packets, batch_size)
        batch_manifest = []
        for idx, batch in enumerate(batches, start=1):
            batch_csv = os.path.join(batch_root, f"llm_input_batch_{idx:03d}.csv")
            batch_jsonl = os.path.join(batch_root, f"llm_input_batch_{idx:03d}.jsonl")
            batch_prompt = os.path.join(batch_root, f"llm_prompt_batch_{idx:03d}.txt")
            with open(batch_csv, "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(column_headers)
                for packet in batch:
                    writer.writerow(
                        [
                            packet.get("issue_key", ""),
                            packet.get("issue_type", ""),
                            packet.get("status", ""),
                            packet.get("summary", ""),
                            packet.get("project_key", ""),
                            packet.get("priority", ""),
                            packet.get("assignee", ""),
                            packet.get("reporter", ""),
                            packet.get("updated_at", ""),
                            packet.get("due_date", ""),
                            packet.get("route_bucket", ""),
                            packet.get("issue_definition_seed", ""),
                            packet.get("impact_seed", ""),
                            packet.get("exec_summary_seed", ""),
                            packet.get("analysis_question_pack", ""),
                            json.dumps(packet.get("governance_signals", {}), ensure_ascii=True),
                            packet.get("urgency_bucket", ""),
                            packet.get("time_sensitivity_summary", ""),
                            packet.get("days_to_due", ""),
                            packet.get("days_since_update", ""),
                            packet.get("overdue_days", ""),
                            packet.get("comments_context", ""),
                            packet.get("linked_issues_context", ""),
                            packet.get("recent_change_context", ""),
                            packet.get("hygiene_context", ""),
                            packet.get("sla_context", ""),
                            json.dumps(packet.get("extras_json", {}), ensure_ascii=True),
                            packet.get("selection_reason", ""),
                        ]
                    )
            with open(batch_jsonl, "w", encoding="utf-8") as handle:
                for packet in batch:
                    handle.write(json.dumps(packet, ensure_ascii=True) + "\n")
            batch_prompt_text = f"""You are analyzing Jira RAID/CR issues for business insights.
Return ONLY CSV rows or JSON objects that include these fields for each issue_key:
issue_key,issue_intent,business_impact_summary,impact_domain,severity_assessment,resolution_confidence,blocker_likelihood,next_best_action,exec_brief,missing_information,analysis_confidence

Rules:
- You MUST return exactly one output row per input issue_key ({len(batch)} total). Do not skip any issue.
- Use current date reference {now_utc.date().isoformat()} for all time-sensitive assessments.
- Consider summary, status, due_date, urgency_bucket, time_sensitivity_summary, days_to_due, days_since_update, issue_definition_seed, impact_seed, governance_signals, comments_context, linked_issues_context, recent_change_context, hygiene_context, and sla_context.
- Keep business_impact_summary and exec_brief concise, plain-language, and executive-ready.
- blocker_likelihood must be a number from 0.0 to 1.0.
- analysis_confidence values: low, medium, high.
- Do not omit issue_key.
- If information is missing or ambiguous, explicitly note that in missing_information.
- Prefer impact_domain from: scope,schedule,cost,quality,compliance,operational,reputation,multi-domain.
- For overdue/due-soon/stale items, make next_best_action explicitly time-bound (e.g., "within 24h", "this week").
- Keep exec_brief action-oriented and reference time sensitivity when present.

Source file to analyze:
{batch_csv}
"""
            with open(batch_prompt, "w", encoding="utf-8") as handle:
                handle.write(batch_prompt_text)
            batch_manifest.append(
                {
                    "batch_number": idx,
                    "record_count": len(batch),
                    "input_csv": batch_csv,
                    "input_jsonl": batch_jsonl,
                    "prompt_template_txt": batch_prompt,
                }
            )

        batch_manifest_path = os.path.join(run_dir, "llm_input_batch_manifest.json")
        with open(batch_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "batch_size": batch_size,
                    "batch_count": len(batch_manifest),
                    "selected_records": len(selected_packets),
                    "batches": batch_manifest,
                },
                handle,
                indent=2,
            )

        with open(selection_summary_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "input_record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                    "skipped_record_count": len(rows) - len(selected_packets),
                    "selected_reasons": selected_reason_counts,
                    "skipped_reasons": skipped_reason_counts,
                },
                handle,
                indent=2,
            )
        run_manifest_path = os.path.join(run_dir, "run_manifest.json")
        with open(run_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                    "batch_count": len(batch_manifest),
                    "batch_size": batch_size,
                    "artifacts": {
                        "input_pack_csv": out_csv,
                        "input_packets_jsonl": out_jsonl,
                        "prompt_template_txt": prompt_txt,
                        "selection_summary_json": selection_summary_path,
                        "batch_manifest_json": batch_manifest_path,
                    },
                },
                handle,
                indent=2,
            )
        bundle_zip = os.path.join(root, "outputs", "insight", "packages", f"insight_run_{run_folder_name}.zip")
        zip_run_directory(run_dir=run_dir, zip_path=bundle_zip)
        latest_run_pointer = os.path.join(root, "outputs", "insight", "latest_run.json")
        with open(latest_run_pointer, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "run_dir": run_dir,
                    "bundle_zip": bundle_zip,
                    "selection_mode": selection_mode,
                    "selected_record_count": len(selected_packets),
                    "batch_count": len(batch_manifest),
                },
                handle,
                indent=2,
            )
        review_queue_meta = write_review_queue_csv(
            root=root,
            client=client,
            account=account,
            stamp=stamp,
            packets=selected_packets,
            batch_size=batch_size,
            config=config,
        )

        prompt = f"""You are analyzing Jira RAID/CR issues for business insights.
Return ONLY CSV rows or JSON objects that include these fields for each issue_key:
issue_key,issue_intent,business_impact_summary,impact_domain,severity_assessment,resolution_confidence,blocker_likelihood,next_best_action,exec_brief,missing_information,analysis_confidence

Rules:
- You MUST return exactly one output row per input issue_key ({len(selected_packets)} total). Do not skip any issue.
- Use current date reference {now_utc.date().isoformat()} for all time-sensitive assessments.
- Consider summary, status, due_date, urgency_bucket, time_sensitivity_summary, days_to_due, days_since_update, issue_definition_seed, impact_seed, governance_signals, comments_context, linked_issues_context, recent_change_context, hygiene_context, and sla_context.
- Keep business_impact_summary and exec_brief concise, plain-language, and executive-ready.
- blocker_likelihood must be a number from 0.0 to 1.0.
- analysis_confidence values: low, medium, high.
- Do not omit issue_key.
- If information is missing or ambiguous, explicitly note that in missing_information.
- Prefer impact_domain from: scope,schedule,cost,quality,compliance,operational,reputation,multi-domain.
- For overdue/due-soon/stale items, make next_best_action explicitly time-bound (e.g., "within 24h", "this week").
- Keep exec_brief action-oriented and reference time sensitivity when present.

Source file to analyze:
{out_csv}
"""
        with open(prompt_txt, "w", encoding="utf-8") as handle:
            handle.write(prompt)

        print(
            json.dumps(
                {
                    "status": "exported",
                    "db_path": db_path,
                    "run_dir": run_dir,
                    "run_bundle_zip": bundle_zip,
                    "input_pack_csv": out_csv,
                    "input_packets_jsonl": out_jsonl,
                    "prompt_template_txt": prompt_txt,
                    "selection_summary_json": selection_summary_path,
                    "latest_run_json": latest_run_pointer,
                    "smart_review_queue_csv": review_queue_meta["all_queue_csv"],
                    "smart_review_queue_active_only_csv": review_queue_meta["active_only_queue_csv"],
                    "smart_review_queue_count": review_queue_meta["all_queue_count"],
                    "smart_review_queue_active_only_count": review_queue_meta["active_only_queue_count"],
                    "selection_mode": selection_mode,
                    "batch_manifest_json": batch_manifest_path,
                    "batch_count": len(batch_manifest),
                    "batch_size": batch_size,
                    "record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                },
                indent=2,
            )
        )
    finally:
        conn.close()


def export_cr_review_pack(
    root,
    client,
    account,
    limit,
    batch_size,
    selection_mode,
    execution_mode,
    prompt_suite_path,
    prompt_version,
    model_label,
    near_term_lookahead_days,
    stale_past_days,
):
    ensure_dirs(root)
    config = load_pipeline_config(root)
    conn, db_path = connect_db(root)
    try:
        ensure_review_state_table(conn)
        ensure_cr_review_history_table(conn)
        rows = fetch_cr_review_context_rows(conn, client, account, limit)
        state_map = load_review_state_map(conn, client, account)
        suite = load_cr_prompt_suite(prompt_suite_path)
        stamp = utc_stamp()
        run_folder_name = f"{client}_{account}_{stamp}_cr_review"
        run_dir = os.path.join(root, "outputs", "insight", "runs", run_folder_name)
        os.makedirs(run_dir, exist_ok=True)
        prompts_root = os.path.join(run_dir, "prompts")
        os.makedirs(prompts_root, exist_ok=True)
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_iso = now_utc.isoformat()

        selected_packets = []
        selected_reason_counts = {}
        skipped_reason_counts = {}

        for row in rows:
            packet = build_issue_packet(conn, client, account, row, now_utc, config)
            context_hash_value = context_hash(packet)
            upsert_review_state_seen(conn, client, account, packet["issue_key"], context_hash_value, now_iso)

            if not is_change_request_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")):
                skipped_reason_counts["not_change_request"] = skipped_reason_counts.get("not_change_request", 0) + 1
                continue

            if not is_ccb_cr_candidate(packet.get("priority", ""), packet.get("status", "")):
                skipped_reason_counts["not_p1_or_p2_or_ready_for_ccb"] = skipped_reason_counts.get("not_p1_or_p2_or_ready_for_ccb", 0) + 1
                continue

            due_ok, days_to_due_window = due_date_within_window(
                due_date=packet.get("due_date", ""),
                now_utc=now_utc,
                stale_days=stale_past_days,
                lookahead_days=near_term_lookahead_days,
            )
            status_is_ready_for_ccb = is_ready_for_ccb_status(packet.get("status", ""))
            if not due_ok and not status_is_ready_for_ccb:
                skipped_reason_counts["due_date_not_near_term"] = skipped_reason_counts.get("due_date_not_near_term", 0) + 1
                continue

            selected = True
            reason = "meets_cr_priority_and_due_window"
            if selection_mode == "smart":
                if should_force_include_ccb_cr(packet):
                    selected = True
                    reason = f"{reason}|ready_for_ccb_status"
                else:
                    selected, smart_reason, context_hash_value = should_select_packet(packet, state_map.get(packet["issue_key"]), now_utc)
                    reason = f"{reason}|{smart_reason}"
            packet["selection_reason"] = reason
            packet["context_hash"] = context_hash_value
            packet["days_to_due_window"] = days_to_due_window
            packet["cr_review_score"] = compute_cr_review_score(packet)
            if selected:
                upsert_review_state_exported(
                    conn,
                    client,
                    account,
                    packet["issue_key"],
                    context_hash_value,
                    now_iso,
                    reason,
                    packet.get("urgency_bucket", "monitor"),
                )
                selected_packets.append(packet)
                selected_reason_counts[reason] = selected_reason_counts.get(reason, 0) + 1
            else:
                skipped_reason_counts[reason] = skipped_reason_counts.get(reason, 0) + 1

        selected_packets = sorted(selected_packets, key=lambda x: (-safe_int(x.get("cr_review_score"), 0), queue_sort_key(x)))
        conn.commit()

        candidates_csv = os.path.join(run_dir, "cr_review_candidates.csv")
        with open(candidates_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "queue_generated_at_utc",
                    "issue_key",
                    "issue_type",
                    "status",
                    "priority",
                    "due_date",
                    "days_to_due",
                    "days_to_due_window",
                    "cr_review_score",
                    "linked_feature_count",
                    "linked_active_feature_count",
                    "feature_impact_severity",
                    "linked_feature_keys",
                    "selection_reason",
                    "summary",
                    "assignee",
                ]
            )
            for packet in selected_packets:
                writer.writerow(
                    [
                        now_iso,
                        packet.get("issue_key", ""),
                        packet.get("issue_type", ""),
                        packet.get("status", ""),
                        packet.get("priority", ""),
                        packet.get("due_date", ""),
                        packet.get("days_to_due", ""),
                        packet.get("days_to_due_window", ""),
                        packet.get("cr_review_score", ""),
                        packet.get("linked_feature_count", 0),
                        packet.get("linked_active_feature_count", 0),
                        packet.get("feature_impact_severity", ""),
                        packet.get("linked_feature_keys", ""),
                        packet.get("selection_reason", ""),
                        packet.get("summary", ""),
                        packet.get("assignee", ""),
                    ]
                )

        prompts_manifest = []
        api_jobs = []
        section_specs = [
            ("summary_prompt", "prompt_01_cr_summary.txt"),
            ("executive_prompt", "prompt_02_executive_lens.txt"),
            ("project_manager_prompt", "prompt_03_project_manager_lens.txt"),
            ("technical_prompt", "prompt_04_technical_team_lens.txt"),
            ("combined_prompt", "prompt_05_full_ccb_package.txt"),
        ]
        for packet in selected_packets:
            issue_key = packet.get("issue_key", "unknown")
            issue_dir = os.path.join(prompts_root, issue_key)
            os.makedirs(issue_dir, exist_ok=True)
            cr_data_txt = os.path.join(issue_dir, "cr_data.txt")
            cr_data_text = build_cr_data_text(packet)
            with open(cr_data_txt, "w", encoding="utf-8") as handle:
                handle.write(cr_data_text + "\n")

            prompt_files = {}
            for suite_key, output_name in section_specs:
                rendered = replace_cr_data_placeholder(str(suite.get(suite_key, "")), cr_data_text)
                prompt_path = os.path.join(issue_dir, output_name)
                with open(prompt_path, "w", encoding="utf-8") as handle:
                    handle.write(rendered)
                prompt_files[suite_key] = prompt_path

            if execution_mode in ("no-api", "both"):
                deterministic_template = os.path.join(issue_dir, "deterministic_brief_template.md")
                with open(deterministic_template, "w", encoding="utf-8") as handle:
                    handle.write(
                        "\n".join(
                            [
                                f"# CR Review Brief Template — {issue_key}",
                                "",
                                "## Audience Summary",
                                "- CR Summary: [Populate from prompt_01 output]",
                                "- Executive Lens: [Populate key CCB decision question]",
                                "- PM Lens: [Populate action table]",
                                "- Technical Lens: [Populate readiness checklist]",
                                "",
                                "## Evidence Anchors",
                                "- Confirmed data points:",
                                "- Missing data requiring follow-up:",
                                "- Dependencies to validate before CCB:",
                                "- Linked feature impact and sequencing checks:",
                                "",
                                "## Action Routing",
                                "- Executive owner:",
                                "- PMO owner:",
                                "- Technical owner:",
                                "- Target CCB date:",
                                "",
                            ]
                        )
                    )
                prompt_files["deterministic_template_md"] = deterministic_template

            prompts_manifest.append(
                {
                    "issue_key": issue_key,
                    "issue_title": packet.get("summary", ""),
                    "status": packet.get("status", ""),
                    "priority": packet.get("priority", ""),
                    "due_date": packet.get("due_date", ""),
                    "cr_review_score": packet.get("cr_review_score", 0),
                    "linked_feature_count": packet.get("linked_feature_count", 0),
                    "linked_active_feature_count": packet.get("linked_active_feature_count", 0),
                    "feature_impact_severity": packet.get("feature_impact_severity", ""),
                    "linked_feature_keys": packet.get("linked_feature_keys", ""),
                    "linked_feature_context_summary": packet.get("linked_feature_context_summary", ""),
                    "selection_reason": packet.get("selection_reason", ""),
                    "cr_data_txt": cr_data_txt,
                    "prompt_files": prompt_files,
                }
            )

            if execution_mode in ("api", "both"):
                api_jobs.append(
                    {
                        "issue_key": issue_key,
                        "preferred_model": "claude-sonnet-5",
                        "fallback_models": ["claude-sonnet-4.6", "gpt-5.5"],
                        "model_label": model_label,
                        "prompt_version": prompt_version,
                        "prompt_suite_version": suite.get("version", "1.0"),
                        "prompt_files": prompt_files,
                        "expected_outputs": {
                            "cr_summary": "markdown",
                            "executive_lens_review": "markdown",
                            "project_manager_lens_review": "markdown",
                            "technical_team_lens_review": "markdown",
                            "full_ccb_review_package": "markdown",
                        },
                    }
                )

            conn.execute(
                """
                INSERT INTO issue_cr_review_history(
                    client, account, issue_key, run_stamp, prompt_suite_name, prompt_suite_version,
                    prompt_version, model_label, review_mode, review_score, eligibility_reason, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    client,
                    account,
                    issue_key,
                    stamp,
                    suite.get("suite_name", ""),
                    suite.get("version", ""),
                    prompt_version,
                    model_label,
                    to_review_mode_label(execution_mode),
                    safe_int(packet.get("cr_review_score"), 0),
                    packet.get("selection_reason", ""),
                    now_iso,
                ),
            )
        conn.commit()

        prompts_manifest_json = os.path.join(run_dir, "cr_review_prompts_manifest.json")
        with open(prompts_manifest_json, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "execution_mode": execution_mode,
                    "prompt_suite_name": suite.get("suite_name", ""),
                    "prompt_suite_version": suite.get("version", ""),
                    "prompt_version": prompt_version,
                    "record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                    "selected_reasons": selected_reason_counts,
                    "skipped_reasons": skipped_reason_counts,
                    "items": prompts_manifest,
                },
                handle,
                indent=2,
            )

        api_manifest_json = ""
        if execution_mode in ("api", "both"):
            api_manifest_json = os.path.join(run_dir, "cr_review_api_job_manifest.json")
            with open(api_manifest_json, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "review_mode": "api_enabled_claude_first",
                        "provider_strategy": {
                            "primary": "claude-sonnet-5",
                            "fallback": ["claude-sonnet-4.6", "gpt-5.5"],
                            "retry_policy": {"max_attempts": 3, "backoff_seconds": 3},
                        },
                        "jobs": api_jobs,
                    },
                    handle,
                    indent=2,
                )

        run_manifest_path = os.path.join(run_dir, "run_manifest_cr_review.json")
        with open(run_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "execution_mode": execution_mode,
                    "prompt_suite_file": prompt_suite_path,
                    "prompt_suite_name": suite.get("suite_name", ""),
                    "prompt_suite_version": suite.get("version", ""),
                    "prompt_version": prompt_version,
                    "model_label": model_label,
                    "near_term_lookahead_days": near_term_lookahead_days,
                    "stale_past_days": stale_past_days,
                    "record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                    "artifacts": {
                        "candidates_csv": candidates_csv,
                        "prompts_manifest_json": prompts_manifest_json,
                        "api_manifest_json": api_manifest_json,
                    },
                },
                handle,
                indent=2,
            )
        bundle_zip = os.path.join(root, "outputs", "insight", "packages", f"insight_run_{run_folder_name}.zip")
        zip_run_directory(run_dir=run_dir, zip_path=bundle_zip)

        print(
            json.dumps(
                {
                    "status": "cr_review_exported",
                    "db_path": db_path,
                    "run_dir": run_dir,
                    "run_bundle_zip": bundle_zip,
                    "candidates_csv": candidates_csv,
                    "prompts_manifest_json": prompts_manifest_json,
                    "api_manifest_json": api_manifest_json,
                    "record_count": len(rows),
                    "selected_record_count": len(selected_packets),
                    "selection_mode": selection_mode,
                    "execution_mode": execution_mode,
                    "prompt_suite_version": suite.get("version", ""),
                    "prompt_version": prompt_version,
                },
                indent=2,
            )
        )
    finally:
        conn.close()


def export_key_review_bundle(
    root,
    client,
    account,
    limit,
    selection_mode,
    prompt_suite_path,
    prompt_version,
    model_label,
    near_term_lookahead_days,
    stale_past_days,
    top_count,
    max_days_since_update,
    include_raid,
    write_per_issue_folders,
):
    ensure_dirs(root)
    config = load_pipeline_config(root)
    conn, db_path = connect_db(root)
    try:
        ensure_review_state_table(conn)
        rows = fetch_issue_context_rows(conn, client, account, limit)
        state_map = load_review_state_map(conn, client, account)
        base_suite = load_cr_prompt_suite(prompt_suite_path)
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_iso = now_utc.isoformat()
        stamp = utc_stamp()
        run_folder_name = f"{client}_{account}_{stamp}_key_review"
        run_dir = os.path.join(root, "outputs", "insight", "runs", run_folder_name)
        prompts_root = os.path.join(run_dir, "prompts")
        os.makedirs(prompts_root, exist_ok=True)

        selected_packets = []
        skipped_reason_counts = {}
        selected_reason_counts = {}
        for row in rows:
            packet = build_issue_packet(conn, client, account, row, now_utc, config)
            current_hash = context_hash(packet)
            upsert_review_state_seen(conn, client, account, packet["issue_key"], current_hash, now_iso)

            if not is_key_review_candidate_route(packet, include_raid):
                skipped_reason_counts["not_in_target_route"] = skipped_reason_counts.get("not_in_target_route", 0) + 1
                continue
            if not is_active_status(packet.get("status", ""), config, route=packet.get("route_bucket", "")):
                skipped_reason_counts["inactive_or_closed"] = skipped_reason_counts.get("inactive_or_closed", 0) + 1
                continue
            if not is_p1_or_p2_priority(packet.get("priority", "")):
                skipped_reason_counts["priority_not_p1_or_p2"] = skipped_reason_counts.get("priority_not_p1_or_p2", 0) + 1
                continue
            if not is_recently_updated(packet.get("days_since_update"), max_days_since_update):
                skipped_reason_counts["stale_recent_update_filter"] = skipped_reason_counts.get("stale_recent_update_filter", 0) + 1
                continue

            due_ok, days_to_due_window = due_date_within_window(
                due_date=packet.get("due_date", ""),
                now_utc=now_utc,
                stale_days=stale_past_days,
                lookahead_days=near_term_lookahead_days,
            )
            if not due_ok:
                skipped_reason_counts["due_date_not_near_term"] = skipped_reason_counts.get("due_date_not_near_term", 0) + 1
                continue

            has_context, missing_context = has_required_llm_context(packet)
            if not has_context:
                if is_p1_ready_for_ccb(packet):
                    # Preserve high-priority executive-ready issues even when metadata enrichment is incomplete.
                    packet["context_override_missing_fields"] = missing_context
                else:
                    reason = "missing_required_context:" + ",".join(missing_context)
                    skipped_reason_counts[reason] = skipped_reason_counts.get(reason, 0) + 1
                    continue

            score = 0
            debug = []
            bucket = priority_bucket(packet.get("priority", ""))
            if bucket == "p1":
                score += 100
                debug.append("priority:p1=+100")
            elif bucket == "p2":
                score += 80
                debug.append("priority:p2=+80")

            status_l = (packet.get("status", "") or "").lower()
            if "ready for ccb" in status_l:
                score += 40
                debug.append("status:ready_for_ccb=+40")
            elif "endorser review" in status_l or "workstream review" in status_l or "review" in status_l:
                score += 25
                debug.append("status:review_stage=+25")
            elif "approved" in status_l:
                score += 20
                debug.append("status:approved=+20")
            else:
                score += 10
                debug.append("status:other_active=+10")

            days_to_due = packet.get("days_to_due")
            if days_to_due is not None:
                dtd = safe_int(days_to_due, 9999)
                if dtd < -14:
                    score -= 20
                    debug.append("due:overdue_gt14=-20")
                elif dtd < 0:
                    score += 30
                    debug.append("due:overdue_le14=+30")
                elif dtd <= 3:
                    score += 30
                    debug.append("due:0_3=+30")
                elif dtd <= 7:
                    score += 24
                    debug.append("due:4_7=+24")
                elif dtd <= 14:
                    score += 16
                    debug.append("due:8_14=+16")
                elif dtd <= 30:
                    score += 8
                    debug.append("due:15_30=+8")

            dsu = safe_int(packet.get("days_since_update"), 9999)
            if dsu <= 2:
                score += 25
                debug.append("update:0_2=+25")
            elif dsu <= 7:
                score += 15
                debug.append("update:3_7=+15")
            elif dsu <= 14:
                score += 8
                debug.append("update:8_14=+8")
            else:
                score += 2
                debug.append("update:15_plus=+2")

            if is_raid_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")):
                score += 10
                debug.append("route:raid=+10")

            selected = True
            reason = "top_review_candidate"
            if packet.get("context_override_missing_fields"):
                reason += "|context_override_p1_ready_for_ccb_missing_" + ",".join(packet["context_override_missing_fields"])
            if selection_mode == "smart":
                selected, smart_reason, current_hash = should_select_packet(packet, state_map.get(packet["issue_key"]), now_utc)
                reason = f"{reason}|{smart_reason}"
            if not selected:
                skipped_reason_counts[reason] = skipped_reason_counts.get(reason, 0) + 1
                continue

            packet["selection_reason"] = reason
            packet["context_hash"] = current_hash
            packet["days_to_due_window"] = days_to_due_window
            packet["review_score"] = score
            packet["score_debug"] = "; ".join(debug)
            upsert_review_state_exported(
                conn,
                client,
                account,
                packet["issue_key"],
                current_hash,
                now_iso,
                reason,
                packet.get("urgency_bucket", "monitor"),
            )
            selected_packets.append(packet)
            selected_reason_counts[reason] = selected_reason_counts.get(reason, 0) + 1
        sorted_packets = sorted(selected_packets, key=lambda x: (-safe_int(x.get("review_score"), 0), queue_sort_key(x)))
        top_packets = sorted_packets[: max(top_count, 1)]
        conn.commit()
        conn.commit()

        key_csv = os.path.join(run_dir, "key_review_handoff.csv")
        manifest_json = os.path.join(run_dir, "key_review_bundle_manifest.json")
        with open(key_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "queue_generated_at_utc",
                    "issue_key",
                    "issue_type",
                    "route_bucket",
                    "status",
                    "priority",
                    "due_date",
                    "days_to_due",
                    "days_since_update",
                    "urgency_bucket",
                    "review_score",
                    "score_debug",
                    "selection_reason",
                    "summary",
                    "description",
                    "comments_context",
                    "source_field_availability",
                    "assignee",
                    "linked_context_depth",
                    "linked_defect_count",
                    "linked_active_defect_count",
                    "linked_open_p1_p2_defect_count",
                    "linked_defect_keys",
                    "linked_defect_context_summary",
                    "linked_feature_count",
                    "linked_active_feature_count",
                    "feature_impact_severity",
                    "linked_feature_keys",
                    "linked_feature_context_summary",
                    "bundle_file",
                    "data_file",
                ]
            )
        prompt_records = []
        consolidated_bundle_txt = os.path.join(run_dir, "llm_review_bundle_all_issues.txt")
        consolidated_sections = []
        for packet in top_packets:
            issue_key = packet.get("issue_key", "unknown")
            issue_dir = os.path.join(prompts_root, issue_key)
            if write_per_issue_folders:
                os.makedirs(issue_dir, exist_ok=True)
            data_txt = os.path.join(issue_dir, "review_input_data.txt")
            data_text = build_cr_data_text(packet)
            if write_per_issue_folders:
                with open(data_txt, "w", encoding="utf-8") as handle:
                    handle.write(data_text + "\n")

            prompt_suite = render_prompt_suite_for_packet(base_suite, packet)
            bundle_text = "\n\n".join(
                [
                    f"# LLM Review Bundle — {issue_key}",
                    "## Prompt 1 — Summary\n" + replace_cr_data_placeholder(str(prompt_suite.get("summary_prompt", "")), data_text),
                    "## Prompt 2 — Executive Lens\n" + replace_cr_data_placeholder(str(prompt_suite.get("executive_prompt", "")), data_text),
                    "## Prompt 3 — PM Lens\n" + replace_cr_data_placeholder(str(prompt_suite.get("project_manager_prompt", "")), data_text),
                    "## Prompt 4 — Technical Lens\n" + replace_cr_data_placeholder(str(prompt_suite.get("technical_prompt", "")), data_text),
                    "## Prompt 5 — Combined Package\n" + replace_cr_data_placeholder(str(prompt_suite.get("combined_prompt", "")), data_text),
                ]
            )
            bundle_file = os.path.join(issue_dir, "llm_review_bundle.txt")
            if write_per_issue_folders:
                with open(bundle_file, "w", encoding="utf-8") as handle:
                    handle.write(bundle_text)
            consolidated_sections.append(
                "\n".join(
                    [
                        "",
                        "=" * 100,
                        f"ISSUE START: {issue_key}",
                        "=" * 100,
                        bundle_text,
                        f"ISSUE END: {issue_key}",
                    ]
                )
            )

            prompt_record = {
                "issue_key": issue_key,
                "issue_type": packet.get("issue_type", ""),
                "route_bucket": packet.get("route_bucket", ""),
                "summary": packet.get("summary", ""),
                "status": packet.get("status", ""),
                "priority": packet.get("priority", ""),
                "due_date": packet.get("due_date", ""),
                "days_to_due": packet.get("days_to_due", ""),
                "days_since_update": packet.get("days_since_update", ""),
                "urgency_bucket": packet.get("urgency_bucket", ""),
                "review_score": packet.get("review_score", 0),
                "score_debug": packet.get("score_debug", ""),
                "selection_reason": packet.get("selection_reason", ""),
                "data_file": data_txt if write_per_issue_folders else "",
                "bundle_file": bundle_file if write_per_issue_folders else "",
                "description": packet.get("description", ""),
                "comments_context": packet.get("comments_context", ""),
                "source_field_availability": json.dumps(packet.get("source_field_availability", {}), ensure_ascii=True),
                "assignee": packet.get("assignee", ""),
                "linked_context_depth": packet.get("linked_context_depth", 1),
                "linked_defect_count": packet.get("linked_defect_count", 0),
                "linked_active_defect_count": packet.get("linked_active_defect_count", 0),
                "linked_open_p1_p2_defect_count": packet.get("linked_open_p1_p2_defect_count", 0),
                "linked_defect_keys": packet.get("linked_defect_keys", ""),
                "linked_defect_context_summary": packet.get("linked_defect_context_summary", ""),
                "linked_feature_count": packet.get("linked_feature_count", 0),
                "linked_active_feature_count": packet.get("linked_active_feature_count", 0),
                "feature_impact_severity": packet.get("feature_impact_severity", ""),
                "linked_feature_keys": packet.get("linked_feature_keys", ""),
                "linked_feature_context_summary": packet.get("linked_feature_context_summary", ""),
            }
            prompt_records.append(prompt_record)
            with open(key_csv, "a", encoding="utf-8", newline="") as csv_handle:
                writer = csv.writer(csv_handle)
                writer.writerow(
                    [
                        now_iso,
                        packet.get("issue_key", ""),
                        packet.get("issue_type", ""),
                        packet.get("route_bucket", ""),
                        packet.get("status", ""),
                        packet.get("priority", ""),
                        packet.get("due_date", ""),
                        packet.get("days_to_due", ""),
                        packet.get("days_since_update", ""),
                        packet.get("urgency_bucket", ""),
                        packet.get("review_score", 0),
                        packet.get("score_debug", ""),
                        packet.get("selection_reason", ""),
                        packet.get("summary", ""),
                        packet.get("description", ""),
                        packet.get("comments_context", ""),
                        json.dumps(packet.get("source_field_availability", {}), ensure_ascii=True),
                        packet.get("assignee", ""),
                        packet.get("linked_context_depth", 1),
                        packet.get("linked_defect_count", 0),
                        packet.get("linked_active_defect_count", 0),
                        packet.get("linked_open_p1_p2_defect_count", 0),
                        packet.get("linked_defect_keys", ""),
                        packet.get("linked_defect_context_summary", ""),
                        packet.get("linked_feature_count", 0),
                        packet.get("linked_active_feature_count", 0),
                        packet.get("feature_impact_severity", ""),
                        packet.get("linked_feature_keys", ""),
                        packet.get("linked_feature_context_summary", ""),
                        bundle_file if write_per_issue_folders else consolidated_bundle_txt,
                        data_txt if write_per_issue_folders else "",
                    ]
                )

        with open(consolidated_bundle_txt, "w", encoding="utf-8") as handle:
            handle.write(
                "\n".join(
                    [
                        "# Local LLM Multi-Issue Review Bundle",
                        "",
                        f"Client: {client}",
                        f"Account: {account}",
                        f"Generated: {now_iso}",
                        f"Issue count: {len(top_packets)}",
                        "",
                        "Instructions:",
                        "- Process each issue section independently.",
                        "- Keep outputs clearly labeled by issue key.",
                        "- Do not merge issue narratives across sections.",
                        "",
                    ]
                )
            )
            handle.write("\n".join(consolidated_sections))

        with open(manifest_json, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "selection_mode": selection_mode,
                    "record_count": len(rows),
                    "eligible_count": len(selected_packets),
                    "top_count": len(top_packets),
                    "selected_reasons": selected_reason_counts,
                    "skipped_reasons": skipped_reason_counts,
                    "prompt_suite_name": base_suite.get("suite_name", ""),
                    "prompt_suite_version": base_suite.get("version", ""),
                    "prompt_version": prompt_version,
                    "model_label": model_label,
                    "items": prompt_records,
                },
                handle,
                indent=2,
            )

        key_excel_path = os.path.join(run_dir, "key_review_handoff.xlsx")
        key_excel_path = write_key_review_excel(key_excel_path, prompt_records)

        run_manifest_path = os.path.join(run_dir, "run_manifest_key_review.json")
        with open(run_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": client,
                    "account": account,
                    "stamp": stamp,
                    "record_count": len(rows),
                    "eligible_count": len(selected_packets),
                    "top_count": len(top_packets),
                    "selection_mode": selection_mode,
                    "top_count_requested": top_count,
                    "max_days_since_update": max_days_since_update,
                    "near_term_lookahead_days": near_term_lookahead_days,
                    "stale_past_days": stale_past_days,
                    "include_raid": include_raid,
                    "artifacts": {
                        "key_review_handoff_csv": key_csv,
                        "key_review_handoff_xlsx": key_excel_path,
                        "key_review_bundle_manifest_json": manifest_json,
                        "llm_review_bundle_all_issues_txt": consolidated_bundle_txt,
                    },
                },
                handle,
                indent=2,
            )
        bundle_zip = os.path.join(root, "outputs", "insight", "packages", f"insight_run_{run_folder_name}.zip")
        zip_run_directory(run_dir=run_dir, zip_path=bundle_zip)

        print(
            json.dumps(
                {
                    "status": "key_review_exported",
                    "db_path": db_path,
                    "run_dir": run_dir,
                    "run_bundle_zip": bundle_zip,
                    "key_review_handoff_csv": key_csv,
                    "key_review_handoff_xlsx": key_excel_path,
                    "key_review_bundle_manifest_json": manifest_json,
                    "llm_review_bundle_all_issues_txt": consolidated_bundle_txt,
                    "record_count": len(rows),
                    "eligible_count": len(selected_packets),
                    "top_count": len(top_packets),
                },
                indent=2,
            )
        )
    finally:
        conn.close()


def read_insight_rows(input_path):
    if input_path.lower().endswith(".jsonl"):
        rows = []
        with open(input_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))
        return rows
    rows = []
    with open(input_path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            rows.append(row)
    return rows


def import_insights(root, client, account, input_path, analyst_name, model_label, prompt_version):
    original_input_path = os.path.abspath(input_path)
    if not os.path.exists(original_input_path):
        raise RuntimeError(f"Insight input file not found: {input_path}")
    ensure_dirs(root)
    config = load_pipeline_config(root)
    normalized_input_path, auto_renamed = auto_name_import_file(
        input_path=original_input_path,
        root=root,
        client=client,
        account=account,
    )
    conn, db_path = connect_db(root)
    ensure_insight_table(conn)
    ensure_review_state_table(conn)
    analyzed_at = dt.datetime.now(dt.timezone.utc).isoformat()
    now_utc = dt.datetime.now(dt.timezone.utc)
    source_batch_id = conn.execute("SELECT MAX(batch_id) FROM ingest_batch WHERE client=? AND account=?;", (client, account)).fetchone()[0]
    rows = read_insight_rows(normalized_input_path)

    inserted = 0
    for row in rows:
        issue_key = normalize_text(row.get("issue_key", ""))
        if not issue_key:
            continue
        conn.execute(
            """
            INSERT INTO issue_insight_snapshot(
                client, account, issue_key, analyzed_at_utc, source_batch_id, analyst_name, prompt_version,
                model_label, issue_intent, business_impact_summary, impact_domain, severity_assessment,
                resolution_confidence, blocker_likelihood, next_best_action, exec_brief, missing_information,
                analysis_confidence, raw_response_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                client,
                account,
                issue_key,
                analyzed_at,
                source_batch_id,
                analyst_name,
                prompt_version,
                model_label,
                row.get("issue_intent", ""),
                row.get("business_impact_summary", ""),
                row.get("impact_domain", ""),
                row.get("severity_assessment", ""),
                row.get("resolution_confidence", ""),
                float(row.get("blocker_likelihood", 0) or 0),
                row.get("next_best_action", ""),
                row.get("exec_brief", ""),
                row.get("missing_information", ""),
                row.get("analysis_confidence", ""),
                json.dumps(row, ensure_ascii=True),
            ),
        )
        issue_row = fetch_issue_context_row_by_key(conn, client, account, issue_key)
        if issue_row:
            packet = build_issue_packet(conn, client, account, issue_row, now_utc, config)
            hash_value = context_hash(packet)
            upsert_review_state_analyzed(
                conn=conn,
                client=client,
                account=account,
                issue_key=issue_key,
                hash_value=hash_value,
                now_iso=analyzed_at,
                urgency=packet.get("urgency_bucket", "monitor"),
            )
        inserted += 1
    conn.commit()

    consumer_csv = os.path.join(root, "outputs", "consumer", f"insight_register_{client}_{account}.csv")
    with open(consumer_csv, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "status",
                "priority",
                "assignee",
                "issue_intent",
                "business_impact_summary",
                "impact_domain",
                "severity_assessment",
                "resolution_confidence",
                "blocker_likelihood",
                "next_best_action",
                "exec_brief",
                "analysis_confidence",
                "analyzed_at_utc",
            ]
        )
        for row in conn.execute(
            """
            SELECT i.issue_key, COALESCE(c.issue_type,''), COALESCE(c.status,''), COALESCE(c.priority,''), COALESCE(c.assignee,''),
                   i.issue_intent, i.business_impact_summary, i.impact_domain, i.severity_assessment,
                   i.resolution_confidence, i.blocker_likelihood, i.next_best_action, i.exec_brief,
                   i.analysis_confidence, i.analyzed_at_utc
            FROM issue_insight_snapshot i
            LEFT JOIN issue_current c
              ON c.client = i.client AND c.account = i.account AND c.issue_key = i.issue_key
            WHERE i.client = ? AND i.account = ?
              AND i.analyzed_at_utc = (
                  SELECT MAX(i2.analyzed_at_utc)
                  FROM issue_insight_snapshot i2
                  WHERE i2.client = i.client AND i2.account = i.account AND i2.issue_key = i.issue_key
              )
            ORDER BY COALESCE(i.blocker_likelihood,0) DESC, i.issue_key;
            """,
            (client, account),
        ):
            writer.writerow(row)

    print(
        json.dumps(
            {
                "status": "imported",
                "db_path": db_path,
                "input_file": normalized_input_path,
                "input_file_original": original_input_path,
                "auto_renamed_input_file": auto_renamed,
                "inserted_rows": inserted,
                "insight_register_csv": consumer_csv,
                "analyzed_at_utc": analyzed_at,
            },
            indent=2,
        )
    )
    conn.close()


def main():
    parser = argparse.ArgumentParser(description="Manual GUI LLM insight export/import workbench.")
    parser.add_argument("--root", required=True, help="Root JIRA folder path.")
    parser.add_argument("--client", default="default_client")
    parser.add_argument("--account", default="default_account")
    parser.add_argument("--mode", choices=["export", "import", "cr-review-export", "key-review-export"], required=True)
    parser.add_argument("--limit", type=int, default=0, help="Max issues to export for analysis (0 exports all).")
    parser.add_argument("--batch-size", type=int, default=150, help="Records per batch file for GUI analysis.")
    parser.add_argument("--selection-mode", choices=["smart", "full"], default="smart", help="Smart mode exports only high-value candidates; full exports all.")
    parser.add_argument("--input-file", help="Input CSV/JSONL file for import mode.")
    parser.add_argument("--analyst-name", default="analyst")
    parser.add_argument("--model-label", default="enterprise_gui_llm")
    parser.add_argument("--prompt-version", default="v1")
    parser.add_argument(
        "--cr-review-execution-mode",
        choices=["api", "no-api", "both"],
        default="both",
        help="Execution packaging for CR review exports.",
    )
    parser.add_argument(
        "--cr-prompt-suite-file",
        default="",
        help="Optional JSON file to override default CR review prompt suite templates.",
    )
    parser.add_argument(
        "--cr-near-term-lookahead-days",
        type=int,
        default=30,
        help="Due date lookahead window for CR review candidate eligibility.",
    )
    parser.add_argument(
        "--cr-stale-past-days",
        type=int,
        default=7,
        help="How many days in the past a due date can be and still be considered near-term.",
    )
    parser.add_argument("--top-count", type=int, default=40, help="Number of top issues to include in key-review-export bundle.")
    parser.add_argument(
        "--max-days-since-update",
        type=int,
        default=21,
        help="Exclude stale issues older than this many days for key-review-export.",
    )
    parser.add_argument(
        "--include-raid",
        choices=["true", "false"],
        default="true",
        help="Whether key-review-export should include RAID items in addition to Change Requests.",
    )
    parser.add_argument(
        "--write-per-issue-folders",
        choices=["true", "false"],
        default="false",
        help="When false, focus on consolidated bundle output to minimize file count.",
    )
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    if args.mode == "export":
        export_pack(root, args.client, args.account, args.limit, args.batch_size, args.selection_mode)
        return
    if args.mode == "cr-review-export":
        prompt_suite_file = args.cr_prompt_suite_file.strip()
        if not prompt_suite_file:
            prompt_suite_file = os.path.join(root, "config", "templates", "cr_review_prompt_suite_v1.json")
        export_cr_review_pack(
            root=root,
            client=args.client,
            account=args.account,
            limit=args.limit,
            batch_size=args.batch_size,
            selection_mode=args.selection_mode,
            execution_mode=args.cr_review_execution_mode,
            prompt_suite_path=os.path.abspath(prompt_suite_file),
            prompt_version=args.prompt_version,
            model_label=args.model_label,
            near_term_lookahead_days=args.cr_near_term_lookahead_days,
            stale_past_days=args.cr_stale_past_days,
        )
        return
    if args.mode == "key-review-export":
        prompt_suite_file = args.cr_prompt_suite_file.strip()
        if not prompt_suite_file:
            prompt_suite_file = os.path.join(root, "config", "templates", "cr_review_prompt_suite_v1.json")
        export_key_review_bundle(
            root=root,
            client=args.client,
            account=args.account,
            limit=args.limit,
            selection_mode=args.selection_mode,
            prompt_suite_path=os.path.abspath(prompt_suite_file),
            prompt_version=args.prompt_version,
            model_label=args.model_label,
            near_term_lookahead_days=args.cr_near_term_lookahead_days,
            stale_past_days=args.cr_stale_past_days,
            top_count=args.top_count,
            max_days_since_update=args.max_days_since_update,
            include_raid=(args.include_raid == "true"),
            write_per_issue_folders=(args.write_per_issue_folders == "true"),
        )
        return
    if not args.input_file:
        raise RuntimeError("Import mode requires --input-file")
    import_insights(
        root=root,
        client=args.client,
        account=args.account,
        input_path=os.path.abspath(args.input_file),
        analyst_name=args.analyst_name,
        model_label=args.model_label,
        prompt_version=args.prompt_version,
    )


if __name__ == "__main__":
    main()
