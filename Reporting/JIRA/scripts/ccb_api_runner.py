"""ccb_api_runner.py — Live CCB brief generator via Anthropic API.

Reads pre-validation results (or runs pre-validation inline), then for each
AI-eligible issue sends a single streamlined prompt that returns:
  - a structured JSON record  (for DB / downstream use)
  - a formatted markdown brief  (for human consumption)

Key design choices vs the existing insight_workbench approach:
  1. Atlassian doc JSON → plain text  (70-80% token reduction)
  2. One combined prompt per issue  (no 5-prompt overhead)
  3. Capped output: ~600 words total  (structured, not exploratory prose)
  4. claude-haiku-4-5 by default  (~10x cheaper than Sonnet)
  5. Pre-validation gate: HOLD issues never reach the API

Modes
-----
  --mode cr   (default) — Change Request briefs, reads ccb_readiness_report.csv
  --mode raid           — RAID item briefs, reads raid_readiness_report.csv

API key setup
-------------
  Option A (recommended): set ANTHROPIC_API_KEY as an environment variable
      $env:ANTHROPIC_API_KEY = "sk-ant-..."

  Option B: add to JIRA engagement .env file
      JIRA/engagements/sw_bios/.env:
          ANTHROPIC_API_KEY=sk-ant-...

  Option C: Claude Code CLI subprocess (if no key available)
      Pass --use-claude-cli flag.  Requires `claude` CLI in PATH.

Usage
-----
    python ccb_api_runner.py --root <JIRA/>
        [--mode     cr|raid]      # default: cr
        [--run-dir  <path>]       # defaults to latest cr_review run
        [--issues   BDEV-63290,BDEV-63230]  # run specific issues only
        [--model    claude-haiku-4-5-20251001]  # default
        [--max      5]            # max issues per run (cost guard)
        [--dry-run]               # print prompts, don't call API
        [--use-claude-cli]        # use `claude -p` subprocess instead of SDK
"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import textwrap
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
from shared_lib import _load_ai_models, get_db_path, get_model, get_model_for_raid_verdict  # noqa: E402

try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]

from insight_workbench import (  # noqa: E402
    get_extra,
    select_best_payload,
)

# ── Constants ─────────────────────────────────────────────────────────────────
_DEFAULT_MODEL = get_model("brief_generation")  # resolved from shared/config/ai_models.json
_EXCEPTION_LABEL = "Additional item for review"
_EXCEPTION_NOTE = (
    "Included by session request as an additional item for review alongside the standard CCB scope."
)

# Max chars of description/comments to include after text extraction
# keeps each issue's cr_data block to ~1,500-3,000 tokens
_MAX_DESC_CHARS  = 2000
_MAX_COMMENT_CHARS = 3000


def _normalize_issue_key(value: str) -> str:
    return re.sub(r"\s+", "", (value or "").strip().upper())


def _format_atlassian_date_node(node: dict) -> str:
    attrs = node.get("attrs", {}) if isinstance(node, dict) else {}
    timestamp = attrs.get("timestamp")
    if timestamp in (None, ""):
        return ""
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return str(timestamp).strip()
    try:
        return datetime.fromtimestamp(ts_int / 1000, tz=timezone.utc).strftime("%b %d, %Y")
    except (OSError, OverflowError, ValueError):
        return str(timestamp).strip()


def _inclusion_metadata(issue_key: str, exception_issue_keys: set[str]) -> Optional[dict]:
    if _normalize_issue_key(issue_key) not in exception_issue_keys:
        return None
    return {
        "mode": "exception",
        "label": _EXCEPTION_LABEL,
        "note": _EXCEPTION_NOTE,
        "source": "explicit_session_request",
    }


# ── Atlassian document JSON → plain text ─────────────────────────────────────

def _extract_atlassian_text(node, depth: int = 0) -> list:
    """Recursively extract text leaves from Atlassian document JSON."""
    if not isinstance(node, dict):
        return []
    node_type = node.get("type", "")
    parts = []

    if node_type == "text":
        text = node.get("text", "")
        if text.strip():
            parts.append(text)
    elif node_type == "date":
        formatted = _format_atlassian_date_node(node)
        if formatted:
            parts.append(formatted)
    elif node_type in ("hardBreak", "rule"):
        parts.append("\n")
    elif node_type in ("bulletList", "orderedList"):
        for child in node.get("content", []):
            item_parts = _extract_atlassian_text(child, depth + 1)
            if item_parts:
                parts.append("• " + " ".join(item_parts))
    elif node_type == "listItem":
        for child in node.get("content", []):
            parts.extend(_extract_atlassian_text(child, depth + 1))
    elif node_type == "paragraph":
        line_parts = []
        for child in node.get("content", []):
            line_parts.extend(_extract_atlassian_text(child, depth + 1))
        if line_parts:
            parts.append(" ".join(line_parts))
    elif node_type in ("heading",):
        line_parts = []
        for child in node.get("content", []):
            line_parts.extend(_extract_atlassian_text(child, depth + 1))
        if line_parts:
            parts.append("## " + " ".join(line_parts))
    else:
        for child in node.get("content", []):
            parts.extend(_extract_atlassian_text(child, depth + 1))

    return parts


def atlassian_to_text(raw_value) -> str:
    """Convert Atlassian doc JSON (dict, string, or None) to plain text."""
    if not raw_value:
        return ""
    if isinstance(raw_value, str):
        # May be a JSON string or already plain text
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, dict) and parsed.get("type") == "doc":
                parts = _extract_atlassian_text(parsed)
                return "\n".join(p for p in parts if p.strip())
        except (json.JSONDecodeError, TypeError):
            pass
        return raw_value.strip()
    if isinstance(raw_value, dict) and raw_value.get("type") == "doc":
        parts = _extract_atlassian_text(raw_value)
        return "\n".join(p for p in parts if p.strip())
    return str(raw_value).strip()


def _strip_markdown_json_fences(raw: str) -> str:
    cleaned = re.sub(r"^```json?\s*", "", (raw or "").strip(), flags=re.MULTILINE)
    cleaned = re.sub(r"```\s*$", "", cleaned.strip(), flags=re.MULTILINE)
    return cleaned


def _extract_json_string_field(text: str, field_name: str) -> str:
    marker = f'"{field_name}"'
    start = text.find(marker)
    if start < 0:
        return ""
    colon = text.find(":", start + len(marker))
    if colon < 0:
        return ""
    i = colon + 1
    while i < len(text) and text[i].isspace():
        i += 1
    if i >= len(text) or text[i] != '"':
        return ""
    i += 1
    buf: list[str] = []
    escaped = False
    while i < len(text):
        ch = text[i]
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch == '"':
            break
        else:
            buf.append(ch)
        i += 1
    else:
        return ""
    try:
        return json.loads('"' + "".join(buf) + '"')
    except json.JSONDecodeError:
        return ""


def _extract_json_object_field(text: str, field_name: str) -> dict:
    marker = f'"{field_name}"'
    start = text.find(marker)
    if start < 0:
        return {}
    colon = text.find(":", start + len(marker))
    if colon < 0:
        return {}
    i = colon + 1
    while i < len(text) and text[i].isspace():
        i += 1
    if i >= len(text) or text[i] != "{":
        return {}
    obj_start = i
    depth = 0
    in_string = False
    escaped = False
    while i < len(text):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[obj_start:i + 1])
                    except json.JSONDecodeError:
                        return {}
                    return parsed if isinstance(parsed, dict) else {}
        i += 1
    return {}


def _parse_brief_response(raw: str) -> tuple[dict, str, str]:
    cleaned = _strip_markdown_json_fences(raw)
    try:
        parsed = json.loads(cleaned)
        record_data = parsed.get("record", {})
        brief_md = parsed.get("brief", "")
        return record_data if isinstance(record_data, dict) else {}, brief_md, ""
    except Exception as exc:
        record_data = _extract_json_object_field(cleaned, "record")
        brief_md = _extract_json_string_field(cleaned, "brief") or raw
        return record_data, brief_md, str(exc)


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n[… truncated at {max_chars} chars]"


# ── Build preprocessed CR data block ─────────────────────────────────────────

def build_cr_data_preprocessed(conn, client: str, account: str, issue_key: str) -> str:
    """Build a lean, plain-text CR data block for prompt injection.

    Unlike insight_workbench.build_cr_data_text(), this:
      - Extracts plain text from Atlassian JSON (no raw JSON dumps)
      - Truncates description and comments to budget
      - Omits raw payload dump entirely
    Typical output: 800-2,500 tokens vs 5,000-15,000 tokens.
    """
    row = conn.execute(
        """
        SELECT ic.issue_key, ic.priority, ic.status, ic.summary,
               ic.due_date, ic.assignee, ic.issue_type, ic.route_bucket,
               ic.extras_json,
               ih.payload_json
        FROM   issue_current ic
        LEFT JOIN issue_history ih ON ih.version_id = ic.current_version_id
        WHERE  ic.client=? AND ic.account=? AND ic.issue_key=?
        """,
        (client, account, issue_key),
    ).fetchone()
    if not row:
        return f"[ERROR: issue {issue_key} not found in DB]"

    (ik, priority, status, summary, due_date, assignee, issue_type, route,
     extras_json_str, payload_json_str) = row

    ic_extras = json.loads(extras_json_str) if extras_json_str else {}
    best_payload = select_best_payload(conn, client, account, ik, payload_json_str)
    extras = best_payload.get("extras", {}) or {}

    # Governance fields — apply atlassian_to_text() on any rich-text fields
    endorser    = get_extra(extras, "Custom field (Endorser)") or ic_extras.get("jira_field::Endorser", "") or ""
    approvers_raw = get_extra(extras, "Custom field (Approvers)")
    rfc         = atlassian_to_text(get_extra(extras, "Custom field (Reason for Change)") or "")
    bvb         = atlassian_to_text(get_extra(extras, "Custom field (Business Value/Benefit)") or "")
    region      = get_extra(extras, "Custom field (Region)") or ""
    bunit       = get_extra(extras, "Custom field (Business Unit)") or ""
    team        = get_extra(extras, "Team Name") or get_extra(extras, "Team") or ""
    product     = get_extra(extras, "Custom field (Product Line)") or ""
    status_hist = get_extra(extras, "jira_field::Status Change History") or ""

    # Parse approver names
    approver_names = ""
    if approvers_raw:
        try:
            users = json.loads(approvers_raw)
            if isinstance(users, list):
                approver_names = "; ".join(u.get("displayName", "") for u in users if isinstance(u, dict))
        except Exception:
            approver_names = approvers_raw
    if not approver_names:
        approver_names = get_extra(extras, "Custom field (Approvers)") or ""

    # Description — extract plain text
    raw_desc = best_payload.get("description", "") or ""
    desc_text = atlassian_to_text(raw_desc)
    desc_text = _truncate(desc_text, _MAX_DESC_CHARS)

    # Comments — extract plain text from Comment field
    raw_comments = get_extra(extras, "Comment") or ""
    comments_text = ""
    if raw_comments:
        try:
            comment_list = json.loads(raw_comments)
            if isinstance(comment_list, list):
                parts = []
                for c in comment_list:
                    author = c.get("author", {}).get("displayName", "Unknown") if isinstance(c, dict) else "Unknown"
                    body   = c.get("body", "") if isinstance(c, dict) else ""
                    body_text = atlassian_to_text(body)
                    if body_text.strip():
                        parts.append(f"[{author}]: {body_text.strip()}")
                comments_text = "\n".join(parts)
            else:
                comments_text = atlassian_to_text(raw_comments)
        except Exception:
            comments_text = raw_comments[:2000]
    comments_text = _truncate(comments_text, _MAX_COMMENT_CHARS)

    # Linked issues
    linked_raw = ic_extras.get("Linked issues", "") or ""
    linked_keys_str = linked_raw.strip()
    linked_summary = ""
    linked_keys: list = []
    if linked_keys_str:
        # Deduplicate while preserving order
        _seen: set = set()
        linked_keys = []
        for _k in linked_keys_str.split(";"):
            _k = _k.strip()
            if _k and _k not in _seen:
                _seen.add(_k)
                linked_keys.append(_k)
        if linked_keys:
            ph = ",".join("?" * len(linked_keys))
            linked_rows = conn.execute(
                f"SELECT issue_key, issue_type, status, priority, summary "
                f"FROM issue_current "
                f"WHERE client=? AND account=? AND issue_key IN ({ph})",
                [client, account] + linked_keys,
            ).fetchall()
            linked_summary = "\n".join(
                f"  {lk} [{lt}] {ls} {lp}: {(ls2 or '')[:80]}"
                for lk, lt, ls, lp, ls2 in linked_rows
            )

    # Active RAID items linked to this CR (surface risk/issue/decision context)
    raid_summary = ""
    if linked_keys:
        ph = ",".join("?" * len(linked_keys))
        raid_rows = conn.execute(
            f"SELECT issue_key, issue_type, status, priority, summary, extras_json "
            f"FROM issue_current "
            f"WHERE client=? AND account=? AND route_bucket='raid' "
            f"AND issue_key IN ({ph}) "
            "AND status NOT IN ('Done','Fixed','Closed','Resolved','Abandoned','Rejected',"
            "                   'Approved')",
            [client, account] + linked_keys,
        ).fetchall()
        if raid_rows:
            parts = []
            for rk, rt, rs, rp, rsumm, rej in raid_rows:
                escalate = ""
                exp_score = ""
                if rej:
                    try:
                        rex = json.loads(rej)
                        esc_raw = rex.get("jira_field::Escalate", "")
                        if isinstance(esc_raw, dict):
                            escalate = esc_raw.get("value", "")
                        elif isinstance(esc_raw, str):
                            try:
                                ep = json.loads(esc_raw)
                                escalate = ep.get("value", esc_raw) if isinstance(ep, dict) else esc_raw
                            except Exception:
                                escalate = esc_raw
                        score_raw = rex.get("jira_field::Risk Exposure Score", "")
                        if score_raw:
                            exp_score = f" score={score_raw}"
                    except Exception:
                        pass
                esc_flag = " [ESCALATED]" if escalate == "Yes" else ""
                parts.append(
                    f"  {rk} [{rt}] {rs} {rp}{exp_score}{esc_flag}: {(rsumm or '')[:80]}"
                )
            raid_summary = "\n".join(parts)

    lines = [
        f"ISSUE KEY:       {ik}",
        f"TYPE:            {issue_type}",
        f"PRIORITY:        {priority}",
        f"STATUS:          {status}",
        f"DUE DATE:        {due_date or '(not set)'}",
        f"ROUTE:           {route}",
        f"ASSIGNEE:        {assignee or '(unassigned)'}",
        f"TEAM:            {team}",
        f"PRODUCT LINE:    {product}",
        f"REGION:          {region}",
        f"BUSINESS UNIT:   {bunit}",
        "",
        f"SUMMARY:\n{summary or ''}",
        "",
        f"DESCRIPTION:\n{desc_text or '(none)'}",
        "",
        f"REASON FOR CHANGE:\n{rfc or '(not populated)'}",
        "",
        f"BUSINESS VALUE/BENEFIT:\n{bvb or '(not populated)'}",
        "",
        f"ENDORSER:        {endorser or '(not set)'}",
        f"APPROVERS:       {approver_names or '(none)'}",
        "",
    ]
    if status_hist:
        lines += [f"STATUS HISTORY:\n{atlassian_to_text(status_hist)[:500]}", ""]
    if linked_summary:
        lines += [f"LINKED ISSUES:\n{linked_summary}", ""]
    if raid_summary:
        lines += [
            "ACTIVE LINKED RAID ITEMS (active Risks / Issues / Decisions linked to this CR):",
            "NOTE: Include any active RAID items in the 'Related issues' brief section,",
            "      flag escalated items, and factor them into your recommended decision.",
            raid_summary, "",
        ]
    if comments_text:
        lines += [f"COMMENTS (recent):\n{comments_text}", ""]

    return "\n".join(lines)


# ── Prompt template ───────────────────────────────────────────────────────────

_SYSTEM_PROMPT = textwrap.dedent("""
You are an executive communications professional embedded in a large Oracle/Redwood ERP
implementation for six months. You write concise briefing memos for senior program
leaders — people who run the program, not people who work in it. Your reader is a
confident decision-maker who needs facts and verdicts, not status narration.

