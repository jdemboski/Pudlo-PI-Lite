"""
IPP/JIRA gap content filters for exec slide context assembly.

Extracted into a pure-stdlib module so tests can import it without pulling in
the heavy dependencies (shared_lib, ai_client, etc.) that live in
generate_exec_slides.py.
"""
import re as _re

# Phrases that indicate IPP vs JIRA gap / qualification content.
# Any KTK item or executive_brief sentence containing these is stripped before
# reaching Opus — the prompt rule alone is insufficient because Opus reads the
# framing from context and re-surfaces it as a "delivery risk."
#
# NOTE: r"\bipp\b" uses a word boundary so that words like "shipped", "equipped",
# and "snippets" are NOT stripped.  The bare "ipp" substring that existed before
# was a data-corruption bug (C2 fix).
_IPP_JIRA_SIGNALS = (
    r"\bipp\b", r"\bipp%", "jira completion", "jira done", r"\bjira%",
    "completion pct", "completion_pct", "delta_pct", "jira_done",
    "ipp_completion", "gap between reported", "reported and verified",
    "ipp ahead", "ipp_ahead", "significant_gap", "significant gap",
    "no_ipp_data", "no ipp data", "completion rate",
)

# Pre-compiled pattern — word-boundary anchors work correctly here.
_IPP_JIRA_RE = _re.compile(
    "|".join(_IPP_JIRA_SIGNALS),
    _re.IGNORECASE,
)


def strip_ipp_jira(text: str) -> str:
    """Remove sentences containing IPP vs JIRA gap language from a text block."""
    sentences = _re.split(r'(?<=[.!?])\s+', text)
    clean = [s for s in sentences if not _IPP_JIRA_RE.search(s)]
    return " ".join(clean).strip()


def ktk_has_ipp_jira(item: dict) -> bool:
    """Return True if a KTK item contains IPP vs JIRA gap content."""
    fields = " ".join([
        item.get("conclusion", ""),
        item.get("body", ""),
        item.get("business_stakes", ""),
        item.get("causal_explanation", ""),
        item.get("title", ""),
    ])
    return bool(_IPP_JIRA_RE.search(fields))
