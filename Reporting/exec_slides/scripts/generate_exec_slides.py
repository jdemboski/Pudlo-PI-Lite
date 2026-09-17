"""
Weekly executive slide generator — single-pass Opus approach.
Reference slide examples anchor the style; Opus authors from clean context.

Usage:
  python generate_exec_slides.py [--root <Reporting/>] [--as-of YYYY-MM-DD] [--force] [--dry-run]
"""
import argparse, json, os, sqlite3, sys
from datetime import date
from pathlib import Path

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_SLIDES_DIR = os.path.dirname(_SCRIPTS_DIR)
_ROOT_DIR = os.path.dirname(_EXEC_SLIDES_DIR)
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from shared_lib import open_db
from ai_client import call as ai_call, AIUnavailableError
from _biz_days import biz_days
from release_normalizer import load_release_mapping_config
from assemble_slide_context import (
    query_meeting_minutes,
    annotate_meetings_with_jira,
    query_jira_features,
    query_cr_feature_impact,
    query_ipp_completions,
    query_defects,
    query_raid_themes,
    load_prior_week,
)
from rationalization_engine import rationalize, format_for_context
from slide_renderer_pptx import render_pptx
from slide_renderer_html import render_html

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026"]

# ── Single system prompt — reference examples anchor the style ────────────
# These examples are taken verbatim from approved reference slides.
# Opus pattern-matches to examples far more reliably than prohibition lists.
_SYSTEM = """You are writing the BIOS | Program Headlines weekly executive update slide for VP-level program leadership and senior stakeholders. They are not in the details day-to-day.

Return ONLY valid JSON — no preamble, no markdown fences:
{"slide_title": "BIOS | Program Headlines", "subheader": "...", "progress": [{"bold_lead": "...", "body": "...", "sources": ["..."]}], "watch_areas": [{"bold_lead": "...", "body": "...", "sources": ["..."]}], "focus_areas": [{"body": "...", "sources": ["..."]}]}

━━━ WRITE IN THIS EXACT STYLE ━━━

These are real approved examples. Match their voice, specificity, and structure exactly.

PROGRESS EXAMPLES (what happened this week that moved the program forward):
• bold_lead: "Go-Live Schedule Finalized"
  body: "NOAM COIL go-live schedule confirmed with blackout Oct 30–Nov 2, soft go-live Nov 3, and full operations Nov 4–5, though UAT progress must close a real gap before that date holds."

• bold_lead: "Q4 SIT Scope Trimmed"
  body: "November Q4 SIT execution underway with scope trimmed from 190 to 163 features and OTI achieving SIT entry ahead of schedule."

• bold_lead: "Cross-Contamination Root Cause Closed"
  body: "UAT cross-contamination root cause confirmed and closed, with the Coil Formula Conversion defect moved to Mitigate status and guardrails underway."

• bold_lead: "Kankakee Site Visit Confirmed"
  body: "Site visit planned for Kankakee Sept 8 for UAT end-to-end — team will execute several scenarios to showcase the COIL solution with Kankakee customer service and operations teams."

• bold_lead: "Supplier List Removed From Q4"
  body: "Approved Supplier List removed from November Q4 SIT scope after the Oracle-delivered fix timing confirmed it cannot land in-window — a change request has been drafted and future deployment placement is under review."

WATCH AREA EXAMPLES (what is on fire or newly threatening):
• bold_lead: "NOAM COIL UAT Behind Pace"
  body: "NOAM COIL UAT at 60% entering week three — the team should already be closing and moving into bug resolution, and the release will not proceed without adequate UAT coverage."

• bold_lead: "Business Readiness Not Declared"
  body: "Business stakeholders are not yet comfortable declaring readiness, citing device, printer, performance, and data defect categories across manufacturing and labeling workflows as unresolved."

• bold_lead: "Defect Governance Gap"
  body: "P1 defects were downgraded to P2 without required stakeholder alignment — the reclassification happened outside governance and the rationale remains unresolved."

• bold_lead: "Label Features Without Test Cycle"
  body: "Astroshapes/Steel Dynamics label field mapping and Baycoat lot-fill mapping remain in backlog with the UAT exit window open — neither can ship validated in November without entering test before the gate closes."

• bold_lead: "Q1 FY27 Scheduling Risk"
  body: "February 2027 Q1 carries a scheduling risk from holiday-period and Hypercare overlap, with a UAT start shift from Dec 28 to Jan 4 under review."

FOCUS AREA EXAMPLES (the week AHEAD — what must happen next week and who owns it):
• "Week of Sept 22: drive November P1/P2 defect closure to UAT exit criteria before the go/no-go gate — Oracle-dependent items carried as known risk."
• "Week of Sept 22: Q4 SIT body must clear Redwood UX and OM/OTM features before the SIT exit window closes — confirm capacity with the SIT lead Monday."
• "Week of Sept 22: submit the Q1 UAT date-shift change request for approval and align stakeholders on the revised end-user training timeline."

━━━ WHAT MAKES THESE EXAMPLES WORK ━━━

Progress bullets open with the VERDICT or the EVENT — never "The." Compare:
  WRONG: "The November UAT execution milestone was marked complete with most P1 defects closed..."
  RIGHT: "November UAT Execution Milestone Closed — most P1 defects cleared, but 16 open P1/P2 items including four late-breaking COIL manufacturing and logistics defects stand between the team and a clean UAT exit."
The right version opens with the event name as the bold_lead, states the achievement and the remaining risk in one breath, names the defect categories so the reader knows what kind of problem this is.

Watch area bullets name what is at risk and what it blocks — not a JIRA status recap. Compare:
  WRONG: "Label printer readiness (BDEV-64531) remains In Progress and formula conversion data quality (BDEV-65509) is in Mitigate, while..."
  RIGHT: "NOAM COIL Cutover Readiness Gaps: Label printers at Kankakee are not validated and formula conversion data quality remains unresolved — both must clear before go-live, and neither has a confirmed completion date."
The right version states the business consequence (cutover blocked), not the JIRA field values.

Focus areas are crisp action statements with a named owner and a deadline. Compare:
  WRONG: "Focus on resolving open items across multiple workstreams."
  RIGHT: "Week of Sept 22: [named person] to confirm [specific decision] before the Sept 24 go/no-go gate."

NOAM COIL is always all-caps. COIL is always all-caps.

━━━ RULES ━━━
1. Write only from facts present in the input. Do not invent.
2. Every Progress bullet must describe something that happened this week — not a standing condition.
3. Every Watch Area must name what is at risk and what it blocks — never restate JIRA field values.
4. NEVER mention IPP completion percentage, JIRA completion percentage, or any comparison between them. These are internal data-quality signals. Treat them as if they do not exist.
5. Be concise — each bullet body is 1–2 sentences. Cut any word that doesn't add meaning.
6. NEVER open any bullet body with the word "The." Open with a name, a number, a verdict, or an action word. "The" as a sentence opener is prohibited throughout.
7. NEVER use "not X — it is Y" framing anywhere on the slide.
8. TOPIC EXCLUSIVITY — if a topic appears in Progress, it cannot appear in Watch Areas. Pick the section where it belongs and place it there once. The November UAT defect load is a Watch Area; if UAT milestones also appear in Progress, they must acknowledge the defect risk inline rather than presenting a clean win.
9. SO WHAT IS MANDATORY — every bullet body must state the business consequence or gate being affected. "16 open P1/P2 defects" is a fact. "16 open P1/P2 defects stand between the team and UAT exit" is the so-what. Always include the consequence.
10. NAME WHAT IS AT RISK — for scope changes, state the release and business process affected. For defects, state the capability or workflow at risk. For RAID items, state what delivery event they block — not the JIRA status.
11. RAID FRAMING — when surfacing a RAID item as a Watch Area, lead with the business risk name, state the consequence, then reference the JIRA key as supporting evidence. Never lead with the JIRA key or the status field.
12. THIS WEEK'S MEETING INTELLIGENCE is your primary source — drive bullets from stakeholder language in those sessions first, then supplement with JIRA events and RAID items.
13. COHERENCE — if an IPP milestone is marked complete but meeting intelligence signals active work remains, the Progress bullet must state the remaining risk inline. Do not present a clean win when the data says otherwise.
14. RECENCY — if this-week meeting sessions contradict prior-week signals, the this-week session wins.
15. RATIONALIZED CROSS-SOURCE SIGNALS at the top of the context are pre-verified facts where meeting intelligence, JIRA, and IPP data have been cross-referenced. They are more reliable than individual raw signals below them. Assign them directly to the section their [→ tag] specifies. A PROGRESS_WITH_QUALIFIER signal goes in Progress but the body must include the qualifying condition inline.
16. SOURCE CITATIONS — for every bullet in progress, watch_areas, and focus_areas, populate the `sources` array with 1–3 strings that identify what drove the bullet. Use these exact formats:
    - Meeting sessions:  "Meeting: YYYY-MM-DD [Session Title]"
    - JIRA items:        "JIRA: BDEV-NNNNN ([status])"
    - RAID items:        "RAID: BDEV-NNNNN ([status])"
    - IPP milestones:    "IPP: [milestone name] ([release])"
    - Rationalized:      "RATIONALIZED: [signal_type] [key if any]"
    Use the context labels exactly as they appear above — do not paraphrase. If a bullet draws from multiple sources, list all of them. A bullet with an empty sources array is not acceptable.
17. FOCUS AREAS must name: the action, the named owner or team, and the deadline within the week of Sept 21–25. Vague focus areas ("resolve open items") are not acceptable.
"""


