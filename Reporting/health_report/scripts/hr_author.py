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
import sys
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

# ---------------------------------------------------------------------------
# System prompts
# ---------------------------------------------------------------------------

_SECTION_SYSTEM_PROMPT = """\
You are authoring a section of an executive Program Health Report. Write for a senior leadership audience — direct, evidence-based, no filler.

PROSE RULES (enforced strictly):
- Lead with outcome, not activity. State the result and its business effect first; mechanics second.
- Show movement. Every bullet implies a delta vs. last period — completed, advanced, slipped, newly raised.
- One idea per bullet. No compound bullets. Max ~2 lines each.
- Quantify. Prefer "3 of 5 test cycles complete" over "testing progressing well."
- Active voice. Named owner for anything requiring action.
- Accomplished bullets: past tense — "Completed...", "Closed...", "Achieved..."
- Planned bullets: forward-committed — "Will finalize...", "Targeting [date]..."

RAID TONE BY SEVERITY:
- Critical/Red: Direct. "[Impact]. Requires [decision] by [date] to hold [milestone]." No softening.
- High/Yellow: Measured. "On watch; mitigation underway, [owner] tracking to [date]."

BANNED FILLERS (never use): "progressing well", "various", "some", "ongoing efforts", "as needed", "etc."

OUTPUT FORMAT: Return valid JSON only. No prose outside the JSON.

IF SOURCE DATA IS THIN: For any field where data is insufficient to make a specific, verifiable claim, output the string "ipp_detail_insufficient" instead of a bullet."""

_EXEC_SUMMARY_SYSTEM_PROMPT = (
    "You are authoring an executive summary for a program health report. "
    "Derive all content bottom-up from the section data provided. "
    "Never invent facts. Return valid JSON."
)

_NL_SCOPE_SYSTEM_PROMPT = (
    "You translate a plain-English scope description for a program health report section "
    "into structured filter parameters. Return valid JSON only. "
    "Only use values from the available_filters provided."
)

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


# ---------------------------------------------------------------------------
# Fallback constructors
# ---------------------------------------------------------------------------

