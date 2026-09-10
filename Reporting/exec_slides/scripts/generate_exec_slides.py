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

NEAR_TERM_RELEASES = ["November 2026", "Q4 Nov 2026"]
_SINGLE_SLIDE_MODE = True  # Only generate Program Headlines; no per-release breakouts

# ── Release display names (IPP release → slide title suffix) ──────────────
_RELEASE_SLIDE_NAMES = {
    "November 2026": "NOAM Coil",
    "Q4 Nov 2026": "Nov Q4",
}

# ── Pass 1 system prompt ───────────────────────────────────────────────────
_PASS1_SYSTEM = """You are a senior program delivery analyst preparing an internal briefing for an executive communications writer. This note is never shown to stakeholders.

The brief you receive has two distinct sections you must treat differently:

STANDING STATE (Platform Headline, Executive Brief, Key Findings, Feature Highlights, Momentum):
This is the program's synthesised intelligence — the current state as of the last full pipeline run. It is NOT "this week's news." Treat it as context and background. Do not report it as if it just happened.

WEEKLY DELTA (sections labelled "THIS WEEK" — JIRA Features, Defect Status, Qualification, Scope Churn):
This IS what happened during the reporting week. This is the primary source for Progress bullets.

YOUR JOB:
Extract what specifically changed, moved, resolved, or deteriorated THIS WEEK, and frame it as a weekly delivery narrative. The output must pass this test for every claim:

  "Could this sentence have been written last week? Could it be written unchanged next week?"
  If yes — it describes a standing condition. It belongs in context, not in the brief.

WHAT BELONGS IN PROGRESS (this week's events):
- A feature that moved from one status to another this week (e.g., "moved from analysis into active UAT")
- A milestone that cleared or slipped this week
- A decision made or confirmed this week by leadership
- A defect cluster that opened, closed, or shifted concentration this week
- A scope or sequencing decision taken this week to protect a date

WHAT DOES NOT BELONG IN PROGRESS:
- Describing what a release is designed to deliver ("the release carries X capability") — that is scope documentation
- Reporting on conditions that have been true for weeks ("defect backlog is high") — that is standing state
- Percentage completions as the substance ("delivery is at 51%") — that is a hygiene metric

WHAT BELONGS IN WATCH AREAS:
- Specific risks that crystallised or escalated this week — name the capability, workflow, or feature affected
- Governance or process concerns flagged by stakeholders this week
- Defect patterns that are atypical, concentrated in a specific workflow, or actively blocking a milestone
- Features at risk of not entering testing before the UAT exit window — name them

WHAT DOES NOT BELONG IN WATCH AREAS:
- Percentage gap metrics ("reported vs verified gap")
- Standing conditions that haven't changed ("defect backlog remains elevated")
- Re-stating what was already in Progress

PRIOR WEEK CONTINUITY:
If prior week slide JSON is provided, explicitly track what was flagged as a Watch Area or Focus Area: did it resolve (→ Progress), progress (→ updated narrative), or remain open (→ carry forward with this week's update)?

STRUCTURE — two sections:
## Headlines Layer
(Cross-program events, decisions, and risks from this week — not scope descriptions)

## [Release Name] Layer
(Per-release: what moved this week, what's newly at risk, what decisions were made)

Tag each claim: [DATA] quantified signal, [MEETING] stakeholder-reported, [INFERRED] reasonable conclusion.
Length: 800–1400 words."""