# ── Context assembly ──────────────────────────────────────────────────────

def _load_intelligence(root: Path) -> dict:
    p = root / "exec_report" / "outputs" / "payloads" / "intelligence_latest.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (json.JSONDecodeError, OSError):
        return {}


_FV_MAP = {
    "2026.Nov": "November 2026", "2026.Q4.Nov": "Q4 November 2026",
    "2026.Oct": "October 2026", "2026.Aug": "August 2026",
    "2026.Q3.Aug": "Q3 August 2026", "2027.Q1.Feb": "Q1 February 2027",
    "2027.Feb": "February 2027",
}


def _clean(text: str) -> str:
    """Normalize casing and fix version names before sending to Opus."""
    import re
    for fv, human in _FV_MAP.items():
        text = text.replace(fv, human)
    # Normalize all NOAM Coil variants → NOAM COIL
    text = re.sub(r'\bNOAM\s+[Cc]oil\b', 'NOAM COIL', text)
    text = re.sub(r'\bNoam\s+[Cc]oil\b', 'NOAM COIL', text)
    # Normalize coil/Coil → COIL when followed by known program nouns or location codes
    _coil_contexts = r'(orgs|batch|batch manufacturing|UAT|Sample Website|operations|manufacturing|shipping|GAR|BG|KNK|GLA|subinventory|label|formula)'
    text = re.sub(rf'\b[Cc]oil\s+{_coil_contexts}\b',
                  lambda m: 'COIL ' + m.group(1), text, flags=re.IGNORECASE)
    # Also catch Coil before slash-joined site codes: Coil GAR/BG/KNK
    text = re.sub(r'\b[Cc]oil\b(?=\s+[A-Z]{2,})', 'COIL', text)
    return text


