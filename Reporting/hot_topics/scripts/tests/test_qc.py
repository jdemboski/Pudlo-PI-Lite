import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from hot_topics_qc import run_qc, HARD_FAIL_IDS
from hot_topics_render import render_html

GOOD_ITEMS = [
    {"section": "Program Operations", "title": "Test Item",
     "body": "SIT Cycle 3 entry criteria confirmed on September 18, 2026.",
     "status": "on_track", "august_prefix": None},
] * 7  # 7 items — minimum valid count


def _good_html():
    return render_html(GOOD_ITEMS, "2026-09-24")


def test_qc_passes_on_valid_html():
    result = run_qc(_good_html(), len(GOOD_ITEMS))
    hard_fails = [c for c in result["checks"] if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    assert hard_fails == [], f"Unexpected hard fails: {hard_fails}"


def test_qc_item_count_fail_below_min():
    html = render_html(GOOD_ITEMS[:3], "2026-09-24")
    result = run_qc(html, 3)
    check = next(c for c in result["checks"] if c["id"] == "item_count")
    assert check["result"] == "fail"


def test_qc_item_count_fail_above_max():
    items = GOOD_ITEMS * 2  # 14 items
    html = render_html(items, "2026-09-24")
    result = run_qc(html, len(items))
    check = next(c for c in result["checks"] if c["id"] == "item_count")
    assert check["result"] == "fail"


def test_qc_named_individual_detected_as_warn():
    items = [{"section": "Program Operations",
              "title": "Update from John Smith",
              "body": "Confirmed by John Smith on September 18, 2026.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    check = next(c for c in result["checks"] if c["id"] == "no_named_individuals")
    # warn, not hard fail — regex has false positives; scrubbing is at tool layer
    assert check["result"] == "warn"
    assert "John Smith" in check["detail"]


def test_qc_relative_time_detected():
    items = [{"section": "Program Operations",
              "title": "Last Week Update",
              "body": "Completed last week, with next steps due soon.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    check = next(c for c in result["checks"] if c["id"] == "no_relative_time")
    assert check["result"] == "fail"


def test_qc_amber_outside_symbol_fails():
    # Inject amber on border — should fail
    html = _good_html().replace("#c7d0de", "#D97706", 1)
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "amber_symbol_only")
    assert check["result"] == "fail"


def test_qc_div_in_td_fails():
    html = _good_html().replace(
        '<td width="28"',
        '<td width="28"><div>X</div><td width="28"',
        1
    )
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "no_div_in_td")
    assert check["result"] == "fail"


def test_qc_border_radius_fails():
    html = _good_html() + "<!-- border-radius:4px -->"
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "no_border_radius")
    assert check["result"] == "fail"


def test_qc_footer_verbatim_fails_when_missing():
    html = _good_html().replace(
        "This summary reflects program status as of the Issue Date above",
        "REMOVED"
    )
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "footer_verbatim")
    assert check["result"] == "fail"


def test_qc_style_block_fails():
    html = "<style>.foo{}</style>" + _good_html()
    result = run_qc(html, len(GOOD_ITEMS))
    check = next(c for c in result["checks"] if c["id"] == "inline_styles_only")
    assert check["result"] == "fail"


def test_qc_overall_fail_when_hard_fail_present():
    html = render_html(GOOD_ITEMS[:3], "2026-09-24")
    result = run_qc(html, 3)
    assert result["overall"] == "fail"


def test_qc_overall_pass_when_only_warns():
    items = [{"section": "Program Operations",
              "title": "Successfully Completed",
              "body": "The team successfully completed the milestone on September 18, 2026.",
              "status": "on_track", "august_prefix": None}] * 7
    html = render_html(items, "2026-09-24")
    result = run_qc(html, 7)
    hard_fails = [c for c in result["checks"] if c["result"] == "fail" and c["id"] in HARD_FAIL_IDS]
    assert hard_fails == []


def test_qc_result_schema():
    result = run_qc(_good_html(), len(GOOD_ITEMS))
    assert "run_at" in result
    assert "overall" in result
    assert len(result["checks"]) == 14
    for c in result["checks"]:
        assert "id" in c and "label" in c and "result" in c and "detail" in c


def test_qc_hard_fail_ids_correct_count():
    assert len(HARD_FAIL_IDS) == 10