# ── Pass 2 system prompt ───────────────────────────────────────────────────
_PASS2_SYSTEM = """You are writing a weekly executive update for VP-level program leadership. They are not in the details — they need to know what changed this week, what's on fire, and what happens next.

OUTPUT: Return ONLY valid JSON. No preamble, no markdown, no explanation.
{"slide_title": "...", "subheader": "...", "progress": [{"bold_lead": "...", "body": "..."}], "watch_areas": [{"bold_lead": "...", "body": "..."}], "focus_areas": [{"body": "..."}]}

LANGUAGE RULES — non-negotiable:
- Business language only. No JIRA IDs, no field names, no system terminology.
- Never begin a bullet body with the word "The". Lead with the subject directly.
  BAD: "The release is behind pace..." GOOD: "November is behind pace..."
- COIL is always written in ALL CAPS: COIL. NOAM COIL (both words capitalized). Never "Coil" or "coil". Examples: "NOAM COIL UAT", "COIL batch manufacturing", "COIL orgs", "COIL shipping documents", "NOAM COIL go-live".
- When naming a type of work item, always say what it is — "defects remain open", "features have not entered test", "change requests are pending". Never write "items remain open".
- No data metric comparisons as the substance of a bullet. "Reported completion is 26 points ahead of verified" is internal tracking — do not write it. State business consequence instead.
- NEVER write a bullet about "change requests reached implemented status" or "cross-release change cluster cleared" without naming WHAT specific capabilities or decisions those changes represent. If the brief does not name the specific changes, do not write this bullet at all.
- NEVER write a bullet whose body could have been written identically last week or next week — it must describe something that specifically happened this week.

---

SUBHEADER — one sentence that captures the single most important program development this week:
[What is the headline state] + [what trajectory or event drove it] + [what is at stake or what was decided]
Example: "NOAM Coil UAT is behind pace at 60% entering week three, and leadership has made it the top organizational priority with cross-program resources redirected to close the gap."
NOT: "November release is convergent with a 26-point gap narrowing."

---

PROGRESS — what happened THIS WEEK that moved the program forward.

THE TEST: Before writing any bullet, ask: "Could this sentence have been written last week with no changes? Could it be written next week unchanged?" If yes — it is describing a standing condition, not this week's progress. Delete it and find what actually changed.

PROHIBITED PATTERNS — never write these:
✗ "The release delivers [capability] — [scope description]..." — this describes what the release is supposed to do, not what happened this week
✗ "The release carries [features]..." — scope statement, not an event
✗ "[Release] is in UAT with X features..." — standing state
✗ "[Metric] remains elevated..." — no movement
✗ "[Number] features are in [phase]..." — standing state unless it changed this week

REQUIRED PATTERNS — write things like these:
✓ "[Specific capability] cleared its final validation gate this week, unblocking [downstream action]"
✓ "[Feature X] moved from analysis into active testing — the last open item from prior week's watch list"
✓ "Leadership confirmed the go-live schedule with [specific dates], anchoring the program against a hard cutover window"
✓ "Root cause on [specific defect] confirmed and closed — the formula conversion defect moved to Mitigate with guardrails underway"
✓ "Scope decision taken to protect November: [capability] phased to [vehicle], reducing cutover risk"

FORMAT:
- bold_lead: ≤6 words, Title Case, action-oriented (e.g., "Shipping Feature Into Test", "Go-Live Date Confirmed", "Root Cause Closed")
- body: 1–2 sentences describing the specific event + why it matters to the program right now
- 2–4 bullets. Fewer strong specific bullets beat more vague ones.

---

WATCH AREAS — what's on fire or newly threatening this week.

PROHIBITED PATTERNS:
✗ ANY variant of "readiness signal diverging/overstating/misleading" — this is an internal data-quality observation. NEVER surface it. If there is a genuine readiness concern, name the specific governance failure or decision risk instead (e.g., "leadership is being asked to approve exit on criteria that have not been met").
✗ "Reported readiness overstates verified" — forbidden. Same rule.
✗ "Headline signal flipped" / "signal reclassified" — forbidden. Same rule.
✗ "[Metric] remains elevated" — standing condition, not a watch area
✗ "[Metric] outpacing [metric]" — metric comparison, not a watch area
✗ "Trajectory is steady, not escalating" — explicitly not a watch area
✗ Restating anything that appears in Progress
✗ Beginning body with "The"
✗ Writing "items remain open" without naming what type and what they block

REQUIRED for every watch area:
1. Name the specific thing at risk (capability, workflow, feature name, or governance concern)
2. State the consequence if not resolved — what milestone does it jeopardize? Who is blocked? What cannot ship?
3. Give executives enough context to understand what kind of problem it is — is this a defect cluster, an untested feature, a governance gap, a stakeholder concern?

For defect clusters specifically, always explain what the defect is blocking or preventing, not just that it exists.
BAD: "Coil device security defects persist alongside label printing in manufacturing execution."
GOOD: "iSafe device security defects on NOAM Coil manufacturing stations remain unresolved, blocking production login validation for Coil operations ahead of go-live."

For at-risk features, state explicitly whether they are defects being worked, features not yet in test, or change requests pending decision.
BAD: "High-severity items remain open in the Redwood pricing engine."
GOOD: "Two Redwood pricing defects — pricing precedence in matrix adjustments and business-unit-driven site selection — remain unresolved in SIT, blocking clean pricing validation before the November exit gate."

Examples:
✓ "Three features (net-weight editing, Astroshapes label mapping, Baycoat lot-fill) remain in backlog or analysis with the UAT exit window open — none can ship without entering test before the gate closes"
✓ "P1 defects were downgraded to P2 without required stakeholder alignment, leaving the reclassification rationale unresolved and the governance gap live"
✓ "Business stakeholders are not yet comfortable declaring readiness, citing device security and label-printing defects as blocking validation sign-off in manufacturing workflows"

FORMAT:
- bold_lead: ≤6 words, Title Case
- body: 1–2 sentences — name the specific risk, state the consequence if unresolved

---

FOCUS AREAS — 2–3 bullets on what is happening in the near term and how.
- Time-bound where possible ("through [date]", "ahead of [milestone]")
- State the delivery action and who owns it, not just what needs to happen
- No process hygiene items"""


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
    """Call Opus Pass 2 with extended thinking for one slide."""
    elaboration = (
        " Go deeper than the Headlines slide: name specific capabilities and features, "
        "break down defect categories by affected workflow, attribute by workstream."
        if is_deep_dive else ""
    )
    user_msg = (
        f"Using the analyst brief below, generate the slide JSON for: {slide_title}\n"
        f"Draw primarily from the '{layer_hint}' section of the brief.{elaboration}\n"
        f"Week: {week_start} to {week_end}\n\n"
        f"Before writing any bullet, check it against every PROHIBITED PATTERN in the system prompt. "
        f"Rewrite it if it matches any prohibition.\n\n"
        f"ANALYST BRIEF:\n{brief}"
    )
    for attempt in range(2):
        result = ai_call(
            task="exec_slide_synthesis_json",
            messages=[{"role": "user", "content": user_msg}],
            system=_PASS2_SYSTEM,
            # Extended thinking (Claude 4.x adaptive mode): Opus reasons before committing
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            max_tokens=8000,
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
    # Send the pre-formatted text brief, not a raw JSON blob
    print("[exec_slides] Running Pass 1 (deck-level analyst brief)...", flush=True)
    print(f"[exec_slides] Brief input size: {len(bundle['brief']):,} chars", flush=True)
    try:
        pass1_result = ai_call(
            task="exec_slide_synthesis_brief",
            messages=[{"role": "user", "content": bundle["brief"]}],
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

    for rel in ([] if _SINGLE_SLIDE_MODE else NEAR_TERM_RELEASES):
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
    from datetime import datetime as _dt
    run_tag = _dt.now().strftime("%Y-%m-%d_%H%M")
    pptx_path = out_dir / f"bios_exec_update_{run_tag}.pptx"
    html_path = out_dir / f"bios_exec_update_{run_tag}.html"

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
