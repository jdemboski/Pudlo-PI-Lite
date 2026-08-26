"""test_hr_render.py — Unit tests for Reporting/health_report/scripts/hr_render.py

Covers:
  1. render_report writes a file and returns the HTML string
  2. HTML contains "Key Things to Know"
  3. HTML contains the section label
  4. HTML contains a RAG badge class (e.g. pi-rag-g)
  5. HTML contains the review gate banner when gated_fields is non-empty
  6. HTML contains "Key Takeaways"
  7. HTML-escapes user strings (XSS guard)
  8. Empty milestones → "No milestone data available for this section."
  9. Empty accomplished → "No activities recorded for this period."
  10. Empty planned → "No activities planned for next period."
  11. Empty raids → RAID table omitted
  12. Empty focus areas → "No focus areas recorded."
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Import path bootstrap
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).parent.parent / "health_report" / "scripts"))
sys.path.insert(0, str(Path(__file__).parent.parent / "shared" / "scripts"))

from hr_render import render_report  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_milestone(
    label: str = "Cut-over complete",
    rag_flag: str = "G",
    planned_end: str = "2026-10-01",
) -> dict:
    return {
        "label": label,
        "rag_flag": rag_flag,
        "planned_end": planned_end,
        "ipp_status": "In Progress",
    }


def _make_raid(
    issue_key: str = "BDEV-1001",
    summary: str = "Integration test coverage low",
    priority: str = "High",
    narrative: str = "Regression suite 60% complete; targeting 90% by 2026-09-15.",
    assignee: str = "J. Smith",
    updated_at: str = "2026-08-20T12:00:00Z",
) -> dict:
    return {
        "issue_key": issue_key,
        "summary": summary,
        "priority": priority,
        "narrative": narrative,
        "assignee": assignee,
        "updated_at": updated_at,
    }


def _make_section(
    section_id: str = "sec_bios",
    section_label: str = "BIOS Integration",
    leader: str = "Jane Doe",
    top_focus_areas: list | None = None,
    accomplished: list | None = None,
    planned: list | None = None,
    milestones: list | None = None,
    raids: list | None = None,
    raid_narratives: list | None = None,
) -> dict:
    if milestones is None:
        milestones = [_make_milestone()]
    if raids is None:
        raids = [_make_raid()]
    if raid_narratives is None:
        raid_narratives = [
            {
                "issue_key": "BDEV-1001",
                "summary": "Integration test coverage low",
                "priority": "High",
                "narrative": "Regression suite 60% complete; targeting 90% by 2026-09-15.",
                "assignee": "J. Smith",
            }
        ]
    if top_focus_areas is None:
        top_focus_areas = [
            "Complete integration test regression suite.",
            "Resolve open data-migration blockers.",
        ]
    if accomplished is None:
        accomplished = ["Closed 12 P1 defects from UAT wave 3."]
    if planned is None:
        planned = ["Will finalize cut-over runbook by 2026-09-01."]
    return {
        "section_id": section_id,
        "section_label": section_label,
        "leader": leader,
        "top_focus_areas": top_focus_areas,
        "accomplished": accomplished,
        "planned": planned,
        "milestones": milestones,
        "raids": raids,
        "raid_narratives": raid_narratives,
        "track_rag": "G",
    }


def _make_exec_summary() -> dict:
    return {
        "key_things_to_know": [
            {
                "section_id": "sec_bios",
                "section_label": "BIOS Integration",
                "status_chip": "On Track",
                "where_we_stand": "All critical path milestones on schedule.",
                "areas_monitoring": "Test coverage gap closing.",
            }
        ],
        "program_narrative": "Overall program trending well toward October go-live.",
        "key_takeaways": [
            "3 of 5 critical path milestones achieved ahead of plan.",
            "RAID items trending down; no new Critical issues this cycle.",
        ],
        "gated_fields": ["exec_summary_needs_review"],
        "authored": True,
    }


def _make_payload(
    *,
    gated_fields: list | None = None,
    sections: list | None = None,
    exec_summary: dict | None = None,
) -> dict:
    if gated_fields is None:
        gated_fields = ["exec_summary_needs_review"]
    if sections is None:
        sections = [_make_section()]
    if exec_summary is None:
        exec_summary = _make_exec_summary()
    return {
        "program_name": "SW BIOS ERP",
        "cycle_id": "2026-08-25",
        "window_start": "2026-08-11",
        "window_end": "2026-08-25",
        "generated_utc": "2026-08-25T12:00:00Z",
        "sections": sections,
        "exec_summary": exec_summary,
        "gated_fields": gated_fields,
    }


# ---------------------------------------------------------------------------
# Core render tests
# ---------------------------------------------------------------------------

class TestRenderReport:
    """Tests for the render_report() function."""

    def test_file_created(self, tmp_path: Path) -> None:
        """render_report writes an HTML file to output_path."""
        out = tmp_path / "test_report.html"
        render_report(_make_payload(), str(out))
        assert out.exists(), "Output file must be created"
        assert out.stat().st_size > 0, "Output file must be non-empty"

    def test_returns_html_string(self, tmp_path: Path) -> None:
        """render_report returns the HTML string, not just writes the file."""
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert isinstance(result, str), "Return value must be a string"
        assert "<!DOCTYPE html>" in result, "Return value must be complete HTML"

    def test_return_matches_file_contents(self, tmp_path: Path) -> None:
        """Return value matches what was written to disk."""
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        written = out.read_text(encoding="utf-8")
        assert result == written

    def test_contains_key_things_to_know(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "Key Things to Know" in result

    def test_contains_section_label(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "BIOS Integration" in result

    def test_contains_rag_badge_class(self, tmp_path: Path) -> None:
        """HTML contains at least one RAG badge class (pi-rag-g for green)."""
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "pi-rag-g" in result

    def test_contains_review_banner(self, tmp_path: Path) -> None:
        """Review banner <div> is present when gated_fields is non-empty."""
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(gated_fields=["exec_summary_needs_review"]), str(out))
        # The rendered <div> element (not the CSS rule) must appear
        assert '<div class="pi-review-banner">' in result
        assert "exec_summary_needs_review" in result

    def test_no_review_banner_when_no_gated_fields(self, tmp_path: Path) -> None:
        """Review banner <div> is absent when gated_fields is empty."""
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(gated_fields=[]), str(out))
        # CSS rule will still contain ".pi-review-banner" — check the element is absent
        assert '<div class="pi-review-banner">' not in result

    def test_contains_key_takeaways(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "Key Takeaways" in result

    def test_takeaway_bullets_rendered(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "3 of 5 critical path milestones achieved ahead of plan." in result

    def test_cover_program_name(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "SW BIOS ERP" in result

    def test_cover_period(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "2026-08-11" in result
        assert "2026-08-25" in result

    def test_status_chip_on_track(self, tmp_path: Path) -> None:
        out = tmp_path / "test_report.html"
        result = render_report(_make_payload(), str(out))
        assert "pi-chip-on-track" in result

    def test_creates_parent_directory(self, tmp_path: Path) -> None:
        """render_report creates missing parent directories."""
        nested_out = tmp_path / "nested" / "deep" / "report.html"
        render_report(_make_payload(), str(nested_out))
        assert nested_out.exists()


# ---------------------------------------------------------------------------
# HTML escaping (XSS guard)
# ---------------------------------------------------------------------------

class TestHtmlEscaping:
    """User-supplied strings must be HTML-escaped."""

    def test_section_label_escaped(self, tmp_path: Path) -> None:
        """A <script> tag injected into section_label must be escaped."""
        evil_label = '<script>alert("xss")</script>BIOS'
        section = _make_section(section_label=evil_label)
        out = tmp_path / "xss_test.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert "<script>alert" not in result
        assert "&lt;script&gt;" in result

    def test_milestone_label_escaped(self, tmp_path: Path) -> None:
        evil_milestone = _make_milestone(label='<b onmouseover="pwn()">Milestone</b>')
        section = _make_section(milestones=[evil_milestone])
        out = tmp_path / "xss_milestone.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert 'onmouseover="pwn()"' not in result

    def test_raid_summary_escaped(self, tmp_path: Path) -> None:
        evil_summary = '<img src=x onerror="alert(1)">RAID issue'
        section = _make_section(
            raids=[_make_raid(summary=evil_summary)],
            raid_narratives=[{
                "issue_key": "BDEV-1001",
                "summary": evil_summary,
                "priority": "High",
                "narrative": "Safe narrative.",
                "assignee": "J. Smith",
            }],
        )
        out = tmp_path / "xss_raid.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert 'onerror="alert(1)"' not in result
        assert "&lt;img" in result

    def test_leader_name_escaped(self, tmp_path: Path) -> None:
        # The raw <a href="..."> must NOT appear unescaped; html.escape converts
        # the angle brackets so the tag cannot execute as HTML.
        evil_leader = '<a href="javascript:void(0)">Eve</a>'
        section = _make_section(leader=evil_leader)
        out = tmp_path / "xss_leader.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        # The opening <a tag must be escaped — raw angle bracket means unescaped
        assert "<a href=" not in result
        assert "&lt;a href=" in result


# ---------------------------------------------------------------------------
# Empty state handling
# ---------------------------------------------------------------------------

class TestEmptyStates:
    """Sections with empty lists show correct empty-state messages."""

    def test_empty_milestones(self, tmp_path: Path) -> None:
        section = _make_section(milestones=[], raids=[], raid_narratives=[])
        out = tmp_path / "empty_milestones.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert "No milestone data available for this section." in result

    def test_empty_accomplished(self, tmp_path: Path) -> None:
        section = _make_section(accomplished=[])
        out = tmp_path / "empty_accomplished.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert "No activities recorded for this period." in result

    def test_empty_planned(self, tmp_path: Path) -> None:
        section = _make_section(planned=[])
        out = tmp_path / "empty_planned.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert "No activities planned for next period." in result

    def test_empty_raids_omits_table(self, tmp_path: Path) -> None:
        """When raids/raid_narratives are empty, no RAID div element is rendered."""
        section = _make_section(raids=[], raid_narratives=[])
        out = tmp_path / "empty_raids.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        # CSS will still contain ".pi-raids {" — check the element is absent
        assert '<div class="pi-raids">' not in result
        assert "Top Risks / Issues" not in result

    def test_empty_focus_areas(self, tmp_path: Path) -> None:
        section = _make_section(top_focus_areas=[])
        out = tmp_path / "empty_focus.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert "No focus areas recorded." in result

    def test_empty_sections_list(self, tmp_path: Path) -> None:
        """render_report works when sections list is empty."""
        out = tmp_path / "no_sections.html"
        result = render_report(_make_payload(sections=[]), str(out))
        assert "Program Health Report" in result
        assert out.exists()

    def test_empty_key_takeaways(self, tmp_path: Path) -> None:
        exec_summary = _make_exec_summary()
        exec_summary["key_takeaways"] = []
        out = tmp_path / "empty_takeaways.html"
        result = render_report(_make_payload(exec_summary=exec_summary), str(out))
        assert "Key Takeaways" in result
        assert "No key takeaways recorded." in result


# ---------------------------------------------------------------------------
# RAG flag variety
# ---------------------------------------------------------------------------

class TestRagBadges:
    """Check all RAG flag variants produce correct CSS class."""

    @pytest.mark.parametrize("rag_flag,expected_class", [
        ("G", "pi-rag-g"),
        ("Y", "pi-rag-y"),
        ("R", "pi-rag-r"),
        ("C", "pi-rag-c"),
        ("NS", "pi-rag-ns"),
    ])
    def test_rag_badge_class(self, rag_flag: str, expected_class: str, tmp_path: Path) -> None:
        section = _make_section(milestones=[_make_milestone(rag_flag=rag_flag)])
        out = tmp_path / f"rag_{rag_flag.lower()}.html"
        result = render_report(_make_payload(sections=[section]), str(out))
        assert expected_class in result, f"Expected {expected_class!r} in HTML for RAG={rag_flag!r}"


# ---------------------------------------------------------------------------
# Status chip slug derivation
# ---------------------------------------------------------------------------

class TestStatusChipSlugs:
    """Status chip slug must use lowercase-hyphen form."""

    @pytest.mark.parametrize("chip,expected_slug", [
        ("On Track", "pi-chip-on-track"),
        ("At Risk", "pi-chip-at-risk"),
        ("Impacted", "pi-chip-impacted"),
        ("On Hold", "pi-chip-on-hold"),
        ("Complete", "pi-chip-complete"),
    ])
    def test_status_chip_slug(self, chip: str, expected_slug: str, tmp_path: Path) -> None:
        exec_summary = _make_exec_summary()
        exec_summary["key_things_to_know"][0]["status_chip"] = chip
        out = tmp_path / f"chip_{chip.lower().replace(' ', '_')}.html"
        result = render_report(_make_payload(exec_summary=exec_summary), str(out))
        assert expected_slug in result, f"Expected {expected_slug!r} for chip={chip!r}"
