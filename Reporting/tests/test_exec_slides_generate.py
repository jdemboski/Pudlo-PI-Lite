# Reporting/tests/test_exec_slides_generate.py
import sys, os, json, sqlite3, tempfile, shutil
from datetime import date
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "exec_slides", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared", "scripts"))

from generate_exec_slides import (
    _is_friday,
    _pipeline_is_ready,
    _apply_overrides,
    _save_prior_week,
)


def test_is_friday_true():
    assert _is_friday(date(2026, 9, 11)) is True   # a Friday


def test_is_friday_false():
    assert _is_friday(date(2026, 9, 10)) is False   # Thursday


def test_pipeline_is_ready_false_when_stale():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT)"
    )
    conn.execute("INSERT INTO qualification_history VALUES ('2026-09-08', 'November 2026')")
    conn.commit()
    assert _pipeline_is_ready(conn, date(2026, 9, 11)) is False


def test_pipeline_is_ready_true_when_current():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE qualification_history (run_date TEXT, ipp_release TEXT)"
    )
    conn.execute("INSERT INTO qualification_history VALUES ('2026-09-11', 'November 2026')")
    conn.commit()
    assert _pipeline_is_ready(conn, date(2026, 9, 11)) is True


def test_apply_overrides_replaces_subheader():
    slides = [{"slide_title": "BIOS | Program Headlines", "subheader": "Original"}]
    overrides = {"slides": {"BIOS | Program Headlines": {"subheader": "Overridden"}}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["subheader"] == "Overridden"


def test_apply_overrides_replaces_bullet_by_index():
    slides = [{
        "slide_title": "BIOS | Program Headlines",
        "progress": [{"bold_lead": "Old Lead", "body": "Old body"}],
        "watch_areas": [],
        "focus_areas": [],
    }]
    overrides = {"slides": {"BIOS | Program Headlines": {
        "progress": {"0": {"bold_lead": "New Lead", "body": "New body"}}
    }}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["progress"][0]["bold_lead"] == "New Lead"


def test_apply_overrides_no_match_unchanged():
    slides = [{"slide_title": "BIOS | Program Headlines", "subheader": "Original"}]
    overrides = {"slides": {}}
    result = _apply_overrides(slides, overrides)
    assert result[0]["subheader"] == "Original"


def test_save_prior_week_writes_json():
    tmp = tempfile.mkdtemp()
    try:
        root = Path(tmp)
        slides = [{"slide_title": "BIOS | Program Headlines"}]
        _save_prior_week(root, slides)
        out = root / "exec_slides" / "outputs" / "prior_week_slide.json"
        assert out.exists()
        data = json.loads(out.read_text())
        assert data["slides"][0]["slide_title"] == "BIOS | Program Headlines"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