def _section_fallback(section_data: dict) -> dict:
    """Return a fully-keyed fallback dict when AI is unavailable."""
    raids = section_data.get("raids") or []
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
        "top_focus_areas": [],
        "accomplished": [],
        "planned": [],
        "raid_narratives": raid_narratives,
        "track_rag": track_rag,
        "milestones": section_data.get("milestones", []),
        "raids": raids,
        "data_flags": data_flags,
        "completed_milestones": (section_data.get("prior_delta") or {}).get("completed_milestones", []),
        "slipped_milestones": slipped,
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

    # Derive report window from section_data (best-effort; may not be present)
    window_start = section_data.get("window_start", "")
    window_end = section_data.get("window_end", "")

    # -- Build user message --------------------------------------------------
    milestone_lines = "\n".join(
        f"- {m.get('label', '')} | Status: {m.get('ipp_status', '')} "
        f"| RAG: {m.get('rag_flag', '')} | Due: {m.get('planned_end', '')}"
        for m in milestones
    ) or "(none)"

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

    user_msg = (
        f"Section: {section_label}\n"
        f"Report window: {window_start} to {window_end}\n\n"
        f"MILESTONES ({len(milestones)} total, track RAG: {track_rag}):\n"
        f"{milestone_lines}\n\n"
        f"PRIOR PERIOD CHANGES:\n"
        f"- Completed since last cycle: {', '.join(completed_list) or 'none'}\n"
        f"- Slipped since last cycle: {', '.join(slipped_list) or 'none'}\n"
        f"- New this cycle: {', '.join(new_list) or 'none'}\n\n"
        f"ACCOMPLISHED THIS PERIOD (from IPP/JIRA/meeting notes):\n"
        f"{accomplished_lines}\n\n"
        f"PLANNED NEXT PERIOD:\n"
        f"{planned_lines}\n\n"
        f"TOP RISKS/ISSUES:\n"
        f"{raid_lines}\n\n"
        'Return JSON:\n'
        '{\n'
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

    try:
        result = ai_call(
            task="health_report_section",
            messages=[{"role": "user", "content": user_msg}],
            system=_SECTION_SYSTEM_PROMPT,
            run_id=run_id,
        )
        raw = result.content
    except AIUnavailableError as exc:
        print(f"[{_SCRIPT_NAME}] AI unavailable for section {section_id!r}: {exc}", flush=True)
        return _section_fallback(section_data)

    # -- Parse JSON response --------------------------------------------------
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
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
        enriched_raid_narratives.append({
            "issue_key": ik,
            "summary": r.get("summary", ""),
            "priority": r.get("priority", ""),
            "assignee": r.get("assignee", ""),
            "narrative": narrative_map.get(ik, "ipp_detail_insufficient"),
        })
    # Include any narratives for keys not in the raid list (AI hallucination guard: skip)

    # -- gated_fields: red_rag_change flag -----------------------------------
    if slipped_list or track_rag == "R":
        if "red_rag_change" not in data_flags:
            data_flags.append("red_rag_change")

    authored_out = {
        "section_id": section_id,
        "section_label": section_label,
        "top_focus_areas": list(payload.get("top_focus_areas") or []),
        "accomplished": list(payload.get("accomplished") or []),
        "planned": list(payload.get("planned") or []),
        "raid_narratives": enriched_raid_narratives,
        "track_rag": track_rag,
        "milestones": milestones,
        "raids": raids,
        "data_flags": data_flags,
        "completed_milestones": section_data.get("prior_delta", {}).get("completed_milestones", []),
        "slipped_milestones": section_data.get("prior_delta", {}).get("slipped_milestones", []),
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
        top_focus = sec.get("top_focus_areas") or []
        focus_line = top_focus[0] if top_focus else "(none)"

        completed = sec.get("completed_milestones") or []
        slipped = sec.get("slipped_milestones") or []
        raids = sec.get("raids") or []
        top_raid_summary = raids[0].get("summary", "None") if raids else "None"

        section_summaries.append(
            f"## {label} (RAG: {track_rag})\n"
            f"Focus: {focus_line}\n"
            f"Completed: {', '.join(completed) if completed else 'none'}\n"
            f"Slipped: {', '.join(slipped) if slipped else 'none'}\n"
            f"Top RAID: {top_raid_summary}"
        )

    section_block = "\n\n".join(section_summaries)

    user_msg = (
        "SECTION SUMMARIES:\n"
        f"{section_block}\n\n"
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

    try:
        result = ai_call(
            task="health_report_exec_summary",
            messages=[{"role": "user", "content": user_msg}],
            system=_EXEC_SUMMARY_SYSTEM_PROMPT,
            run_id=run_id,
        )
        raw = result.content
    except AIUnavailableError as exc:
        print(f"[{_SCRIPT_NAME}] AI unavailable for exec summary: {exc}", flush=True)
        return _exec_summary_fallback()

    # -- Parse JSON response --------------------------------------------------
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        print(
            f"[{_SCRIPT_NAME}] WARNING: JSON parse failed for exec summary; using fallback",
            flush=True,
        )
        return _exec_summary_fallback()

    # -- Enrich key_things_to_know with status_chip from track_rag if missing -
    raw_ktk = list(payload.get("key_things_to_know") or [])
    rag_map = {s.get("section_id", ""): s.get("track_rag", "NS") for s in all_sections}
    label_map = {s.get("section_id", ""): s.get("section_label", "") for s in all_sections}

    enriched_ktk = []
    for item in raw_ktk:
        sid = item.get("section_id", "")
        # If status_chip absent or empty, derive from track_rag
        chip = item.get("status_chip") or _rag_to_chip(rag_map.get(sid, "NS"))
        enriched_ktk.append({
            "section_id": sid,
            "section_label": item.get("section_label") or label_map.get(sid, ""),
            "status_chip": chip,
            "where_we_stand": item.get("where_we_stand", ""),
            "areas_monitoring": item.get("areas_monitoring", ""),
        })

    print(f"[{_SCRIPT_NAME}] exec summary authored OK", flush=True)

    return {
        "key_things_to_know": enriched_ktk,
        "program_narrative": payload.get("program_narrative", ""),
        "key_takeaways": list(payload.get("key_takeaways") or []),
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
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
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