# Phrases that indicate IPP vs JIRA gap / qualification content.
# Any KTK item or executive_brief sentence containing these is stripped before
# reaching Opus — the prompt rule alone is insufficient because Opus reads the
# framing from context and re-surfaces it as a "delivery risk."
_IPP_JIRA_SIGNALS = (
    "ipp", "jira completion", "jira done", "jira%", "ipp%",
    "completion pct", "completion_pct", "delta_pct", "jira_done",
    "ipp_completion", "gap between reported", "reported and verified",
    "ipp ahead", "ipp_ahead", "significant_gap", "significant gap",
    "no_ipp_data", "no ipp data", "completion rate",
)


def _strip_ipp_jira(text: str) -> str:
    """Remove sentences containing IPP vs JIRA gap language from a text block."""
    import re
    sentences = re.split(r'(?<=[.!?])\s+', text)
    clean = [s for s in sentences if not any(sig in s.lower() for sig in _IPP_JIRA_SIGNALS)]
    return " ".join(clean).strip()


def _ktk_has_ipp_jira(item: dict) -> bool:
    """Return True if a KTK item contains IPP vs JIRA gap content."""
    fields = (
        item.get("conclusion", "") + " " +
        item.get("body", "") + " " +
        item.get("business_stakes", "") + " " +
        item.get("causal_explanation", "") + " " +
        item.get("title", "")
    ).lower()
    return any(sig in fields for sig in _IPP_JIRA_SIGNALS)


