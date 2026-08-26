"""narrative_auditor.py — Adversarial fact-checker for AI-generated narratives.

Reads an executive report payload JSON (produced by exec_report.py), extracts
every factual claim from the narrative sections, and cross-references each claim
against the structured data that the narrative was derived from — all within the
same payload file.  This "self-audit" catches cases where the narrative overstates,
understates, or contradicts its own source numbers.

Each claim is tagged with one of three verdicts:

  VERIFIED      Claim is directly supported by a specific value in the payload.
  UNVERIFIED    Claim cannot be confirmed from the available structured data
                (data gap, vague language, or forward-looking assertion).
  CONTRADICTED  Claim directly contradicts a concrete value in the payload.

The audit report is written to ``exec_report/outputs/audits/`` and printed as a
console summary.

Usage
-----
    python narrative_auditor.py --root <path-to-Reporting/>
    python narrative_auditor.py --root <path-to-Reporting/> --payload <payload.json>
    python narrative_auditor.py --root <path-to-Reporting/> --model claude-sonnet-5
    python narrative_auditor.py --root <path-to-Reporting/> --dry-run

Orchestrator
------------
Add ``"narrative_audit"`` as a pipeline step (disabled by default, enabled on demand).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# Path injection
# ---------------------------------------------------------------------------
_SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
_EXEC_ROOT   = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_EXEC_ROOT, "..", "shared", "scripts"))
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

try:
    from shared_lib import get_model, utc_now, utc_stamp, write_json
except ImportError:
    def get_model(task, fallback="claude-haiku-4-5-20251001"): return fallback  # type: ignore
    def utc_now(): return datetime.now(timezone.utc)  # type: ignore
    def utc_stamp(ts=None): return (ts or utc_now()).strftime("%Y%m%dT%H%M%SZ")  # type: ignore
    def write_json(path, payload): ...  # type: ignore

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_AUDITS_DIR_NAME  = os.path.join("exec_report", "outputs", "audits")
_PAYLOADS_GLOB    = os.path.join("exec_report", "outputs", "payloads", "exec_report_payload_*.json")

_VALID_VERDICTS = frozenset({"VERIFIED", "UNVERIFIED", "CONTRADICTED"})
_VALID_CONF     = frozenset({"HIGH", "MEDIUM", "LOW"})


# ---------------------------------------------------------------------------
# Payload discovery
# ---------------------------------------------------------------------------

def find_latest_payload(reporting_root: str) -> Optional[str]:
    """Return the path to the most-recently modified exec_report payload JSON.

    Returns ``None`` if no payload files are found.
    """
    pattern = os.path.join(reporting_root, _PAYLOADS_GLOB)
    candidates = glob.glob(pattern)
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


# ---------------------------------------------------------------------------
# Narrative extraction
# ---------------------------------------------------------------------------

def extract_narrative_sections(payload: dict) -> dict[str, str]:
    """Walk the payload and collect all narrative text segments.

    Returns a dict mapping ``section_name → combined_text``.

    Sections harvested:
    - ``executive_summary``  — narrative_paragraphs list
    - ``next_period_focus``  — bullets list
    Any additional section whose value is a non-empty string longer than 80 chars
    is also collected under its key name.
    """
    sections: dict[str, str] = {}

    # Primary narrative sections
    es = payload.get("executive_summary", {})
    es_paras = es.get("narrative_paragraphs", [])
    if es_paras:
        sections["executive_summary"] = " ".join(str(p) for p in es_paras if p)

    npf = payload.get("next_period_focus", {})
    npf_bullets = npf.get("bullets", [])
    if npf_bullets:
        sections["next_period_focus"] = " | ".join(str(b) for b in npf_bullets if b)

    # Sweep for any other top-level prose fields
    skip_keys = {"executive_summary", "next_period_focus", "_meta"}
    for key, val in payload.items():
        if key in skip_keys:
            continue
        if isinstance(val, dict):
            sub_text = val.get("narrative", "") or val.get("summary_text", "") or ""
            if isinstance(sub_text, str) and len(sub_text) > 80:
                sections.setdefault(key, sub_text)
        elif isinstance(val, str) and len(val) > 80:
            sections.setdefault(key, val)

    return sections


# ---------------------------------------------------------------------------
# Ground truth extraction
# ---------------------------------------------------------------------------

def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def build_ground_truth_summary(payload: dict) -> str:
    """Produce a compact, machine-readable summary of the payload's structured data.

    This is passed to Claude alongside the narrative so it can verify each
    factual claim.  Kept under ~1500 characters to stay well within Haiku's
    context window regardless of the narrative length.
    """
    lines: list[str] = []

    # ── Release health ────────────────────────────────────────────────────
    rh = payload.get("release_health", {})
    releases = rh.get("releases", [])
    if releases:
        lines.append("RELEASE HEALTH:")
        for r in releases:
            name  = r.get("release", "?")
            pct   = _safe_float(r.get("completion_pct"))
            over  = _safe_int(r.get("overdue_count"))
            trend = r.get("trend_label", "?")
            jo    = _safe_int(r.get("jira_open_pressure"))
            lines.append(
                f"  {name}: completion={pct:.1f}% trend={trend} "
                f"overdue_milestones={over} jira_open={jo}"
            )

    # ── Escalation radar ──────────────────────────────────────────────────
    er = payload.get("escalation_radar", {})
    if er:
        esc = _safe_int(er.get("escalate_count"))
        awa = _safe_int(er.get("ccb_awareness_count"))
        mon = _safe_int(er.get("monitor_count"))
        lines.append(
            f"RAID ESCALATION: ESCALATE_TO_CCB={esc} "
            f"CCB_AWARENESS={awa} MONITOR_ONLY={mon} "
            f"total_active={_safe_int(er.get('total_active'))}"
        )

    # ── Data integrity / qualification ───────────────────────────────────
    di = payload.get("data_integrity", {})
    gaps = di.get("releases_with_gaps", [])
    if gaps:
        lines.append("QUALIFICATION GAPS:")
        for g in gaps[:6]:
            lines.append(
                f"  {g.get('release','?')}: signal={g.get('signal','?')} "
                f"delta={_safe_float(g.get('delta_pct')):.1f}%"
            )

    # ── Operational pulse ─────────────────────────────────────────────────
    op = payload.get("operational_pulse", {})
    sla = op.get("sla", {})
    if sla:
        lines.append(
            f"SLA: breach_pct={_safe_float(sla.get('breach_pct')):.1f}% "
            f"breached={_safe_int(sla.get('breach_count'))} "
            f"total={_safe_int(sla.get('total_issues'))}"
        )
    workload = op.get("workload", {})
    if workload:
        lines.append(
            f"WORKLOAD: p1_count={_safe_int(workload.get('p1_count'))} "
            f"p2_count={_safe_int(workload.get('p2_count'))} "
            f"stuck_items={_safe_int(workload.get('stuck_count'))}"
        )

    # ── Decisions needed ──────────────────────────────────────────────────
    dn = payload.get("decisions_needed", {})
    open_decisions = _safe_int(dn.get("open_decisions_count"))
    if open_decisions or dn:
        lines.append(f"DECISIONS: open_count={open_decisions}")

    # ── Implicit risk ─────────────────────────────────────────────────────
    ir = payload.get("implicit_risk", {})
    if ir:
        lines.append(
            f"IMPLICIT_RISK: high_sev={_safe_int(ir.get('high_count'))} "
            f"medium_sev={_safe_int(ir.get('medium_count'))} "
            f"total={_safe_int(ir.get('total_count'))}"
        )

    # ── Meta ──────────────────────────────────────────────────────────────
    meta = payload.get("_meta", {})
    if meta.get("as_of"):
        lines.append(f"DATA_AS_OF: {meta['as_of']}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Audit prompt
# ---------------------------------------------------------------------------

_AUDIT_PROMPT_TEMPLATE = """\
You are an adversarial fact-checker for an automated program management reporting \
platform called "PI Enablement Lite". Your job is to identify every factual claim \
in the narrative and determine whether each is supported, unsupported, or contradicted \
by the structured data.

