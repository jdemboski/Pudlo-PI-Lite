# Reporting/tests/test_exec_slides_pptx.py
import sys, os, tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from slide_renderer_pptx import render_pptx

_SAMPLE_SLIDES = [
    {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "NOAM Coil UAT is at 60% entering week three — behind pace — and resources have been redirected.",
        "progress": [
            {"bold_lead": "UAT Entry Cleared", "body": "The Kankakee site achieved UAT entry, unblocking coil scenario execution for 12 identified test cases."},
            {"bold_lead": "Scope Decision Made", "body": "Leadership phased the STP Approved Supplier feature to Q1 2027 to protect the November 3 go-live date."},
        ],
        "watch_areas": [
            {"bold_lead": "Print Defect Surge", "body": "P1/P2 defects in coil label formatting workflows increased 40% week-over-week, with business stakeholders not yet comfortable declaring readiness."},
        ],
        "focus_areas": [
            {"body": "Through September 17: close the NOAM Coil UAT gap and resolve open defect categories before the bug-resolution phase begins."},
        ],
    }
]


def test_render_creates_pptx(tmp_path):
    out = tmp_path / "test.pptx"
    render_pptx(_SAMPLE_SLIDES, "2026-09-07", "2026-09-11", out)
    assert out.exists()
    assert out.stat().st_size > 10_000


def test_render_correct_slide_count(tmp_path):
    from pptx import Presentation
    out = tmp_path / "test.pptx"
    render_pptx(_SAMPLE_SLIDES, "2026-09-07", "2026-09-11", out)
    prs = Presentation(str(out))
    assert len(prs.slides) == 1


def test_render_two_slides(tmp_path):
    from pptx import Presentation
    slides = _SAMPLE_SLIDES + [dict(_SAMPLE_SLIDES[0], slide_title="BIOS | NOAM Coil")]
    out = tmp_path / "test2.pptx"
    render_pptx(slides, "2026-09-07", "2026-09-11", out)
    prs = Presentation(str(out))
    assert len(prs.slides) == 2
