# Reporting/tests/test_exec_slides_html.py
import sys, os, tempfile, shutil
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))

from slide_renderer_html import render_html

_SAMPLE = [
    {
        "slide_title": "BIOS | Program Headlines",
        "subheader": "UAT is behind pace and resources redirected.",
        "progress": [{"bold_lead": "UAT Entry Cleared", "body": "Kankakee site achieved UAT entry."}],
        "watch_areas": [{"bold_lead": "Print Defect Surge", "body": "Up 40% week-over-week."}],
        "focus_areas": [{"body": "Close UAT gap through September 17."}],
    }
]


def test_render_creates_html():
    tmp = tempfile.mkdtemp()
    try:
        out = Path(tmp) / "test.html"
        render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
        assert out.exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_render_contains_slide_title():
    tmp = tempfile.mkdtemp()
    try:
        out = Path(tmp) / "test.html"
        render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
        content = out.read_text(encoding="utf-8")
        assert "BIOS | Program Headlines" in content
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_render_contains_all_sections():
    tmp = tempfile.mkdtemp()
    try:
        out = Path(tmp) / "test.html"
        render_html(_SAMPLE, "2026-09-07", "2026-09-11", out)
        content = out.read_text(encoding="utf-8")
        assert "PROGRESS" in content
        assert "KEY WATCH AREAS" in content
        assert "FOCUS AREAS" in content
        assert "UAT Entry Cleared" in content
        assert "Print Defect Surge" in content
        assert "Week of 2026-09-07" in content
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_render_two_slides():
    tmp = tempfile.mkdtemp()
    try:
        slides = _SAMPLE + [dict(_SAMPLE[0], slide_title="BIOS | NOAM Coil")]
        out = Path(tmp) / "test2.html"
        render_html(slides, "2026-09-07", "2026-09-11", out)
        content = out.read_text(encoding="utf-8")
        assert content.count('class="slide-container"') == 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