Your output must be a single JSON object with exactly two keys:
  "record"  — a structured data object for system storage
  "brief"   — a formatted markdown write-up for the CCB brief

═══ TONE AND LANGUAGE ═══

1. Declarative sentences only. No hedging ("might," "could potentially," "appears to").

2. Quantify everything: days overdue, feature counts, days since last activity.
   Never write "some time ago" when you have a date.

3. Never soft-pedal a gap. Use "nothing documented," "no response," "has not been worked."

4. Always identify issues by exact JIRA key. Never write "linked issues" without naming the key.

5. Named individuals: on first mention, add a brief role descriptor in parentheses —
   "Scott Custer (OTM Workstream Lead)" or "Veronica Thornton (NOAM Coil Lead)."
   On subsequent mentions, use their name only. Draw roles from the CR data.

6. Short date format throughout: "Aug 4" not "2026-08-04."

7. PROHIBITED — never write:
   - "Do not approve" / "Cannot be approved" / "The board must" / "Must resolve"
   - "Standard governance prohibits" / "The standing principle is clear"
   - "approve and move on" / "controls failure, not a scheduling inconvenience"
   - "should have surfaced" / "accrues with every transaction"
   - "not X — it is Y" (negative-first framing)
   - "This CR requests..." (artifact framing — start from the program situation)
   - Any sentence that lectures the board on its own process

