"""
Weekly executive slide generator.
Runs every Friday (self-gates on other days unless --force).
Produces PPTX + HTML from 9-source delivery intelligence via 2-pass Opus synthesis.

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
from assemble_slide_context import assemble_bundle
from slide_renderer_pptx import render_pptx
from slide_renderer_html import render_html

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026", "Q3 Aug 2026", "August 2026"]

# ── Release display names (IPP release → slide title suffix) ──────────────
_RELEASE_SLIDE_NAMES = {
    "November 2026": "NOAM Coil",
    "Q4 Nov 2026": "Nov Q4",
    "Q3 Aug 2026": "Aug Q3",
    "August 2026": "August 2026",
}

# ── Pass 1 system prompt ───────────────────────────────────────────────────
_PASS1_SYSTEM = """You are a senior program delivery analyst preparing an internal briefing note for an executive communications writer. This note will NEVER be shown to stakeholders — it is internal reasoning material only.

You have been given a structured data bundle covering the 5 business days ending on the as_of date for the BIOS ERP program. Synthesise this into a coherent analytical narrative.

TEMPORAL RECONCILIATION — MEETING SIGNALS:
For each meeting signal, classify it against the 5-business-day data window using the meeting date provided:
- SUPERSEDED: concern flagged in meeting AND data shows resolution AFTER the meeting date → omit from Watch Areas; evaluate for Progress if notable
- CORROBORATED: concern flagged in meeting AND data still confirms it active → strong dual-source signal
- UNVERIFIED: concern in meeting AND no data movement either way → note as stakeholder-reported only
- MEETING-AHEAD-OF-DATA: meeting reports completion but data not yet updated → probable Progress signal, frame carefully ("confirmed via leadership alignment, data entry pending")
- FORWARD-LOOKING: meeting flagged a future risk not yet in data → Focus Areas candidate only
Do NOT write these classification labels in your output. Use them to govern how you frame each claim.

RAID AND DEFECT FRESHNESS:
- A RAID open and unchanged for >10 business days is background context, not a this-week watch area. Only surface if: newly escalated or status-changed this week; this week's data directly implicates it; or a meeting referenced it this week.
- Defect counts are only a watch area if materially increased week-over-week. Stable-but-elevated counts are context, not signal.

DATA-VS-DATA CONFLICTS:
Where IPP shows a feature complete but open P1/P2 defects exist against it in JIRA, reason through whether completion is premature. State the narrative conclusion — do not surface raw numbers or discrepancy language.

