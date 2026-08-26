"""insights.py — On-demand Claude insight generator for PI Enablement Lite.

Answers a single focused question about release health by:
  1. Loading the relevant consumer CSVs and compacting them to a minimal table
  2. Calling Claude Haiku with a structured prompt
  3. Returning a bullet list (3–5 bullets, specific and actionable)
  4. Caching results by data fingerprint — re-calling Claude only when the
     underlying data changes

Design constraints (BACKLOG B2)
--------------------------------
- One specific question per call
- Minimum data sent — summary rows only, never row-level milestone detail
- Output capped to a bullet list, never prose paragraphs
- Uses Claude Haiku (low cost) via the ai_models.json ``release_insights`` task
- Opt-in / on-demand only — never wired into the automatic pipeline
- Results are cached; use --force to bypass the cache

CLI
---
    python insights.py --root <Reporting/> --list
    python insights.py --root <Reporting/> --question gap_summary
    python insights.py --root <Reporting/> --question gap_summary --dry-run
    python insights.py --root <Reporting/> --question gap_summary --force
    python insights.py --root <Reporting/> --question "custom free-form question"
"""

from __future__ import annotations

import argparse
import csv
import glob
import hashlib
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_INSIGHTS_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_QUESTIONS_FILE  = os.path.join(_INSIGHTS_DIR, "config", "questions.json")
_OUTPUTS_DIR     = os.path.join(_INSIGHTS_DIR, "outputs")
_AI_MODELS_PATH  = os.path.join("shared", "config", "ai_models.json")

# ai_client is in shared/scripts — add to sys.path before import
_SHARED_SCRIPTS = os.path.normpath(
    os.path.join(_INSIGHTS_DIR, "..", "shared", "scripts")
)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]
_DEFAULT_MODEL   = "claude-haiku-4-5-20251001"
_TASK_NAME       = "release_insights"
_MAX_TABLE_CHARS = 1800   # keep tokens low with Haiku


# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------

_PROMPT_TEMPLATE = """\
You are a release management analyst for a large ERP programme.
Answer the following question using ONLY the data provided below.

QUESTION:
{question}

DATA:
{data_table}

RULES (follow strictly):
- Respond with exactly 3 to 5 bullet points.
- Each bullet must start with "• " (bullet + space).
- Each bullet must cite at least one specific release name or metric from the data.
- No prose paragraphs, no headers, no numbered lists.
- Be specific and actionable — say what the team should do, not just what the data shows.
- If the data is insufficient to answer, say so in a single bullet.
"""


# ---------------------------------------------------------------------------
# Question catalogue
# ---------------------------------------------------------------------------

def load_questions(questions_path: str = _QUESTIONS_FILE) -> dict[str, dict]:
    """Return a dict of question_id → question definition.

    Falls back to an empty catalogue when the file is missing.
    """
    try:
        with open(questions_path, encoding="utf-8") as fh:
            data = json.load(fh)
        return {q["id"]: q for q in data.get("questions", [])}
    except (OSError, json.JSONDecodeError, KeyError):
        return {}


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def _find_csv(reporting_root: str, pattern: str) -> Optional[str]:
    full = os.path.normpath(os.path.join(reporting_root, pattern))
    matches = glob.glob(full)
    return max(matches, key=os.path.getmtime) if matches else None


def _load_csv(path: str) -> tuple[list[str], list[dict]]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        return reader.fieldnames or [], rows


def _fmt(val, decimals=1) -> str:
    """Format a numeric value; return '—' for empty/None."""
    if val is None or str(val).strip() == "":
        return "—"
    try:
        return f"{float(val):.{decimals}f}"
    except (TypeError, ValueError):
        return str(val).strip() or "—"


def _trunc(s: str, n: int) -> str:
    s = str(s or "").strip()
    return s[:n] + "…" if len(s) > n else s


# ---------------------------------------------------------------------------
# Data compactors — one per source key
# ---------------------------------------------------------------------------

def _compact_qualification(reporting_root: str) -> str:
    path = _find_csv(reporting_root,
                     "cross_source/outputs/consumer/cross_source_qualification_*.csv")
    if not path:
        return "(qualification data not available)"

    _, rows = _load_csv(path)
    header = f"{'Release':<22} {'Signal':<20} {'IPP%':>5} {'JIRA%':>6} {'Δ%':>7} {'AtRisk':>7}"
    lines  = [header, "-" * len(header)]
    for r in rows:
        lines.append(
            f"{_trunc(r.get('ipp_release',''),21):<22} "
            f"{_trunc(r.get('signal',''),19):<20} "
            f"{_fmt(r.get('ipp_completion_pct','')):>5} "
            f"{_fmt(r.get('jira_done_pct','')):>6} "
            f"{_fmt(r.get('delta_pct','')):>7} "
            f"{r.get('ipp_at_risk','—'):>7}"
        )
    return "\n".join(lines)