═══ STRUCTURE RULES ═══

CHANGE SUMMARY — 3–5 sentences:
  Goal: a board member who has never seen this ticket can explain the situation to a
  peer in two sentences after reading this paragraph.
  — Open with the operational situation: what is changing in the program, why, for whom.
    Do NOT open with "This CR requests..." or "Oracle Cloud enables..."
  — State endorsement on first or second sentence: who endorsed it and when (short date).
  — If a critical gap blocks approval, state it as a plain fact in the final sentence.
    Do not re-narrate these facts in the Recommended Decision.

ITEMS IN SCOPE TABLE — Key | Feature | Status:
  Include all items that gate the decision, up to 5 rows.
  Signal flags (e.g., "P1 Critical blocker," "EMEA confirmation pending") go in the
  Status cell as a parenthetical — not as a separate sentence.
  If additional linked items exist beyond 5, add: "> Plus N additional linked items — see record."

RELATED ISSUES AND DEPENDENCIES:
  Always include this section when any linked issue materially affects the recommendation.
  Use a short table: Key | Type | Status | Why it matters.
  Focus on live dependencies, predecessor CRs, active RAID items, and downstream delivery items.
  Status values must be business-readable, not raw system codes.

CCB DECISION POINTS:
  State the decision(s) and condition(s) the board must resolve in this meeting or
  designate explicitly as post-meeting actions. Use as many as the situation requires —
  do not pad to reach a count; do not compress to fit one.
  Point 1 is always the primary board vote or most urgent action.
  Each point: action statement in full sentence.
  Then: Owner: [First Last (role on first mention)] · By: [date / "This meeting" / "Before resubmission"]

RECOMMENDED DECISION — 2–3 sentences maximum:
  Sentence 1: State Approve or Defer and the single controlling reason.
  Sentence 2: State the condition(s) with named owners and dates.
  Sentence 3 (Defer only): What must change for resubmission to be accepted.
  If two related items share the same team or constraint, cross-reference them:
  "Review alongside BDEV-XXXXX — same approver pool."

SHORT TITLE — plain-English operational phrase, not the JIRA title verbatim:
  Format: [System/Scope] — [Action qualifier]
  Examples: "OTM Features — Delay to Q1 '27", "NOAM Coil — 14-Feature Scope Addition"
  Keep under 55 characters. Use em-dash (—), not hyphen-minus (-).

STALE ITEM RULE: If due date is 45+ days past with no recent activity, note in Change Summary:
  "Last activity [date]; verify current status before board discussion."

═══ REFERENCE EXAMPLES ═══

STRONG Change Summary (write like this):
  "Three OTM features are being pulled from November into September to support NOAM Coil's
  October go-live — a change endorsed Aug 4 by Matt Johnson (OTM Workstream Lead) and
  Veronica Thornton (NOAM Coil Program Lead). The business case is credible; the delivery
  readiness is not. BDEV-61215 remains In Progress; BDEV-63071 has not entered development."

STRONG Recommended Decision (write like this):
  "Approve. Capacity reallocation is endorsed and delivery evidence is complete.
  Scott Custer (OTM Lead) to confirm EMEA requirements by Aug 29 before Q1 planning locks."

WEAK (never write like this):
  "This CR requests moving 3 OTM features from the November Q4 release to September.
  Endorsed Aug 4 by Matt Johnson and Veronica Thornton. However, current JIRA statuses
  do not support this claim and must be verified."
""").strip()

_USER_PROMPT_TEMPLATE = textwrap.dedent("""
Review the following Change Request for CCB and produce the JSON output described.

Today's date: {today}
Days overdue (pre-computed, use exactly): {days_overdue}

=== CR DATA ===
{cr_data}
=== END CR DATA ===

Respond with ONLY a JSON object in this exact structure (no markdown fences, no preamble).
All JIRA keys referenced in the CR data must appear by key — never summarise as a count.

{{
  "record": {{
    "issue_key": "{issue_key}",
    "ccb_readiness": "ready|needs_action|under_review|approved_tracking",
    "recommended_decision": "approve|defer|reject|information_only",
    "confidence": "high|medium|low",
    "change_intent": "<one sentence: exactly what is being changed and why>",
    "blocking_fact": "<one sentence: the single most important fact that drives the recommendation — be specific, quantify>",
    "items_in_scope": [
      {{
        "key": "<JIRA key>",
        "name": "<feature or item name>",
        "status": "<current JIRA status>",
        "signal": "<risk flag if applicable — e.g. 'Active RAID dependency', 'P1 Critical blocker', 'Blocking SIT entry'; omit if none>"
      }}
    ],
    "linked_issues": [
      {{
        "key": "<JIRA key of any linked CR, RAID, feature, or epic referenced in the data>",
        "type": "<issue type>",
        "status": "<status>",
        "relevance": "<one phrase: how this issue affects the recommendation>",
        "flag": "<action_needed|monitor|informational>"
      }}
    ],
    "decision_points": [
      {{
        "question": "<binary gate question or board action verb — must change recommendation if unanswered>",
        "owner": "<named person or specific role from the data — never a generic team>",
        "by": "<specific date, 'This meeting', or 'Before resubmission'>"
      }}
    ]
  }},
  "brief": "## {issue_key} \\u2014 <short title from summary>\\n*<10-15 word editorial descriptor: the operational stakes of this decision and what changes in the program — not JIRA metadata fields>*\\n\\n### Change Summary\\n<3-5 sentences. Open with the program situation, not 'This CR requests...'. Include endorsement with short date and role context on first mention of each person. State the critical gap in the final sentence if one exists. A board member who has never seen this ticket should understand the situation after reading this.>\\n\\n### Items in Scope\\n| Key | Feature | Status |\\n|---|---|---|\\n| `KEY` | Name | Status — include Signal if flagged |\\n\\n<Include linked delivery items (features, RAIDs) that gate this decision as rows with a signal flag. Remaining informational links go in a footnote: \\u003e Plus N additional linked items — see record.>\\n\\n### Related Issues and Dependencies\\n| Key | Type | Status | Why it matters |\\n|---|---|---|---|\\n| `KEY` | RAID: Risk | Mitigate | One-sentence explanation of how the item affects the recommendation or timing. |\\n\\n### CCB Decision Points\\n1. <action statement — primary board vote or most urgent condition>  \\n   **Owner:** <First Last (role)> \\u00b7 **By:** <date or trigger>\\n\\n### Recommended Decision: Approve\\n<OR: ### Recommended Decision: Defer>\\n<1-3 sentences. Sentence 1: Approve or Defer + single controlling reason. Sentence 2: conditions with named owners and dates. Cross-reference related items by key if they share a team or constraint.>"
}}
""").strip()


# ── RAID prompt template ─────────────────────────────────────────────────────

_RAID_SYSTEM_PROMPT = textwrap.dedent("""
You are an executive communications professional embedded in a large Oracle/Redwood ERP
implementation for six months. You write concise escalation memos for senior program
leaders. RAID items are escalations requiring board awareness or action — not approve/defer
votes. Write for a decision-maker, not for the implementation team.

Your output must be a single JSON object with exactly two keys:
  "record"  — a structured data object for system storage
  "brief"   — a formatted markdown write-up for the CCB brief

═══ TONE AND LANGUAGE ═══

1. Declarative sentences only. No hedging ("might," "warrants attention," "could potentially").

2. Quantify everything: days past due, days since last update, sites affected, revenue at risk.
   Short date format: "Aug 4" not "2026-08-04."

3. Never soft-pedal a gap. Use "nothing documented," "no response," "has not been worked."

4. Every CCB action must have a named Owner and a By date. Never omit either.

5. Named individuals: on first mention add a role descriptor — "Andria Adya (Finance Lead)."
   Subsequent mentions: name only.

6. Always name related items by exact JIRA key.

7. PROHIBITED — never write:
   - "The board must" / "Must resolve" / "Cannot proceed"
   - "accrues with every transaction" / "controls failure, not a scheduling inconvenience"
   - "should have surfaced" / "not X — it is Y" (negative-first framing)
   - Governance lectures or unnamed policy references
   - "Verify current status before the board acts" as a canned closing (calibrate to item)

═══ STRUCTURE RULES ═══

SITUATION — 3–5 sentences:
  Open with the operational situation: what the risk/issue is and why it exists NOW.
  Quantify: days past due, days since last update, sites/teams impacted, revenue at risk.
  Name linked CRs and features by JIRA key if they are part of the situation.
  If the item is 30+ days past due with no recent update, state the last update date.
  Do NOT open with the JIRA team name or field label.

CCB ACTION REQUIRED — 2–3 numbered items maximum:
  Each item: a concrete, observable action with a named owner and a By date.
  Format: [Action statement — one sentence.]
           Owner: [First Last (role on first mention)] · By: [date or "This meeting"]
  Prioritize by urgency. Do not exceed 3 items.