## Narrative to audit

{narrative_text}

## Ground truth structured data

{ground_truth}

## Instructions

1. Extract every distinct factual claim from the narrative. A factual claim is any \
assertion of a specific number, percentage, count, release name with an attribute, \
trend direction, or status — NOT vague language or recommendations.

2. For each claim assign one of three verdicts:
   - VERIFIED: the claim exactly matches (within ±0.5pp for percentages) a value \
in the ground truth data.
   - UNVERIFIED: the claim cannot be confirmed or denied from the provided ground \
truth (forward-looking, vague, or references data not shown).
   - CONTRADICTED: the claim directly conflicts with a concrete value in the ground \
truth (e.g. narrative says 72% but data shows 68%).

3. For VERIFIED and CONTRADICTED verdicts, quote the specific data field that supports \
the verdict.  For UNVERIFIED, briefly explain what data would be needed to verify it.

4. Assign a confidence level: HIGH (direct numeric match), MEDIUM (inferred from \
available data), LOW (uncertain).

Return ONLY a valid JSON array.  Each element must have exactly these keys:
  "claim"      — the exact phrase or sentence fragment containing the claim
  "verdict"    — VERIFIED | UNVERIFIED | CONTRADICTED
  "evidence"   — one sentence explaining the verdict
  "confidence" — HIGH | MEDIUM | LOW

