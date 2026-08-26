"""
ai_narrative.py — AI-authored plain-language narrative for PI Enablement executive reports.

Replaces system-speak (ESCALATE_TO_CCB, ipp_completion_pct, no_prior_data …)
with executive-quality prose authored by Claude API.  Designed as a graceful
enhancement: if the API key is absent or the call fails, the deterministic
pipeline output is preserved unchanged.

Usage (called from exec_report.py _assemble_payload)
-----------------------------------------------------
    from ai_narrative import augment_payload
    payload = augment_payload(payload, cfg)   # no-op if API unavailable

Environment
-----------
    ANTHROPIC_API_KEY   — required; if absent, augment_payload returns unchanged
    AI_MODEL            — optional override; default: claude-haiku-4-5-20251001
    AI_NARRATIVE_OFF    — set to "1" to skip AI narrative without unsetting the key
"""

from __future__ import annotations

import json
import os
from typing import Optional

# ── Availability check ────────────────────────────────────────────────────────

def is_available() -> bool:
    """Return True if the Anthropic SDK is installed and an API key is configured."""
    if os.environ.get("AI_NARRATIVE_OFF", "").strip() == "1":
        return False
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return False
    try:
        import anthropic  # noqa: F401
        return True
    except ImportError:
        return False


# ── Context builder ───────────────────────────────────────────────────────────

def _build_context(payload: dict, cfg: dict) -> str:
    """Condense the structured payload into a concise JSON context block for prompts."""
    rh  = payload.get("release_health", {})
    er  = payload.get("escalation_radar", {})
    dn  = payload.get("decisions_needed", {})
    di  = payload.get("data_integrity", {})
    op  = payload.get("operational_pulse", {})
    es  = payload.get("executive_summary", {})
    npf = payload.get("next_period_focus", {})
    meta = payload.get("_meta", {})

    prog_name = cfg.get("engagement", {}).get("program_name", "BIOS Program")
    eng_label = cfg.get("engagement", {}).get("engagement_label", "SW / BIOS ERP")

    releases_summary = []
    for r in rh.get("releases", []):
        releases_summary.append({
            "name":           r["release"],
            "completion_pct": r["completion_pct"],
            "near_term":      r["near_term"],
            "health":         r["health"],
            "trend":          r.get("trend_label", "unknown"),
            "overdue":        r.get("overdue_count", 0),
            "completion_delta": r.get("completion_delta"),   # None if no prior data
        })

    top_escalations = []
    for item in er.get("escalate_to_ccb", [])[:4]:
        top_escalations.append({
            "key":      item.get("issue_key", ""),
            "type":     item.get("issue_type_short", ""),
            "summary":  item.get("summary", "")[:100],
            "severity": item.get("severity_score", 0),
            "owner":    item.get("owner", ""),
        })

    stuck_decisions = []
    for d in dn.get("open_decisions", [])[:3]:
        if d.get("urgency") == "OVERDUE":
            stuck_decisions.append({
                "key":         d.get("issue_key", ""),
                "summary":     d.get("summary", "")[:80],
                "days_overdue": d.get("days_overdue", 0),
                "owner":       d.get("owner", ""),
            })

    ctx = {
        "program":             prog_name,
        "engagement":          eng_label,
        "overall_verdict":     es.get("verdict", "unknown").upper(),
        "verdict_rationale":   es.get("verdict_rationale", ""),
        "releases":            releases_summary,
        "escalations_to_ccb":  er.get("escalate_count", 0),
        "top_escalations":     top_escalations,
        "ccb_awareness":       er.get("awareness_count", 0),
        "open_decisions":      dn.get("open_decisions_count", 0),
        "stuck_overdue":       len(stuck_decisions),
        "overdue_decisions":   stuck_decisions,
        "data_integrity_verdict": di.get("integrity_verdict", "ok"),
        "sig_gap_releases":    di.get("sig_gap_count", 0),
        "sla_breach_pct":      op.get("sla", {}).get("breach_pct", 0),
        "hygiene_total":       op.get("hygiene", {}).get("total_items", 0),
        "implicit_risk_high":  op.get("implicit_risk", {}).get("high", 0),
        "deterministic_bullets": npf.get("bullets", []),
        "generated_at":        meta.get("generated_at", "")[:10],
    }
    return json.dumps(ctx, indent=2)


# ── Executive summary ─────────────────────────────────────────────────────────

_EXEC_SYSTEM = """\
You are a senior program intelligence analyst briefing a non-technical executive sponsor \
on a major ERP implementation program. You write in plain English — no JIRA terminology, \
no system-speak, no technical acronyms unless unavoidable (and if unavoidable, explain \
them briefly). Your tone is confident, direct, and advisory: like a trusted partner who \
respects the executive's time and does not over-hedge.
"""