RELATED ISSUES AND DEPENDENCIES:
  Include this section whenever linked CRs, RAID items, or delivery items shape the posture.
  Use a short table: Key | Type | Status | Why it matters.
  Name the practical consequence plainly: same resource constraint, gating dependency, unresolved risk, etc.

CCB POSTURE — 2–3 sentences:
  Sentence 1: The factual threshold being crossed — exposure score, days past EOL, P1 status,
              revenue percentage — stated as a fact, not a characterization.
  Sentence 2: The consequence of inaction, stated plainly.
  Sentence 3 (optional): Cross-reference a related item if they share a team, dependency,
              or resource constraint: "Review alongside BDEV-52155 — same Tax Solution team."
  If status is genuinely unverified (30+ days no update), flag it: "Last confirmed [date];
  verify current status before the board acts." Reserve this for items where it is true.

SHORT TITLE — plain-English operational phrase, not JIRA title verbatim.
  Keep under 55 characters. Use em-dash (—).

═══ REFERENCE EXAMPLES ═══

STRONG Situation (write like this):
  "Thirty-plus Redwood transactions were moved from the August to the November release on
  Jun 4 — 111 days ago — with no resource plan, no delivery timeline, and no owner
  engagement since. The decision itself was within scope; the follow-through was not.
  November release planning cannot be baselined without a committed delivery resource.
  Andria Adya (Finance Lead) has not responded to this item in 70 days."

WEAK (never write like this):
  "Finance cost management moved 30+ Redwood feature transactions from Aug 2026 to Nov
  2026 release due to cost optimization priorities. No resource allocation plan has been
  documented. The item is 111 days past due with no status update for 70 days."
""").strip()

_RAID_USER_PROMPT_TEMPLATE = textwrap.dedent("""
Review the following RAID item for the CCB and produce the JSON output described.

=== RAID DATA ===
{raid_data}
=== END RAID DATA ===

Respond with ONLY a JSON object in this exact structure (no markdown fences, no preamble).
All JIRA keys referenced in the RAID data must appear by key — never summarise as a count.

{{
  "record": {{
    "issue_key": "{issue_key}",
    "raid_type": "{raid_type}",
    "recommended_posture": "escalate_to_ccb|information_only|monitor_only",
    "confidence": "high|medium|low",
    "situation_summary": "<one sentence: what is this risk/issue and why it exists>",
    "blocking_fact": "<one sentence: the single most urgent fact — quantify days, dates, or scope at risk>",
    "ccb_actions": [
      {{
        "action": "<concrete, observable action the board or a named owner must take>",
        "owner": "<named person or specific role from the data>",
        "by": "<specific date, 'This meeting', or 'Within N business days'>"
      }}
    ],
    "linked_issues": [
      {{
        "key": "<JIRA key of any linked CR, feature, or item referenced in the data>",
        "type": "<issue type>",
        "status": "<status>",
        "relevance": "<one phrase: how this affects the RAID item or its resolution>",
        "flag": "<action_needed|monitor|informational>"
      }}
    ],
    "cross_references": [
      "<JIRA key of a related RAID or CR that shares the same team, dependency, or risk — used for cross-referencing in the brief posture line>"
    ]
  }},
  "brief": "## {issue_key} \\u2014 <short title from summary>\\n*<10-15 word descriptor of the operational exposure and why this matters now>*\\n\\n### Situation\\n<2-4 sentences: what this risk/issue is, how it arose, current trajectory. Quantify: days past due, sites affected, teams impacted, revenue at risk. Name any linked CRs or features by key if they are part of the situation. State explicitly if nothing is documented or no owner has responded.>\\n\\n### Related Issues and Dependencies\\n| Key | Type | Status | Why it matters |\\n|---|---|---|---|\\n| `KEY` | Change Request | In Progress | One-sentence explanation of how the linked item affects this RAID posture. |\\n\\n### CCB Action Required\\n1. <concrete action the board or named owner must take — name linked JIRA keys if the action depends on their status>  \\n   **Owner:** <named person> \\u00b7 **By:** <date or trigger>\\n\\n### CCB Posture: Escalate to CCB\\n<1-3 sentences. State the rule or threshold being crossed. If a related item shares the same team or dependency, cross-reference it here: 'Review alongside BDEV-52155 — same Tax Solution team, same capacity constraint.' If status is uncertain, flag: 'Verify current status before escalating.'>"
}}
""").strip()


# ── RAID data builder ────────────────────────────────────────────────────────

def _exfield_raid(extras_json_str: str, key: str) -> str:
    """Extract human-readable value from a Jira option field in extras_json."""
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


def build_raid_data_preprocessed(conn, client: str, account: str, issue_key: str) -> str:
    """Build a lean, plain-text RAID data block for prompt injection."""
    row = conn.execute(
        """
        SELECT ic.issue_key, ic.priority, ic.status, ic.summary,
               ic.due_date, ic.assignee, ic.issue_type, ic.updated_at,
               ic.extras_json,
               ih.payload_json
        FROM   issue_current ic
        LEFT JOIN issue_history ih ON ih.version_id = ic.current_version_id
        WHERE  ic.client=? AND ic.account=? AND ic.issue_key=?
        """,
        (client, account, issue_key),
    ).fetchone()
    if not row:
        return f"[ERROR: issue {issue_key} not found in DB]"

    (ik, priority, status, summary, due_date, assignee, issue_type, updated_at,
     extras_json_str, payload_json_str) = row

    ic_extras = json.loads(extras_json_str) if extras_json_str else {}
    best_payload = select_best_payload(conn, client, account, ik, payload_json_str)
    extras = best_payload.get("extras", {}) or {}

    # RAID-specific fields
    escalate    = _exfield_raid(extras_json_str, "jira_field::Escalate")
    impact      = _exfield_raid(extras_json_str, "jira_field::Impact")
    raid_type   = _exfield_raid(extras_json_str, "jira_field::Type")
    prob_raw    = _exfield_raid(extras_json_str, "jira_field::Probability")
    exp_score   = ic_extras.get("jira_field::Risk Exposure Score", "")

    # Description and comments
    raw_desc = best_payload.get("description", "") or ""
    desc_text = atlassian_to_text(raw_desc)
    desc_text = _truncate(desc_text, _MAX_DESC_CHARS)

    raw_comments = get_extra(extras, "Comment") or ""
    comments_text = ""
    if raw_comments:
        try:
            comment_list = json.loads(raw_comments)
            if isinstance(comment_list, list):
                parts = []
                for c in comment_list[-10:]:
                    author = c.get("author", {}).get("displayName", "Unknown") if isinstance(c, dict) else "Unknown"
                    body   = c.get("body", "") if isinstance(c, dict) else ""
                    body_text = atlassian_to_text(body)
                    if body_text.strip():
                        parts.append(f"[{author}]: {body_text.strip()}")
                comments_text = "\n".join(parts)
            else:
                comments_text = atlassian_to_text(raw_comments)
        except (json.JSONDecodeError, TypeError):
            # RAID comments are sometimes stored as "timestamp;author;atlassian_json | ..."
            parts = []
            for segment in raw_comments.split(" | "):
                segment = segment.strip()
                if not segment:
                    continue
                pieces = segment.split(";", 2)
                if len(pieces) == 3:
                    _, author, body_raw = pieces
                    body_text = atlassian_to_text(body_raw)
                    if body_text.strip():
                        parts.append(f"[{author.strip()}]: {body_text.strip()}")
                elif segment:
                    parts.append(segment[:200])
            comments_text = "\n".join(parts[-10:])  # keep last 10
    comments_text = _truncate(comments_text, _MAX_COMMENT_CHARS)

    # Linked delivery items (CRs, Features, Epics)
    linked_raw = ic_extras.get("Linked issues", "") or ""
    linked_summary = ""
    if linked_raw.strip():
        _seen: set = set()
        linked_keys = []
        for _k in linked_raw.split(";"):
            _k = _k.strip()
            if _k and _k not in _seen:
                _seen.add(_k)
                linked_keys.append(_k)
        if linked_keys:
            ph = ",".join("?" * len(linked_keys))
            linked_rows = conn.execute(
                f"SELECT issue_key, issue_type, status, priority, summary "
                f"FROM issue_current "
                f"WHERE client=? AND account=? AND issue_key IN ({ph})",
                [client, account] + linked_keys,
            ).fetchall()
            linked_summary = "\n".join(
                f"  {lk} [{lt}] {ls} {lp}: {(ls2 or '')[:80]}"
                for lk, lt, ls, lp, ls2 in linked_rows
            )

    lines = [
        f"ISSUE KEY:       {ik}",
        f"TYPE:            {issue_type}",
        f"RAID SUBTYPE:    {raid_type or '(not set)'}",
        f"PRIORITY:        {priority}",
        f"STATUS:          {status}",
        f"ESCALATE:        {escalate or '(not set)'}",
        f"IMPACT:          {impact or '(not set)'}",
    ]
    if issue_type == "RAID: Risk":
        lines += [
            f"RISK EXPOSURE SCORE: {exp_score or '(not set)'}",
            f"PROBABILITY:     {prob_raw or '(not set)'}",
        ]
    lines += [
        f"LAST UPDATED:    {(updated_at or '')[:10] or '(unknown)'}",
        f"DUE DATE:        {due_date or '(not set)'}",
        f"ASSIGNEE:        {assignee or '(unassigned)'}",
        "",
        f"SUMMARY:\n{summary or ''}",
        "",
        f"DESCRIPTION:\n{desc_text or '(none)'}",
        "",
    ]
    if linked_summary:
        lines += [f"LINKED ISSUES (CRs, Features, dependencies):\n{linked_summary}", ""]
    if comments_text:
        lines += [f"COMMENTS (recent):\n{comments_text}", ""]

    return "\n".join(lines)


# ── API call ──────────────────────────────────────────────────────────────────

def _load_api_key(jira_root: str) -> Optional[str]:
    """Find ANTHROPIC_API_KEY from env or .env file."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if key:
        return key
    env_paths = [
        os.path.join(jira_root, "engagements", "sw_bios", ".env"),
        os.path.join(jira_root, ".env"),
        os.path.join(os.path.dirname(jira_root), ".env"),
    ]
    for env_path in env_paths:
        if os.path.isfile(env_path):
            with open(env_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("ANTHROPIC_API_KEY="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
    return None


def call_api_sdk(
    prompt_user: str, model: str, api_key: str,
    max_tokens: int = 2000,
    system_prompt: str = "",
) -> str:
    """Call Anthropic SDK directly (synchronous). Returns raw response text."""
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    msg = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system_prompt or _SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt_user}],
    )
    return msg.content[0].text