def _compact_readiness(reporting_root: str) -> str:
    path = _find_csv(reporting_root,
                     "Smartsheet/outputs/consumer/ss_ipp_release_readiness_*.csv")
    if not path:
        return "(readiness data not available)"

    _, rows = _load_csv(path)
    header = f"{'Release':<22} {'Done%':>6} {'Total':>6} {'AtRisk':>7} {'Overdue':>8}"
    lines  = [header, "-" * len(header)]
    for r in rows:
        release = r.get("release", "").strip() or "(unnamed)"
        lines.append(
            f"{_trunc(release, 21):<22} "
            f"{_fmt(r.get('milestone_completion_pct','')):>6} "
            f"{r.get('milestone_total','—'):>6} "
            f"{r.get('milestone_at_risk','—'):>7} "
            f"{r.get('overdue_flag_count','—'):>8}"
        )
    return "\n".join(lines)


def _compact_at_risk_summary(reporting_root: str) -> str:
    """Aggregate the at-risk CSV by release — total items and worst flag."""
    path = _find_csv(reporting_root,
                     "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_*.csv")
    if not path:
        return "(at-risk data not available)"

    _, rows = _load_csv(path)

    agg: dict[str, dict] = defaultdict(lambda: {"count": 0, "flags": defaultdict(int)})
    current_release = None
    for r in rows:
        depth = r.get("depth", "").strip()
        activity = r.get("activity", "").strip()
        release  = r.get("release", "").strip()
        flags    = r.get("flags", "").strip()

        if depth == "1":
            current_release = activity
            continue

        key = release if release else (current_release or "Unknown")
        agg[key]["count"] += 1
        if flags:
            agg[key]["flags"][flags] += 1

    if not agg:
        return "(no at-risk milestones found)"

    header = f"{'Release':<22} {'Items':>6}  {'Worst flag'}"
    lines  = [header, "-" * 50]
    for rel, data in sorted(agg.items(), key=lambda x: -x[1]["count"]):
        worst = max(data["flags"], key=data["flags"].get) if data["flags"] else "—"
        lines.append(f"{_trunc(rel,21):<22} {data['count']:>6}  {worst}")
    return "\n".join(lines)


def _compact_jira_hygiene(reporting_root: str) -> str:
    """Aggregate hygiene dashboard by finding_type + severity."""
    path = _find_csv(reporting_root,
                     "JIRA/outputs/consumer/executive_hygiene_dashboard_*.csv")
    if not path:
        return "(JIRA hygiene data not available)"

    _, rows = _load_csv(path)

    agg: dict[tuple, dict] = defaultdict(lambda: {"count": 0, "age_sum": 0, "overdue_sum": 0})
    for r in rows:
        key = (r.get("finding_type", "unknown"), r.get("severity", "unknown"))
        agg[key]["count"]       += 1
        agg[key]["age_sum"]     += int(r.get("open_age_days", 0) or 0)
        agg[key]["overdue_sum"] += int(r.get("overdue_days", 0) or 0)

    header = f"{'Finding type':<20} {'Severity':<10} {'Count':>6} {'Avg age':>8} {'Avg overdue':>12}"
    lines  = [header, "-" * len(header)]
    for (ftype, sev), data in sorted(agg.items(), key=lambda x: -x[1]["count"]):
        n = data["count"]
        avg_age     = data["age_sum"] // n if n else 0
        avg_overdue = data["overdue_sum"] // n if n else 0
        lines.append(
            f"{_trunc(ftype,19):<20} {_trunc(sev,9):<10} "
            f"{n:>6} {avg_age:>7}d {avg_overdue:>10}d"
        )
    return "\n".join(lines)


_COMPACTORS: dict[str, Callable[[str], str]] = {
    "qualification":  _compact_qualification,
    "readiness":      _compact_readiness,
    "at_risk_summary": _compact_at_risk_summary,
    "jira_hygiene":   _compact_jira_hygiene,
}


