from __future__ import annotations
import re
from datetime import datetime, timezone

HARD_FAIL_IDS = {
    "item_count", "section_order", "august_conditional", "feb27_in_pulse",
    "no_relative_time", "amber_symbol_only",
    "footer_verbatim", "inline_styles_only", "no_div_in_td", "no_border_radius",
}
# no_named_individuals is a warn — regex-based detection has false positives on
# program management title-case text; actual scrubbing is enforced at the tool layer

_NAME_RE = re.compile(r'\b[A-Z][a-z]+\s+[A-Z][a-z]+\b')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_REL_TIME = re.compile(
    r'\b(last week|next week|recently|soon|yesterday|tomorrow|'
    r'last month|next month|this week|earlier today|last year|next year)\b',
    re.IGNORECASE,
)
_ADVERBS = re.compile(
    r'\b(successfully|effectively|efficiently|quickly|rapidly|significantly|'
    r'importantly|critically|urgently|immediately|carefully|proactively|'
    r'currently|actively|directly|closely|strongly|clearly|'
    r'substantially|fully|largely|broadly|further)\b',
    re.IGNORECASE,
)
_FILLER = re.compile(
    r"(it'?s worth noting|importantly|as a reminder|please note|"
    r"it is important to note|as mentioned)",
    re.IGNORECASE,
)
_URGENCY = re.compile(
    r'\b(blocker|must be resolved immediately|asap|high priority alert)\b',
    re.IGNORECASE,
)
_FOOTER = (
    "This summary reflects program status as of the Issue Date above "
    "and may not capture developments since publication."
)
_SECTION_MARKERS = ["PROGRAM OPERATIONS", "NOAM COIL", "NOVEMBER Q4"]


def _check(id_: str, label: str, passed: bool, detail: str = "") -> dict:
    return {"id": id_, "label": label,
            "result": "pass" if passed else "fail",
            "detail": detail}


def _warn(id_: str, label: str, flagged: list) -> dict:
    return {"id": id_, "label": label,
            "result": "warn" if flagged else "pass",
            "detail": f"Flagged: {flagged[:5]}" if flagged else ""}


def run_qc(html: str, item_count: int) -> dict:
    checks: list[dict] = []
    upper = html.upper()

    # For name/language checks, use only item card <p> content to avoid
    # false positives from template chrome (header, section labels, footer)
    # color:#1e2b4a only appears on item card titles; line-height:1.55 on item bodies
    _item_paras = re.findall(
        r'<p style="[^"]*color:#1e2b4a[^"]*">(.*?)</p>|'
        r'<p style="[^"]*line-height:1\.55[^"]*">(.*?)</p>',
        html, re.DOTALL
    )
    item_text = ' '.join(t for pair in _item_paras for t in pair if t)

    # 1. item_count
    checks.append(_check("item_count", "7-12 items total",
                          7 <= item_count <= 12, f"Found {item_count} items"))

    # 2. section_order
    positions = [upper.find(m) for m in _SECTION_MARKERS]
    order_ok = all(p >= 0 for p in positions) and positions == sorted(positions)
    checks.append(_check("section_order", "Section order correct", order_ok))

    # 3. august_conditional
    aug_pos = upper.find("AUGUST RELEASES")
    if aug_pos == -1:
        aug_ok = True
    else:
        after = html[aug_pos:aug_pos + 600]
        aug_ok = "&#10003;" in after or "&#9888;" in after
    checks.append(_check("august_conditional",
                          "August Releases omitted when empty", aug_ok))

    # 4. feb27_in_pulse — Feb 2027 must not appear as a standalone section
    # after November Q4 in the section order
    nov_pos = upper.find("NOVEMBER Q4")
    feb_pos = upper.find("FEBRUARY 2027")
    feb_standalone = feb_pos != -1 and nov_pos != -1 and feb_pos > nov_pos
    checks.append(_check("feb27_in_pulse",
                          "Feb 2027 content in Program Pulse only",
                          not feb_standalone))

    # 5. no_named_individuals (warn) — regex has false positives on title-case prose;
    # actual scrubbing enforced at the tool layer before Opus sees data
    names = _NAME_RE.findall(item_text)
    emails = _EMAIL_RE.findall(item_text)
    flagged_names = names + emails
    checks.append(_warn("no_named_individuals", "No named individuals",
                        flagged_names))

    # 6. no_relative_time — scanned on item content only
    rel = list(set(_REL_TIME.findall(item_text)))
    checks.append(_check("no_relative_time", "No relative time references",
                          len(rel) == 0, f"Flagged: {rel[:5]}"))

    # 7. no_adverbs (warn) — scanned on item content only
    adv = list(set(_ADVERBS.findall(item_text)))
    checks.append(_warn("no_adverbs", "No adverbs", adv))

    # 8. no_filler (warn) — scanned on item content only
    fill = _FILLER.findall(item_text)
    checks.append(_warn("no_filler", "No filler phrases", fill))

    # 9. no_urgency_language (warn) — scanned on item content only
    urg = list(set(_URGENCY.findall(item_text)))
    checks.append(_warn("no_urgency_language", "No urgency language", urg))

    # 10. amber_symbol_only — every #D97706 occurrence must have &#9888; within 120 chars
    amber_bad = []
    for m in re.finditer(r'(?i)#D97706', html):
        window = html[max(0, m.start() - 20):m.end() + 120]
        if "9888" not in window:
            amber_bad.append(html[max(0, m.start() - 10):m.end() + 40])
    checks.append(_check("amber_symbol_only",
                          "Amber (#D97706) on warning symbol only",
                          len(amber_bad) == 0,
                          f"Violations: {amber_bad[:2]}"))

    # 11. footer_verbatim
    checks.append(_check("footer_verbatim",
                          "Footer text matches verbatim standard",
                          _FOOTER in html))

    # 12. inline_styles_only
    has_style_block = bool(re.search(r'<style[\s>]', html, re.IGNORECASE))
    checks.append(_check("inline_styles_only",
                          "No <style> block or external CSS",
                          not has_style_block))

    # 13. no_div_in_td
    has_div_in_td = bool(re.search(r'<td[^>]*>\s*<div', html, re.IGNORECASE))
    checks.append(_check("no_div_in_td", "No <div> inside <td>",
                          not has_div_in_td))

    # 14. no_border_radius
    checks.append(_check("no_border_radius", "No border-radius",
                          "border-radius" not in html.lower()))

    hard_fails = [c for c in checks
                  if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    return {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "overall": "fail" if hard_fails else "pass",
        "checks": checks,
    }