def _build_context(
    root: Path, as_of: date, releases: list[str], week_start: date, week_end: date
) -> str:
    """Assemble focused context: synthesised intelligence + meetings + named JIRA events."""
    db_path = str(root / "shared" / "db" / "reporting.db")
    db = open_db(db_path)
    db.row_factory = sqlite3.Row

    days = biz_days(as_of, 5)
    mapping_cfg = load_release_mapping_config(str(root))
    intel = _load_intelligence(root)
    meetings = annotate_meetings_with_jira(
        query_meeting_minutes(db, as_of), db
    )
    jira = query_jira_features(db, days, releases, mapping_cfg)
    cr_impacts = query_cr_feature_impact(db, days, releases, mapping_cfg)
    ipp_completions = query_ipp_completions(db, days, releases)
    defects = query_defects(db, days, releases, mapping_cfg)
    raid_themes = query_raid_themes(db)
    prior = load_prior_week(root, as_of=as_of)

    # Run cross-source rationalization BEFORE building context lines
    rationalized = rationalize(db, meetings, ipp_completions, releases)
    db.close()

    lines = [
        f"BIOS PROGRAM — WEEK OF {week_start.strftime('%b %d')}–{week_end.strftime('%b %d, %Y')}",
        "",
    ]

    rationalized_block = format_for_context(rationalized)
    if rationalized_block:
        lines.append(rationalized_block)

    # ── Synthesised program intelligence ──────────────────────────────────
    if intel:
        eb = intel.get("executive_brief", "")
        if eb:
            eb_clean = _strip_ipp_jira(eb)
            if eb_clean:
                lines += ["PROGRAM INTELLIGENCE (existing synthesis — use as context):", eb_clean[:2000], ""]

        ktk = intel.get("key_things_to_know") or []
        # Strip any KTK item that frames IPP vs JIRA gap as a finding — those
        # are operational signals for dashboards, not executive slide material.
        ktk_clean = [k for k in ktk if not _ktk_has_ipp_jira(k)]
        if ktk_clean:
            lines.append("KEY FINDINGS:")
            for k in ktk_clean[:6]:
                lines.append(f"  [{(k.get('severity') or '').upper()}] {k.get('conclusion', '')}")
                if k.get("business_stakes"):
                    lines.append(f"    Stakes: {k['business_stakes'][:200]}")
                if k.get("causal_explanation"):
                    lines.append(f"    Cause: {k['causal_explanation'][:150]}")
            lines.append("")

    # ── Meeting intelligence ───────────────────────────────────────────────
    # Sessions from the current week are PRIMARY sources — weight them first.
    # Opus must reason about recency: this-week sessions supersede prior-week signals.
    substantive = [m for m in meetings if m.get("brief_text") and len(m["brief_text"]) > 100]
    this_week_dates = {d.isoformat() for d in days}
    this_week_sessions = [m for m in substantive if m.get("session_date", "") in this_week_dates]
    prior_sessions = [m for m in substantive if m.get("session_date", "") not in this_week_dates]

    if substantive:
        if this_week_sessions:
            lines.append(f"THIS WEEK'S MEETING INTELLIGENCE ({week_start.strftime('%b %d')}–{week_end.strftime('%b %d')}) — PRIMARY SOURCE. Use these to drive Progress and Watch bullets. Reason about sequence: later sessions may update or supersede earlier ones.")
            for m in this_week_sessions:
                title = (m["session_title"] or "").encode("ascii", "replace").decode()
                lines.append(f"[{m['session_date']} — THIS WEEK] {title}")
                lines.append(m["brief_text"][:1200])
                decisions = m.get("decisions", "")
                if decisions and decisions not in ("[]", "null", "") and len(decisions) > 10:
                    lines.append(f"Decisions: {decisions[:400]}")
                risks = m.get("risks", "")
                if risks and risks not in ("[]", "null", "") and len(risks) > 20:
                    lines.append(f"Risks/Open items: {risks[:400]}")
                if m.get("jira_annotations"):
                    lines.append(m["jira_annotations"])
                lines.append("")

        if prior_sessions:
            lines.append("PRIOR MEETING CONTEXT (background — superseded by this-week sessions on any overlapping topic):")
            for m in prior_sessions[:4]:
                title = (m["session_title"] or "").encode("ascii", "replace").decode()
                lines.append(f"[{m['session_date']}] {title}")
                lines.append(m["brief_text"][:600])
                risks = m.get("risks", "")
                if risks and risks not in ("[]", "null", "") and len(risks) > 20:
                    lines.append(f"Context: {risks[:200]}")
                if m.get("jira_annotations"):
                    lines.append(m["jira_annotations"])
                lines.append("")

    # ── Named JIRA events this week ────────────────────────────────────────
    lines.append("JIRA EVENTS THIS WEEK (name these specifically in bullets):")
    for jf in jira:
        rel = jf["release"]
        at_risk = jf.get("at_risk_features") or []
        completed_crs = jf.get("completed_change_requests") or []
        if at_risk:
            lines.append(f"  {rel} — features at risk (high priority, updated this week, not done):")
            for f in at_risk[:10]:
                lines.append(f"    [{f['status']}] {f['summary']}")
        if completed_crs:
            lines.append(f"  {rel} — change requests implemented this week:")
            for cr in completed_crs[:8]:
                impact = next((c for c in cr_impacts if c["cr_key"] == cr["key"]), None)
                impact_str = ""
                if impact and impact["feature_count"] > 0:
                    impact_str = (
                        f" [{impact['feature_count']} features in release scope; "
                        f"{impact['in_flight_count']} still in-flight]"
                    )
                lines.append(f"    DONE: {cr['summary']}{impact_str}")
    lines.append("")

    # ── IPP milestone completions this week (Progress fodder) ─────────────
    if ipp_completions:
        lines.append("IPP MILESTONES COMPLETED THIS WEEK (use as Progress bullet material):")
        for c in ipp_completions[:15]:
            team = f" [{c['team']}]" if c["team"] else ""
            milestone = f" — {c['milestone']}" if c["milestone"] else ""
            lines.append(f"  COMPLETE{team}: {c['activity']}{milestone} ({c['release']})")
        lines.append("")

    # ── Open P1/P2 defects — named, with late-breaking flag ───────────────
    # Gives Opus actual defect names and categories so bullets say WHAT is broken
    # not just a count. Late-breaking = opened this week (≥ window_start).
    if defects:
        window_start_str = min(days).isoformat()
        lines.append("OPEN P1/P2 DEFECTS BY RELEASE (name defect categories in Watch Area bullets — do not write generic counts):")
        for d in defects:
            rel = d["release"]
            open_crit = d.get("open_critical_count", 0)
            if not open_crit:
                continue
            closed = d.get("closed_this_week", 0)
            lines.append(f"  {rel}: {open_crit} open P1/P2 defects | {closed} closed this week")
            summaries = d.get("sample_summaries") or []
            if summaries:
                lines.append(f"  Named defects (use these to describe WHAT is broken):")
                for s in summaries[:8]:
                    lines.append(f"    - {s[:100]}")
        lines.append("")

    # ── RAID items — P1 Critical open, with description for business risk ──
    if raid_themes:
        lines.append("CRITICAL OPEN RAID ITEMS (P1 Critical — lead Watch Area bullets with business risk, reference key as evidence):")
        window_start = min(days).isoformat()
        for t in raid_themes[:1]:
            for item in t["items"]:
                key = item.get("issue_key", "")
                itype = item.get("issue_type", "")
                summary = item.get("summary", "")[:90]
                status = item.get("status", "")
                description = item.get("description", "")
                updated = item.get("updated_at", "")
                emerging = " [UPDATED THIS WEEK]" if updated >= window_start else ""
                lines.append(f"  {key} [{itype}]{emerging}: {summary} (status: {status})")
                if description:
                    lines.append(f"    Business context: {description[:250]}")
        lines.append("")

    # ── Signal drift — releases that changed signal this week ─────────────
    # These are emerging delivery risk signals — always surface if present
    if intel:
        drift = intel.get("signal_drift") or []
        if drift:
            lines.append("DELIVERY SIGNAL CHANGES THIS WEEK (emerging risks — always surface in Watch Areas):")
            for d in drift[:4]:
                rel = d.get("release", "")
                frm = d.get("from_signal", "")
                to = d.get("to_signal", "")
                chg = d.get("change_pts", "")
                severity = d.get("severity", "")
                lines.append(f"  [{severity}] {rel}: {frm} → {to} ({chg:+.1f} pts)" if isinstance(chg, (int, float)) else f"  [{severity}] {rel}: {frm} → {to}")
            lines.append("")

    # ── Prior week for open-loop continuity ────────────────────────────────
    if prior:
        lines.append("PRIOR WEEK FOCUS AREAS (close any loops that resolved or persist):")
        for slide in (prior.get("slides") or [])[:1]:
            for fa in (slide.get("focus_areas") or [])[:3]:
                lines.append(f"  Was: {fa.get('body', '')[:150]}")
            for wa in (slide.get("watch_areas") or [])[:3]:
                lines.append(f"  Watch was: {wa.get('bold_lead', '')}: {wa.get('body', '')[:120]}")
        lines.append("")

    return _clean("\n".join(lines))