def load_data_for_sources(sources: list[str], reporting_root: str) -> str:
    """Build a compact multi-section data table from the named source keys."""
    sections = []
    for src in sources:
        fn = _COMPACTORS.get(src)
        if fn is None:
            sections.append(f"[{src}]\n(unknown source key)")
        else:
            table = fn(reporting_root)
            # Truncate section if the overall data is getting large
            remaining = _MAX_TABLE_CHARS - sum(len(s) for s in sections)
            if len(table) > remaining:
                table = table[:max(remaining - 3, 0)] + "…"
            sections.append(f"[{src}]\n{table}")
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

def build_prompt(question: str, data_table: str) -> str:
    return _PROMPT_TEMPLATE.format(question=question, data_table=data_table)


# ---------------------------------------------------------------------------
# Response parser
# ---------------------------------------------------------------------------

def parse_bullets(raw: str) -> list[str]:
    """Extract bullet points from the Claude response.

    Handles:
    - Lines starting with "• "
    - Lines starting with "- " or "* "
    - Numbered list items "1. " "2. "
    """
    bullets = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # Normalise various bullet styles to plain text
        for prefix in ("• ", "- ", "* "):
            if line.startswith(prefix):
                bullets.append(line[len(prefix):].strip())
                break
        else:
            # Numbered list: "1. " "2. " etc.
            import re
            m = re.match(r"^\d+\.\s+(.+)$", line)
            if m:
                bullets.append(m.group(1).strip())
            elif bullets and not line.startswith(("#", ">")) and len(line) > 10:
                # Continuation of previous bullet (wrapped line)
                bullets[-1] += " " + line

    # Fall back: split on double newline if nothing matched
    if not bullets and raw.strip():
        bullets = [p.strip() for p in raw.strip().split("\n\n") if p.strip()]

    return bullets[:7]   # hard cap — never more than 7


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def fingerprint(question_id: str, data_table: str) -> str:
    """SHA256 of question_id + data_table contents."""
    h = hashlib.sha256((question_id + "\n" + data_table).encode("utf-8"))
    return h.hexdigest()[:16]


def check_cache(output_dir: str, question_id: str, fp: str) -> Optional[dict]:
    """Return a cached result dict if one exists with the matching fingerprint."""
    pattern = os.path.join(output_dir, f"insight_{question_id}_*.json")
    for path in sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True):
        try:
            with open(path, encoding="utf-8") as fh:
                cached = json.load(fh)
            if cached.get("data_fingerprint") == fp:
                return cached
        except (OSError, json.JSONDecodeError):
            pass
    return None