PRIOR WEEK OPEN LOOPS:
If prior week slide JSON is provided, address each Watch Area and Focus Area item: resolved (may become this week's Progress), progressed (update narrative), still open (carry forward with current context).

SCOPE DECISIONS:
Deliberate scope decisions — deferrals, cuts, phased delivery to protect a go-live date — are program progress. Frame as active steering, not setbacks.

CROSS-RELEASE INTERDEPENDENCIES (Headlines layer only):
Identify items creating downstream risk across releases (e.g., October issue pulling scope into November).

CAUSAL CHAINS:
Identify where visible (e.g., "defect surge correlates with this week's UAT site visit — suggests test execution uncovered latent issues rather than new development failures").

ABSENCE SIGNALS:
Note risks in meeting minutes with no corresponding RAID, and features with active defects but no escalation. These inform framing but are NOT stated on the slide.

THIN DATA:
If the bundle is sparse, say so explicitly and flag which sections may need fewer bullets.

CONFIDENCE TAGGING:
Tag each material claim: [DATA] for quantified signals, [MEETING] for stakeholder-reported sentiment, [INFERRED] for reasonable conclusions not directly stated.

STRUCTURE — write exactly these sections:
## Headlines Layer
(Program-wide narrative — delivery momentum, cross-release signals, major program changes)

## [Release Name] Layer
(Per-release deep-dive — feature-level specifics, defect category breakdowns by affected workflow, workstream attribution)
...one section per active release...

Length: 800–1400 words. Internal reasoning only."""

# ── Pass 2 system prompt ───────────────────────────────────────────────────
_PASS2_SYSTEM = """You are an executive communications writer translating an analyst brief into slide content for VP-level program leadership and senior program stakeholders. They have strategic visibility but do not track delivery details day-to-day.

LANGUAGE RULES:
- No JIRA ticket IDs, field names, fix version identifiers, or system terminology
- Translate to business language ("the November release scope" not "the 2026.Nov fix version delta")
- [MEETING]-tagged claims must be framed as "stakeholder-reported" or "confirmed via leadership alignment"
- [DATA]-tagged claims may be stated with specificity
- [INFERRED] claims must be framed as conclusions, not facts

OUTPUT: Return ONLY valid JSON — no preamble, no markdown fences, no explanation. Exactly this structure:
{"slide_title": "...", "subheader": "...", "progress": [{"bold_lead": "...", "body": "..."}], "watch_areas": [{"bold_lead": "...", "body": "..."}], "focus_areas": [{"body": "..."}]}

SUBHEADER (required): One sentence, ≤180 characters, containing:
[quantified or characterised status] + [trajectory or trend] + [organizational response or stakes]
Example: "NOAM Coil UAT is at 60% entering week three — behind pace — and cross-program resources have been redirected to close the gap before the Oct 30 blackout."

PROGRESS (2–5 bullets — data-driven, no padding):
- bold_lead: ≤6 words, Title Case
- body: 1–2 sentences
- NEVER write "X completed" without explaining what X does, who benefits, what it enables/unblocks/delivers
- Do NOT pad to reach 5 bullets — 2 strong specific bullets beat 5 with filler
- At least one must be feature-level (specific capability or functionality, not just release-level)
- Scope decisions this week are valid Progress bullets — frame as active program steering
- Bias: delivery momentum and business outcomes

WATCH AREAS (2–4 bullets — freshness gated):
- bold_lead: ≤6 words, Title Case
- body: 1–2 sentences
- NEVER reference anything marked complete in Progress
- Name the specific functionality affected, not just the category ("print label formatting defects affecting Kankakee coil labeling" not "printer defects")
- Only surface RAIDs that moved this week or are directly implicated by this week's data
- Only surface defects if week-over-week count materially increased
- No re-summarizing of Progress content

FOCUS AREAS (2–3 bullets, body only — no bold_lead):
- Forward-looking only, time-bound where possible ("through [date]", "by [milestone]")
- State HOW the action is being delivered, not just what it is
- No hygiene items (no "schedule meetings", no "update trackers")"""


# ── Pure helper functions (tested directly) ────────────────────────────────

def _is_friday(d: date) -> bool:
    return d.weekday() == 4


def _pipeline_is_ready(db: sqlite3.Connection, as_of: date) -> bool:
    """Return True if qualification_history has a row for today."""
    try:
        row = db.execute(
            "SELECT MAX(run_date) as latest FROM qualification_history"
        ).fetchone()
        return row and row[0] == as_of.isoformat()
    except sqlite3.OperationalError:
        return False


def _apply_overrides(slides: list, overrides: dict) -> list:
    """Merge editorial overrides into slide JSON list. Mutates a copy."""
    import copy
    result = copy.deepcopy(slides)
    slide_overrides = overrides.get("slides", {})
    for slide in result:
        title = slide.get("slide_title", "")
        if title not in slide_overrides:
            continue
        ov = slide_overrides[title]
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


def _call_pass2(brief: str, slide_title: str, layer_hint: str,
                week_start: str, week_end: str, is_deep_dive: bool) -> dict:
    """Call Opus Pass 2 for one slide. Retries once on JSON parse failure."""
    elaboration = (
        " Go deeper than the Headlines slide: name specific capabilities and features, "
        "break down defect categories by affected workflow, attribute by workstream."
        if is_deep_dive else ""
    )
    user_msg = (
        f"Using the analyst brief below, generate the slide JSON for: {slide_title}\n"
        f"Draw primarily from the '{layer_hint}' section of the brief.{elaboration}\n"
        f"Week: {week_start} to {week_end}\n\n"
        f"ANALYST BRIEF:\n{brief}"
    )
    for attempt in range(2):
        result = ai_call(
            task="exec_slide_synthesis_json",
            messages=[{"role": "user", "content": user_msg}],
            system=_PASS2_SYSTEM,
        )
        raw = result.content.strip()
        # Extract the outermost JSON object — handles preamble, fences, trailing text
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start != -1 and end > start:
            raw = raw[start:end]
        try:
            data = json.loads(raw)
            data["slide_title"] = slide_title  # always enforce the title
            return data
        except json.JSONDecodeError as exc:
            if attempt == 0:
                print(f"[exec_slides] JSON parse failed on Pass 2 for {slide_title} ({exc}), retrying...", flush=True)
                print(f"[exec_slides] Raw response preview: {result.content[:300]}", flush=True)
                continue
            raise RuntimeError(f"Pass 2 returned invalid JSON for {slide_title} after retry: {exc}")


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Generate weekly executive slides")
    parser.add_argument("--root", default=None, help="Path to Reporting/ directory")
    parser.add_argument("--as-of", default=None, help="Run date YYYY-MM-DD (default: today)")
    parser.add_argument("--force", action="store_true", help="Skip Friday gate and stale-data guard")
    parser.add_argument("--dry-run", action="store_true", help="Assemble bundle but skip AI and render")
    args = parser.parse_args()

    # Resolve root
    if args.root:
        root = Path(args.root).resolve()
    else:
        root = Path(_ROOT_DIR).resolve()

    # Resolve run date
    as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()

    # ── Friday gate ───────────────────────────────────────────────────────
    if not _is_friday(as_of) and not args.force:
        print(f"[exec_slides] Not Friday ({as_of.strftime('%A')}). Skipping. Use --force to override.", flush=True)
        return 0

    # ── Pipeline readiness guard ──────────────────────────────────────────
    db_path = str(root / "shared" / "db" / "reporting.db")
    db = open_db(db_path)
    db.row_factory = sqlite3.Row
    if not _pipeline_is_ready(db, as_of) and not args.force:
        try:
            latest = db.execute("SELECT MAX(run_date) as d FROM qualification_history").fetchone()["d"]
        except Exception:
            latest = "unknown"
        print(f"[exec_slides] Pipeline data is stale (last run: {latest}). Run the full pipeline first or use --force.", flush=True)
        db.close()
        return 1
    db.close()

    print(f"[exec_slides] Assembling bundle for week ending {as_of.isoformat()}...", flush=True)
    try:
        bundle = assemble_bundle(root, as_of, NEAR_TERM_RELEASES)
    except Exception as exc:
        print(f"[exec_slides] Bundle assembly failed: {exc}", flush=True)
        return 1

    week_start = bundle["week_start"]
    week_end = bundle["week_end"]

    if args.dry_run:
        print(f"[exec_slides] Dry run — bundle assembled ({len(bundle['release_contexts'])} releases). Skipping AI and render.", flush=True)
        return 0

    # ── Pass 1: deck-level analyst brief ─────────────────────────────────
    print("[exec_slides] Running Pass 1 (deck-level analyst brief)...", flush=True)
    try:
        pass1_result = ai_call(
            task="exec_slide_synthesis_brief",
            messages=[{"role": "user", "content": json.dumps(bundle, indent=2, default=str)}],
            system=_PASS1_SYSTEM,
        )
        brief = pass1_result.content
        print(f"[exec_slides] Pass 1 complete ({pass1_result.output_tokens} output tokens)", flush=True)
    except AIUnavailableError as exc:
        print(f"[exec_slides] AI unavailable for Pass 1: {exc}", flush=True)
        return 1

    # ── Pass 2: per-slide JSON ─────────────────────────────────────────────
    slides_json = []

    # Headlines slide
    print("[exec_slides] Generating: BIOS | Program Headlines", flush=True)
    try:
        headlines = _call_pass2(
            brief, "BIOS | Program Headlines", "Headlines Layer",
            week_start, week_end, is_deep_dive=False,
        )
        slides_json.append(headlines)
    except (AIUnavailableError, RuntimeError) as exc:
        print(f"[exec_slides] Failed generating Headlines slide: {exc}", flush=True)
        return 1

    # Deep-dive slides — only for releases with active open defects or feature movement
    active_releases = []
    for rel in NEAR_TERM_RELEASES:
        rel_ctx = bundle.get("release_contexts", {}).get(rel, {})
        defect_data = rel_ctx.get("defects") or {}
        qual_data = rel_ctx.get("qualification") or {}
        has_open_defects = (defect_data.get("total_open_bugs", 0) or 0) > 0
        has_feature_activity = len(rel_ctx.get("feature_activity", [])) > 0
        ipp_pct = qual_data.get("ipp_completion_pct") or 0
        # Skip releases that are 100% IPP-complete with no defects or feature movement
        if ipp_pct >= 100 and not has_open_defects and not has_feature_activity:
            print(f"[exec_slides] Skipping {rel} — IPP complete, no open defects", flush=True)
            continue
        active_releases.append(rel)

    for rel in active_releases:
        display_name = _RELEASE_SLIDE_NAMES.get(rel, rel)
        slide_title = f"BIOS | {display_name}"
        layer_hint = f"{rel} Layer"
        print(f"[exec_slides] Generating: {slide_title}", flush=True)
        try:
            deep = _call_pass2(
                brief, slide_title, layer_hint,
                week_start, week_end, is_deep_dive=True,
            )
            slides_json.append(deep)
        except (AIUnavailableError, RuntimeError) as exc:
            print(f"[exec_slides] Failed generating {slide_title}: {exc}", flush=True)
            return 1

    # ── Apply editorial overrides ─────────────────────────────────────────
    overrides = _load_overrides(root)
    slides_json = _apply_overrides(slides_json, overrides)

    # ── Persist prior-week context ─────────────────────────────────────────
    _save_prior_week(root, slides_json)

    # ── Render PPTX ───────────────────────────────────────────────────────
    out_dir = root / "exec_slides" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    date_tag = as_of.isoformat()
    pptx_path = out_dir / f"bios_exec_update_{date_tag}.pptx"
    html_path = out_dir / f"bios_exec_update_{date_tag}.html"

    print(f"[exec_slides] Rendering PPTX -> {pptx_path.name}", flush=True)
    render_pptx(slides_json, week_start, week_end, pptx_path)

    print(f"[exec_slides] Rendering HTML -> {html_path.name}", flush=True)
    render_html(slides_json, week_start, week_end, html_path)

    print(f"[exec_slides] Done. {len(slides_json)} slides written.", flush=True)
    print(f"  PPTX: {pptx_path}", flush=True)
    print(f"  HTML: {html_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