# ── Helper functions ──────────────────────────────────────────────────────

def _is_friday(d: date) -> bool:
    return d.weekday() == 4


def _pipeline_is_ready(db: sqlite3.Connection, as_of: date) -> bool:
    try:
        row = db.execute("SELECT MAX(run_date) as latest FROM qualification_history").fetchone()
        return bool(row and row[0] == as_of.isoformat())
    except sqlite3.OperationalError:
        return False


def _apply_overrides(slides: list, overrides: dict) -> list:
    import copy
    result = copy.deepcopy(slides)
    for slide in result:
        title = slide.get("slide_title", "")
        ov = overrides.get("slides", {}).get(title, {})
        if not ov:
            continue
        if "subheader" in ov:
            slide["subheader"] = ov["subheader"]
        for section in ("progress", "watch_areas", "focus_areas"):
            if section in ov:
                for idx_str, bullet_ov in ov[section].items():
                    idx = int(idx_str)
                    if idx < len(slide.get(section, [])):
                        slide[section][idx].update(bullet_ov)
    return result


def _save_prior_week(root: Path, slides: list) -> None:
    out = root / "exec_slides" / "outputs" / "prior_week_slide.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"slides": slides}, indent=2), encoding="utf-8")


def _load_overrides(root: Path) -> dict:
    p = root / "exec_slides" / "exec_slide_overrides.json"
    if not p.exists():
        return {"slides": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"slides": {}}


