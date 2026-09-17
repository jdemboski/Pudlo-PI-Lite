"""Verify slide JSON schema and context-filter correctness."""
import json, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

from _context_filters import strip_ipp_jira as _strip_ipp_jira, ktk_has_ipp_jira as _ktk_has_ipp_jira


def _minimal_valid_slide() -> dict:
    return {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "Test subheader",
        "progress": [
            {"bold_lead": "Thing Done", "body": "It happened.", "sources": ["Meeting: 2026-09-17 CCB"]}
        ],
        "watch_areas": [
            {"bold_lead": "Thing At Risk", "body": "Still open.", "sources": ["JIRA: BDEV-99001 [STILL OPEN]"]}
        ],
        "focus_areas": [
            {"body": "Week of Sept 22: do the thing.", "sources": ["RATIONALIZED: STILL_OPEN BDEV-99001"]}
        ],
    }


def test_sources_field_present_on_all_bullets():
    slide = _minimal_valid_slide()
    for bullet in slide["progress"]:
        assert "sources" in bullet, "progress bullet missing sources"
        assert isinstance(bullet["sources"], list)
    for bullet in slide["watch_areas"]:
        assert "sources" in bullet, "watch_areas bullet missing sources"
    for bullet in slide["focus_areas"]:
        assert "sources" in bullet, "focus_areas bullet missing sources"


def test_sources_is_list_of_strings():
    slide = _minimal_valid_slide()
    for bullet in slide["progress"] + slide["watch_areas"] + slide["focus_areas"]:
        for src in bullet["sources"]:
            assert isinstance(src, str), f"source must be str, got {type(src)}"


# ── C2 fix: word-boundary IPP filter tests ────────────────────────────────

def test_strip_ipp_jira_removes_ipp_sentence():
    """Sentence containing standalone 'ipp' is stripped."""
    text = "The program is on track. IPP completion rate is 85%. Delivery confirmed."
    result = _strip_ipp_jira(text)
    assert "completion rate" not in result
    assert "The program is on track" in result
    assert "Delivery confirmed" in result


def test_strip_ipp_jira_preserves_shipped():
    """'shipped' contains 'ipp' as a substring but must NOT be stripped (C2 fix)."""
    text = "The team shipped the integration on Thursday. Work continues next week."
    result = _strip_ipp_jira(text)
    assert "shipped" in result, f"'shipped' was incorrectly stripped; got: {result!r}"
    assert result == text


def test_strip_ipp_jira_preserves_equipped():
    """'equipped' must not be stripped."""
    text = "Teams are equipped with the new tooling. IPP ahead of schedule."
    result = _strip_ipp_jira(text)
    assert "equipped" in result
    assert "IPP ahead" not in result


def test_strip_ipp_jira_preserves_snippets():
    """'snippets' must not be stripped."""
    text = "Code snippets were reviewed in the session. Delivery on track."
    result = _strip_ipp_jira(text)
    assert "snippets" in result
    assert result == text


def test_ktk_has_ipp_jira_true_for_ipp_word():
    """KTK item whose conclusion contains standalone 'ipp' is flagged."""
    item = {"conclusion": "IPP milestone gap detected", "body": "", "business_stakes": "",
            "causal_explanation": "", "title": ""}
    assert _ktk_has_ipp_jira(item) is True


def test_ktk_has_ipp_jira_false_for_shipped():
    """KTK item containing only 'shipped' (not standalone 'ipp') is not flagged."""
    item = {"conclusion": "Team shipped the feature on time", "body": "Delivered to production.",
            "business_stakes": "", "causal_explanation": "", "title": ""}
    assert _ktk_has_ipp_jira(item) is False


def test_ktk_has_ipp_jira_false_for_equipped():
    """'equipped' in any field must not trigger the filter."""
    item = {"conclusion": "Teams equipped with tooling", "body": "",
            "business_stakes": "Well-equipped staff", "causal_explanation": "", "title": ""}
    assert _ktk_has_ipp_jira(item) is False


def test_ktk_has_ipp_jira_true_for_completion_rate():
    """'completion rate' in body triggers the filter."""
    item = {"conclusion": "On track", "body": "Completion rate is 72%.",
            "business_stakes": "", "causal_explanation": "", "title": ""}
    assert _ktk_has_ipp_jira(item) is True


def test_ktk_has_ipp_jira_true_for_significant_gap():
    """'significant gap' in causal_explanation triggers the filter."""
    item = {"conclusion": "Risk identified", "body": "",
            "business_stakes": "", "causal_explanation": "Significant gap between reported and verified.",
            "title": ""}
    assert _ktk_has_ipp_jira(item) is True