Example:
[
  {{
    "claim": "72% complete",
    "verdict": "VERIFIED",
    "evidence": "RELEASE HEALTH shows October 2026 completion=72.0%",
    "confidence": "HIGH"
  }}
]

Output ONLY the JSON array.  No markdown fences, no preamble, no explanation.
"""


def build_audit_prompt(narrative_text: str, ground_truth: str) -> str:
    """Fill the audit prompt template."""
    return _AUDIT_PROMPT_TEMPLATE.format(
        narrative_text=narrative_text.strip(),
        ground_truth=ground_truth.strip(),
    )


# ---------------------------------------------------------------------------
# Claude call
# ---------------------------------------------------------------------------

def _call_claude(prompt: str, model: str, timeout: int = 120) -> str:
    """Call Claude via ai_client.call(). Returns response text or an error string."""
    try:
        from ai_client import AIUnavailableError
        from ai_client import call as _ai_call
    except ImportError as exc:
        return f"*Unexpected error calling Claude: {exc}*"
    try:
        result = _ai_call(
            task="narrative_audit",
            messages=[{"role": "user", "content": prompt}],
        )
        return result.content
    except AIUnavailableError:
        raise  # propagates to run_audit() — caller exits on this
    except Exception as exc:
        return f"*Unexpected error calling Claude: {exc}*"


# ---------------------------------------------------------------------------
# Response parser
# ---------------------------------------------------------------------------

def parse_audit_response(raw: str) -> list[dict]:
    """Extract the JSON claims array from a Claude response.

    Handles:
    - Clean JSON array response
    - JSON embedded in markdown code fences
    - Partial / malformed JSON → returns an UNVERIFIED sentinel claim

    Each returned dict is guaranteed to have keys: claim, verdict, evidence, confidence.
    """
    text = raw.strip()

    # Strip markdown fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text.strip())

    # Try to find a JSON array in the response even if surrounded by prose
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        text = match.group(0)

    try:
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("Expected a JSON array at root")
    except (json.JSONDecodeError, ValueError) as exc:
        return [{
            "claim":      "(audit response parsing failed)",
            "verdict":    "UNVERIFIED",
            "evidence":   f"Claude response could not be parsed as JSON: {exc}. Raw: {raw[:200]}",
            "confidence": "LOW",
        }]

    cleaned: list[dict] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        verdict = str(item.get("verdict", "UNVERIFIED")).upper()
        conf    = str(item.get("confidence", "LOW")).upper()
        cleaned.append({
            "claim":      str(item.get("claim", "")),
            "verdict":    verdict if verdict in _VALID_VERDICTS else "UNVERIFIED",
            "evidence":   str(item.get("evidence", "")),
            "confidence": conf if conf in _VALID_CONF else "LOW",
        })

    return cleaned or [{
        "claim":      "(no claims extracted)",
        "verdict":    "UNVERIFIED",
        "evidence":   "Claude returned an empty claims list.",
        "confidence": "LOW",
    }]


# ---------------------------------------------------------------------------
# Audit summary
# ---------------------------------------------------------------------------

def compute_summary(claims: list[dict]) -> dict:
    """Tally claim counts by verdict."""
    total        = len(claims)
    verified     = sum(1 for c in claims if c["verdict"] == "VERIFIED")
    unverified   = sum(1 for c in claims if c["verdict"] == "UNVERIFIED")
    contradicted = sum(1 for c in claims if c["verdict"] == "CONTRADICTED")
    accuracy_pct = round(verified / total * 100, 1) if total else 0.0
    return {
        "total":          total,
        "verified":       verified,
        "unverified":     unverified,
        "contradicted":   contradicted,
        "accuracy_pct":   accuracy_pct,
    }


# ---------------------------------------------------------------------------
# Printer
# ---------------------------------------------------------------------------

def print_audit_report(audit: dict) -> None:
    """Print a human-readable audit summary to stdout."""
    s   = audit["summary"]
    ts  = audit["audit_ts"]
    src = audit.get("narrative_source", "?")

    _GREEN  = "\033[92m" if sys.stdout.isatty() else ""
    _RED    = "\033[91m" if sys.stdout.isatty() else ""
    _YELLOW = "\033[93m" if sys.stdout.isatty() else ""
    _BOLD   = "\033[1m"  if sys.stdout.isatty() else ""
    _RESET  = "\033[0m"  if sys.stdout.isatty() else ""

    width = 70
    print()
    print("=" * width)
    print(f"  {_BOLD}Narrative Audit Report{_RESET}")
    print("=" * width)
    print(f"  Timestamp  : {ts}")
    print(f"  Source     : {src}")
    print(f"  Sections   : {', '.join(audit.get('sections_audited', []))}")
    print(f"  Word count : {audit.get('narrative_word_count', 0)}")
    print()
    print(f"  Claims     : {s['total']}")
    print(f"  {_GREEN}✓ Verified    : {s['verified']}{_RESET}")
    print(f"  {_YELLOW}? Unverified  : {s['unverified']}{_RESET}")
    print(f"  {_RED}✗ Contradicted: {s['contradicted']}{_RESET}")
    print(f"  Accuracy   : {s['accuracy_pct']:.1f}%")

    if audit["claims"]:
        print()
        for claim in audit["claims"]:
            v = claim["verdict"]
            sym = (_GREEN + "✓" + _RESET if v == "VERIFIED"
                   else _RED + "✗" + _RESET if v == "CONTRADICTED"
                   else _YELLOW + "?" + _RESET)
            print(f"  {sym}  [{claim['confidence']}]  {claim['claim'][:80]}")
            print(f"       → {claim['evidence'][:90]}")

    print("=" * width)
    if s["contradicted"]:
        print(f"  {_RED}⚠  {s['contradicted']} CONTRADICTED claim(s) found — review narrative before distribution.{_RESET}")
    elif s["unverified"] > s["verified"]:
        print(f"  {_YELLOW}△  Majority of claims are UNVERIFIED — narrative may be too vague or data coverage is limited.{_RESET}")
    else:
        print(f"  {_GREEN}Narrative accuracy: {s['accuracy_pct']:.1f}%{_RESET}")
    print()


# ---------------------------------------------------------------------------
# Main audit runner
# ---------------------------------------------------------------------------

def run_audit(
    reporting_root: str,
    payload_path: Optional[str] = None,
    model: Optional[str] = None,
    dry_run: bool = False,
    _call_fn: Optional[Callable] = None,
) -> dict:
    """Run the full narrative audit pipeline for one exec_report payload.

    Args:
        reporting_root: Absolute path to Reporting/.
        payload_path:   Path to a specific payload JSON.  If None, the most recent
                        payload in exec_report/outputs/payloads/ is used.
        model:          Claude model ID override.  Defaults to get_model("narrative_audit").
        dry_run:        If True, skips the Claude call and returns a placeholder audit.
        _call_fn:       Injectable Claude caller for tests (replaces ``_call_claude``).

    Returns:
        The full audit dict (also written to exec_report/outputs/audits/).

    Raises:
        FileNotFoundError: if no payload can be found.
        json.JSONDecodeError: if the payload JSON is malformed.
    """
    # ── Discover payload ───────────────────────────────────────────────────
    if not payload_path:
        payload_path = find_latest_payload(reporting_root)
    if not payload_path or not os.path.isfile(payload_path):
        raise FileNotFoundError(
            f"No exec_report payload found in {reporting_root}. "
            "Run exec_report.py first to generate a payload."
        )

    with open(payload_path, encoding="utf-8") as fh:
        payload = json.load(fh)

    model = model or get_model("narrative_audit", fallback="claude-haiku-4-5-20251001")

    # ── Extract narrative + ground truth ───────────────────────────────────
    sections     = extract_narrative_sections(payload)
    ground_truth = build_ground_truth_summary(payload)

    if not sections:
        print("[auditor] No narrative text found in payload — nothing to audit.")
        return {"status": "no_narrative", "payload_path": payload_path}

    combined_narrative = "\n\n".join(
        f"[{name}]\n{text}" for name, text in sections.items()
    )
    word_count = len(combined_narrative.split())

    # ── Build prompt ───────────────────────────────────────────────────────
    prompt = build_audit_prompt(combined_narrative, ground_truth)

    # ── Call Claude ────────────────────────────────────────────────────────
    if dry_run:
        claims = [{
            "claim":      "(dry run — Claude not called)",
            "verdict":    "UNVERIFIED",
            "evidence":   "Dry run mode; no audit performed.",
            "confidence": "LOW",
        }]
    else:
        caller = _call_fn or (lambda p: _call_claude(p, model))
        print(f"[auditor] Calling {model} to audit {len(sections)} section(s) "
              f"({word_count} words)…")
        raw = caller(prompt)
        claims = parse_audit_response(raw)

    summary = compute_summary(claims)
    meta    = payload.get("_meta", {})
    stamp   = utc_stamp()

    audit = {
        "audit_ts":           datetime.now(timezone.utc).isoformat(),
        "model":              model,
        "payload_path":       os.path.relpath(payload_path, reporting_root),
        "narrative_source":   payload.get("executive_summary", {}).get("narrative_source", "unknown"),
        "sections_audited":   list(sections.keys()),
        "narrative_word_count": word_count,
        "ground_truth_lines": ground_truth.count("\n") + 1,
        "program":            meta.get("program_name", ""),
        "data_as_of":         meta.get("as_of", ""),
        "summary":            summary,
        "claims":             claims,
        "dry_run":            dry_run,
    }

    # ── Write audit JSON ───────────────────────────────────────────────────
    audits_dir  = os.path.join(reporting_root, _AUDITS_DIR_NAME)
    os.makedirs(audits_dir, exist_ok=True)
    audit_path  = os.path.join(audits_dir, f"narrative_audit_{stamp}.json")
    with open(audit_path, "w", encoding="utf-8") as fh:
        json.dump(audit, fh, indent=2, ensure_ascii=False)

    audit["_output_path"] = audit_path
    rel = os.path.relpath(audit_path, reporting_root)
    print(f"[auditor] Audit written → {rel}")

    print_audit_report(audit)
    return audit


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — adversarial narrative fact-checker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--root", required=True,
                   help="Path to the Reporting/ root directory.")
    p.add_argument("--payload", default="",
                   help="Path to a specific exec_report payload JSON. "
                        "Defaults to the most recent file in exec_report/outputs/payloads/.")
    p.add_argument("--model", default="",
                   help="Claude model ID override. Defaults to ai_models.json 'narrative_audit' task.")
    p.add_argument("--dry-run", action="store_true",
                   help="Parse the payload and build the prompt, but skip the Claude call.")
    return p


def main(argv=None) -> int:
    p    = _build_parser()
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[auditor] ERROR: --root not found: {root}", file=sys.stderr)
        return 1

    try:
        audit = run_audit(
            reporting_root=root,
            payload_path=args.payload or None,
            model=args.model or None,
            dry_run=args.dry_run,
        )
    except FileNotFoundError as exc:
        print(f"[auditor] ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[auditor] ERROR: {exc}", file=sys.stderr)
        return 1

    s = audit.get("summary", {})
    # Non-zero exit if contradictions found — useful for CI gating
    return 1 if s.get("contradicted", 0) > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