def _generate_slide(
    context: str, week_start: str, week_end: str,
    themes: str = "", present_date: str = "", next_week_start: str = "", next_week_end: str = ""
) -> dict:
    """Single Opus call with extended thinking — reference examples in system prompt anchor style."""
    themes_block = ""
    if themes:
        themes_block = (
            f"\n\nEDITORIAL GUIDANCE FROM PROGRAM LEADERSHIP:\n"
            f"{themes}\n"
            f"Weight the narrative toward these themes where the data supports them. "
            f"Do not fabricate facts to fit the themes — only surface what is in the data below.\n"
        )
    presentation_note = ""
    if present_date and next_week_start and next_week_end:
        presentation_note = (
            f"\nPRESENTATION DATE: {present_date}. This slide is being presented tomorrow.\n"
            f"FOCUS AREAS SCOPE: Write focus areas for the week of {next_week_start} to {next_week_end}. "
            f"Do not write 'this week', 'later this week', 'by Wednesday', or any reference to the current week. "
            f"Focus areas must be action items for the UPCOMING week.\n"
        )
    user_msg = (
        f"Week reported: {week_start} to {week_end}\n"
        f"{presentation_note}"
        f"{themes_block}\n"
        f"Write the BIOS | Program Headlines slide from the facts below.\n"
        f"Use the stakeholder language from meeting notes directly where it is stronger than paraphrase.\n"
        f"Do not write anything not supported by the facts below.\n\n"
        f"{context}"
    )
    for attempt in range(2):
        result = ai_call(
            task="exec_slide_synthesis_json",
            messages=[{"role": "user", "content": user_msg}],
            system=_SYSTEM,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
        )
        raw = result.content.strip()
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start != -1 and end > start:
            raw = raw[start:end]
        try:
            data = json.loads(raw)
            data["slide_title"] = "BIOS | Program Headlines"
            # Ensure sources field exists on all bullets (Opus may omit on edge cases)
            for section in ("progress", "watch_areas", "focus_areas"):
                for bullet in data.get(section, []):
                    if "sources" not in bullet:
                        bullet["sources"] = []
            return data
        except json.JSONDecodeError as exc:
            if attempt == 0:
                print(f"[exec_slides] JSON parse failed ({exc}), retrying...", flush=True)
                continue
            raise RuntimeError(f"Slide generation returned invalid JSON after retry: {exc}")


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Generate weekly executive slide")
    parser.add_argument("--root", default=None)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--themes", default="", help="Editorial themes to emphasise in the narrative")
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(_ROOT_DIR).resolve()
    as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()

    if not _is_friday(as_of) and not args.force:
        print(f"[exec_slides] Not Friday. Skipping. Use --force to override.", flush=True)
        return 0

    db_path = str(root / "shared" / "db" / "reporting.db")
    db = open_db(db_path)
    db.row_factory = sqlite3.Row
    if not _pipeline_is_ready(db, as_of) and not args.force:
        try:
            latest = db.execute("SELECT MAX(run_date) as d FROM qualification_history").fetchone()["d"]
        except Exception:
            latest = "unknown"
        print(f"[exec_slides] Data stale (last run: {latest}). Use --force to override.", flush=True)
        db.close()
        return 1
    db.close()

    days = biz_days(as_of, 5)
    week_start = min(days).isoformat()
    week_end = max(days).isoformat()

    # Presentation date is the next business day after as_of.
    # Focus areas are scoped to the calendar week that begins after the presentation date.
    from datetime import timedelta
    def _next_biz_day(d: date) -> date:
        nxt = d + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt
    present_date = _next_biz_day(as_of)
    # Next week = Mon–Fri of the calendar week following present_date
    days_until_monday = (7 - present_date.weekday()) % 7 or 7
    next_monday = present_date + timedelta(days=days_until_monday)
    next_week_start = next_monday.isoformat()
    next_week_end = (next_monday + timedelta(days=4)).isoformat()

    print(f"[exec_slides] Building context for week ending {as_of.isoformat()}...", flush=True)
    print(f"[exec_slides] Presentation date: {present_date.isoformat()} | Focus week: {next_week_start} – {next_week_end}", flush=True)
    try:
        context = _build_context(root, as_of, NEAR_TERM_RELEASES, min(days), max(days))
    except Exception as exc:
        print(f"[exec_slides] Context assembly failed: {exc}", flush=True)
        return 1

    print(f"[exec_slides] Context size: {len(context):,} chars", flush=True)

    if args.dry_run:
        print("[exec_slides] Dry run — context assembled. Skipping AI and render.", flush=True)
        print(context[:1000])
        return 0

    if args.themes:
        print(f"[exec_slides] Editorial themes: {args.themes[:120]}", flush=True)
    print("[exec_slides] Generating slide (Opus, extended thinking)...", flush=True)
    try:
        slide = _generate_slide(
            context, week_start, week_end, themes=args.themes,
            present_date=present_date.isoformat(),
            next_week_start=next_week_start,
            next_week_end=next_week_end,
        )
    except (AIUnavailableError, RuntimeError) as exc:
        print(f"[exec_slides] Generation failed: {exc}", flush=True)
        return 1

    # Normalise casing in output text (same rules as context builder)
    slide = json.loads(_clean(json.dumps(slide)))
    slide = _apply_overrides([slide], _load_overrides(root))[0]
    _save_prior_week(root, [slide])

    from datetime import datetime as _dt
    run_tag = _dt.now().strftime("%Y-%m-%d_%H%M")
    out_dir = root / "exec_slides" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    pptx_path = out_dir / f"bios_exec_update_{run_tag}.pptx"
    html_path = out_dir / f"bios_exec_update_{run_tag}.html"

    print(f"[exec_slides] Rendering PPTX -> {pptx_path.name}", flush=True)
    render_pptx([slide], week_start, week_end, pptx_path)

    print(f"[exec_slides] Rendering HTML -> {html_path.name}", flush=True)
    render_html([slide], week_start, week_end, html_path)

    print(f"[exec_slides] Done.\n  PPTX: {pptx_path}\n  HTML: {html_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
