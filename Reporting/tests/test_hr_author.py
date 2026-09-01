"""test_hr_author.py — Unit tests for Reporting/health_report/scripts/hr_author.py

Covers:
  1. author_section — valid AI response, AIUnavailableError fallback, JSON parse failure
  2. author_exec_summary — valid AI response, AIUnavailableError fallback,
     gated_fields always present
  3. interpret_nl_scope — valid AI response, AIUnavailableError fallback
  4. _rag_to_chip — each RAG value
  5. gated_fields / red_rag_change logic in author_section
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Import path bootstrap
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).parent.parent / "health_report" / "scripts"))
sys.path.insert(0, str(Path(__file__).parent.parent / "shared" / "scripts"))

from ai_client import AIUnavailableError
from hr_author import (
    _section_bottom_line,
    _rag_to_chip,
    author_field,
    author_exec_summary,
    author_section,
    interpret_nl_scope,
    validate_language,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_section_data(
    *,
    section_id: str = "sec_test",
    section_label: str = "Test Section",
    track_rag: str = "G",
    milestones: list | None = None,
    raids: list | None = None,
    accomplished: list | None = None,
    planned: list | None = None,
    prior_delta: dict | None = None,
    data_flags: list | None = None,
) -> dict:
    return {
        "section_id": section_id,
        "section_label": section_label,
        "track_rag": track_rag,
        "milestones": milestones or [],
        "raids": raids or [],
        "accomplished": accomplished or [],
        "planned": planned or [],
        "prior_delta": prior_delta or {
            "completed_milestones": [],
            "slipped_milestones": [],
            "new_milestones": [],
            "rag_changes": [],
        },
        "data_flags": data_flags or [],
    }


def _make_ai_result(content: str) -> MagicMock:
    mock = MagicMock()
    mock.content = content
    return mock


_SECTION_JSON = json.dumps({
    "bottom_line": "Delivery is on track, but UAT timing needs active watch.",
    "top_focus_areas": ["Focus area 1", "Focus area 2"],
    "accomplished": ["Completed integration testing", "Closed 12 defects"],
    "planned": ["Will finalize UAT by 2026-09-01", "Targeting sign-off by 2026-09-15"],
    "raid_narratives": [
        {"issue_key": "BDEV-100", "narrative": "Critical blocker requires PM decision by Aug 30."},
    ],
})

_EXEC_JSON = json.dumps({
    "key_things_to_know": [
        {
            "section_id": "sec_test",
            "section_label": "Test Section",
            "status_chip": "On Track",
            "where_we_stand": "Integration testing complete.",
            "areas_monitoring": "UAT sign-off timeline",
        }
    ],
    "program_narrative": "Paragraph one.\n\nParagraph two.",
    "key_takeaways": ["Takeaway 1", "Takeaway 2", "Takeaway 3"],
})

_NL_JSON = json.dumps({
    "fix_versions": ["2026.Oct"],
    "ipp_team_filter": ["PMI"],
    "jira_components": [],
    "issue_types": ["Feature"],
    "date_constraints": {"field": "due_date", "operator": "lte", "value": "2027-01-01"},
    "interpretation_notes": "Matched fix version 2026.Oct and team PMI for Feature issue type.",
})


# ---------------------------------------------------------------------------
# 1. author_section
# ---------------------------------------------------------------------------

class TestAuthorSection:

    def test_valid_ai_response_returns_structured_output(self):
        section_data = _make_section_data(
            raids=[{"issue_key": "BDEV-100", "summary": "Test raid", "priority": "Critical",
                    "status": "Open", "assignee": "jdoe"}],
        )
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            result = author_section(section_data, run_id="test-run")

        assert result["authored"] is True
        assert result["section_id"] == "sec_test"
        assert result["section_label"] == "Test Section"
        assert result["bottom_line"] == "Delivery is on track, but UAT timing needs active watch."
        assert isinstance(result["top_focus_areas"], list)
        assert len(result["top_focus_areas"]) == 2
        assert "Focus area 1" in result["top_focus_areas"]
        assert isinstance(result["accomplished"], list)
        assert isinstance(result["planned"], list)
        assert isinstance(result["raid_narratives"], list)
        # enriched raid narrative
        rn = result["raid_narratives"][0]
        assert rn["issue_key"] == "BDEV-100"
        assert rn["summary"] == "Test raid"
        assert rn["priority"] == "Critical"
        assert "narrative" in rn
        assert result["track_rag"] == "G"
        assert isinstance(result["milestones"], list)
        assert isinstance(result["raids"], list)
        assert isinstance(result["data_flags"], list)

    def test_ai_unavailable_returns_fallback_with_all_keys(self):
        section_data = _make_section_data(
            accomplished=[{"label": "Cutover rehearsal", "source": "ipp", "date": "2026-08-20"}],
            planned=[{"label": "Go-live prep", "source": "jira", "date": "2026-08-28", "activity_owner": "asmith"}],
            raids=[{"issue_key": "BDEV-200", "summary": "Another raid",
                    "priority": "High", "status": "Open", "assignee": "asmith"}],
        )
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("no key")):
            result = author_section(section_data, run_id="test-run")

        assert result["authored"] is False
        # All required keys must be present
        for key in ("section_id", "section_label", "bottom_line", "top_focus_areas", "accomplished",
                    "planned", "raid_narratives", "track_rag", "milestones",
                    "raids", "data_flags"):
            assert key in result, f"Missing key: {key}"
        assert result["top_focus_areas"]
        assert result["accomplished"][0] != "ipp_detail_insufficient"
        assert result["planned"][0].startswith("Targeting")
        # raid_narratives should have fallback narrative
        assert result["raid_narratives"][0]["narrative"] == "ipp_detail_insufficient"

    def test_json_parse_failure_returns_fallback_no_crash(self):
        section_data = _make_section_data()
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result("This is not valid JSON at all!!!")
            result = author_section(section_data)

        assert result["authored"] is False
        for key in ("section_id", "section_label", "bottom_line", "top_focus_areas", "accomplished",
                    "planned", "raid_narratives", "track_rag", "milestones",
                    "raids", "data_flags"):
            assert key in result, f"Missing key: {key}"

    def test_markdown_wrapped_json_is_parsed(self):
        section_data = _make_section_data()
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result("```json\n" + _SECTION_JSON + "\n```")
            result = author_section(section_data)

        assert result["authored"] is True
        assert result["top_focus_areas"][0] == "Focus area 1"


class TestAuthoringHelpers:
    def test_section_bottom_line_uses_feature_and_defect_backlog_language(self):
        section_data = _make_section_data(
            track_rag="R",
            planned=[{"label": "Retro Site Readiness"}],
        )
        section_data["delivery_summary"] = {
            "count_open_carryover": 97,
            "open_feature_count": 60,
            "open_bug_count": 37,
        }
        text = _section_bottom_line(section_data)
        assert "60 open feature(s) and 37 open defect(s)" in text
        assert "carryover item" not in text

    def test_mechanical_focus_draft_retries_until_thematic(self):
        section_data = _make_section_data()
        bad = json.dumps({
            "bottom_line": "BDEV-100 remains open and 2026-08-28 is the key date.",
            "top_focus_areas": ["BDEV-100 and BDEV-101 remain open on 2026-08-28 and 2026-09-01."],
            "accomplished": ["Closed 2 defects."],
            "planned": ["Targeting UAT prep by 2026-08-28."],
            "raid_narratives": [],
        })
        good = json.dumps({
            "bottom_line": "Readiness remains the gating theme for the next UAT window.",
            "top_focus_areas": ["Printer readiness remains the gating theme for the next UAT window."],
            "accomplished": ["Closed 2 defects."],
            "planned": ["Targeting UAT prep by 2026-08-28."],
            "raid_narratives": [],
        })
        with patch("hr_author.ai_call", side_effect=[_make_ai_result(bad), _make_ai_result(good)]) as mock_call:
            result = author_section(section_data)

        assert mock_call.call_count == 2
        assert result["bottom_line"] == "Readiness remains the gating theme for the next UAT window."

    def test_passes_run_id_to_ai_call(self):
        section_data = _make_section_data()
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            author_section(section_data, run_id="my-run-123")

        _, kwargs = mock_call.call_args
        assert kwargs.get("run_id") == "my-run-123"

    def test_raid_narratives_enriched_with_metadata(self):
        raids = [
            {"issue_key": "BDEV-1", "summary": "S1", "priority": "Critical",
             "status": "Open", "assignee": "a"},
            {"issue_key": "BDEV-2", "summary": "S2", "priority": "High",
             "status": "Open", "assignee": "b"},
        ]
        section_data = _make_section_data(raids=raids)
        ai_payload = {
            "top_focus_areas": ["F1"],
            "accomplished": ["A1"],
            "planned": ["P1"],
            "raid_narratives": [
                {"issue_key": "BDEV-1", "narrative": "Narrative one."},
            ],
        }
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(json.dumps(ai_payload))
            result = author_section(section_data)

        rns = {rn["issue_key"]: rn for rn in result["raid_narratives"]}
        assert rns["BDEV-1"]["narrative"] == "Narrative one."
        # BDEV-2 not in AI response → gets fallback narrative
        assert rns["BDEV-2"]["narrative"] == "ipp_detail_insufficient"


# ---------------------------------------------------------------------------
# 2. author_exec_summary
# ---------------------------------------------------------------------------

class TestAuthorExecSummary:

    def _authored_section(self, section_id="sec_test") -> dict:
        return {
            "section_id": section_id,
            "section_label": "Test Section",
            "track_rag": "G",
            "bottom_line": "Test section is steady with one watch item.",
            "top_focus_areas": ["Focus area 1"],
            "accomplished": ["Completed X"],
            "planned": ["Will do Y"],
            "raid_narratives": [],
            "raids": [],
            "milestones": [],
            "data_flags": [],
            "authored": True,
        }

    def test_valid_response_has_all_required_keys(self):
        sections = [self._authored_section()]
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_EXEC_JSON)
            result = author_exec_summary(sections, run_id="run-001")

        assert result["authored"] is True
        for key in ("key_things_to_know", "program_narrative", "key_takeaways", "gated_fields"):
            assert key in result, f"Missing key: {key}"
        assert isinstance(result["key_things_to_know"], list)
        assert isinstance(result["key_takeaways"], list)
        assert "exec_summary_needs_review" in result["gated_fields"]

    def test_ai_unavailable_returns_fallback_authored_false(self):
        sections = [self._authored_section()]
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("no api key")):
            result = author_exec_summary(sections)

        assert result["authored"] is False
        assert "exec_summary_needs_review" in result["gated_fields"]
        for key in ("key_things_to_know", "program_narrative", "key_takeaways", "gated_fields"):
            assert key in result, f"Missing key: {key}"
        assert result["key_things_to_know"]

    def test_gated_fields_always_includes_exec_summary_needs_review(self):
        sections = [self._authored_section()]
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_EXEC_JSON)
            result = author_exec_summary(sections)

        assert "exec_summary_needs_review" in result["gated_fields"]

    def test_empty_sections_returns_fallback(self):
        result = author_exec_summary([])
        assert result["authored"] is False
        assert "exec_summary_needs_review" in result["gated_fields"]

    def test_json_parse_failure_returns_fallback(self):
        sections = [self._authored_section()]
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result("not json {{{{")
            result = author_exec_summary(sections)

        assert result["authored"] is False
        assert "exec_summary_needs_review" in result["gated_fields"]

    def test_exec_summary_parses_markdown_wrapped_json(self):
        sections = [self._authored_section()]
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result("```json\n" + _EXEC_JSON + "\n```")
            result = author_exec_summary(sections)

        assert result["authored"] is True
        assert result["program_narrative"] == "Paragraph one.\n\nParagraph two."

    def test_multiple_sections_processed(self):
        sections = [self._authored_section("s1"), self._authored_section("s2")]
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_EXEC_JSON)
            result = author_exec_summary(sections)

        assert result["authored"] is True
        mock_call.assert_called_once()


# ---------------------------------------------------------------------------
# 3. interpret_nl_scope
# ---------------------------------------------------------------------------

class TestInterpretNlScope:

    _FILTERS = {
        "fix_versions": ["2026.Oct", "2026.NOAMCoil"],
        "teams": ["PMI", "BIOS", "ERP"],
        "issue_types": ["Feature", "Defect", "RAID"],
    }

    def test_valid_response_returns_structured_output(self):
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_NL_JSON)
            result = interpret_nl_scope(
                "all JIRA features with end date 1/1/27 for PMI",
                self._FILTERS,
                run_id="run-nl",
            )

        assert result["fix_versions"] == ["2026.Oct"]
        assert result["ipp_team_filter"] == ["PMI"]
        assert result["issue_types"] == ["Feature"]
        assert isinstance(result["date_constraints"], dict)
        assert result["interpretation_notes"] != ""
        assert result["nl_description"] == "all JIRA features with end date 1/1/27 for PMI"

    def test_ai_unavailable_returns_empty_filters_no_crash(self):
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("offline")):
            result = interpret_nl_scope("scope for PMI", self._FILTERS)

        assert result["fix_versions"] == []
        assert result["ipp_team_filter"] == []
        assert result["jira_components"] == []
        assert result["issue_types"] == []
        assert result["nl_description"] == "scope for PMI"
        # Should not raise

    def test_json_parse_failure_returns_fallback(self):
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result("Here are the filters: <broken>")
            result = interpret_nl_scope("scope text", self._FILTERS)

        assert result["fix_versions"] == []
        assert result["nl_description"] == "scope text"

    def test_all_required_keys_present_in_valid_response(self):
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_NL_JSON)
            result = interpret_nl_scope("test scope", self._FILTERS)

        for key in ("fix_versions", "ipp_team_filter", "jira_components",
                    "issue_types", "date_constraints", "interpretation_notes",
                    "nl_description"):
            assert key in result, f"Missing key: {key}"

    def test_all_required_keys_present_in_fallback(self):
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("x")):
            result = interpret_nl_scope("test scope", self._FILTERS)

        for key in ("fix_versions", "ipp_team_filter", "jira_components",
                    "issue_types", "date_constraints", "interpretation_notes",
                    "nl_description"):
            assert key in result, f"Missing key: {key}"


# ---------------------------------------------------------------------------
# 4. _rag_to_chip — each RAG value
# ---------------------------------------------------------------------------

class TestRagToChip:

    @pytest.mark.parametrize("rag, expected", [
        ("C", "Complete"),
        ("G", "On Track"),
        ("Y", "At Risk"),
        ("R", "Impacted"),
        ("NS", "On Hold"),
        ("UNKNOWN", "On Hold"),   # unknown → default On Hold
        ("", "On Hold"),
    ])
    def test_chip_mapping(self, rag, expected):
        assert _rag_to_chip(rag) == expected


# ---------------------------------------------------------------------------
# 5. gated_fields / red_rag_change in author_section
# ---------------------------------------------------------------------------

class TestGatedFieldsLogic:

    def test_slipped_milestones_adds_red_rag_change_flag(self):
        section_data = _make_section_data(
            prior_delta={
                "completed_milestones": [],
                "slipped_milestones": ["Milestone A"],
                "new_milestones": [],
                "rag_changes": [],
            },
        )
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            result = author_section(section_data)

        assert "red_rag_change" in result["data_flags"]

    def test_red_track_rag_adds_red_rag_change_flag(self):
        section_data = _make_section_data(track_rag="R")
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            result = author_section(section_data)

        assert "red_rag_change" in result["data_flags"]

    def test_no_slip_no_red_rag_does_not_add_flag(self):
        section_data = _make_section_data(track_rag="G")
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            result = author_section(section_data)

        assert "red_rag_change" not in result["data_flags"]

    def test_red_rag_change_not_duplicated(self):
        section_data = _make_section_data(
            track_rag="R",
            data_flags=["red_rag_change"],  # already present
        )
        with patch("hr_author.ai_call") as mock_call:
            mock_call.return_value = _make_ai_result(_SECTION_JSON)
            result = author_section(section_data)

        assert result["data_flags"].count("red_rag_change") == 1

    def test_fallback_preserves_existing_data_flags(self):
        section_data = _make_section_data(data_flags=["ipp_detail_insufficient"])
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("x")):
            result = author_section(section_data)

        assert "ipp_detail_insufficient" in result["data_flags"]

    def test_fallback_applies_red_rag_change_on_slipped(self):
        """Finding 1: red_rag_change gate must apply in the fallback path when milestones slipped."""
        section_data = _make_section_data(
            prior_delta={
                "completed_milestones": [],
                "slipped_milestones": ["Milestone A"],
                "new_milestones": [],
                "rag_changes": [],
            },
        )
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("no key")):
            result = author_section(section_data)

        assert result["authored"] is False
        assert "red_rag_change" in result["data_flags"]

    def test_fallback_applies_red_rag_change_on_red_track(self):
        """Finding 1: red_rag_change gate must apply in the fallback path when track_rag is R."""
        section_data = _make_section_data(track_rag="R")
        with patch("hr_author.ai_call", side_effect=AIUnavailableError("no key")):
            result = author_section(section_data)

        assert result["authored"] is False
        assert "red_rag_change" in result["data_flags"]

    def test_exec_summary_includes_completed_slipped_in_message(self):
        """Finding 2 & 3: completed_milestones and slipped_milestones must flow through
        author_section's return dict and into the exec summary user message."""
        # Build an authored section dict that carries completed/slipped (as author_section now returns)
        section_with_deltas = {
            "section_id": "sec_delta",
            "section_label": "Delta Section",
            "track_rag": "Y",
            "top_focus_areas": ["Focus one"],
            "accomplished": ["Completed X"],
            "planned": ["Will do Y"],
            "raid_narratives": [],
            "raids": [],
            "milestones": [],
            "data_flags": [],
            "completed_milestones": ["Milestone Done"],
            "slipped_milestones": ["Milestone Slipped"],
            "authored": True,
        }

        captured_messages = []

        def _capture_ai_call(**kwargs):
            captured_messages.extend(kwargs.get("messages", []))
            return _make_ai_result(_EXEC_JSON)

        with patch("hr_author.ai_call", side_effect=_capture_ai_call):
            author_exec_summary([section_with_deltas], run_id="run-delta")

        assert captured_messages, "ai_call was not invoked"
        user_content = captured_messages[0]["content"]
        assert "Milestone Done" in user_content, "completed milestone not in exec summary user message"
        assert "Milestone Slipped" in user_content, "slipped milestone not in exec summary user message"