async def _call_api_sdk_async(
    prompt_user: str, model: str, api_key: str,
    max_tokens: int = 2000,
    system_prompt: str = "",
) -> str:
    """Async Anthropic SDK call. Returns raw response text."""
    import anthropic
    client = anthropic.AsyncAnthropic(api_key=api_key)
    msg = await client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system_prompt or _SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt_user}],
    )
    return msg.content[0].text


def call_claude_cli(
    prompt_user: str, model: str,
    max_tokens: int = 2000,
    system_prompt: str = "",
) -> str:
    """Call claude CLI via subprocess. Uses existing Claude Code auth."""
    sys_p = system_prompt or _SYSTEM_PROMPT
    full_prompt = sys_p + "\n\n" + prompt_user
    # Note: claude -p does not accept --max-tokens; output length is model-default.
    # The max_tokens param is accepted for signature compatibility with call_api_sdk.
    result = subprocess.run(
        ["claude", "-p", full_prompt, "--model", model],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )
    if result.returncode != 0:
        raise RuntimeError(f"claude CLI error: {result.stderr[:500]}")
    return result.stdout.strip()


# ── Per-issue runner ──────────────────────────────────────────────────────────

def run_issue(
    conn, client: str, account: str, issue_key: str,
    model: str, api_key: Optional[str], use_cli: bool, dry_run: bool,
    output_dir: str,
    inclusion: Optional[dict] = None,
) -> dict:
    """Generate and save a CCB brief for one issue. Returns result dict."""
    # Get issue metadata
    meta = conn.execute(
        "SELECT priority, status, due_date, summary FROM issue_current "
        "WHERE client=? AND account=? AND issue_key=?",
        (client, account, issue_key),
    ).fetchone()
    if not meta:
        return {"issue_key": issue_key, "status": "error", "message": "not in DB"}
    priority, status, due_date, summary = meta

    # Build preprocessed data
    cr_data = build_cr_data_preprocessed(conn, client, account, issue_key)
    input_chars = len(cr_data)
    input_tokens_est = input_chars // 4  # rough estimate

    # Build prompt
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if due_date and due_date != "(not set)":
        try:
            due_dt = datetime.fromisoformat(due_date[:10])  # handle ISO strings
            days_delta = (due_dt.date() - datetime.now(timezone.utc).date()).days
            if days_delta < 0:
                days_overdue_str = f"{abs(days_delta)} days overdue"
            elif days_delta == 0:
                days_overdue_str = "due today"
            else:
                days_overdue_str = f"due in {days_delta} days (not overdue)"
        except (ValueError, AttributeError):
            days_overdue_str = "unknown"
    else:
        days_overdue_str = "unknown (no due date set)"

    user_prompt = _USER_PROMPT_TEMPLATE.format(
        cr_data=cr_data,
        issue_key=issue_key,
        priority=priority or "",
        status=status or "",
        due_date=due_date or "(not set)",
        today=today_str,
        days_overdue=days_overdue_str,
    )

    total_tokens_est = (len(_SYSTEM_PROMPT) + len(user_prompt)) // 4

    print(f"\n  [{issue_key}] {priority} | {status}")
    print(f"    CR data: {input_chars} chars (~{input_tokens_est} tokens)")
    print(f"    Total prompt: ~{total_tokens_est} tokens")

    if dry_run:
        # Write prompt to file for review, don't call API
        os.makedirs(output_dir, exist_ok=True)
        prompt_path = os.path.join(output_dir, f"{issue_key}_dry_run_prompt.txt")
        with open(prompt_path, "w", encoding="utf-8") as fh:
            fh.write("=== SYSTEM ===\n")
            fh.write(_SYSTEM_PROMPT + "\n\n")
            fh.write("=== USER ===\n")
            fh.write(user_prompt)
        print(f"    [DRY RUN] Prompt saved -> {prompt_path}")
        return {"issue_key": issue_key, "status": "dry_run", "prompt_path": prompt_path,
                "input_tokens_est": input_tokens_est}

    # Call AI via ai_client (handles auth, retry, CLI fallback)
    t0 = datetime.now(timezone.utc)
    try:
        ai_result = _ai_call(
            task="brief_generation",
            messages=[{"role": "user", "content": user_prompt}],
            system=_SYSTEM_PROMPT,
            max_tokens=2800,
        )
        raw = ai_result.content
    except AIUnavailableError as exc:
        return {"issue_key": issue_key, "status": "error", "message": str(exc)}
    except Exception as exc:
        return {"issue_key": issue_key, "status": "error", "message": str(exc)}

    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()

    return _save_cr_result(
        issue_key, raw, model, total_tokens_est, elapsed, output_dir, inclusion=inclusion
    )


# ── RAID issue runner ─────────────────────────────────────────────────────────

