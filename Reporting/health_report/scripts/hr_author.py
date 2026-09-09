"""hr_author.py — AI authoring layer for the Program Health Report.

Library module — no CLI. Takes section data dicts (from hr_data.py) and calls
Claude to produce executive-quality narrative content.  Handles graceful
degradation when AI is unavailable.

Public API
----------
author_section(section_data, prior_section_data, run_id) -> dict
author_exec_summary(all_sections, run_id) -> dict
interpret_nl_scope(nl_text, available_filters, run_id) -> dict
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# sys.path bootstrap — same pattern as hr_data.py
# ---------------------------------------------------------------------------

_HR_SCRIPTS_DIR = Path(__file__).resolve().parent
_SHARED_SCRIPTS_DIR = str(_HR_SCRIPTS_DIR.parents[1] / "shared" / "scripts")
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

from ai_client import AIUnavailableError  # noqa: E402
from ai_client import call as ai_call  # noqa: E402

_SCRIPT_NAME = "hr_author"
_HEALTH_REPORT_DIR = _HR_SCRIPTS_DIR.parent
_AUTHORING_DIR = _HEALTH_REPORT_DIR / "authoring"
_DEFAULT_AUTHORING_CFG = {
    "llm": {
        "model": "health_report_section",
        "temperature": 0.3,
        "max_tokens": 1200,
        "system_prompt_file": "authoring/style_guide.md",
        "retry_on_validation_fail": 1,
    }
}
_BANNED_FILLERS = ("progressing well", "various", "some", "ongoing efforts", "as needed")
_TERMINAL_STATUSES = {"Complete", "Not Applicable"}
_MECHANICAL_PATTERNS = (
    ("in-progress;", "mechanical_status_phrase"),
    ("in progress;", "mechanical_status_phrase"),
    ("status:", "mechanical_status_label"),
    ("requires owner resolution", "generic_owner_resolution"),
)
_ACTION_OR_DECISION_PATTERNS = (
    ("leadership should", "actioning_language"),
    ("leadership must", "actioning_language"),
    ("should confirm", "actioning_language"),
    ("should immediately", "actioning_language"),
    ("pressure-test", "actioning_language"),
    ("decision needed", "decision_memo_language"),
    ("leadership decision", "decision_memo_language"),
    ("needs leadership attention", "decision_memo_language"),
)
_EXECUTIVE_JARGON_PATTERNS = (
    ("tracking red", "rag_jargon"),
    ("tracking yellow", "rag_jargon"),
    ("tracking green", "rag_jargon"),
    (" is red with", "rag_jargon"),
    ("top-ranked raid item", "raid_jargon"),
    ("gating dependency", "dependency_jargon"),
    ("pipeline produced", "process_jargon"),
)
_DATE_DISPLAY = {
    1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
    7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec",
}

# ---------------------------------------------------------------------------
# System prompts
# ---------------------------------------------------------------------------

def _merge_config(defaults: dict, overrides: Optional[dict]) -> dict:
    merged = json.loads(json.dumps(defaults))
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_authoring_config() -> dict:
    path = _AUTHORING_DIR / "config.yaml"
    if not path.is_file():
        return json.loads(json.dumps(_DEFAULT_AUTHORING_CFG))
    return _merge_config(
        _DEFAULT_AUTHORING_CFG,
        json.loads(path.read_text(encoding="utf-8")),
    )


def _load_system_prompt() -> str:
    cfg = _load_authoring_config()
    rel_path = cfg["llm"].get("system_prompt_file", "authoring/style_guide.md")
    path = _HEALTH_REPORT_DIR / rel_path
    if not path.is_file():
        return "You are authoring executive program health report content. Never invent facts."
    return path.read_text(encoding="utf-8")


_SECTION_SYSTEM_PROMPT = _load_system_prompt() + "\n\nReturn valid JSON only."
_EXEC_SUMMARY_SYSTEM_PROMPT = (
    _load_system_prompt() + "\n\nYou are authoring an executive summary for a program health report. "
    "Derive all content bottom-up from the section data provided. "
    "Never invent facts. Return valid JSON."
)

_NL_SCOPE_SYSTEM_PROMPT = (
    "You translate a plain-English scope description for a program health report section "
    "into structured filter parameters. Return valid JSON only. "
    "Only use values from the available_filters provided."
)


def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_json_payload(raw: str) -> Optional[dict]:
    text = str(raw or "").strip()
    if not text:
        return None
    candidates: list[str] = [text]
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            inner = "\n".join(lines[1:-1]).strip()
            if inner:
                candidates.append(inner)

    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end != -1 and end > start:
            candidates.append(text[start : end + 1].strip())

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            payload = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _format_date(value: Optional[str]) -> str:
    parsed = _parse_iso_date(value)
    if parsed is None:
        return str(value or "")
    return f"{_DATE_DISPLAY[parsed.month]} {parsed.day}"


def _humanize_text_dates(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        return _format_date(match.group(0))
    return re.sub(r"\b\d{4}-\d{2}-\d{2}\b", repl, str(text or ""))


def _build_milestone_table(milestones: list) -> str:
    """Format milestones as plain-text table. Does NOT re-sort — caller order is preserved."""
    if not milestones:
        return "(none in window)"
    lines = ["label | IPP status | start | end | RAG"]
    for m in milestones:
        label = str(m.get("label") or "")[:60]
        ipp_status = str(m.get("ipp_status") or "")
        start = _format_date(m.get("planned_start"))
        end = _format_date(m.get("planned_end"))
        rag = str(m.get("rag_flag") or "NS")
        lines.append(f"{label} | {ipp_status} | {start} | {end} | {rag}")
    return "\n".join(lines)


def _build_intelligence_block(evidence: dict) -> str:
    """Format pre-computed intelligence signals for the author prompt.
    Returns empty string if evidence is empty.
    Classification labels (pace_signal, risk_level etc.) are used only for
    selection logic — NOT passed as labels into the prompt text.
    """
    if not evidence:
        return ""
    lines: list[str] = []
    delivery = evidence.get("delivery") or {}
    defects = evidence.get("defects") or {}
    gates = evidence.get("gates") or {}
    bv = evidence.get("business_value") or {}
    changes = evidence.get("cycle_changes") or {}

    features_done = delivery.get("features_done", 0)
    features_total = delivery.get("features_total", 0)
    in_progress = delivery.get("features_in_progress_count", 0)
    delivered_this_cycle = delivery.get("features_delivered_this_cycle") or []
    trajectory = delivery.get("velocity_trajectory")
    spread = delivery.get("workstream_spread") or []

    lines.append("DELIVERY SIGNALS:")
    if features_total > 0:
        lines.append(f"- {features_done} of {features_total} features complete | {in_progress} in progress")
    else:
        lines.append(f"- {in_progress} features in progress")
    if delivered_this_cycle:
        lines.append(f"- Delivered this period: {'; '.join(delivered_this_cycle[:3])}")
    if trajectory:
        lines.append(f"- Velocity: {trajectory}")
    if len(spread) >= 2:
        leader = spread[-1]
        laggard = spread[0]
        lines.append(
            f"- Workstream spread: {leader['name']} ({leader['done']}/{leader['total']} done)"
            f" vs {laggard['name']} ({laggard['done']}/{laggard['total']} done)"
        )

    open_p1p2 = defects.get("open_p1_p2", 0)
    defect_trend = defects.get("trend", "stable")
    late_breaking = defects.get("late_breaking_count", 0)
    oldest_days = defects.get("oldest_critical_days")
    if open_p1p2 > 0 or late_breaking > 0:
        lines.append("\nDEFECT SIGNALS:")
        lines.append(f"- {open_p1p2} open P1/P2 | Trend: {defect_trend}")
        if late_breaking > 0:
            lines.append(f"- {late_breaking} late-breaking defects this week")
        if oldest_days is not None and oldest_days > 7:
            lines.append(f"- Oldest unresolved critical: {oldest_days} days")

    upcoming_14d = gates.get("upcoming_14d") or []
    blocking_item = gates.get("blocking_item")
    if upcoming_14d:
        lines.append("\nGATE SIGNALS (next 14 days):")
        for g in upcoming_14d[:4]:
            lines.append(f"- {g['label']} ({g['planned_end']}, {g['ipp_status']})")
        if blocking_item:
            lines.append(f"- NOTE: {blocking_item!r} is not yet started ahead of this gate")

    at_risk = bv.get("at_risk") or []
    if at_risk:
        lines.append("\nBUSINESS VALUE AT RISK:")
        for item in at_risk[:3]:
            blocks_str = ", ".join(item.get("blocks") or [])
            situation = item.get("situation_summary", "")
            if situation:
                lines.append(f"- {situation} — blocking: {blocks_str}")

    achieved = changes.get("milestones_achieved") or []
    slipped = changes.get("milestones_slipped") or []
    escalated = changes.get("raids_escalated") or []
    if achieved or slipped or escalated:
        lines.append("\nCYCLE CHANGES:")
        if achieved:
            lines.append(f"- Achieved this cycle: {', '.join(achieved)}")
        if slipped:
            lines.append(f"- Slipped or worsened: {', '.join(slipped)}")
        if escalated:
            lines.append(f"- Newly escalated: {', '.join(escalated)}")

    return "\n".join(lines)


def _normalize_authored_text(text: str, context: Optional[dict] = None) -> dict:
    validation = validate_language(text, context=context)
    return {
        "valid": validation["valid"],
        "issues": validation["issues"],
        "normalized_text": _humanize_text_dates(validation["normalized_text"]),
    }


def validate_language(text: str, context: Optional[dict] = None) -> dict:
    issues: list[str] = []
    normalized = str(text or "")
    raw_lowered = normalized.lower()
    for filler in _BANNED_FILLERS:
        if filler in raw_lowered:
            issues.append(f"banned_filler:{filler}")
    for pattern, label in _MECHANICAL_PATTERNS:
        if pattern in raw_lowered:
            issues.append(label)
    for pattern, label in _ACTION_OR_DECISION_PATTERNS:
        if pattern in raw_lowered:
            issues.append(label)
    for pattern, label in _EXECUTIVE_JARGON_PATTERNS:
        if pattern in raw_lowered:
            issues.append(label)

    normalized = re.sub(r"\bis tracking red with\b", "faces pressure with", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\bis tracking red\b", "is under pressure", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\bis red with\b", "faces pressure with", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\bgating dependency\b", "main dependency", normalized, flags=re.IGNORECASE)

    track_rag = str((context or {}).get("track_rag") or "").upper()
    if track_rag in {"Y", "R"} and re.search(r"(^|[.!?]\s+)will\b", raw_lowered):
        issues.append("at_risk_will")
        normalized = re.sub(r"(^|[.!?]\s+)Will\b", r"\1Targeting", normalized)
        normalized = re.sub(r"(^|[.!?]\s+)will\b", r"\1targeting", normalized)

    return {
        "valid": not issues,
        "issues": issues,
        "normalized_text": normalized,
    }


def _quality_issues_for_field(field_name: str, value: str) -> list[str]:
    issues: list[str] = []
    issue_key_count = len(re.findall(r"\b[A-Z]+-\d+\b", value))
    iso_date_count = len(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", value))

    if field_name in {"bottom_line", "program_narrative"}:
        if issue_key_count > 0:
            issues.append("avoid_issue_keys_in_summary")
        if iso_date_count > 1:
            issues.append("too_many_exact_dates")

    if field_name.startswith("top_focus_areas["):
        if issue_key_count > 0:
            issues.append("avoid_issue_keys_in_focus")
        if iso_date_count > 1:
            issues.append("too_many_exact_dates")
        if len(value) > 260:
            issues.append("focus_bullet_too_long")

    if field_name.startswith("accomplished[") or field_name.startswith("planned["):
        if iso_date_count > 2:
            issues.append("too_many_exact_dates")

    if "owner TBC" in value or "owner tbc" in value.lower():
        issues.append("unknown_owner_in_final_text")

    return issues


def _payload_language_issues(payload: dict, track_rag: str) -> list[str]:
    issues: list[str] = []
    fields = [
        ("bottom_line", payload.get("bottom_line")),
        ("program_narrative", payload.get("program_narrative")),
    ]
    for list_key in ("top_focus_areas", "accomplished", "planned"):
        for idx, item in enumerate(list(payload.get(list_key) or [])):
            fields.append((f"{list_key}[{idx}]", item))
    for idx, item in enumerate(list(payload.get("raid_narratives") or [])):
        fields.append((f"raid_narratives[{idx}]", item.get("narrative")))

    for field_name, value in fields:
        if not value:
            continue
        validation = _normalize_authored_text(str(value), context={"track_rag": track_rag})
        issues.extend(f"{field_name}:{issue}" for issue in validation["issues"])
        issues.extend(f"{field_name}:{issue}" for issue in _quality_issues_for_field(field_name, validation["normalized_text"]))
    return issues


def author_field(field_type: str, sourced_facts, context: Optional[dict] = None, run_id: Optional[str] = None) -> dict:
    if not sourced_facts:
        return {
            "text": "ipp_detail_insufficient",
            "review_flag": "ipp_detail_insufficient",
            "compliance": {"valid": True, "issues": ["empty_facts"]},
        }

    authoring_cfg = _load_authoring_config()["llm"]
    system_prompt = _load_system_prompt()
    user_msg = (
        f"Field type: {field_type}\n"
        f"Context JSON: {json.dumps(context or {}, ensure_ascii=False)}\n"
        f"Sourced facts JSON: {json.dumps(sourced_facts, ensure_ascii=False)}\n\n"
        "Return valid JSON with keys: text, review_flag, compliance_check."
    )

    last_raw = ""
    attempts = 1 + int(authoring_cfg.get("retry_on_validation_fail", 1))
    for attempt in range(attempts):
        result = ai_call(
            task=str(authoring_cfg.get("model") or "health_report_section"),
            messages=[{"role": "user", "content": user_msg if attempt == 0 else user_msg + "\nRetry: remove banned filler and avoid 'will' for at-risk items."}],
            system=system_prompt + "\nReturn valid JSON only.",
            run_id=run_id,
        )
        last_raw = result.content
        payload = _parse_json_payload(last_raw)
        if payload is None:
            continue

        validation = validate_language(payload.get("text", ""), context=context)
        text = validation["normalized_text"]
        if validation["valid"] or attempt == attempts - 1:
            return {
                "text": text,
                "review_flag": payload.get("review_flag") or "net_new",
                "compliance": payload.get("compliance_check") or validation,
            }

    return {
        "text": "ipp_detail_insufficient",
        "review_flag": "ipp_detail_insufficient",
        "compliance": {"valid": False, "issues": ["generation_failed"]},
    }

# ---------------------------------------------------------------------------
# RAG → status chip mapping
# ---------------------------------------------------------------------------

_RAG_TO_CHIP: dict[str, str] = {
    "C": "Complete",
    "G": "On Track",
    "Y": "At Risk",
    "R": "Impacted",
    "NS": "On Hold",
}


def _rag_to_chip(rag: str) -> str:
    """Map a RAG flag to the display chip label."""
    return _RAG_TO_CHIP.get(rag, "On Hold")


def _summarize_activity(item: dict, tense: str) -> str:
    label = str(item.get("label") or "").strip()
    source = str(item.get("source") or "").strip().upper()
    date_text = str(item.get("date") or "").strip()
    owner = str(item.get("activity_owner") or item.get("assignee") or "").strip()
    detail = str(item.get("detail") or "").strip()
    prefix = "Completed" if tense == "past" else "Targeting"
    bullet = prefix
    if label:
        bullet += f" {label}"
    if source:
        bullet += f" ({source})"
    if date_text:
        bullet += f" by {date_text}" if tense != "past" else f" on {date_text}"
    if owner:
        bullet += f"; owner {owner}"
    if detail:
        bullet += f" — {detail}"
    return bullet


def _section_bottom_line(section_data: dict) -> str:
    delivery_summary = section_data.get("delivery_summary") or {}
    track_rag = str(section_data.get("track_rag") or "NS")
    planned = section_data.get("planned") or []
    raids = section_data.get("raids") or []
    delivered_features = int(delivery_summary.get("delivered_feature_count") or 0)
    delivered_bugs = int(delivery_summary.get("delivered_bug_count") or 0)
    carryover = int(delivery_summary.get("count_open_carryover") or 0)
    open_features = int(delivery_summary.get("open_feature_count") or 0)
    open_bugs = int(delivery_summary.get("open_bug_count") or 0)
    backlog_signal = (
        f"{open_features} open feature(s) and {open_bugs} open defect(s)"
        if (open_features or open_bugs)
        else f"{carryover} in-scope item(s)"
    )

    if track_rag == "R" and planned:
        first = planned[0]
        return (
            f"Near-term delivery is off-plan: {first.get('label') or 'key upcoming work'} is next up, "
            f"while {backlog_signal} still need to convert before the next gate and "
            f"{len(raids)} high-priority RAID item(s) remain open."
        )
    if delivered_features or delivered_bugs:
        return (
            f"Execution moved this period with {delivered_features} feature closure(s) and "
            f"{delivered_bugs} bug fix(es), but {backlog_signal} remain open for the next window."
        )
    if planned:
        return f"Focus stays on converting {len(planned)} near-term milestone(s) into on-time delivery over the next reporting window."
    return f"Section remains {track_rag}; milestone readiness and unblockers remain the central watchpoints."


def _thematic_fact_pack(section_data: dict) -> str:
    milestones = list(section_data.get("milestones") or [])
    raids = list(section_data.get("raids") or [])
    planned = list(section_data.get("planned") or [])
    prior_delta = section_data.get("prior_delta") or {}
    delivery_summary = section_data.get("delivery_summary") or {}

    overdue_open = [
        m for m in milestones
        if str(m.get("ipp_status") or "").strip() not in _TERMINAL_STATUSES
        and str(m.get("rag_flag") or "") in {"R", "Y"}
    ]
    upcoming_open = [
        m for m in milestones
        if str(m.get("ipp_status") or "").strip() not in _TERMINAL_STATUSES
        and str(m.get("rag_flag") or "") in {"G", "NS"}
    ][:3]
    slipped = list(prior_delta.get("slipped_milestones") or [])
    completed = list(prior_delta.get("completed_milestones") or [])
    open_features = int(delivery_summary.get("open_feature_count") or 0)
    open_bugs = int(delivery_summary.get("open_bug_count") or 0)

    lines = [
        f"- Track RAG: {section_data.get('track_rag', 'NS')}",
        f"- Delivery signal: {int(delivery_summary.get('delivered_feature_count') or 0)} features delivered, "
        f"{int(delivery_summary.get('delivered_bug_count') or 0)} defects closed, "
        f"{open_features} open features and {open_bugs} open defects still in scope.",
        f"- Readiness signal: {len(overdue_open)} overdue/at-risk open milestones, {len(upcoming_open)} additional near-term open milestones.",
        f"- Risk signal: {len(raids)} high-priority RAID items in scope.",
    ]
    if slipped:
        lines.append(f"- Recent slips: {', '.join(slipped[:3])}.")
    if completed:
        lines.append(f"- Recent completions: {', '.join(completed[:3])}.")
    if overdue_open:
        lines.append(
            "- Most urgent milestones: " +
            ", ".join(
                f"{m.get('label', '')} ({_format_date(m.get('planned_end'))})"
                for m in overdue_open[:3]
            ) + "."
        )
    if planned:
        lines.append(
            "- Next gating work: " +
            ", ".join(
                f"{item.get('label', '')} ({_format_date(item.get('date'))})"
                for item in planned[:3]
            ) + "."
        )
    return "\n".join(lines)


def _default_top_focus_areas(section_data: dict) -> list[str]:
    focus: list[str] = []
    slipped = (section_data.get("prior_delta") or {}).get("slipped_milestones") or []
    if slipped:
        focus.append(f"{len(slipped)} slipped milestone(s) continue to affect near-term delivery.")
    raids = section_data.get("raids") or []
    if raids:
        top = raids[0]
        label = top.get("summary") or top.get("issue_key") or "Top RAID item"
        due = top.get("due_date") or top.get("updated_at") or ""
        focus.append(f"{label} remains the leading RAID exposure under {top.get('assignee') or 'TBD'}{f', with the next key date {due}' if due else ''}.")
    planned = section_data.get("planned") or []
    if planned:
        focus.append(f"{planned[0].get('label') or 'Next planned milestone'} is the next near-term milestone in the reporting window.")
    delivery_summary = section_data.get("delivery_summary") or {}
    delivered_features = int(delivery_summary.get("delivered_feature_count") or 0)
    delivered_bugs = int(delivery_summary.get("delivered_bug_count") or 0)
    if delivered_features or delivered_bugs:
        focus.append(
            f"Delivery movement this period included {delivered_features} feature(s) and "
            f"{delivered_bugs} defect fix(es) closed."
        )
    if not focus and (section_data.get("milestones") or []):
        track_rag = section_data.get("track_rag", "NS")
        focus.append(f"{len(section_data.get('milestones') or [])} tracked milestones remain in view (RAG: {track_rag}).")
    return focus[:3]


def _milestone_prompt_lines(milestones: list[dict], limit: int = 25) -> str:
    def sort_key(item: dict) -> tuple:
        due = _parse_iso_date(item.get("planned_end"))
        return (
            0 if str(item.get("ipp_status") or "").strip() not in _TERMINAL_STATUSES else 1,
            {"R": 0, "Y": 1, "NS": 2, "G": 3, "C": 4}.get(str(item.get("rag_flag") or "NS"), 5),
            due or date.max,
            str(item.get("label") or ""),
        )

    ordered = sorted(milestones, key=sort_key)
    shown = ordered[:limit]
    lines = [
        f"- {m.get('label', '')} | Status: {m.get('ipp_status', '')} "
        f"| RAG: {m.get('rag_flag', '')} | Due: {_format_date(m.get('planned_end'))}"
        for m in shown
    ]
    if len(ordered) > limit:
        lines.append(f"- ... {len(ordered) - limit} additional relevant milestones omitted from prompt")
    return "\n".join(lines) or "(none)"


def _delivery_summary_lines(section_data: dict) -> str:
    summary = section_data.get("delivery_summary") or {}
    carryover = list(summary.get("carryover_items") or [])[:5]
    slipped = list(summary.get("slipped_items") or [])[:5]
    feature_examples = list(summary.get("delivered_feature_examples") or [])[:3]
    bug_examples = list(summary.get("delivered_bug_examples") or [])[:3]
    lines = [
        f"- Delivered features this period: {int(summary.get('delivered_feature_count') or 0)}",
        f"- Delivered bugs this period: {int(summary.get('delivered_bug_count') or 0)}",
        f"- Open in-scope features: {int(summary.get('open_feature_count') or 0)}",
        f"- Open in-scope defects: {int(summary.get('open_bug_count') or 0)}",
    ]
    if feature_examples:
        feature_text = ", ".join(item.get("summary") or item.get("issue_key") or "unlabeled" for item in feature_examples)
        lines.append(f"- Feature examples closed: {feature_text}")
    if bug_examples:
        bug_text = ", ".join(item.get("summary") or item.get("issue_key") or "unlabeled" for item in bug_examples)
        lines.append(f"- Bug examples closed: {bug_text}")
    if slipped:
        slipped_text = ", ".join(item.get("issue_key") or item.get("summary") or "unlabeled" for item in slipped)
        lines.append(f"- Slipped open work: {slipped_text}")
    if carryover:
        carry_text = ", ".join(item.get("summary") or item.get("issue_key") or "unlabeled" for item in carryover)
        lines.append(f"- Open work sample: {carry_text}")
    return "\n".join(lines)


def _meeting_context_lines(section_data: dict) -> str:
    meetings = list(section_data.get("meeting_context") or [])[:4]
    if not meetings:
        return "(none)"
    lines = []
    for item in meetings:
        lines.append(
            f"- {_format_date(item.get('date', ''))} | {item.get('label', '')} | {item.get('detail', '')}"
        )
    return "\n".join(lines)


def _default_authored_lists(section_data: dict) -> dict:
    accomplished_src = section_data.get("accomplished") or []
    planned_src = section_data.get("planned") or []
    delivery_summary = section_data.get("delivery_summary") or {}
    delivered_features = int(delivery_summary.get("delivered_feature_count") or 0)
    delivered_bugs = int(delivery_summary.get("delivered_bug_count") or 0)
    feature_examples = list(delivery_summary.get("delivered_feature_examples") or [])[:2]
    bug_examples = list(delivery_summary.get("delivered_bug_examples") or [])[:2]
    completed_milestones = list((section_data.get("prior_delta") or {}).get("completed_milestones") or [])[:2]

    accomplished_bullets: list[str] = []
    if delivered_features or delivered_bugs:
        example_parts = [
            item.get("summary") or item.get("issue_key") or "unlabeled item"
            for item in feature_examples + bug_examples
        ]
        examples_text = f", including {', '.join(example_parts)}" if example_parts else ""
        accomplished_bullets.append(
            f"Closed {delivered_features} feature(s) and {delivered_bugs} bug fix(es) this period{examples_text}."
        )
    if completed_milestones:
        accomplished_bullets.append(
            f"Advanced milestone execution by closing {', '.join(completed_milestones)} since the last cycle."
        )
    if not accomplished_bullets:
        accomplished_bullets = [_summarize_activity(item, "past") for item in accomplished_src[:3]]

    planned_bullets: list[str] = []
    if planned_src:
        primary = planned_src[0]
        planned_bullets.append(
            f"Targeting {primary.get('label') or 'next milestone'} by {primary.get('date') or 'next period'}"
            .replace(str(primary.get('date') or 'next period'), _format_date(primary.get('date') or 'next period'))
            + (f"; owner {primary.get('activity_owner')}" if primary.get("activity_owner") else "")
            + "."
        )
        if len(planned_src) > 1:
            secondary = planned_src[1]
            planned_bullets.append(
                f"Also lining up {secondary.get('label') or 'follow-on work'} by {secondary.get('date') or 'next period'}"
                .replace(str(secondary.get('date') or 'next period'), _format_date(secondary.get('date') or 'next period'))
                + (f"; owner {secondary.get('activity_owner')}" if secondary.get("activity_owner") else "")
                + "."
            )

    return {
        "top_focus_areas": _default_top_focus_areas(section_data) or ["ipp_detail_insufficient"],
        "accomplished": (accomplished_bullets or ["ipp_detail_insufficient"]),
        "planned": (planned_bullets or [_summarize_activity(item, "future") for item in planned_src[:3]] or ["ipp_detail_insufficient"]),
    }


# ---------------------------------------------------------------------------
# Fallback constructors
# ---------------------------------------------------------------------------

def _section_fallback(section_data: dict) -> dict:
    """Return a fully-keyed fallback dict when AI is unavailable."""
    raids = section_data.get("raids") or []
    defaults = _default_authored_lists(section_data)
    raid_narratives = [
        {
            "issue_key": r.get("issue_key", ""),
            "summary": r.get("summary", ""),
            "priority": r.get("priority", ""),
            "assignee": r.get("assignee", ""),
            "narrative": "ipp_detail_insufficient",
        }
        for r in raids
    ]
    data_flags = list(section_data.get("data_flags") or [])

    # Apply red_rag gate flag (must apply in fallback too — section may still need human review)
    slipped = (section_data.get("prior_delta") or {}).get("slipped_milestones") or []
    track_rag = section_data.get("track_rag", "NS")
    if (slipped or track_rag == "R") and "red_rag_change" not in data_flags:
        data_flags.append("red_rag_change")

    return {
        "section_id": section_data.get("section_id", ""),
        "section_label": section_data.get("section_label", ""),
        "bottom_line": _section_bottom_line(section_data),
        "top_focus_areas": defaults["top_focus_areas"],
        "accomplished": defaults["accomplished"],
        "planned": defaults["planned"],
        "raid_narratives": raid_narratives,
        "track_rag": track_rag,
        "milestones": section_data.get("milestones", []),
        "raids": raids,
        "data_flags": data_flags,
        "completed_milestones": (section_data.get("prior_delta") or {}).get("completed_milestones", []),
        "slipped_milestones": slipped,
        "review_flags": {
            "bottom_line": "ipp_detail_insufficient",
            "top_focus_areas": "ipp_detail_insufficient",
            "accomplished": "ipp_detail_insufficient",
            "planned": "ipp_detail_insufficient",
            "raid_narratives": "ipp_detail_insufficient",
        },
        "authored": False,
    }


def _exec_summary_fallback() -> dict:
    """Return a fully-keyed fallback for exec summary when AI is unavailable."""
    return {
        "key_things_to_know": [],
        "program_narrative": "AI authoring unavailable. Review section data directly.",
        "key_takeaways": [],
        "gated_fields": ["exec_summary_needs_review"],
        "authored": False,
    }


def _exec_summary_from_sections(all_sections: list) -> dict:
    key_things = []
    takeaways = []
    for sec in all_sections[:5]:
        bottom_line = sec.get("bottom_line") or "ipp_detail_insufficient"
        focus = (sec.get("top_focus_areas") or ["ipp_detail_insufficient"])[0]
        key_things.append(
            {
                "section_id": sec.get("section_id", ""),
                "section_label": sec.get("section_label", ""),
                "status_chip": _rag_to_chip(sec.get("track_rag", "NS")),
                "where_we_stand": str(bottom_line)[:120],
                "areas_monitoring": str(focus)[:160],
            }
        )
        if bottom_line and bottom_line != "ipp_detail_insufficient":
            takeaways.append(bottom_line)

    return {
        "key_things_to_know": key_things,
        "program_narrative": "Summary generated from available sourced facts while AI authoring is unavailable.",
        "key_takeaways": takeaways[:3],
        "gated_fields": ["exec_summary_needs_review"],
        "authored": False,
    }


def _nl_scope_fallback(nl_text: str) -> dict:
    """Return empty-filter fallback for NL scope interpretation."""
    return {
        "fix_versions": [],
        "ipp_team_filter": [],
        "jira_components": [],
        "issue_types": [],
        "date_constraints": {},
        "interpretation_notes": "AI unavailable — filters not resolved.",
        "nl_description": nl_text,
    }


# ---------------------------------------------------------------------------
# author_section
# ---------------------------------------------------------------------------

def author_section(
    section_data: dict,
    prior_section_data: Optional[dict] = None,
    run_id: Optional[str] = None,
) -> dict:
    """Author narrative content for one section using Claude Haiku.

    Args:
        section_data:       dict returned by hr_data.gather_section_data()
        prior_section_data: authored content from previous cycle (for delta
                            framing), or None
        run_id:             optional pipeline run ID for cost telemetry

    Returns dict with:
        section_id, section_label, top_focus_areas, accomplished, planned,
        raid_narratives, track_rag, milestones, raids, data_flags, authored
    """
    section_id = section_data.get("section_id", "")
    section_label = section_data.get("section_label", "")
    milestones = section_data.get("milestones") or []
    track_rag = section_data.get("track_rag", "NS")
    raids = section_data.get("raids") or []
    accomplished = section_data.get("accomplished") or []
    planned = section_data.get("planned") or []
    prior_delta = section_data.get("prior_delta") or {}
    data_flags = list(section_data.get("data_flags") or [])
    authoring_cfg = _load_authoring_config()["llm"]
    attempts = 1 + int(authoring_cfg.get("retry_on_validation_fail", 1))

    # Derive report window from section_data (best-effort; may not be present)
    window_start = section_data.get("window_start", "")
    window_end = section_data.get("window_end", "")

    # -- Build user message --------------------------------------------------
    completed_list = prior_delta.get("completed_milestones") or []
    slipped_list = prior_delta.get("slipped_milestones") or []
    new_list = prior_delta.get("new_milestones") or []

    accomplished_lines = "\n".join(
        f"- [{a.get('source', '')}] {a.get('label', '')} ({a.get('date', '')})"
        for a in accomplished
    ) or "(none)"

    planned_lines = "\n".join(
        f"- [{p.get('source', '')}] {p.get('label', '')} (due: {p.get('date', '')})"
        for p in planned
    ) or "(none)"

    raid_lines = "\n".join(
        f"- [{r.get('priority', '')}] {r.get('issue_key', '')}: {r.get('summary', '')} "
        f"| Status: {r.get('status', '')} | Owner: {r.get('assignee', '')}"
        for r in raids
    ) or "(none)"
    delivery_lines = _delivery_summary_lines(section_data)
    meeting_lines = _meeting_context_lines(section_data)

    milestone_table = _build_milestone_table(milestones)
    intel = _build_intelligence_block(section_data.get("evidence_blocks") or {})

    user_msg = (
        f"Section: {section_label}\n"
        f"Report window: {window_start} to {window_end}\n\n"
        "Write for an executive business audience. This is a status update, not a decision memo or action register. "
        "Make the punchline obvious. Explain the so-what and the impact to delivery/readiness. Avoid directives, "
        "recommendations, and telling leaders or teams what they should do next. Avoid status-report mechanics, "
        "PMO jargon, boilerplate, and line-by-line field narration. Do not use phrases like 'tracking red', "
        "'top-ranked RAID item', 'gating dependency', or 'pipeline produced'. Ignore historical completed milestones unless "
        "they completed within this reporting window.\n\n"
        "For bottom_line and top_focus_areas, write in themes rather than tickets. Avoid issue keys there unless a single key is essential. "
        "Do not use more than one exact date in a focus bullet. Use human-readable dates like 'Aug 28', not ISO strings.\n\n"
        f"MILESTONES ({len(milestones)} in window, chronological):\n"
        f"{milestone_table}\n\n"
    )
    if intel:
        user_msg += f"{intel}\n\n"
    user_msg += (
        f"PRIOR PERIOD CHANGES:\n"
        f"- Completed since last cycle: {', '.join(completed_list) or 'none'}\n"
        f"- Slipped since last cycle: {', '.join(slipped_list) or 'none'}\n"
        f"- New this cycle: {', '.join(new_list) or 'none'}\n\n"
        f"ACCOMPLISHED THIS PERIOD (from IPP/JIRA/meeting notes):\n"
        f"{accomplished_lines}\n\n"
        f"PLANNED NEXT PERIOD:\n"
        f"{planned_lines}\n\n"
        f"DELIVERY MOMENTUM:\n"
        f"{delivery_lines}\n\n"
        f"MEETING CONTEXT (supporting signal, not activities):\n"
        f"{meeting_lines}\n\n"
        f"TOP RISKS/ISSUES:\n"
        f"{raid_lines}\n\n"
        "Requirements:\n"
        "- bottom_line: 1 sentence; state the section punchline and why it matters now.\n"
        "- top_focus_areas: 2-3 bullets; prioritize delivery, readiness, scope, and risk themes. Keep them observational, not prescriptive.\n"
        "- accomplished: 2-3 bullets; summarize milestone and feature/bug outcomes using metrics where possible.\n"
        "- planned: 2-3 bullets; near-term milestone and feature outcomes only, framed as expected upcoming movement rather than asks.\n"
        "- raid_narratives: concise impact/mitigation narratives; no boilerplate.\n\n"
        'Return JSON:\n'
        '{\n'
        '  "bottom_line": "one-sentence punchline",\n'
        '  "top_focus_areas": ["bullet 1", "bullet 2", "bullet 3"],\n'
        '  "accomplished": ["bullet 1", "bullet 2"],\n'
        '  "planned": ["bullet 1", "bullet 2"],\n'
        '  "raid_narratives": [\n'
        '    {"issue_key": "BDEV-XXX", "narrative": "..."}\n'
        '  ]\n'
        '}'
    )

    print(
        f"[{_SCRIPT_NAME}] authoring section: {section_id!r} "
        f"({len(milestones)} milestones, {len(raids)} RAIDs)",
        flush=True,
    )

    payload: Optional[dict] = None
    payload_issues: list[str] = []
    for attempt in range(attempts):
        retry_suffix = ""
        if attempt > 0:
            retry_suffix = (
                "\n\nRetry instructions: the prior draft was too mechanical, too action-oriented, or insufficiently executive. "
                "Do not use status-label phrasing like 'In-progress; owner X' or generic lines like "
                "'requires owner resolution'. Do not use directive language such as 'leadership should', "
                "'decision needed', or 'pressure-test'. Do not use PMO jargon like 'tracking red', "
                "'top-ranked RAID item', or 'gating dependency'. Lead with consequence, business impact, and current watchouts. "
                f"Prior issues: {', '.join(payload_issues) or 'n/a'}."
            )
        try:
            result = ai_call(
                task="health_report_section",
                messages=[{"role": "user", "content": user_msg + retry_suffix}],
                system=_SECTION_SYSTEM_PROMPT,
                run_id=run_id,
                max_tokens=int(authoring_cfg.get("max_tokens", 2400)),
                temperature=float(authoring_cfg.get("temperature", 0.3)),
            )
            raw = result.content
        except AIUnavailableError as exc:
            print(f"[{_SCRIPT_NAME}] AI unavailable for section {section_id!r}: {exc}", flush=True)
            return _section_fallback(section_data)

        payload = _parse_json_payload(raw)
        if payload is None:
            payload_issues = ["json_parse_failed"]
            continue
        payload_issues = _payload_language_issues(payload, track_rag)
        if not payload_issues or attempt == attempts - 1:
            break

    if payload is None:
        print(
            f"[{_SCRIPT_NAME}] WARNING: JSON parse failed for section {section_id!r}; "
            "using fallback",
            flush=True,
        )
        return _section_fallback(section_data)

    # -- Enrich raid_narratives with full raid metadata -----------------------
    raw_raid_narratives: list = payload.get("raid_narratives") or []
    narrative_map = {rn.get("issue_key", ""): rn.get("narrative", "") for rn in raw_raid_narratives}
    enriched_raid_narratives = []
    for r in raids:
        ik = r.get("issue_key", "")
        validation = _normalize_authored_text(
            narrative_map.get(ik, "ipp_detail_insufficient"),
            context={"track_rag": "R" if str(r.get("priority", "")).lower().startswith("critical") else track_rag},
        )
        enriched_raid_narratives.append({
            "issue_key": ik,
            "summary": r.get("summary", ""),
            "priority": r.get("priority", ""),
            "assignee": r.get("assignee", ""),
            "narrative": validation["normalized_text"],
        })
    # Include any narratives for keys not in the raid list (AI hallucination guard: skip)

    accomplished_bullets = [
        _normalize_authored_text(item, context={"track_rag": track_rag})["normalized_text"]
        for item in list(payload.get("accomplished") or [])
    ]
    planned_bullets = [
        _normalize_authored_text(item, context={"track_rag": track_rag})["normalized_text"]
        for item in list(payload.get("planned") or [])
    ]
    top_focus_areas = [
        _normalize_authored_text(item, context={"track_rag": track_rag})["normalized_text"]
        for item in list(payload.get("top_focus_areas") or [])
    ]
    defaults = _default_authored_lists(section_data)

    review_flags = {
        "bottom_line": "slipped" if slipped_list or track_rag in {"Y", "R"} else "net_new",
        "top_focus_areas": "slipped" if slipped_list else "net_new",
        "accomplished": "closed" if accomplished else "ipp_detail_insufficient",
        "planned": "slipped" if track_rag in {"Y", "R"} else ("carried" if prior_section_data else "net_new"),
        "raid_narratives": "net_new" if raids else "ipp_detail_insufficient",
    }

    # -- gated_fields: red_rag_change flag -----------------------------------
    if slipped_list or track_rag == "R":
        if "red_rag_change" not in data_flags:
            data_flags.append("red_rag_change")

    authored_out = {
        "section_id": section_id,
        "section_label": section_label,
        "bottom_line": _normalize_authored_text(
            payload.get("bottom_line") or _section_bottom_line(section_data),
            context={"track_rag": track_rag},
        )["normalized_text"],
        "top_focus_areas": top_focus_areas or defaults["top_focus_areas"],
        "accomplished": accomplished_bullets or defaults["accomplished"],
        "planned": planned_bullets or defaults["planned"],
        "raid_narratives": enriched_raid_narratives,
        "track_rag": track_rag,
        "milestones": milestones,
        "raids": raids,
        "data_flags": data_flags,
        "completed_milestones": section_data.get("prior_delta", {}).get("completed_milestones", []),
        "slipped_milestones": section_data.get("prior_delta", {}).get("slipped_milestones", []),
        "review_flags": review_flags,
        "authored": True,
    }

    print(f"[{_SCRIPT_NAME}] section {section_id!r} authored OK", flush=True)
    return authored_out


# ---------------------------------------------------------------------------
# author_exec_summary
# ---------------------------------------------------------------------------

def author_exec_summary(
    all_sections: list,
    run_id: Optional[str] = None,
) -> dict:
    """Author executive summary derived bottom-up from section authored content.

    Uses Claude Sonnet. Always flagged as needing human review.

    Args:
        all_sections: list of authored section dicts (from author_section())
        run_id:       optional pipeline run ID

    Returns dict with:
        key_things_to_know, program_narrative, key_takeaways,
        gated_fields, authored
    """
    if not all_sections:
        print(f"[{_SCRIPT_NAME}] exec summary: no sections provided; using fallback", flush=True)
        return _exec_summary_fallback()

    # -- Build user message --------------------------------------------------
    section_summaries = []
    for sec in all_sections:
        label = sec.get("section_label", "")
        track_rag = sec.get("track_rag", "NS")
        bottom_line = sec.get("bottom_line", "")
        top_focus = sec.get("top_focus_areas") or []
        focus_line = top_focus[0] if top_focus else "(none)"

        completed = sec.get("completed_milestones") or []
        slipped = sec.get("slipped_milestones") or []
        raids = sec.get("raids") or []
        top_raid_summary = raids[0].get("summary", "None") if raids else "None"

        section_summaries.append(
            f"## {label} (RAG: {track_rag})\n"
            f"Bottom line: {bottom_line or '(none)'}\n"
            f"Focus: {focus_line}\n"
            f"Completed: {', '.join(completed) if completed else 'none'}\n"
            f"Slipped: {', '.join(slipped) if slipped else 'none'}\n"
            f"Top RAID: {top_raid_summary}"
        )

    section_block = "\n\n".join(section_summaries)

    user_msg = (
        "SECTION SUMMARIES:\n"
        f"{section_block}\n\n"
        "Write for executives. This is a status update, not a decision memo. Lead with business impact, dependency to near-term gates, and the few watchouts that matter. Avoid directives, recommendations, and PMO jargon such as 'tracking red', 'top-ranked RAID item', or 'gating dependency'.\n\n"
        "Return JSON:\n"
        "{\n"
        '  "key_things_to_know": [\n'
        "    {\n"
        '      "section_id": "...",\n'
        '      "section_label": "...",\n'
        '      "status_chip": "On Track|At Risk|Impacted|On Hold",\n'
        '      "where_we_stand": "...",\n'
        '      "areas_monitoring": "..."\n'
        "    }\n"
        "  ],\n"
        '  "program_narrative": "paragraph1\\n\\nparagraph2",\n'
        '  "key_takeaways": ["bullet 1", "bullet 2"]\n'
        "}"
    )

    print(
        f"[{_SCRIPT_NAME}] authoring exec summary from {len(all_sections)} sections",
        flush=True,
    )

    authoring_cfg = _load_authoring_config()["llm"]
    try:
        result = ai_call(
            task="health_report_exec_summary",
            messages=[{"role": "user", "content": user_msg}],
            system=_EXEC_SUMMARY_SYSTEM_PROMPT,
            run_id=run_id,
            max_tokens=max(2200, int(authoring_cfg.get("max_tokens", 2400))),
            temperature=min(0.4, float(authoring_cfg.get("temperature", 0.3))),
        )
        raw = result.content
    except AIUnavailableError as exc:
        print(f"[{_SCRIPT_NAME}] AI unavailable for exec summary: {exc}", flush=True)
        return _exec_summary_from_sections(all_sections)

    # -- Parse JSON response --------------------------------------------------
    payload = _parse_json_payload(raw)
    if payload is None:
        print(
            f"[{_SCRIPT_NAME}] WARNING: JSON parse failed for exec summary; using fallback",
            flush=True,
        )
        return _exec_summary_from_sections(all_sections)

    # -- Enrich key_things_to_know with status_chip from track_rag if missing -
    raw_ktk = list(payload.get("key_things_to_know") or [])
    rag_map = {s.get("section_id", ""): s.get("track_rag", "NS") for s in all_sections}
    label_map = {s.get("section_id", ""): s.get("section_label", "") for s in all_sections}

    enriched_ktk = []
    for item in raw_ktk:
        sid = item.get("section_id", "")
        # If status_chip absent or empty, derive from track_rag
        chip = item.get("status_chip") or _rag_to_chip(rag_map.get(sid, "NS"))
        where_we_stand = _normalize_authored_text(item.get("where_we_stand", ""), context={"track_rag": rag_map.get(sid, "NS")})["normalized_text"]
        areas_monitoring = _normalize_authored_text(item.get("areas_monitoring", ""), context={"track_rag": rag_map.get(sid, "NS")})["normalized_text"]
        enriched_ktk.append({
            "section_id": sid,
            "section_label": item.get("section_label") or label_map.get(sid, ""),
            "status_chip": chip,
            "where_we_stand": where_we_stand,
            "areas_monitoring": areas_monitoring,
        })

    print(f"[{_SCRIPT_NAME}] exec summary authored OK", flush=True)

    return {
        "key_things_to_know": enriched_ktk,
        "program_narrative": _normalize_authored_text(payload.get("program_narrative", ""), context={})["normalized_text"],
        "key_takeaways": [
            _normalize_authored_text(item, context={})["normalized_text"]
            for item in list(payload.get("key_takeaways") or [])
        ],
        "gated_fields": ["exec_summary_needs_review"],
        "authored": True,
    }


# ---------------------------------------------------------------------------
# interpret_nl_scope
# ---------------------------------------------------------------------------

def interpret_nl_scope(
    nl_text: str,
    available_filters: dict,
    run_id: Optional[str] = None,
) -> dict:
    """Interpret a plain-English scope description into structured filter params.

    Uses Claude Haiku.

    Args:
        nl_text:           e.g. "all JIRA features with end date 1/1/27 for PMI"
        available_filters: dict with keys: fix_versions (list), teams (list),
                           issue_types (list)
        run_id:            optional

    Returns dict with:
        fix_versions, ipp_team_filter, jira_components, issue_types,
        date_constraints, interpretation_notes, nl_description
    """
    fix_versions = available_filters.get("fix_versions") or []
    teams = available_filters.get("teams") or []
    issue_types = available_filters.get("issue_types") or []

    user_msg = (
        f"Scope description: {nl_text}\n\n"
        "Available filter values:\n"
        f"- fix_versions: {fix_versions}\n"
        f"- teams: {teams}\n"
        f"- issue_types: {issue_types}\n\n"
        "Return JSON:\n"
        "{\n"
        '  "fix_versions": [...],\n'
        '  "ipp_team_filter": [...],\n'
        '  "jira_components": [...],\n'
        '  "issue_types": [...],\n'
        '  "date_constraints": {},\n'
        '  "interpretation_notes": "brief explanation"\n'
        "}"
    )

    print(f"[{_SCRIPT_NAME}] interpreting NL scope: {nl_text!r}", flush=True)

    try:
        result = ai_call(
            task="health_report_nl_interpret",
            messages=[{"role": "user", "content": user_msg}],
            system=_NL_SCOPE_SYSTEM_PROMPT,
            run_id=run_id,
        )
        raw = result.content
    except AIUnavailableError as exc:
        print(f"[{_SCRIPT_NAME}] AI unavailable for NL scope: {exc}", flush=True)
        return _nl_scope_fallback(nl_text)

    # -- Parse JSON response --------------------------------------------------
    payload = _parse_json_payload(raw)
    if payload is None:
        print(
            f"[{_SCRIPT_NAME}] WARNING: JSON parse failed for NL scope; using fallback",
            flush=True,
        )
        return _nl_scope_fallback(nl_text)

    print(f"[{_SCRIPT_NAME}] NL scope interpreted OK", flush=True)

    return {
        "fix_versions": list(payload.get("fix_versions") or []),
        "ipp_team_filter": list(payload.get("ipp_team_filter") or []),
        "jira_components": list(payload.get("jira_components") or []),
        "issue_types": list(payload.get("issue_types") or []),
        "date_constraints": dict(payload.get("date_constraints") or {}),
        "interpretation_notes": payload.get("interpretation_notes", ""),
        "nl_description": nl_text,
    }