class TestLanguageValidation:
    def test_banned_filler_rejected(self):
        result = validate_language("The team is progressing well on various items.")
        assert result["valid"] is False
        assert any(issue.startswith("banned_filler") for issue in result["issues"])

    def test_at_risk_will_is_downgraded_to_targeting(self):
        result = validate_language("Will close the risk next week.", context={"track_rag": "R"})
        assert result["valid"] is False
        assert result["normalized_text"].startswith("Targeting")

    def test_mechanical_status_phrase_rejected(self):
        result = validate_language("In-progress; owner Aaron Becerra.")
        assert result["valid"] is False
        assert "mechanical_status_phrase" in result["issues"]

    def test_actioning_language_rejected(self):
        result = validate_language("Leadership should confirm the revised timeline this week.")
        assert result["valid"] is False
        assert "actioning_language" in result["issues"]

    def test_rag_jargon_is_rejected_and_softened(self):
        result = validate_language("Q4 Nov 2026 is tracking red with three milestones at risk.")
        assert result["valid"] is False
        assert "rag_jargon" in result["issues"]
        assert "under pressure" in result["normalized_text"] or "faces pressure" in result["normalized_text"]

    def test_gating_dependency_is_softened_and_flagged(self):
        result = validate_language("Printer readiness is the single gating dependency for site entry.")
        assert result["valid"] is False
        assert "dependency_jargon" in result["issues"]
        assert "main dependency" in result["normalized_text"]

    def test_mid_sentence_will_is_not_bluntly_rewritten(self):
        text = "Printer readiness remains unresolved and will narrow UAT scope if it slips again."
        result = validate_language(text, context={"track_rag": "R"})
        assert result["normalized_text"] == text


class TestAuthorField:
    def test_empty_facts_emit_insufficient_flag(self):
        result = author_field("planned", [], context={"track_rag": "G"})
        assert result["text"] == "ipp_detail_insufficient"
        assert result["review_flag"] == "ipp_detail_insufficient"

    def test_validation_failure_retries_and_normalizes(self):
        responses = [
            _make_ai_result(json.dumps({"text": "Will close the risk next week.", "review_flag": "net_new", "compliance_check": {}})),
            _make_ai_result(json.dumps({"text": "Targeting risk closure next week.", "review_flag": "slipped", "compliance_check": {"valid": True}})),
        ]
        with patch("hr_author.ai_call", side_effect=responses) as mock_call:
            result = author_field("planned", [{"label": "Risk"}], context={"track_rag": "R"})

        assert mock_call.call_count == 2
        assert result["text"].startswith("Targeting")
        assert result["review_flag"] == "slipped"