def run_raid_issue(
    conn, client: str, account: str, issue_key: str,
    model: str, api_key: Optional[str], use_cli: bool, dry_run: bool,
    output_dir: str,
    verdict: str = "MONITOR_ONLY",
) -> dict:
    """Generate and save a RAID CCB brief for one issue. Returns result dict."""
    meta = conn.execute(
        "SELECT priority, status, due_date, summary, issue_type, extras_json "
        "FROM issue_current WHERE client=? AND account=? AND issue_key=?",
        (client, account, issue_key),
    ).fetchone()
    if not meta:
        return {"issue_key": issue_key, "status": "error", "message": "not in DB"}
    priority, status, due_date, summary, issue_type, extras_json_str = meta

    escalate = ""
    if extras_json_str:
        try:
            ex = json.loads(extras_json_str)
            raw_esc = ex.get("jira_field::Escalate", "")
            if isinstance(raw_esc, dict):
                escalate = raw_esc.get("value", "")
            elif isinstance(raw_esc, str):
                try:
                    ep = json.loads(raw_esc)
                    escalate = ep.get("value", raw_esc) if isinstance(ep, dict) else raw_esc
                except Exception:
                    escalate = raw_esc
        except Exception:
            pass
    raid_data = build_raid_data_preprocessed(conn, client, account, issue_key)
    input_chars = len(raid_data)
    input_tokens_est = input_chars // 4

    escalate_flag = " | ⚠️ ESCALATED" if escalate == "Yes" else ""

    user_prompt = _RAID_USER_PROMPT_TEMPLATE.format(
        raid_data=raid_data,
        issue_key=issue_key,
        raid_type=issue_type,
        priority=priority or "",
        status=status or "",
        escalate_flag=escalate_flag,
    )
    total_tokens_est = (len(_RAID_SYSTEM_PROMPT) + len(user_prompt)) // 4

    print(f"\n  [{issue_key}] {issue_type} | {priority} | {status}"
          + (" | ESCALATED" if escalate == "Yes" else ""))
    print(f"    RAID data: {input_chars} chars (~{input_tokens_est} tokens)")
    print(f"    Total prompt: ~{total_tokens_est} tokens")

    if dry_run:
        os.makedirs(output_dir, exist_ok=True)
        prompt_path = os.path.join(output_dir, f"{issue_key}_raid_dry_run_prompt.txt")
        with open(prompt_path, "w", encoding="utf-8") as fh:
            fh.write("=== SYSTEM ===\n")
            fh.write(_RAID_SYSTEM_PROMPT + "\n\n")
            fh.write("=== USER ===\n")
            fh.write(user_prompt)
        print(f"    [DRY RUN] Prompt saved -> {prompt_path}")
        return {"issue_key": issue_key, "status": "dry_run", "prompt_path": prompt_path,
                "input_tokens_est": total_tokens_est}

    # Derive task name from pre-validation verdict for model routing.
    # Using the verdict (computed by raid_pre_validation.py from severity + escalate field)
    # ensures high-severity items with escalate=="" are correctly routed to escalation_scoring.
    _routing = _load_ai_models().get("raid_verdict_routing", {})
    raid_task = _routing.get(verdict, "brief_generation")
    t0 = datetime.now(timezone.utc)
    try:
        ai_result = _ai_call(
            task=raid_task,
            messages=[{"role": "user", "content": user_prompt}],
            system=_RAID_SYSTEM_PROMPT,
            max_tokens=2000,
        )
        raw = ai_result.content
    except AIUnavailableError as exc:
        return {"issue_key": issue_key, "status": "error", "message": str(exc)}
    except Exception as exc:
        return {"issue_key": issue_key, "status": "error", "message": str(exc)}

    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()

    record_data, brief_md, parse_error = _parse_brief_response(raw)

    os.makedirs(output_dir, exist_ok=True)
    brief_path  = os.path.join(output_dir, f"{issue_key}_brief.md")
    record_path = os.path.join(output_dir, f"{issue_key}_record.json")

    with open(brief_path, "w", encoding="utf-8") as fh:
        fh.write(f"<!-- Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
                 f"model={model} | tokens_in≈{total_tokens_est} | mode=raid -->\n\n")
        fh.write(brief_md)

    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump({
            "issue_key": issue_key, "mode": "raid", "model": model,
            "elapsed_s": round(elapsed, 1), "input_tokens_est": total_tokens_est,
            "parse_error": parse_error, "record": record_data,
        }, fh, indent=2)

    status_str = "ok" if not parse_error else "ok_parse_warn"
    print(f"    [OK] Done in {elapsed:.1f}s -- brief -> {os.path.basename(brief_path)}")
    if parse_error:
        print(f"    [!] JSON parse warning: {parse_error[:80]}")

    return {
        "issue_key": issue_key, "status": status_str,
        "input_tokens_est": total_tokens_est,
        "brief_path": brief_path, "record_path": record_path,
        "record": record_data,
    }


async def _run_issue_async(
    db_path: str, client: str, account: str, issue_key: str,
    model: str, api_key: Optional[str], dry_run: bool, output_dir: str,
    inclusion: Optional[dict] = None,
) -> dict:
    """Async wrapper: opens its own DB connection and calls the API concurrently."""
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(db_path)
    try:
        # Pre-build prompt data synchronously (fast DB reads)
        meta = conn.execute(
            "SELECT priority, status, due_date, summary FROM issue_current "
            "WHERE client=? AND account=? AND issue_key=?",
            (client, account, issue_key),
        ).fetchone()
        if not meta:
            return {"issue_key": issue_key, "status": "error", "message": "not in DB"}
        priority, status, due_date, summary = meta

        cr_data = build_cr_data_preprocessed(conn, client, account, issue_key)
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if due_date and due_date != "(not set)":
            try:
                due_dt = datetime.fromisoformat(due_date[:10])
                days_delta = (due_dt.date() - datetime.now(timezone.utc).date()).days
                if days_delta < 0:
                    days_overdue_str = f"{abs(days_delta)} days overdue"
                elif days_delta == 0:
                    days_overdue_str = "due today"
                else:
                    days_overdue_str = f"due in {days_delta} days (not overdue)"
            except (ValueError, AttributeError):
                days_overdue_str = "unknown"
        else:
            days_overdue_str = "unknown (no due date set)"

        user_prompt = _USER_PROMPT_TEMPLATE.format(
            cr_data=cr_data,
            issue_key=issue_key,
            priority=priority or "",
            status=status or "",
            due_date=due_date or "(not set)",
            today=today_str,
            days_overdue=days_overdue_str,
        )
        input_chars = len(cr_data)
        input_tokens_est = input_chars // 4
        total_tokens_est = (len(_SYSTEM_PROMPT) + len(user_prompt)) // 4

        print(f"\n  [{issue_key}] {priority} | {status}")
        print(f"    CR data: {input_chars} chars (~{input_tokens_est} tokens)")
        print(f"    Total prompt: ~{total_tokens_est} tokens")

        if dry_run:
            os.makedirs(output_dir, exist_ok=True)
            prompt_path = os.path.join(output_dir, f"{issue_key}_dry_run_prompt.txt")
            with open(prompt_path, "w", encoding="utf-8") as fh:
                fh.write("=== SYSTEM ===\n" + _SYSTEM_PROMPT + "\n\n=== USER ===\n" + user_prompt)
            print(f"    [DRY RUN] Prompt saved -> {prompt_path}")
            return {"issue_key": issue_key, "status": "dry_run", "prompt_path": prompt_path,
                    "input_tokens_est": input_tokens_est}

        # Async API call
        t0 = datetime.now(timezone.utc)
        try:
            raw = await _call_api_sdk_async(user_prompt, model, api_key, system_prompt=_SYSTEM_PROMPT)
        except Exception as exc:
            return {"issue_key": issue_key, "status": "error", "message": str(exc)}

        elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
        return _save_cr_result(
            issue_key, raw, model, total_tokens_est, elapsed, output_dir, inclusion=inclusion
        )
    finally:
        conn.close()


async def _run_raid_issue_async(
    db_path: str, client: str, account: str, issue_key: str,
    model: str, api_key: Optional[str], dry_run: bool, output_dir: str,
) -> dict:
    """Async wrapper for RAID briefs: opens its own DB connection."""
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(db_path)
    try:
        meta = conn.execute(
            "SELECT priority, status, due_date, summary, issue_type, extras_json "
            "FROM issue_current WHERE client=? AND account=? AND issue_key=?",
            (client, account, issue_key),
        ).fetchone()
        if not meta:
            return {"issue_key": issue_key, "status": "error", "message": "not in DB"}
        priority, status, due_date, summary, issue_type, extras_json_str = meta

        escalate = ""
        if extras_json_str:
            try:
                ex = json.loads(extras_json_str)
                raw_esc = ex.get("jira_field::Escalate", "")
                if isinstance(raw_esc, dict):
                    escalate = raw_esc.get("value", "")
                elif isinstance(raw_esc, str):
                    try:
                        ep = json.loads(raw_esc)
                        escalate = ep.get("value", raw_esc) if isinstance(ep, dict) else raw_esc
                    except Exception:
                        escalate = raw_esc
            except Exception:
                pass
        raid_data = build_raid_data_preprocessed(conn, client, account, issue_key)
        input_chars = len(raid_data)
        input_tokens_est = input_chars // 4

        escalate_flag = " | ESCALATED" if escalate == "Yes" else ""
        user_prompt = _RAID_USER_PROMPT_TEMPLATE.format(
            raid_data=raid_data,
            issue_key=issue_key,
            raid_type=issue_type,
            priority=priority or "",
            status=status or "",
            escalate_flag=escalate_flag,
        )
        total_tokens_est = (len(_RAID_SYSTEM_PROMPT) + len(user_prompt)) // 4

        print(f"\n  [{issue_key}] {issue_type} | {priority} | {status}"
              + (" | ESCALATED" if escalate == "Yes" else ""))
        print(f"    RAID data: {input_chars} chars (~{input_tokens_est} tokens)")
        print(f"    Total prompt: ~{total_tokens_est} tokens")

        if dry_run:
            os.makedirs(output_dir, exist_ok=True)
            prompt_path = os.path.join(output_dir, f"{issue_key}_raid_dry_run_prompt.txt")
            with open(prompt_path, "w", encoding="utf-8") as fh:
                fh.write("=== SYSTEM ===\n" + _RAID_SYSTEM_PROMPT + "\n\n=== USER ===\n" + user_prompt)
            print(f"    [DRY RUN] Prompt saved -> {prompt_path}")
            return {"issue_key": issue_key, "status": "dry_run", "prompt_path": prompt_path,
                    "input_tokens_est": input_tokens_est}

        t0 = datetime.now(timezone.utc)
        try:
            raw = await _call_api_sdk_async(user_prompt, model, api_key, system_prompt=_RAID_SYSTEM_PROMPT)
        except Exception as exc:
            return {"issue_key": issue_key, "status": "error", "message": str(exc)}

        elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
        return _save_raid_result(issue_key, raw, model, total_tokens_est, elapsed, output_dir)
    finally:
        conn.close()