def save_result(output_dir: str, question_id: str, result: dict) -> str:
    """Write a result dict as JSON; returns the file path."""
    os.makedirs(output_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path  = os.path.join(output_dir, f"insight_{question_id}_{stamp}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, ensure_ascii=False)
    return path


# ---------------------------------------------------------------------------
# AI model resolver
# ---------------------------------------------------------------------------

def resolve_model(reporting_root: str) -> str:
    """Return the model name from ai_models.json for the release_insights task."""
    path = os.path.join(reporting_root, _AI_MODELS_PATH)
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        return cfg["tasks"][_TASK_NAME]["model"]
    except (OSError, json.JSONDecodeError, KeyError):
        return _DEFAULT_MODEL


# ---------------------------------------------------------------------------
# Default Claude caller (claude CLI → anthropic SDK fallback)
# ---------------------------------------------------------------------------

def _make_default_call_fn(model: str) -> Callable[[str], str]:
    """Return a call function that delegates to ai_client.call()."""
    def _call(prompt: str) -> str:
        try:
            result = _ai_call(
                task="release_insights",
                messages=[{"role": "user", "content": prompt}],
            )
            return result.content
        except AIUnavailableError as exc:
            raise RuntimeError(
                f"Claude call failed — AI unavailable: {exc}"
            ) from exc

    return _call


# ---------------------------------------------------------------------------
# Core insight runner
# ---------------------------------------------------------------------------

def run_insight(
    reporting_root: str,
    question_id:    str,
    question_text:  str,
    sources:        list[str],
    output_dir:     str = _OUTPUTS_DIR,
    force:          bool = False,
    dry_run:        bool = False,
    _call_fn:       Optional[Callable[[str], str]] = None,
) -> dict:
    """Run a single insight question; return the result dict.

    Args:
        reporting_root: Path to Reporting/ directory.
        question_id:    Stable ID for caching and file naming.
        question_text:  The natural-language question to ask Claude.
        sources:        List of source keys (see _COMPACTORS).
        output_dir:     Where to write the result JSON.
        force:          Bypass the cache even if data hasn't changed.
        dry_run:        Build prompt but do not call Claude.
        _call_fn:       Injectable Claude caller for testing.

    Returns:
        Result dict with keys: question_id, question, run_ts,
        data_fingerprint, bullets, model, cached, [prompt if dry_run].
    """
    run_ts     = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    model      = resolve_model(reporting_root)
    data_table = load_data_for_sources(sources, reporting_root)
    fp         = fingerprint(question_id, data_table)
    prompt     = build_prompt(question_text, data_table)

    # Dry run — return prompt without calling Claude
    if dry_run:
        return {
            "question_id":      question_id,
            "question":         question_text,
            "run_ts":           run_ts,
            "data_fingerprint": fp,
            "model":            model,
            "dry_run":          True,
            "prompt":           prompt,
            "bullets":          [],
            "cached":           False,
        }

    # Cache check
    if not force:
        cached = check_cache(output_dir, question_id, fp)
        if cached:
            cached["cached"] = True
            return cached

    # Call Claude
    call_fn = _call_fn or _make_default_call_fn(model)
    raw = call_fn(prompt)
    bullets = parse_bullets(raw)

    result = {
        "question_id":      question_id,
        "question":         question_text,
        "run_ts":           run_ts,
        "data_fingerprint": fp,
        "bullets":          bullets,
        "model":            model,
        "cached":           False,
    }
    save_result(output_dir, question_id, result)
    return result


# ---------------------------------------------------------------------------
# Print helpers
# ---------------------------------------------------------------------------

def print_insight(result: dict) -> None:
    """Print a formatted insight result to stdout."""
    cached_tag = "  (cached)" if result.get("cached") else ""
    dry_tag    = "  (dry run — Claude not called)" if result.get("dry_run") else ""
    print()
    print(f"  Question : {result['question']}")
    print(f"  Model    : {result['model']}{cached_tag}{dry_tag}")
    print(f"  Run      : {result['run_ts']}")
    print()
    bullets = result.get("bullets", [])
    if bullets:
        for b in bullets:
            print(f"  • {b}")
    elif result.get("dry_run"):
        print("  [Prompt preview — set DRY_RUN=0 to call Claude]\n")
        print(result.get("prompt", ""))
    else:
        print("  (no bullets returned)")
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — on-demand Claude insights.",
        epilog=__doc__,
    )
    p.add_argument("--root",     required=True,        help="Path to Reporting/ root.")
    p.add_argument("--question", default="",           help="Question ID or free-form question text.")
    p.add_argument("--sources",  nargs="*", default=[], help="Data sources for a free-form question.")
    p.add_argument("--list",     action="store_true",  help="List available predefined questions.")
    p.add_argument("--all",      action="store_true",  help="Run all predefined questions (dry-run unless --force).")
    p.add_argument("--dry-run",  action="store_true",  help="Show prompt without calling Claude.")
    p.add_argument("--force",    action="store_true",  help="Bypass the cache.")
    return p


def main(argv=None) -> int:
    p    = _build_parser()
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[insights] ERROR: root not found: {root}", file=sys.stderr)
        return 1

    questions = load_questions()
    output_dir = _OUTPUTS_DIR

    # --list
    if args.list:
        print("\n  Available questions:\n")
        for qid, q in questions.items():
            print(f"  {qid:<18} {q['label']}")
        print("\n  Run with: python insights.py --root <root> --question <id>\n")
        return 0

    # --all
    if args.all:
        for qid, q in questions.items():
            print(f"\n{'='*60}")
            print(f"  [{q['label']}]")
            result = run_insight(
                reporting_root = root,
                question_id    = qid,
                question_text  = q["question"],
                sources        = q.get("sources", []),
                output_dir     = output_dir,
                force          = args.force,
                dry_run        = args.dry_run,
            )
            print_insight(result)
        return 0

    # --question (predefined ID or free-form)
    if not args.question:
        p.print_help()
        return 1

    if args.question in questions:
        q = questions[args.question]
        question_text = q["question"]
        sources       = q.get("sources", [])
        question_id   = args.question
    else:
        # Free-form question
        question_text = args.question
        sources       = args.sources or list(_COMPACTORS.keys())
        question_id   = "custom_" + hashlib.sha256(question_text.encode()).hexdigest()[:8]

    result = run_insight(
        reporting_root = root,
        question_id    = question_id,
        question_text  = question_text,
        sources        = sources,
        output_dir     = output_dir,
        force          = args.force,
        dry_run        = args.dry_run,
    )
    print_insight(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
