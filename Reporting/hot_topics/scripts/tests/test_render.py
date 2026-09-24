import re
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_render import render_html

SAMPLE_ITEMS = [
    {"section": "Program Operations", "title": "SIT Cycle 3 Entry Confirmed",
     "body": "SIT Cycle 3 entry criteria confirmed on September 18, 2026.",
     "status": "on_track", "august_prefix": None},
    {"section": "NOAM Coil", "title": "Cutover Under Review",
     "body": "Cutover sequencing remains under review pending data conversion window.",
     "status": "open_risk", "august_prefix": None},
    {"section": "November Q4", "title": "Mock Run 2 COMPLETE",
     "body": "Mock Run 2 completed on September 19, 2026.",
     "status": "on_track", "august_prefix": None},
] * 3  # 9 items total


def test_render_returns_string():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert isinstance(html, str)


def test_render_contains_doctype():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "<!DOCTYPE html>" in html


def test_render_no_style_block():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "<style" not in html.lower()


def test_render_no_div_in_td():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert not re.search(r'<td[^>]*>\s*<div', html, re.IGNORECASE)


def test_render_no_border_radius():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "border-radius" not in html


def test_render_amber_only_on_warning_symbol():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    for m in re.finditer(r'(?i)#D97706', html):
        window = html[max(0, m.start() - 20):m.end() + 120]
        assert "9888" in window, \
            f"Amber color found outside warning symbol context: {window!r}"


def test_render_checkmark_is_steel_blue():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "#2D5FA6" in html or "#2d5fa6" in html


def test_render_footer_verbatim():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "This summary reflects program status as of the Issue Date above" in html


def test_render_issue_date_in_header():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    assert "2026-09-24" in html


def test_render_august_releases_omitted_when_no_items():
    items = [i for i in SAMPLE_ITEMS if i["section"] != "August Releases"]
    html = render_html(items, "2026-09-24")
    assert "AUGUST RELEASES" not in html.upper()


def test_render_august_releases_present_when_items_exist():
    items = list(SAMPLE_ITEMS) + [
        {"section": "August Releases", "title": "August Q3 Retro Complete",
         "body": "Retrospective completed on September 10, 2026.",
         "status": "on_track", "august_prefix": "August Q3"}
    ]
    html = render_html(items, "2026-09-24")
    assert "August Releases" in html or "AUGUST RELEASES" in html.upper()


def test_render_section_order():
    html = render_html(SAMPLE_ITEMS, "2026-09-24")
    upper = html.upper()
    po_pos = upper.find("PROGRAM OPERATIONS")
    noam_pos = upper.find("NOAM COIL")
    nov_pos = upper.find("NOVEMBER Q4")
    assert po_pos >= 0 and noam_pos >= 0 and nov_pos >= 0
    assert po_pos < noam_pos < nov_pos


def test_render_feb27_routes_to_program_operations_not_standalone():
    items = list(SAMPLE_ITEMS) + [
        {"section": "February 2027 Q1", "title": "Early Planning",
         "body": "Early-stage planning for the February 2027 track.",
         "status": "on_track", "august_prefix": None}
    ]
    html = render_html(items, "2026-09-24")
    upper = html.upper()
    # Feb 2027 must not appear as its own section heading after NOVEMBER Q4
    nov_pos = upper.find("NOVEMBER Q4")
    feb_heading_pos = upper.find("FEBRUARY 2027")
    # Either no standalone heading, or it appears before/inside Program Operations
    assert feb_heading_pos == -1 or feb_heading_pos < nov_pos


def test_render_august_prefix_applied():
    items = [
        {"section": "Program Operations", "title": "Item",
         "body": "Body.", "status": "on_track", "august_prefix": None},
    ] * 7 + [
        {"section": "August Releases", "title": "Retrospective Done",
         "body": "Body.", "status": "on_track", "august_prefix": "August Q3"}
    ]
    html = render_html(items, "2026-09-24")
    assert "August Q3" in html


def test_render_open_risk_uses_amber_symbol():
    items = [
        {"section": "Program Operations", "title": "Risk Item",
         "body": "A risk exists.", "status": "open_risk", "august_prefix": None}
    ] * 7
    html = render_html(items, "2026-09-24")
    assert "&#9888;" in html
    assert "#D97706" in html


def test_render_on_track_uses_checkmark():
    items = [
        {"section": "Program Operations", "title": "Good Item",
         "body": "Things are on track.", "status": "on_track", "august_prefix": None}
    ] * 7
    html = render_html(items, "2026-09-24")
    assert "&#10003;" in html