_EXEC_USER_TMPL = """\
Write an executive summary for the following program status data. \
Requirements:
- 3–4 paragraphs, roughly 120–180 words total
- Flowing prose only — no bullet points, no headers
- Lead with the overall assessment, then cover release execution status, then risk/action items
- If there are data integrity concerns (sig_gap_releases > 0), address them clearly but without alarm
- If completion deltas are available, mention directional momentum (improving / stalling) by name
- Write in present tense for current state; past tense for completed items; future for forward risk
- Do not mention JIRA, IPP, Smartsheet, or any tool names
- Do not use the word "actionable"
- End with a single concrete recommendation for this week

Program data (JSON):
{context}
"""


def generate_exec_summary(payload: dict, cfg: dict) -> Optional[str]:
    """Return an AI-authored executive summary string, or None if unavailable/failed."""
    if not is_available():
        return None
    try:
        from ai_client import call as _ai_call
        context = _build_context(payload, cfg)
        result = _ai_call(
            task="exec_report_narrative",
            messages=[{"role": "user",
                        "content": _EXEC_USER_TMPL.format(context=context)}],
            system=_EXEC_SYSTEM,
        )
        return result.content if len(result.content) > 50 else None
    except Exception as exc:
        print(f"[ai_narrative] exec_summary failed: {exc}", flush=True)
        return None


# ── Next Period Focus bullets ─────────────────────────────────────────────────

_FOCUS_SYSTEM = """\
You are a senior program manager generating a prioritized weekly action list \
for an ERP implementation program. You write for non-technical executive sponsors — \
clear, specific, deadline-aware, and ownership-driven.
"""

_FOCUS_USER_TMPL = """\
Based on this week's program data, write 4–5 specific action items for the \
program leadership team. Each item should:
- Start with a strong action verb (Confirm, Escalate, Schedule, Resolve, Review …)
- Name a specific owner role where possible (PMO lead, release manager, CCB chair …)
- Include a specific deadline or milestone reference
- Be written for a non-technical executive — no system names, no JIRA ids
- Be distinct from the others — no repeated themes
- Each item is one sentence, maximum 25 words

Return only the bullet items, one per line, no numbering, no dashes, no prefixes. \
Nothing before the first bullet, nothing after the last.

Program data (JSON):
{context}

Deterministic bullets for reference (improve on these, don't repeat them verbatim):
{bullets}
"""


def generate_focus_bullets(payload: dict, cfg: dict) -> Optional[list[str]]:
    """Return an AI-authored list of focus bullet strings, or None if unavailable/failed."""
    if not is_available():
        return None
    try:
        from ai_client import call as _ai_call
        context = _build_context(payload, cfg)
        det_bullets = "\n".join(
            f"- {b}" for b in payload.get("next_period_focus", {}).get("bullets", [])
        )
        result = _ai_call(
            task="exec_report_focus",
            messages=[{"role": "user",
                        "content": _FOCUS_USER_TMPL.format(
                            context=context, bullets=det_bullets or "(none)"
                        )}],
            system=_FOCUS_SYSTEM,
        )
        text = result.content
        bullets = [line.strip().lstrip("•‣▸–—-").strip()
                   for line in text.splitlines()
                   if line.strip() and not line.strip().startswith("#")]
        bullets = [b for b in bullets if len(b) > 10]
        return bullets if len(bullets) >= 2 else None
    except Exception as exc:
        print(f"[ai_narrative] focus_bullets failed: {exc}", flush=True)
        return None


# ── Main augmentation entry point ─────────────────────────────────────────────

def augment_payload(payload: dict, cfg: dict) -> dict:
    """Attempt to replace deterministic narrative fields with AI-authored text.

    Returns the (possibly augmented) payload.  Always safe to call — failures
    fall back to the original deterministic content.
    """
    if not is_available():
        print("[ai_narrative] skipped — ANTHROPIC_API_KEY not set or SDK not installed",
              flush=True)
        return payload

    print("[ai_narrative] generating AI narrative …", flush=True)

    # ── Executive summary ──────────────────────────────────────────────────────
    ai_summary = generate_exec_summary(payload, cfg)
    if ai_summary:
        # Replace the narrative paragraphs while preserving structure keys
        payload["executive_summary"]["narrative_paragraphs"] = [ai_summary]
        payload["executive_summary"]["narrative_source"]      = "ai"
        print("  [ai_narrative] executive summary: ✓ replaced with AI text", flush=True)
    else:
        print("  [ai_narrative] executive summary: deterministic fallback", flush=True)

    # ── Next period focus ──────────────────────────────────────────────────────
    ai_bullets = generate_focus_bullets(payload, cfg)
    if ai_bullets:
        payload["next_period_focus"]["bullets"]          = ai_bullets
        payload["next_period_focus"]["bullet_count"]     = len(ai_bullets)
        payload["next_period_focus"]["narrative_source"] = "ai"
        print(f"  [ai_narrative] focus bullets: ✓ replaced with {len(ai_bullets)} AI bullets",
              flush=True)
    else:
        print("  [ai_narrative] focus bullets: deterministic fallback", flush=True)

    return payload
