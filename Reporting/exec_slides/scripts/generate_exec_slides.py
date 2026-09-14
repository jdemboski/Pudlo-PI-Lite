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
    query_jira_features,
    query_ipp_completions,
    query_raid_themes,
    load_prior_week,
)
from slide_renderer_pptx import render_pptx
from slide_renderer_html import render_html

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026"]

# ── Single system prompt — reference examples anchor the style ────────────
# These examples are taken verbatim from approved reference slides.
# Opus pattern-matches to examples far more reliably than prohibition lists.
_SYSTEM = """You are writing the BIOS | Program Headlines weekly executive update slide for VP-level program leadership and senior stakeholders. They are not in the details day-to-day.

Return ONLY valid JSON — no preamble, no markdown fences:
{"slide_title": "BIOS | Program Headlines", "subheader": "...", "progress": [{"bold_lead": "...", "body": "..."}], "watch_areas": [{"bold_lead": "...", "body": "..."}], "focus_areas": [{"body": "..."}]}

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

FOCUS AREA EXAMPLES (near-term, what is happening and how):
• "Ongoing through Sept 17: close the NOAM COIL UAT gap and resolve key open defect categories before the bug-resolution phase begins."
• "Sept 5 Oracle fix: determines future deployment placement for the STP Approved Supplier List feature pulled from November Q4 scope."
• "Near term: formalize the PVFG change request and finalize the release-governance and SAS capacity-allocation model."

━━━ WHAT MAKES THESE EXAMPLES WORK ━━━

Progress bullets describe a specific event from this week — a decision confirmed, a root cause closed, a feature entering test, a scope change taken. They answer "what happened" and "why it matters now." They never describe what a release is designed to do.

Watch area bullets name the specific thing at risk — the capability, the workflow, the governance failure — and state what it blocks. They come from stakeholder language in meeting notes or from specific named defects and features. They never compare metrics.

Focus areas are near-term and action-oriented. They name the action, the timeline, and who owns it.

NOAM COIL is always all-caps. COIL is always all-caps.

━━━ RULES ━━━
1. Write only from facts present in the input. Do not invent.
2. Every Progress bullet must describe something that happened this week — not a standing condition.
3. Every Watch Area must name what is at risk and what it blocks.
4. No metric comparisons (reported vs verified, arrivals vs closures, etc.) anywhere in the slide.
5. Be concise — each bullet body is 1–2 sentences. Cut any word that doesn't add meaning.
6. Aim for 4–5 Progress bullets and 4 Watch Areas. Use all the JIRA events, IPP completions, and RAID themes in the input — do not leave significant events out.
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
    meetings = query_meeting_minutes(db, as_of)
    jira = query_jira_features(db, days, releases, mapping_cfg)
    ipp_completions = query_ipp_completions(db, days, releases)
    raid_themes = query_raid_themes(db)
    prior = load_prior_week(root)
    db.close()

    lines = [
        f"BIOS PROGRAM — WEEK OF {week_start.strftime('%b %d')}–{week_end.strftime('%b %d, %Y')}",
        "",
    ]

    # ── Synthesised program intelligence ──────────────────────────────────
    if intel:
        eb = intel.get("executive_brief", "")
        if eb:
            lines += ["PROGRAM INTELLIGENCE (existing synthesis — use as context):", eb[:2000], ""]

        ktk = intel.get("key_things_to_know") or []
        if ktk:
            lines.append("KEY FINDINGS:")
            for k in ktk[:6]:
                lines.append(f"  [{(k.get('severity') or '').upper()}] {k.get('conclusion', '')}")
                if k.get("business_stakes"):
                    lines.append(f"    Stakes: {k['business_stakes'][:200]}")
                if k.get("causal_explanation"):
                    lines.append(f"    Cause: {k['causal_explanation'][:150]}")
            lines.append("")

    # ── Meeting intelligence ───────────────────────────────────────────────
    substantive = [m for m in meetings if m.get("brief_text") and len(m["brief_text"]) > 100]
    if substantive:
        lines.append("MEETING INTELLIGENCE (stakeholder language — use directly where relevant):")
        for m in substantive[:6]:
            title = (m["session_title"] or "").encode("ascii", "replace").decode()
            lines.append(f"[{m['session_date']}] {title}")
            lines.append(m["brief_text"][:700])
            risks = m.get("risks", "")
            if risks and risks not in ("[]", "null", "") and len(risks) > 20:
                lines.append(f"Context: {risks[:300]}")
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
                lines.append(f"    DONE: {cr['summary']}")
    lines.append("")

    # ── IPP milestone completions this week (Progress fodder) ─────────────
    if ipp_completions:
        lines.append("IPP MILESTONES COMPLETED THIS WEEK (use as Progress bullet material):")
        for c in ipp_completions[:15]:
            team = f" [{c['team']}]" if c["team"] else ""
            milestone = f" — {c['milestone']}" if c["milestone"] else ""
            lines.append(f"  COMPLETE{team}: {c['activity']}{milestone} ({c['release']})")
        lines.append("")

    # ── RAID recurring themes (Watch Area context) ─────────────────────────
    if raid_themes:
        lines.append("RAID RECURRING THEMES (recurring risks and issues — surface where relevant to Watch Areas):")
        for t in raid_themes[:6]:
            lines.append(f"  Theme: {t['theme']} ({t['count']} open items)")
            for item in t["items"][:3]:
                pov = f" — {item['pov_text']}" if item["pov_text"] else ""
                lines.append(f"    [{item['issue_type']}] {item['summary'][:100]}{pov}")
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


def _generate_slide(context: str, week_start: str, week_end: str, themes: str = "") -> dict:
    """Single Opus call with extended thinking — reference examples in system prompt anchor style."""
    themes_block = ""
    if themes:
        themes_block = (
            f"\n\nEDITORIAL GUIDANCE FROM PROGRAM LEADERSHIP:\n"
            f"{themes}\n"
            f"Weight the narrative toward these themes where the data supports them. "
            f"Do not fabricate facts to fit the themes — only surface what is in the data below.\n"
        )
    user_msg = (
        f"Week: {week_start} to {week_end}\n"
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
            max_tokens=8000,
        )
        raw = result.content.strip()
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start != -1 and end > start:
            raw = raw[start:end]
        try:
            data = json.loads(raw)
            data["slide_title"] = "BIOS | Program Headlines"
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

    print(f"[exec_slides] Building context for week ending {as_of.isoformat()}...", flush=True)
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
        slide = _generate_slide(context, week_start, week_end, themes=args.themes)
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
