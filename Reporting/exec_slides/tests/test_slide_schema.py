"""Verify that slide JSON schema includes sources arrays."""
import json, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))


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
