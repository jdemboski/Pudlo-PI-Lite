"""Tests for HTML renderer reference panel."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

from slide_renderer_html import _build_reference_panel, render_html
from pathlib import Path
import tempfile


def _slide_with_sources():
    return {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "Test",
        "progress": [
            {"bold_lead": "Thing Done", "body": "Happened.",
             "sources": ["Meeting: 2026-09-17 CCB Intake", "JIRA: BDEV-66311 (Ready for CCB)"]}
        ],
        "watch_areas": [
            {"bold_lead": "Thing At Risk", "body": "Open.",
             "sources": ["RAID: BDEV-64531 (In Progress)"]}
        ],
        "focus_areas": [
            {"body": "Week of Sept 22: act.", "sources": ["RATIONALIZED: STILL_OPEN BDEV-64531"]}
        ],
    }


def test_reference_panel_contains_sources():
    slide = _slide_with_sources()
    html = _build_reference_panel(slide)
    assert "Meeting: 2026-09-17 CCB Intake" in html
    assert "JIRA: BDEV-66311" in html
    assert "RAID: BDEV-64531" in html


def test_reference_panel_has_toggle():
    slide = _slide_with_sources()
    html = _build_reference_panel(slide)
    assert "sources-toggle" in html or "Sources" in html
    assert "<details" in html or "onclick" in html


def test_reference_panel_groups_by_section():
    slide = _slide_with_sources()
    html = _build_reference_panel(slide)
    assert "PROGRESS" in html.upper()
    assert "WATCH" in html.upper()


def test_empty_sources_renders_no_panel():
    slide = {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "Test",
        "progress": [{"bold_lead": "X", "body": "Y", "sources": []}],
        "watch_areas": [],
        "focus_areas": [],
    }
    html = _build_reference_panel(slide)
    assert html == ""


def test_render_html_includes_panel(tmp_path):
    slide = _slide_with_sources()
    out = tmp_path / "test.html"
    render_html([slide], "2026-09-11", "2026-09-17", out)
    content = out.read_text(encoding="utf-8")
    assert "Meeting: 2026-09-17 CCB Intake" in content
    assert "sources-panel" in content or "reference-panel" in content