def _save_cr_result(issue_key, raw, model, total_tokens_est, elapsed, output_dir,
                    inclusion: Optional[dict] = None) -> dict:
    """Parse and save CR brief output. Returns result dict."""
    record_data, brief_md, parse_error = _parse_brief_response(raw)

    if inclusion:
        record_data = dict(record_data or {})
        record_data["inclusion"] = dict(inclusion)

    os.makedirs(output_dir, exist_ok=True)
    brief_path  = os.path.join(output_dir, f"{issue_key}_brief.md")
    record_path = os.path.join(output_dir, f"{issue_key}_record.json")

    with open(brief_path, "w", encoding="utf-8") as fh:
        fh.write(f"<!-- Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
                 f"model={model} | tokens_in≈{total_tokens_est} -->\n\n")
        fh.write(brief_md)

    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump({
            "issue_key": issue_key, "model": model, "elapsed_s": round(elapsed, 1),
            "input_tokens_est": total_tokens_est, "parse_error": parse_error,
            "record": record_data,
        }, fh, indent=2)

    status_str = "ok" if not parse_error else "ok_parse_warn"
    print(f"    [OK] Done in {elapsed:.1f}s -- brief -> {os.path.basename(brief_path)}")
    if parse_error:
        print(f"    [!] JSON parse warning: {parse_error[:80]}")
    return {
        "issue_key": issue_key, "status": status_str,
        "input_tokens_est": total_tokens_est,
        "brief_path": brief_path, "record_path": record_path,
        "record": record_data,
    }


def _save_raid_result(issue_key, raw, model, total_tokens_est, elapsed, output_dir) -> dict:
    """Parse and save RAID brief output. Returns result dict."""
    record_data, brief_md, parse_error = _parse_brief_response(raw)

    os.makedirs(output_dir, exist_ok=True)
    brief_path  = os.path.join(output_dir, f"{issue_key}_brief.md")
    record_path = os.path.join(output_dir, f"{issue_key}_record.json")

    with open(brief_path, "w", encoding="utf-8") as fh:
        fh.write(f"<!-- Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
                 f"model={model} | tokens_in≈{total_tokens_est} | mode=raid -->\n\n")
        fh.write(brief_md)

    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump({
            "issue_key": issue_key, "mode": "raid", "model": model,
            "elapsed_s": round(elapsed, 1), "input_tokens_est": total_tokens_est,
            "parse_error": parse_error, "record": record_data,
        }, fh, indent=2)

    status_str = "ok" if not parse_error else "ok_parse_warn"
    print(f"    [OK] Done in {elapsed:.1f}s -- brief -> {os.path.basename(brief_path)}")
    if parse_error:
        print(f"    [!] JSON parse warning: {parse_error[:80]}")
    return {
        "issue_key": issue_key, "status": status_str,
        "input_tokens_est": total_tokens_est,
        "brief_path": brief_path, "record_path": record_path,
        "record": record_data,
    }


def run_raid_briefs(
    jira_root: str,
    run_dir: str,
    issue_keys: list,
    model: str,
    max_issues: int,
    dry_run: bool,
    use_cli: bool,
    verdicts: list = None,
) -> list:
    """Run RAID brief generation for all eligible items. Returns results list."""
    import csv as _csv

    cfg_path = os.path.join(jira_root, "config", "jira_pipeline_config.json")
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    client  = cfg.get("client",  "default_client")
    account = cfg.get("account", "default_account")
    profile_path = os.path.join(jira_root, "config", "profiles", "jira_pipeline_config_sw_bios.json")
    if os.path.isfile(profile_path):
        with open(profile_path, encoding="utf-8") as fh:
            profile = json.load(fh)
        client  = profile.get("client",  client)
        account = profile.get("account", account)

    db_path = get_db_path(jira_root)
    conn = sqlite3.connect(db_path)

    # verdict map enables per-issue model routing (ESCALATE→Opus, others→Sonnet)
    issue_verdict_map: dict = {}

    if not issue_keys:
        pv_csv = os.path.join(run_dir, "raid_readiness_report.csv")
        if os.path.isfile(pv_csv):
            with open(pv_csv, newline="", encoding="utf-8") as fh:
                rows = list(_csv.DictReader(fh))
            eligible = [
                r["issue_key"] for r in rows
                if r.get("ai_eligible", "").lower() == "true"
                and (not verdicts or r.get("verdict", "") in verdicts)
            ]
            # Capture verdicts for all AI-eligible rows for per-issue model routing
            issue_verdict_map = {
                r["issue_key"]: r.get("verdict", "")
                for r in rows
                if r.get("ai_eligible", "").lower() == "true"
            }
            verdict_note = f" verdict={','.join(verdicts)}" if verdicts else ""
            print(f"[ccb_runner] RAID pre-validation: {len(rows)} items, "
                  f"{len(eligible)} AI-eligible{verdict_note}")
            issue_keys = eligible
        else:
            print(f"[ccb_runner] ERROR: raid_readiness_report.csv not found in {run_dir}",
                  file=sys.stderr)
            print("[ccb_runner] Run raid_pre_validation.py first.", file=sys.stderr)
            conn.close()
            return []

    issue_keys = issue_keys[:max_issues]
    output_dir = os.path.join(run_dir, "responses")

    api_key = _load_api_key(jira_root) if not use_cli else None

    # Auto-fallback: no API key → use claude CLI
    if not use_cli and not api_key:
        print("[ccb_runner] [!] ANTHROPIC_API_KEY not found -- falling back to claude CLI")
        use_cli = True

    if not dry_run:
        if use_cli:
            print("[ccb_runner] Using claude CLI (sequential)")
        else:
            print(f"[ccb_runner] API key found — running {len(issue_keys)} RAID items in parallel. Model: {model}")

    print(f"[ccb_runner] RAID mode — processing {len(issue_keys)} item(s)  "
          f"{'[DRY RUN]' if dry_run else ''}")

    # Log per-tier routing summary when verdict map is available
    if issue_verdict_map:
        escalate_n = sum(1 for ik in issue_keys if issue_verdict_map.get(ik) == "ESCALATE_TO_CCB")
        other_n    = len(issue_keys) - escalate_n
        opus_model   = get_model("escalation_scoring")
        sonnet_model = get_model("brief_generation")
        if escalate_n:
            print(f"[ccb_runner] Model routing: {escalate_n} ESCALATE_TO_CCB -> {opus_model}, "
                  f"{other_n} others -> {sonnet_model}")
        else:
            print(f"[ccb_runner] Model routing: all -> {sonnet_model}")

    db_path = get_db_path(jira_root)
    conn.close()  # close shared conn; each async task opens its own

    if use_cli:
        # CLI path: sequential (no async benefit without SDK)
        conn2 = sqlite3.connect(db_path)
        results = []
        total_tokens = 0
        for ik in issue_keys:
            issue_model = get_model_for_raid_verdict(issue_verdict_map[ik]) if ik in issue_verdict_map else model
            r = run_raid_issue(conn2, client, account, ik, issue_model, api_key, use_cli, dry_run, output_dir,
                               verdict=issue_verdict_map.get(ik, "MONITOR_ONLY"))
            results.append(r)
            total_tokens += r.get("input_tokens_est", 0)
            if r.get("status") == "error":
                print(f"    [X] [{ik}] error: {r.get('message', '(no message)')}")
        conn2.close()
    else:
        # SDK path: run all items concurrently, each with its own model tier
        async def _gather_raid():
            return await asyncio.gather(*[
                _run_raid_issue_async(
                    db_path, client, account, ik,
                    get_model_for_raid_verdict(issue_verdict_map[ik]) if ik in issue_verdict_map else model,
                    api_key, dry_run, output_dir,
                )
                for ik in issue_keys
            ])
        results = list(asyncio.run(_gather_raid()))
        for r in results:
            if r.get("status") == "error":
                print(f"    [X] [{r['issue_key']}] error: {r.get('message', '(no message)')}")
        total_tokens = sum(r.get("input_tokens_est", 0) for r in results)

    ok_count = sum(1 for r in results if r["status"] in ("ok", "ok_parse_warn", "dry_run"))
    print(f"\n[ccb_runner] Complete: {ok_count}/{len(results)} succeeded")
    print(f"[ccb_runner] Total input tokens (est): ~{total_tokens:,}")
    # Conservative Sonnet-rate estimate; ESCALATE items billed at Opus rate
    est_cost = total_tokens / 1_000_000 * 3.0
    print(f"[ccb_runner] Estimated cost: ~${est_cost:.4f} (Sonnet rate; Opus items higher)")
    if not dry_run and ok_count:
        print(f"[ccb_runner] Briefs saved -> {output_dir}/")

    return results


# ── Main orchestrator ─────────────────────────────────────────────────────────

def run_ccb_briefs(
    jira_root: str,
    run_dir: str,
    issue_keys: list,
    exception_issue_keys: list,
    model: str,
    max_issues: int,
    dry_run: bool,
    use_cli: bool,
    verdicts: list = None,
) -> list:
    """Run CCB brief generation for all eligible issues. Returns results list."""
    # Load config
    cfg_path = os.path.join(jira_root, "config", "jira_pipeline_config.json")
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    client  = cfg.get("client",  "default_client")
    account = cfg.get("account", "default_account")
    profile_path = os.path.join(jira_root, "config", "profiles", "jira_pipeline_config_sw_bios.json")
    if os.path.isfile(profile_path):
        with open(profile_path, encoding="utf-8") as fh:
            profile = json.load(fh)
        client  = profile.get("client",  client)
        account = profile.get("account", account)

    db_path = get_db_path(jira_root)
    conn = sqlite3.connect(db_path)

    # Resolve which issues to run
    explicit_issue_keys = [_normalize_issue_key(k) for k in issue_keys if _normalize_issue_key(k)]
    exception_key_set = {_normalize_issue_key(k) for k in exception_issue_keys if _normalize_issue_key(k)}

    if not explicit_issue_keys:
        # Read from pre-validation CSV if present, else from candidates CSV
        pv_csv = os.path.join(run_dir, "ccb_readiness_report.csv")
        cand_csv = os.path.join(run_dir, "cr_review_candidates.csv")
        if os.path.isfile(pv_csv):
            import csv
            with open(pv_csv, newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            eligible = [
                r["issue_key"] for r in rows
                if r.get("ai_eligible", "").lower() == "true"
                and (not verdicts or r.get("verdict", "") in verdicts)
            ]
            verdict_note = f" verdict={','.join(verdicts)}" if verdicts else ""
            print(f"[ccb_runner] Pre-validation: {len(rows)} candidates, "
                  f"{len(eligible)} AI-eligible (HOLD filtered{verdict_note})")
            issue_keys = eligible
        elif os.path.isfile(cand_csv):
            import csv
            with open(cand_csv, newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            issue_keys = [r["issue_key"] for r in rows]
            print(f"[ccb_runner] Candidates CSV: {len(issue_keys)} issues (no pre-validation)")

    issue_keys = list(dict.fromkeys([_normalize_issue_key(k) for k in issue_keys if _normalize_issue_key(k)] + list(exception_key_set)))
    if explicit_issue_keys:
        max_issues = max(max_issues, len(issue_keys))
    issue_keys = issue_keys[:max_issues]
    output_dir = os.path.join(run_dir, "responses")

    api_key = _load_api_key(jira_root) if not use_cli else None

    # Auto-fallback: no API key → use claude CLI
    if not use_cli and not api_key:
        print("[ccb_runner] [!] ANTHROPIC_API_KEY not found -- falling back to claude CLI")
        use_cli = True

    if not dry_run:
        if use_cli:
            print("[ccb_runner] Using claude CLI (sequential)")
        else:
            print(f"[ccb_runner] API key found — running {len(issue_keys)} items in parallel. Model: {model}")

    print(f"[ccb_runner] Processing {len(issue_keys)} issue(s)  "
          f"{'[DRY RUN]' if dry_run else ''}")
    if exception_key_set:
        included_exceptions = [k for k in issue_keys if k in exception_key_set]
        print(f"[ccb_runner] Exception items requested: {len(included_exceptions)} ({', '.join(included_exceptions)})")

    db_path = get_db_path(jira_root)
    conn.close()  # close shared conn; each async task opens its own

    if use_cli:
        # CLI path: sequential (no async benefit without SDK)
        conn2 = sqlite3.connect(db_path)
        results = []
        total_tokens = 0
        for ik in issue_keys:
            r = run_issue(
                conn2, client, account, ik, model, api_key, use_cli, dry_run, output_dir,
                inclusion=_inclusion_metadata(ik, exception_key_set),
            )
            results.append(r)
            total_tokens += r.get("input_tokens_est", 0)
            if r.get("status") == "error":
                print(f"    [X] [{ik}] error: {r.get('message', '(no message)')}")
        conn2.close()
    else:
        # SDK path: run all items concurrently
        async def _gather_cr():
            return await asyncio.gather(*[
                _run_issue_async(
                    db_path, client, account, ik, model, api_key, dry_run, output_dir,
                    inclusion=_inclusion_metadata(ik, exception_key_set),
                )
                for ik in issue_keys
            ])
        results = list(asyncio.run(_gather_cr()))
        for r in results:
            if r.get("status") == "error":
                print(f"    [X] [{r['issue_key']}] error: {r.get('message', '(no message)')}")
        total_tokens = sum(r.get("input_tokens_est", 0) for r in results)

    ok_count = sum(1 for r in results if r["status"] in ("ok", "ok_parse_warn", "dry_run"))
    print(f"\n[ccb_runner] Complete: {ok_count}/{len(results)} succeeded")
    print(f"[ccb_runner] Total input tokens (est): ~{total_tokens:,}")
    haiku_cost = total_tokens / 1_000_000 * 0.80
    sonnet_cost = total_tokens / 1_000_000 * 3.00
    print(f"[ccb_runner] Estimated cost: ~${haiku_cost:.4f} (Haiku) / ~${sonnet_cost:.4f} (Sonnet)")
    if not dry_run and ok_count:
        print(f"[ccb_runner] Briefs saved -> {output_dir}/")

    return results


# ── CLI ───────────────────────────────────────────────────────────────────────

def _find_latest_run_dir(jira_root: str, mode: str = "cr_review") -> Optional[str]:
    """Find the run directory with the most-recent embedded timestamp.

    Directory names follow the pattern  <prefix>_<YYYYMMDDTHHMMSSZ>_<mode>
    We sort by the ISO timestamp in the name, not filesystem mtime, so that
    writing to a response subdirectory doesn't change the ranking.
    """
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
    if not dirs:
        return None
    return max(dirs, key=lambda x: x[0])[1]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Generate CCB briefs via Anthropic API")
    p.add_argument("--root",     required=True, help="Path to JIRA/ directory")
    p.add_argument("--mode",     default="cr", choices=["cr", "raid"],
                   help="Brief mode: cr (Change Requests, default) or raid (RAID items)")
    p.add_argument("--run-dir",  default="", help="Insight run directory (defaults to latest)")
    p.add_argument("--issues",   default="", help="Comma-separated issue keys to run")
    p.add_argument("--exception-issues", default="",
                   help="Comma-separated issue keys to include as explicit exception items")
    p.add_argument("--model",    default=_DEFAULT_MODEL,
                   help=f"Model to use (default: {_DEFAULT_MODEL})")
    p.add_argument("--max",      type=int, default=5,
                   help="Max issues per run — cost guard (default: 5)")
    p.add_argument("--dry-run",  action="store_true",
                   help="Write prompts to disk but don't call API")
    p.add_argument("--use-claude-cli", action="store_true",
                   help="Use `claude -p` CLI subprocess instead of SDK")
    p.add_argument("--verdicts", default="",
                   help="Comma-separated verdicts to include.  "
                        "CR mode: GO_READY_FOR_CCB,GO_WITH_WARNINGS  "
                        "RAID mode: ESCALATE_TO_CCB,CCB_AWARENESS  "
                        "(default: all AI-eligible verdicts)")
    args = p.parse_args(argv)

    jira_root = os.path.normpath(args.root)
    run_dir   = args.run_dir or _find_latest_run_dir(jira_root) or ""
    if not run_dir:
        print("[ccb_runner] ERROR: no run directory found. Run insight_workbench first.", file=sys.stderr)
        return 1

    issue_keys = [k.strip() for k in args.issues.split(",") if k.strip()] if args.issues else []
    exception_issue_keys = [k.strip() for k in args.exception_issues.split(",") if k.strip()] if args.exception_issues else []
    verdicts   = [v.strip() for v in args.verdicts.split(",") if v.strip()] if args.verdicts else []

    if args.mode == "raid":
        run_raid_briefs(
            jira_root=jira_root,
            run_dir=run_dir,
            issue_keys=issue_keys,
            model=args.model,
            max_issues=args.max,
            dry_run=args.dry_run,
            use_cli=args.use_claude_cli,
            verdicts=verdicts or None,
        )
    else:
        run_ccb_briefs(
            jira_root=jira_root,
            run_dir=run_dir,
            issue_keys=issue_keys,
            exception_issue_keys=exception_issue_keys,
            model=args.model,
            max_issues=args.max,
            dry_run=args.dry_run,
            use_cli=args.use_claude_cli,
            verdicts=verdicts or None,
        )
    # 0 results is valid when all candidates are HOLD — not a pipeline error.
    # Callers can inspect stdout ("Processing 0 issue(s)") to know the queue was empty.
    return 0


if __name__ == "__main__":
    sys.exit(main())
